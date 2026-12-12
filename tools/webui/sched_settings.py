"""设置与快照载荷：训练脚本表、设置读写、失败清零、对外快照。"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_WEB_DIR = str(_Path(__file__).resolve().parent)
if _WEB_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_DIR)

from sched_env import is_unverified_feature, now, validate_daily_selection
# `_now` 与 now 同一条转发链；局部变量也叫 now 的现场改用 `now = _now()`（见 sched_device）。
from sched_env import now as _now
import json
from feature_runtime import feature_status
from sched_defs import TRAIN_MODES, TRAIN_SCRIPTS, _merge_dict
from sched_timeline import _fmt, _parse

def train_scripts(scheduler, paths) -> list[dict]:
    return [dict(x) for x in TRAIN_SCRIPTS]

def train_modes(scheduler, paths) -> list[dict]:
    return [dict(x) for x in TRAIN_MODES]

def settings_payload(scheduler, paths) -> dict:
    return {
        "settings": json.loads(json.dumps(scheduler.settings)),
        "notify_providers": scheduler.notify_providers(),
        "train_scripts": scheduler.train_scripts(),
        "train_modes": scheduler.train_modes(),
    }

def update_settings(scheduler, paths, patch) -> dict:
    """先完整验证嵌套差量，再原子保存；返回已落盘设置。"""
    with scheduler.lock:
        if not isinstance(patch, dict):
            raise ValueError("settings: 必须是对象")
        old = scheduler.settings
        old_daily_time = old["notify"].get("daily_time")
        old_on_daily = bool(old["notify"].get("on_daily"))
        new = _merge_dict(old, patch)
        if scheduler._daily_test is None:
            validate_daily_selection(new, patch)
        else:
            validate_daily_selection(new, patch, catalog_reader=scheduler._daily_test.read_catalog)
        # 非法新设置不能连带修改旧设置或汇总排期；落盘失败也不能回传保存成功。
        old_config = scheduler.config
        candidate = dict(old_config)
        candidate["settings"] = new
        scheduler.config = candidate
        try:
            # 每日汇总排期跟随设置变化，沿用原有计算规则。
            if not new["notify"].get("on_daily"):
                candidate["daily_report_next"] = None
            elif (not old_on_daily) or new["notify"].get("daily_time") != old_daily_time:
                candidate["daily_report_next"] = _fmt(scheduler._next_daily_time())
            if not scheduler._save_config():
                raise OSError("保存设置失败；原设置未改变")
        except Exception:
            scheduler.config = old_config
            raise
    scheduler._log(f"设置已更新（竞技场 {new['arena_mode']} / 通知{'开' if new['notify']['enabled'] else '关'}）")
    return json.loads(json.dumps(new))

def reset_failures(scheduler, paths, tid: str) -> None:
    t = scheduler.task(tid)
    if t:
        with scheduler.lock:
            t["consecutive_failures"] = 0
            scheduler._save_config()

def snapshot(scheduler, paths) -> dict:
    now = _now()
    legend_name = scheduler._legend_name_prefetch()
    with scheduler.lock:
        pending, waiting, rows = [], [], []
        for t in scheduler.config["tasks"]:
            nxt = _parse(t.get("next_run"))
            row = {
                "id": t["id"],
                "label": t["label"],
                "help": t.get("help", ""),
                "entries": t.get("entries", []),
                "enabled": bool(t.get("enabled", True)),
                "next_run": _fmt(nxt),
                "last_result": t.get("last_result"),
                "calls": t.get("calls") or [],
                "kind": "feature" if t.get("runner_kind") == "feature" else "engine",
                "runnable": not is_unverified_feature(t['id']) and bool(t.get("enabled", True)),
                "blocked_reason": t.get('help', '') if is_unverified_feature(t['id']) else None,
            }
            if t["id"] == "arena":
                row["mode"] = scheduler.settings.get("arena_mode")
                row["arena_remaining"] = int(t.get("arena_remaining") or 0)
            if t["id"] == "train":
                row["mode"] = scheduler._train_mode()
                row["phase"] = scheduler._train_phase(t)
                row["done_today"] = int(t.get("done_today") or 0)
                row["quota"] = scheduler._train_quota()
                row["settle_due"] = t.get("settle_due")
            if t["id"] == "daily_legend":
                row["legend_name_request"] = scheduler._legend_name_status(t, legend_name)
                last = row["last_result"]
                if scheduler._legend_name_task(t) or (type(last) is dict and "receipt" in last):
                    row["last_result"] = None
            rows.append(row)
            if not row['runnable'] or not row["enabled"] or nxt is None:
                continue
            if nxt <= now:
                row["overdue"] = int((now - nxt).total_seconds())
                pending.append(row)
            else:
                row["in_seconds"] = int((nxt - now).total_seconds())
                waiting.append(row)

        tour_check = scheduler._tour_check_row(now)
        rows.append(tour_check)
        if tour_check['enabled'] and tour_check['next_run']:
            (pending if 'overdue' in tour_check else waiting).append(tour_check)

        dr = scheduler._daily_report_row(now)
        rows.append(dr)
        if dr["enabled"] and dr["next_run"]:
            if dr.get("overdue") is not None:
                pending.append(dr)
            else:
                waiting.append(dr)

        pending.sort(key=lambda r: r.get("next_run") or "")
        waiting.sort(key=lambda r: r.get("next_run") or "")
        cur = None
        if scheduler.current:
            cur = {
                "id": scheduler.current.get("id", ""),
                "label": scheduler.current.get("label", ""),
                "entries": scheduler.current.get("entries", []),
                "elapsed": int((now - scheduler.current_started).total_seconds())
                if scheduler.current_started else 0,
                "timeout": scheduler.current.get("timeout", 600),
                "retries_left": max(
                    0, int(scheduler.current.get("max_retries", 0)) - scheduler.current_retries
                ),
            }
        running = scheduler.running
        idle = cur is None and not pending and not running
    return {
        "running": running,
        "current": cur,
        "maintenance_until": _fmt(until) if (until := _parse(scheduler.config.get("maintenance_until"))) and now < until else None,
        "pending": pending,     # 到点待执行 = 队列
        "waiting": waiting,     # 未来计划
        "idle": idle,
        "features": feature_status(scheduler.settings, state_root=paths.web / 'state',
                                   story_task=next((row for row in rows if row['id'] == 'story'), None)),
        "tasks": rows,
        "settings": json.loads(json.dumps(scheduler.settings)),
        "notify_providers": scheduler.notify_providers(),
        "train_scripts": scheduler.train_scripts(),
        "train_modes": scheduler.train_modes(),
        "events": scheduler.events[-40:],
    }

# ------------------------------------------------------------------ 空闲省电 / 任务前拉起
IDLE_RELEASE_SEC = 180          # 空闲满 3 分钟才释放（避免任务间隙反复开关模拟器）
