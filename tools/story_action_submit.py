"""剧情逐步动作的离线证据协调器；没有设备、默认控制映射或自动重试。"""
from dataclasses import dataclass
from datetime import datetime

try:
    from .story_queue import StoryAction, StoryActionSpec, _specs
    from .story_submit import StorySubmitter, StorySubmitError
except ImportError:
    from story_queue import StoryAction, StoryActionSpec, _specs
    from story_submit import StorySubmitter, StorySubmitError


@dataclass(frozen=True)
class StoryExecutionEvidence:
    kind: str
    target: str
    revision: str
    job_id: str
    job_token: str
    confirmed: bool
    original_execution_confirmed: bool
    free: bool
    unlocked: bool
    no_spend_confirmed: bool
    serial_owner_confirmed: bool
    evidence: str
    observed_at: datetime
    valid_until: datetime


@dataclass(frozen=True)
class StoryPlanEvidence(StoryExecutionEvidence):
    specs: tuple[StoryActionSpec, ...]
    flow_complete: bool


@dataclass(frozen=True)
class StoryActionEvidence(StoryExecutionEvidence):
    ordinal: int
    action_kind: str
    control: str
    action_token: str | None


@dataclass(frozen=True)
class StoryActionConfirmation(StoryActionEvidence):
    control_available: bool
    not_applied: bool


@dataclass(frozen=True)
class StoryActionResult(StoryActionEvidence):
    applied: bool
    result_chain_confirmed: bool


@dataclass(frozen=True)
class StoryExecutionCompletion(StoryExecutionEvidence):
    completed: bool
    skipped: bool
    rewards_claimed: bool
    action_tokens: tuple[str, ...]
    action_results: tuple[str, ...]


class StoryActionSubmitter(StorySubmitter):
    """只消费明确证据；底层True接口不是设备执行入口。"""

    def reconcile(self, expected, *, read_completion):
        """逐步执行只以绑定原执行及全部已核实步骤的独立完成证据归档。"""
        if not callable(read_completion):
            raise StorySubmitError('缺少完整执行结果只读核验器')
        try:
            self._stored(expected, 'active')
            actions = self.queue.actions(expected)
            if not actions or any(a.state != 'verified' for a in actions):
                raise StorySubmitError('缺少完整已核实动作链，禁止最终归档')
            started = self._now()
            proof = read_completion(expected)
            if (type(proof) is not StoryExecutionCompletion or any(
                    getattr(proof, key) is not True for key in
                    ('completed', 'skipped', 'rewards_claimed'))):
                raise StorySubmitError('具体剧情的跳过、奖励和最终完成未核实')
            self._execution(expected, proof)
            if (type(proof.action_tokens) is not tuple
                    or type(proof.action_results) is not tuple
                    or proof.action_tokens != tuple(a.token for a in actions)
                    or proof.action_results != tuple(a.result for a in actions)):
                raise StorySubmitError('完成证据未覆盖原执行的有序动作及独立结果链')
            self._fresh(proof, started)
            self._stored(expected, 'active')
            if self.queue.actions(expected) != actions:
                raise StorySubmitError('取证后动作链变化，禁止归档')
            self._fresh(proof, started)
            done = self.queue.finish(expected, verified_complete=True, evidence=proof.evidence,
                                     expected_actions=actions)
            self._stored(done, 'completed')
            if self.queue.actions(done) != actions:
                raise StorySubmitError('归档动作链未能一致读回')
            return done
        except Exception as exc:
            raise StorySubmitError('完整执行结果未核实，先读账本；禁止重播或重复领奖') from exc

    def _execution(self, job, proof):
        self._identity(job, proof)
        if (proof.job_id != job.id or proof.job_token != job.token
                or any(getattr(proof, key) is not True for key in
                       ('confirmed', 'original_execution_confirmed', 'free', 'unlocked',
                        'no_spend_confirmed', 'serial_owner_confirmed'))):
            raise StorySubmitError('原剧情执行链、免费条件或真实设备归属未核实')

    def _read_action(self, job, expected, state, *, require_head=True):
        self._stored(job, 'active')
        if type(expected) is not StoryAction or expected.state != state:
            raise StorySubmitError('逐步剧情动作阶段不允许该操作')
        actions = self.queue.actions(job)
        current = next((a for a in actions if a.ordinal == expected.ordinal), None)
        head = next((a for a in actions if a.state != 'verified'), None)
        if current != expected or (require_head and head != expected):
            raise StorySubmitError('原动作已变化或上一动作未核实')
        return current

    def _step_identity(self, expected, proof):
        if (type(proof.ordinal) is not int or proof.ordinal != expected.ordinal
                or proof.action_kind != expected.kind or proof.control != expected.control
                or proof.action_token != expected.token):
            raise StorySubmitError('现场控制、步骤或动作令牌不是原计划对应动作')

    def prepare_plan(self, job, *, read_plan):
        """读本次新证据后保存明确流程；不能用通知、NEW或active本身证明已开播。"""
        if not callable(read_plan):
            raise StorySubmitError('缺少剧情流程只读核验器')
        try:
            self._stored(job, 'active')
            if self.queue.actions(job):
                raise StorySubmitError('已有逐步计划，禁止重置')
            started = self._now()
            proof = read_plan(job)
            if type(proof) is not StoryPlanEvidence or proof.flow_complete is not True:
                raise StorySubmitError('完整跳过领奖流程未核实')
            self._execution(job, proof)
            _specs(proof.specs)
            self._fresh(proof, started)
            self._require_enabled(job)
            self._stored(job, 'active')
            self._fresh(proof, started)
            actions = self.queue.plan_actions(
                job, proof.specs, verified_plan=True, evidence=proof.evidence)
            self._stored(job, 'active')
            if self.queue.actions(job) != actions:
                raise StorySubmitError('剧情计划未能读回')
            return actions
        except Exception as exc:
            raise StorySubmitError('流程计划未核实，先读取账本，禁止覆盖已有计划') from exc

    def _verify_action(self, job, expected, read_confirmation):
        started = self._now()
        proof = read_confirmation(job, expected)
        if (type(proof) is not StoryActionConfirmation
                or proof.control_available is not True or proof.not_applied is not True):
            raise StorySubmitError('具体单步控制不可用或是否已执行不明确')
        self._execution(job, proof)
        self._step_identity(expected, proof)
        self._fresh(proof, started)
        self._require_enabled(job)
        self._fresh(proof, started)
        return proof, started

    def act_once(self, job, expected, *, read_confirmation, click_once):
        """一次输入=一个计划步骤；回调须持有排他锁，派发前检查期限，禁止内部重试。"""
        if not callable(read_confirmation) or not callable(click_once):
            raise StorySubmitError('缺少逐步核验或单次输入适配器')
        try:
            self._read_action(job, expected, 'planned')
            proof, started = self._verify_action(job, expected, read_confirmation)
            self._read_action(job, expected, 'planned')
            self._fresh(proof, started)
            intent = self.queue.begin_action(
                job, expected, verified_confirmation=True, evidence=proof.evidence)
            self._read_action(job, intent, 'intent')
            proof, started = self._verify_action(job, intent, read_confirmation)
            self._read_action(job, intent, 'intent')
            self._fresh(proof, started)
            click_once(job, intent, proof)
            return intent
        except Exception as exc:
            raise StorySubmitError('单步动作未核实，先读取账本；已有intent禁止再次派发') from exc

    def reconcile_action(self, job, expected, *, read_result):
        """核对原intent结果；设置停用后仍可只读核对，不能因此开启下一动作。"""
        if not callable(read_result):
            raise StorySubmitError('缺少逐步结果只读核验器')
        try:
            self._read_action(job, expected, 'intent')
            started = self._now()
            proof = read_result(job, expected)
            if (type(proof) is not StoryActionResult or proof.applied is not True
                    or proof.result_chain_confirmed is not True):
                raise StorySubmitError('单步实际结果或原动作结果链未核实')
            self._execution(job, proof)
            self._step_identity(expected, proof)
            self._fresh(proof, started)
            self._read_action(job, expected, 'intent')
            self._fresh(proof, started)
            verified = self.queue.confirm_action(
                job, expected, verified_result=True, evidence=proof.evidence)
            return self._read_action(job, verified, 'verified', require_head=False)
        except Exception as exc:
            raise StorySubmitError('单步结果未核实，保留原意图，禁止重播或重复领奖') from exc
