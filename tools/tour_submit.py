"""巡演动作协调边界。只有注入回调，无设备/服务导入，不启动调度线程。

完整批次的开始/领取必须能由一个已核实的原子游戏动作完成；逐场按钮、
混合完成状态或部分领取不能套用此接口。未知规则仍禁止开始。
"""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

try:
    from .nationwide_tour import (TourStore, TourJob, TourPlan, TourSettings,
                                  TourRules, TourObservation, plan_tour)
except ImportError:
    from nationwide_tour import (TourStore, TourJob, TourPlan, TourSettings,
                                 TourRules, TourObservation, plan_tour)


class TourSubmitError(ValueError):
    pass


@dataclass(frozen=True)
class TourStartConfirmation:
    observation: TourObservation
    venue_ids: tuple[str, ...]
    character_groups: tuple[tuple[str, ...], ...]
    no_spend_confirmed: bool
    serial_owner_confirmed: bool
    batch_action_confirmed: bool
    observed_at: datetime
    valid_until: datetime


@dataclass(frozen=True)
class TourStatusEvidence:
    job_id: str
    venue_ids: tuple[str, ...]
    character_groups: tuple[tuple[str, ...], ...]
    status: str  # running / claimable / completed; never infer from timer alone
    actual_end_at: datetime  # verified completion time for the whole batch
    evidence: str
    confirmed: bool
    no_spend_confirmed: bool
    serial_owner_confirmed: bool
    batch_action_confirmed: bool
    observed_at: datetime
    valid_until: datetime


class TourSubmitter:
    def __init__(self, store: TourStore, *, read_configuration, clock=None):
        if not callable(read_configuration):
            raise TourSubmitError('缺少已核实的当前巡演配置/规则读取器')
        self.store = store
        self.read_configuration = read_configuration
        self.clock = clock if clock is not None else lambda: datetime.now(timezone.utc)

    @staticmethod
    def _aware(value):
        if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
            raise TourSubmitError('现场证据时间必须带明确时区')
        return value.astimezone(timezone.utc)

    def _now(self):
        return self._aware(self.clock())

    def _fresh(self, proof, read_started):
        observed = self._aware(proof.observed_at)
        deadline = self._aware(proof.valid_until)
        now = self._now()
        if not read_started <= observed <= now < deadline <= observed + timedelta(seconds=30):
            raise TourSubmitError('现场证据陈旧、来自未来或有效期未核实')
        if now > read_started + timedelta(seconds=30):
            raise TourSubmitError('现场读取超时')

    def _stored(self, expected, states):
        if type(expected) is not TourJob or expected.state not in states:
            raise TourSubmitError('巡演状态不允许该操作')
        current = next((j for j in self.store.snapshot() if j.id == expected.id), None)
        if current != expected:
            raise TourSubmitError('巡演账本读回不一致，禁止动作')
        return current

    def _start_confirmation(self, plan, read_confirmation):
        read_started = self._now()
        proof = read_confirmation(plan)
        if (type(proof) is not TourStartConfirmation
                or proof.no_spend_confirmed is not True
                or proof.serial_owner_confirmed is not True
                or proof.batch_action_confirmed is not True):
            raise TourSubmitError('开始确认页、无消费或设备串行归属未核实')
        self._fresh(proof, read_started)
        settings, rules = self.read_configuration()
        if type(settings) is not TourSettings or type(rules) is not TourRules:
            raise TourSubmitError('巡演配置或规则不是已核实模型')
        actual = plan_tour(settings, rules, proof.observation,
                           cursor=self.store.rotation_cursor())
        if (actual is None or type(plan) is not TourPlan
                or replace(actual, evidence=plan.evidence) != plan
                or proof.venue_ids != plan.venue_ids
                or proof.character_groups != plan.character_groups):
            raise TourSubmitError('现场选择、规则、可用状态或当前配置与计划不符')
        self._fresh(proof, read_started)
        return proof, read_started, settings

    def start_once(self, request_key, plan, *, read_confirmation, click_once):
        """新请求先持久化，再复核并派发一次；旧开始意图不能再次调用动作。

        回调须使用新帧、持有真实设备串行锁，并核实批次原子提交语义。
        click_once(job, proof)在实际派发前须复查proof.valid_until，内部不得重试。
        """
        if not callable(read_confirmation) or not callable(click_once):
            raise TourSubmitError('缺少开始确认或单次动作适配器')
        try:
            _, _, settings = self._start_confirmation(plan, read_confirmation)
            pending = self.store.record_start_intent(
                request_key, plan, now=self._now(), settings=settings)
            self._stored(pending, ('start_intent',))
            proof, started, _ = self._start_confirmation(plan, read_confirmation)
            self._stored(pending, ('start_intent',))
            self._fresh(proof, started)
            click_once(pending, proof)
            return pending
        except Exception as exc:
            raise TourSubmitError('开始结果未确认，先读取账本；已落盘意图禁止重放') from exc

    def _status(self, expected, read_status, statuses, *, action=False):
        read_started = self._now()
        proof = read_status(expected)
        if (type(proof) is not TourStatusEvidence or proof.confirmed is not True
                or proof.serial_owner_confirmed is not True):
            raise TourSubmitError('巡演状态或串行设备归属未核实')
        self._fresh(proof, read_started)
        if (proof.job_id != expected.id or proof.venue_ids != expected.plan.venue_ids
                or proof.character_groups != expected.plan.character_groups
                or proof.status not in statuses):
            raise TourSubmitError('状态凭证不属于当前整批巡演')
        end = self._aware(proof.actual_end_at)
        if end < expected.created_at:
            raise TourSubmitError('结束时间早于当前开始意图，疑似旧批次')
        if expected.actual_end_at is not None and end != expected.actual_end_at:
            raise TourSubmitError('结束时间与已核实批次不符')
        if type(proof.evidence) is not str or not proof.evidence.strip():
            raise TourSubmitError('缺少现场证据引用')
        if action and (proof.no_spend_confirmed is not True or proof.batch_action_confirmed is not True):
            raise TourSubmitError('领取页无消费条件尚未核实')
        if proof.status == 'running' and end <= self._now():
            raise TourSubmitError('运行中状态与结束时间矛盾，须重新核实')
        if proof.status in ('claimable', 'completed') and self._now() < end:
            raise TourSubmitError('尚未到已核实的实际结束时间')
        self._fresh(proof, read_started)
        return proof, read_started

    def confirm_running(self, expected, *, read_status):
        """只核对开始结果，真实整批结束时间写入后才推进轮换游标。"""
        if not callable(read_status):
            raise TourSubmitError('缺少开始后只读核对适配器')
        try:
            self._stored(expected, ('start_intent',))
            proof, started = self._status(expected, read_status, ('running', 'claimable'))
            self._fresh(proof, started)
            result = self.store.confirm_running(expected, actual_end_at=proof.actual_end_at,
                now=self._now(), verified=True, evidence=proof.evidence)
            return self._stored(result, ('running', 'due_unclaimed'))
        except Exception as exc:
            raise TourSubmitError('未核实已开始，保留账本状态且禁止再次开始') from exc

    def claim_once(self, expected, *, read_status, click_once):
        """只接受持久化due_unclaimed；到时不等于可领取，须前后两次核验。

        关闭新巡演开关不阻止已有批次的无消费领取；不重新开始或自动补领。
        """
        if not callable(read_status) or not callable(click_once):
            raise TourSubmitError('缺少可领取核验或单次领取适配器')
        try:
            self._stored(expected, ('due_unclaimed',))
            proof, started = self._status(expected, read_status, ('claimable',), action=True)
            self._fresh(proof, started)
            pending = self.store.begin_claim(expected, now=self._now(),
                                             verified_due=True, evidence=proof.evidence)
            self._stored(pending, ('claim_uncertain',))
            proof, started = self._status(pending, read_status, ('claimable',), action=True)
            self._stored(pending, ('claim_uncertain',))
            self._fresh(proof, started)
            click_once(pending, proof)
            return pending
        except Exception as exc:
            raise TourSubmitError('领取结果未确认，先读取账本；领取未决禁止重放') from exc

    def confirm_completed(self, expected, *, read_status):
        """仅核对原批次的实际完成标记；不点击、不按点击返回值归档。"""
        if not callable(read_status):
            raise TourSubmitError('缺少已完成只读核对适配器')
        try:
            self._stored(expected, ('due_unclaimed', 'claim_uncertain'))
            proof, started = self._status(expected, read_status, ('completed',))
            self._fresh(proof, started)
            result = self.store.confirm_completed(expected, now=self._now(),
                                                  verified=True, evidence=proof.evidence)
            return self._stored(result, ('completed',))
        except Exception as exc:
            raise TourSubmitError('未核实整批已领取，保留账本状态且禁止重复领取') from exc
