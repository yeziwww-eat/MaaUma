"""每日竞赛批次只读核对边界；不操作设备，不重报，不从点击返回推断完成。"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

try:
    from .daily_batch_plan import DailyBatchJournal, DailyBatchRun
    from .daily_race_plan import NeedsReview, game_day
except ImportError:
    from daily_batch_plan import DailyBatchJournal, DailyBatchRun
    from daily_race_plan import NeedsReview, game_day


@dataclass(frozen=True)
class DailyDebitEvidence:
    operation_id: str
    day: str
    race: str
    difficulty: str
    batch: bool
    tickets_before: int
    tickets_after: int
    target_count: int
    confirmed: bool
    batch_identity_confirmed: bool
    no_refill_confirmed: bool
    serial_owner_confirmed: bool
    evidence: str
    observed_at: datetime
    valid_until: datetime


@dataclass(frozen=True)
class DailyResultEvidence:
    operation_id: str
    day: str
    race: str
    difficulty: str
    ordinal: int
    result_id: str
    confirmed: bool
    batch_identity_confirmed: bool
    returned_to_lobby: bool
    serial_owner_confirmed: bool
    evidence: str
    observed_at: datetime
    valid_until: datetime


@dataclass(frozen=True)
class DailySummaryEvidence:
    operation_id: str
    day: str
    race: str
    difficulty: str
    count: int
    summary_id: str
    confirmed: bool
    batch_identity_confirmed: bool
    summary_complete: bool
    serial_owner_confirmed: bool
    evidence: str
    observed_at: datetime
    valid_until: datetime


class DailyBatchReconciler:
    def __init__(self, journal: DailyBatchJournal, *, clock=None):
        self.journal = journal
        self.clock = clock if clock is not None else lambda: datetime.now(timezone.utc)

    @staticmethod
    def _aware(value):
        if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
            raise NeedsReview('每日竞赛证据时间必须带明确时区')
        return value.astimezone(timezone.utc)

    def _now(self):
        return self._aware(self.clock())

    @staticmethod
    def _text(value):
        if (type(value) is not str or not value.strip() or len(value) > 500
                or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)):
            raise NeedsReview('结果标识或证据引用无效')

    def _fresh(self, proof, started):
        observed = self._aware(proof.observed_at)
        deadline = self._aware(proof.valid_until)
        now = self._now()
        if (not started <= observed <= now < deadline <= observed + timedelta(seconds=30)
                or now > started + timedelta(seconds=30)):
            raise NeedsReview('每日竞赛证据陈旧、来自未来、超时或有效期未核实')
        return now

    def _stored(self, expected, phase):
        if type(expected) is not DailyBatchRun or expected.phase != phase:
            raise NeedsReview('当前批次状态不允许该核对')
        expected.validate()
        if self.journal.load() != expected:
            raise NeedsReview('批次账本与预期不一致，保留现场')

    def _identity(self, expected, proof):
        if any(getattr(proof, key) != getattr(expected, key)
               for key in ('operation_id', 'day', 'race', 'difficulty')):
            raise NeedsReview('现场证据不属于原批次')
        if any(getattr(proof, key) is not True
               for key in ('confirmed', 'batch_identity_confirmed', 'serial_owner_confirmed')):
            raise NeedsReview('原批次身份、现场状态或串行归属未核实')
        self._text(proof.evidence)

    def confirm_debit(self, expected, *, read_debit):
        """仅原游戏日核对已提交批次实际扣票。跨日新票数不能核销旧意图。"""
        if not callable(read_debit):
            raise NeedsReview('缺少扣票只读适配器')
        try:
            phase = expected.phase if type(expected) is DailyBatchRun else None
            if phase not in ('submitting', 'result_saved'):
                raise NeedsReview('当前批次阶段不允许核对扣票')
            self._stored(expected, phase)
            if game_day(self._now()) != expected.day:
                raise NeedsReview('旧批次扣票未核实，刷新后的票数不能作为证明')
            started = self._now()
            proof = read_debit(expected)
            if type(proof) is not DailyDebitEvidence:
                raise NeedsReview('扣票证据类型不成立')
            self._identity(expected, proof)
            self._fresh(proof, started)
            if (proof.no_refill_confirmed is not True or type(proof.batch) is not bool
                    or proof.batch != expected.batch
                    or type(proof.tickets_before) is not int
                    or type(proof.tickets_after) is not int
                    or type(proof.target_count) is not int
                    or proof.tickets_before != expected.tickets_before
                    or proof.target_count != expected.target_count):
                raise NeedsReview('批量数量、扣票前值或无恢复条件不符')
            updated = expected.submitted(proof.tickets_after, evidence=proof.evidence)
            self._stored(expected, phase)
            self._fresh(proof, started)
            if game_day(self._now()) != expected.day:
                raise NeedsReview('核对期间已跨游戏日，保留旧批次未决')
            self.journal.save(updated, expected=expected)
            self._stored(updated, updated.phase)
            return updated
        except Exception as exc:
            raise NeedsReview('扣票尚未安全核实，先读取账本；禁止重复参赛') from exc

    def capture_summary(self, expected, *, read_summary, check_permit=None):
        """保存当前批次的整批汇总；未核扣票仍不是completed。"""
        if not callable(read_summary):
            raise NeedsReview('缺少整批汇总只读适配器')
        try:
            phase = expected.phase if type(expected) is DailyBatchRun else None
            if phase not in ('submitting', 'submitted'):
                raise NeedsReview('当前阶段不允许整批汇总')
            self._stored(expected, phase)
            if game_day(self._now()) < expected.day:
                raise NeedsReview('游戏日倒退')
            started = self._now()
            proof = read_summary(expected)
            if type(proof) is not DailySummaryEvidence:
                raise NeedsReview('整批汇总证据类型不成立')
            self._identity(expected, proof)
            self._fresh(proof, started)
            self._text(proof.summary_id)
            if proof.summary_complete is not True or type(proof.count) is not int:
                raise NeedsReview('汇总未完整核实')
            updated = expected.save_summary(proof.summary_id, count=proof.count, evidence=proof.evidence)
            self._stored(expected, phase)
            self._fresh(proof, started)

            def before_commit():
                if check_permit is not None:
                    check_permit()
                # 刷盘及父许可等待都可能跨过 05:00；以同一时刻核原帧和未核扣票的游戏日。
                now = self._fresh(proof, started)
                if phase == 'submitting' and game_day(now) != expected.day:
                    raise NeedsReview('汇总保存时已跨游戏日，保留原批次未决')

            self.journal.save(updated, expected=expected, before_commit=before_commit)
            self._stored(updated, updated.phase)
            return updated
        except Exception as exc:
            raise NeedsReview('整批汇总未核实，保留原批次；不得重参赛') from exc

    def append_result(self, expected, *, read_result):
        """一次追加一个已核实原场次；允许跨日核对已有扣票记录，不提交新赛事。"""
        if not callable(read_result):
            raise NeedsReview('缺少逐场赛果只读适配器')
        try:
            self._stored(expected, 'submitted')
            if game_day(self._now()) < expected.day:
                raise NeedsReview('当前游戏日早于原批次，须核对时间')
            if expected.debit_evidence is None:
                raise NeedsReview('旧批次缺少扣票凭证，须人工核对而非自动追加结果')
            started = self._now()
            proof = read_result(expected)
            if type(proof) is not DailyResultEvidence:
                raise NeedsReview('逐场结果证据类型不成立')
            self._identity(expected, proof)
            self._fresh(proof, started)
            self._text(proof.result_id)
            if (type(proof.ordinal) is not int or proof.ordinal != expected.cursor + 1
                    or proof.returned_to_lobby is not True):
                raise NeedsReview('逐场序号或已返回大厅证据不符')
            updated = expected.add_result(proof.result_id, target=proof.race,
                                          returned_to_lobby=True, evidence=proof.evidence)
            self._stored(expected, 'submitted')
            self._fresh(proof, started)
            self.journal.save(updated, expected=expected)
            self._stored(updated, updated.phase)
            return updated
        except Exception as exc:
            raise NeedsReview('原批次赛果未安全核实，先读取账本；禁止重复参赛或重复追加') from exc
