"""每日批次单次提交；现场证据、当前设置及持久化意图均成立后才派发一次。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

try:
    from .daily_batch_plan import DailyBatchJournal, DailyBatchRun
    from .daily_race_plan import NeedsReview, game_day
    from .daily_race_settings import normalize_daily_settings
except ImportError:
    from daily_batch_plan import DailyBatchJournal, DailyBatchRun
    from daily_race_plan import NeedsReview, game_day
    from daily_race_settings import normalize_daily_settings

try:
    from .daily_difficulty_catalog import normalize_difficulty, validate_catalog, require_available
except ImportError:
    from daily_difficulty_catalog import normalize_difficulty, validate_catalog, require_available


def explicit_difficulty(value):
    """只接受明确规范值；具体可用性来自本次目录证据，不按名称推测难度。"""
    return (type(value) is str and bool(value) and len(value) <= 100
            and value == normalize_difficulty(value)
            and not any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value))

SHANGHAI = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class DailyEntryEvidence:
    day: str
    race: str
    difficulty: str
    unlocked_difficulties: tuple[str, ...]
    difficulties_complete: bool
    tickets: int
    batch: bool
    confirmed: bool
    free_tickets_confirmed: bool
    no_refill_confirmed: bool
    serial_owner_confirmed: bool
    evidence: str
    observed_at: datetime
    valid_until: datetime
    difficulty_catalog: dict | None = None


@dataclass(frozen=True)
class DailyFinalEvidence:
    # entry须来自已核实原导航链；弹窗背景模糊，不能单独恢复赛事身份。
    entry: DailyEntryEvidence
    selected: int
    selected_max: int
    tickets_after: int
    cost: int
    ticket_currency_confirmed: bool
    runner_confirmed: bool


class DailyBatchSubmitter:
    def __init__(self, journal: DailyBatchJournal, *, read_settings, clock=None):
        if not callable(read_settings):
            raise NeedsReview("缺少当前竞赛设置读取器")
        self.journal = journal
        self.read_settings = read_settings
        self.clock = clock if clock is not None else lambda: datetime.now(timezone.utc)

    @staticmethod
    def _aware(value):
        if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
            raise NeedsReview("提交时间或现场证据时间必须带明确时区")
        return value.astimezone(timezone.utc)

    def _now(self):
        return self._aware(self.clock())

    def _require_current_day(self, run):
        if game_day(self._now()) != run.day:
            raise NeedsReview("准备计划已跨游戏日，旧票数不得用于提交")

    def _fresh(self, proof, started):
        observed = self._aware(proof.observed_at)
        deadline = self._aware(proof.valid_until)
        now = self._now()
        if (not started <= observed <= now < deadline <= observed + timedelta(seconds=30)
                or now > started + timedelta(seconds=30)):
            raise NeedsReview("现场证据陈旧、来自未来、读取超时或期限无效")
        local = now.astimezone(SHANGHAI)
        refresh = local.replace(hour=5, minute=0, second=0, microsecond=0)
        if local >= refresh:
            refresh += timedelta(days=1)
        if deadline > refresh:
            raise NeedsReview("确认期限不得超过北京时间05:00票券刷新边界")

    def _stored(self, expected):
        if self.journal.load() != expected:
            raise NeedsReview("提交前账本不匹配，禁止动作")

    def _verify(self, expected, verify_entry):
        started = self._now()
        proof = verify_entry(expected)
        if type(proof) is not DailyEntryEvidence or any(
                getattr(proof, key) is not True for key in
                ("confirmed", "difficulties_complete", "free_tickets_confirmed",
                 "no_refill_confirmed", "serial_owner_confirmed", "batch")):
            raise NeedsReview("免费票券、批量开关、难度列表或设备串行归属未核实")
        self._fresh(proof, started)
        if (type(proof.tickets) is not int or proof.tickets != expected.tickets_before
                or any(getattr(proof, key) != getattr(expected, key)
                       for key in ("day", "race", "difficulty"))):
            raise NeedsReview("当前游戏日、赛事、具体难度或票数与计划不符")
        try:
            catalog = validate_catalog(proof.difficulty_catalog, race=expected.race)
            require_available(catalog, expected.difficulty)
        except ValueError as exc:
            raise NeedsReview("缺少当前赛事完整难度目录或所选难度不可用") from exc
        unlocked = proof.unlocked_difficulties
        if (type(unlocked) is not tuple or not unlocked
                or not 1 <= len(unlocked) <= 5
                or any(not explicit_difficulty(v) for v in unlocked)
                or len(set(unlocked)) != len(unlocked)
                or proof.difficulty not in unlocked
                or set(unlocked) != {v["id"] for v in catalog["options"] if v["available"]}):
            raise NeedsReview("已解锁难度列表不完整或不明确")
        if (type(proof.evidence) is not str or not proof.evidence.strip()
                or len(proof.evidence) > 500
                or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in proof.evidence)):
            raise NeedsReview("缺少有效现场证据引用")
        settings = self.read_settings()
        if type(settings) is not dict or "daily_race" not in settings:
            raise NeedsReview("当前每日竞赛设置缺失")
        config = normalize_daily_settings({"daily_race": settings["daily_race"]})["daily_race"]
        if config["enabled"] is not True or config["race"] != expected.race:
            raise NeedsReview("当前每日竞赛已停用或赛事已变化")
        selected = config["difficulty"]
        if not explicit_difficulty(selected) or selected != proof.difficulty:
            raise NeedsReview("实际难度不符合用户明确选择；最高难度旧设置须重新选择")
        self._fresh(proof, started)
        self._require_current_day(expected)
        return proof, started

    def submit_once(self, expected: DailyBatchRun, *, verify_entry, click_once) -> DailyBatchRun:
        """只读核验须返回新DailyEntryEvidence；旧True回调拒绝。

        click_once(pending, proof)须持有真实设备排他锁，在实际输入派发前
        复查proof.valid_until与游戏日，内部不得重试。返回值不代表扣票/完成。
        """
        if type(expected) is not DailyBatchRun:
            raise NeedsReview("必须提供已持久化的批次计划")
        expected.validate()
        if (expected.phase != "prepared" or expected.batch is not True
                or not explicit_difficulty(expected.difficulty)):
            raise NeedsReview("必须是具体难度且已核实批量模式的准备任务")
        if not callable(verify_entry) or not callable(click_once):
            raise NeedsReview("缺少现场核验或单次动作适配器")
        try:
            self._require_current_day(expected)
            self._stored(expected)
            self._verify(expected, verify_entry)
            pending = expected.submitting()
            self.journal.save(pending, expected=expected)
            self._stored(pending)
            proof, started = self._verify(pending, verify_entry)
            self._stored(pending)
            self._fresh(proof, started)
            self._require_current_day(pending)
            click_once(pending, proof)
            return pending
        except Exception as exc:
            raise NeedsReview("提交未核实，先读取账本；已有提交意图禁止重试参赛") from exc

    def submit_final_once(self, expected, *, read_confirmation, click_once):
        """真实扣票弹窗的单次提交；旧详情页按钮不能当成最终确认。

        复用submit_once的双重新帧核验、当前设置、日界与先落提交意图。
        回调必须返回由原导航链和最终确认读取器共同核实的DailyFinalEvidence。
        本方法不导航、不选择角色、不从模糊背景猜赛事，也不自行获取设备锁。
        """
        if not callable(read_confirmation) or not callable(click_once):
            raise NeedsReview("缺少最终确认读取或单次消费适配器")
        final = None
        def verify(run):
            nonlocal final
            final = read_confirmation(run)
            if (type(final) is not DailyFinalEvidence or type(final.entry) is not DailyEntryEvidence
                    or final.ticket_currency_confirmed is not True or final.runner_confirmed is not True
                    or any(type(getattr(final,k)) is not int for k in
                           ('selected','selected_max','tickets_after','cost'))
                    or final.selected != run.tickets_before or final.selected_max != run.tickets_before
                    or final.cost != final.selected or final.tickets_after != 0):
                raise NeedsReview("最终免费票、选马、全批数量或扣票变化未核实")
            return final.entry
        def dispatch(run, entry):
            return click_once(run, final)
        return self.submit_once(expected, verify_entry=verify, click_once=dispatch)
