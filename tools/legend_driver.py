"""传奇单步流程驱动；仅联接注入的证据回调，不包含设备、自动初始化或重试。"""
from dataclasses import dataclass

try:
    from .daily_race_plan import NeedsReview, game_day
    from .legend_plan import prepare_legend, recheck_legend_plan
    from .legend_store import LegendRecord, LegendSnapshot, _proof
    from .legend_submit import LegendSubmitter
except ImportError:
    from daily_race_plan import NeedsReview, game_day
    from legend_plan import prepare_legend, recheck_legend_plan
    from legend_store import LegendRecord, LegendSnapshot, _proof
    from legend_submit import LegendSubmitter


@dataclass(frozen=True)
class LegendCatalogEvidence:
    cards: tuple
    scan_complete: bool
    tickets: int
    confirmed: bool
    race_identity_confirmed: bool
    serial_owner_confirmed: bool
    free_ticket_confirmed: bool
    no_refill_confirmed: bool
    evidence: str
    observed_at: object
    valid_until: object


@dataclass(frozen=True)
class LegendAdapters:
    # Reads are observation only; navigation/selection requires a separate validated adapter.
    read_catalog: object = None
    read_entry: object = None
    click_once: object = None
    read_debit: object = None
    read_result: object = None


@dataclass(frozen=True)
class LegendStep:
    phase: str
    record: LegendRecord | None
    reason: str = ""


class LegendDriver:
    def __init__(self,store,*,read_settings,clock=None):
        self.store=store
        self.submitter=LegendSubmitter(store,read_settings=read_settings,clock=clock)

    def snapshot(self):
        """Read the existing transaction chain; never initialize or replace missing data."""
        return self.store.snapshot()

    def prepare_once(self,expected,*,read_catalog):
        """Persist one plan after a complete fresh catalogue; no target selection or input."""
        if type(expected) is not LegendSnapshot:
            raise NeedsReview("缺少预期传奇完整快照")
        try:
            if self.snapshot()!=expected:
                raise NeedsReview("传奇目录准备快照已变化")
            previous=expected.latest
            now=self.submitter._now()
            today=game_day(now)
            if previous is not None:
                if previous.run.day>today:
                    raise NeedsReview("传奇原局来自未来游戏日")
                if previous.run.phase not in ("completed","cancelled"):
                    raise NeedsReview("原传奇未决，先按原阶段核对")
                if previous.run.phase=="completed" and previous.run.day==today:
                    return LegendStep("quota_exhausted",previous,"当日已核实赛果，不再次准备")
            if not callable(read_catalog):
                raise NeedsReview("缺少完整目录只读适配器")
            started=self.submitter._now()
            proof=read_catalog(expected)
            if (type(proof) is not LegendCatalogEvidence
                    or any(getattr(proof,key) is not True for key in
                        ("confirmed","race_identity_confirmed","serial_owner_confirmed",
                         "free_ticket_confirmed","no_refill_confirmed","scan_complete"))):
                raise NeedsReview("完整目录、免费次数及设备归属未核实")
            _proof(proof.evidence)
            self.submitter._fresh(proof,started,before_refresh=True)
            prepared=prepare_legend(proof.cards,settings=self.submitter.read_settings(),
                now=self.submitter._now(),tickets=proof.tickets,scan_complete=proof.scan_complete,
                previous=previous.run if previous else None,cursor=expected.cursor)
            # A reader, settings callback or competing worker may have changed the original chain.
            if self.snapshot()!=expected:
                raise NeedsReview("读取目录期间原传奇账本已变化")
            self.submitter._fresh(proof,started,before_refresh=True)
            if game_day(self.submitter._now())!=today:
                raise NeedsReview("目录准备跨05点，不能沿用原日次数")
            if prepared.plan is None:
                return LegendStep(prepared.choice.status,previous,prepared.choice.reason)
            # Re-read settings immediately before the CAS write; submission still rechecks twice.
            recheck_legend_plan(prepared.plan,proof.cards,settings=self.submitter.read_settings(),
                now=self.submitter._now(),tickets=proof.tickets,scan_complete=proof.scan_complete)
            self.submitter._fresh(proof,started,before_refresh=True)
            if game_day(self.submitter._now())!=today:
                raise NeedsReview("目录落盘前已跨日")
            record=self.store.prepare(prepared.plan,expected=expected)
            if self.snapshot().latest!=record:
                raise NeedsReview("传奇准备落盘后读回不符")
            return LegendStep("prepared",record)
        except Exception as exc:
            raise NeedsReview("传奇准备未核实；先读原账本，不自动创建或重发任务") from exc

    def advance_once(self,expected,*,adapters):
        """One phase, at most one input; caller holds exclusive device ownership.

        Recovered submitting records only verify debit. Submitted records only verify
        their own result, even when settings are disabled. Terminal records never start
        the next game day. Read callbacks must not hide navigation or selection input.
        """
        if type(expected) is not LegendRecord or type(adapters) is not LegendAdapters:
            raise NeedsReview("缺少原传奇记录或明确适配器集合")
        try:
            expected.validate()
            if self.snapshot().latest!=expected:
                raise NeedsReview("原传奇阶段已变化，不使用旧调用派发")
            phase=expected.run.phase
            if phase in ("completed","cancelled"):
                return LegendStep(phase,expected)
            if phase=="prepared":
                record=self.submitter.submit_once(expected,
                    read_entry=adapters.read_entry,click_once=adapters.click_once)
            elif phase=="submitting":
                record=self.submitter.confirm_debit(expected,read_debit=adapters.read_debit)
            elif phase=="submitted":
                record=self.submitter.confirm_result(expected,read_result=adapters.read_result)
            else:
                raise NeedsReview("未知传奇阶段")
            if self.snapshot().latest!=record:
                raise NeedsReview("传奇单步后原记录读回不符")
            return LegendStep(record.run.phase,record)
        except Exception as exc:
            raise NeedsReview("传奇单步未核实；保留原局，禁止自动重试参赛") from exc
