"""剧情与指定姓名：门禁、原绑定许可、派发与结果核实。"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_WEB_DIR = str(_Path(__file__).resolve().parent)
if _WEB_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_DIR)

from datetime import timedelta
from sched_env import is_unverified_feature, now
# `_now` 与 now 同一条转发链；局部变量也叫 now 的现场改用 `now = _now()`（见 sched_device）。
from sched_env import now as _now
import json, re
from daily_race_plan import game_day
from legend_name_engine import name_binding
from legend_name_state import verify
from sched_timeline import _fmt, _parse
from story_character_route import (CharacterStoryRequest,
    character_continuation_outcome,
    character_continuation_row,
    character_state_outcome)
from story_followup import pending_story_state_request
from story_route import StoryRequest, verify_story_state_request
from story_settings import merge_story_settings
from tour_check import CHECK_ID as TOUR_CHECK_ID

def _story_dispatch_enabled(scheduler, paths, task, request=None):
    """准备前及派发前重读门禁；不能凭已排期或旧启用快照唤醒设备。"""
    if (not scheduler.running or task.get("enabled") is not True
            or is_unverified_feature("story")
            or not callable(getattr(scheduler.engine, "submit_script", None))):
        return False
    try:
        fields = merge_story_settings({}, {"story": scheduler.settings.get("story", {})})["story"]
        if fields["enabled"] is not True:
            return False
        if isinstance(request, CharacterStoryRequest):
            return fields["character"] is True
        if isinstance(request, StoryRequest):
            job, _ = verify_story_state_request(paths.web / "state", request)
            return fields.get(job.kind) is True
        return request is None
    except Exception:
        return False

def _story_open_permit(scheduler, paths, task, request):
    """同进程开播的派发瞬间父许可：门禁、原绑定与已持久化状态都须仍成立。

    与指定姓名同款：派发槽内每次复核都从 `scheduler.json` 重读，内存里被改过而
    盘上没有的「已派发」不放行；读不到就按拒绝处理。
    """
    binding = {key: getattr(request, key) for key in
               ("queue_id", "job_id", "content_sha256")}

    def enabled():
        try:
            fields = merge_story_settings({}, {"story": scheduler.settings.get("story", {})})["story"]
            # 范围按原队列当前 job 的 kind 判，不从请求三字段推断。
            job, _ = verify_story_state_request(paths.web / "state", request)
        except Exception:
            return False
        until = _parse(scheduler.config.get("maintenance_until"))
        return (scheduler.running and scheduler.config.get("scheduler_enabled") is True
                and scheduler.task("story") is task and task.get("enabled") is True
                and fields["enabled"] is True and fields.get(job.kind) is True
                and not is_unverified_feature("story")
                and (until is None or now() >= until))

    def permit(job_id):
        """调度锁内按 Worker 的**确切作业号**复核：过期、撤销、换绑、错号都 False。"""
        with scheduler.lock:
            if (not enabled() or scheduler.current is not task
                    or type(job_id) is not str or not job_id
                    or scheduler.current_job_id != job_id
                    or getattr(scheduler, "current_story_request", None) != request
                    or task.get("inflight") is not True
                    or task.get("story_followup") != binding):
                return False
            try:
                saved = json.loads(paths.cfg.read_text(encoding="utf8"))
                rows = [row for row in saved["tasks"] if row["id"] == "story"]
                return (saved.get("scheduler_enabled") is True and len(rows) == 1
                        and rows[0].get("enabled") is True and rows[0].get("inflight") is True
                        and rows[0].get("story_followup") == binding)
            except (OSError, ValueError, KeyError, TypeError):
                return False

    return permit

def _story_continuation_due(scheduler, paths, task, now):
    result = task.get("last_result") or {}
    due = _parse(task.get("next_run"))
    return (task.get("inflight") is True and result.get("status") == "partial"
            and result.get("continuation") == "queued" and due is not None and due <= now)

def _hold_story_continuation(scheduler, paths, task, *, save=True):
    result = task.get("last_result") or {}
    if result.get("continuation") in ("queued", "dispatched"):
        task["last_result"] = dict(result, continuation="held")
        scheduler._set_next_run("story", None, save=save)

def _finish_character_story(scheduler, paths, task, request, last, duration, matched):
    continuing = getattr(scheduler, "current_story_continuation", False)
    scheduler.current_story_request = None
    scheduler.current_story_continuation = False
    rc = last.get("script_rc")
    result = dict(ok=False, status="needs_review", request_kind="character_batch",
                  all_stories_complete=False, run_id=request.run_id, script_rc=rc,
                  at=_fmt(now()), duration=duration, matched=matched)
    if continuing:
        result["continuation"] = "held"
    if (scheduler.current_job_id and last.get("job_id") == scheduler.current_job_id
            and type(rc) is int and rc == 10 and last.get("ok") is False
            and last.get("stopped", False) is False and not last.get("maintenance")
            and not last.get("error_phase")):
        try:
            if continuing:
                outcome = character_continuation_outcome(paths.root, paths.web / "state", request)
                result.update(continuation="verified", continued_row=outcome["continued_row"])
            else:
                character_state_outcome(paths.root, paths.web / "state", request)
            result["status"] = "partial"
        except Exception as exc:
            scheduler._log(f"原角色批次回执未核实：{exc}", "warn")
    if (result["status"] == "partial" and not continuing
            and task.get("story_followup") is None and scheduler._story_dispatch_enabled(task, request)):
        try:
            if (CharacterStoryRequest(**task["story_character_binding"]) == request
                    and character_continuation_row(paths.root, paths.web / "state", request) is not None):
                result["continuation"] = "queued"
        except Exception as exc:
            scheduler._log(f"原角色下一行未核实：{exc}", "warn")
    task["last_result"] = result
    task["inflight"] = True
    task["consecutive_failures"] = max(1, int(task.get("consecutive_failures") or 0))
    scheduler._set_next_run("story", now() if result.get("continuation") == "queued" else None)
    if result.get("continuation") == "queued":
        scheduler._log("角色部分完成，已安排同一原请求的下一完整行")
    elif result["status"] == "partial":
        scheduler._log("角色有限批次已核实部分完成，保留原绑定")
    else:
        scheduler._log("原角色批次未核实，保留原请求且不重播", "warn")

def _legend_name_task(scheduler, paths, task):
    return (task["id"] == "daily_legend"
            and ("legend_name_binding" in task or scheduler.settings.get("daily_legend", {}).get("mode") == "name"))

def _run_legend_name_task(scheduler, paths, task):
    from legend_name_engine import name_binding

    def enabled():
        fields = scheduler.settings["daily_legend"]
        until = _parse(scheduler.config.get("maintenance_until"))
        return (scheduler.running and scheduler.config.get("scheduler_enabled") is True
                and scheduler.task("daily_legend") is task and task.get("enabled") is True
                and fields["enabled"] is True and fields["mode"] == "name"
                and fields["character_mode"] == "sequence"
                and not is_unverified_feature("daily_legend")
                and (until is None or now() >= until))

    def permit():
        with scheduler.lock:
            if (not enabled() or scheduler.current is not task or scheduler.current_job_id != job_id
                    or not job_id or task.get("inflight") is not True
                    or task.get("legend_name_binding") != binding):
                return False
            try:
                saved = json.loads(paths.cfg.read_text(encoding="utf8"))
                rows = [row for row in saved["tasks"] if row["id"] == "daily_legend"]
                return (saved.get("scheduler_enabled") is True and len(rows) == 1
                        and rows[0].get("enabled") is True and rows[0].get("inflight") is True
                        and rows[0].get("legend_name_binding") == binding)
            except (OSError, ValueError, KeyError, TypeError):
                return False

    with scheduler.lock:
        if scheduler.current is not None or task.get("inflight"):
            return
        if not enabled():
            scheduler._set_next_run("daily_legend", None, save=True)
            return
        try:
            binding = name_binding(task.get("legend_name_binding"))
            if binding["status"] != "pending":
                scheduler._set_next_run("daily_legend", None, save=True)
                return
            if not callable(getattr(scheduler.engine, "submit_legend_name", None)):
                raise ValueError("指定姓名同进程 Engine 入口不可用")
        except ValueError as exc:
            task["last_result"] = dict(ok=False, status="needs_review", script_rc=2,
                                       reason=str(exc), at=_fmt(now()))
            scheduler._set_next_run("daily_legend", None, save=True)
            scheduler._log(str(exc), "warn")
            return

        stage = task["label"]
        pending = dict(binding)
        binding["status"] = "dispatched"
        task["legend_name_binding"] = dict(binding)
        scheduler.current = task
        scheduler.current_started = now()
        scheduler.current_retries = 0
        scheduler.current_job_id = ""
        scheduler._timeout_sent = False
        scheduler._idle_since = None
        task["inflight"] = True
        scheduler._set_next_run("daily_legend", None)
        if scheduler._save_config() is False:
            scheduler.current = None
            scheduler.running = False
            scheduler._log(f"无法持久化「{stage}」的原请求派发状态", "error")
            return
        try:
            job_id = scheduler.engine.submit_legend_name(binding, scheduler_permit=permit,
                        dispatch_lock=scheduler.lock, source=f"调度:{stage}")
        except Exception as exc:
            scheduler.current = None
            scheduler._log(f"指定姓名入队结果未核实，保留原绑定：{exc}", "error")
            return
        if job_id is False:
            scheduler.current = None
            task["legend_name_binding"] = pending
            task["inflight"] = False
            scheduler._set_next_run("daily_legend", now() + timedelta(seconds=5), save=True)
            return
        if not isinstance(job_id, str) or not job_id:
            scheduler.current = None
            scheduler._log("指定姓名入队结果未核实，保留原绑定", "error")
            return
        scheduler.current_job_id = job_id
        scheduler.current_legend_name = binding
        scheduler._log(f"▶ 执行：{stage}")

def _legend_name_prefetch(scheduler, paths):
    """Verify the registered credential outside the global lock.

    Only the short settings/binding copy takes ``scheduler.lock``. The evidence
    checks then read the registered request bytes, the original pending
    evidence and the formal read-only ledger projection without holding it,
    so a status poll never repeats catalog/frame OCR or blocks the Scheduler.
    """
    with scheduler.lock:
        fields = dict(scheduler.settings.get("daily_legend") or {})
        raw = scheduler.task("daily_legend")
        if raw is None:
            return {}
        task = dict(id=raw.get("id"),
                    legend_name_binding=raw.get("legend_name_binding"),
                    legend_name_credential=raw.get("legend_name_credential"))
    if (fields.get("mode") != "name" or not fields.get("name")
            or not scheduler._legend_name_task(task)):
        return {}
    from daily_race_plan import game_day
    from legend_name_engine import name_binding
    from legend_name_state import verify

    try:
        binding = name_binding(task["legend_name_binding"])
        credential = verify(task["legend_name_credential"], today=game_day(now()),
                            name=fields["name"], binding=binding)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        return {"ok": False}
    return {"ok": True, "binding": binding,
            "name": credential["name"], "request_id": credential["request_id"]}

def _legend_name_status(scheduler, paths, task, prepared):
    """Project the registered binding without re-running original OCR.

    The credential is minted only by a fully verified registration and is
    re-checked read-only outside ``scheduler.lock``. The returned label states
    that basis, so it never claims the original frames were read again.
    """
    if not scheduler._legend_name_task(task):
        return None
    review = dict(name=None, request_id=None, phase="needs_review")
    if not prepared or prepared.get("ok") is not True:
        return review
    from legend_name_engine import name_binding

    try:
        binding = name_binding(task.get("legend_name_binding"))
    except (ValueError, TypeError, KeyError):
        return review
    if (prepared["binding"]["request_file"] != binding["request_file"]
            or prepared["binding"]["request_sha256"] != binding["request_sha256"]):
        return review
    phase = binding["status"]
    if phase == "dispatched":
        if (scheduler.current is not task or not scheduler.current_job_id or not task.get("inflight")
                or getattr(scheduler, "current_legend_name", None) != binding):
            phase = "needs_review"
    elif phase == "pending" and task.get("inflight"):
        phase = "needs_review"
    elif phase in ("selected", "not_found"):
        result = task.get("last_result") or {}
        receipt = result.get("receipt") if type(result) is dict else None
        if (task.get("inflight") or type(receipt) is not dict or result.get("status") != phase
                or receipt.get("status") != phase
                or any(receipt.get(k) != binding[k] for k in ("request_file", "request_sha256"))
                or receipt.get("submitted") is not False or receipt.get("can_submit") is not False
                or receipt.get("selected") is not (phase == "selected")
                or result.get("script_rc") != (2 if phase == "selected" else 11)
                or (phase == "selected" and not (receipt.get("detail_file") and receipt.get("detail_sha256")))):
            phase = "needs_review"
    return dict(name=prepared["name"], request_id=prepared["request_id"], phase=phase,
                basis="registered_binding", original_frames="not_rechecked")

def _schedule_story_followup(scheduler, paths, source, last):
    """只预约已有队首；统一门禁、暂停、维护和原未决均优先。调用方持lock。"""
    if (is_unverified_feature("story") or not scheduler.running or source["id"] in ("story", TOUR_CHECK_ID)
            or last.get("ok") is not True or last.get("stopped", False) is not False
            or last.get("maintenance") or source.get("inflight")
            or (source.get("last_result") or {}).get("ok") is not True
            or ("script_rc" in last and (type(last["script_rc"]) is not int or last["script_rc"] != 0))):
        return False
    story = next((t for t in scheduler.config["tasks"] if t["id"] == "story"), None)
    if (story is None or story.get("enabled") is not True or story.get("inflight")
            or story.get("next_run") is not None or story.get("story_followup") is not None
            or story.get("story_character_binding") is not None
            or story.get("consecutive_failures", 0)):
        return False
    now = _now()
    until = _parse(scheduler.config.get("maintenance_until"))
    if ((until is not None and now < until) or (now.hour == 4 and now.minute >= 55)
            or (now.hour == 5 and now.minute < 5)):
        return False
    try:
        request = pending_story_state_request(paths.web / "state", scheduler.settings)
    except Exception:
        scheduler._log("剧情待办无法核实，未预约或派发；原任务结果保留", "warn")
        return False
    if request is None:
        return False
    story["story_followup"] = {"queue_id": request.queue_id, "job_id": request.job_id,
                               "content_sha256": request.content_sha256}
    scheduler._set_next_run("story", now)
    scheduler._log("已预约原剧情待办，交原串行队列核实；不创建或重播内容", "info")
    return True
