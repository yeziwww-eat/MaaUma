"""逐场巡演原批次有界编排；注入适配器，等待时立即让出设备。"""
import argparse

try:
    from .nationwide_tour import _text
    from .tour_driver import TourDriver, TourAdapters, TourStep
    from .tour_submit import TourSubmitError
    from .feature_runtime import is_unverified_feature
except ImportError:
    from nationwide_tour import _text
    from tour_driver import TourDriver, TourAdapters, TourStep
    from tour_submit import TourSubmitError
    from feature_runtime import is_unverified_feature


def run_tour(venues, *, job_id, adapters, read_configuration, clock=None, max_steps=16):
    """调用方持排他锁；只推进已有原批次，不新建、改选或接管其他批次。

    预算上限16次阶段调用，不保证在一次调用内结束原批次。预算不是自动重试次数，
    单步异常立即向上传播，开始/领取意图恢复只读核对原结果。
    """
    _text(job_id)
    if type(adapters) is not TourAdapters:
        raise TourSubmitError("缺少明确的巡演适配器")
    if type(max_steps) is not int or not 1 <= max_steps <= 16:
        raise TourSubmitError("巡演阶段预算必须为1至16")
    driver=TourDriver(venues,read_configuration=read_configuration,clock=clock)
    progress=driver.snapshot(job_id)
    history=tuple(venues.store.snapshot())

    def verify(current,expected_history):
        now=driver.submitter._now()
        if (now<current.job.updated_at or driver.snapshot(job_id)!=current
                or tuple(venues.store.snapshot())!=expected_history
                or not any(job==current.job for job in expected_history)
                or any(job.id!=job_id and job.state!="completed" for job in expected_history)):
            raise TourSubmitError("原巡演快照、批次归属或时间已变化，不继续")

    verify(progress,history)
    if progress.job.state=="completed":
        return {"status":"completed","job_id":job_id,"next_check_at":None}
    for _ in range(max_steps):
        verify(progress,history)
        step=driver.advance_once(progress,adapters=adapters)
        if (type(step) is not TourStep or step.progress.job.id!=job_id
                or step.progress.job.plan!=progress.job.plan):
            raise TourSubmitError("巡演单步返回不属于原批次计划")
        next_history=tuple(step.progress.job if job.id==job_id else job for job in history)
        verify(step.progress,next_history)
        if step.phase=="completed":
            if step.progress.job.state!="completed":
                raise TourSubmitError("未归档原批次不能报告完成")
            return {"status":"completed","job_id":job_id,"next_check_at":None}
        if step.phase=="waiting":
            ends=[item.actual_end_at for item in step.progress.venues if item.state=="running"]
            if (step.progress!=progress or not ends or step.next_check_at!=min(ends)
                    or step.next_check_at<=driver.submitter._now()
                    or any(item.state not in ("running","completed") for item in step.progress.venues)):
                raise TourSubmitError("巡演等待状态或实际结束时间不符")
            return {"status":"waiting","job_id":job_id,
                    "next_check_at":step.next_check_at.isoformat()}
        if (step.phase not in ("start_intent","running_confirmed","due_marked",
                               "claim_uncertain","completion_confirmed")
                or step.progress==progress or step.progress.job.state!="start_intent"
                or step.progress.job.version<=progress.job.version):
            raise TourSubmitError("巡演阶段未推进或返回未知结果，禁止循环重试")
        progress,history=step.progress,next_history
    raise TourSubmitError("巡演阶段预算耗尽；保留原批次，不自动重放开始或领取")


def main(argv=None, *, root=None, runtime=None, clock=None, emit=print):
    """正式参数解析与原来源接线；runtime仅为离线IO注入，CLI不提供替换许可开关。"""
    from datetime import datetime, timezone
    from pathlib import Path
    import json
    import os
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine-owned",action="store_true")
    parser.add_argument("--job-id")
    parser.add_argument("--ledger-id")
    parser.add_argument("--plan-sha256")
    args=parser.parse_args(argv)
    if is_unverified_feature("nationwide_tour"):
        raise TourSubmitError("全国巡演尚未完成自动实机验收，执行门禁未开放")
    try:
        from .nationwide_tour import TourStore
        from .tour_route import TourRequest, verify_tour_request, request_outcome, verify_tour_execution_source
        from .tour_verified_source import source_path
        from .tour_live_binding import run_tour_live
        from .tour_due_recovery import run_tour_due_recovery
        from .tour_configuration import read_tour_configuration
    except ImportError:
        from nationwide_tour import TourStore
        from tour_route import TourRequest, verify_tour_request, request_outcome, verify_tour_execution_source
        from tour_verified_source import source_path
        from tour_live_binding import run_tour_live
        from tour_due_recovery import run_tour_due_recovery
        from tour_configuration import read_tour_configuration
    request = TourRequest(args.ledger_id,args.job_id,args.plan_sha256).validate()
    root = Path(root) if root is not None else Path(__file__).resolve().parents[1]
    state_root = root / 'tools/webui/state'
    store = TourStore(state_root / 'tour.sqlite3')
    if not store.path.is_file() or not store.marker.is_file():
        raise TourSubmitError(f'巡演适配器尚未绑定到原账本：账本或初始化标记缺失：{store.path}')
    clock = clock or (lambda: datetime.now(timezone.utc))
    progress = verify_tour_request(store,request)
    outcome = request_outcome(store,request,now=clock())
    if outcome["status"] in ("waiting", "completed"):
        emit(json.dumps(outcome,ensure_ascii=False))
        return 10 if outcome["status"] == "waiting" else 0
    source = verify_tour_execution_source(state_root,request)
    if (not args.engine_owned or not os.environ.get('MAAUMA_LOADING_URL')
            or not os.environ.get('MAAUMA_LOADING_KEY')):
        raise TourSubmitError('巡演执行必须由父Engine持设备锁与唯一加载监督')
    if runtime is None:
        try:
            from .task_input_gate import wait_ready, request_checkpoint_recovery
            from . import nav_lib
        except ImportError:
            from task_input_gate import wait_ready, request_checkpoint_recovery
            import nav_lib
        runtime = dict(nav=nav_lib, wait_ready=wait_ready, restart_home=request_checkpoint_recovery,
            serial_owner=lambda:bool(os.environ.get('MAAUMA_LOADING_URL')
                                     and os.environ.get('MAAUMA_LOADING_KEY')))
    nav = runtime["nav"]

    def configuration(rules):
        return read_tour_configuration(root/'tools/webui/scheduler.json',rules)

    def guard():
        # 配置及统一门禁在实际IO前重读；原来源/场次仍由原协调器二次核验。
        if is_unverified_feature("nationwide_tour") or configuration(source["rules"])[0].enabled is not True:
            raise TourSubmitError("巡演实时门禁或配置已关闭")
        verify_tour_request(store,request)
        result = runtime["wait_ready"]()
        if result is not None and result is not True:
            raise TourSubmitError("父Engine巡演许可拒绝")
        return True

    def prepare_source(expected, ordinal, current_source):
        try:
            from .tour_prepare import prepare_tour_source
        except ImportError:
            from tour_prepare import prepare_tour_source
        return prepare_tour_source(store,request,ordinal,nav,
            root/'_research/feature-evidence/tour_execution'/request.ledger_id,
            source_file=source_path(state_root,request),source=current_source,
            guard=guard,restart_home=runtime["restart_home"],
            catalog_resume=runtime.get("catalog_resume"))

    try:
        from .tour_route import bind_execution_route
    except ImportError:
        from tour_route import bind_execution_route
    guard()
    mode = bind_execution_route(state_root, request, progress,
        live_directory=root/'_research/feature-evidence/tour_execution'/request.ledger_id)
    if mode == "due":
        if len(progress.venues) == 1:
            try:
                from .tour_due_navigate import navigate_original_tour
            except ImportError:
                from tour_due_navigate import navigate_original_tour
            navigate_original_tour(store,request,nav,guard=guard,clock=clock)
        # 已开始批次使用固定原恢复目录，防止结果日志丢失后换目录重放领取。
        result = run_tour_due_recovery(store,request,nav,
            read_configuration=lambda:configuration(source["rules"]),guard=guard,
            serial_owner=runtime["serial_owner"],clock=clock)
        emit(json.dumps(result,ensure_ascii=False))
        return 0 if result["status"] == "completed" else 10
    return run_tour_live(store,request,nav,
        root/'_research/feature-evidence/tour_execution'/request.ledger_id,
        source=source,read_configuration=configuration,guard=guard,prepare_source=prepare_source,
        serial_owner=runtime["serial_owner"],clock=clock,emit=emit,
        current_catalog=runtime.get("catalog_resume"))


if __name__=="__main__":
    try:
        raise SystemExit(main())
    except TourSubmitError as exc:
        print(str(exc),flush=True)
        raise SystemExit(2)
