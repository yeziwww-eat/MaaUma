"""每日传奇离线事务账本：完成赛果和后继游标原子保存；不操作设备。"""
from contextlib import contextmanager
from dataclasses import dataclass, asdict, replace
from pathlib import Path
import json
import os
import sqlite3
import uuid

try:
    from .daily_race_plan import RaceRun, LegendCard, NeedsReview
    from .legend_plan import LegendRunPlan, LegendCursor, advance_legend_cursor
except ImportError:
    from daily_race_plan import RaceRun, LegendCard, NeedsReview
    from legend_plan import LegendRunPlan, LegendCursor, advance_legend_cursor

LEGEND_SCHEMA = 1
MAX_RECORDS = 5000
MAX_PAYLOAD = 32768


def _proof(value):
    if (type(value) is not str or not value.strip() or len(value)>500
            or any(ord(c)<32 or 127<=ord(c)<=159 for c in value)):
        raise NeedsReview('传奇证据引用必须为非空有界文本')
    return value


@dataclass(frozen=True)
class LegendRecord:
    plan: LegendRunPlan
    run: RaceRun
    cursor_after: LegendCursor | None
    confirmation: str | None = None
    debit_evidence: str | None = None
    result_evidence: str | None = None
    cancel_evidence: str | None = None

    def validate(self):
        if type(self.plan) is not LegendRunPlan or type(self.run) is not RaceRun:
            raise NeedsReview('传奇记录缺少原计划或原局')
        self.plan.validate()
        self.run.validate()
        if any(getattr(self.run,key)!=getattr(self.plan.run,key)
               for key in ('kind','day','target','tickets_before','operation_id')):
            raise NeedsReview('传奇记录脱离原计划')
        phase=self.run.phase
        if ((phase=='prepared' and self.confirmation is not None)
                or (phase in ('submitting','submitted','completed') and self.confirmation is None)
                or (self.debit_evidence is not None) != (phase in ('submitted','completed'))
                or (self.result_evidence is not None) != (phase=='completed')
                or (self.cancel_evidence is not None) != (phase=='cancelled')):
            raise NeedsReview('传奇阶段与独立证据不一致')
        for value in (self.confirmation,self.debit_evidence,self.result_evidence,self.cancel_evidence):
            if value is not None:_proof(value)
        wanted=(advance_legend_cursor(self.plan,self.run) if phase=='completed'
                else self.plan.cursor_before)
        if self.cursor_after != wanted:
            raise NeedsReview('传奇游标未与原局结果原子关联')


@dataclass(frozen=True)
class LegendSnapshot:
    records: tuple[LegendRecord, ...]
    cursor: LegendCursor | None

    @property
    def latest(self):
        return self.records[-1] if self.records else None


def _object(pairs):
    result={}
    for key,value in pairs:
        if key in result:raise NeedsReview('传奇日志含重复JSON字段')
        result[key]=value
    return result


def _fields(cls,value):
    if type(value) is not dict or set(value)!=set(cls.__dataclass_fields__):
        raise NeedsReview('传奇日志字段缺失或存在未知字段')
    return value


def _cursor(value):
    if value is None:return None
    cursor=LegendCursor(**_fields(LegendCursor,value))
    cursor.validate()
    return cursor


def _decode(payload):
    if type(payload) is not str or len(payload.encode('utf8'))>MAX_PAYLOAD:
        raise NeedsReview('传奇日志超过读取上限')
    try:
        value=_fields(LegendRecord,json.loads(payload,object_pairs_hook=_object))
        plan_value=dict(_fields(LegendRunPlan,value['plan']))
        plan_value['run']=RaceRun(**_fields(RaceRun,plan_value['run']))
        plan_value['card']=LegendCard(**_fields(LegendCard,plan_value['card']))
        plan_value['cursor_before']=_cursor(plan_value['cursor_before'])
        value['plan']=LegendRunPlan(**plan_value)
        value['run']=RaceRun(**_fields(RaceRun,value['run']))
        value['cursor_after']=_cursor(value['cursor_after'])
        record=LegendRecord(**value)
        record.validate()
        return record
    except (TypeError,KeyError,RecursionError,ValueError) as exc:
        raise NeedsReview('传奇记录结构损坏') from exc


def _encode(record):
    record.validate()
    payload=json.dumps(asdict(record),ensure_ascii=False,separators=(',',':'))
    if len(payload.encode('utf8'))>MAX_PAYLOAD:raise NeedsReview('传奇记录过大')
    return payload


class LegendStore:
    def __init__(self,path):
        self.path=Path(path)
        self.marker=self.path.with_name(self.path.name+'.initialized')

    def _identity(self):
        try:
            if self.marker.stat().st_size!=33:raise NeedsReview('传奇身份标记尺寸非法')
            identity=self.marker.read_bytes()
            if identity[-1:]!=b'\n' or any(c not in b'0123456789abcdef' for c in identity[:32]):
                raise NeedsReview('传奇身份标记损坏')
            return identity[:32].decode('ascii')
        except OSError as exc:raise NeedsReview('传奇身份标记缺失或不可读') from exc

    @staticmethod
    def _read(db):
        rows=db.execute('SELECT * FROM records ORDER BY seq LIMIT ?', (MAX_RECORDS+1,)).fetchall()
        counts=db.execute('SELECT record_count FROM identity').fetchall()
        if (len(counts)!=1 or type(counts[0][0]) is not int or counts[0][0]!=len(rows)):
            raise NeedsReview('传奇历史记录总数不一致')
        if len(rows)>MAX_RECORDS:raise NeedsReview('传奇历史超过核验上限')
        records=[]
        cursor=None
        previous=None
        ids=set()
        results=set()
        for ordinal,row in enumerate(rows,1):
            if set(row.keys())!={'seq','payload'} or row['seq']!=ordinal:
                raise NeedsReview('传奇历史顺序缺失')
            record=_decode(row['payload'])
            if record.plan.cursor_before!=cursor or record.run.operation_id in ids:
                raise NeedsReview('传奇历史游标断链或原局身份重复')
            record.plan.run._check_previous(previous)
            if record.run.phase=='completed':
                if record.run.result_id in results:raise NeedsReview('传奇赛果身份重复')
                results.add(record.run.result_id)
            ids.add(record.run.operation_id)
            records.append(record)
            cursor=record.cursor_after
            previous=record.run
        return LegendSnapshot(tuple(records),cursor)

    @contextmanager
    def _transaction(self,*,create=False):
        initializing=False
        if create and not self.path.exists() and not self.marker.exists():
            self.path.parent.mkdir(parents=True,exist_ok=True)
            try:
                with self.marker.open('xb') as f:
                    f.write((uuid.uuid4().hex+'\n').encode('ascii'))
                    f.flush()
                    os.fsync(f.fileno())
                initializing=True
            except OSError as exc:raise NeedsReview('传奇初始化冲突') from exc
        elif not self.path.is_file() or not self.marker.is_file():
            raise NeedsReview('传奇账本或标记缺失，禁止重建后参赛')
        identity=self._identity()
        db=None
        try:
            if any(self.path.with_name(self.path.name+suffix).exists() for suffix in ('-wal','-shm')):
                raise NeedsReview('不支持的传奇日志附属文件')
            db=sqlite3.connect(self.path.resolve().as_uri()+('?mode=rwc' if initializing else '?mode=rw'),
                               uri=True,timeout=.1,isolation_level=None)
            db.row_factory=sqlite3.Row
            if db.execute('PRAGMA journal_mode').fetchone()[0]!='delete':
                raise NeedsReview('传奇账本日志模式异常')
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            if initializing:
                db.execute('CREATE TABLE identity(value TEXT NOT NULL,record_count INTEGER NOT NULL)')
                db.execute('INSERT INTO identity VALUES(?,0)',(identity,))
                db.execute('CREATE TABLE records(seq INTEGER PRIMARY KEY,payload TEXT NOT NULL)')
                db.execute('PRAGMA user_version='+str(LEGEND_SCHEMA))
            if db.execute('PRAGMA user_version').fetchone()[0]!=LEGEND_SCHEMA:
                raise NeedsReview('未知传奇账本版本，不自动迁移')
            identities=db.execute('SELECT value FROM identity').fetchall()
            if len(identities)!=1 or identities[0][0]!=identity:
                raise NeedsReview('传奇数据库身份不符')
            if db.execute('PRAGMA quick_check').fetchone()[0]!='ok':
                raise NeedsReview('传奇数据库完整性异常')
            self._read(db)
            yield db
            self._read(db)
            if self._identity()!=identity:raise NeedsReview('传奇标记在事务期间变化')
            db.execute('COMMIT')
        except sqlite3.Error as exc:
            if db is not None and db.in_transaction:db.execute('ROLLBACK')
            raise NeedsReview('传奇账本锁定、损坏或落盘失败') from exc
        except BaseException:
            if db is not None and db.in_transaction:db.execute('ROLLBACK')
            raise
        finally:
            if db is not None:db.close()

    def initialize(self):
        with self._transaction(create=True):pass

    def snapshot(self):
        with self._transaction() as db:return self._read(db)

    def prepare(self,plan,*,expected):
        if type(plan) is not LegendRunPlan or type(expected) is not LegendSnapshot:
            raise NeedsReview('缺少原计划或预期完整快照')
        plan.validate()
        with self._transaction() as db:
            current=self._read(db)
            if current!=expected or plan.cursor_before!=current.cursor:
                raise NeedsReview('传奇准备CAS或游标冲突')
            plan.run._check_previous(current.latest.run if current.latest else None)
            record=LegendRecord(plan,plan.run,plan.cursor_before)
            db.execute('INSERT INTO records VALUES(?,?)',(len(current.records)+1,_encode(record)))
            db.execute('UPDATE identity SET record_count=?',(len(current.records)+1,))
            return record

    def _change(self,expected,change):
        if type(expected) is not LegendRecord:raise NeedsReview('缺少预期原传奇记录')
        expected.validate()
        with self._transaction() as db:
            current=self._read(db)
            if current.latest!=expected:raise NeedsReview('传奇阶段CAS冲突')
            record=change(expected)
            db.execute('UPDATE records SET payload=? WHERE seq=?',(_encode(record),len(current.records)))
            return record

    def begin(self,expected,*,verified_confirmation,evidence):
        if verified_confirmation is not True:raise NeedsReview('传奇确认未核实')
        _proof(evidence)
        return self._change(expected,lambda r:replace(r,run=r.run.submitting(),confirmation=evidence))

    def confirm_debit(self,expected,*,tickets_after,verified_debit,evidence):
        if verified_debit is not True:raise NeedsReview('传奇扣票未核实')
        _proof(evidence)
        return self._change(expected,lambda r:replace(r,run=r.run.submitted(tickets_after),debit_evidence=evidence))

    def complete(self,expected,*,target,result_id,returned_to_lobby,verified_result,evidence):
        if verified_result is not True:raise NeedsReview('传奇赛果未核实')
        _proof(evidence)
        _proof(result_id)
        def change(record):
            done=record.run.completed(target=target,result_id=result_id,returned_to_lobby=returned_to_lobby)
            return replace(record,run=done,cursor_after=advance_legend_cursor(record.plan,done),result_evidence=evidence)
        return self._change(expected,change)

    def cancel(self,expected,*,tickets_now,verified_not_submitted,evidence):
        _proof(evidence)
        return self._change(expected,lambda r:replace(r,run=r.run.cancelled(
            ticket_now=tickets_now,verified_not_submitted=verified_not_submitted),cancel_evidence=evidence))
