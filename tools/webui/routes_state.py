"""状态类只读路由：/api/state、/api/tasks、/api/runs 与实时截图。"""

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
from .http_common import (_query_int, _placeholder_jpeg)

_s = _shared.SRV

# 任务载荷缓存（(mtime, payload)）：`tasks_payload` 用 `global` 改写它，必须在本模块
# 落地一份——它原来是 server 的模块全局，搬过来后不重建就是 NameError。
_INTERFACE_PAYLOAD: "tuple[int, dict] | None" = None


# -- 载荷 --
def tasks_payload(self) -> dict:
    global _INTERFACE_PAYLOAD
    mtime = _s.INTERFACE.stat().st_mtime_ns
    if _INTERFACE_PAYLOAD is not None and _INTERFACE_PAYLOAD[0] == mtime:
        return _INTERFACE_PAYLOAD[1]
    itf = json.loads(_s.INTERFACE.read_text(encoding="utf-8"))
    groups = {g["name"]: g.get("label", g["name"]) for g in itf.get("group", [])}
    tasks = []
    for t in itf.get("task", []):
        tasks.append({
            "name": t["name"],
            "label": t.get("label", t["name"]),
            "entry": t.get("entry", ""),
            "description": t.get("description", ""),
            "groups": t.get("group", []),
            "default_check": bool(t.get("default_check", False)),
        })
    presets = [
        {"id": "reward", "label": "领取奖励", "tasks": ["日常_领取礼物", "日常_领取任务奖励"], "pre": True},
        {"id": "battle1", "label": "竞技场 1 场（1 RP）", "tasks": ["竞技场_单场"], "pre": True},
        {"id": "train", "label": "育成（开始+结算）", "tasks": ["培育_一键", "培育_结算"], "pre": True},
    ]
    payload = {"groups": groups, "tasks": tasks, "presets": presets}
    _INTERFACE_PAYLOAD = (mtime, payload)
    return payload


def runs_payload(handler, path: str = "") -> dict:
    """GET /api/runs → ``{"ok": true, "runs": [...], "stats": {...}}``。

    只读：不点屏幕、不发请求、不碰账本。``runs`` 来自 ``runs.load(limit)``（新的在前），
    ``stats`` 来自 ``runs.stats(days)``。留档模块缺失/读坏时给空数据而不是 500 ——
    卡片显示「还没有育成记录」，育成链和别的接口照常。
    """
    qs = path.split("?", 1)[1] if "?" in path else ""
    limit = _query_int(qs, "limit", 5, 1, 50)
    days = _query_int(qs, "days", 7, 1, 90)
    # 留档模块只存在于 server 上（import runs 那一段），现场取，别在本模块再 import 一份。
    runs = _s._RUNS
    if runs is None:
        return {"ok": True, "runs": [], "stats": {}}
    with _s.RUNS_LOCK:
        try:
            rows, agg = runs.snapshot(limit, days)
        except Exception as exc:
            _s.emit("log", text=f"⚠️ 读取育成留档失败：{exc}")
            return {"ok": False, "runs": [], "stats": {}, "error": str(exc)}
    # 留档模块的返回值也当外部输入看：类型不对就降级，别把前端渲染搞崩
    return {
        "ok": True,
        "runs": rows if isinstance(rows, list) else [],
        "stats": agg if isinstance(agg, dict) else {},
    }


def state_payload(handler) -> dict:
    with _s.STATE_LOCK:
        st = dict(_s.STATE)
    loading = _s.ENGINE.loading_snapshot()
    st["loading"] = {**loading, "error": str(loading["error"]) if loading["error"] is not None else None}
    try:
        with _s.ENGINE.device_borrow():
            st["game_alive"] = _s.ENGINE.game_alive()
    except _s.DeviceAccessClosed:
        # 关停中不再新开设备访问；状态端点仍给出结构化回执，不抛给客户端。
        st["game_alive"] = False
        st["closing"] = True
    # 这次体检可能刚写进「设备配置不可用」、也可能刚把它收回：这三个字段按最新值给，
    # 否则页面要多等一轮 2 秒的轮询才看得见，恰好是「配置没了」最难解释的那几秒。
    # 用 get：抽这几个方法跑的单测只给 STATE 里它关心的键，缺键不该炸。
    with _s.STATE_LOCK:
        for key in ("status", "last_error", "config_error"):
            st[key] = _s.STATE.get(key)
    st["engine_worker_alive"] = _s.ENGINE.worker.is_alive()
    try:
        st["metrics"] = _s.ENGINE.recover_fields(st.get("metrics") or {}, _s.SCHED.settings)
    except Exception:
        pass
    try:
        size = _s.ENGINE.screen_size(cached_only=True)
        st["screen"] = list(size) if size is not None else None
    except Exception:
        st["screen"] = None
    try:
        st["sched"] = _s.SCHED.snapshot()
    except Exception as exc:
        st["sched"] = {"error": str(exc)}
    return st


def tasks_route(handler) -> None:
    handler._json(handler.tasks_payload())


def state_route(handler) -> None:
    handler._json(handler.state_payload())


def shot_png(handler) -> None:
    try:
        with _s.ENGINE.device_borrow():
            data = _s.ENGINE.screenshot()
        handler.send_response(200)
        handler.send_header("Content-Type", "image/jpeg")
        handler.send_header("Content-Length", str(len(data)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(data)
        return
    except _s.DeviceAccessClosed as exc:
        return handler._json({"ok": False, "error": str(exc)}, 503)
    except Exception as exc:
        # R9-A2：截图失败不再伪装成 HTTP 200 正常画面。占位图保留
        # （前端 <img> 仍能显示原因），但状态码与标记让调用方与回归
        # 用例能区分「已知帧」和「占位」。
        data = _placeholder_jpeg(f"截图失败: {exc}"[:60])
        handler.send_response(503)
        handler.send_header("Content-Type", "image/jpeg")
        handler.send_header("Content-Length", str(len(data)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-MaaUma-Placeholder", "1")
        handler.end_headers()
        handler.wfile.write(data)


def runs_route(handler) -> None:
    # 只读：育成留档（?limit=5&days=7）。参数非法不报错，按默认值给数据
    handler._json(handler.runs_payload(handler.path))
