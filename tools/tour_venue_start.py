"""逐场开始、到时及领取记录；没有设备回调或领取执行器。

父批次在全部已核领取后可本地归档；不冒充整批原子开始。
"""
from dataclasses import dataclass, asdict
from datetime import datetime
import json
import hashlib
import uuid

try:
    from .nationwide_tour import (TourStore, TourJob, TourError, NeedsReview,
                                 _text, _time, _stamp, _read_time)
except ImportError:
    from nationwide_tour import (TourStore, TourJob, TourError, NeedsReview,
                                _text, _time, _stamp, _read_time)


VENUE_TABLE_SQL = """CREATE TABLE tour_venue_starts(
    job_id TEXT NOT NULL, ordinal INTEGER NOT NULL, venue_id TEXT NOT NULL,
    character_ids TEXT NOT NULL, state TEXT NOT NULL
        CHECK(state IN ('planned','start_intent','running','due_unclaimed','claim_uncertain','completed')),
    version INTEGER NOT NULL, token TEXT NOT NULL,
    intent_at TEXT, updated_at TEXT NOT NULL, intent_evidence TEXT,
    actual_end_at TEXT, start_evidence TEXT,
    claim_at TEXT, claim_evidence TEXT, completion_at TEXT, completion_evidence TEXT,
    PRIMARY KEY(job_id,ordinal), UNIQUE(job_id,venue_id), UNIQUE(token))"""


@dataclass(frozen=True)
class TourVenueStart:
    job_id: str
    ordinal: int
    venue_id: str
    character_ids: tuple[str, ...]
    state: str
    version: int
    token: str
    intent_at: datetime | None
    updated_at: datetime
    intent_evidence: str | None
    actual_end_at: datetime | None
    start_evidence: str | None
    claim_at: datetime | None
    claim_evidence: str | None
    completion_at: datetime | None
    completion_evidence: str | None


@dataclass(frozen=True)
class TourVenueProgress:
    job: TourJob
    venues: tuple[TourVenueStart, ...]


def _decode(row):
    data = dict(row)
    try:
        ids = json.loads(data["character_ids"])
        if type(ids) is not list or not ids or any(type(v) is not str for v in ids):
            raise TourError("逐场人员记录损坏")
        data["character_ids"] = tuple(ids)
        for key in ("intent_at", "updated_at", "actual_end_at", "claim_at", "completion_at"):
            data[key] = _read_time(data[key])
        return TourVenueStart(**data)
    except (ValueError, TypeError, KeyError) as exc:
        raise TourError("逐场开始记录无法解码") from exc


def validated_venue_starts(db, jobs):
    """父子同一事务验证；删除/多出/错身份/意图空洞都不是空队列。"""
    rows = db.execute(
        "SELECT * FROM tour_venue_starts ORDER BY job_id,ordinal LIMIT 15001").fetchall()
    if len(rows) > 15000:
        raise TourError("逐场历史超出读取边界")
    grouped = {job.id: [] for job in jobs}
    for row in rows:
        item = _decode(row)
        if item.job_id not in grouped:
            raise TourError("逐场记录缺少父批次")
        grouped[item.job_id].append(item)
    for job in jobs:
        items = grouped[job.id]
        if job.execution_mode == "batch":
            if items:
                raise TourError("整批模式不能混入逐场意图")
            continue
        if (job.state not in ("start_intent", "completed") or job.actual_end_at is not None
                or job.start_evidence is not None or job.claim_at is not None
                or job.reason is not None
                or len(items) != len(job.plan.venue_ids) or not 1 <= len(items) <= 3):
            raise TourError("逐场父批次与场次数不一致")
        pending_seen = False
        intent_seen = False
        claim_intents = sum(item.state == "claim_uncertain" for item in items)
        if claim_intents > 1 or (claim_intents and any(item.state == "start_intent" for item in items)):
            raise TourError("存在多个未决设备动作")
        for ordinal, item in enumerate(items):
            if (type(item.ordinal) is not int or item.ordinal != ordinal
                    or item.venue_id != job.plan.venue_ids[ordinal]
                    or item.character_ids != job.plan.character_groups[ordinal]):
                raise TourError("逐场顺序、场地或人员与原计划不一致")
            _text(item.token)
            if item.updated_at is None or not job.created_at <= item.updated_at <= job.updated_at:
                raise TourError("逐场更新时间不在父批次时间范围")
            if item.state == "planned":
                valid = (item.version == 1 and item.intent_at is None
                         and item.intent_evidence is None and item.actual_end_at is None
                         and item.start_evidence is None and item.updated_at == job.created_at)
                pending_seen = True
            elif item.state in ("start_intent", "running", "due_unclaimed", "claim_uncertain", "completed"):
                if pending_seen or intent_seen:
                    raise TourError("未核实前场开始，不能提前开始后场")
                valid = (item.intent_at is not None
                         and job.created_at <= item.intent_at <= item.updated_at)
                _text(item.intent_evidence)
                if item.state == "start_intent":
                    valid = valid and item.version == 2 and item.actual_end_at is None and item.start_evidence is None and item.updated_at == item.intent_at
                    intent_seen = True
                else:
                    expected_version = {"running":3, "due_unclaimed":4, "claim_uncertain":5, "completed":6}[item.state]
                    valid = (valid and item.version == expected_version and item.actual_end_at is not None
                             and item.actual_end_at >= item.intent_at)
                    if item.state in ("due_unclaimed", "claim_uncertain", "completed"):
                        valid = valid and item.updated_at >= item.actual_end_at
                    _text(item.start_evidence)
            else:
                valid = False
            if item.state in ("planned", "start_intent", "running", "due_unclaimed"):
                valid = valid and all(value is None for value in (
                    item.claim_at, item.claim_evidence, item.completion_at, item.completion_evidence))
            else:
                if (item.claim_at is None) != (item.claim_evidence is None):
                    raise TourError("逐场领取意图时间与证据不一致")
                if item.claim_at is not None:
                    _text(item.claim_evidence)
                    valid = valid and item.actual_end_at <= item.claim_at <= item.updated_at
                if item.state == "claim_uncertain":
                    valid = (valid and item.claim_at == item.updated_at
                             and item.completion_at is None and item.completion_evidence is None)
                elif item.state == "completed":
                    _text(item.completion_evidence)
                    valid = (valid and item.completion_at == item.updated_at
                             and item.completion_at is not None
                             and item.actual_end_at <= item.completion_at)
            if type(item.version) is not int or not valid:
                raise TourError("逐场状态与证据不一致")
        archived = job.state == "completed"
        if archived:
            if (not all(item.state == "completed" for item in items)
                    or job.completion_evidence != archive_receipt(items)):
                raise TourError("逐场归档缺少全部独立已领取记录或摘要不一致")
        elif job.completion_evidence is not None:
            raise TourError("未归档批次不能持有归档摘要")
        if job.version != 1 + sum(item.version - 1 for item in items) + int(archived):
            raise TourError("逐场版本与父批次版本不一致")
        latest = max([job.created_at] + [item.updated_at for item in items])
        if job.updated_at < latest or (not archived and job.updated_at != latest):
            raise TourError("逐场时间与父批次更新时间不一致")
    return {key: tuple(value) for key, value in grouped.items()}


def archive_receipt(items):
    """对原场次完整领取记录生成本地摘要，不是新的游戏成功证明。"""
    raw = json.dumps([asdict(item) for item in items], ensure_ascii=False,
                     sort_keys=True, separators=(",", ":"), default=_stamp)
    return "per_venue_receipts_sha256:" + hashlib.sha256(raw.encode("utf8")).hexdigest()


def insert_planned(db, job):
    if not 1 <= len(job.plan.venue_ids) <= 3:
        raise TourError("逐场开始暂只支持1到3个已计划场地")
    for ordinal, (venue, ids) in enumerate(zip(job.plan.venue_ids, job.plan.character_groups)):
        db.execute("""INSERT INTO tour_venue_starts
            (job_id,ordinal,venue_id,character_ids,state,version,token,updated_at)
            VALUES(?,?,?,?,'planned',1,?,?)""",
            (job.id, ordinal, venue, json.dumps(ids, ensure_ascii=False),
             uuid.uuid4().hex, _stamp(job.created_at)))


class TourVenueStartStore:
    """同一TourStore的逐场生命周期；返回完整父子快照用于CAS，不发送输入。"""

    def __init__(self, store):
        if type(store) is not TourStore:
            raise TourError("逐场记录必须绑定原巡演账本")
        self.store = store

    def plan_once(self, request_key, plan, *, now, settings):
        job = self.store.record_start_intent(
            request_key, plan, now=now, settings=settings, execution_mode="per_venue")
        return self.snapshot(job.id)

    def _snapshot(self, db, job_id):
        jobs = self.store._read(db)
        job = next((j for j in jobs if j.id == job_id), None)
        if job is None or job.execution_mode != "per_venue":
            raise TourError("不是已保存的逐场批次")
        children = validated_venue_starts(db, jobs)[job_id]
        return TourVenueProgress(job, children)

    def snapshot(self, job_id):
        with self.store._transaction() as db:
            return self._snapshot(db, job_id)

    def _expected(self, db, expected, now):
        if type(expected) is not TourVenueProgress:
            raise TourError("必须提供完整逐场父子快照")
        current = self._snapshot(db, expected.job.id)
        if current != expected or _time(now) < expected.job.updated_at:
            raise TourError("逐场CAS冲突、旧快照或时间倒退")
        return current

    def begin_start(self, expected, ordinal, *, now, verified=False, evidence=None):
        """准确复核单场确认后先落意图；调用方仍须另行实现受控设备适配。"""
        if verified is not True:
            raise NeedsReview("单场开始确认尚未核实")
        _text(evidence)
        stamp = _stamp(now)
        with self.store._transaction() as db:
            current = self._expected(db, expected, now)
            if type(ordinal) is not int or not 0 <= ordinal < len(current.venues):
                raise TourError("场次索引不合法")
            item = current.venues[ordinal]
            if (any(v.state in ("start_intent", "claim_uncertain") for v in current.venues)
                    or item.state != "planned"
                    or any(v.state not in ("running", "due_unclaimed", "completed") for v in current.venues[:ordinal])):
                raise NeedsReview("前场未核实运行或本场开始意图已存在，禁止重放")
            db.execute("""UPDATE tour_venue_starts SET state='start_intent',version=2,
                intent_at=?,updated_at=?,intent_evidence=? WHERE job_id=? AND ordinal=?""",
                (stamp, stamp, evidence, item.job_id, ordinal))
            db.execute("UPDATE tour_jobs SET version=version+1,updated_at=? WHERE id=?",
                       (stamp, item.job_id))
            return self._snapshot(db, item.job_id)

    def confirm_running(self, expected, ordinal, *, actual_end_at, now,
                        verified=False, evidence=None):
        """独立读取本场身份/实际结束时间后落盘；不执行开始或推进游标。"""
        if verified is not True:
            raise NeedsReview("本场实际运行与结束时间尚未核实")
        _text(evidence)
        end, stamp = _time(actual_end_at), _stamp(now)
        with self.store._transaction() as db:
            current = self._expected(db, expected, now)
            if type(ordinal) is not int or not 0 <= ordinal < len(current.venues):
                raise TourError("场次索引不合法")
            item = current.venues[ordinal]
            if item.state != "start_intent" or end < item.intent_at:
                raise TourError("本场没有开始意图或实际结束时间早于意图")
            db.execute("""UPDATE tour_venue_starts SET state='running',version=3,
                updated_at=?,actual_end_at=?,start_evidence=? WHERE job_id=? AND ordinal=?""",
                (stamp, _stamp(end), evidence, item.job_id, ordinal))
            db.execute("UPDATE tour_jobs SET version=version+1,updated_at=? WHERE id=?",
                       (stamp, item.job_id))
            return self._snapshot(db, item.job_id)


    def mark_due(self, expected, *, now):
        """原父子快照CAS；只迁移已核实运行且实际到时的场次，不证明可领取。"""
        current_time = _time(now)
        stamp = _stamp(current_time)
        with self.store._transaction() as db:
            current = self._expected(db, expected, current_time)
            due = [v for v in current.venues
                   if v.state == "running" and v.actual_end_at <= current_time]
            if not due:
                raise TourError("没有已核实运行且实际到时的场次")
            for item in due:
                db.execute("""UPDATE tour_venue_starts SET state='due_unclaimed',version=4,
                    updated_at=? WHERE job_id=? AND ordinal=?""",
                    (stamp, item.job_id, item.ordinal))
            db.execute("UPDATE tour_jobs SET version=version+?,updated_at=? WHERE id=?",
                       (len(due), stamp, current.job.id))
            return self._snapshot(db, current.job.id)


    def begin_claim(self, expected, ordinal, *, now, verified_due=False,
                    no_spend_confirmed=False, evidence=None):
        """本场现场可领取且无消费后先落意图；返回不证明动作成功。"""
        if verified_due is not True or no_spend_confirmed is not True:
            raise NeedsReview("计时到点不足以领取，须核实本场可领取且无消费")
        _text(evidence)
        stamp = _stamp(now)
        with self.store._transaction() as db:
            current = self._expected(db, expected, now)
            if type(ordinal) is not int or not 0 <= ordinal < len(current.venues):
                raise TourError("场次索引不合法")
            item = current.venues[ordinal]
            if (item.state != "due_unclaimed"
                    or any(v.state in ("start_intent", "claim_uncertain") for v in current.venues)):
                raise NeedsReview("本场未到时或存在未决设备动作，禁止领取或重放")
            if _time(now) < item.actual_end_at:
                raise TourError("未到本场实际结束时间")
            db.execute("""UPDATE tour_venue_starts SET state='claim_uncertain',version=5,
                token=?,claim_at=?,claim_evidence=?,updated_at=? WHERE job_id=? AND ordinal=?""",
                (uuid.uuid4().hex, stamp, evidence, stamp, item.job_id, ordinal))
            db.execute("UPDATE tour_jobs SET version=version+1,updated_at=? WHERE id=?",
                       (stamp, item.job_id))
            return self._snapshot(db, item.job_id)

    def confirm_completed(self, expected, ordinal, *, now, verified=False, evidence=None):
        """独立核实原场次已领取；也可核对外部已领取，不发送或补发输入。"""
        if verified is not True:
            raise NeedsReview("必须独立核实原场次实际已领取")
        _text(evidence)
        stamp = _stamp(now)
        with self.store._transaction() as db:
            current = self._expected(db, expected, now)
            if type(ordinal) is not int or not 0 <= ordinal < len(current.venues):
                raise TourError("场次索引不合法")
            item = current.venues[ordinal]
            if item.state not in ("due_unclaimed", "claim_uncertain"):
                raise TourError("本场不能归档为已领取")
            if _time(now) < item.actual_end_at:
                raise TourError("实际到时之前不能确认已领取")
            if evidence in (item.start_evidence, item.intent_evidence, item.claim_evidence):
                raise TourError("必须使用独立已领取证据，不能复用开始或领取意图证据")
            db.execute("""UPDATE tour_venue_starts SET state='completed',version=6,
                completion_at=?,completion_evidence=?,updated_at=? WHERE job_id=? AND ordinal=?""",
                (stamp, evidence, stamp, item.job_id, ordinal))
            db.execute("UPDATE tour_jobs SET version=version+?,updated_at=? WHERE id=?",
                       (6-item.version, stamp, item.job_id))
            return self._snapshot(db, item.job_id)


    def archive_completed(self, expected, *, now):
        """全部子场已独立核实领取才本地归档；与游标同事务，不触发设备。"""
        stamp = _stamp(now)
        with self.store._transaction() as db:
            current = self._expected(db, expected, now)
            if (current.job.state != "start_intent"
                    or not all(v.state == "completed" for v in current.venues)):
                raise NeedsReview("原批次尚未全部核实领取或已经归档")
            job = current.job
            if job.plan.venue_mode == "sequential":
                if self.store._rotation(db) != job.plan.cursor_before:
                    raise TourError("归档游标与原计划不一致")
                db.execute("UPDATE meta SET value=? WHERE name='rotation'",
                           (json.dumps(asdict(job.plan.cursor_after), ensure_ascii=False),))
            db.execute("""UPDATE tour_jobs SET state='completed',version=version+1,token=?,
                completion_evidence=?,updated_at=? WHERE id=?""",
                (uuid.uuid4().hex, archive_receipt(current.venues), stamp, job.id))
            return self._snapshot(db, job.id)
