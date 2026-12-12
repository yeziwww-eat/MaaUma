"""每日竞赛的离线计划与消费日志：未知结果不能因重试或跨日被覆盖。

此模块不导入 Maa/ADB，不操作设备。实机执行者须先保存 submitting，
再点击一次参赛；未知状态保留原局，只有票数和结果证据均成立才计为完成。
"""
from __future__ import annotations

import json
import os
import unicodedata
import uuid
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path


# 选人页首卡、决定与赛后返回到大厅的固定点；多条链路共用同一点，散落字面量统一收在这里。
FIRST_CARD_POINT = (83, 710)
SELECTION_DECIDE_POINT = (360, 1080)
SETTLEMENT_RETURN_POINT = (80, 1080)


class NeedsReview(ValueError):
    """信息不完整或消费尚未核实，调用方必须停手而非重放。"""


def game_day(now: datetime, refresh_hour: int = 5) -> str:
    """游戏日按北京时间05:00计算；无时区的旧调度时间视为北京时间。"""
    if not isinstance(now, datetime):
        raise NeedsReview("游戏日必须使用有效时间")
    if type(refresh_hour) is not int or not 0 <= refresh_hour <= 23:
        raise NeedsReview("刷新小时非法")
    # API/测试可能传UTC；不能用UTC的小时直接清日额度。
    if now.tzinfo is not None:
        now = now.astimezone(timezone(timedelta(hours=8)))
    return (now if now.hour >= refresh_hour else now - timedelta(days=1)).strftime("%Y-%m-%d")


def _name(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).split()).casefold()


@dataclass(frozen=True)
class LegendCard:
    key: str
    name: str
    page: int
    row: int
    column: int
    is_new: bool
    selectable: bool = True


@dataclass(frozen=True)
class LegendChoice:
    status: str
    card: LegendCard | None = None
    reason: str = ""


def choose_legend(cards: list[LegendCard], mode: str, *, name: str = "",
                  last_key: str | None = None, scan_complete: bool = False) -> LegendChoice:
    if mode not in ("name", "sequence", "new"):
        raise NeedsReview("未知传奇选人模式")
    keys, positions = set(), set()
    for card in cards:
        pos = (card.page, card.row, card.column)
        if (not isinstance(card.key, str) or not card.key.strip()
                or not isinstance(card.name, str) or not card.name.strip()
                or any(type(v) is not int or v < 0 for v in pos)
                or type(card.is_new) is not bool or type(card.selectable) is not bool
                or card.key in keys or pos in positions):
            raise NeedsReview("列表身份或位置不唯一，需重新取证")
        keys.add(card.key)
        positions.add(pos)
    if not scan_complete:
        return LegendChoice("need_scan", reason="尚未完成列表扫描，不能宣称无目标")
    ordered = sorted(cards, key=lambda c: (c.page, c.row, c.column))
    if mode == "name":
        if not isinstance(name, str) or not _name(name):
            raise NeedsReview("请指定赛马娘名字")
        matches = [c for c in ordered if _name(c.name) == _name(name)]
        if len(matches) > 1:
            raise NeedsReview("指定名字对应多个对象，需确认服装或身份")
        if matches and matches[0].selectable:
            return LegendChoice("selected", matches[0])
        return LegendChoice("no_target", reason="未找到可挑战的指定对象")
    if mode == "new":
        matches = [c for c in ordered if c.is_new and c.selectable]
        return (LegendChoice("selected", matches[0]) if matches
                else LegendChoice("no_target", reason="完整扫描后无可挑战NEW"))
    if last_key is not None:
        previous = [i for i, c in enumerate(ordered) if c.key == last_key]
        if len(previous) != 1:
            raise NeedsReview("顺序游标对象已消失或列表变化，禁止猜测位置")
        start = previous[0] + 1
        ordered = ordered[start:] + ordered[:start]
    matches = [c for c in ordered if c.selectable]
    return (LegendChoice("selected", matches[0]) if matches
            else LegendChoice("no_target", reason="无可挑战对象"))


_PHASES = {"prepared", "submitting", "submitted", "completed", "cancelled"}


@dataclass(frozen=True)
class RaceRun:
    kind: str
    day: str
    target: str
    tickets_before: int
    operation_id: str
    phase: str = "prepared"
    tickets_after: int | None = None
    result_id: str | None = None
    returned_to_lobby: bool = False

    def validate(self) -> None:
        try:
            valid_day = datetime.strptime(self.day, "%Y-%m-%d").strftime("%Y-%m-%d") == self.day
        except (ValueError, TypeError):
            valid_day = False
        if (type(self.kind) is not str or self.kind not in ("daily", "legend") or not valid_day
                or not isinstance(self.target, str) or not self.target.strip()
                or type(self.tickets_before) is not int or self.tickets_before <= 0
                or not isinstance(self.operation_id, str)
                or len(self.operation_id) != 32
                or any(c not in "0123456789abcdef" for c in self.operation_id)
                or type(self.phase) is not str or self.phase not in _PHASES
                or type(self.returned_to_lobby) is not bool):
            raise NeedsReview("参赛日志字段非法，禁止重置后自动参赛")
        if self.phase in ("submitted", "completed"):
            if type(self.tickets_after) is not int or self.tickets_after != self.tickets_before - 1:
                raise NeedsReview("缺少本次单票消费证据")
        elif self.phase == "cancelled":
            if type(self.tickets_after) is not int or self.tickets_after != self.tickets_before:
                raise NeedsReview("取消日志缺少未扣票证据")
        elif self.tickets_after is not None:
            raise NeedsReview("尚未确认提交却含扣票结果")
        if self.phase == "completed":
            if not isinstance(self.result_id, str) or not self.result_id.strip() or not self.returned_to_lobby:
                raise NeedsReview("缺少原局结果和回大厅证据")
        elif self.result_id is not None or self.returned_to_lobby:
            raise NeedsReview("未完成的记录不能含完成证据")

    @classmethod
    def prepare(cls, kind: str, day: str, target: str, tickets: int,
                previous: RaceRun | None = None) -> RaceRun:
        run = cls(kind, day, target, tickets, uuid.uuid4().hex)
        run.validate()
        run._check_previous(previous)
        return run

    def _check_previous(self, previous: RaceRun | None) -> None:
        if self.phase != "prepared":
            raise NeedsReview("新日志必须从准备阶段开始")
        if previous is not None:
            previous.validate()
            if previous.kind != self.kind:
                raise NeedsReview("日志属于另一类竞赛")
            if previous.phase not in ("completed", "cancelled"):
                raise NeedsReview("上次操作仍未核实，跨日也不能重放")
            if previous.kind == "legend" and previous.phase == "completed" and previous.day == self.day:
                raise NeedsReview("当日传奇已完成")
            if previous.day > self.day:
                raise NeedsReview("游戏日倒退，请检查时间")
            # 同日票数跳变可能是额外消费或恢复；规则未确认，不能凭空增加额度。
            if previous.day == self.day and self.tickets_before != previous.tickets_after:
                raise NeedsReview("同日票数不连续，需核实额度变化")

    def submitting(self) -> RaceRun:
        self.validate()
        if self.phase != "prepared":
            raise NeedsReview("禁止再次提交同一局")
        return replace(self, phase="submitting")

    def submitted(self, ticket_now: int) -> RaceRun:
        self.validate()
        if self.phase != "submitting" or type(ticket_now) is not int or ticket_now != self.tickets_before - 1:
            raise NeedsReview("无法确认恰好扣除一张票，保留未决操作")
        return replace(self, phase="submitted", tickets_after=ticket_now)

    def completed(self, *, target: str, result_id: str, returned_to_lobby: bool) -> RaceRun:
        self.validate()
        if (self.phase != "submitted" or target != self.target
                or not isinstance(result_id, str) or not result_id.strip()
                or returned_to_lobby is not True):
            raise NeedsReview("结果身份或回大厅证据不足")
        return replace(self, phase="completed", result_id=result_id, returned_to_lobby=True)

    def cancelled(self, *, ticket_now: int, verified_not_submitted: bool) -> RaceRun:
        self.validate()
        if (self.phase not in ("prepared", "submitting")
                or verified_not_submitted is not True
                or type(ticket_now) is not int or ticket_now != self.tickets_before):
            raise NeedsReview("无法证明本局未提交且未扣票")
        return replace(self, phase="cancelled", tickets_after=ticket_now)


class RaceJournal:
    """原子保存＋期望值比对。残留锁/坏文件均停手，绝不回退旧账后重放。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.lock = self.path.with_name(self.path.name + ".lock")
        self.marker = self.path.with_name(self.path.name + ".initialized")

    def _check_artifacts(self, *, locked: bool = False) -> None:
        if ((not locked and self.lock.exists())
                or any(self.path.parent.glob(self.path.name + ".*.tmp"))):
            raise NeedsReview("残留锁或临时日志，需核对现场，禁止自动恢复")

    @staticmethod
    def _object(pairs):
        payload = {}
        for key, value in pairs:
            if key in payload:
                raise NeedsReview("日志含重复字段")
            payload[key] = value
        return payload

    def load(self) -> RaceRun | None:
        return self._load()

    def _load(self, *, locked: bool = False) -> RaceRun | None:
        try:
            self._check_artifacts(locked=locked)
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            # 首次创建前先留下标记；以后日志消失不能再被误认为从未消费。
            if self.marker.exists():
                raise NeedsReview("参赛日志丢失，禁止自动重建") from exc
            return None
        except (OSError, UnicodeError) as exc:
            raise NeedsReview("参赛日志无法读取，禁止自动重建") from exc
        try:
            payload = json.loads(text, object_pairs_hook=self._object)
            if type(payload) is not dict or set(payload) != set(RaceRun.__dataclass_fields__):
                raise NeedsReview("日志字段必须完整且无额外字段")
            run = RaceRun(**payload)
            run.validate()
            self._check_artifacts(locked=locked)
            return run
        except (OSError, TypeError, ValueError, RecursionError) as exc:
            raise NeedsReview("参赛日志校验失败，需核对现场") from exc

    def save(self, run: RaceRun, *, expected: RaceRun | None) -> None:
        if type(run) is not RaceRun or (expected is not None and type(expected) is not RaceRun):
            raise NeedsReview("保存必须提供完整参赛状态")
        run.validate()
        if expected is not None:
            expected.validate()
        temp = self.path.with_name(self.path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except OSError as exc:
            raise NeedsReview("参赛日志被占用或残留锁，禁止并发写入") from exc
        identity = None
        temp_created = False
        try:
            identity = os.fstat(fd)
            if self._load(locked=True) != expected:
                raise NeedsReview("参赛日志已变化，禁止覆盖新状态")
            if expected is not None and expected.operation_id == run.operation_id:
                allowed = {"prepared": {"submitting", "cancelled"},
                           "submitting": {"submitted", "cancelled"},
                           "submitted": {"completed"}, "completed": set(), "cancelled": set()}
                fixed = ("kind", "day", "target", "tickets_before")
                if (run.phase not in allowed[expected.phase]
                        or any(getattr(run, k) != getattr(expected, k) for k in fixed)
                        or (expected.phase == "submitted"
                            and run.tickets_after != expected.tickets_after)):
                    raise NeedsReview("禁止逆转或改写当前操作")
            else:
                run._check_previous(expected)
            # 在首次落盘之前写持久标记；中断后宁可停手，也不能丢账重放。
            if not self.marker.exists():
                with self.marker.open("x", encoding="utf-8") as stream:
                    stream.write("参赛日志已初始化，日志缺失时须人工核实。\n")
                    stream.flush()
                    os.fsync(stream.fileno())
            with temp.open("x", encoding="utf-8") as stream:
                temp_created = True
                json.dump(asdict(run), stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.path)
        except OSError as exc:
            raise NeedsReview("日志落盘失败，禁止点击参赛") from exc
        finally:
            # 只删除本次创建的文件；保存失败也不能清除后来者的锁。
            try:
                try:
                    if temp_created:
                        temp.unlink(missing_ok=True)
                finally:
                    os.close(fd)
                    try:
                        current = self.lock.stat()
                        if (identity is not None
                                and (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino)):
                            self.lock.unlink()
                    except FileNotFoundError:
                        pass
            except OSError as exc:
                raise NeedsReview("日志清理失败，需核对残留文件") from exc
