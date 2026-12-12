"""剧情原任务有界流程；只接已有任务与明确逐步证据，不自动重播或选下一篇。"""
import argparse
import json
from pathlib import Path

try:
    from .story_queue import StoryQueue, StoryQueueError, MAX_ACTIONS, _text
    from .story_submit import StorySubmitError
    from .story_action_submit import StoryActionSubmitter
    from .story_driver import StoryDriver, StoryStepAdapters, StoryStepResult
    from .feature_runtime import is_unverified_feature
    from .race_character_filter import read_race_requirements, verify_first_candidate
    from .race_character_navigate import _is_roster
    from .task_input_gate import wait_ready, request_checkpoint_recovery
except ImportError:
    from story_queue import StoryQueue, StoryQueueError, MAX_ACTIONS, _text
    from story_submit import StorySubmitError
    from story_action_submit import StoryActionSubmitter
    from story_driver import StoryDriver, StoryStepAdapters, StoryStepResult
    from feature_runtime import is_unverified_feature
    from race_character_filter import read_race_requirements, verify_first_candidate
    from race_character_navigate import _is_roster
    from task_input_gate import wait_ready, request_checkpoint_recovery

MAX_STEPS = 2 * MAX_ACTIONS + 3


def _selection_check(origin_job, origin_action, frame, blocks):
    """主线赛事选人页：赛事栏场地/距离须唯一识别且首卡评价数字存在；读不到即抛/False。"""
    read_race_requirements(blocks)
    return verify_first_candidate(frame, blocks) is True


def _roster_check(origin_job, origin_action, navigation, frame):
    """主线名单页：由 _is_roster 自行截当前帧并核标题/继续/返回。"""
    return _is_roster(navigation, frame)


def _no_parent_restart_home():
    """非父Engine监督时没有父进程接恢复，报环境缺失而不是假降级。"""
    raise StorySubmitError(
        "非父Engine监督的执行没有父进程可请求检查点恢复（缺 MAAUMA_LOADING_PARENT_RECOVERY=1）")


def run_story(queue, *, job_id, adapters, read_settings, clock=None, max_steps=MAX_STEPS):
    """调用方持排他锁；预算只限制阶段，不允许重试异常或隐式处理队尾任务。"""
    _text(job_id)
    if type(queue) is not StoryQueue or type(adapters) is not StoryStepAdapters:
        raise StorySubmitError("缺少原剧情队列或明确步骤适配器")
    if type(max_steps) is not int or not 1 <= max_steps <= MAX_STEPS:
        raise StorySubmitError("剧情阶段预算必须为1至27")
    submitter=StoryActionSubmitter(queue,read_settings=read_settings,clock=clock)
    submitter._now()
    driver=StoryDriver(submitter)
    history=queue.snapshot()
    job=next((job for job in history if job.id==job_id),None)
    if job is None:
        raise StorySubmitError("原剧情任务不存在，禁止创建或接管")
    state=driver.snapshot(job)

    def verify(current,expected_history):
        submitter._now()
        if (queue.snapshot()!=expected_history or driver.snapshot(current.job)!=current
                or not any(job==current.job for job in expected_history)
                or any(job.id!=job_id and job.state in ("active","needs_review")
                       for job in expected_history)):
            raise StorySubmitError("原剧情任务、动作链或队列已变化")
        head=next((job for job in expected_history if job.state=="pending"),None)
        if current.job.state=="pending" and current.job!=head:
            raise StorySubmitError("原剧情不是待办队首，不跳过前篇开播")

    verify(state,history)
    if state.job.state in ("completed","needs_review"):
        return {"status":state.job.state,"job_id":job_id}
    for _ in range(max_steps):
        verify(state,history)
        step=driver.advance_once(state,adapters=adapters)
        if (type(step) is not StoryStepResult or step.state.job.id!=job_id
                or any(getattr(step.state.job,k)!=getattr(state.job,k)
                       for k in ("kind","target","revision"))
                or (state.job.token is not None and step.state.job.token!=state.job.token)):
            raise StorySubmitError("剧情阶段结果不属于原内容与执行")
        next_history=tuple(step.state.job if job.id==job_id else job for job in history)
        verify(step.state,next_history)
        if step.phase=="completed":
            if step.state.job.state!="completed" or not step.state.actions or any(
                    action.state!="verified" for action in step.state.actions):
                raise StorySubmitError("原剧情未独立核领归档，不能报告完成")
            return {"status":"completed","job_id":job_id}
        if (step.phase not in ("open_intent","plan_saved","action_intent","action_verified")
                or step.state==state or step.state.job.state!="active"):
            raise StorySubmitError("剧情阶段未知或未推进，禁止循环重试")
        state,history=step.state,next_history
    raise StorySubmitError("剧情阶段预算耗尽；保留原执行，不自动重播或重复领奖")


def run_story_script(queue, *, emit=print, **kwargs):
    result=run_story(queue,**kwargs)
    if (type(result) is not dict or set(result)!={"status","job_id"}
            or result["status"] not in ("completed","needs_review")):
        raise StorySubmitError("剧情脚本结果格式未核实")
    _text(result["job_id"])
    emit(json.dumps(result,ensure_ascii=False))
    return 0 if result["status"]=="completed" else 2


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine-owned",action="store_true")
    parser.add_argument("--job-id")
    parser.add_argument("--queue-id")
    parser.add_argument("--content-sha256")
    parser.add_argument("--verified-target", help="与原任务绑定的已核实目标JSON")
    parser.add_argument("--evidence-dir", help="本次实机前后帧目录")
    parser.add_argument("--character-request", help="旧裸请求已停用；不可绕过持久请求守卫")
    parser.add_argument("--character-binding", help="父调度绑定的角色持久请求JSON")
    parser.add_argument("--continue-character", action="store_true",
                        help="使用原角色绑定显式接续已核实的下一完整行")
    parser.add_argument("--claim-race-result", action="store_true",
                        help="落主线赛果帧与同话返回帧并写出赛果回执；成功才沿原故事继续")
    parser.add_argument("--prepare-character-request", help="仅保存显式保护清单；不导入设备或开播")
    args=parser.parse_args()
    if args.prepare_character_request:
        if any((args.engine_owned,args.character_request,args.character_binding,args.queue_id,args.job_id,
                args.content_sha256,args.verified_target,args.evidence_dir,args.continue_character,
                args.claim_race_result)):
            raise StorySubmitError("离线保存请求不能混用执行参数")
        try:
            from .story_character_route import create_character_state_request, _bounded_file
        except ImportError:
            from story_character_route import create_character_state_request, _bounded_file
        from dataclasses import asdict
        root=Path(__file__).resolve().parents[1]
        manifest_path=_bounded_file(root,args.prepare_character_request)
        binding=create_character_state_request(root,root/"tools/webui/state",
            json.loads(manifest_path.read_text(encoding="utf8")))
        print(json.dumps({"status":"saved","binding":asdict(binding),"runnable":False},ensure_ascii=False),flush=True)
        return 0
    if args.character_request:
        raise StorySubmitError("旧裸character-request不再运行，请保存显式保护清单并使用持久绑定")
    if args.continue_character and not args.character_binding:
        raise StorySubmitError("续角必须提供原角色持久绑定")
    if is_unverified_feature("story"):
        raise StorySubmitError("自动剧情尚未完成实机验收，执行门禁未开放")
    try:
        from . import nav_lib
        from .story_route import StoryRequest, verify_story_request
        from .story_live_binding import run_story_live, MainRaceSelection
        from .story_verified_store import load_verified_story_target, verified_story_target_path
        from .device_lease import DeviceLease
        from .daily_race_probe import require_paused_idle
        from .webui.run_via_api import call
    except ImportError:
        import nav_lib
        from story_route import StoryRequest, verify_story_request
        from story_live_binding import run_story_live, MainRaceSelection
        from story_verified_store import load_verified_story_target, verified_story_target_path
        from device_lease import DeviceLease
        from daily_race_probe import require_paused_idle
        from webui.run_via_api import call
    if args.character_binding:
        import os
        if (not args.engine_owned or not os.environ.get("MAAUMA_LOADING_URL")
                or not os.environ.get("MAAUMA_LOADING_KEY")
                or os.environ.get("MAAUMA_LOADING_PARENT_RECOVERY")!="1"):
            raise StorySubmitError("马娘固定链必须由唯一父Engine监督")
        if any((args.queue_id,args.job_id,args.content_sha256,args.verified_target,args.evidence_dir,
                args.claim_race_result)):
            raise StorySubmitError("角色持久绑定不能混用旧逐话请求或改写证据目录")
        try:
            from .story_character_live import run_character_request
            from .story_character_route import (CharacterStoryRequest, run_character_state_request,
                                                continue_character_state_request)
        except ImportError:
            from story_character_live import run_character_request
            from story_character_route import (CharacterStoryRequest, run_character_state_request,
                                               continue_character_state_request)
        root=Path(__file__).resolve().parents[1]
        request=CharacterStoryRequest(**json.loads(args.character_binding)).validate()
        def character_settings():
            return json.loads((root/"tools/webui/scheduler.json").read_text(encoding="utf8"))["settings"]
        def execute(payload,directory,guard,**options):
            return run_character_request(nav_lib,directory,payload,read_settings=character_settings,
                                         guard=guard,**options)
        run_request = continue_character_state_request if args.continue_character else run_character_state_request
        result=run_request(root,root/"tools/webui/state",request,execute=execute)
        print(json.dumps(result,ensure_ascii=False),flush=True)
        # 三行有限批次仅partial；不以退出码0假称所有角色完成。
        return 10
    request=StoryRequest(args.queue_id,args.job_id,args.content_sha256).validate()
    root=Path(__file__).resolve().parents[1]
    queue=StoryQueue(root/"tools/webui/state/story.sqlite3")
    if not queue.path.is_file() or not queue.marker.is_file():
        raise StorySubmitError(f"剧情队列或初始化标记缺失：{queue.path}")
    verify_story_request(queue,request)
    target_path=(Path(args.verified_target) if args.verified_target is not None
                 else verified_story_target_path(queue,request))
    try:
        verified_target=load_verified_story_target(target_path,queue,request)
    except (StorySubmitError,StoryQueueError) as exc:
        raise StorySubmitError(f"无法核实剧情目标 {target_path}：{exc}") from exc
    directory=Path(args.evidence_dir) if args.evidence_dir else root/"_research/feature-evidence/story_execution"

    def settings():
        return json.loads((root/"tools/webui/scheduler.json").read_text(encoding="utf8"))["settings"]

    def guard():
        verify_story_request(queue,request)
        if not args.engine_owned:
            require_paused_idle(call("/api/state"))
        # 父许可消费方要求字面 True（story_live_binding.check），不能靠无返回值。
        return True

    def main_race_selection():
        # 只读判定：主线首个未核销动作就是菜单跳过时，才接赛事选人；不截图、不输入。
        job,actions=verify_story_request(queue,request)
        if job.kind!="main":
            return None
        origin=next((action for action in actions if action.state!="verified"),None)
        if origin is None or origin.control!="menu_skip_button":
            return None
        restart_home=request_checkpoint_recovery if args.engine_owned else _no_parent_restart_home
        return MainRaceSelection(origin,_selection_check,_roster_check,wait_ready,restart_home)

    def execute():
        return run_story_live(queue,request,nav_lib,directory,
                              verified_target=verified_target,guard=guard,
                              read_settings=settings,race_selection=main_race_selection(),
                              claim_race=args.claim_race_result)

    if args.engine_owned:
        result=execute()
    else:
        with DeviceLease():
            guard()
            result=execute()
    print(json.dumps(result,ensure_ascii=False),flush=True)
    return 0 if result["status"] == "completed" else 2


if __name__=="__main__":
    try:
        raise SystemExit(main())
    except StorySubmitError as exc:
        print(str(exc),flush=True)
        raise SystemExit(2)
