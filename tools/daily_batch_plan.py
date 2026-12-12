"""免费每日挑战批量计划与持久化消费账本。

票券消耗是不可逆外部副作用：先原子保存本计划，再由确认无歧义的实机执行器
点击一次批量参赛。错误/断线保持未决状态；无法证明全批结果前严禁重新提交。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime
import json
import os
from pathlib import Path
import uuid

try:
    from .daily_race_plan import NeedsReview
except ImportError:
    from daily_race_plan import NeedsReview

STATE_FILENAME = "daily_race.json"
JOURNAL_SCHEMA = 3
MAX_JOURNAL_BYTES = 131072
_PHASES = {"prepared", "submitting", "submitted", "result_saved", "completed", "cancelled"}


@dataclass(frozen=True)
class DailyBatchRun:
    day: str
    race: str
    difficulty: str
    batch: bool
    tickets_before: int
    operation_id: str
    phase: str = "prepared"
    target_count: int = 0
    tickets_after: int | None = None
    result_ids: tuple[str, ...] = ()
    cursor: int = 0
    debit_evidence: str | None = None
    result_evidence: tuple[str, ...] = ()
    summary_id: str | None = None
    summary_evidence: str | None = None
    summary_count: int = 0

    def is_partial_normal(self):
        return (self.race, self.difficulty, self.batch, self.tickets_before, self.target_count) == (
            "moonlight", "normal", True, 3, 1)

    @property
    def submission_count(self):
        if self.is_partial_normal():
            return 1
        return min(self.tickets_before, 3) if self.batch else min(self.tickets_before, 1)

    def validate(self) -> None:
        if (type(self.day) is not str or len(self.day) != 10
                or self.race not in ("moonlight", "jupiter")
                or not isinstance(self.difficulty, str) or not self.difficulty.strip()
                or type(self.batch) is not bool
                or type(self.tickets_before) is not int or not 0 <= self.tickets_before <= 3
                or not isinstance(self.operation_id, str) or len(self.operation_id) != 32
                or any(c not in "0123456789abcdef" for c in self.operation_id)
                or self.phase not in _PHASES or type(self.target_count) is not int
                or type(self.cursor) is not int or self.cursor < 0
                or not isinstance(self.result_ids, tuple)
                or any(not isinstance(v, str) or not v for v in self.result_ids)):
            raise NeedsReview("每日竞赛日志字段非法")
        try:
            if datetime.strptime(self.day, "%Y-%m-%d").strftime("%Y-%m-%d") != self.day:
                raise ValueError("invalid date")
        except ValueError as exc:
            raise NeedsReview("游戏日格式非法") from exc
        if type(self.result_evidence) is not tuple:
            raise NeedsReview("逐场凭证结构不成立")
        proofs = self.result_evidence + ((self.debit_evidence,) if self.debit_evidence is not None else ())
        if any(type(v) is not str or not v.strip() or len(v) > 500
               or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in v) for v in proofs):
            raise NeedsReview("批次证据引用损坏")
        summary = self.summary_id is not None
        if type(self.summary_count) is not int:
            raise NeedsReview("汇总数量非法")
        if summary:
            for value in (self.summary_id, self.summary_evidence):
                if (type(value) is not str or not value.strip() or len(value) > 500
                        or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)):
                    raise NeedsReview("整批汇总标识或凭证损坏")
            if (self.phase not in ("result_saved", "completed")
                    or self.summary_count != self.target_count or self.summary_count <= 0
                    or self.result_ids or self.result_evidence or self.cursor
                    or (self.phase == "completed" and self.debit_evidence is None)):
                raise NeedsReview("整批汇总不得伪装成独立逐场结果")
        elif self.summary_evidence is not None or self.summary_count != 0 or self.phase == "result_saved":
            raise NeedsReview("整批汇总凭证不完整")
        if self.phase not in ("submitted", "completed") and proofs:
            raise NeedsReview("当前阶段不应包含扣票或逐场凭证")
        if self.debit_evidence is not None:
            if len(self.result_evidence) != self.cursor:
                raise NeedsReview("逐场凭证须与结果游标一一对应")
        elif self.result_evidence:
            raise NeedsReview("缺少扣票凭证不能附加逐场凭证")
        expected = self.submission_count
        if self.phase == "prepared":
            if ((self.target_count != 0 and not self.is_partial_normal())
                    or self.tickets_after is not None or self.result_ids or self.cursor):
                raise NeedsReview("准备阶段包含未知的消费计划或未经核实的结果")
        elif self.phase == "submitting":
            if (self.target_count != expected or self.target_count <= 0
                    or self.tickets_after is not None or self.result_ids or self.cursor):
                raise NeedsReview("提交阶段目标数量异常")
        elif self.phase == "result_saved":
            if (self.target_count != expected or self.target_count <= 0
                    or self.tickets_after is not None or self.debit_evidence is not None):
                raise NeedsReview("保存汇总不代表已核实扣票")
        elif self.phase in ("submitted", "completed"):
            if (self.target_count != expected or self.target_count <= 0
                    or type(self.tickets_after) is not int
                    or self.tickets_after != self.tickets_before - self.target_count):
                raise NeedsReview("本次批量扣票证据不成立")
            if (len(self.result_ids) != self.cursor or self.cursor > self.target_count
                    or len(set(self.result_ids)) != len(self.result_ids)):
                raise NeedsReview("批量结果游标或唯一结果证据不匹配")
            if self.phase == "completed" and not summary and self.cursor != self.target_count:
                raise NeedsReview("未核实全部逐场结果，批量不可完成")
        elif self.phase == "cancelled":
            if (self.target_count != 0 or self.tickets_after != self.tickets_before
                    or self.result_ids or self.cursor):
                raise NeedsReview("取消必须证明未开始且票数不变")

    @classmethod
    def prepare(cls, day: str, race: str, difficulty: str, tickets: int,
                *, batch: bool, previous: DailyBatchRun | None = None,
                 target_count: int = 0) -> DailyBatchRun:
        if type(tickets) is not int or not 1 <= tickets <= 3:
            raise NeedsReview("剩余免费票券无法确认，禁止创建消费计划")
        if previous is not None:
            previous.validate()
            if previous.phase not in ("completed", "cancelled"):
                raise NeedsReview("上一批次未核实，禁止重放")
            if previous.day > day:
                raise NeedsReview("游戏日倒退，需核对时间")
            if previous.day == day and previous.tickets_after != tickets:
                raise NeedsReview("新一局票数与已核实账本不连续")
            if previous.day == day and previous.tickets_after == 0:
                raise NeedsReview("今日免费票券已用完")
        run = cls(day=day, race=race, difficulty=difficulty, batch=batch,
                  tickets_before=tickets, operation_id=uuid.uuid4().hex,
                   target_count=target_count)
        run.validate()
        return run

    def submitting(self) -> DailyBatchRun:
        self.validate()
        if self.phase != "prepared" or self.tickets_before <= 0:
            raise NeedsReview("无票券或本局已提交，拒绝重复提交")
        count = self.submission_count
        if count <= 0:
            raise NeedsReview("目标票券数量为零")
        return replace(self, phase="submitting", target_count=count)

    def submitted(self, tickets_after: int, *, evidence: str | None = None) -> DailyBatchRun:
        self.validate()
        if self.phase not in ("submitting", "result_saved") or type(tickets_after) is not int:
            raise NeedsReview("未处于唯一的待确认提交")
        if tickets_after != self.tickets_before - self.target_count:
            raise NeedsReview("实际扣票和本次批量目标不符，保留未决并停下")
        updated = replace(self, phase="completed" if self.phase == "result_saved" else "submitted",
                          tickets_after=tickets_after, debit_evidence=evidence)
        updated.validate()
        return updated

    def add_result(self, result_id: str, *, target: str, returned_to_lobby: bool,
                   evidence: str | None = None) -> DailyBatchRun:
        self.validate()
        if (self.phase != "submitted" or target != self.race
                or not isinstance(result_id, str) or not result_id.strip()
                or returned_to_lobby is not True or self.cursor >= self.target_count
                or result_id in self.result_ids):
            raise NeedsReview("赛事身份、结果或回大厅证据不足")
        if self.debit_evidence is not None and evidence is None:
            raise NeedsReview("逐场结果缺少持久化证据引用")
        if self.debit_evidence is None and evidence is not None:
            raise NeedsReview("旧扣票记录缺少凭证，禁止自动补写赛果")
        updated = replace(self, result_ids=(*self.result_ids, result_id), cursor=self.cursor + 1,
                          result_evidence=(*self.result_evidence, evidence) if evidence is not None else ())
        updated.validate()
        if updated.cursor == updated.target_count:
            updated = replace(updated, phase="completed")
            updated.validate()
        return updated

    def save_summary(self, summary_id: str, *, count: int, evidence: str) -> DailyBatchRun:
        """一次整批汇总，保留真实单份凭证，不生成独立赛果。"""
        self.validate()
        if self.phase not in ("submitting", "submitted") or self.cursor or self.result_ids:
            raise NeedsReview("原批次阶段不允许追加整批汇总")
        if self.phase == "submitted" and self.debit_evidence is None:
            raise NeedsReview("旧扣票无凭证，禁止自动归档")
        updated = replace(self, phase="completed" if self.phase == "submitted" else "result_saved",
                          summary_id=summary_id, summary_evidence=evidence, summary_count=count)
        updated.validate()
        return updated

    def cancelled(self, *, tickets_now: int, verified_not_submitted: bool) -> DailyBatchRun:
        self.validate()
        if (self.phase != "prepared" or verified_not_submitted is not True
                or type(tickets_now) is not int or tickets_now != self.tickets_before):
            raise NeedsReview("无法证明未提交且票数未变化")
        return replace(self, phase="cancelled", target_count=0, tickets_after=tickets_now)


class DailyBatchJournal:
    """原子状态转换；损坏、丢失、残锁均停止而不是重试。"""
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.marker = self.path.with_name(self.path.name + ".initialized")
        self.lock = self.path.with_name(self.path.name + ".lock")

    @staticmethod
    def _object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise NeedsReview("重复JSON字段，禁止采用歧义记录")
            result[key] = value
        return result

    def _identity(self):
        try:
            with self.marker.open("rb") as stream:
                raw = stream.read(65)
            identity = raw.decode("ascii")
            if (len(identity) != 33 or identity[-1] != "\n"
                    or any(c not in "0123456789abcdef" for c in identity[:-1])):
                raise NeedsReview("参赛标记损坏或旧格式，禁止自动迁移")
            return identity[:-1]
        except (OSError, UnicodeError) as exc:
            raise NeedsReview("参赛身份标记缺失或不可读，禁止重建") from exc

    def load(self, *, allow_lock: bool = False) -> DailyBatchRun | None:
        # 不同研究 instance 不能塞进原 CAS；只读侧车保留两份身份和原历史。
        try:
            from .daily_verified_import import present, sidecar, read_projection
        except ImportError:
            from daily_verified_import import present, sidecar, read_projection
        if present(sidecar(self.path)):
            try:
                return read_projection(self, allow_lock=allow_lock)
            except (OSError, UnicodeError, ValueError, TypeError, RecursionError) as exc:
                raise NeedsReview("已验结果接线无法核验，保留原历史且禁止回退") from exc
        return self._load_native(allow_lock=allow_lock)

    def _check_idle(self, allow_lock):
        if (self.lock.exists() and not allow_lock) or list(self.path.parent.glob(self.path.name + ".*.tmp")):
            raise NeedsReview("日志正在写入或残留锁，停止自动参赛")

    def _load_native(self, *, allow_lock: bool = False) -> DailyBatchRun | None:
        self._check_idle(allow_lock)
        if not self.path.exists() and not self.marker.exists():
            return None
        if not self.path.is_file() or not self.marker.is_file():
            raise NeedsReview("参赛账本或身份标记缺失，禁止重建")
        identity = self._identity()
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(MAX_JOURNAL_BYTES + 1)
            if len(raw) > MAX_JOURNAL_BYTES:
                raise NeedsReview("参赛账本超过读取上限")
            run, _ = self._decode_record(raw, identity)
            if self._identity() != identity:
                raise NeedsReview("参赛身份在读取期间变化")
            return run
        except OSError as exc:
            raise NeedsReview("参赛日志不可读取") from exc

    @classmethod
    def _decode_record(cls, raw, identity, *, sidecar_digest=None):
        try:
            payload = json.loads(raw.decode("utf8"), object_pairs_hook=cls._object)
            linked = type(payload) is dict and "verified_import_sha256" in payload
            if linked and (sidecar_digest is None or payload.pop("verified_import_sha256") != sidecar_digest):
                raise NeedsReview("后继批次缺少匹配的已验导入历史")
            if (type(payload) is not dict
                    or set(payload) != {"schema_version", "instance_id", "run"}
                    or type(payload["schema_version"]) is not int
                    or payload["schema_version"] != JOURNAL_SCHEMA
                    or payload["instance_id"] != identity):
                raise NeedsReview("参赛账本版本未知、身份不符或已被替换；禁止自动迁移")
            data = payload["run"]
            if type(data) is not dict or set(data) != set(DailyBatchRun.__dataclass_fields__):
                raise NeedsReview("参赛记录字段缺失或未知")
            if type(data["result_ids"]) is not list or type(data["result_evidence"]) is not list:
                raise NeedsReview("参赛结果列表结构损坏")
            data["result_ids"] = tuple(data["result_ids"])
            data["result_evidence"] = tuple(data["result_evidence"])
            run = DailyBatchRun(**data)
            run.validate()
            return run, linked
        except (OSError, UnicodeError, ValueError, TypeError, KeyError, RecursionError) as exc:
            raise NeedsReview("参赛日志不可核验，禁止重建或自动迁移") from exc

    def save(self, run: DailyBatchRun, *, expected: DailyBatchRun | None,
             before_commit=None) -> None:
        try:
            from . import daily_verified_import as verified
        except ImportError:
            import daily_verified_import as verified
        run.validate()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self.lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except OSError as exc:
            raise NeedsReview("参赛日志锁不可用，禁止并发") from exc
        identity = self.lock.stat()
        tmp = self.path.with_name(self.path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            archive_digest = None
            if verified.present(verified.sidecar(self.path)):
                current, source, archive, archive_digest = verified.connection_snapshot(self, allow_lock=True)
                if (run.day <= source.day or run.operation_id in
                        (source.operation_id, archive["history"]["operation_id"])):
                    raise NeedsReview("后继必须使用新游戏日和独立请求身份")
            else:
                current = self._load_native(allow_lock=True)
            if current != expected:
                raise NeedsReview("日志CAS冲突，拒绝覆盖")
            if expected is None:
                if run.phase != "prepared":
                    raise NeedsReview("新局必须从准备状态开始")
            elif expected.operation_id == run.operation_id:
                allowed = {"prepared": {"submitting", "cancelled"},
                           "submitting": {"submitted", "result_saved"},
                           "result_saved": {"completed"},
                           "submitted": {"submitted", "completed"},
                           "completed": set(), "cancelled": set()}
                if run.phase not in allowed[expected.phase]:
                    raise NeedsReview("非法批次状态转换")
                fixed = ("day", "race", "difficulty", "batch", "tickets_before", "operation_id")
                if any(getattr(run, key) != getattr(expected, key) for key in fixed):
                    raise NeedsReview("不可改写当前操作意图")
                if (expected.phase == 'prepared' and run.phase == 'submitting'
                        and run.target_count != expected.submission_count):
                    raise NeedsReview('提交数量与原准备批次不符')
                summary_change = expected.phase == "submitting" and run.phase == "result_saved" or expected.phase == "submitted" and run.summary_id is not None
                if expected.phase == "result_saved":
                    if (run.summary_id != expected.summary_id
                            or run.summary_evidence != expected.summary_evidence
                            or run.summary_count != expected.summary_count
                            or run.target_count != expected.target_count):
                        raise NeedsReview("原汇总不可改写")
                elif summary_change:
                    if (expected.cursor or run.cursor or run.result_ids or run.result_evidence
                            or run.target_count != expected.target_count
                            or run.tickets_after != expected.tickets_after
                            or run.debit_evidence != expected.debit_evidence):
                        raise NeedsReview("只允许为原批次保存一份汇总")
                elif expected.phase == "submitted":
                    if (run.target_count != expected.target_count
                            or run.tickets_after != expected.tickets_after
                            or run.cursor != expected.cursor + 1
                            or run.result_ids[:-1] != expected.result_ids
                            or run.debit_evidence != expected.debit_evidence
                            or (expected.debit_evidence is not None and
                                run.result_evidence[:-1] != expected.result_evidence)):
                        raise NeedsReview("批量结果只能追加一条新记录，禁止回退或改写")
                elif expected.phase == "submitting" and run.target_count != expected.target_count:
                    raise NeedsReview("提交后的批次数量不可改写")
            elif expected.phase not in ("completed", "cancelled") or run.phase != "prepared":
                raise NeedsReview("上一批次未决，禁止新ID覆盖")
            else:
                if run.day < expected.day:
                    raise NeedsReview("新批次游戏日倒退")
                if run.day == expected.day and run.tickets_before != expected.tickets_after:
                    raise NeedsReview("同游戏日新批次票数与前批次账本不连续")
            if current is None:
                # Identity is durable before the first record. A partial initialization is never retried.
                with self.marker.open("x", encoding="ascii", newline="\n") as stream:
                    stream.write(uuid.uuid4().hex + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
            instance_id = self._identity()
            if archive_digest is not None and instance_id != archive["history"]["instance_id"]:
                raise NeedsReview("目标身份与已批准的导入历史不符")
            record = {"schema_version": JOURNAL_SCHEMA, "instance_id": instance_id, "run": asdict(run)}
            if archive_digest is not None:
                record["verified_import_sha256"] = archive_digest
            payload = json.dumps(record, ensure_ascii=False, indent=2).encode("utf8")
            if len(payload) > MAX_JOURNAL_BYTES:
                raise NeedsReview("参赛账本超过落盘上限")
            with tmp.open("xb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            if archive_digest is not None:
                verified.source_snapshot()
                raw_archive = verified.checked_bytes(verified.sidecar(self.path), verified.MAX_SIDECAR_BYTES)
                if verified.sha(raw_archive) != archive_digest:
                    raise NeedsReview("发布前导入历史变化")
            if self._identity() != instance_id:
                raise NeedsReview("参赛身份在落盘期间变化，保留现场")
            # 锁内重读和临时文件刷盘都可能阻塞，发布前才核对本次提交许可。
            if before_commit is not None:
                before_commit()
            os.replace(tmp, self.path)
        except OSError as exc:
            raise NeedsReview("批次账本落盘失败，不得触摸设备") from exc
        finally:
            tmp.unlink(missing_ok=True)
            os.close(fd)
            try:
                current = self.lock.stat()
                if (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino):
                    self.lock.unlink()
            except FileNotFoundError:
                pass
