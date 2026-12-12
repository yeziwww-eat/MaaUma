"""逐场动作协调器，仅注入回调；无设备导入或自动重放。

适配器必须使用新帧并持有真实DeviceLease；click_once在实际派发前复查
valid_until和设备锁，内部不重试。布尔凭证与离线测试不能替代实机证据。
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

try:
    from .nationwide_tour import (TourSettings, TourRules, TourObservation,
        select_characters, plan_tour, _venues, _text)
    from .tour_venue_start import TourVenueStartStore, TourVenueProgress
    from .tour_submit import TourSubmitError
    from .tour_choice_plan import choice_batch, plan_choice_tour, validate_choice_observation
except ImportError:
    from nationwide_tour import (TourSettings, TourRules, TourObservation,
        select_characters, plan_tour, _venues, _text)
    from tour_venue_start import TourVenueStartStore, TourVenueProgress
    from tour_submit import TourSubmitError
    from tour_choice_plan import choice_batch, plan_choice_tour, validate_choice_observation


@dataclass(frozen=True)
class TourVenueEvidence:
    job_id: str
    ordinal: int
    venue_id: str
    character_ids: tuple[str, ...]
    status: str  # start_confirmation / running / claimable / completed
    evidence: str
    confirmed: bool
    no_spend_confirmed: bool
    serial_owner_confirmed: bool
    single_action_confirmed: bool
    observed_at: datetime
    valid_until: datetime
    actual_end_at: datetime | None = None
    observation: TourObservation | None = None


class TourVenueSubmitter:
    def __init__(self, venues, *, read_configuration, clock=None):
        if type(venues) is not TourVenueStartStore or not callable(read_configuration):
            raise TourSubmitError("缺少原逐场账本或当前配置读取器")
        self.venues = venues
        self.read_configuration = read_configuration
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def _aware(value):
        if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
            raise TourSubmitError("逐场证据时间必须带明确时区")
        return value.astimezone(timezone.utc)

    def _now(self):
        return self._aware(self.clock())

    def _fresh(self, proof, started):
        observed, deadline, now = self._aware(proof.observed_at), self._aware(proof.valid_until), self._now()
        if not started <= observed <= now < deadline <= observed + timedelta(seconds=30):
            raise TourSubmitError("逐场证据陈旧、来自未来或期限未核实")
        if now > started + timedelta(seconds=30):
            raise TourSubmitError("逐场现场读取超时")

    def _stored(self, expected, ordinal, states):
        if (type(expected) is not TourVenueProgress or type(ordinal) is not int
                or not 0 <= ordinal < len(expected.venues)
                or expected.job.state != "start_intent"
                or expected.venues[ordinal].state not in states):
            raise TourSubmitError("逐场状态或索引不允许操作")
        if self.venues.snapshot(expected.job.id) != expected:
            raise TourSubmitError("逐场父子记录读回不一致")
        return expected.venues[ordinal]

    def _read(self, expected, ordinal, reader, statuses, *, action=False):
        if not callable(reader):
            raise TourSubmitError("缺少现场读取器")
        started = self._now()
        proof = reader(expected, ordinal)
        if (type(proof) is not TourVenueEvidence or proof.confirmed is not True
                or proof.serial_owner_confirmed is not True):
            raise TourSubmitError("现场身份或设备串行归属未核实")
        self._fresh(proof, started)
        item = expected.venues[ordinal]
        if (proof.job_id != expected.job.id or type(proof.ordinal) is not int
                or proof.ordinal != ordinal or proof.venue_id != item.venue_id
                or proof.character_ids != item.character_ids or proof.status not in statuses):
            raise TourSubmitError("现场证据不属于原批次本场角色组")
        _text(proof.evidence)
        if action and (proof.no_spend_confirmed is not True or proof.single_action_confirmed is not True):
            raise TourSubmitError("单场动作或无消费条件未核实")
        if proof.status != "start_confirmation":
            end = self._aware(proof.actual_end_at)
            if item.intent_at is None or end < item.intent_at:
                raise TourSubmitError("结束时间早于本场开始意图")
            if item.actual_end_at is not None and end != item.actual_end_at:
                raise TourSubmitError("本场实际结束时间与原记录不符")
            if proof.status == "running" and end <= self._now():
                raise TourSubmitError("运行中与实际到时矛盾")
            if proof.status in ("claimable", "completed") and end > self._now():
                raise TourSubmitError("未到本场实际结束时间")
        elif proof.actual_end_at is not None:
            raise TourSubmitError("未开始确认不能携带推算结束时间")
        self._fresh(proof, started)
        return proof, started

    def _start_policy(self, expected, ordinal, proof):
        settings, rules = self.read_configuration()
        if type(settings) is not TourSettings or type(rules) is not TourRules or settings.enabled is not True:
            raise TourSubmitError("当前巡演配置未启用或规则未核实")
        rules.validate()
        plan = expected.job.plan
        if (settings.venue_mode != plan.venue_mode or settings.character_mode != plan.character_mode
                or len(plan.venue_ids) > settings.concurrency
                or (settings.venue_mode == "specified" and settings.specified_venues != plan.venue_ids)
                or (rules.people_per_venue, rules.max_concurrent, rules.duration_seconds, rules.reuse_characters)
                != (plan.people_per_venue, plan.max_concurrent, plan.duration_seconds, plan.reuse_characters)
                or (plan.venue_mode == "sequential"
                    and self.venues.store.rotation_cursor() != plan.cursor_before)):
            raise TourSubmitError("原计划与当前配置、规则或轮换游标不一致")
        obs = proof.observation
        if type(obs) is not TourObservation or obs.confirmed is not True:
            raise TourSubmitError("缺少本次完整场地与可用候选观察")
        _text(obs.evidence)
        if obs.evidence != proof.evidence:
            raise TourSubmitError("候选观察未绑定本次现场帧")
        batch = choice_batch(plan)
        if ordinal == 0:
            from dataclasses import replace
            actual = (plan_choice_tour(settings, rules, obs, batch_key=batch, cursor=plan.cursor_before)
                      if batch is not None else plan_tour(settings, rules, obs, cursor=plan.cursor_before))
            if actual is None or replace(actual, evidence=plan.evidence) != plan:
                raise TourSubmitError("当前完整规划与原计划不符")
            if batch is not None:
                validate_choice_observation(plan, ordinal, obs)
            return
        remaining = plan.venue_ids[ordinal:]
        if plan.venue_mode == "sequential":
            if tuple(v.venue_id for v in obs.venues) != plan.cursor_after.venue_order:
                raise TourSubmitError("完整场地顺序改变，禁止按新下标续跑")
        projected = TourSettings(True, "specified", remaining, settings.character_mode,
                                 concurrency=settings.concurrency)
        _venues(projected, rules, obs, None)
        known_active = sum(v.state in ("running", "due_unclaimed", "claim_uncertain")
                           for v in expected.venues[:ordinal])
        if (type(obs.active_count) is not int or obs.active_count < known_active
                or obs.active_count + len(remaining) > min(rules.max_concurrent, settings.concurrency)):
            raise TourSubmitError("当前运行场数或剩余容量未核实")
        if batch is not None:
            validate_choice_observation(plan, ordinal, obs)
            return
        if settings.character_mode == "game_random" and (
                type(obs.game_random_groups) is not tuple or len(obs.game_random_groups) != len(remaining)):
            raise TourSubmitError("剩余各场游戏随机名单未核实")
        used = tuple(key for group in plan.character_groups[:ordinal] for key in group)
        for offset in range(len(remaining)):
            group = select_characters(settings.character_mode, obs.characters,
                people_per_venue=rules.people_per_venue, confirmed=obs.confirmed,
                evidence=obs.evidence, roster_complete=obs.roster_complete,
                roster_ranked_prefix=obs.roster_ranked_prefix,
                position_order_verified=obs.position_order_verified,
                game_random=obs.game_random_groups[offset] if settings.character_mode=="game_random" else None,
                reset_confirmed=obs.random_reset_confirmed,
                excluded_ids=() if rules.reuse_characters else used)
            if group != plan.character_groups[ordinal+offset]:
                raise TourSubmitError("本场或剩余场次名单与原计划不一致")
            used += group

    def start_once(self, expected, ordinal, *, read_confirmation, click_once):
        if not callable(click_once):
            raise TourSubmitError("缺少单次开始适配器")
        try:
            self._stored(expected, ordinal, ("planned",))
            before, first_started = self._read(expected, ordinal, read_confirmation, ("start_confirmation",), action=True)
            self._start_policy(expected, ordinal, before)
            self._stored(expected, ordinal, ("planned",))
            self._fresh(before, first_started)
            pending = self.venues.begin_start(expected, ordinal, now=self._now(),
                                             verified=True, evidence=before.evidence)
            self._stored(pending, ordinal, ("start_intent",))
            proof, started = self._read(pending, ordinal, read_confirmation, ("start_confirmation",), action=True)
            self._start_policy(pending, ordinal, proof)
            if proof.evidence == before.evidence:
                raise TourSubmitError("落盘后必须读取独立新帧")
            self._stored(pending, ordinal, ("start_intent",))
            self._fresh(proof, started)
            click_once(pending, ordinal, proof)
            return pending
        except Exception as exc:
            raise TourSubmitError("本场开始未确认；先读账本，已落盘意图禁止重放") from exc

    def confirm_running(self, expected, ordinal, *, read_status):
        try:
            self._stored(expected, ordinal, ("start_intent",))
            proof, started = self._read(expected, ordinal, read_status, ("running", "claimable"))
            self._stored(expected, ordinal, ("start_intent",))
            self._fresh(proof, started)
            result = self.venues.confirm_running(expected, ordinal, actual_end_at=proof.actual_end_at,
                now=self._now(), verified=True, evidence=proof.evidence)
            self._stored(result, ordinal, ("running",))
            return result
        except Exception as exc:
            raise TourSubmitError("本场实际运行尚未核实，保留开始意图") from exc

    def claim_once(self, expected, ordinal, *, read_status, click_once):
        if not callable(click_once):
            raise TourSubmitError("缺少单次领取适配器")
        try:
            self._stored(expected, ordinal, ("due_unclaimed",))
            before, first_started = self._read(expected, ordinal, read_status, ("claimable",), action=True)
            self._stored(expected, ordinal, ("due_unclaimed",))
            self._fresh(before, first_started)
            pending = self.venues.begin_claim(expected, ordinal, now=self._now(),
                verified_due=True, no_spend_confirmed=True, evidence=before.evidence)
            self._stored(pending, ordinal, ("claim_uncertain",))
            proof, started = self._read(pending, ordinal, read_status, ("claimable",), action=True)
            if proof.evidence == before.evidence:
                raise TourSubmitError("领取落盘后必须读取独立新帧")
            self._stored(pending, ordinal, ("claim_uncertain",))
            self._fresh(proof, started)
            click_once(pending, ordinal, proof)
            return pending
        except Exception as exc:
            raise TourSubmitError("本场领取未确认；先读账本，领取未决禁止重放") from exc

    def confirm_completed(self, expected, ordinal, *, read_status):
        try:
            self._stored(expected, ordinal, ("due_unclaimed", "claim_uncertain"))
            proof, started = self._read(expected, ordinal, read_status, ("completed",))
            self._stored(expected, ordinal, ("due_unclaimed", "claim_uncertain"))
            self._fresh(proof, started)
            result = self.venues.confirm_completed(expected, ordinal, now=self._now(),
                                                   verified=True, evidence=proof.evidence)
            self._stored(result, ordinal, ("completed",))
            return result
        except Exception as exc:
            raise TourSubmitError("本场已领取尚未核实，保留原状态且不补领") from exc
