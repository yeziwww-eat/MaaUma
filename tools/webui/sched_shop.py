"""月度商店：受信预览作业的同源许可。"""
from __future__ import annotations

from sched_env import now
from sched_timeline import _fmt
from shop_route import select_state_request, verify_state_request
def _shop_preview_plan():
    try:
        from tools import shop_preview_plan as module
    except ImportError:
        import shop_preview_plan as module
    return module

import sys as _sys
from pathlib import Path as _Path

_WEB_DIR = str(_Path(__file__).resolve().parent)
if _WEB_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_DIR)

import json
from pathlib import Path

def _shop_preview_permit(scheduler, paths, tid: str, job_id: str):
    """同源许可：调度配置里 must 仍是这一个作业号、仍 inflight、仍 enabled。

    返回一个零参可调用；作业体在每次采帧前调用它。调用时重新读盘，
    因此 `cancel()` / 停止标志 / 作业号被替换都会让它返回 False。
    """

    def permit() -> bool:
        with scheduler.lock:
            if not scheduler.running:
                return False
            if scheduler.current is None or scheduler.current.get("id") != tid:
                return False
            if scheduler.current.get("job_id") != job_id:
                return False
            try:
                raw = json.loads(Path(paths.cfg).read_text(encoding="utf8"))
            except (OSError, UnicodeError, ValueError):
                return False
            rows = [t for t in (raw.get("tasks") or [])
                    if isinstance(t, dict) and t.get("id") == tid]
            if len(rows) != 1:
                return False
            entry = rows[0]
            return (entry.get("enabled") is True
                    and entry.get("inflight") is True
                    and entry.get("job_id") == job_id)

    return permit


def _prepare_shop(scheduler, paths, task: dict):
    tid = task["id"]

    if tid == "monthly_shop":
        try:
            shop_request = select_state_request(paths.web / "state")
        except Exception:
            with scheduler.lock:
                task["inflight"] = True
                task["last_result"] = {"ok": False, "status": "needs_review", "at": _fmt(now())}
                scheduler._set_next_run(tid, None, save=True)
            scheduler._log("商店原账本无法核实，保留现场，不创建付款", "warn")
            return False, None, None
        if shop_request is None:
            # 只读识别持久准备请求：不建根、不写账本、不碰设备。
            try:
                shop_preview = _shop_preview_plan().inspect(paths.web / "state")
            except Exception as exc:
                with scheduler.lock:
                    task["inflight"] = True
                    task["last_result"] = {"ok": False, "status": "needs_review",
                                           "at": _fmt(now())}
                    scheduler._set_next_run(tid, None, save=True)
                scheduler._log(f"商店持久准备请求无法核实，保留现场：{exc}", "warn")
                return False, None, None
            if shop_preview["status"] != _shop_preview_plan().STATUS_NEEDS:
                with scheduler.lock:
                    task["inflight"] = False
                    task["last_result"] = {"ok": False, "status": shop_preview["status"],
                                           "at": _fmt(now())}
                    scheduler._set_next_run(tid, None, save=True)
                scheduler._log("持久准备请求：" + shop_preview["status"] + "；不派发设备", "info")
                return False, None, None
            scheduler._log("账本只有持久准备请求；占位后派发受信预览作业", "info")
    if tid == "monthly_shop" and shop_request is not None:
        # 已准备态：调度侧零作业。原付款只走显式入口（`shop_run.py` / `run_shop`），
        # 这里不占 current、不落 inflight/job_id，也不派发任何子进程。
        with scheduler.lock:
            try:
                operation = verify_state_request(paths.web / "state", shop_request)
            except Exception as exc:
                task["inflight"] = True
                task["last_result"] = {"ok": False, "status": "needs_review", "at": _fmt(now())}
                scheduler._set_next_run(tid, None, save=True)
                scheduler._log(f"商店显式原请求无法核实，保留现场：{exc}", "warn")
                return False, None, None
            task.pop("job_id", None)
            if operation.state != "prepared":
                # 钱可能已经出去了：绝不自动重放，也不落任何作业。
                task["inflight"] = True
                task["last_result"] = {"ok": False, "status": "needs_review",
                                       "operation_id": operation.operation_id,
                                       "operation_state": operation.state, "at": _fmt(now())}
                scheduler._set_next_run(tid, None, save=True)
                scheduler._log(f"商店原付款阶段为 {operation.state}，保留执行标记且不自动重付", "warn")
                return False, None, None
            task["inflight"] = False
            task["last_result"] = {"ok": True, "status": "prepared_awaiting_explicit_submit",
                                   "operation_id": operation.operation_id,
                                   "plan_sha256": shop_request.plan_sha256,
                                   "at": _fmt(now())}
            scheduler._set_next_run(tid, None, save=True)
        scheduler._log("商店已有已准备计划：自动调度不派发任何作业，付款须走显式入口", "info")
        return False, None, None
    return True, shop_request, shop_preview
