"""剧情离线单步驱动：原任务和动作链CAS；无循环、设备或自动重试。"""
from dataclasses import dataclass

try:
    from .story_queue import StoryJob,StoryAction
    from .story_action_submit import StoryPlanEvidence
    from .story_submit import StorySubmitError
except ImportError:
    from story_queue import StoryJob,StoryAction
    from story_action_submit import StoryPlanEvidence
    from story_submit import StorySubmitError


@dataclass(frozen=True)
class StoryStepState:
    job: StoryJob
    actions: tuple[StoryAction,...]


@dataclass(frozen=True)
class StoryStepAdapters:
    read_open: object = None
    open_once: object = None
    read_plan: object = None
    read_confirmation: object = None
    click_once: object = None
    read_result: object = None
    read_completion: object = None
    read_followup: object = None


@dataclass(frozen=True)
class StoryStepResult:
    phase: str
    state: StoryStepState


class StoryDriver:
    def __init__(self,submitter):
        self.submitter=submitter
        self.queue=submitter.queue

    def snapshot(self,job):
        """读取指定原任务；不选择、领取或初始化其他剧情。"""
        if type(job) is not StoryJob:raise StorySubmitError('缺少原剧情任务')
        try:
            self.submitter._stored(job,job.state)
            actions=self.queue.actions(job)
            self.submitter._stored(job,job.state)
            return StoryStepState(job,actions)
        except Exception as exc:
            raise StorySubmitError('剧情单步快照未核实，先读取原队列') from exc

    def advance_once(self,expected,*,adapters):
        """最多派发一个开播/逐步输入；调用方持有真实串行设备锁并逐次调度。"""
        if (type(expected) is not StoryStepState or type(expected.job) is not StoryJob
                or type(expected.actions) is not tuple
                or any(type(action) is not StoryAction for action in expected.actions)
                or type(adapters) is not StoryStepAdapters):
            raise StorySubmitError('缺少完整原执行快照或明确适配器集合')
        try:
            job=expected.job
            if self.snapshot(job)!=expected:
                raise StorySubmitError('剧情动作链已变化，禁止旧调用派发下一步')
            if job.state in ('completed','needs_review'):
                return StoryStepResult(job.state,expected)
            if job.state=='pending':
                active=self.submitter.open_once(job,read_confirmation=adapters.read_open,
                                               open_once=adapters.open_once)
                return StoryStepResult('open_intent',self.snapshot(active))
            if job.state!='active':raise StorySubmitError('未知剧情任务阶段')
            if not expected.actions:
                self.submitter.prepare_plan(job,read_plan=adapters.read_plan)
                return StoryStepResult('plan_saved',self.snapshot(job))
            head=next((a for a in expected.actions if a.state!='verified'),None)
            if head is None:
                if adapters.read_followup is None:
                    done=self.submitter.reconcile(job,read_completion=adapters.read_completion)
                    return StoryStepResult('completed',self.snapshot(done))
            elif head.state=='intent':
                self.submitter.reconcile_action(job,head,read_result=adapters.read_result)
                return StoryStepResult('action_verified',self.snapshot(job))
            elif head.state=='planned':
                self.submitter.act_once(job,head,read_confirmation=adapters.read_confirmation,
                                       click_once=adapters.click_once)
                return StoryStepResult('action_intent',self.snapshot(job))
            else:
                raise StorySubmitError('未知剧情动作阶段')
        except Exception as exc:
            raise StorySubmitError('剧情单步未核实，先读原任务和动作链；禁止自动重试输入') from exc

        started=self.submitter._now()
        proof=adapters.read_followup(job)
        if proof is None:
            if self.snapshot(job)!=expected:
                raise StorySubmitError('读取续步期间原动作链变化，禁止归档')
            done=self.submitter.reconcile(job,read_completion=adapters.read_completion)
            return StoryStepResult('completed',self.snapshot(done))
        if type(proof) is not StoryPlanEvidence or proof.flow_complete is not True:
            raise StorySubmitError('剧情续步计划未核实')
        self.submitter._execution(job,proof)
        self.submitter._fresh(proof,started)
        self.submitter._require_enabled(job)
        self.submitter._fresh(proof,started)
        actions=self.queue.append_actions(job,expected.actions,proof.specs,proof.evidence)
        state=self.snapshot(job)
        if state.actions!=actions:
            raise StorySubmitError('剧情续步计划未能一致读回')
        return StoryStepResult('plan_saved',state)
