"""每日传奇纯计划和顺序游标。无文件、设备或默认模式。

计划及游标必须由后续持久化执行器原子关联保存；此模块不授权参赛。
"""
from dataclasses import dataclass, replace
from datetime import datetime
import hashlib
import json

try:
    from .daily_race_plan import (LegendCard, LegendChoice, RaceRun, NeedsReview,
                                   choose_legend, game_day)
    from .daily_race_settings import normalize_daily_settings
except ImportError:
    from daily_race_plan import (LegendCard, LegendChoice, RaceRun, NeedsReview,
                                choose_legend, game_day)
    from daily_race_settings import normalize_daily_settings


MAX_LEGEND_CARDS = 1000


def _text(value):
    if (type(value) is not str or not value.strip() or value != value.strip()
            or len(value) > 200 or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)):
        raise NeedsReview('传奇稳定身份必须为非空有界文本')
    return value


def _layout(cards, scan_complete):
    if (type(cards) is not tuple or len(cards) > MAX_LEGEND_CARDS
            or type(scan_complete) is not bool):
        raise NeedsReview('传奇列表须为完整明确的有界不可变观察')
    for card in cards:
        if type(card) is not LegendCard:
            raise NeedsReview('传奇列表含未知对象')
        _text(card.key)
        _text(card.name)
    # Existing selector validates positions, duplicate identities and exact flags.
    choice = choose_legend(list(cards), 'new', scan_complete=scan_complete)
    if choice.status == 'need_scan':
        raise NeedsReview('列表尚未完整扫描，不创建可执行计划')
    ordered = tuple(sorted(cards, key=lambda c:(c.page,c.row,c.column)))
    # NEW/selectability can legitimately change after results; they are not identity.
    raw = [(c.key,c.name,c.page,c.row,c.column) for c in ordered]
    digest = hashlib.sha256(json.dumps(raw,ensure_ascii=False,separators=(',',':')).encode('utf8')).hexdigest()
    return ordered, digest


@dataclass(frozen=True)
class LegendCursor:
    layout_digest: str
    last_key: str
    day: str
    operation_id: str
    result_id: str

    def validate(self):
        if (type(self.layout_digest) is not str or len(self.layout_digest) != 64
                or any(c not in '0123456789abcdef' for c in self.layout_digest)):
            raise NeedsReview('传奇游标列表身份无效')
        _text(self.last_key)
        _text(self.result_id)
        # Reuse strict day and operation identity checks, not a permissive date parse.
        RaceRun('legend',self.day,self.last_key,1,self.operation_id).validate()


@dataclass(frozen=True)
class LegendRunPlan:
    run: RaceRun
    mode: str
    configured_name: str
    layout_digest: str
    card: LegendCard
    cursor_before: LegendCursor | None

    def validate(self):
        if type(self.run) is not RaceRun:
            raise NeedsReview('传奇计划缺少原局')
        self.run.validate()
        if (self.run.kind != 'legend' or self.run.phase != 'prepared'
                or self.run.tickets_before != 1 or type(self.card) is not LegendCard
                or self.card.key != self.run.target or self.card.selectable is not True
                or self.mode not in ('name','new','sequence')
                or type(self.configured_name) is not str):
            raise NeedsReview('传奇计划与原目标不一致')
        _, digest = _layout((self.card,),True)
        # Full digest is validated syntactically here; preparation verifies its contents.
        if (type(self.layout_digest) is not str or len(self.layout_digest) != len(digest)
                or any(c not in '0123456789abcdef' for c in self.layout_digest)):
            raise NeedsReview('传奇计划列表身份损坏')
        if self.mode == 'name':
            selected=choose_legend([self.card],'name',name=self.configured_name,scan_complete=True)
            if selected.status!='selected':
                raise NeedsReview('指定名字与原传奇目标不一致')
        if self.mode == 'new' and self.card.is_new is not True:
            raise NeedsReview('仅NEW计划缺少原NEW目标')
        if self.cursor_before is not None:
            if type(self.cursor_before) is not LegendCursor:
                raise NeedsReview('传奇游标类型错误')
            self.cursor_before.validate()
            if self.cursor_before.day > self.run.day:
                raise NeedsReview('传奇游标来自未来游戏日')
            if self.mode == 'sequence' and self.cursor_before.layout_digest != self.layout_digest:
                raise NeedsReview('列表变化，不能沿用顺序游标')


@dataclass(frozen=True)
class LegendPreparation:
    choice: LegendChoice
    plan: LegendRunPlan | None = None


def prepare_legend(cards, *, settings, now, tickets, scan_complete,
                   previous=None, cursor=None):
    """完整扫描及当前设置核实后才创建原局。顺序模式从末项回到首项。"""
    if type(now) is not datetime or now.tzinfo is None or now.utcoffset() is None:
        raise NeedsReview('传奇计划必须使用明确时区时间')
    if type(settings) is not dict or 'daily_legend' not in settings:
        raise NeedsReview('缺少当前传奇设置')
    config = normalize_daily_settings({'daily_legend':settings['daily_legend']})['daily_legend']
    if config['enabled'] is not True:
        raise NeedsReview('每日传奇未启用')
    if type(tickets) is not int or tickets not in (0,1):
        raise NeedsReview('每日传奇单次免费额度未核实')
    ordered, digest = _layout(cards,scan_complete)
    day=game_day(now)
    if previous is not None:
        if type(previous) is not RaceRun:
            raise NeedsReview('传奇原局类型错误')
        previous.validate()
        if previous.kind != 'legend' or previous.day > day:
            raise NeedsReview('传奇账本类型或游戏日不一致')
        if previous.phase not in ('completed','cancelled'):
            raise NeedsReview('原传奇操作未决，跨日不允许重放')
        if previous.phase == 'completed' and previous.day == day:
            return LegendPreparation(LegendChoice('quota_exhausted',reason='当日传奇已有核实赛果'))
    if (config['mode']=='sequence' and previous is not None
            and previous.phase=='completed' and cursor is None):
        raise NeedsReview('已有完成记录但缺少顺序游标，禁止默认为第一项')
    if cursor is not None:
        if type(cursor) is not LegendCursor:
            raise NeedsReview('传奇游标类型错误')
        cursor.validate()
        if cursor.day > day:
            raise NeedsReview('传奇顺序游标来自未来游戏日')
        if config['mode']=='sequence' and cursor.layout_digest != digest:
            raise NeedsReview('传奇列表身份、名字或位置变化，需重新核实游标')
    if tickets == 0:
        return LegendPreparation(LegendChoice('quota_exhausted',reason='已核实剩余免费次数为零'))
    choice=choose_legend(list(ordered),config['mode'],name=config['name'],
        last_key=cursor.last_key if cursor is not None and config['mode']=='sequence' else None,
        scan_complete=True)
    if choice.status!='selected':
        return LegendPreparation(choice)
    run=RaceRun.prepare('legend',day,choice.card.key,tickets,previous)
    plan=LegendRunPlan(run,config['mode'],config['name'],digest,choice.card,cursor)
    plan.validate()
    return LegendPreparation(choice,plan)


def recheck_legend_plan(plan, cards, *, settings, now, tickets, scan_complete):
    """纯复核当前模式/列表/额度；不读账本，不替代双重新帧、CAS和串行锁。"""
    if type(plan) is not LegendRunPlan:
        raise NeedsReview('缺少原传奇计划')
    plan.validate()
    current=prepare_legend(cards,settings=settings,now=now,tickets=tickets,
                           scan_complete=scan_complete,cursor=plan.cursor_before)
    if (current.plan is None
            or any(getattr(current.plan.run,key)!=getattr(plan.run,key)
                   for key in ('kind','day','target','tickets_before'))
            or replace(current.plan,run=plan.run)!=plan):
        raise NeedsReview('传奇配置、游戏日、剩余次数或目标变化，禁止沿用原计划')
    return plan


def advance_legend_cursor(plan, completed):
    """只生成原计划完成后的新顺序游标；不得在开赛、扣票或失败时推进。"""
    if type(plan) is not LegendRunPlan or type(completed) is not RaceRun:
        raise NeedsReview('缺少完整原计划或赛果')
    plan.validate()
    completed.validate()
    if (completed.phase!='completed' or any(getattr(completed,key)!=getattr(plan.run,key)
            for key in ('kind','day','target','tickets_before','operation_id'))):
        raise NeedsReview('完成赛果不是原传奇计划对应的单局')
    if plan.mode!='sequence':
        return plan.cursor_before
    cursor=LegendCursor(plan.layout_digest,completed.target,completed.day,
                        completed.operation_id,completed.result_id)
    cursor.validate()
    return cursor
