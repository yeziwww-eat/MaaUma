"""Fail-closed device boundary for LegendDriver.

The nav contract extends shot/tap_box with read_legend_catalog_page(frame),
scroll_legend_catalog(cursor) and read_legend_entry/debit/result(frame).
Each reader returns a verified same-frame dict. Catalog pages must include
sequence_verified, cursor/next_cursor, at_top/at_bottom, tickets and visible_cells.
Cells require verified stable_key/name/selectable/new_marker and GLOBAL positions.
Existing first-screen OCR fragments intentionally cannot satisfy this contract.
Reads never select a target; navigation is limited to catalog scrolling. Caller
must hold the device lease and persist the submitting record before clicking.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import uuid
from threading import Lock
from dataclasses import replace

try:
    from .daily_race_plan import LegendCard, NeedsReview, game_day
    from .legend_driver import LegendCatalogEvidence
    from .legend_plan import _layout, _text
    from .legend_store import LegendRecord, LegendSnapshot, _proof
    from .legend_submit import (LegendEntryEvidence, LegendDebitEvidence,
                                LegendResultEvidence, LegendSubmitter)
except ImportError:
    from daily_race_plan import LegendCard, NeedsReview, game_day
    from legend_driver import LegendCatalogEvidence
    from legend_plan import _layout, _text
    from legend_store import LegendRecord, LegendSnapshot, _proof
    from legend_submit import (LegendEntryEvidence, LegendDebitEvidence,
                               LegendResultEvidence, LegendSubmitter)


class LegendLiveAdapter:
    def __init__(self, nav, directory, *, guard=None, serial_owner=True, clock=None):
        self.nav, self.directory = nav, Path(directory)
        self.guard, self.serial_owner = guard, serial_owner
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._catalog = None
        self._issued = {}
        self._armed = set()
        self._attempted = set()
        self._dispatch_lock = Lock()

    def _now(self):
        return LegendSubmitter._aware(self.clock())

    def _ready(self):
        if self.serial_owner is not True:
            raise NeedsReview('传奇设备未独占')
        if self.guard is not None:
            if not callable(self.guard) or self.guard() is False:
                raise NeedsReview('传奇设备门禁拒绝')

    def _call(self, name, *args):
        callback = getattr(self.nav, name, None)
        if not callable(callback):
            raise NeedsReview('缺少已取证传奇能力: ' + name)
        try:
            return callback(*args)
        except NeedsReview:
            raise
        except Exception as exc:
            raise NeedsReview('传奇读取或输入失败，不自动重试') from exc

    def _observe(self, kind):
        self._ready()
        self.directory.mkdir(parents=True, exist_ok=True)
        frame = str(self.directory / ('legend_' + uuid.uuid4().hex + '.png'))
        if self._call('shot', frame) is not True or not Path(frame).is_file():
            raise NeedsReview('传奇新帧保存失败')
        data = self._call('read_legend_' + kind, frame)
        if type(data) is not dict:
            raise NeedsReview('传奇现场字段不完整')
        self._safe(data)
        return data, frame

    @staticmethod
    def _safe(data):
        if any(data.get(k) not in (None, False) for k in
               ('gem_cost', 'refill_prompt', 'restore_ticket_prompt')):
            raise NeedsReview('传奇宝石或补票提示，停止')
        if any(data.get(k) is not True for k in
               ('confirmed', 'race_identity_confirmed', 'free_ticket_confirmed',
                'no_refill_confirmed')):
            raise NeedsReview('传奇身份或免费无补充条件未核实')

    @staticmethod
    def _cells(data):
        cells = data.get('visible_cells')
        if type(cells) not in (tuple, list) or not cells:
            raise NeedsReview('传奇可见单元格缺失')
        cards = []
        for cell in cells:
            if (type(cell) is not dict or cell.get('name_status') != 'verified'
                    or cell.get('stable_key_verified') is not True
                    or cell.get('selectable_verified') is not True
                    or type(cell.get('selectable')) is not bool
                    or type(cell.get('new_marker')) is not bool):
                raise NeedsReview('传奇名称、稳定身份或可选性未核实')
            cards.append(LegendCard(
                cell.get('stable_key'), cell.get('name'), cell.get('page'),
                cell.get('row'), cell.get('column'), cell['new_marker'],
                cell['selectable']))
        return _layout(tuple(cards), True)[0]

    def _times(self, started, *, refresh=True):
        now = self._now()
        if now < started or now >= started + timedelta(seconds=30):
            raise NeedsReview('传奇观察过慢或时钟倒退')
        deadline = min(now + timedelta(seconds=20), started + timedelta(seconds=30))
        if refresh:
            local = now.astimezone(timezone(timedelta(hours=8)))
            boundary = local.replace(hour=5, minute=0, second=0, microsecond=0)
            if local >= boundary:
                boundary += timedelta(days=1)
            deadline = min(deadline, boundary)
            if game_day(started) != game_day(now):
                raise NeedsReview('传奇观察跨游戏日')
        return now, deadline

    def read_catalog(self, expected):
        if type(expected) is not LegendSnapshot:
            raise NeedsReview('缺少传奇预期快照')
        self._catalog = None
        started = self._now()
        seen, positions, cursors = {}, {}, set()
        previous, wanted, tickets = None, None, None
        for index in range(128):
            data, frame = self._observe('catalog_page')
            if (data.get('page') != 'legend_list'
                    or data.get('sequence_verified') is not True):
                raise NeedsReview('传奇完整页面序列未核实')
            cursor = data.get('cursor')
            _text(cursor)
            if index and cursor != wanted:
                raise NeedsReview('传奇分页游标断裂')
            if index == 0 and data.get('at_top') is not True:
                raise NeedsReview('传奇未从目录顶部开始')
            if type(data.get('at_bottom')) is not bool:
                raise NeedsReview('传奇底部状态未核实')
            if type(data.get('tickets')) is not int or data['tickets'] not in (0, 1):
                raise NeedsReview('传奇免费票数未核实')
            if tickets is None:
                tickets = data['tickets']
            if data['tickets'] != tickets:
                raise NeedsReview('扫描期间传奇票数变化')
            cards = self._cells(data)
            signature = tuple(c['stable_key'] for c in data['visible_cells']), cards
            for card in cards:
                position = (card.page, card.row, card.column)
                if ((card.key in seen and seen[card.key] != card)
                        or (position in positions and positions[position] != card.key)):
                    raise NeedsReview('传奇滚动重叠身份或全局位置冲突')
                seen[card.key], positions[position] = card, card.key
            self._times(started)
            if (previous == (cursor, signature, True)
                    and data['at_bottom'] is True):
                ordered, _ = _layout(tuple(seen.values()), True)
                observed, until = self._times(started)
                proof = LegendCatalogEvidence(
                    ordered, True, tickets, True, True, True, True, True,
                    frame, observed, until)
                self._catalog = proof
                return proof
            if cursor in cursors:
                raise NeedsReview('传奇游标循环或未证明底部')
            cursors.add(cursor)
            wanted = data.get('next_cursor')
            _text(wanted)
            if data['at_bottom'] is True and wanted != cursor:
                raise NeedsReview('底部游标仍指向未知页面')
            previous = cursor, signature, data['at_bottom']
            self._ready()
            if self._call('scroll_legend_catalog', cursor) is not True:
                raise NeedsReview('传奇受控滚动未确认')
        raise NeedsReview('传奇扫描超出边界')

    def _record(self, expected, phases, *, current_day=True):
        if type(expected) is not LegendRecord or expected.run.phase not in phases:
            raise NeedsReview('传奇原局阶段不符')
        expected.validate()
        if current_day and game_day(self._now()) != expected.run.day:
            raise NeedsReview('传奇原局已跨日')

    def _identity(self, expected, data, frame, started, *, refresh=True):
        values = dict(
            operation_id=expected.run.operation_id, day=expected.run.day,
            target=expected.run.target, mode=expected.plan.mode,
            layout_digest=expected.plan.layout_digest)
        if any(data.get(k) != v for k, v in values.items()):
            raise NeedsReview('传奇现场原局身份不符')
        observed, until = self._times(started, refresh=refresh)
        return dict(
            **values, confirmed=True, race_identity_confirmed=True,
            serial_owner_confirmed=True, evidence=frame,
            observed_at=observed, valid_until=until)

    def read_entry(self, expected):
        self._record(expected, ('prepared', 'submitting'))
        started = self._now()
        catalog = self._catalog
        if catalog is None or started >= catalog.valid_until:
            raise NeedsReview('缺少新鲜完整传奇目录，不能选人或推断布局')
        if _layout(catalog.cards, True)[1] != expected.plan.layout_digest:
            raise NeedsReview('传奇目录与原计划不符')
        data, frame = self._observe('entry')
        if (data.get('page') != 'legend_entry'
                or data.get('selected_target_confirmed') is not True
                or type(data.get('tickets')) is not int or data['tickets'] != 1):
            raise NeedsReview('传奇单张免费票或实际目标未核实')
        box = data.get('submit_box')
        if (type(box) is not dict or type(box.get('box')) not in (list, tuple)
                or len(box['box']) != 4
                or any(type(x) is not int or x < 0 for x in box['box'])
                or min(box['box'][2:]) <= 0):
            raise NeedsReview('传奇单次参赛控件未核实')
        proof = LegendEntryEvidence(
            **self._identity(expected, data, frame, started),
            cards=catalog.cards, scan_complete=True, tickets=1,
            selected_target_confirmed=True, free_ticket_confirmed=True,
            no_refill_confirmed=True)
        if self._now() >= catalog.valid_until:
            raise NeedsReview('完整目录在入口读取期间已过期')
        proof = replace(proof, valid_until=min(proof.valid_until, catalog.valid_until))
        control = dict(box, box=tuple(box['box']))
        self._issued[id(proof)] = proof, expected, control
        if expected.run.phase == 'prepared':
            self._armed.add(expected.run.operation_id)
        return proof

    def click_once(self, expected, proof):
        if not self._dispatch_lock.acquire(blocking=False):
            raise NeedsReview('传奇输入已占用，禁止并发重放')
        try:
            return self._click_once(expected, proof)
        finally:
            self._dispatch_lock.release()

    def _click_once(self, expected, proof):
        self._record(expected, ('submitting',))
        issued = self._issued.get(id(proof))
        if (type(proof) is not LegendEntryEvidence or issued is None
                or issued[0] is not proof or issued[1] != expected):
            raise NeedsReview('传奇凭证并非本阶段签发')
        operation = expected.run.operation_id
        if operation in self._attempted or operation not in self._armed:
            raise NeedsReview('传奇禁止恢复提交或重放')
        if type(proof.tickets) is not int or proof.tickets != 1:
            raise NeedsReview('传奇必须恰好一张免费票')
        self._ready()
        now = self._now()
        if not proof.observed_at <= now < proof.valid_until:
            raise NeedsReview('传奇凭证已过期')
        fresh = self.read_entry(expected)
        control = self._issued[id(fresh)][2]
        self._ready()
        now = self._now()
        if not (proof.observed_at <= now < proof.valid_until
                and fresh.observed_at <= now < fresh.valid_until):
            raise NeedsReview('传奇派发前凭证已过期')
        self._attempted.add(operation)
        self._call('tap_box', control, '单次免费传奇参赛')

    def read_debit(self, expected):
        self._record(expected, ('submitting',))
        started = self._now()
        data, frame = self._observe('debit')
        if (type(data.get('tickets_before')) is not int or data['tickets_before'] != 1
                or type(data.get('tickets_after')) is not int or data['tickets_after'] != 0):
            raise NeedsReview('传奇免费票1→0未核实')
        return LegendDebitEvidence(
            **self._identity(expected, data, frame, started),
            tickets_before=1, tickets_after=0, free_ticket_confirmed=True,
            no_refill_confirmed=True)

    def read_result(self, expected):
        self._record(expected, ('submitted',), current_day=False)
        if game_day(self._now()) < expected.run.day:
            raise NeedsReview('传奇结果时钟早于原局')
        started = self._now()
        data, frame = self._observe('result')
        if data.get('returned_to_lobby') is not True:
            raise NeedsReview('传奇原赛果或返回大厅未核实')
        _proof(data.get('result_id'))
        return LegendResultEvidence(
            **self._identity(expected, data, frame, started, refresh=False),
            result_id=data['result_id'], returned_to_lobby=True)

