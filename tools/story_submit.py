"""剧情开播与完成核对边界；不连接设备，不执行跳过/领奖，不推断NEW含义。

开播仅允许一个经核实的免费已解锁目标。active持久化后最多调用一次打开。
逐步账本位于story_queue，离线证据协调器见story_action_submit；未绑定设备，不能藏在open_once回调中。
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

try:
    from .story_queue import StoryQueue, StoryJob, _text
    from .story_settings import merge_story_settings
except ImportError:
    from story_queue import StoryQueue, StoryJob, _text
    from story_settings import merge_story_settings


class StorySubmitError(ValueError):
    pass


@dataclass(frozen=True)
class StoryOpenConfirmation:
    kind: str
    target: str
    revision: str
    confirmed: bool
    free: bool
    unlocked: bool
    unread: bool
    no_spend_confirmed: bool
    skip_available: bool
    rewards_supported: bool
    serial_owner_confirmed: bool
    evidence: str
    observed_at: datetime
    valid_until: datetime


@dataclass(frozen=True)
class StoryCompletionEvidence:
    kind: str
    target: str
    revision: str
    confirmed: bool
    completed: bool
    skipped: bool
    rewards_claimed: bool
    serial_owner_confirmed: bool
    evidence: str
    observed_at: datetime
    valid_until: datetime


class StorySubmitter:
    def __init__(self, queue: StoryQueue, *, read_settings, clock=None):
        if not callable(read_settings):
            raise StorySubmitError('缺少当前剧情设置读取器')
        self.queue = queue
        self.read_settings = read_settings
        self.clock = clock if clock is not None else lambda: datetime.now(timezone.utc)

    @staticmethod
    def _aware(value):
        if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
            raise StorySubmitError('现场证据时间必须带明确时区')
        return value.astimezone(timezone.utc)

    def _now(self):
        return self._aware(self.clock())

    def _fresh(self, proof, started):
        observed = self._aware(proof.observed_at)
        deadline = self._aware(proof.valid_until)
        now = self._now()
        if not started <= observed <= now < deadline <= observed + timedelta(seconds=30):
            raise StorySubmitError('剧情证据陈旧、来自未来或有效期未核实')
        if now > started + timedelta(seconds=30):
            raise StorySubmitError('剧情现场读取超时')

    def _stored(self, expected, state):
        if type(expected) is not StoryJob or expected.state != state:
            raise StorySubmitError('剧情状态不允许该操作')
        current = next((job for job in self.queue.snapshot() if job.id == expected.id), None)
        if current != expected:
            raise StorySubmitError('剧情账本读回不一致，禁止动作')
        return current

    @staticmethod
    def _identity(expected, proof):
        if any(getattr(proof, key) != getattr(expected, key)
               for key in ('kind', 'target', 'revision')):
            raise StorySubmitError('现场剧情不是原待办对应的具体内容')
        _text(proof.evidence)

    def _verify_open(self, expected, read_confirmation):
        started = self._now()
        proof = read_confirmation(expected)
        if type(proof) is not StoryOpenConfirmation or any(
                getattr(proof, key) is not True for key in
                ('confirmed', 'free', 'unlocked', 'unread', 'no_spend_confirmed',
                 'skip_available', 'rewards_supported', 'serial_owner_confirmed')):
            raise StorySubmitError('具体剧情免费解锁、未读、跳过领奖能力或串行归属未核实')
        self._identity(expected, proof)
        self._fresh(proof, started)
        self._require_enabled(expected)
        self._fresh(proof, started)
        return proof, started

    def _require_enabled(self, expected):
        settings = self.read_settings()
        if type(settings) is not dict or 'story' not in settings:
            raise StorySubmitError('当前剧情配置缺失')
        config = merge_story_settings({}, {'story': settings['story']})['story']
        # A notification or unlock_queue switch is not authorization for a disabled kind.
        if config['enabled'] is not True or config[expected.kind] is not True:
            raise StorySubmitError('当前剧情类别未启用；通知不能覆盖范围设置')

    def open_once(self, expected, *, read_confirmation, open_once):
        """读取已核实的具体内容后，先落active并读回，复核新帧，只打开一次。

        open_once(active, proof)须持有设备串行锁，派发前复查valid_until。
        回调不得重试、跳过、领奖、付费解锁或开始另一剧情。
        """
        if not callable(read_confirmation) or not callable(open_once):
            raise StorySubmitError('缺少开播核验或单次打开适配器')
        try:
            self._stored(expected, 'pending')
            self._verify_open(expected, read_confirmation)
            active = self.queue.claim(expected=expected)
            self._stored(active, 'active')
            proof, started = self._verify_open(active, read_confirmation)
            self._stored(active, 'active')
            self._fresh(proof, started)
            open_once(active, proof)
            return active
        except Exception as exc:
            raise StorySubmitError('开播未完成核实，先读取账本；已有active禁止再次打开') from exc

    def reconcile(self, expected, *, read_completion):
        """只核对原active剧情；须有跳过、已领奖与具体内容完成证明，绝不点击。"""
        if not callable(read_completion):
            raise StorySubmitError('缺少完成状态只读适配器')
        try:
            self._stored(expected, 'active')
            if self.queue.actions(expected):
                raise StorySubmitError('已有逐步计划，须核实原执行及完整动作链后归档')
            started = self._now()
            proof = read_completion(expected)
            if type(proof) is not StoryCompletionEvidence or any(
                    getattr(proof, key) is not True for key in
                    ('confirmed', 'completed', 'skipped', 'rewards_claimed',
                     'serial_owner_confirmed')):
                raise StorySubmitError('剧情完成、跳过或已领奖证据未核实')
            self._identity(expected, proof)
            self._fresh(proof, started)
            self._stored(expected, 'active')
            if self.queue.actions(expected):
                raise StorySubmitError('取证期间出现逐步计划，须核实完整动作链')
            self._fresh(proof, started)
            done = self.queue.finish(expected, verified_complete=True, evidence=proof.evidence,
                                     expected_actions=())
            return self._stored(done, 'completed')
        except Exception as exc:
            raise StorySubmitError('剧情结果未核实，保留账本状态，禁止重播或重复领奖') from exc
