"""全国巡演：轮换观察、原批次核实与归档。"""
from __future__ import annotations

from tour_route import (select_tour_state_request,
    tour_state_outcome,
    verify_tour_execution_source,
    verify_tour_state_request)
import sys as _sys
from pathlib import Path as _Path

_WEB_DIR = str(_Path(__file__).resolve().parent)
if _WEB_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_DIR)

from datetime import datetime
from sched_env import is_unverified_feature, now
# `_now` 是 now 的同一条转发链，专给「局部变量也叫 now」的现场用：
from sched_env import now as _now
import threading, time
from contextlib import ExitStack, contextmanager
from daily_race_plan import game_day
from dataclasses import asdict
from nationwide_tour import TourStore
from sched_timeline import _fmt, _parse, _tour_rotation_clock, _tour_wait_time
from tour_configuration import read_tour_configuration
from tour_rotation import next_tour_request
from tour_rotation_observer import observe_tour_rotation
from tour_route import (TourRequest,
    tour_state_outcome,
    verify_tour_execution_source,
    verify_tour_state_request)
from tour_settings import merge_tour_settings
from tour_venue_start import TourVenueStartStore

def _tour_dispatch_enabled(scheduler, paths, task):
    """原请求也须服从实时门禁；等待期间不持设备或猜默认时长。"""
    if (not scheduler.running or task.get("enabled") is not True
            or is_unverified_feature("nationwide_tour")
            or not callable(getattr(scheduler.engine, "submit_script", None))):
        return False
    try:
        fields = merge_tour_settings({}, {
            "nationwide_tour": scheduler.settings.get("nationwide_tour", {})})
        return fields["nationwide_tour"]["enabled"] is True
    except Exception:
        return False

def tour_rotation_configuration(scheduler, paths, predecessor):
    """读取原归档来源中的规则和正式巡演设置。"""
    try:
        from tools.tour_configuration import read_tour_configuration
    except ImportError:
        from tour_configuration import read_tour_configuration
    archived = verify_tour_execution_source(paths.web / "state", predecessor)
    return read_tour_configuration(paths.cfg, archived["rules"])

def _tour_rotation_available(scheduler, paths):
    return callable(getattr(type(scheduler.engine), "tour_rotation_observer", None))

def _next_tour_request(scheduler, paths, task):
    """父 Engine 持设备租约直到观察与规划核验完成。"""
    from contextlib import ExitStack, contextmanager
    from daily_race_plan import game_day
    try:
        from tools.tour_rotation import next_tour_request
        from tools.tour_rotation_observer import observe_tour_rotation
    except ImportError:
        from tour_rotation import next_tour_request
        from tour_rotation_observer import observe_tour_rotation
    if not scheduler._tour_rotation_available():
        return None
    state_root = paths.web / "state"
    directory = paths.root / "_research" / "feature-evidence" / "tour_rotation"
    clock = _tour_rotation_clock
    rotation_day = game_day(clock())
    session_ready = stop_lock = None
    with scheduler.lock:
        if getattr(scheduler, "_tour_rotation_cancel", None) is not None:
            return None
        cancelled = scheduler._tour_rotation_cancel = threading.Event()

    def guard():
        with scheduler.lock:
            now = clock()
            maintenance_until = _parse(scheduler.config.get("maintenance_until"))
            return (not cancelled.is_set() and scheduler.current is None
                    and not task.get("inflight") and scheduler._tour_dispatch_enabled(task)
                    and game_day(now) == rotation_day
                    and (maintenance_until is None
                         or now.astimezone().replace(tzinfo=None) >= maintenance_until))

    def commit_guard():
        return guard() and (session_ready is None or session_ready() is True)

    @contextmanager
    def commit_lock():
        with scheduler.lock, stop_lock:
            yield

    try:
        with ExitStack() as session:
            def observe(predecessor):
                nonlocal session_ready, stop_lock
                nav, session_ready, owner, stop_lock = session.enter_context(
                    scheduler.engine.tour_rotation_observer(directory=directory, guard=guard, clock=clock,
                                                       dispatch_lock=scheduler.lock))
                return observe_tour_rotation(predecessor, state_root=state_root, nav=nav,
                    directory=directory, guard=session_ready, serial_owner=owner, clock=clock)

            return next_tour_request(state_root, read_configuration=scheduler.tour_rotation_configuration,
                read_observation=observe, guard=commit_guard, clock=clock, commit_lock=commit_lock())
    finally:
        with scheduler.lock:
            scheduler._tour_rotation_cancel = None

def _verify_partial_tour_restore(scheduler, paths, request, progress, now):
    state_root = paths.web / "state"
    states = tuple(venue.state for venue in progress.venues)
    running = states.count("running")
    verified = getattr(scheduler.engine, "verify_tour_partial_resume", None)
    if (progress.job.plan.venue_mode != "sequential" or not 0 < running < len(states)
            or states != ("running",) * running + ("planned",) * (len(states) - running)
            or any(v.actual_end_at is None or v.actual_end_at <= now for v in progress.venues[:running])
            or not callable(verified)):
        raise ValueError("原部分开始批次缺少同槽续段凭据")
    source = verify_tour_execution_source(state_root, request)
    if verified(state_root, request, progress, source, now) is not True:
        raise ValueError("原部分开始批次同槽续段未核实")

def _restore_tour_task(scheduler, paths, task):
    """仅凭持久原绑定恢复；缺身份不可改选其他批次，未知动作仍由原账本核对。"""
    if scheduler.current is not None or not scheduler._tour_dispatch_enabled(task):
        return
    try:
        if scheduler.engine.is_idle() is not True:
            return
        request = TourRequest(**task["tour_binding"]).validate()
        now = _tour_rotation_clock()
        outcome = tour_state_outcome(paths.web / "state", request, now=now)
        if outcome["status"] != "completed":
            progress = verify_tour_state_request(paths.web / "state", request)
            if any(v.state not in ("running", "due_unclaimed", "claim_uncertain", "completed")
                   or v.actual_end_at is None for v in progress.venues):
                scheduler._verify_partial_tour_restore(request, progress, now)
                outcome["status"] = "resume_ready"
            else:
                verify_tour_execution_source(paths.web / "state", request)
        task["inflight"] = False
        task["consecutive_failures"] = 0
        task["last_result"] = {"ok": outcome["status"] in ("waiting", "completed"),
            "status": outcome["status"], "job_id": request.job_id, "at": _fmt(_now())}
        if outcome["status"] == "completed":
            task.pop("tour_binding", None)
            due = _now() if scheduler._tour_rotation_available() else None
        else:
            due = _tour_wait_time(outcome) if outcome["status"] == "waiting" else _now()
        # 维护窗口中已经顺延的预约不能被总开关提前；到期由原_pick串行挑选。
        previous = _parse(task.get("next_run"))
        scheduler._set_next_run(task["id"], max(due, previous) if due and previous else due)
    except Exception:
        task["inflight"] = True
        scheduler._set_next_run(task["id"], None)
        scheduler._log("原巡演绑定或来源无法核实，保留未决，不改选批次", "warn")

def _archive_reconnected_tour(scheduler, paths, task, last):
    """仅接续已核实领取后的本地归档。调用方持调度锁。"""
    # Engine 的 79 也用于未知后继。仅这条父执行器回执表示已退出并重登主页。
    home = "已重登主页；原执行器已退出，保留原任务待核"
    recovery = last.get("recovery_error")
    request = getattr(scheduler, "current_tour_request", None)
    ts = last.get("ts")
    if (last.get("error_phase") != "connection_pending" or last.get("script_rc") != 79
            or last.get("ok") is not False or last.get("stopped") is not False
            or last.get("maintenance") or (recovery if recovery is not None else last.get("error")) != home
            or not scheduler.current_job_id or last.get("job_id") != scheduler.current_job_id
            or not isinstance(request, TourRequest) or task.get("tour_binding") != asdict(request)
            or task.get("inflight") is not True or scheduler.current_started is None
            or type(ts) not in (float, int) or not scheduler.current_started.timestamp() <= ts):
        return False

    def permitted():
        until = _parse(scheduler.config.get("maintenance_until"))
        return (scheduler._tour_dispatch_enabled(task) and scheduler.config.get("scheduler_enabled") is True
                and (until is None or now() >= until) and scheduler.engine.is_idle() is True
                and scheduler.engine.stop_flag.is_set() is False and 0 <= time.time() - ts < 30)

    if not permitted():
        return False
    root = paths.web / "state"
    try:
        progress = verify_tour_state_request(root, request)
        if (progress.job.state != "start_intent" or not progress.venues
                or not all(v.state == "completed" for v in progress.venues)
                or progress.job.updated_at.timestamp() > ts):
            return False
        verify_tour_execution_source(root, request)
        if not permitted():
            return False
        venues = TourVenueStartStore(TourStore(root / "tour.sqlite3"))
        venues.archive_completed(progress, now=datetime.fromtimestamp(time.time()).astimezone())
        if verify_tour_state_request(root, request).job.state != "completed":
            return False
    except Exception as exc:
        scheduler._log(f"巡演重登后未能核实原批次归档：{exc}", "warn")
        return False

    task["last_result"] = {"ok": True, "status": "completed", "job_id": request.job_id,
                           "at": _fmt(now()), "recovered_from": "connection_pending"}
    task["inflight"] = False
    task["consecutive_failures"] = 0
    task.pop("tour_binding")
    scheduler.current_tour_request = None
    scheduler._set_next_run(task["id"], now() if scheduler._tour_rotation_available() else None)
    scheduler._log("重登后已按原巡演逐场领取回执归档")
    return True


def _prepare_tour(scheduler, paths, task: dict):
    tid = task["id"]
    with scheduler.lock:
        if scheduler.current is not None or task.get("inflight") or not scheduler._tour_dispatch_enabled(task):
            return False, None
    observing = False
    try:
        binding = task.get("tour_binding")
        tour_request = (TourRequest(**binding).validate() if binding is not None else
                        select_tour_state_request(paths.web / "state"))
        if tour_request is None:
            observing = True
            tour_request = scheduler._next_tour_request(task)
        outcome = (tour_state_outcome(paths.web / "state", tour_request, now=_tour_rotation_clock())
                   if tour_request is not None else None)
        if outcome is not None and outcome["status"] != "completed":
            if (task.get("last_result") or {}).get("status") == "resume_ready":
                scheduler._verify_partial_tour_restore(tour_request,
                    verify_tour_state_request(paths.web / "state", tour_request),
                    _tour_rotation_clock())
            else:
                verify_tour_execution_source(paths.web / "state", tour_request)
        if tour_request is not None:
            with scheduler.lock:
                if scheduler.current is not None or task.get("inflight") or not scheduler._tour_dispatch_enabled(task):
                    return False, None
                task["tour_binding"] = dict(ledger_id=tour_request.ledger_id,
                    job_id=tour_request.job_id, plan_sha256=tour_request.plan_sha256)
    except Exception as exc:
        with scheduler.lock:
            if not scheduler._tour_dispatch_enabled(task):
                return False, None
            task["inflight"] = not observing or tour_request is not None
            task["last_result"] = {"ok": False, "status": "needs_review", "at": _fmt(now())}
            scheduler._set_next_run(tid, None, save=True)
        scheduler._log(f"巡演原批次或轮换证据无法核实：{exc}", "warn")
        return False, None
    if outcome is None or outcome["status"] in ("waiting", "completed"):
        with scheduler.lock:
            if scheduler.current is not None or not scheduler._tour_dispatch_enabled(task):
                return False, None
            task["inflight"] = False
            task["consecutive_failures"] = 0
            task["last_result"] = {"ok": outcome is not None,
                "status": outcome["status"] if outcome else "no_pending", "at": _fmt(now())}
            if outcome and outcome["status"] == "completed":
                task.pop("tour_binding", None)
            due = None
            if outcome and outcome["status"] == "waiting":
                due = _tour_wait_time(outcome)
            elif outcome and scheduler._tour_rotation_available():
                due = now()
            scheduler._set_next_run(tid, due, save=True)
        if outcome is None:
            scheduler._log("当前没有可派发的巡演逐场批次")
        elif outcome["status"] == "waiting":
            scheduler._log("巡演按原实际结束时间等待")
        return False, None
    return True, tour_request
