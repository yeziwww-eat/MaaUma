"""把显式已核实的原剧情任务绑定至实机适配器；调用方持设备锁。"""
from dataclasses import dataclass

try:
    from .story_driver import StoryStepAdapters
    from .story_live_adapters import StoryLiveAdapter
    from .story_queue import _text
    from .story_route import verify_story_request, run_story_request
    from .story_run import MAX_STEPS
    from .story_submit import StorySubmitError
except ImportError:
    from story_driver import StoryStepAdapters
    from story_live_adapters import StoryLiveAdapter
    from story_queue import _text
    from story_route import verify_story_request, run_story_request
    from story_run import MAX_STEPS
    from story_submit import StorySubmitError


@dataclass(frozen=True)
class VerifiedStoryTarget:
    job_id: str
    kind: str
    target: str
    revision: str
    evidence: str
    free: bool
    unlocked: bool
    unread: bool
    no_spend_confirmed: bool
    skip_available: bool
    rewards_supported: bool

    def validate(self):
        for value in (self.job_id, self.kind, self.target, self.revision, self.evidence):
            _text(value)
        for name in ("free", "unlocked", "unread", "no_spend_confirmed",
                     "skip_available", "rewards_supported"):
            if getattr(self, name) is not True:
                raise StorySubmitError(f"已核实剧情目标字段 {name} 必须显式为 true")
        return self


def _live_adapter(queue, request, nav, directory, *, verified_target, guard,
                  free_evidence=None, restricted=None):
    """核实目标仍属原请求后构造现场适配器；bind_story_live 与赛果落帧共用同一份构造。"""
    if type(verified_target) is not VerifiedStoryTarget:
        raise StorySubmitError("缺少显式已核实剧情目标，不从NEW或播放弹窗推断权限")
    verified_target.validate()
    if not callable(guard):
        raise StorySubmitError("缺少设备串行归属与现场状态核验 guard")

    def bound_job(job):
        current, _ = verify_story_request(queue, request)
        if current != job or any(
                getattr(verified_target, key) != getattr(job, field)
                for key, field in (("job_id", "id"), ("kind", "kind"),
                                   ("target", "target"), ("revision", "revision"))):
            raise StorySubmitError("已核实目标不属于原剧情请求或原任务内容")

    job, _ = verify_story_request(queue, request)
    bound_job(job)
    return StoryLiveAdapter(
        nav, directory, queue=queue, guard=guard,
        open_guard=lambda job, frame: bound_job(job) is None,
        free_evidence=free_evidence, restricted=restricted,
        serial_owner=True, include_continuation_exit=True,
    )


def _step_adapters(live, queue):
    return StoryStepAdapters(
        read_open=live.read_open,
        open_once=live.open_once,
        read_plan=live.read_plan,
        read_confirmation=live.read_confirmation,
        click_once=live.click_once,
        read_result=live.read_result,
        read_followup=live.read_followup,
        read_completion=lambda job: live.read_completion(job, actions=queue.actions(job)),
    )


def bind_story_live(queue, request, nav, directory, *, verified_target, guard,
                    free_evidence=None, restricted=None):
    live = _live_adapter(queue, request, nav, directory, verified_target=verified_target,
                         guard=guard, free_evidence=free_evidence, restricted=restricted)
    return _step_adapters(live, queue)


def _claim_awaiting_race(live, queue, request, directory):
    """落赛果帧与同话返回帧后交写出侧；赛果页没到即 False，判据失败原样抛。"""
    try:
        from .story_race_status import RETURN_PAGE_BY_CONTROL
        from .story_race_result import claim_race_result
    except ImportError:
        from story_race_status import RETURN_PAGE_BY_CONTROL
        from story_race_result import claim_race_result
    from pathlib import Path
    _, actions = verify_story_request(queue, request)
    action = next((a for a in actions if a.state != "verified"), None)
    if action is None or action.control not in RETURN_PAGE_BY_CONTROL:
        raise StorySubmitError("主线赛果缺少原首个未决动作或可消费返回页")
    # 帧必须落在原选人锚点的同一执行目录（frame_digest 只认该目录的直属帧）。
    directory = Path(directory) / ("main-race-" + action.token)
    race_frame = live.land_race_result(directory)
    if race_frame is None:
        return False
    returned = live.land_return(directory, RETURN_PAGE_BY_CONTROL[action.control])
    claim_race_result(queue, request, action, directory, race_frame=race_frame,
                      return_frame=returned, read_page=live.read_page)
    return True


def run_story_live(queue, request, nav, directory, *, verified_target, guard,
                   read_settings, clock=None, max_steps=MAX_STEPS, race_selection=None,
                   claim_race=False, free_evidence=None, restricted=None):
    selection = None
    if race_selection is not None:
        if restricted is not None:
            raise StorySubmitError("主线赛事选人交接不派发开播OK，不接受受限开播票据")
        selection = _run_main_race_selection_live(queue,request,nav,directory,
            verified_target=verified_target,guard=guard,read_settings=read_settings,
            clock=clock,race_selection=race_selection)
        # 未开赛果回落时选人交接口径不变：停在名单页，不去消费既有后继记录。
        if not claim_race:
            return selection
    adapters = bind_story_live(
        queue, request, nav, directory, verified_target=verified_target, guard=guard,
        free_evidence=free_evidence, restricted=restricted)
    job, actions = verify_story_request(queue, request)
    if job.kind == "main" and job.state == "active":
        try:
            from .story_race_status import read_main_race_status
        except ImportError:
            from story_race_status import read_main_race_status
        handoff = read_main_race_status(queue.path.resolve().parent, request.queue_id,
                                        (job,), actions)
        if handoff is not None:
            phase = handoff["phase"]
            if phase == "awaiting_race" and claim_race:
                live = _live_adapter(queue,request,nav,directory,
                    verified_target=verified_target,guard=guard,
                    free_evidence=free_evidence,restricted=restricted)
                # 赛果页没读到就仍是待比赛；写出侧成功后回执即本进程已核，无需再读一遍。
                if _claim_awaiting_race(live, queue, request, directory):
                    phase = "completed"
            if phase == "awaiting_race":
                return selection or {"status": "awaiting_race", "job_id": job.id,
                                     "submitted": False, "story_completed": False}
            if phase != "completed":
                raise StorySubmitError("主线赛事交接仍待核对，保留原剧情动作")
            # 同一原请求的赛果与同章同话返回帧已读回：沿原故事继续，只由原驱动
            # 只读核销首个未决动作；不重发赛事决定、不重开播、不核销剧情完成。
    return run_story_request(
        queue, request, adapters=adapters, read_settings=read_settings,
        clock=clock, max_steps=max_steps)


@dataclass(frozen=True)
class MainRaceSelection:
    """调用者提供原动作及页面核验器；不能用只读结果回调隐式触发。"""
    origin_action: object
    selection_check: object
    roster_check: object
    wait_ready: object
    restart_home: object


def _run_main_race_selection_live(queue,request,nav,directory,*,verified_target,guard,
                                  read_settings,clock,race_selection):
    try:
        from .story_queue import StoryAction
        from .story_submit import StorySubmitter
        from .story_race_request import run_main_race_selection
    except ImportError:
        from story_queue import StoryAction
        from story_submit import StorySubmitter
        from story_race_request import run_main_race_selection
    from pathlib import Path
    mode=race_selection
    if (type(mode) is not MainRaceSelection or type(mode.origin_action) is not StoryAction
            or mode.origin_action.control!="menu_skip_button"
            or not all(callable(f) for f in (mode.selection_check,mode.roster_check,
                                             mode.wait_ready,mode.restart_home))):
        raise StorySubmitError("主线赛事执行须显式绑定原菜单跳过动作及页面适配器")
    # 复用既有目标验证；构造适配器不进行截图/开播/结果核销。
    bind_story_live(queue,request,nav,directory,verified_target=verified_target,guard=guard)
    job,actions=verify_story_request(queue,request)
    if (job.kind!="main" or job.state!="active"
            or next((a for a in actions if a.state!="verified"),None)!=mode.origin_action):
        raise StorySubmitError("主线赛事执行不属于原首个未决动作")
    submitter=StorySubmitter(queue,read_settings=read_settings,clock=clock)
    def enabled():
        try:
            submitter._require_enabled(job)
        except StorySubmitError:
            raise
        except ValueError as exc:
            raise StorySubmitError("主线未启用或剧情配置无效") from exc
    def check():
        current,current_actions=verify_story_request(queue,request)
        if current!=job or current_actions!=actions:
            raise StorySubmitError("主线赛事执行期间原动作变化")
        enabled()
        if guard() is not True:raise StorySubmitError("主线赛事执行父许可拒绝")
        enabled()
        if verify_story_request(queue,request)!=(job,actions):
            raise StorySubmitError("主线赛事许可检查期间原任务变化")
        return True
    result=run_main_race_selection(queue,request,mode.origin_action,nav,
        Path(directory)/("main-race-"+mode.origin_action.token),
        selection_check=mode.selection_check,roster_check=mode.roster_check,
        guard=check,wait_ready=mode.wait_ready,restart_home=mode.restart_home)
    if verify_story_request(queue,request)!=(job,actions):
        raise StorySubmitError("主线选人返回后原动作变化")
    return dict(status="awaiting_race",job_id=job.id,origin_action_token=mode.origin_action.token,
                selection=result,submitted=False,story_completed=False)
