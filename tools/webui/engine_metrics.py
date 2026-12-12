"""引擎指标与入队闸门：资源指标读取、每日汇总、任务提交与准入、空闲判定、节点日志。"""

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





class _EngineMetrics:
    def read_metrics(self) -> dict:
        """读顶部「金币/宝石」并合并账本推算的 TP/RP。

        TP/RP 的恢复速度是固定值（TP 10 分钟 1 点、RP 2 小时 1 点），
        消耗又是我们自己的动作造成的，所以完全靠内部账本推算，不读屏；
        OCR 只负责读那两串没法推算的货币数字。
        """
        m: dict = {}
        best: dict = {}
        cur_blocks: list[str] = []          # 初始化：OCR 一次都没成功过也不会 UnboundLocalError
        attempt = 0
        for attempt in range(4):
            try:
                cur_blocks = self._ocr_blocks(_s.ROI_CURRENCY, scale=2)
                money = [b.replace(" ", "") for b in cur_blocks if _s._MONEY.match(b.replace(" ", ""))]
                if money:
                    best["coin"] = money[0]
                if len(money) >= 2:
                    best["jewel"] = money[-1]
                if "coin" in best and "jewel" in best:
                    break
                time.sleep(0.3)
            except Exception as exc:
                if not best:
                    best["error"] = str(exc)
                time.sleep(0.3)
        m = {"coin": best.get("coin", "-"), "jewel": best.get("jewel", "-"),
             "at": time.strftime("%H:%M:%S"), "raw": {"cur": cur_blocks if attempt else []}}
        if best.get("error"):
            m["error"] = best["error"]
        # TP/RP 来自账本
        m = self.recover_fields(m, {})
        with _s.STATE_LOCK:
            _s.STATE["metrics"] = m
        self._record_daily(m)
        _s.emit("metrics", metrics=m)
        return m

    # -- 每日资源快照（用于「每天汇总获得/结余」推送） --
    DAILY_FILE = (_s.ROOT / "_debug/resource_daily.json")

    @staticmethod
    def _num(v) -> int | None:
        try:
            return int(str(v).replace(",", ""))
        except Exception:
            return None

    def _record_daily(self, m: dict) -> None:
        """记录当天第一条与最新一条资源，供每日汇总推送用。"""
        try:
            today = time.strftime("%Y-%m-%d")
            data = {}
            if self.DAILY_FILE.exists():
                data = json.loads(self.DAILY_FILE.read_text(encoding="utf-8"))
            cur = {
                "coin": self._num(m.get("coin")),
                "jewel": self._num(m.get("jewel")),
                "tp": self._num((m.get("tp") or "").split("/")[0]),
                "rp": self._num((m.get("rp") or "").split("/")[0]),
            }
            day = data.setdefault(today, {})
            if "first" not in day:
                day["first"] = cur
            day["last"] = cur
            day["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            # 只保留最近 7 天
            for k in sorted(data)[:-7]:
                data.pop(k, None)
            self.DAILY_FILE.parent.mkdir(parents=True, exist_ok=True)
            self.DAILY_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            if not getattr(self, "_warned_daily", False):
                self._warned_daily = True
                getattr(self, "emit_log", print)(
                    f"⚠️ 每日资源快照没落盘（今天汇总会缺数）："
                    f"{self.DAILY_FILE}｜{type(exc).__name__}: {exc}")

    def daily_report(self) -> str:
        """生成今天的资源汇总文案（获得多少 / 现在多少）。"""
        m = self.read_metrics()
        today = time.strftime("%Y-%m-%d")
        try:
            data = json.loads(self.DAILY_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        day = data.get(today) or {}
        first, last = day.get("first") or {}, day.get("last") or {}

        def d(key):
            a, b = first.get(key), last.get(key)
            if a is None or b is None:
                return "-"
            diff = b - a
            return f"+{diff:,}" if diff >= 0 else f"{diff:,}"

        now = {
            "金币": m.get("coin", "-"), "宝石": m.get("jewel", "-"),
            "TP": m.get("tp", "-"), "RP": m.get("rp", "-"),
        }
        lines = [
            f"📅 {today} 资源汇总",
            f"今日获得：金币 {d('coin')}　宝石 {d('jewel')}",
            "",
            f"当前金币：{now['金币']}",
            f"当前宝石：{now['宝石']}",
            f"当前 TP：{now['TP']}　RP：{now['RP']}",
        ]
        return "\n".join(lines)

    # -- 任务执行 --
    def submit(self, tasks: list[str], pre: bool = True, source: str = "") -> str | bool:
        """提交任务，成功返回 job_id（调度器用它精确判定完成），失败返回 False。"""
        job_id = uuid.uuid4().hex[:12]
        return self._admit_job({"id": job_id, "tasks": list(tasks), "pre": pre, "source": source})

    def _script_running(self) -> bool:
        """Unknown process status stays busy; only a proven exit releases it."""
        proc = getattr(self, "_script_process", None)
        if proc is None:
            return False
        try:
            return proc.poll() is None
        except Exception:
            return True

    def _admit_job(self, job: dict) -> str | bool:
        """排队至收尾整个区间只有一个准入者，与空闲判断共用状态锁。"""
        with _s.STATE_LOCK:
            if (self.worker.is_alive() is False
                    or self._shutdown_marked
                    or getattr(self, "_catalog_session", None) is not None
                    or _s.STATE["status"] in ("running", "stopping")
                    or self.task_queue.unfinished_tasks != 0
                    or getattr(self, "_tour_rotation_owner", None) is not None
                    or self._script_running()):
                return False
            self.stop_flag.clear()
            self._stop_pushed = False
            self.task_queue.put_nowait(job)
            return job["id"]

    def is_idle(self) -> bool:
        """调度器用：没有任务在跑（异常也算空闲，好让调度继续）。"""
        with _s.STATE_LOCK:
            return (_s.STATE["status"] in ("idle", "error")
                    and getattr(self, "_catalog_session", None) is None
                    and self.task_queue.unfinished_tasks == 0
                    and getattr(self, "_tour_rotation_owner", None) is None
                    and not self._script_running())

    def clear_running_state(self) -> None:
        """停止时立刻清掉界面上的「运行中」，不等引擎慢慢收尾。

        引擎线程若还在跑，可能把 status 再写回 running；所以这里把状态设成
        stopping，收尾逻辑会把它改回 idle。任务结果仍会正常写入 last。
        """
        with _s.STATE_LOCK:
            if _s.STATE["status"] == "running":
                _s.STATE["status"] = "stopping"
            _s.STATE["current"] = None
            _s.STATE["queue"] = []
        try:
            if self.tasker is not None:
                self.tasker.post_stop()
        except Exception:
            pass
        _s.emit("state", status="stopping", current=None)

    def last_result(self) -> dict | None:
        with _s.STATE_LOCK:
            return dict(_s.STATE["last"]) if _s.STATE.get("last") else None

    def cached_metrics(self) -> dict:
        """只读取上一次资源识别的缓存，绝不触发截图/OCR（调度器 drain 模式用）。"""
        with _s.STATE_LOCK:
            m = dict(_s.STATE.get("metrics") or {})
        m.pop("raw", None)          # 原始 OCR 文本块太大，没必要给调用方
        return m

    @staticmethod
    def _metrics_basetime(m: dict) -> datetime:
        """资源快照的采样时间（只有 HH:MM:SS，补上今天的日期；跨天则减一天）。"""
        now = datetime.now()
        try:
            t = time.strptime(str(m.get("at") or ""), "%H:%M:%S")
            dt = now.replace(hour=t.tm_hour, minute=t.tm_min, second=t.tm_sec, microsecond=0)
            if dt > now + timedelta(minutes=1):
                dt -= timedelta(days=1)
            return dt
        except Exception:
            return now

    def emit_log(self, text: str) -> None:
        _s.emit("log", text=text)

