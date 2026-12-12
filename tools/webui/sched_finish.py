"""收尾分发：按引擎结果落盘并判定成功 / 未决 / 失败。"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_WEB_DIR = str(_Path(__file__).resolve().parent)
if _WEB_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_DIR)

from datetime import timedelta
from sched_env import now
from legend_name_engine import name_binding
from legend_outcome import legend_scheduler_outcome
from sched_defs import TRAIN_TP_COST
from sched_result import _cleanup_debug_frames
from sched_timeline import (_fmt,
    _next_refresh,
    _num,
    _parse,
    _tour_rotation_clock,
    _tour_wait_time)
from story_character_route import CharacterStoryRequest
from story_route import verify_story_state_request
from tour_route import tour_state_outcome
from train_settle_evidence import finish_reconnected_train

RETRY_GAP_SECONDS = 180

def _finish(scheduler, paths, last: dict) -> None:
    # Keep clearing inflight and persisting the outcome atomic with respect
    # to all other configuration writers using this reentrant lock.
    with scheduler.lock:
        task = scheduler.current
        if task is not None and task["id"] == "train" and "train_settle_binding" in task:
            scheduler._finish_pending_train_callback(task, last)
            return
        story = next((t for t in scheduler.config["tasks"] if t["id"] == "story"), None)
        story_before = dict(story) if story is not None else None
        try:
            type(scheduler)._finish_locked(scheduler, last)
            if task is not None and scheduler._daily_test is None:
                scheduler._schedule_story_followup(task, last)
            if task is not None and scheduler._save_config() is False:
                raise RuntimeError("任务结果无法持久化")
        except Exception:
            if story is not None and task is not story:
                story.clear()
                story.update(story_before)
            if task is not None:
                task["inflight"] = True
                task["next_run"] = None
                task["consecutive_failures"] = max(int(task.get("consecutive_failures") or 0), int(task.get("max_retries") or 0) + 1)
                scheduler._save_config()
            scheduler.running = False
            raise
        # 结果已落盘，收尾才清调试画面帧；_daily_test 也照清（正是产帧最多的地方）。
        _cleanup_debug_frames(scheduler, paths)

def _finish_locked(scheduler, paths, last: dict) -> None:
    task = scheduler.current
    scheduler.current = None
    if not task:
        return
    if type(last) is not dict:
        # 收尾必须知道引擎结果：下游全是 last.get / last[...] 裸用，剧情的 followup
        # 结算更要凭 last 判定能否预约。空结果不能当「ok=False」放行（那会假降级
        # 成真实失败），所以 Fail-Fast；由 _finish 的 except 保留未决并停调度。
        raise TypeError(f"任务收尾缺少引擎结果字典：{type(last).__name__}")
    if task["id"] == "train" and task.get("phase") == "settle":
        from train_settle_evidence import finish_reconnected_train
        if finish_reconnected_train(task, last, scheduler.current_job_id, scheduler.current_started, paths.root / "_debug"):
            result = task["last_result"]
            scheduler._log(f"育成重登后只读归档，保留原计数：{result['settled_at']}" if result["ok"]
                      else f"育成重登后保留未决：{result['reason']}")
            return
    if task["id"] == "nationwide_tour" and scheduler._archive_reconnected_tour(task, last):
        return
    task["inflight"] = False
    dur = int((now() - scheduler.current_started).total_seconds()) if scheduler.current_started else 0
    stopped = bool(last.get("stopped"))
    ok = bool(last.get("ok"))
    matched = int(last.get("matched") or 0)
    require = bool(task.get("require_match"))
    # Best-effort is appropriate only for optional collection tasks. A
    # failed train/arena script must never advance its state or debit RP.
    soft_ok = (not require) and not stopped and task.get("id") not in ("train", "arena")
    tid = task["id"]

    name_binding = getattr(scheduler, "current_legend_name", None) if tid == "daily_legend" else None
    if name_binding is not None:
        scheduler.current_legend_name = None
        receipt = last.get("legend_name_receipt")
        if type(receipt) is not dict:
            receipt = {}
        rc = last.get("script_rc")
        status = "needs_review"
        if (last.get("job_id") == scheduler.current_job_id and scheduler.current_job_id
                and last.get("ok") is False and last.get("stopped") is False
                and type(rc) is int and task.get("legend_name_binding") == name_binding
                and all(receipt.get(key) == name_binding[key]
                        for key in ("request_file", "request_sha256"))
                and receipt.get("submitted") is False and receipt.get("can_submit") is False):
            if (rc == 2 and receipt.get("status") == "selected" and receipt.get("selected") is True
                    and receipt.get("detail_file") and receipt.get("detail_sha256")):
                status = "selected"
            elif rc == 11 and receipt.get("status") == "not_found" and receipt.get("selected") is False:
                status = "not_found"
        if task.get("legend_name_binding") == name_binding:
            task["legend_name_binding"] = dict(name_binding, status=status)
        task["last_result"] = dict(ok=False, status=status, script_rc=rc,
            at=_fmt(now()), duration=dur, matched=matched,
            receipt=receipt if receipt.get("status") == status else None)
        task["inflight"] = status == "needs_review"
        task["consecutive_failures"] = max(1, int(task.get("consecutive_failures") or 0))
        scheduler._set_next_run(tid, None)
        scheduler._log({"selected": "指定姓名选卡详情已核实，保留赛事待办",
                   "not_found": "指定姓名原目录无目标，暂停排期",
                   "needs_review": "指定姓名原请求待核，暂停排期"}[status], "info" if status == "selected" else "warn")
        return

    if last.get("error_phase") in ("loading_timeout", "game_exit", "checkpoint_failed", "connection_pending") and not stopped:
        phase = last["error_phase"]
        task["inflight"] = True
        # [TRAIN_TP_COST] 只在按下确认框那一刻输出：把它带进未决，等于记住
        # 「已经按下确认、但投递结果没核实」这笔钱，供接管时补记一次。
        # 结算阶段不花 TP，故只在 start 阶段记。
        # 上一跳同样是未决时要把它带过来：重试往往还没走到确认框就再次断线
        # （加载超时/检查点），本次 train_tp_cost 为空，直接覆盖就把那笔钱
        # 抹掉了 —— 接管看不到它，账本从此一直虚高。带下来不会重复扣：
        # 真开起新一局（rc0）走的是另一条路，不看 tp_pending。
        prev = task.get("last_result") or {}
        carried = (prev.get("tp_pending")
                   if prev.get("status") == "connection_pending" else None)
        fresh = last.get("train_tp_cost")
        task["last_result"] = {"ok": False, "status": phase,
            "at": _fmt(now()), "duration": dur, "matched": matched,
            "paused_seconds": last["paused_seconds"],
            "recovery_error": last.get("recovery_error"),
            "tp_pending": ((fresh or carried)
                           if tid == "train" and scheduler._train_phase(task) == "start"
                           else None)}
        task["consecutive_failures"] = max(int(task.get("consecutive_failures") or 0),
                                           int(task.get("max_retries") or 0) + 1)
        scheduler._set_next_run(tid, None)
        if scheduler._daily_test is None:
            scheduler._record_run(task, ok=False, dur=dur, reason=phase)
        recovery = "引擎重进主页完成" if not last.get("recovery_error") else "重进主页失败：" + last["recovery_error"]
        reason = {"game_exit": "游戏退出到系统桌面", "checkpoint_failed": "检查点三次未达"}.get(phase, "连续加载满10分钟")
        if phase == "connection_pending":
            scheduler._log(f"⏸ {task['label']}连线中断，原操作待核：{last.get('recovery_error') or last.get('error')}", "warn")
            return
        scheduler._log(f"⏸ {task['label']}{reason}，{recovery}；保留原未决并跳过本任务", "warn")
        return

    if tid == "story":
        request = getattr(scheduler, "current_story_request", None)
        if isinstance(request, CharacterStoryRequest):
            scheduler._finish_character_story(task, request, last, dur, matched)
            return
        success = False
        try:
            job, actions = verify_story_state_request(paths.web / "state", request)
            rc = last.get("script_rc")
            success = (type(rc) is int and rc == 0 and last.get("ok") is True
                and last.get("stopped", False) is False and not last.get("maintenance")
                and job.state == "completed" and bool(actions)
                and all(a.state == "verified" for a in actions))
        except Exception:
            pass
        task["last_result"] = {"ok": success, "status": "completed" if success else "needs_review",
            "request_kind": "legacy_episode",
            "job_id": getattr(request, "job_id", None), "at": _fmt(now()),
            "duration": dur, "matched": matched}
        task["inflight"] = not success
        task["consecutive_failures"] = 0 if success else max(1, int(task.get("consecutive_failures") or 0))
        scheduler._set_next_run(tid, None)
        scheduler.current_story_request = None
        if success:
            task.pop("story_followup", None)
        scheduler._log("原剧情完整动作链已独立核领归档，不自动开播下一篇" if success else
                  "原剧情未核实，保留原执行，不重播或重复领奖", "info" if success else "warn")
        return

    if tid == "nationwide_tour":
        request = getattr(scheduler, "current_tour_request", None)
        outcome = None
        try:
            candidate = tour_state_outcome(paths.web / "state", request, now=_tour_rotation_clock())
            rc = last.get("script_rc")
            if (last.get("stopped", False) is False and not last.get("maintenance")
                    and type(rc) is int
                    and ((rc == 0 and last.get("ok") is True and candidate["status"] == "completed")
                         or (rc == 10 and last.get("ok") is False and candidate["status"] == "waiting"))):
                outcome = candidate
        except Exception:
            pass
        success = outcome is not None
        task["last_result"] = {"ok": success, "status": outcome["status"] if success else "needs_review",
            "job_id": getattr(request, "job_id", None), "at": _fmt(now()),
            "duration": dur, "matched": matched, "script_rc": last.get("script_rc")}
        task["inflight"] = not success
        task["consecutive_failures"] = 0 if success else max(1, int(task.get("consecutive_failures") or 0))
        active = scheduler._tour_dispatch_enabled(task)
        scheduler._set_next_run(tid, _tour_wait_time(outcome) if success and active and outcome["status"] == "waiting" else None)
        if success and outcome["status"] == "completed":
            task.pop("tour_binding", None)
            # 归档返回后再交回串行挑选；下一轮仍须新观察及实时门禁。
            if active and scheduler._tour_rotation_available():
                scheduler._set_next_run(tid, now())
        scheduler.current_tour_request = None
        scheduler._log("巡演原批次已核实等待或归档，让出设备" if success else
                  "巡演原批次未核实，不自动重放开始或领取", "info" if success else "warn")
        return

    if tid == "monthly_shop":
        # 唯一派发路径是受信预览作业：结果只认原 Worker 回执，不看脚本返回码。
        receipt = last.get("shop_preview_receipt")
        receipt = receipt if type(receipt) is dict else {}
        settled = (receipt.get("status") in ("prepared", "already_planned")
                   and last.get("stopped", False) is False
                   and receipt.get("job_id") == scheduler.current_job_id
                   and receipt.get("payments") == 0 and receipt.get("can_submit") is False
                   and receipt.get("submit_calls") == 0)
        # 作业已结束：不留无主作业号（孤立 job_id 就是无主标记）。
        task.pop("job_id", None)
        task["last_result"] = {"ok": settled,
            "status": receipt.get("status") if settled else "needs_review",
            "operation_id": receipt.get("operation_id"),
            "plan_sha256": receipt.get("plan_sha256") if settled else None,
            "reason": None if settled else (receipt.get("reason") or "受信预览未给出已准备回执"),
            "at": _fmt(now()), "duration": dur, "matched": matched}
        task["inflight"] = not settled
        task["consecutive_failures"] = 0 if settled else max(1, int(task.get("consecutive_failures") or 0))
        scheduler._set_next_run(tid, None)
        scheduler.current_shop_request = None
        scheduler._log("受信预览已准备；调度不派发付款，等显式入口" if settled else
                  "受信预览未核实，保留执行标记且不自动重付", "info" if settled else "warn")
        return

    if last.get("maintenance") and not stopped and scheduler._daily_test is None:
        until = now() + timedelta(hours=8)
        scheduler.config["maintenance_until"] = _fmt(until)
        for pending in scheduler.config["tasks"]:
            due = _parse(pending.get("next_run"))
            if pending is task or (pending.get("enabled", True) and due is not None and due < until):
                scheduler._set_next_run(pending["id"], until)
        scheduler._log(f"游戏维护中，自动任务延后至 {_fmt(until)} 再试", "warn")
        return

    if tid in ("daily_race", "daily_legend"):
        # 每日票券脚本不走尽力成功、通用断线重试或任务后续调用。
        if tid == "daily_legend":
            try:
                from ..legend_outcome import legend_scheduler_outcome
            except ImportError:
                from legend_outcome import legend_scheduler_outcome
            outcome = legend_scheduler_outcome(last.get("script_rc"),
                ok=last.get("ok"),stopped=last.get("stopped",False))
            done = outcome in ("completed", "quota_exhausted")
            task["last_result"] = {"ok": done, "status": outcome, "at": _fmt(now()),
                                   "duration": dur, "matched": matched}
            task["inflight"] = outcome == "needs_review"
            task["consecutive_failures"] = 0 if done else max(1, int(task.get("consecutive_failures") or 0))
            scheduler._set_next_run(tid, _next_refresh(now(), 5) if done else None)
            messages = {"completed": "每日传奇赛果已核实，预约下个05:00",
                "quota_exhausted": "每日传奇次数已用完，预约下个05:00；不计新增赛果",
                "no_target": "每日传奇完整扫描无目标，暂停等待配置处理；未参赛",
                "needs_review": "每日传奇未核实，保留执行标记且不自动重试"}
            scheduler._log(messages[outcome], "info" if done else "warn")
            return
        success = ok and not stopped and type(last.get("script_rc")) is int and last["script_rc"] == 0
        task["last_result"] = {"ok": success, "at": _fmt(now()),
                               "duration": dur, "matched": matched}
        task["inflight"] = not success
        task["consecutive_failures"] = 0 if success else max(1, int(task.get("consecutive_failures") or 0))
        scheduler._set_next_run(tid, _next_refresh(now(), 5) if success and scheduler._daily_test is None else None)
        label = "每日竞赛" if tid == "daily_race" else "每日传奇"
        scheduler._log(label + (("单次测试已结束" if scheduler._daily_test is not None else "已结束，预约下个05:00") if success else
                  "未核实，保留执行标记且不自动重试"), "info" if success else "warn")
        return

    scheduler._apply_rp_dialog_calibration(tid)
    observed_cost = last.get("train_tp_cost")
    if tid == "train" and scheduler._train_phase(task) == "start" and observed_cost in (15, 30):
        scheduler.config["train_tp_cost"] = observed_cost
        if ok and not stopped:
            task["tp_cost"] = observed_cost
    if tid == "train" and scheduler._train_phase(task) == "start" and last.get("script_rc") == 8 and not stopped:
        # Only the explicit TP-insufficient dialog uses rc8; unsafe screens
        # and ambiguous submissions retain the normal pause protection.
        task["consecutive_failures"] = 0
        scheduler._set_next_run(tid, now() + timedelta(minutes=10), save=True)
        scheduler._log("⏳ 育成正常TP不足，已拒绝恢复道具，10分钟后按实际费用重新检查")
        return

    if tid == "train" and scheduler._train_phase(task) == "start" and last.get("script_rc") == 6 and not stopped:
        # rc6 = 这一局本来就在跑。若上次停在「确认已按下、结果未核实」，那么
        # 眼下看到育成在跑就证明那笔确认确实生效了：接管不重复扣的是「另开一局」
        # 的那一笔，这一笔必须补记，否则账本会一直少一笔、越拖越虚高。
        # 只认 tp_pending 字段、不限定上一次的 status：这个字段只在「确认已按下、
        # 投递未核实」时写过，后续接二连三的断线会把它带着走（status 会被改成
        # loading_timeout 之类），钱还是同一笔。补记后本次结果覆盖掉该字段，
        # 所以再接管一次也不会重扣。
        prev = task.get("last_result") or {}
        resumed_cost = prev.get("tp_pending")
        with scheduler.lock:
            task["last_result"] = {"ok": True, "at": _fmt(now()), "duration": dur, "matched": matched}
            task["consecutive_failures"] = 0
            if resumed_cost in (15, 30):
                task["tp_cost"] = resumed_cost
                task["tp_start_confirmed"] = True
        if resumed_cost in (15, 30):
            scheduler._consume(tp=resumed_cost, why="接管补记上次已确认未核实的 TP")
        scheduler._after_train_success(task, dur, matched, resumed=True)
        if resumed_cost in (15, 30):
            # resumed=True 会把 started_at 留空、把 tp_start_confirmed 打回 False；
            # 那笔钱已核实，要留证据给结算记账，故在其后复位（开始时刻仍不臆造）。
            with scheduler.lock:
                task["tp_start_confirmed"] = True
                scheduler._save_config()
        return

    if tid == "train" and scheduler._train_phase(task) == "start" and last.get("script_rc") == 7 and not stopped:
        with scheduler.lock:
            task["phase"] = "settle"
            task["started_at"] = None
            task["tp_start_confirmed"] = False
            task["consecutive_failures"] = 0
            task["settle_due"] = _fmt(now())
            scheduler._set_next_run(tid, now() + timedelta(seconds=5), save=True)
        scheduler._log("⏭ 检测到已有育成待结算，交给结算脚本，不重复扣 TP")
        return

    if last.get("script_rc") == 4 and not stopped:
        if tid == "train" and scheduler._train_phase(task) == "start":
            task["consecutive_failures"] = max(1, int(task.get("consecutive_failures") or 0))
            scheduler._set_next_run(tid, None, save=True)
            scheduler._log("⏸ 育成开局未完成，资源与画面状态需检查，暂停自动重试", "warn")
            return
        if tid == "arena":
            # RP 不够：按恢复速度预约下一次（每 2 小时 1 点，已在设置里）
            mins = int(_num(scheduler.settings.get("rp_recover_minutes")) or 120)
            scheduler._log(f"⏳ 「{task['label']}」RP 不足，按恢复时间排到 {mins} 分钟后再试", "warn")
            with scheduler.lock:
                scheduler._set_next_run(tid, now() + timedelta(minutes=mins), save=True)
            return
        scheduler._log(f"⏳ 「{task['label']}」还没到结算时机，5 分钟后再试", "warn")
        with scheduler.lock:
            scheduler._set_next_run(tid, now() + timedelta(minutes=5), save=True)
        return

    if tid not in ("arena", "train") and not stopped and not (ok or soft_ok) and scheduler._device_just_lost():
        # 设备断开（模拟器被关/崩了）不是任务本身的问题：别算失败、别烧重试次数
        scheduler._log(f"⏸ 「{task['label']}」因设备断开暂停，2 分钟后重试", "warn")
        with scheduler.lock:
            scheduler._set_next_run(tid, now() + timedelta(minutes=2), save=True)
        return

    if stopped and tid in ("arena", "train"):
        with scheduler.lock:
            task["consecutive_failures"] = max(1, int(task.get("consecutive_failures") or 0))
            scheduler._set_next_run(tid, None, save=True)
        scheduler._log(f"⏹ {task['label']}中止，执行状态未知，暂停等待检查", "warn")
        return

    if stopped:
        scheduler._log(f"⏹ 已中止：{task['label']}（任务保留在队列里）", "warn")
        with scheduler.lock:
            # 留 2 分钟缓冲，避免手动停止后立刻又跑起来
            scheduler._set_next_run(tid, now() + timedelta(minutes=2), save=True)
        return

    if ok or soft_ok:
        stage_label = task["label"]
        if tid == "train":
            stage_label = "育成 · 结算" if scheduler._train_phase(task) == "settle" else "育成"
        scheduler._log(
            f"✅ 完成：{stage_label}（{dur}s，{matched} 节点）"
            if ok else
            f"✅ 完成：{stage_label}（{dur}s，尽力而为任务，未完成也继续）"
        )
        with scheduler.lock:
            task["last_result"] = {"ok": True, "at": _fmt(now()),
                                   "duration": dur, "matched": matched}
            task["consecutive_failures"] = 0
        # 1) 育成：两阶段状态机（开始 → 等 50 分钟 → 结算 → 计数 → 下一次/收工）
        if tid == "train":
            address = last.get("train_settle_address")
            settlement_address = (address if last.get("script_rc") == 0 and last.get("ok") is True
                                  and scheduler.current_job_id and last.get("job_id") == scheduler.current_job_id
                                  and isinstance(address, str) and address else None)
            scheduler._after_train_success(task, dur, matched, settlement_address=settlement_address)
        # 2) 竞技场：按模式接着打 / 预约下一点
        if tid == "arena":
            scheduler._consume(rp=1, why="竞技场一场")
            scheduler._after_arena_success(task)
        # 3) 后续调用
        for c in task.get("calls") or []:
            scheduler.call_task(c["task_id"], scheduler._call_delay(task, c),
                           why=f"{task['label']} 完成")
        # 4) 自身重复（如日常每天一次）
        repeat = _num(task.get("delay_after_success_minutes")) or 0
        with scheduler.lock:
            if repeat > 0 and tid != "train":
                scheduler._set_next_run(tid, now() + timedelta(minutes=repeat))
            scheduler._save_config()
        return

    # 失败重试
    # 2026-11-03 21:07→23:23 事故：每次派发都会把 scheduler.current_retries 清零（见上面
    # dispatch 入口），于是 max_retries=1 变成"永远可以重试 1 次"，
    # 再加上 next_run 排成 now()（零间隔），结算任务每 35 秒重跑一次，
    # 空转 2 小时 15 分、刷了 200 多条日志。改用**任务自身的 consecutive_failures**
    # 计数（不会被清零），并且重试必须有间隔。
    # An arena failure may happen after the game consumed RP. Re-running
    # blindly can spend a second RP while the ledger still shows the first.
    max_retry = 0 if tid in ("arena", "train") else int(task.get("max_retries") or 0)
    # 注意用 `or 0`：state 里 consecutive_failures 可能是 None（旧字段没写），
    # int(None) 会抛 TypeError，重试路径整段失效（2026-11-03 23:37 实证）。
    tries = int(task.get("consecutive_failures") or 0)
    if tries < max_retry:
        scheduler._log(
            f"⚠️ 「{task['label']}」未完成（{dur}s），重试 "
            f"{tries + 1}/{max_retry}", "warn"
        )
        with scheduler.lock:
            task["last_result"] = {"ok": False, "at": _fmt(now()),
                                   "duration": dur, "matched": matched}
            task["consecutive_failures"] = tries + 1
            # 别零间隔重跑：同一个坏前提再撞一次不会有不同结果
            scheduler._set_next_run(tid, now() + timedelta(seconds=RETRY_GAP_SECONDS),
                               save=True)
        return

    fails = int(task.get("consecutive_failures", 0)) + 1
    reason = str(last.get("error") or "").strip()
    if not reason:
        reason = "未匹配到目标节点" if require else "任务未成功完成"
    # 育成失败也要留档：只记成功局的话，统计页永远是 100% 成功率，看不出问题。
    # 结算失败尤其重要——那意味着 15 TP 可能白花了（开局时已经扣过）。
    if tid == "train":
        scheduler._record_run(task, ok=False, dur=dur, reason=reason)
    with scheduler.lock:
        task["consecutive_failures"] = fails
        task["last_result"] = {"ok": False, "at": _fmt(now()),
                               "duration": dur, "matched": matched,
                               "reason": reason}
        if tid == "arena" and scheduler.settings.get("arena_mode") == "count":
            task["arena_remaining"] = int(scheduler.settings.get("arena_count") or 1)
        # The configured retry budget is exhausted; pause this task until inspected.
        scheduler._set_next_run(tid, None)
        scheduler._save_config()
    scheduler._log(
        f"❌ 「{task['label']}」连续失败 {fails} 次，已暂停自动重试，需检查后再运行",
        "error",
    )
    # 最终失败 → 通知
    if scheduler.settings["notify"].get("on_failure"):
        extra = f"\n（已连续失败 {fails} 次，请手动检查）" if fails >= 3 else ""
        scheduler.notify(
            "❌ 任务失败",
            f"「{task['label']}」执行失败（{dur}s，{matched} 节点）。\n"
            f"原因：{reason}{extra}",
        )
