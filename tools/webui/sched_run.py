"""任务派发：门禁复核、占位落盘与引擎提交。"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_WEB_DIR = str(_Path(__file__).resolve().parent)
if _WEB_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_DIR)

from datetime import timedelta
from sched_env import is_unverified_feature, now
import json, uuid
from daily_race_plan import game_day
from legend_pending_admission import require_no_pending_original
from legend_run import PENDING_DIRECTORIES as LEGEND_PENDING_DIRECTORIES
from sched_defs import TRAIN_TP_COST
from sched_shop import _shop_preview_plan
from sched_timeline import _fmt, _game_day, _num, _tour_rotation_clock, _tour_wait_time
from shop_route import select_state_request, verify_state_request
from story_character_route import (CharacterStoryRequest,
    character_continuation_row,
    claim_character_continuation,
    claim_character_state_request,
    select_character_state_request,
    verify_character_state_request)
from story_queue import StoryQueue
from story_route import (StoryRequest,
    select_story_state_request,
    verify_story_request,
    verify_story_state_request)
from story_verified_store import load_verified_story_target, verified_story_target_path
try:                                     # 包身份（import tools.webui.sched_run / webui.server）
    from tools import shop_preview_plan as module
except ImportError:                      # 脚本身份（python tools/webui/server.py，只有 tools/ 在 path 上）
    import shop_preview_plan as module
from tour_check import CHECK_ID as TOUR_CHECK_ID
from tour_route import (TourRequest,
    select_tour_state_request,
    tour_state_outcome,
    verify_tour_execution_source,
    verify_tour_state_request)

def _run_task(scheduler, paths, task: dict) -> None:
    tid = task["id"]
    daily_test = scheduler._daily_test is not None and tid == "daily_race"
    if scheduler._daily_test is not None and (not daily_test or task is not scheduler.task(tid)
                                         or task.get("inflight") or not task.get("enabled")):
        return
    if tid == TOUR_CHECK_ID:
        return scheduler._run_tour_check()
    if is_unverified_feature(tid) and not daily_test:
        scheduler._log("⏸ 新功能执行适配未验证，保留配置且禁止设备动作", "warn")
        return
    if scheduler._legend_name_task(task):
        return scheduler._run_legend_name_task(task)
    story_request = None
    story_continuation = False
    if tid == "story":
        with scheduler.lock:
            previous_story = task.get("last_result") or {}
            story_continuation = scheduler._story_continuation_due(task, now())
            if scheduler.current is not None or (task.get("inflight") and not story_continuation):
                scheduler._log("原剧情执行中或未决，保留身份且拒绝重入", "warn")
                return
            if not scheduler._story_dispatch_enabled(task):
                if story_continuation:
                    scheduler._hold_story_continuation(task)
                scheduler._log("剧情任务、范围或正式脚本门禁关闭，不唤醒设备", "warn")
                return
        try:
            binding = task.get("story_followup")
            saved_binding = task.get("story_character_binding")
            if story_continuation:
                if binding is not None or saved_binding is None:
                    raise ValueError("续角缺少唯一原角色绑定")
                story_request = CharacterStoryRequest(**saved_binding).validate()
                if story_request.revision != 2 or story_request.run_id != previous_story.get("run_id"):
                    raise ValueError("续角与原角色执行身份不符")
            elif binding is not None and saved_binding is not None:
                raise ValueError("旧逐话和角色绑定同时存在，保留两者待核")
            elif binding is not None:
                if type(binding) is not dict:
                    raise ValueError("剧情衔接绑定非法")
                story_request = StoryRequest(**binding).validate()
                verify_story_state_request(paths.web / "state", story_request)
            elif saved_binding is not None:
                # 显式角色身份绝不降级为另一个旧请求；旧未决仍由清单核验阻断。
                story_request = CharacterStoryRequest(**saved_binding).validate()
            else:
                # 无显式绑定时，旧逐话只按原身份接续，绝不自动迁移。
                story_request = select_story_state_request(paths.web / "state")
                if story_request is None:
                    story_request = select_character_state_request(paths.web / "state")
            if isinstance(story_request, CharacterStoryRequest) and not story_continuation:
                verify_character_state_request(paths.root, paths.web / "state", story_request)
                if story_request.revision != 1:
                    raise ValueError("原角色批次已派发，禁止自动重派")
        except Exception:
            with scheduler.lock:
                task["inflight"] = True
                task["last_result"] = {"ok": False, "status": "needs_review", "at": _fmt(now())}
                scheduler._set_next_run(tid, None, save=True)
            scheduler._log("原剧情队列无法核实，不重播或开播其他篇章", "warn")
            return
        if story_request is None:
            with scheduler.lock:
                task["inflight"] = False
                task["last_result"] = {"ok": False, "status": "no_pending", "at": _fmt(now())}
                scheduler._set_next_run(tid, None, save=True)
            scheduler._log("没有剧情原待办，不创建或启动设备", "info")
            return
        if not scheduler._story_dispatch_enabled(task, story_request):
            with scheduler.lock:
                if story_continuation and task.get("last_result") is previous_story:
                    scheduler._hold_story_continuation(task)
            scheduler._log("原剧情所属范围未启用或身份已变化，不唤醒设备", "warn")
            return


        if type(story_request) is StoryRequest:
            # P6 唤醒前核验：持久已核目标是只读判据（缺失 / free 未显式 True /
            # 与原队列 job·内容·队首不一致），任一不成立就在 `_ensure_awake()`
            # 之前退出。已落盘的 inflight 与 next_run 按原有「无法核实」语义处理，
            # 不清已存在的未决标记，也不动原队列。
            try:
                wake_queue = StoryQueue(paths.web / "state" / "story.sqlite3")
                verify_story_request(wake_queue, story_request)
                load_verified_story_target(
                    verified_story_target_path(wake_queue, story_request),
                    wake_queue, story_request)
            except Exception as exc:
                with scheduler.lock:
                    task["inflight"] = True
                    task["last_result"] = {"ok": False, "status": "needs_review",
                                           "at": _fmt(now())}
                    scheduler._set_next_run(tid, None, save=True)
                scheduler._log(f"原剧情持久目标未通过唤醒前核验，不唤醒设备：{exc}", "warn")
                return
    tour_request = None
    if tid == "nationwide_tour":
        ok, tour_request = scheduler._prepare_tour(task)
        if not ok:
            return
    shop_request = None
    shop_preview = None
    preview_queued = False
    if tid == "monthly_shop":
        ok, shop_request, shop_preview = scheduler._prepare_shop(task)
        if not ok:
            return
    if tid == "train" and task.get("settle_only") and scheduler._train_phase(task) != "settle":
        with scheduler.lock:
            scheduler._set_next_run(tid, None)
        scheduler._log("⏸ 仅恢复结算：拒绝启动新育成", "warn")
        return
    # 竞技场 drain 模式：RP=0 不点游戏，直接排下一场
    if tid == "arena" and scheduler._arena_drain_skip():
        return
    # 资源门槛：不够就别开跑，避免白白失败一次（也避免误消耗）
    # 育成的「结算」阶段不再花 TP（开局时已扣），只有 start 阶段才检查
    if tid == "train" and scheduler._train_phase(task) == "start":
        if not scheduler._resource_ok("tp", scheduler.config.get("train_tp_cost", TRAIN_TP_COST), task):
            return
    if tid == "arena" and not scheduler._resource_ok("rp", 1, task):
        return
    entries = scheduler._train_entries(task) if tid == "train" else task.get("entries", [])
    phase = scheduler._train_phase(task) if tid == "train" else ""
    stage = "育成 · 结算" if phase == "settle" else task["label"]
    # 育成「开始」用状态机脚本导航（pipeline 链点 10 多屏太脆，中途失手整轮报废）
    # 竞技场也从旧 JSON 管线（OCR+盲点试探）切到识图脚本 arena.py
    use_script = (tid == "train" and phase in ("start", "settle")) or tid in ("arena", "daily_race", "daily_legend", "monthly_shop", "nationwide_tour", "story")
    # 先把 current 占上，再去做「拉模拟器」这种可能长达几分钟的准备工作。
    # 否则用户在这段时间里点停止是拦不住的，停止后仍会 submit（育成会白花 15 TP）。
    with scheduler.lock:
        if tid == "train" and scheduler._train_settle_pending(task):
            scheduler._log("⏸ 原育成结算未决，拒绝派发", "warn")
            return
        if tid == "daily_legend" and not scheduler._legend_name_task(task):
            try:
                from legend_pending_admission import require_no_pending_original
                admission = require_no_pending_original(LEGEND_PENDING_DIRECTORIES)
            except Exception as exc:
                scheduler._log(f"原传奇未决，暂不派发 {stage}：{exc}", "warn")
                scheduler._set_next_run(tid, now() + timedelta(minutes=5), save=True)
                return
            if isinstance(admission, dict) and admission.get("verdict") == "source_missing":
                # 放行不等于结案：证据源缺失只说明本运行根没有可核对的原局证据，
                # 必须与「原局已结束」区分开记录，同一设备仍须传入 live398 证据源复核。
                scheduler._log(f"原传奇证据源缺失（未确认原局已结束），按空白发行包放行 {stage}："
                          f"{admission.get('missing')}", "warn")
        if tid == "nationwide_tour":
            if scheduler.current is not None or task.get("inflight") or not scheduler._tour_dispatch_enabled(task):
                return
        if tid == "story":
            # 选择请求期间可能发生停止或另一调用占位，须在锁内复核。
            if scheduler.current is not None or not scheduler._story_dispatch_enabled(task, story_request):
                return
            if story_continuation:
                if (task.get("last_result") is not previous_story
                        or not scheduler._story_continuation_due(task, now())):
                    return
                try:
                    if (task.get("story_followup") is not None
                            or CharacterStoryRequest(**task["story_character_binding"]) != story_request):
                        raise ValueError("续角绑定已变化")
                    if not claim_character_continuation(paths.root, paths.web / "state", story_request):
                        scheduler._hold_story_continuation(task, save=False)
                        return
                except Exception as exc:
                    scheduler._hold_story_continuation(task)
                    scheduler._log(f"原角色续角暂停待核：{exc}", "warn")
                    return
                task["last_result"] = dict(previous_story, continuation="dispatched")
            elif task.get("inflight"):
                return
            if isinstance(story_request, StoryRequest):
                task["story_followup"] = {
                    key: getattr(story_request, key) for key in
                    ("queue_id", "job_id", "content_sha256")}
        scheduler.current = task
        scheduler.current_shop_request = shop_request
        scheduler.current_tour_request = tour_request
        scheduler.current_story_request = story_request
        if tid == "story":
            scheduler.current_story_continuation = story_continuation
            scheduler.current_job_id = ""
        scheduler.current_started = now()
        scheduler.current_retries = 0
        scheduler._timeout_sent = False
        scheduler._idle_since = None
        scheduler._set_next_run(tid, None)     # 清掉 next_run，避免重复挑中
        task["inflight"] = True
        if scheduler._save_config() is False:
            scheduler.current = None
            scheduler.running = False
            scheduler._log(f"❌ 无法持久化「{stage}」执行标记，停止调度以避免重复执行", "error")
            return

    # 空闲时可能已经把模拟器/游戏关掉了：先把模拟器拉起来（游戏由引擎的 ensure_game 负责）
    if not daily_test and not scheduler._ensure_awake():
        with scheduler.lock:
            if not scheduler.running or scheduler.current is not task:
                return
            scheduler.current = None
            if story_continuation:
                scheduler._hold_story_continuation(task)
                scheduler._log("模拟器未就绪，原角色续角暂停待核", "warn")
                return
            task["inflight"] = False
            scheduler._set_next_run(tid, now() + timedelta(minutes=2), save=True)
        scheduler._log(f"⚠️ 模拟器没拉起来，「{stage}」2 分钟后再试", "warn")
        return

    # 准备工作期间用户可能已经按了停止：这里必须放弃提交，不能让任务偷偷跑起来
    with scheduler.lock:
        if not scheduler.running or scheduler.current is not task:
            scheduler._log(f"⏹ 已在准备阶段停止，「{stage}」不再提交", "warn")
            if scheduler.current is task:
                scheduler.current = None
            return
    scheduler._log(f"▶ 执行：{stage}")
    pre = bool(scheduler.settings.get("pre_goto_main", True))
    try:
        if use_script and hasattr(scheduler.engine, "submit_script"):
            # ⚠️ 识图规矩（2026-11-01 用户明确要求，别破坏）：
            #   新功能/新模式一律用「模板 + ROI 认屏」（tools/nav/identify.py），
            #   只有"读内容/读数字/红线判定"才允许 OCR，且必须框 ROI + 白名单。
            #   **禁止**再新增"全屏 OCR + 关键词 if/else"判屏，也不要给
            #   MaaUma/.../pipeline/*.json 里的 OCR 节点继续加画面（那是待淘汰的老路）。
            if tid == "story":
                with scheduler.lock:
                    # 保持同一父Engine入口；禁止门禁撤销后claim，也禁止旧管线兜底。
                    if (scheduler.current is not task
                            or not scheduler._story_dispatch_enabled(task, story_request)):
                        raise ValueError("剧情派发前门禁或原任务已变化")
                    if story_continuation:
                        if (task.get("story_followup") is not None
                                or CharacterStoryRequest(**task["story_character_binding"]) != story_request
                                or character_continuation_row(paths.root, paths.web / "state", story_request) is None):
                            raise ValueError("原续角已开始或下一行凭证已变化")
                    elif isinstance(story_request, CharacterStoryRequest):
                        story_request = claim_character_state_request(paths.root, paths.web / "state", story_request)
                        scheduler.current_story_request = story_request
                        task["story_character_binding"] = {
                            key: getattr(story_request, key) for key in
                            ("store_id", "run_id", "content_sha256", "revision", "token")}
                        if scheduler._save_config() is False:
                            raise ValueError("原角色派发绑定未持久化，停止派发")
                    else:
                        verify_story_state_request(paths.web / "state", story_request)
                        if not callable(getattr(scheduler.engine, "submit_story_open", None)):
                            raise ValueError("父Engine缺少同进程受限开播入口，禁止降级为子进程")
                    argv = [paths.root / "tools" / "story_run.py", *story_request.argv()]
                    if story_continuation:
                        argv.append("--continue-character")
                    if isinstance(story_request, CharacterStoryRequest):
                        job_id = scheduler.engine.submit_script(argv, source=f"调度:{stage}")
                    else:
                        # P6 正式默认入口：旧逐话在原 Engine 内开播，受限票据不出进程。
                        job_id = scheduler.engine.submit_story_open(
                            {key: getattr(story_request, key) for key in
                             ("queue_id", "job_id", "content_sha256")},
                            scheduler_permit=scheduler._story_open_permit(task, story_request),
                            dispatch_lock=scheduler.lock, source=f"调度:{stage}")
                        if type(job_id) is str and job_id:
                            # 作业号与父许可必须在同一把调度锁内落地：worker 取出
                            # job 后立刻用这个确切作业号来绑父许可，晚一步就会被
                            # 判成「错作业号」。锁外的写入（后面统一那段）保留作复核。
                            scheduler.current_job_id = job_id
            elif tid == "nationwide_tour":
                with scheduler.lock:
                    if scheduler.current is not task or not scheduler._tour_dispatch_enabled(task):
                        raise ValueError("巡演派发前门禁或原任务已变化")
                    verify_tour_execution_source(paths.web / "state", tour_request)
                    argv = [paths.root / "tools" / "tour_run.py", *tour_request.argv()]
                    job_id = scheduler.engine.submit_script(argv, source=f"调度:{stage}")
            elif tid == "monthly_shop" and shop_request is None:
                # current 已占、inflight 已落盘、停止已复核、模拟器已拉起。
                # 占位作业号与许可发布必须在**同一把 scheduler.lock** 内完成。
                with scheduler.lock:
                    if scheduler.current is not task or not scheduler.running:
                        raise ValueError("受信预览派发前原任务已变化")
                    binding = _shop_preview_plan().binding(
                        shop_preview, state_dir=paths.web / "state",
                        game_day=_game_day(now()))
                    job_id = "prev" + uuid.uuid4().hex[:8]
                    stale = task.pop("job_id", None)
                    if stale:
                        # publish_placeholder 的判据读的是**盘上**配置：上次被拒
                        # 残留的作业号必须先落盘清掉，否则每次都抛「已有未收尾
                        # 作业号」，任务被自己的残留永久挡在门外。
                        if scheduler._save_config() is False:
                            raise ValueError(f"残留的预览作业号 {stale} 无法从配置清除")
                        scheduler._log(f"清掉上次残留的预览作业号 {stale}（未被任何作业占用）", "warn")
                    try:
                        _shop_preview_plan().publish_placeholder(
                            paths.cfg, task, job_id=job_id)
                    except Exception as exc:
                        # 占位都没落盘 → 可以断定没有任何作业入队，清状态重试，
                        # 不留未决等人工检查（未决要人点「立即运行」，反而更慢）。
                        if scheduler.current is task:
                            scheduler.current = None
                        task.pop("job_id", None)
                        task["inflight"] = False
                        task["last_result"] = {"ok": False, "status": "placeholder_failed",
                                               "reason": str(exc), "at": _fmt(now())}
                        scheduler._set_next_run(tid, now() + timedelta(minutes=2), save=True)
                        scheduler._log(f"受信预览占位无法落盘，2 分钟后重试：{exc}", "warn")
                        return
                    # 许可判据读的是内存里的 scheduler.current：必须与落盘同一作业号。
                    task["job_id"] = job_id
                    permit = scheduler._shop_preview_permit(tid, job_id)
                queued = scheduler.engine.submit_shop_preview(
                    binding, job_id=job_id, scheduler_permit=permit,
                    dispatch_lock=scheduler.lock, source=f"调度:{stage}")
                if not queued:
                    raise ValueError("受信预览未准入原 Worker 队列")
                job_id = queued
                preview_queued = True
                scheduler._log(f"受信预览已入原 Worker 队列：{job_id}", "info")
            elif tid in ("daily_race", "daily_legend"):
                script = "daily_race_run.py" if tid == "daily_race" else "legend_run.py"
                argv = [paths.root / "tools" / script, "--engine-owned"]
            elif tid == "arena":
                opp = int(_num(scheduler.settings.get("arena_opponent")) or 1)
                argv = [paths.root / "tools" / "arena.py", "--opponent", str(opp)]
            else:
                script = "train_start.py" if phase == "start" else "train_settle.py"
                argv = [paths.root / "tools" / script]
                if phase == "start":
                    argv.append("--scheduler-resume-code")
            if tid not in ("story", "nationwide_tour") and not preview_queued:
                job_id = scheduler.engine.submit_script(argv, source=f"调度:{stage}")
        else:
            if daily_test:
                raise ValueError("隔离每日竞赛只接受正式脚本入口")
            if tid in ("story", "nationwide_tour"):
                raise ValueError("正式剧情或巡演脚本入口不可用，禁止管线兜底")
            job_id = scheduler.engine.submit(
                entries, pre=pre, source=f"调度:{stage}"
            )
    except Exception as exc:
        # Submission may have queued work before raising. Preserve the
        # durable inflight marker; never issue a duplicate job blindly.
        scheduler._log(f"❌ 引擎提交结果不确定，「{stage}」暂停等待检查：{exc}", "error")
        with scheduler.lock:
            if scheduler.current is task:
                scheduler.current = None
            task["consecutive_failures"] = max(int(task.get("consecutive_failures") or 0), int(task.get("max_retries") or 0) + 1)
            if tid == "story":
                task["last_result"] = {
                    "ok": False, "status": "needs_review", "at": _fmt(now()),
                    "request_kind": "character_batch" if isinstance(story_request, CharacterStoryRequest) else "legacy_episode",
                    "run_id": getattr(story_request, "run_id", None),
                    "job_id": getattr(story_request, "job_id", None)}
            scheduler._set_next_run(tid, None, save=True)
        return
    if not isinstance(job_id, str) or not job_id:
        if daily_test:
            with scheduler.lock:
                scheduler.current = None
                task["last_result"] = {"ok": False, "status": "engine_rejected", "at": _fmt(now())}
                scheduler._set_next_run(tid, None, save=True)
            return
        if tid == "story":
            # CAS已claim的角色请求不能回滚成pending；旧逐话同样保留原绑定。
            with scheduler.lock:
                if scheduler.current is task:
                    scheduler.current = None
                task["last_result"] = {"ok": False, "status": "needs_review",
                    "reason": "engine_rejected", "at": _fmt(now()),
                    "request_kind": "character_batch" if isinstance(story_request, CharacterStoryRequest) else "legacy_episode"}
                scheduler._set_next_run(tid, None, save=True)
            return
        # Explicit rejection means no job was accepted.
        with scheduler.lock:
            if not scheduler.running or scheduler.current is not task:
                return
            scheduler.current = None
            task["inflight"] = False
            if tid == "monthly_shop":
                # 拒收 = 一定没有作业：占位里的作业号必须一并作废，否则下次
                # publish_placeholder 会以「已有未收尾作业号」永久卡死该任务
                # （inflight 已清、next_run 已排，跑一次失败一次）。
                stale = task.pop("job_id", None)
                scheduler._set_next_run(tid, now() + timedelta(seconds=5), save=True)
                scheduler._log(f"引擎拒收受信预览，「{stage}」5 秒后重试"
                          + (f"（已清理作业号 {stale}）" if stale else ""), "warn")
                return
            scheduler._set_next_run(tid, now() + timedelta(seconds=5), save=True)
        scheduler._log(f"引擎忙，「{stage}」5 秒后重试", "warn")
        return
    with scheduler.lock:
        cancelled_during_submit = not scheduler.running or scheduler.current is not task
        if not cancelled_during_submit:
            scheduler.current_job_id = job_id
    if cancelled_during_submit:
        scheduler._log(f"⏹ 「{stage}」提交期间收到停止，立即请求引擎中止", "warn")
        try:
            scheduler.engine.request_stop()
        except Exception as exc:
            scheduler._log(f"⚠️ 提交后中止失败，请检查设备：{exc}", "error")
