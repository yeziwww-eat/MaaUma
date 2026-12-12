"""每日传奇离线单次提交与独立核对；无设备、自动重试或默认模式。"""
from dataclasses import dataclass
from datetime import datetime,timedelta,timezone

try:
    from .daily_race_plan import LegendCard,NeedsReview,game_day
    from .legend_plan import recheck_legend_plan
    from .legend_store import LegendRecord,_proof
except ImportError:
    from daily_race_plan import LegendCard,NeedsReview,game_day
    from legend_plan import recheck_legend_plan
    from legend_store import LegendRecord,_proof

SHANGHAI=timezone(timedelta(hours=8))


@dataclass(frozen=True)
class LegendEvidence:
    operation_id: str
    day: str
    target: str
    mode: str
    layout_digest: str
    confirmed: bool
    race_identity_confirmed: bool
    serial_owner_confirmed: bool
    evidence: str
    observed_at: datetime
    valid_until: datetime


@dataclass(frozen=True)
class LegendEntryEvidence(LegendEvidence):
    cards: tuple[LegendCard,...]
    scan_complete: bool
    tickets: int
    selected_target_confirmed: bool
    free_ticket_confirmed: bool
    no_refill_confirmed: bool


@dataclass(frozen=True)
class LegendDebitEvidence(LegendEvidence):
    tickets_before: int
    tickets_after: int
    free_ticket_confirmed: bool
    no_refill_confirmed: bool


@dataclass(frozen=True)
class LegendResultEvidence(LegendEvidence):
    result_id: str
    returned_to_lobby: bool


class LegendSubmitter:
    def __init__(self,store,*,read_settings,clock=None):
        if not callable(read_settings):raise NeedsReview('缺少当前传奇设置读取器')
        self.store=store
        self.read_settings=read_settings
        self.clock=clock if clock is not None else lambda:datetime.now(timezone.utc)

    @staticmethod
    def _aware(value):
        if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
            raise NeedsReview('传奇证据时间必须带明确时区')
        return value.astimezone(timezone.utc)

    def _now(self):return self._aware(self.clock())

    def _current_day(self,expected):
        if game_day(self._now())!=expected.run.day:
            raise NeedsReview('原传奇计划已跨游戏日，不能使用新次数提交或核销旧消费')

    def _fresh(self,proof,started,*,before_refresh=False):
        observed=self._aware(proof.observed_at)
        deadline=self._aware(proof.valid_until)
        now=self._now()
        if (not started<=observed<=now<deadline<=observed+timedelta(seconds=30)
                or now>started+timedelta(seconds=30)):
            raise NeedsReview('传奇现场证据陈旧、来自未来、读取过慢或已过期')
        if before_refresh:
            local=now.astimezone(SHANGHAI)
            refresh=local.replace(hour=5,minute=0,second=0,microsecond=0)
            if local>=refresh:refresh+=timedelta(days=1)
            if deadline>refresh:raise NeedsReview('传奇提交/扣票证据期限跨越05点刷新')

    def _stored(self,expected,phase):
        if type(expected) is not LegendRecord or expected.run.phase!=phase:
            raise NeedsReview('传奇阶段不允许该操作')
        expected.validate()
        if self.store.snapshot().latest!=expected:
            raise NeedsReview('传奇预期原局与账本不一致')

    def _identity(self,expected,proof):
        if (any(getattr(proof,key)!=getattr(expected.run,key)
                for key in ('operation_id','day','target'))
                or proof.mode!=expected.plan.mode or proof.layout_digest!=expected.plan.layout_digest
                or any(getattr(proof,key) is not True for key in
                       ('confirmed','race_identity_confirmed','serial_owner_confirmed'))):
            raise NeedsReview('原传奇局、目标、模式、列表链或设备归属未核实')
        _proof(proof.evidence)

    def _entry(self,expected,read_entry):
        started=self._now()
        proof=read_entry(expected)
        if (type(proof) is not LegendEntryEvidence
                or any(getattr(proof,key) is not True for key in
                       ('selected_target_confirmed','free_ticket_confirmed','no_refill_confirmed'))):
            raise NeedsReview('传奇实际选择、免费单次或无恢复条件未核实')
        self._identity(expected,proof)
        self._fresh(proof,started,before_refresh=True)
        self._settings(expected,proof)
        self._fresh(proof,started,before_refresh=True)
        self._current_day(expected)
        return proof,started

    def _settings(self,expected,proof):
        settings=self.read_settings()
        recheck_legend_plan(expected.plan,proof.cards,settings=settings,now=self._now(),
                           tickets=proof.tickets,scan_complete=proof.scan_complete)

    def submit_once(self,expected,*,read_entry,click_once):
        """回调必须保持排他锁并复查期限/当前日；只能提交原局一次，不隐藏重试。"""
        if not callable(read_entry) or not callable(click_once):
            raise NeedsReview('缺少传奇确认或单次输入适配器')
        try:
            self._stored(expected,'prepared')
            self._current_day(expected)
            proof,started=self._entry(expected,read_entry)
            self._stored(expected,'prepared')
            self._fresh(proof,started,before_refresh=True)
            self._current_day(expected)
            pending=self.store.begin(expected,verified_confirmation=True,evidence=proof.evidence)
            self._stored(pending,'submitting')
            proof,started=self._entry(pending,read_entry)
            self._stored(pending,'submitting')
            self._settings(pending,proof)
            self._fresh(proof,started,before_refresh=True)
            self._current_day(pending)
            click_once(pending,proof)
            return pending
        except Exception as exc:
            raise NeedsReview('传奇提交未核实，先读账本；已有意图禁止再次参赛') from exc

    def confirm_debit(self,expected,*,read_debit):
        """只读核对原游戏日1→0；刷新后票数不能核销旧意图。"""
        if not callable(read_debit):raise NeedsReview('缺少传奇扣票只读适配器')
        try:
            self._stored(expected,'submitting')
            self._current_day(expected)
            started=self._now()
            proof=read_debit(expected)
            if (type(proof) is not LegendDebitEvidence
                    or proof.free_ticket_confirmed is not True or proof.no_refill_confirmed is not True
                    or type(proof.tickets_before) is not int or proof.tickets_before!=1
                    or type(proof.tickets_after) is not int or proof.tickets_after!=0):
                raise NeedsReview('原传奇恰好单张免费票消费未核实')
            self._identity(expected,proof)
            self._fresh(proof,started,before_refresh=True)
            self._stored(expected,'submitting')
            self._fresh(proof,started,before_refresh=True)
            self._current_day(expected)
            submitted=self.store.confirm_debit(expected,tickets_after=0,verified_debit=True,evidence=proof.evidence)
            self._stored(submitted,'submitted')
            return submitted
        except Exception as exc:
            raise NeedsReview('传奇扣票未核实，保留原意图，禁止重复参赛') from exc

    def confirm_result(self,expected,*,read_result):
        """只读核实原赛果；允许跨日核对已有扣票，结果及游标同事务归档。"""
        if not callable(read_result):raise NeedsReview('缺少传奇赛果只读适配器')
        try:
            self._stored(expected,'submitted')
            if game_day(self._now())<expected.run.day:raise NeedsReview('时钟早于原传奇游戏日')
            started=self._now()
            proof=read_result(expected)
            if type(proof) is not LegendResultEvidence or proof.returned_to_lobby is not True:
                raise NeedsReview('传奇结果及返回大厅未核实')
            self._identity(expected,proof)
            _proof(proof.result_id)
            self._fresh(proof,started)
            self._stored(expected,'submitted')
            self._fresh(proof,started)
            if game_day(self._now())<expected.run.day:raise NeedsReview('结果核对时钟倒退')
            done=self.store.complete(expected,target=proof.target,result_id=proof.result_id,
                returned_to_lobby=True,verified_result=True,evidence=proof.evidence)
            self._stored(done,'completed')
            return done
        except Exception as exc:
            raise NeedsReview('传奇赛果未核实，保留原局，禁止重报或提前推进游标') from exc
