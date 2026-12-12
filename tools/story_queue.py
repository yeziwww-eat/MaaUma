"""离线剧情待办：不识别游戏、不操作设备，不推断 NEW/开放数语义。

调用方必须提供核实过的稳定目标和内容版本；解锁提示适配器尚未接入。
执行中断不自动重放，单个未决任务阻止领取新任务。
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import os
import hashlib
import json
import sqlite3
import uuid


class StoryQueueError(ValueError):
    """队列或证据不确定，保留现场，停止执行。"""


def _text(value: str) -> str:
    if (type(value) is not str or not value.strip() or len(value) > 500
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)):
        raise StoryQueueError("身份、版本或证据必须为非空有界文本")
    return value


@dataclass(frozen=True)
class StoryJob:
    id: str
    kind: str
    target: str
    revision: str
    state: str
    token: str | None
    evidence: str | None
    reason: str | None


def enqueue_notification(path, payload):
    """显式通知可初始化全新队列；缺失/替换的历史队列仍禁止重建。"""
    if type(payload) is not dict or set(payload) != {'kind', 'target', 'revision'}:
        raise ValueError('剧情通知仅接受类别、目标和内容版本')
    kind = payload['kind']
    if type(kind) is not str or kind not in ('main','character'):
        raise ValueError('剧情类别必须是主线或赛马娘')
    try:
        for key in ('target','revision'):
            _text(payload[key])
    except StoryQueueError as exc:
        raise ValueError('剧情目标和内容版本必须是非空有界文本') from exc
    queue = StoryQueue(path)
    queue.initialize()
    job = queue.enqueue(kind,payload['target'].strip(),payload['revision'].strip())
    return {'job': {'id':job.id,'kind':job.kind,'target':job.target,
                    'revision':job.revision,'state':job.state}, 'runnable':False}


STORY_SCHEMA = 3
MAX_STORY_JOBS = 5000
MAX_ACTIONS = 12


@dataclass(frozen=True)
class StoryActionSpec:
    kind: str  # skip or reward; a dialog confirmation is its own explicit step.
    control: str  # Stable verified control identity, never coordinates or a guessed label.


@dataclass(frozen=True)
class StoryAction:
    job_id: str
    job_token: str
    ordinal: int
    kind: str
    control: str
    state: str
    token: str | None
    plan_evidence: str
    confirmation: str | None
    result: str | None


def _specs(specs):
    if type(specs) is not tuple or not 2 <= len(specs) <= MAX_ACTIONS:
        raise StoryQueueError("必须显式提供已核实的有界跳过领奖动作序列")
    for spec in specs:
        if type(spec) is not StoryActionSpec or spec.kind not in ('skip', 'reward'):
            raise StoryQueueError("未知剧情动作类别")
        _text(spec.control)
    if (specs[0].kind != 'skip' or specs[-1].kind != 'reward'
            or any(a.kind == 'reward' and b.kind == 'skip' for a,b in zip(specs,specs[1:]))
            or len({(s.kind,s.control) for s in specs}) != len(specs)):
        raise StoryQueueError("动作须先跳过后领奖，控制身份不能重复")


def _plan_hash(specs):
    return hashlib.sha256(json.dumps([(s.kind,s.control) for s in specs],
                                    ensure_ascii=False).encode('utf8')).hexdigest()


def _extended_plan_hash(actions):
    return hashlib.sha256(json.dumps([(a.kind, a.control, a.plan_evidence) for a in actions],
                                    ensure_ascii=False).encode('utf8')).hexdigest()


class StoryQueue:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.marker = self.path.with_name(self.path.name + ".initialized")

    @contextmanager
    def _transaction(self, *, create=False):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if create and not self.path.exists() and not self.marker.exists():
            try:
                with self.marker.open("x", encoding="utf-8") as f:
                    f.write(uuid.uuid4().hex + '\n')
                    f.flush()
                    os.fsync(f.fileno())
            except OSError as exc:
                raise StoryQueueError("初始化冲突，禁止同时创建队列") from exc
            initializing = True
        else:
            initializing = False
            if not self.path.is_file() or not self.marker.is_file():
                raise StoryQueueError("剧情队列或初始化标记缺失，禁止重建后重放")
        try:
            identity = self.marker.read_text(encoding='utf8').strip()
            if len(identity) != 32 or any(c not in '0123456789abcdef' for c in identity):
                raise StoryQueueError('剧情身份标记损坏或旧版本，禁止自动迁移')
        except (OSError, UnicodeError) as exc:
            raise StoryQueueError('剧情身份标记不可读') from exc
        db = None
        try:
            # mode=rw prevents a deleted database being silently recreated.
            uri = self.path.resolve().as_uri() + ("?mode=rwc" if initializing else "?mode=rw")
            db = sqlite3.connect(uri, uri=True, timeout=0.1, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            if initializing:
                db.execute("""CREATE TABLE jobs (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL CHECK(kind IN ('main','character')),
                    target TEXT NOT NULL, revision TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending','active','needs_review','completed')),
                    token TEXT, evidence TEXT, reason TEXT,
                    UNIQUE(kind,target,revision))""")
                db.execute('CREATE TABLE identity(value TEXT NOT NULL)')
                db.execute('INSERT INTO identity VALUES(?)', (identity,))
                db.execute("""CREATE TABLE action_plans (
                    job_id TEXT PRIMARY KEY REFERENCES jobs(id), job_token TEXT NOT NULL,
                    action_count INTEGER NOT NULL, plan_evidence TEXT NOT NULL, plan_hash TEXT NOT NULL)""")
                db.execute("""CREATE TABLE actions (
                    job_id TEXT NOT NULL REFERENCES jobs(id), job_token TEXT NOT NULL,
                    ordinal INTEGER NOT NULL, kind TEXT NOT NULL, control TEXT NOT NULL,
                    state TEXT NOT NULL, token TEXT, plan_evidence TEXT NOT NULL,
                    confirmation TEXT, result TEXT,
                    PRIMARY KEY(job_id,ordinal), UNIQUE(job_id,kind,control))""")
                db.execute("PRAGMA user_version=" + str(STORY_SCHEMA))
            elif db.execute("PRAGMA user_version").fetchone()[0] != STORY_SCHEMA:
                raise StoryQueueError("剧情队列版本未知，禁止自动迁移")
            identities = db.execute('SELECT value FROM identity').fetchall()
            if len(identities) != 1 or identities[0][0] != identity:
                raise StoryQueueError('剧情数据库身份不符，禁止播放')
            # Check stored state before allowing any new operation.
            rows = db.execute("SELECT * FROM jobs ORDER BY rowid LIMIT ?", (MAX_STORY_JOBS + 1,)).fetchall()
            if len(rows) > MAX_STORY_JOBS:
                raise StoryQueueError("剧情记录超过核验上限")
            jobs = [self._job(row) for row in rows]
            self._validated_actions(db, jobs)
            if sum(r["state"] in ("active", "needs_review") for r in rows) > 1:
                raise StoryQueueError("剧情队列出现多个未决任务")
            yield db
            db.execute("COMMIT")
        except sqlite3.Error as exc:
            if db is not None and db.in_transaction:
                db.execute("ROLLBACK")
            raise StoryQueueError("剧情队列损坏、锁定或落盘失败，禁止播放") from exc
        except BaseException:
            if db is not None and db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            if db is not None:
                db.close()

    @staticmethod
    def _job(row) -> StoryJob:
        job = StoryJob(**dict(row))
        for value in (job.id, job.target, job.revision):
            _text(value)
        if job.kind not in ("main", "character") or job.state not in (
                "pending", "active", "needs_review", "completed"):
            raise StoryQueueError("剧情任务字段损坏")
        if job.state == "pending":
            valid = job.token is None and job.evidence is None and job.reason is None
        elif job.state == "completed":
            valid = job.token is not None and job.evidence is not None and job.reason is None
        elif job.state == "active":
            valid = job.token is not None and job.evidence is None and job.reason is None
        else:
            valid = job.token is not None and job.evidence is None and job.reason is not None
        if not valid:
            raise StoryQueueError("剧情任务状态和证据不一致")
        for value in (job.token, job.evidence, job.reason):
            if value is not None:
                _text(value)
        return job

    @staticmethod
    def _action(row) -> StoryAction:
        try:
            action = StoryAction(**dict(row))
            for value in (action.job_id, action.job_token, action.control, action.plan_evidence):
                _text(value)
            if (type(action.ordinal) is not int or not 1 <= action.ordinal <= MAX_ACTIONS
                    or action.kind not in ('skip', 'reward')
                    or action.state not in ('planned', 'intent', 'verified')):
                raise StoryQueueError("剧情动作字段损坏")
            if action.state == 'planned':
                valid = action.token is None and action.confirmation is None and action.result is None
            else:
                valid = (type(action.token) is str and len(action.token) == 32
                         and all(c in '0123456789abcdef' for c in action.token)
                         and action.confirmation is not None
                         and ((action.result is not None) == (action.state == 'verified')))
            if not valid:
                raise StoryQueueError("剧情动作状态与证据不一致")
            for value in (action.confirmation, action.result):
                if value is not None:
                    _text(value)
            return action
        except (TypeError, KeyError) as exc:
            raise StoryQueueError("剧情动作结构损坏") from exc

    @classmethod
    def _validated_actions(cls, db, jobs):
        rows = db.execute("SELECT * FROM actions ORDER BY job_id,ordinal LIMIT ?",
                          (MAX_STORY_JOBS * MAX_ACTIONS + 1,)).fetchall()
        if len(rows) > MAX_STORY_JOBS * MAX_ACTIONS:
            raise StoryQueueError("剧情动作记录超过核验上限")
        known = {job.id: job for job in jobs}
        groups = {}
        for row in rows:
            action = cls._action(row)
            job = known.get(action.job_id)
            if job is None or job.state == 'pending' or job.token != action.job_token:
                raise StoryQueueError("剧情动作脱离原任务或执行令牌")
            groups.setdefault(action.job_id, []).append(action)
        plans = db.execute("SELECT * FROM action_plans LIMIT ?", (MAX_STORY_JOBS + 1,)).fetchall()
        if len(plans) > MAX_STORY_JOBS:
            raise StoryQueueError("剧情动作计划超过核验上限")
        if len({p['job_id'] for p in plans}) != len(plans) or {p['job_id'] for p in plans} != set(groups):
            raise StoryQueueError("剧情动作计划或逐步记录缺失")
        for plan in plans:
            actions = groups[plan['job_id']]
            specs = tuple(StoryActionSpec(a.kind, a.control) for a in actions)
            original_evidence = plan['plan_evidence']
            digest = plan['plan_hash']
            if (plan['job_token'] != known[plan['job_id']].token
                    or type(plan['action_count']) is not int or plan['action_count'] != len(actions)
                    or actions[0].plan_evidence != original_evidence
                    or not (digest == _extended_plan_hash(actions)
                            or (digest == _plan_hash(specs)
                                and all(a.plan_evidence == original_evidence for a in actions)))):
                raise StoryQueueError("剧情动作计划被截断、改写或脱离原执行")
            _specs(specs)
        for job_id, actions in groups.items():
            if [a.ordinal for a in actions] != list(range(1, len(actions)+1)):
                raise StoryQueueError("剧情动作序号缺失或重复")
            seen_unverified = False
            tokens = set()
            for action in actions:
                if seen_unverified and action.state != 'planned':
                    raise StoryQueueError("剧情动作跳步或存在多个未决动作")
                seen_unverified |= action.state != 'verified'
                if action.token is not None:
                    if action.token in tokens:
                        raise StoryQueueError("剧情动作令牌重复")
                    tokens.add(action.token)
            if known[job_id].state == 'completed' and seen_unverified:
                raise StoryQueueError("已完成剧情仍有未核实动作")
        return tuple(cls._action(row) for row in rows)

    def _expected_active(self, db, expected):
        if type(expected) is not StoryJob or expected.state != 'active':
            raise StoryQueueError("逐步动作仅允许原active剧情")
        row = db.execute("SELECT * FROM jobs WHERE id=?", (expected.id,)).fetchone()
        if row is None or self._job(row) != expected:
            raise StoryQueueError("剧情执行记录已变化，禁止替换内容")
        return expected

    def actions(self, expected: StoryJob) -> tuple[StoryAction, ...]:
        """读取原任务逐步动作；不初始化或推进状态。"""
        if type(expected) is not StoryJob:
            raise StoryQueueError("缺少原剧情任务")
        with self._transaction() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (expected.id,)).fetchone()
            if row is None or self._job(row) != expected:
                raise StoryQueueError("原剧情任务不匹配")
            return tuple(self._action(r) for r in db.execute(
                "SELECT * FROM actions WHERE job_id=? ORDER BY ordinal", (expected.id,)))

    def plan_actions(self, expected: StoryJob, specs: tuple[StoryActionSpec, ...], *,
                     verified_plan: bool, evidence: str) -> tuple[StoryAction, ...]:
        """仅记录已核实的单次输入序列；无默认按钮、无设备动作。"""
        if verified_plan is not True:
            raise StoryQueueError("跳过领奖流程尚未核实")
        _specs(specs)
        _text(evidence)
        with self._transaction() as db:
            self._expected_active(db, expected)
            if db.execute("SELECT 1 FROM actions WHERE job_id=?", (expected.id,)).fetchone():
                raise StoryQueueError("原动作计划已存在，禁止重置或替换")
            db.execute("INSERT INTO action_plans VALUES(?,?,?,?,?)",
                       (expected.id,expected.token,len(specs),evidence,_plan_hash(specs)))
            for ordinal, spec in enumerate(specs, 1):
                db.execute("""INSERT INTO actions
                    (job_id,job_token,ordinal,kind,control,state,plan_evidence)
                    VALUES(?,?,?,?,?,'planned',?)""",
                    (expected.id,expected.token,ordinal,spec.kind,spec.control,evidence))
            return tuple(self._action(r) for r in db.execute(
                "SELECT * FROM actions WHERE job_id=? ORDER BY ordinal", (expected.id,)))

    def append_actions(self, job: StoryJob, expected_actions: tuple[StoryAction, ...],
                       specs: tuple[StoryActionSpec, ...], evidence: str) -> tuple[StoryAction, ...]:
        """仅在原动作全部核实后，按原任务和完整动作快照追加。"""
        if (type(expected_actions) is not tuple or not 2 <= len(expected_actions) <= MAX_ACTIONS
                or any(type(action) is not StoryAction for action in expected_actions)):
            raise StoryQueueError('缺少原剧情动作计划快照')
        if type(specs) is not tuple or not 1 <= len(specs) <= MAX_ACTIONS:
            raise StoryQueueError('追加动作须为非空有界元组')
        _text(evidence)
        with self._transaction() as db:
            self._expected_active(db, job)
            current = tuple(self._action(row) for row in db.execute(
                'SELECT * FROM actions WHERE job_id=? ORDER BY ordinal', (job.id,)))
            if current != expected_actions or any(action.state != 'verified' for action in current):
                raise StoryQueueError('剧情动作链已变化或尚未全部核实，禁止追加')
            _specs(tuple(StoryActionSpec(action.kind, action.control) for action in current) + specs)
            for ordinal, spec in enumerate(specs, len(current) + 1):
                db.execute("""INSERT INTO actions
                    (job_id,job_token,ordinal,kind,control,state,plan_evidence)
                    VALUES(?,?,?,?,?,'planned',?)""",
                    (job.id,job.token,ordinal,spec.kind,spec.control,evidence))
            actions = tuple(self._action(row) for row in db.execute(
                'SELECT * FROM actions WHERE job_id=? ORDER BY ordinal', (job.id,)))
            db.execute('UPDATE action_plans SET action_count=?,plan_hash=? WHERE job_id=?',
                       (len(actions),_extended_plan_hash(actions),job.id))
            return actions

    def _expected_action(self, db, job, expected, state):
        self._expected_active(db, job)
        if type(expected) is not StoryAction or expected.job_id != job.id or expected.state != state:
            raise StoryQueueError("剧情动作阶段或任务不符")
        rows = [self._action(r) for r in db.execute(
            "SELECT * FROM actions WHERE job_id=? ORDER BY ordinal", (job.id,))]
        head = next((action for action in rows if action.state != 'verified'), None)
        if head != expected:
            raise StoryQueueError("剧情动作CAS冲突或上一动作尚未核实")

    def begin_action(self, job: StoryJob, expected: StoryAction, *,
                     verified_confirmation: bool, evidence: str) -> StoryAction:
        """CAS落意图；必须读回后复核新现场，才允许调用一次外部输入。"""
        if verified_confirmation is not True:
            raise StoryQueueError("剧情动作现场未核实")
        _text(evidence)
        with self._transaction() as db:
            self._expected_action(db,job,expected,'planned')
            db.execute("""UPDATE actions SET state='intent',token=?,confirmation=?
                       WHERE job_id=? AND ordinal=?""",
                       (uuid.uuid4().hex,evidence,job.id,expected.ordinal))
            return self._action(db.execute(
                "SELECT * FROM actions WHERE job_id=? AND ordinal=?",
                (job.id,expected.ordinal)).fetchone())

    def confirm_action(self, job: StoryJob, expected: StoryAction, *,
                       verified_result: bool, evidence: str) -> StoryAction:
        """仅独立核对原intent结果，不派发输入，不从点击返回推断成功。"""
        if verified_result is not True:
            raise StoryQueueError("剧情单步结果未核实")
        _text(evidence)
        with self._transaction() as db:
            self._expected_action(db,job,expected,'intent')
            db.execute("""UPDATE actions SET state='verified',result=?
                       WHERE job_id=? AND ordinal=?""", (evidence,job.id,expected.ordinal))
            return self._action(db.execute(
                "SELECT * FROM actions WHERE job_id=? AND ordinal=?",
                (job.id,expected.ordinal)).fetchone())

    def initialize(self):
        with self._transaction(create=True):
            pass

    def enqueue(self, kind: str, target: str, revision: str) -> StoryJob:
        if kind not in ("main", "character"):
            raise StoryQueueError("未知剧情类别")
        _text(target)
        _text(revision)
        return self.enqueue_many(((kind,target,revision),))[0]

    def enqueue_many(self, identities, *, expected_jobs=None, validate_current=None) -> tuple[StoryJob, ...]:
        """原子记录已核实身份；不初始化、领取或重置已存在任务。"""
        if type(identities) is not tuple or len(identities)>MAX_STORY_JOBS:
            raise StoryQueueError('剧情发现批次须为有界不可变元组')
        for identity in identities:
            if (type(identity) is not tuple or len(identity)!=3
                    or type(identity[0]) is not str or identity[0] not in ('main','character')):
                raise StoryQueueError('剧情发现身份格式非法')
            _text(identity[1])
            _text(identity[2])
        if len(set(identities))!=len(identities):
            raise StoryQueueError('剧情发现批次身份重复')
        if expected_jobs is not None and (type(expected_jobs) is not tuple
                or any(type(job) is not StoryJob for job in expected_jobs)):
            raise StoryQueueError('剧情预期队列快照非法')
        if validate_current is not None and not callable(validate_current):
            raise StoryQueueError('剧情发现事务守卫非法')
        with self._transaction() as db:
            current=tuple(self._job(r) for r in db.execute('SELECT * FROM jobs ORDER BY rowid'))
            if validate_current is not None:
                validate_current()
            if expected_jobs is not None and current!=expected_jobs:
                raise StoryQueueError('剧情发现入队CAS冲突')
            existing={(job.kind,job.target,job.revision) for job in current}
            if len(current)+sum(identity not in existing for identity in identities)>MAX_STORY_JOBS:
                raise StoryQueueError('剧情发现超过待办总数上限')
            results=[]
            for kind,target,revision in identities:
                db.execute("""INSERT INTO jobs(id,kind,target,revision,state)
                              VALUES(?,?,?,?,'pending')
                              ON CONFLICT(kind,target,revision) DO NOTHING""",
                           (uuid.uuid4().hex,kind,target,revision))
                results.append(self._job(db.execute(
                    'SELECT * FROM jobs WHERE kind=? AND target=? AND revision=?',
                    (kind,target,revision)).fetchone()))
            if validate_current is not None:
                validate_current()
            return tuple(results)

    def snapshot(self) -> tuple[StoryJob, ...]:
        with self._transaction() as db:
            return tuple(self._job(r) for r in db.execute("SELECT * FROM jobs ORDER BY rowid"))

    def claim(self, *, expected: StoryJob | None = None) -> StoryJob | None:
        """可绑定已核验的队首记录；队首变化时拒绝，不领取另一目标。"""
        if expected is not None and (type(expected) is not StoryJob or expected.state != 'pending'):
            raise StoryQueueError('只能按预期领取pending剧情')
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM jobs WHERE state IN ('active','needs_review')").fetchone():
                raise StoryQueueError("存在未决剧情；重启不代表允许重新播放")
            row = db.execute("SELECT * FROM jobs WHERE state='pending' ORDER BY rowid LIMIT 1").fetchone()
            if expected is not None and (row is None or self._job(row) != expected):
                raise StoryQueueError('预期剧情与当前队首不一致，禁止替换开播目标')
            if row is None:
                return None
            db.execute("UPDATE jobs SET state='active',token=? WHERE id=?",
                       (uuid.uuid4().hex, row["id"]))
            return self._job(db.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone())

    def finish(self, job: StoryJob, *, verified_complete: bool, evidence: str,
               expected_actions: tuple[StoryAction, ...] | None = None) -> StoryJob:
        if verified_complete is not True:
            raise StoryQueueError("必须核实完成后才可归档")
        if expected_actions is not None and type(expected_actions) is not tuple:
            raise StoryQueueError('预期动作链必须为不可变元组')
        _text(evidence)
        return self._transition(job, "completed", evidence=evidence, expected_actions=expected_actions)

    def hold(self, job: StoryJob, *, reason: str) -> StoryJob:
        _text(reason)
        return self._transition(job, "needs_review", reason=reason)

    def _transition(self, expected: StoryJob, state: str, *, evidence=None, reason=None,
                    expected_actions=None) -> StoryJob:
        with self._transaction() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (expected.id,)).fetchone()
            if row is None or self._job(row) != expected or expected.state != "active":
                raise StoryQueueError("剧情任务CAS冲突或非执行中状态")
            if state == "completed":
                actions = db.execute("SELECT * FROM actions WHERE job_id=? ORDER BY ordinal", (expected.id,)).fetchall()
                if expected_actions is not None and tuple(self._action(a) for a in actions) != expected_actions:
                    raise StoryQueueError('归档时动作链CAS冲突')
                if any(action["state"] != "verified" for action in actions):
                    raise StoryQueueError("剧情逐步动作尚未核实，禁止越过未决动作归档")
            db.execute("UPDATE jobs SET state=?,evidence=?,reason=? WHERE id=?",
                       (state, evidence, reason, expected.id))
            return self._job(db.execute("SELECT * FROM jobs WHERE id=?", (expected.id,)).fetchone())
