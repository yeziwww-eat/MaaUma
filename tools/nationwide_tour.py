"""全国巡演离线框架：不导入设备、OCR、网络或服务。

TourSettings 默认关闭；TourRules 未核实规则均为 None。
plan_tour 只处理 confirmed=True 且带 evidence 的明确观察，未知抛 NeedsReview，
已确认的不可用目标抛 TourSkipped；随机名单只能来自重置后的游戏随机结果。
TourStore 显式 initialize 后按 record_start_intent -> confirm_running ->
refresh_due -> begin_claim -> confirm_completed 记录状态。外部动作必须在对应意图
成功落盘之后才执行；本模块没有执行器。重启仅查询，不重放开始或领取。
scheduling_hint 按确认的 actual_end_at 预约检查并让出设备，不用配置时长推算。
所有时间必须带时区，数据库保存 UTC。整批模式只有一个确认的结束时间；
若各场结束时间不一致，整批调用方必须先核实可代表整批完成的实际结束时间。
逐场模式由tour_venue_start保存独立开始进度；禁止调用整批状态迁移，不推进游标。
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
import json
import os
import sqlite3
import uuid


TOUR_SCHEMA = 5
MAX_TOUR_RECORDS = 5000


class TourError(ValueError):
    """输入、持久化或 CAS 不安全，禁止继续外部操作。"""


class NeedsReview(TourError):
    """没有可执行计划；issues 保留待核实问题。"""

    def __init__(self, *issues: str):
        self.issues = tuple(issues)
        super().__init__("NeedsReview: " + "; ".join(issues))


class TourSkipped(TourError):
    """按已确认策略安全跳过，不替换目标或推进游标。"""


def _text(value):
    if (type(value) is not str or not value.strip() or len(value) > 2000
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)):
        raise TourError("标识或证据必须是非空有界文本")
    return value


def _positive(value):
    if type(value) is not int or value <= 0:
        raise TourError("人数、并发和时长必须是已确认的正整数")
    return value


def _time(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise TourError("时间必须带时区，不推测本地时间")
    return value.astimezone(timezone.utc)


def _stamp(value):
    return _time(value).isoformat(timespec="microseconds")


def _read_time(value):
    if value is None:
        return None
    try:
        result = _time(datetime.fromisoformat(value))
        if _stamp(result) != value:
            raise TourError("数据库时间不是规范 UTC")
        return result
    except (ValueError, TypeError) as exc:
        raise TourError("巡演时间损坏") from exc


@dataclass(frozen=True)
class TourSettings:
    enabled: bool = False
    venue_mode: str | None = None  # specified / sequential
    specified_venues: tuple[str, ...] = ()
    character_mode: str | None = None  # game_random / lowest_affinity
    concurrency: int = 3


@dataclass(frozen=True)
class TourRules:
    people_per_venue: int | None = None
    max_concurrent: int | None = None
    tail_policy: str | None = None  # stop / partial（允许可用场地不足一批）
    wrap_policy: str | None = None  # stop / wrap（与 partial 组合时可在本批补足）
    reuse_completed_venues: bool | None = None
    reuse_characters: bool | None = None
    duration_seconds: int | None = None  # 不能代替已开始任务的实际结束时间

    def review_issues(self):
        questions = (
            ("people_per_venue", "每场人数待核实"),
            ("max_concurrent", "并发上限待核实"),
            ("tail_policy", "尾部不足三场的策略待核实"),
            ("wrap_policy", "轮换回绕策略待核实"),
            ("reuse_completed_venues", "已完成场地能否重用待核实"),
            ("reuse_characters", "场地间赛马娘能否重复使用待核实"),
            ("duration_seconds", "计划实际时长待核实"),
        )
        return tuple(question for field, question in questions if getattr(self, field) is None)

    def validate(self):
        if self.review_issues():
            raise NeedsReview(*self.review_issues())
        for value in (self.people_per_venue, self.max_concurrent, self.duration_seconds):
            _positive(value)
        if self.tail_policy not in ("stop", "partial") or self.wrap_policy not in ("stop", "wrap"):
            raise TourError("未知尾部或回绕策略")
        if type(self.reuse_completed_venues) is not bool or type(self.reuse_characters) is not bool:
            raise TourError("复用规则必须明确为 bool")


@dataclass(frozen=True)
class Venue:
    venue_id: str
    available: bool | None = None  # 灰色项明确为 False
    completed: bool | None = None


@dataclass(frozen=True)
class Character:
    character_id: str
    affinity: int | None = None
    available: bool | None = None
    locked: bool | None = None


@dataclass(frozen=True)
class TourObservation:
    venues: tuple[Venue, ...] = ()  # 已确认的完整场地顺序，不能传 OCR 猜测
    characters: tuple[Character, ...] = ()
    confirmed: bool = False
    evidence: str | None = None
    roster_complete: bool = False
    active_count: int | None = None
    game_random_groups: tuple[tuple[str, ...], ...] | None = None
    random_reset_confirmed: bool = False
    roster_ranked_prefix: bool = False  # 已核实游戏亲密度升序、从顶端起无漏项的可用前缀
    position_order_verified: bool = False


@dataclass(frozen=True)
class RotationCursor:
    venue_order: tuple[str, ...]
    next_index: int


def _cursor(value):
    if value is None:
        return
    if (not isinstance(value, RotationCursor) or type(value.venue_order) is not tuple
            or not value.venue_order or type(value.next_index) is not int
            or not 0 <= value.next_index <= len(value.venue_order)):
        raise TourError("轮换游标损坏")
    for key in value.venue_order:
        _text(key)
    if len(set(value.venue_order)) != len(value.venue_order):
        raise TourError("轮换标识重复")


def select_characters(mode, characters, *, people_per_venue=None, confirmed=False,
                      evidence=None, roster_complete=False, game_random=None,
                      reset_confirmed=False, excluded_ids=(), roster_ranked_prefix=False,
                      position_order_verified=False):
    """纯逻辑选一场。未核实游戏排序前缀时，最低五名截止并列须复核。"""
    if confirmed is not True or evidence is None:
        raise NeedsReview("赛马娘身份、可用和锁定状态须核实并提供证据")
    _text(evidence)
    if people_per_venue is None:
        raise NeedsReview("每场人数待核实")
    _positive(people_per_venue)
    if type(characters) is not tuple or type(excluded_ids) is not tuple:
        raise TourError("候选和排除名单必须是 tuple")
    candidates = {}
    for char in characters:
        if not isinstance(char, Character):
            raise TourError("赛马娘观察类型错误")
        key = _text(char.character_id)
        if key in candidates:
            raise NeedsReview("赛马娘稳定标识重复")
        if type(char.available) is not bool or type(char.locked) is not bool:
            raise NeedsReview("赛马娘可用或锁定状态待核实")
        candidates[key] = char
    for key in excluded_ids:
        _text(key)
    eligible = {key: char for key, char in candidates.items()
                if char.available and not char.locked and key not in excluded_ids}
    if mode == "game_random":
        if reset_confirmed is not True or game_random is None:
            raise NeedsReview("须核实重置后的游戏随机名单，不在本地随机")
        if (type(game_random) is not tuple or len(game_random) != people_per_venue
                or any(type(key) is not str for key in game_random)
                or len(set(game_random)) != len(game_random)
                or any(key not in eligible for key in game_random)):
            raise NeedsReview("游戏随机名单人数、身份、锁定或复用状态不符")
        return game_random
    if mode != "lowest_affinity":
        raise NeedsReview("选人模式须明确为游戏随机或最低亲密度五名")
    if people_per_venue != 5:
        raise NeedsReview("已确认最低五名，但每场人数不是五名，分配规则待核实")
    if roster_ranked_prefix is True:
        ranked = tuple(eligible.values())
        if position_order_verified is True:
            if (len(ranked) < 5 or any(not c.character_id.startswith('position:')
                    or c.affinity is not None for c in ranked)):
                raise NeedsReview('位置升序证据要求至少五个无身份/数值的已核实卡位')
            return tuple(c.character_id for c in ranked[:5])
        if any(type(c.affinity) is not int or c.affinity < 0 for c in ranked):
            raise NeedsReview("排序前缀内所有可用候选的亲密度须为非负整数")
        if len(ranked) < 5:
            raise NeedsReview("排序前缀内可用候选不足五名")
        if any(a.affinity > b.affinity for a, b in zip(ranked, ranked[1:])):
            raise NeedsReview("排序前缀内可用候选的亲密度须为非降序")
        return tuple(c.character_id for c in ranked[:5])
    if roster_complete is False:
        zero_ids = sorted(key for key, char in eligible.items()
                          if type(char.affinity) is int and char.affinity == 0)
        if len(zero_ids) >= 5:
            return tuple(zero_ids[:5])
    if roster_complete is not True:
        raise NeedsReview("最低五名需要已核实的完整可用名单")
    if any(type(c.affinity) is not int or c.affinity < 0 for c in eligible.values()):
        raise NeedsReview("所有可用候选的亲密度数值待核实")
    ordered = sorted(eligible.values(), key=lambda c: (c.affinity, c.character_id))
    if len(ordered) < 5:
        raise NeedsReview("排除不可用、锁定和禁止复用项后不足五名")
    if len(ordered) > 5 and ordered[4].affinity == ordered[5].affinity:
        raise NeedsReview("第五名截止处并列，游戏排序或明确名单待核实")
    return tuple(c.character_id for c in ordered[:5])


@dataclass(frozen=True)
class TourPlan:
    venue_mode: str
    character_mode: str
    venue_ids: tuple[str, ...]
    character_groups: tuple[tuple[str, ...], ...]
    people_per_venue: int
    max_concurrent: int
    duration_seconds: int
    reuse_characters: bool
    evidence: str
    cursor_before: RotationCursor | None = None
    cursor_after: RotationCursor | None = None


def _venues(settings, rules, observation, cursor):
    if type(observation.venues) is not tuple or not observation.venues:
        raise NeedsReview("须提供核实的完整场地顺序和稳定标识")
    venues = {}
    for venue in observation.venues:
        if not isinstance(venue, Venue):
            raise TourError("场地观察类型错误")
        key = _text(venue.venue_id)
        if key in venues:
            raise NeedsReview("场地稳定标识重复")
        if (type(venue.available) is not bool or
                (type(venue.completed) is not bool and not
                 (venue.completed is None and rules.reuse_completed_venues is True))):
            raise NeedsReview("场地可用、灰色和完成状态待核实")
        venues[key] = venue
    available = {key for key, venue in venues.items()
                 if venue.available and (rules.reuse_completed_venues or venue.completed is False)}
    if settings.venue_mode == "specified":
        selected = settings.specified_venues
        if type(selected) is not tuple or not selected:
            raise NeedsReview("指定场地尚未配置并核实")
        for key in selected:
            _text(key)
        if len(set(selected)) != len(selected):
            raise TourError("指定场地重复")
        if any(key not in venues for key in selected):
            raise NeedsReview("指定场地未找到，禁止替换")
        if any(key not in available for key in selected):
            raise TourSkipped("指定场地不可用，整批跳过且不替换")
        return selected, None
    if settings.venue_mode != "sequential":
        raise NeedsReview("场地模式须明确为指定或顺序")
    # 已占槽包括运行及待领取，不能一律先选满三场再因容量不足拒绝全部空槽。
    # 两种选人规划共用此边界；指定场地仍整批检查，绝不静默裁剪用户名单。
    if type(observation.active_count) is not int or observation.active_count < 0:
        raise NeedsReview("当前实际占槽数待核实")
    capacity = min(settings.concurrency, rules.max_concurrent) - observation.active_count
    if capacity <= 0:
        raise NeedsReview("没有已核实的剩余并发容量")
    _cursor(cursor)
    order = tuple(venues)
    if cursor is not None and cursor.venue_order != order:
        raise NeedsReview("场地顺序与持久化游标不符，禁止按新下标猜测续跑")
    start = cursor.next_index if cursor is not None else 0
    indices = [i for i in range(start, len(order)) if order[i] in available]
    if rules.wrap_policy == "wrap" and (
            not indices or (rules.tail_policy == "partial" and len(indices) < capacity)):
        indices.extend(i for i in range(start) if order[i] in available)
    if not indices:
        raise TourSkipped("没有后续可用场地或已按确认策略停止轮换")
    if len(indices) < capacity and rules.tail_policy == "stop":
        raise TourSkipped("尾部不足一批，按确认策略停止且不推进游标")
    indices = indices[:capacity]
    return tuple(order[i] for i in indices), RotationCursor(order, indices[-1] + 1)


def plan_tour(settings, rules, observation, *, cursor=None):
    """关闭返回 None；不确定抛 NeedsReview，不输出半成品。"""
    if not isinstance(settings, TourSettings) or type(settings.enabled) is not bool:
        raise TourError("巡演开关必须是 bool")
    if type(settings.concurrency) is not int or not 1 <= settings.concurrency <= 3:
        raise TourError("巡演并发必须是1到3的整数")
    if not settings.enabled:
        return None
    if not isinstance(rules, TourRules) or not isinstance(observation, TourObservation):
        raise TourError("规则或观察类型错误")
    rules.validate()
    if observation.confirmed is not True or observation.evidence is None:
        raise NeedsReview("场地和选人输入须核实并提供证据")
    _text(observation.evidence)
    if type(observation.active_count) is not int or observation.active_count < 0:
        raise NeedsReview("当前实际运行场数待核实")
    selected, after = _venues(settings, rules, observation, cursor)
    if len(selected) + observation.active_count > min(settings.concurrency, rules.max_concurrent):
        raise NeedsReview("超出配置或已核实的剩余并发容量")
    if (settings.character_mode == "game_random"
            and (type(observation.game_random_groups) is not tuple
                 or len(observation.game_random_groups) != len(selected))):
        raise NeedsReview("须逐场核实重置后的游戏随机名单")
    groups, used = [], ()
    for index, _ in enumerate(selected):
        group = select_characters(
            settings.character_mode, observation.characters,
            people_per_venue=rules.people_per_venue, confirmed=observation.confirmed,
            evidence=observation.evidence, roster_complete=observation.roster_complete,
            roster_ranked_prefix=observation.roster_ranked_prefix,
            position_order_verified=observation.position_order_verified,
            game_random=(observation.game_random_groups[index]
                         if settings.character_mode == "game_random" else None),
            reset_confirmed=observation.random_reset_confirmed,
            excluded_ids=() if rules.reuse_characters else used)
        groups.append(group)
        used += group
    result = TourPlan(settings.venue_mode, settings.character_mode, selected, tuple(groups),
                      rules.people_per_venue, rules.max_concurrent, rules.duration_seconds,
                      rules.reuse_characters, observation.evidence,
                      cursor if settings.venue_mode == "sequential" else None, after)
    _validate_plan(result)
    return result


def _validate_plan(plan):
    if not isinstance(plan, TourPlan):
        raise TourError("必须提供已经核实的 TourPlan")
    if plan.venue_mode not in ("specified", "sequential") or plan.character_mode not in (
            "game_random", "lowest_affinity"):
        raise TourError("计划模式损坏")
    for value in (plan.people_per_venue, plan.max_concurrent, plan.duration_seconds):
        _positive(value)
    _text(plan.evidence)
    if (type(plan.venue_ids) is not tuple or not plan.venue_ids
            or any(type(v) is not str for v in plan.venue_ids)
            or len(set(plan.venue_ids)) != len(plan.venue_ids)
            or len(plan.venue_ids) > plan.max_concurrent
            or type(plan.character_groups) is not tuple
            or len(plan.character_groups) != len(plan.venue_ids)
            or type(plan.reuse_characters) is not bool):
        raise TourError("计划场地、人数或并发结构损坏")
    for key in plan.venue_ids:
        _text(key)
    if plan.character_mode == "lowest_affinity" and plan.people_per_venue != 5:
        raise TourError("最低亲密度必须选择五名")
    used = set()
    for group in plan.character_groups:
        if (type(group) is not tuple or len(group) != plan.people_per_venue
                or any(type(key) is not str for key in group) or len(set(group)) != len(group)):
            raise TourError("计划选人结构损坏")
        for key in group:
            _text(key)
        if not plan.reuse_characters and used.intersection(group):
            raise TourError("计划违反禁止复用规则")
        used.update(group)
    _cursor(plan.cursor_before)
    _cursor(plan.cursor_after)
    if plan.venue_mode == "specified":
        if plan.cursor_before is not None or plan.cursor_after is not None:
            raise TourError("指定模式不能更改游标")
    elif (plan.cursor_after is None or len(plan.venue_ids) > 3
          or any(key not in plan.cursor_after.venue_order for key in plan.venue_ids)
          or (plan.cursor_before is not None
              and plan.cursor_before.venue_order != plan.cursor_after.venue_order)):
        raise TourError("顺序计划游标损坏")


def _cursor_data(data):
    if data is None:
        return None
    if type(data) is not dict or set(data) != {"venue_order", "next_index"} or type(data["venue_order"]) is not list:
        raise TourError("轮换记录格式损坏")
    result = RotationCursor(tuple(data["venue_order"]), data["next_index"])
    _cursor(result)
    return result


def _plan_json(plan):
    _validate_plan(plan)
    return json.dumps(asdict(plan), ensure_ascii=False, sort_keys=True)


def _plan_data(raw):
    try:
        data = json.loads(raw)
        if (type(data) is not dict or type(data.get("venue_ids")) is not list
                or type(data.get("character_groups")) is not list
                or any(type(group) is not list for group in data["character_groups"])):
            raise TourError("计划格式损坏")
        data["venue_ids"] = tuple(data["venue_ids"])
        data["character_groups"] = tuple(tuple(group) for group in data["character_groups"])
        data["cursor_before"] = _cursor_data(data["cursor_before"])
        data["cursor_after"] = _cursor_data(data["cursor_after"])
        result = TourPlan(**data)
        _validate_plan(result)
        return result
    except (ValueError, TypeError, KeyError) as exc:
        raise TourError("巡演计划记录损坏") from exc


STATES = ("start_intent", "running", "due_unclaimed", "claim_uncertain", "completed", "needs_review")


@dataclass(frozen=True)
class TourJob:
    id: str
    request_key: str
    state: str
    version: int
    token: str
    plan: TourPlan
    created_at: datetime
    updated_at: datetime
    actual_end_at: datetime | None
    start_evidence: str | None
    claim_at: datetime | None
    claim_evidence: str | None
    completion_evidence: str | None
    reason: str | None
    execution_mode: str


@dataclass(frozen=True)
class SchedulingHint:
    release_device: bool
    next_check_at: datetime | None
    action: str  # wait / verify_due / needs_review / none


def scheduling_hint(job, *, now):
    """只提供检查建议，不提供开始/领取命令；关闭配置不影响已有任务的恢复。"""
    current = _time(now)
    if job.execution_mode == "per_venue":
        return SchedulingHint(True, None, "none" if job.state == "completed" else "needs_review")
    if job.state == "running":
        if job.actual_end_at is None:
            raise TourError("运行中缺少确认结束时间")
        if current < job.actual_end_at:
            return SchedulingHint(True, job.actual_end_at, "wait")
        return SchedulingHint(True, current, "verify_due")
    if job.state == "due_unclaimed":
        return SchedulingHint(True, current, "verify_due")
    if job.state in ("start_intent", "claim_uncertain", "needs_review"):
        return SchedulingHint(True, None, "needs_review")
    if job.state == "completed":
        return SchedulingHint(True, None, "none")
    raise TourError("未知巡演状态")


class TourStore:
    """单个未决批次阻止新批次；事务、请求键和版本 CAS 阻止重复授权。

    marker 与数据库身份绑定。数据库丢失、替换、初始写入失败后拒绝静默重建。
    """

    def __init__(self, path):
        self.path = Path(path)
        self.marker = self.path.with_name(self.path.name + ".initialized")

    def _identity(self):
        try:
            if self.marker.stat().st_size != 32:
                raise TourError("巡演初始化标记损坏")
            identity = self.marker.read_text(encoding="utf-8")
            if len(identity) != 32 or any(c not in '0123456789abcdef' for c in identity):
                raise TourError("巡演初始化标记损坏")
            return identity
        except (OSError, UnicodeError) as exc:
            raise TourError("巡演初始化标记不可读") from exc

    @staticmethod
    def _read(db):
        stored = db.execute("SELECT value FROM meta WHERE name='record_count'").fetchone()
        if (stored is None or type(stored[0]) is not str
                or not stored[0].isascii() or not stored[0].isdigit()
                or len(stored[0]) > 4 or str(int(stored[0])) != stored[0]
                or int(stored[0]) > MAX_TOUR_RECORDS):
            raise TourError("巡演历史计数无法核验")
        rows = db.execute("SELECT * FROM tour_jobs ORDER BY rowid LIMIT ?",
                          (MAX_TOUR_RECORDS + 1,)).fetchall()
        if len(rows) != int(stored[0]):
            raise TourError("巡演历史缺失或超出边界")
        jobs = tuple(TourStore._job(row) for row in rows)
        cursor = None
        for index, job in enumerate(jobs):
            if job.state != "completed" and index != len(jobs) - 1:
                raise TourError("未决巡演不是历史尾批次")
            if job.plan.venue_mode == "sequential":
                if job.plan.cursor_before != cursor:
                    raise TourError("巡演历史轮换链不连续")
                if (job.start_evidence is not None
                        or (job.execution_mode == "per_venue" and job.state == "completed")):
                    cursor = job.plan.cursor_after
        if TourStore._rotation(db) != cursor:
            raise TourError("巡演游标与已核实开始历史不一致")
        try:
            from .tour_venue_start import validated_venue_starts
        except ImportError:
            from tour_venue_start import validated_venue_starts
        validated_venue_starts(db, jobs)
        return jobs

    @contextmanager
    def _transaction(self, *, create=False):
        db = None
        try:
            initializing = create and not self.path.exists() and not self.marker.exists()
            if initializing:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                instance_id = uuid.uuid4().hex
                with self.marker.open("x", encoding="utf-8") as stream:
                    stream.write(instance_id)
                    stream.flush()
                    os.fsync(stream.fileno())
            else:
                if not self.path.is_file() or not self.marker.is_file():
                    raise TourError("巡演数据库或初始化标记缺失，禁止重建后重放")
                instance_id = self._identity()
            uri = self.path.resolve().as_uri() + ("?mode=rwc" if initializing else "?mode=rw")
            db = sqlite3.connect(uri, uri=True, timeout=0.15, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            if initializing:
                db.execute("CREATE TABLE meta(name TEXT PRIMARY KEY, value TEXT NOT NULL)")
                db.executemany("INSERT INTO meta VALUES(?,?)", (("instance_id", instance_id), ("rotation", "null"), ("record_count", "0")))
                db.execute("""CREATE TABLE tour_jobs(
                    id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL CHECK(state IN ('start_intent','running','due_unclaimed',
                        'claim_uncertain','completed','needs_review')),
                    version INTEGER NOT NULL, token TEXT NOT NULL, plan TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    actual_end_at TEXT, start_evidence TEXT, claim_at TEXT, claim_evidence TEXT,
                    completion_evidence TEXT, reason TEXT,
                    execution_mode TEXT NOT NULL DEFAULT 'batch'
                        CHECK(execution_mode IN ('batch','per_venue')))""")
                try:
                    from .tour_venue_start import VENUE_TABLE_SQL
                except ImportError:
                    from tour_venue_start import VENUE_TABLE_SQL
                db.execute(VENUE_TABLE_SQL)
                db.execute(f"PRAGMA user_version={TOUR_SCHEMA}")
            elif db.execute("PRAGMA user_version").fetchone()[0] != TOUR_SCHEMA:
                raise TourError("巡演数据库版本未知，禁止自动迁移")
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise TourError("巡演数据库完整性检查失败")
            stored = db.execute("SELECT value FROM meta WHERE name=?", ("instance_id",)).fetchone()
            if stored is None or stored[0] != instance_id:
                raise TourError("巡演数据库身份与初始化标记不符")
            self._read(db)
            yield db
            self._read(db)
            if self._identity() != instance_id:
                raise TourError("巡演初始化标记已变化，禁止提交")
            db.execute("COMMIT")
        except (sqlite3.Error, OSError, UnicodeError) as exc:
            if db is not None and db.in_transaction:
                db.execute("ROLLBACK")
            raise TourError("巡演数据库损坏、锁定或落盘失败，禁止开始或领取") from exc
        except BaseException:
            if db is not None and db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            if db is not None:
                db.close()

    @staticmethod
    def _rotation(db):
        row = db.execute("SELECT value FROM meta WHERE name=?", ("rotation",)).fetchone()
        if row is None:
            raise TourError("持久化轮换游标缺失")
        try:
            return _cursor_data(json.loads(row[0]))
        except (ValueError, TypeError) as exc:
            raise TourError("持久化轮换游标损坏") from exc

    @staticmethod
    def _job(row):
        data = dict(row)
        data["plan"] = _plan_data(data["plan"])
        for key in ("created_at", "updated_at", "actual_end_at", "claim_at"):
            data[key] = _read_time(data[key])
        job = TourJob(**data)
        for value in (job.id, job.request_key, job.token):
            _text(value)
        if job.execution_mode not in ("batch", "per_venue"):
            raise TourError("巡演执行粒度损坏")
        if job.state not in STATES or type(job.version) is not int or job.version < 1:
            raise TourError("巡演状态或版本损坏")
        if job.created_at is None or job.updated_at is None or job.updated_at < job.created_at:
            raise TourError("巡演记录时间损坏")
        for value in (job.start_evidence, job.claim_evidence, job.completion_evidence, job.reason):
            if value is not None:
                _text(value)
        started = job.actual_end_at is not None and job.start_evidence is not None
        if (job.actual_end_at is None) != (job.start_evidence is None):
            raise TourError("开始证据与实际结束时间不一致")
        if ((job.claim_at is None) != (job.claim_evidence is None)
                or (job.claim_at is not None and (not started or job.claim_at < job.actual_end_at))):
            raise TourError("领取意图证据损坏或早于实际到时")
        if job.execution_mode == "per_venue":
            valid = (job.actual_end_at is None and job.start_evidence is None
                     and job.claim_at is None and job.claim_evidence is None and job.reason is None
                     and ((job.state == "start_intent" and job.completion_evidence is None)
                          or (job.state == "completed" and job.completion_evidence is not None)))
        elif job.state == "start_intent":
            valid = not started and job.claim_at is None and job.completion_evidence is None and job.reason is None
        elif job.state in ("running", "due_unclaimed"):
            valid = started and job.claim_at is None and job.completion_evidence is None and job.reason is None
        elif job.state == "claim_uncertain":
            valid = started and job.claim_at is not None and job.completion_evidence is None and job.reason is None
        elif job.state == "completed":
            valid = started and job.completion_evidence is not None and job.reason is None
        else:
            valid = job.reason is not None and job.completion_evidence is None
        if not valid:
            raise TourError("巡演状态与执行证据不一致")
        return job

    def initialize(self):
        with self._transaction(create=True):
            pass

    def snapshot(self):
        with self._transaction() as db:
            return self._read(db)

    def rotation_cursor(self):
        with self._transaction() as db:
            return self._rotation(db)

    def record_start_intent(self, request_key, plan, *, now, settings=TourSettings(),
                            execution_mode="batch", predecessor=None, rotation_source=None):
        """显式开关开启且新请求才返回开始意图；重复请求永不再次授权。"""
        if not isinstance(settings, TourSettings) or settings.enabled is not True:
            raise NeedsReview("巡演默认关闭，必须显式启用后才能记录开始意图")
        if execution_mode not in ("batch", "per_venue"):
            raise TourError("未知巡演执行粒度")
        _text(request_key)
        _validate_plan(plan)
        if (len(plan.venue_ids) > settings.concurrency
                or settings.venue_mode != plan.venue_mode or settings.character_mode != plan.character_mode
                or (plan.venue_mode == "specified" and settings.specified_venues != plan.venue_ids)):
            raise TourError("计划与当前启用配置不符，须重新核实计划")
        stamp = _stamp(now)
        with self._transaction() as db:
            # 后继只能紧接真实归档尾批；同事务复核，避免读取后另一批插入的竞态。
            if predecessor is not None:
                history = self._read(db)
                if (not history or history[-1] != predecessor
                        or predecessor.state != "completed"
                        or predecessor.execution_mode != "per_venue"
                        or _time(now) < predecessor.updated_at):
                    raise NeedsReview("后继原批未归档或不再是历史尾批")
            if db.execute("SELECT 1 FROM tour_jobs WHERE request_key=?", (request_key,)).fetchone():
                raise NeedsReview("开始请求已落盘，读取现场核实，禁止重放开始")
            if db.execute("SELECT 1 FROM tour_jobs WHERE state!='completed'").fetchone():
                raise NeedsReview("已有未决巡演批次，禁止新开始意图")
            if plan.venue_mode == "sequential" and plan.cursor_before != self._rotation(db):
                raise TourError("轮换计划过期，须读取持久化游标重新计划")
            count = len(self._read(db))
            if count >= MAX_TOUR_RECORDS:
                raise TourError("巡演历史已达边界，禁止删除历史后重放")
            job_id = uuid.uuid4().hex
            db.execute("""INSERT INTO tour_jobs(id,request_key,state,version,token,plan,created_at,updated_at,execution_mode)
                          VALUES(?,?,'start_intent',1,?,?,?,?,?)""",
                       (job_id, request_key, uuid.uuid4().hex, _plan_json(plan), stamp, stamp, execution_mode))
            db.execute("UPDATE meta SET value=? WHERE name='record_count'", (str(count + 1),))
            job = self._get(db, job_id)
            if execution_mode == "per_venue":
                try:
                    from .tour_venue_start import insert_planned
                except ImportError:
                    from tour_venue_start import insert_planned
                insert_planned(db, job)
            if rotation_source is not None:
                if predecessor is None or execution_mode != "per_venue":
                    raise TourError("轮换来源必须绑定归档后继")
                try:
                    from .tour_verified_source import stage_rotation_source
                except ImportError:
                    from tour_verified_source import stage_rotation_source
                stage_rotation_source(db, job, *rotation_source)
            return job

    def _expected(self, db, expected, states, now):
        if not isinstance(expected, TourJob):
            raise TourError("须使用最近一次持久化任务快照")
        if expected.execution_mode != "batch":
            raise TourError("逐场批次禁止调用整批迁移接口")
        row = db.execute("SELECT * FROM tour_jobs WHERE id=?", (expected.id,)).fetchone()
        if row is None or self._job(row) != expected or expected.state not in states:
            raise TourError("巡演 CAS 冲突、旧令牌或非法状态迁移")
        if _time(now) < expected.updated_at:
            raise TourError("时间早于上次状态，禁止倒退迁移")

    @staticmethod
    def _get(db, job_id):
        return TourStore._job(db.execute("SELECT * FROM tour_jobs WHERE id=?", (job_id,)).fetchone())

    def confirm_running(self, expected, *, actual_end_at, now, verified=False, evidence=None):
        """开始后或重启后只核实现场，不重发开始，不按配置时长推算。"""
        if verified is not True or evidence is None:
            raise NeedsReview("须核实已运行及实际结束时间")
        _text(evidence)
        end, current = _time(actual_end_at), _time(now)
        with self._transaction() as db:
            self._expected(db, expected, ("start_intent", "needs_review"), current)
            if expected.claim_at is not None:
                raise NeedsReview("领取曾经发出，不能退回运行或再次领取")
            if expected.start_evidence is None and expected.plan.venue_mode == "sequential":
                if self._rotation(db) != expected.plan.cursor_before:
                    raise TourError("轮换游标与开始意图不一致")
                db.execute("UPDATE meta SET value=? WHERE name=?",
                           (json.dumps(asdict(expected.plan.cursor_after), ensure_ascii=False), "rotation"))
            state = "running" if end > current else "due_unclaimed"
            db.execute("""UPDATE tour_jobs SET state=?,version=version+1,actual_end_at=?,
                          start_evidence=?,reason=NULL,updated_at=? WHERE id=?""",
                       (state, _stamp(end), evidence, _stamp(current), expected.id))
            return self._get(db, expected.id)

    def mark_due(self, expected, *, now):
        """本地到时检查的单批次CAS；不核实可领取，也不执行领取。"""
        current = _time(now)
        with self._transaction() as db:
            self._expected(db, expected, ("running",), current)
            if current < expected.actual_end_at:
                raise TourError("尚未到实际整批结束时间")
            db.execute("""UPDATE tour_jobs SET state='due_unclaimed',version=version+1,
                          updated_at=? WHERE id=?""", (_stamp(current), expected.id))
            return self._get(db, expected.id)

    def refresh_due(self, *, now):
        """持久化到时待领取；到点不执行领取。"""
        current = _time(now)
        with self._transaction() as db:
            for row in db.execute("SELECT * FROM tour_jobs WHERE state='running'").fetchall():
                job = self._job(row)
                if current < job.updated_at:
                    raise TourError("时钟倒退，保留运行状态")
                if job.actual_end_at <= current:
                    db.execute("""UPDATE tour_jobs SET state='due_unclaimed',version=version+1,
                                  updated_at=? WHERE id=?""", (_stamp(current), job.id))
            return self._read(db)

    def begin_claim(self, expected, *, now, verified_due=False, evidence=None):
        """现场核实可领取后先落盘领取未决；重启后的意图不能再次领取。"""
        if verified_due is not True or evidence is None:
            raise NeedsReview("计时到点不代表游戏可领取，须重新核实现场")
        _text(evidence)
        current = _time(now)
        with self._transaction() as db:
            self._expected(db, expected, ("due_unclaimed",), current)
            if current < expected.actual_end_at:
                raise TourError("尚未到实际结束时间")
            db.execute("""UPDATE tour_jobs SET state='claim_uncertain',version=version+1,
                          token=?,claim_at=?,claim_evidence=?,updated_at=? WHERE id=?""",
                       (uuid.uuid4().hex, _stamp(current), evidence, _stamp(current), expected.id))
            return self._get(db, expected.id)

    def confirm_completed(self, expected, *, now, verified=False, evidence=None):
        """独立核实已领取/完成后归档；不需要再发领取。"""
        if verified is not True or evidence is None:
            raise NeedsReview("须独立核实奖励领取或完成标记")
        _text(evidence)
        current = _time(now)
        with self._transaction() as db:
            self._expected(db, expected, ("due_unclaimed", "claim_uncertain", "needs_review"), current)
            if expected.start_evidence is None or current < expected.actual_end_at:
                raise NeedsReview("缺少已运行或到时证据，不能归档")
            db.execute("""UPDATE tour_jobs SET state='completed',version=version+1,
                          completion_evidence=?,reason=NULL,updated_at=? WHERE id=?""",
                       (evidence, _stamp(current), expected.id))
            return self._get(db, expected.id)

    def hold(self, expected, *, reason, now):
        _text(reason)
        with self._transaction() as db:
            self._expected(db, expected, tuple(state for state in STATES if state != "completed"), now)
            db.execute("""UPDATE tour_jobs SET state='needs_review',version=version+1,
                          reason=?,updated_at=? WHERE id=?""", (reason, _stamp(now), expected.id))
            return self._get(db, expected.id)
