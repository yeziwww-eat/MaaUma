"""时间轴与下次运行（NextRun）计算：时间解析与格式化、游戏日、每日汇总排期。"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_WEB_DIR = str(_Path(__file__).resolve().parent)
if _WEB_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_DIR)

from datetime import datetime, timedelta
from sched_env import is_unverified_feature, now
import re

FMT = "%Y-%m-%d %H:%M:%S"
_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _tour_rotation_clock():
    # SQLite preserves microseconds, including when the next check follows a commit immediately.
    return datetime.now().astimezone()
def _tour_wait_time(outcome):
    """原实际结束时间转换为本地预约，亚秒向上取整，不改账本时间。"""
    due = datetime.fromisoformat(outcome["next_check_at"]).astimezone().replace(tzinfo=None)
    return due.replace(microsecond=0) + (timedelta(seconds=1) if due.microsecond else timedelta())
def _now() -> datetime:
    return datetime.now().replace(microsecond=0)
def _parse(s) -> datetime | None:
    if not s or not isinstance(s, str):
        return None
    try:
        return datetime.strptime(s, FMT)
    except Exception:
        return None
def _fmt(dt: datetime | None) -> str | None:
    return dt.strftime(FMT) if dt else None

def _game_day(now: datetime, hour: int = 5) -> str:
    """游戏「日」：以凌晨 hour 点为分界（游戏每日 05:00 刷新）。

    例：03:30 属于前一天，05:00 之后属于当天。
    """
    d = now if now.hour >= hour else now - timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def _next_refresh(now: datetime, hour: int = 5) -> datetime:
    """下一个刷新时刻（默认05:00，严格晚于now）。"""
    today = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    return today if today > now else today + timedelta(days=1)


def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _norm_hhmm(v) -> str | None:
    """把 "7:05"/"07:05" 规范成 "07:05"；非法返回 None。"""
    if not isinstance(v, str):
        return None
    m = _HHMM.match(v.strip())
    if not m:
        return None
    return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"

def _next_at_hhmm(scheduler, paths, hhmm) -> datetime | None:
    v = _norm_hhmm(hhmm)
    if not v:
        return None
    h, m = (int(x) for x in v.split(":"))
    current = now()
    target = current.replace(hour=h, minute=m, second=0)
    if target <= current:
        target += timedelta(days=1)
    return target

def _next_daily_time(scheduler, paths) -> datetime:
    hhmm = _norm_hhmm((scheduler.settings.get("notify") or {}).get("daily_time")) or "23:00"
    h, m = (int(x) for x in hhmm.split(":"))
    current = now()
    target = current.replace(hour=h, minute=m, second=0)
    if target <= current:
        target += timedelta(days=1)
    return target

def _parse_daily_next(scheduler, paths) -> datetime | None:
    return _parse(scheduler.config.get("daily_report_next"))

def _rearm_daily_report(scheduler, paths, log: bool = True) -> None:
    with scheduler.lock:
        if not scheduler._daily_report_enabled():
            scheduler.config["daily_report_next"] = None
            return
        if scheduler._parse_daily_next() is None:
            when = scheduler._next_daily_time()
            scheduler.config["daily_report_next"] = _fmt(when)
            if log:
                scheduler._log(f"⏰ 每日资源汇总已排期：{when.strftime('%m-%d %H:%M')}")

def _daily_due(scheduler, paths) -> bool:
    if not scheduler._daily_report_enabled():
        return False
    nxt = scheduler._parse_daily_next()
    return nxt is not None and nxt <= now()

def _daily_report_row(scheduler, paths, now: datetime) -> dict:
    from sched_defs import DAILY_REPORT_HELP, DAILY_REPORT_ID, DAILY_REPORT_LABEL
    nxt = scheduler._parse_daily_next() if scheduler._daily_report_enabled() else None
    row = {
        "id": DAILY_REPORT_ID,
        "label": DAILY_REPORT_LABEL,
        "help": DAILY_REPORT_HELP,
        "entries": [],
        "enabled": scheduler._daily_report_enabled(),
        "next_run": _fmt(nxt),
        "calls": [],
        "kind": "internal",
        "runnable": scheduler._daily_report_enabled(),
        "last_result": None,
    }
    if nxt is not None and row["enabled"]:
        if nxt <= now:
            row["overdue"] = int((now - nxt).total_seconds())
        else:
            row["in_seconds"] = int((nxt - now).total_seconds())
    return row

def _next_run(scheduler, paths, tid: str) -> datetime | None:
    t = scheduler.task(tid)
    return _parse(t.get("next_run")) if t else None

def _set_next_run(scheduler, paths, tid: str, when: datetime | None, save: bool = False) -> None:
    t = scheduler.task(tid)
    if t:
        t["next_run"] = _fmt(when)
    if save:
        scheduler._save_config()

def _has_pending(scheduler, paths) -> bool:
    current = now()
    if scheduler._daily_due():
        return True
    return any(
        t.get("enabled", True) and (nxt := _parse(t.get("next_run"))) and nxt <= current
        for t in scheduler.config["tasks"]
    )

def _has_any_armed(scheduler, paths) -> bool:
    return bool(scheduler._parse_daily_next()) or any(
        t.get("enabled", True) and _parse(t.get("next_run"))
        for t in scheduler.config["tasks"]
    )

def _has_future_work(scheduler, paths) -> bool:
    """还有没有未来会到点的任务（没任务就没必要一直开着模拟器等）。"""
    with scheduler.lock:
        if scheduler._daily_report_enabled() and scheduler._parse_daily_next():
            return True
        return any(not is_unverified_feature(t['id']) and t.get("enabled", True) and _parse(t.get("next_run"))
                   for t in scheduler.config["tasks"])
