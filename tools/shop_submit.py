"""月度商店提交/核对边界；无设备导入，无付款适配器。

适配器须提供当前实际周期、专用币映射和串行设备归属的已核实证据。
动作只允许在持久化CAS成功后调用一次。异常、断线、动作返回均保持未决。
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

try:
    from .monthly_shop import ExchangeObservation, plan_exchange
    from .shop_ledger import ShopLedger, ShopOperation
    from .trainer_shop_period import trainer_confirmation_deadline
except ImportError:
    from monthly_shop import ExchangeObservation, plan_exchange
    from shop_ledger import ShopLedger, ShopOperation
    from trainer_shop_period import trainer_confirmation_deadline


class ShopSubmitError(ValueError):
    pass


@dataclass(frozen=True)
class ExchangeConfirmation:
    # read_confirmation must acquire a new frame during this call, not return cache.
    # valid_until must be bounded by the verified period expiry and serial lease;
    # an unknown expiry/lease means period_current/serial_owner_confirmed=False.
    observation: ExchangeObservation
    quantity: int
    total_price: int
    period_current: bool
    serial_owner_confirmed: bool
    current_month: str
    observed_at: datetime
    valid_until: datetime


@dataclass(frozen=True)
class ExchangeReceipt:
    month: str
    shop: str
    product: str
    currency: str
    evidence: str
    balance_after: int | None
    remaining_after: int | None
    confirmed: bool
    serial_owner_confirmed: bool
    observed_at: datetime


class ShopSubmitter:
    def __init__(self, ledger: ShopLedger, *, read_settings, clock=None):
        if not callable(read_settings):
            raise ShopSubmitError('缺少实时设置读取器')
        self.ledger = ledger
        self.read_settings = read_settings
        self.clock = clock if clock is not None else lambda: datetime.now(timezone.utc)

    @staticmethod
    def _aware(value):
        if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
            raise ShopSubmitError('证据时间必须包含明确时区')
        return value

    def _now(self):
        return self._aware(self.clock())

    def _fresh(self, observed_at, read_started, valid_until=None):
        observed_at = self._aware(observed_at)
        now = self._now()
        if not read_started <= observed_at <= now <= read_started + timedelta(seconds=30):
            raise ShopSubmitError('现场证据陈旧、来自未来或读取超时')
        if valid_until is not None:
            valid_until = self._aware(valid_until)
            if not observed_at <= now < valid_until <= observed_at + timedelta(seconds=30):
                raise ShopSubmitError('确认页证据已失效或有效期过长')

    def _fresh_confirmation(self, proof, read_started):
        expires = self._aware(proof.valid_until)
        observation = proof.observation
        if observation.shop == 'trainer' and observation.limit_kind == 'monthly_remaining':
            period_end = trainer_confirmation_deadline(observation.month, proof.observed_at)
            if expires > period_end:
                raise ShopSubmitError('训练员确认有效期跨越重置时间')
        self._fresh(proof.observed_at, read_started, expires)

    def _confirmation_write_check(self, proof, read_started):
        observation = proof.observation
        if observation.shop == 'trainer' and observation.limit_kind == 'monthly_remaining':
            return lambda: self._fresh_confirmation(proof, read_started)
        return None

    def _require_stored(self, expected, state):
        if type(expected) is not ShopOperation or expected.state != state:
            raise ShopSubmitError('操作状态不允许提交或重放')
        # Canonical validation is also performed by the ledger decoder.
        if 'clover_preview' in expected.plan:
            raise ShopSubmitError('鞋预览计划待独立付款确认与收据取证')
        rows = self.ledger.snapshot()
        current = next((row for row in rows if row.operation_id == expected.operation_id), None)
        if current != expected:
            raise ShopSubmitError('账本与预期操作不一致，禁止动作')

    def _verify_confirmation(self, expected, read_confirmation):
        read_started = self._now()
        observed = read_confirmation(expected)
        if (type(observed) is not ExchangeConfirmation
                or observed.period_current is not True
                or observed.serial_owner_confirmed is not True
                or type(observed.quantity) is not int
                or type(observed.total_price) is not int):
            raise ShopSubmitError('确认页、当前周期或串行设备归属未核实')
        self._fresh_confirmation(observed, read_started)
        if observed.current_month != expected.plan['month']:
            raise ShopSubmitError('当前现场周期与原计划不符')
        settings = self.read_settings()
        if type(settings) is not dict or 'monthly_shop' not in settings:
            raise ShopSubmitError('商店实时设置缺失')
        actual = plan_exchange({'monthly_shop': settings['monthly_shop']},
                               observed.observation, observed.quantity)
        planned = expected.plan
        # Fresh evidence is expected to differ; all resource/identity fields must match.
        if actual is None or any(actual[key] != value for key, value in planned.items()
                                 if key != 'evidence'):
            raise ShopSubmitError('现场商品、数量、币种、价格、余额或限额与计划不符')
        if observed.total_price != planned['total_price']:
            raise ShopSubmitError('确认页总价与计划不符')
        self._fresh_confirmation(observed, read_started)
        return observed, read_started

    def submit_once(self, expected, *, read_confirmation, click_once):
        """只读回调须核实当月周期及设备串行归属；返回值不能替代付款后凭证。

        首次核验失败保留prepared；CAS后任何失败保留submitting，重启不重放。
        click_once(pending, confirmation)必须持有设备串行锁，在实际派发前再次
        检查confirmation.valid_until，且内部不得重试。
        不初始化账本、不创建操作、不自动修改白名单、不尝试完成归档。
        """
        if not callable(read_confirmation) or not callable(click_once):
            raise ShopSubmitError('缺少确认页读取或单次动作适配器')
        try:
            self._require_stored(expected, 'prepared')
            observed, read_started = self._verify_confirmation(expected, read_confirmation)
            write_check = self._confirmation_write_check(observed, read_started)
            pending = self.ledger.begin_submit(expected, write_check=write_check)
            self._require_stored(pending, 'submitting')
        except Exception as exc:
            raise ShopSubmitError('提交门槛或持久化未通过；禁止付款，先核对账本') from exc
        try:
            observed, read_started = self._verify_confirmation(pending, read_confirmation)
            self._require_stored(pending, 'submitting')
            self._fresh_confirmation(observed, read_started)
            click_once(pending, observed)
        except Exception as exc:
            raise ShopSubmitError('提交结果未知，保留付款未决，禁止自动重试') from exc
        return pending

    def reconcile(self, expected, *, read_receipt):
        """仅核对已有未决付款；只读回调不得点击或重新付款。"""
        if not callable(read_receipt):
            raise ShopSubmitError('缺少付款后只读核对适配器')
        try:
            self._require_stored(expected, 'submitting')
            read_started = self._now()
            receipt = read_receipt(expected)
            if (type(receipt) is not ExchangeReceipt or receipt.confirmed is not True
                    or receipt.serial_owner_confirmed is not True):
                raise ShopSubmitError('付款后页面或串行归属未核实')
            self._fresh(receipt.observed_at, read_started)
            plan = expected.plan
            if any(getattr(receipt, key) != plan[key]
                   for key in ('month', 'shop', 'product', 'currency')):
                raise ShopSubmitError('付款后凭证对应的周期或商品不一致')
            self._fresh(receipt.observed_at, read_started)
            return self.ledger.complete(expected, evidence=receipt.evidence,
                                        balance_after=receipt.balance_after,
                                        remaining_after=receipt.remaining_after)
        except Exception as exc:
            raise ShopSubmitError('付款结果无法安全核对，保留未决，禁止重付') from exc
