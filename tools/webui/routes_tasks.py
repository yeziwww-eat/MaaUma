"""任务/调度路由：运行、停止、指标、打开控制台、重启游戏、调度器全部动作、立即汇总。"""

from __future__ import annotations

import collections
import json
import os
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from . import _shared

_s = _shared.SRV


def sched_snapshot(handler) -> None:
    handler._json(_s.SCHED.snapshot())


def run_tasks(handler, body) -> None:
    tasks = body.get('tasks')
    if (type(tasks) is not list or not tasks
            or any(type(t) is not str or not t.strip() for t in tasks)):
        return handler._json({"ok": False, "error": "未选择有效任务"}, 400)
    if any(_s.SCHED.is_unverified_entry(t) for t in tasks):
        return handler._json({'ok': False, 'error': '新功能执行流程尚未验证，不能通过原始引擎入口运行'}, 409)
    ok = _s.ENGINE.submit(tasks, pre=bool(body.get("pre", True)))
    handler._json({"ok": ok, "queued": tasks})


def stop(handler) -> None:
    _s.ENGINE.request_stop()
    handler._json({"ok": True})


def metrics(handler) -> None:
    with _s.ENGINE.device_borrow():
        m = _s.ENGINE.read_metrics()
    handler._json(_s.ENGINE.recover_fields(m, _s.SCHED.settings))


def ui_open(handler) -> None:
    # 双击 vbs 打开窗口时调用：写一条带状态摘要的日志，
    # 让用户一眼看出「服务是活的、游戏在不在」。
    up = int(time.time() - _s.STARTED_AT)
    try:
        with _s.ENGINE.device_borrow():
            alive = _s.ENGINE.game_alive()
    except _s.DeviceAccessClosed:
        return handler._json({"ok": False, "error": "服务正在关停，健康查询被拒绝"}, 503)
    led = _s.ENGINE.ledger()
    _s.emit("log", text=(
        f"🪟 控制台已打开（服务已运行 {up // 60} 分 {up % 60} 秒）· "
        f"游戏{'运行中' if alive else '未运行'} · "
        f"TP {led['tp']}/{_s.ENGINE.TP_MAX}、RP {led['rp']}/{_s.ENGINE.RP_MAX}"
    ))
    handler._json({"ok": True})


def restart_game_route(handler) -> None:
    with _s.STATE_LOCK:
        busy = _s.STATE["status"] in ("running", "stopping")
    if busy:
        handler._json({"ok": False, "error": "有任务正在执行，等它结束再重启游戏"}, 409)
    else:
        threading.Thread(target=handler._restart_game, daemon=True).start()
        handler._json({"ok": True, "msg": "正在重启游戏…"})


def sched_start(handler) -> None:
    handler._json({"ok": _s.SCHED.start()})


def sched_stop(handler) -> None:
    _s.emit("log", text="⏹ 收到显式停止请求：POST /api/sched/stop（非任务失败或服务退出）")
    _s.SCHED.stop()
    handler._json({"ok": True})


def sched_run_now(handler, body) -> None:
    handler._json({"ok": _s.SCHED.run_now(str(body.get("task_id") or ""))})


def sched_cancel(handler, body) -> None:
    handler._json({"ok": _s.SCHED.cancel(str(body.get("task_id") or ""))})


def sched_toggle(handler, body) -> None:
    handler._json({
        "ok": _s.SCHED.toggle(str(body.get("task_id") or ""),
                           bool(body.get("enabled", True)))
    })


def sched_set_next(handler, body) -> None:
    ok = _s.SCHED.set_next(str(body.get("task_id") or ""), body.get("minutes", 0),
                        settle_only=body.get("settle_only") is True)
    handler._json({"ok": ok})


def sched_clear(handler) -> None:
    for t in list(_s.SCHED.config.get("tasks") or []):
        _s.SCHED.cancel(t["id"])
    _s.SCHED.cancel("daily_report")
    _s.SCHED.stop()
    handler._json({"ok": True})


def report_now_route(handler) -> None:
    handler._report_now()


def _report_now(handler) -> None:
    """生成今日资源汇总并推送（会触发一次截图 OCR）。"""
    try:
        text = _s.ENGINE.daily_report()
    except Exception as exc:
        handler._json({"ok": False, "error": f"生成每日汇总失败：{exc}", "text": ""})
        return
    try:
        push = _s.SCHED.push_report(text)
    except Exception as exc:
        push = {"ok": False, "detail": f"推送异常：{exc}"}
    handler._json({"ok": bool(text), "text": text, "notify": push})


def _restart_game(handler) -> None:
    _s.set_state(status="running", current="重启游戏")
    _s.emit("log", text="🔄 重启游戏…")
    try:
        rc = _s.ENGINE.run_script([str(_s.ROOT / "tools" / "restart_game.py"),
                                "--timeout", "900"], timeout=420)
        if rc != 0:
            _s.emit("log", text=f"❌ 重启游戏未完成：退出码 {rc}")
    except Exception as exc:
        _s.emit("log", text=f"❌ 重启失败：{exc}")
    finally:
        _s.set_state(status="idle", current=None)
        try:
            _s.ENGINE.read_metrics()
        except Exception:
            pass
