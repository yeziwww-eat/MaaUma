"""商店持久化消费账本；没有付款适配器，未决不重放或跨月清零。"""
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import json
import os
import sqlite3
import uuid

try:
    from .monthly_shop import ExchangeObservation, plan_exchange
except ImportError:
    from monthly_shop import ExchangeObservation, plan_exchange


SHOP_SCHEMA = 3
MAX_RECORDS = 5000
_UNSPECIFIED_SNAPSHOT = object()


class ShopLedgerError(ValueError):
    pass


def _text(value):
    if type(value) is not str or not value.strip() or len(value) > 1000 or any(ord(c) < 32 for c in value):
        raise ShopLedgerError('操作标识或证据无效')
    return value


def _plan(value):
    if type(value) is not dict:
        raise ShopLedgerError('兑换计划无效')
    try:
        obs = ExchangeObservation(value['month'], value['shop'], value['product'], value['category'],
                                  value['currency'], value['unit_price'], value['balance_before'],
                                  value['monthly_limit'], value['remaining_before'], True, value['evidence'],
                                  value.get('limit_kind', 'monthly_remaining'), value.get('exchange_limit'),
                                  value.get('clover_preview'))
        settings = {'monthly_shop': {'enabled': True, 'shops': {obs.shop: {
            'enabled': True, 'items': [obs.product]}}}}
        if obs.clover_preview is not None:
            settings['monthly_shop']['shops'][obs.shop]['quantities'] = {obs.product: value['quantity']}
        canonical = plan_exchange(settings, obs, value['quantity'])
        if canonical is None or canonical != value or value.get('can_submit') is not False:
            raise ValueError('plan differs')
        return canonical
    except (KeyError, TypeError, ValueError) as exc:
        raise ShopLedgerError('计划缺字段、含未知字段或资源核验不成立') from exc


@dataclass(frozen=True)
class ShopOperation:
    operation_id: str
    payload: str
    state: str
    receipt: str | None = None

    @property
    def plan(self):
        return _plan(json.loads(self.payload))


class ShopLedger:
    def __init__(self, path):
        self.path = Path(path)
        self.marker = self.path.with_name(self.path.name + '.initialized')

    def _identity(self):
        try:
            if self.marker.stat().st_size > 64:
                raise ShopLedgerError('账本身份标记损坏')
            identity = self.marker.read_text(encoding='utf8').strip()
            if len(identity) != 32 or any(c not in '0123456789abcdef' for c in identity):
                raise ShopLedgerError('账本身份标记损坏')
            return identity
        except (OSError, UnicodeError) as exc:
            raise ShopLedgerError('账本身份标记不可读') from exc

    @staticmethod
    def _read(db):
        metadata = db.execute('SELECT record_count FROM history').fetchall()
        if (len(metadata) != 1 or type(metadata[0]['record_count']) is not int
                or not 0 <= metadata[0]['record_count'] <= MAX_RECORDS):
            raise ShopLedgerError('兑换历史计数无法核验')
        records = db.execute('SELECT * FROM operations ORDER BY rowid LIMIT ?', (MAX_RECORDS + 1,)).fetchall()
        if len(records) != metadata[0]['record_count']:
            raise ShopLedgerError('兑换历史缺失或超出边界，禁止付款')
        rows = [ShopLedger._operation(row) for row in records]
        if sum(row.state != 'completed' for row in rows) > 1:
            raise ShopLedgerError('存在多个未决兑换，禁止付款')
        ShopLedger._stored_request(db, rows)
        return rows

    @staticmethod
    def _stored_request(db, rows):
        try:
            from .shop_prepare import ShopPrepareRequest, snapshot_digest
        except ImportError:
            from shop_prepare import ShopPrepareRequest, snapshot_digest
        from dataclasses import asdict
        stored=db.execute('SELECT slot,payload FROM prepare_request').fetchall()
        if len(stored)!=1 or stored[0]['slot']!=1:
            raise ShopLedgerError('原准备请求记录缺失或重复')
        payload=stored[0]['payload']
        if payload is None:
            return None
        try:
            if type(payload) is not str or len(payload)>4096:
                raise ValueError('invalid payload')
            request=ShopPrepareRequest(**json.loads(payload)).validate()
            if payload!=json.dumps(asdict(request),ensure_ascii=False,sort_keys=True):
                raise ValueError('noncanonical request')
            identity=db.execute('SELECT value FROM identity').fetchone()['value']
            existing=next((o for o in rows if o.operation_id==request.operation_id),None)
            prefix=rows if existing is None else rows[:-1]
            if (request.ledger_id!=identity or snapshot_digest(tuple(prefix))!=request.history_sha256
                    or (existing is None and any(o.state!='completed' for o in rows))
                    or (existing is not None and (rows[-1]!=existing or
                        any(existing.plan[k]!=getattr(request,k) for k in ('month','shop','product','quantity'))))):
                raise ValueError('request history or target differs')
            if existing is not None and (preview := existing.plan.get('clover_preview')) is not None:
                if any(preview[key] != getattr(request, key) for key in
                       ('ledger_id', 'operation_id', 'history_sha256')):
                    raise ValueError('shoe quote request differs')
            return request
        except (ValueError,TypeError,KeyError) as exc:
            raise ShopLedgerError('原准备请求损坏或与账本不符') from exc

    @contextmanager
    def _transaction(self, create=False, *, before_commit=None):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        initial = create and not self.path.exists() and not self.marker.exists()
        if initial:
            try:
                with self.marker.open('x', encoding='utf8') as marker:
                    marker.write(uuid.uuid4().hex + '\n')
                    marker.flush()
                    os.fsync(marker.fileno())
            except OSError as exc:
                raise ShopLedgerError('初始化冲突，禁止重建') from exc
        elif not self.path.is_file() or not self.marker.is_file():
            raise ShopLedgerError('账本或标记缺失，禁止重建以防重复付款')
        identity = self._identity()
        db = None
        try:
            db = sqlite3.connect(self.path.resolve().as_uri() + ('?mode=rwc' if initial else '?mode=rw'),
                                 uri=True, timeout=.1, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            if initial:
                db.execute('CREATE TABLE operations(operation_id TEXT PRIMARY KEY, payload TEXT NOT NULL, state TEXT NOT NULL, receipt TEXT)')
                db.execute('CREATE TABLE identity(value TEXT NOT NULL)')
                db.execute('INSERT INTO identity VALUES(?)', (identity,))
                db.execute('CREATE TABLE history(record_count INTEGER NOT NULL)')
                db.execute('INSERT INTO history VALUES(0)')
                db.execute('CREATE TABLE prepare_request(slot INTEGER PRIMARY KEY CHECK(slot=1), payload TEXT)')
                db.execute('INSERT INTO prepare_request VALUES(1,NULL)')
                db.execute(f'PRAGMA user_version={SHOP_SCHEMA}')
            elif db.execute('PRAGMA user_version').fetchone()[0] != SHOP_SCHEMA:
                raise ShopLedgerError('账本版本不能核验完整历史，保留原记录待检查')
            identities = db.execute('SELECT value FROM identity').fetchall()
            if len(identities) != 1 or identities[0]['value'] != identity:
                raise ShopLedgerError('账本已被替换，禁止付款')
            rows = self._read(db)
            yield db, rows
            self._read(db)
            if self._identity() != identity:
                raise ShopLedgerError('账本身份标记已变化，禁止提交')
            if before_commit is not None:
                # A busy COMMIT must not wait past the checked permit's deadline.
                db.execute('PRAGMA busy_timeout=0')
                before_commit()
            db.execute('COMMIT')
        except sqlite3.Error as exc:
            raise ShopLedgerError('账本锁定、损坏或落盘失败，禁止付款') from exc
        finally:
            if db is not None:
                if db.in_transaction:
                    db.rollback()
                db.close()

    @staticmethod
    def _operation(row):
        try:
            op = ShopOperation(**dict(row))
            _text(op.operation_id)
            plan = op.plan
            if op.state not in ('prepared', 'submitting', 'completed'):
                raise ShopLedgerError('未知兑换状态')
            if op.state == 'completed':
                receipt = json.loads(op.receipt)
                ShopLedger._verify_receipt(plan, receipt)
            elif op.receipt is not None:
                raise ShopLedgerError('未完成状态不应有完成凭证')
            return op
        except (TypeError, ValueError) as exc:
            raise ShopLedgerError('兑换记录损坏') from exc

    def initialize(self):
        with self._transaction(create=True):
            pass

    def snapshot(self):
        with self._transaction() as (_, rows):
            return tuple(rows)

    def load_prepare_request(self):
        with self._transaction() as (db,rows):
            return self._stored_request(db,rows)

    def save_prepare_request(self, request, *, expected):
        try:
            from .shop_prepare import ShopPrepareRequest, snapshot_digest
        except ImportError:
            from shop_prepare import ShopPrepareRequest, snapshot_digest
        from dataclasses import asdict
        if type(request) is not ShopPrepareRequest or type(expected) is not tuple:
            raise ShopLedgerError('缺少明确原请求或准备完整快照')
        request.validate()
        with self._transaction() as (db,rows):
            if tuple(rows)!=expected or self._identity()!=request.ledger_id:
                raise ShopLedgerError('原请求落盘身份或完整快照CAS冲突')
            current=self._stored_request(db,rows)
            if current==request:
                return current
            if current is not None:
                op=next((o for o in rows if o.operation_id==current.operation_id),None)
                if op is None or op.state!='completed':
                    raise ShopLedgerError('原请求尚未核实完成，不替换商品或数量')
            if (any(o.state!='completed' or o.operation_id==request.operation_id for o in rows)
                    or snapshot_digest(tuple(rows))!=request.history_sha256):
                raise ShopLedgerError('新请求历史变化或沿用旧操作ID')
            db.execute('UPDATE prepare_request SET payload=? WHERE slot=1',
                       (json.dumps(asdict(request),ensure_ascii=False,sort_keys=True),))
            return request

    def prepare(self, operation_id, plan, *, expected=_UNSPECIFIED_SNAPSHOT, expected_identity=None,
                 write_check=None, clover_binding=None):
        _text(operation_id)
        plan = _plan(plan)
        if 'clover_preview' in plan:
            if __package__:
                from .shop_clover_plan import CloverPlanBinding
            else:
                from shop_clover_plan import CloverPlanBinding

            if type(clover_binding) is not CloverPlanBinding or not callable(write_check):
                raise ShopLedgerError('鞋计划落盘缺原父会话报价绑定')
            settings_check = write_check

            def write_check():
                settings_check()
                clover_binding.check()
        elif clover_binding is not None:
            raise ShopLedgerError('鞋报价不能写入其他商品计划')
        payload = json.dumps(plan, ensure_ascii=False, sort_keys=True)
        with self._transaction(before_commit=write_check) as (db, rows):
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='friend_purchase_intent'").fetchone():
                raise ShopLedgerError('隔离试购账本已有付款意图，禁止创建月度操作')
            if expected_identity is not None and self._identity() != expected_identity:
                raise ShopLedgerError('兑换准备账本身份CAS冲突')
            if expected is not _UNSPECIFIED_SNAPSHOT:
                if type(expected) is not tuple or tuple(rows) != expected:
                    raise ShopLedgerError('兑换准备完整快照CAS冲突')
            if clover_binding is not None:
                clover_binding.require_plan(plan, self._stored_request(db, rows),
                                            tuple(rows), operation_id, self._identity())
            existing = next((r for r in rows if r.operation_id == operation_id), None)
            if existing is not None:
                if existing.payload != payload:
                    raise ShopLedgerError('同操作标识不能改写付款计划')
                return existing
            if any(r.state != 'completed' for r in rows):
                raise ShopLedgerError('存在未决兑换，跨月也不得继续付款')
            anchor_limit = None
            for row in rows:
                previous = row.plan
                if plan['shop'] == previous['shop'] and plan['month'] < previous['month']:
                    raise ShopLedgerError('不能回退月份')
                if (previous['month'], previous['shop'], previous['product']) == (plan['month'], plan['shop'], plan['product']):
                    kind = plan.get('limit_kind', 'monthly_remaining')
                    if (any(plan[k] != previous[k] for k in ('currency', 'unit_price', 'category'))
                            or kind != previous.get('limit_kind', 'monthly_remaining')
                            or plan.get('exchange_limit') != previous.get('exchange_limit')
                            or (kind == 'per_exchange_max' and plan['monthly_limit'] != previous['monthly_limit'])):
                        raise ShopLedgerError('同月商品规则发生变化，先核实')
                    if kind == 'monthly_remaining':
                        # plan['monthly_limit'] 只有「上界」语义、不是可复核的真值：帧上没有总额度
                        # 文字时 read_monthly_total 拿同帧兑换前余量反推（见
                        # shop_live_adapters.read_monthly_total），反推值等于 remaining_before，每兑
                        # 一笔就递减一次：14 -> 13 -> … 所以这里不能要求逐次全等，只要求本次额度
                        # 不超过首次记录值（上界只能被收紧）。额度与同帧读数相等的下界性质已由
                        # shop_run.verify_monthly_limit / shop_entry.verify_modal 在写前判过，账本
                        # 这层不重复要求相等。per_exchange_max 是单次上限、不随兑换递减，仍逐次全等。
                        if anchor_limit is None:
                            anchor_limit = previous['monthly_limit']
                        if plan['monthly_limit'] > anchor_limit:
                            raise ShopLedgerError('月总额度高于首次记录上界，先核实')
                        # 防重复兑换判据（不是总额度判据，未随上界语义放宽）：余量必须真的比已记录
                        # 那一笔扣减后的上界更低，余量没下降却再兑一次仍要拦。
                        after = previous['remaining_before'] - previous['quantity']
                        if plan['remaining_before'] > after:
                            raise ShopLedgerError('剩余限额高于已记录上界，禁止重复兑换')
            if len(rows) >= MAX_RECORDS:
                raise ShopLedgerError('兑换历史已达边界，禁止追加付款')
            op = ShopOperation(operation_id, payload, 'prepared')
            if write_check is not None:
                write_check()
            db.execute('INSERT INTO operations VALUES(?,?,?,?)', (op.operation_id, op.payload, op.state, op.receipt))
            db.execute('UPDATE history SET record_count=record_count+1')
            return op

    def begin_submit(self, expected, *, write_check=None):
        return self._transition(expected, 'submitting', write_check=write_check)

    def reset_submit(self, expected, *, require_no_dispatch):
        """受控 `submitting → prepared` 复位：唯一允许回退的状态转换。

        两道 CAS：原操作必须仍逐字段等于本次读到的 `submitting` 记录（`_transition`
        里比对），且 `require_no_dispatch` 必须在同一事务内证明会话记录里**没有**
        已落盘的 `payment_dispatched`。判据方向是关键：有派发记录就说明点击可能
        已送到设备、钱可能已经出去，复位会让下一次提交再点一次，所以只能继续
        reconcile；没有派发记录才说明上次失败发生在点击之前（第二次确认 OCR 抖动、
        凭证过期、进程被杀），复位回 prepared 才安全。
        """
        if not callable(require_no_dispatch):
            raise ShopLedgerError('复位必须提供「没有已落盘派发」的证明')
        return self._transition(expected, 'prepared', confirm=require_no_dispatch)

    @staticmethod
    def _verify_receipt(plan, receipt):
        if type(receipt) is not dict or set(receipt) != {'evidence', 'balance_after', 'remaining_after'}:
            raise ShopLedgerError('完成凭证缺失或未知字段')
        _text(receipt['evidence'])
        if plan.get('limit_kind', 'monthly_remaining') == 'per_exchange_max':
            # 单次可选上限不是库存；没有实际币扣减不能完成付款。
            if (receipt['remaining_after'] is not None or type(receipt['balance_after']) is not int
                    or receipt['balance_after'] != plan['balance_before'] - plan['total_price']):
                raise ShopLedgerError('单次上限兑换须核实际币扣减，不接受伪月余量')
            return
        checked = 0
        for key, expected in (('balance_after', plan['balance_before'] - plan['total_price']),
                              ('remaining_after', plan['remaining_before'] - plan['quantity'])):
            value = receipt[key]
            if value is not None:
                if type(value) is not int or value != expected:
                    raise ShopLedgerError('付款后余额或限额变化不匹配')
                checked += 1
        if not checked:
            raise ShopLedgerError('必须核实余额或限额变化')

    def complete(self, expected, *, evidence, balance_after=None, remaining_after=None):
        receipt = {'evidence': evidence, 'balance_after': balance_after, 'remaining_after': remaining_after}
        self._verify_receipt(expected.plan, receipt)
        return self._transition(expected, 'completed', json.dumps(receipt, ensure_ascii=False, sort_keys=True))

    def _transition(self, expected, target, receipt=None, *, write_check=None, confirm=None):
        with self._transaction(before_commit=write_check) as (db, rows):
            current = next((r for r in rows if r.operation_id == expected.operation_id), None)
            required = 'prepared' if target == 'submitting' else 'submitting'
            if current != expected or expected.state != required:
                raise ShopLedgerError('兑换CAS冲突或不允许重放')
            if 'clover_preview' in current.plan:
                raise ShopLedgerError('鞋预览计划待独立付款确认与收据取证')
            if confirm is not None:
                # 必须在事务内、CAS 之后判：证明不成立就整体回滚，状态留在 submitting。
                confirm()
            result = ShopOperation(expected.operation_id, expected.payload, target, receipt)
            if write_check is not None:
                write_check()
            db.execute('UPDATE operations SET state=?,receipt=? WHERE operation_id=?', (target, receipt, expected.operation_id))
            return result
