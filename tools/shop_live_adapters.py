"""Fail-closed monthly-shop device boundary; no navigation or device imports.

Each read captures a new saved frame. Period/currency verification must be injected
or supplied as nav.verify_period / nav.verify_currency:
  verify_period(frame, observation) -> (current_month, True, aware_valid_until)
  verify_currency(frame, observation, shop, product) -> (currency, True, remaining)
valid_until MUST be bounded by the verified period expiry AND exclusive device
lease. serial_owner asserts ownership; the caller still holds DeviceLease.

verify_modal(frame, op_or_prepare_request) returns a dict containing IDENTITY,
NUMBERS, kind='confirmation', source_frame=frame, confirmed=True,
no_gem_spend=True, text=all verified popup spend text, submit_box=unique OCR block,
submit_roi=its verified ROI, button_verified=True.
verify_receipt(frame, op) returns kind='receipt', source_frame, confirmed,
no_gem_spend, text, month/shop/product/currency and balance_after and/or
remaining_after. Native receipts additionally carry their observed captured_at,
frame_sha256 and evidence. Native confirmations likewise carry captured_at and frame_sha256. The adapter
rechecks their digest before dispatch. No missing verification is promoted to True.

Instead of modal/receipt callbacks, nav.shop_dialog_layout(kind) may provide an
explicit VerifiedDialogLayout or its dictionary representation for the pure OCR
helper below. No default popup coordinates exist. read_offer requires the verified
confirmation popup already open; it does not select a product or quantity.
Ledger/CAS remains responsible for durable restart replay prevention.
For per-exchange-cap goods, explicit callbacks provide limit_kind='per_exchange_max',
exchange_limit (verified positive cap), monthly_limit=None, remaining=None.
verify_currency's third value is then the unchanged exchange cap, not monthly stock.
Receipts must carry balance_after and no remaining_after; cap is not a deduction.
The generic VerifiedDialogLayout path remains monthly-only. Period/lease verification
is still required; this module never infers a month from a device clock.

For per-month goods the confirmation popup prints ONLY the remaining count ("本月還剩 N 次");
it carries no monthly-total text at all — verified by scanning all 6079 stored artifacts
(zero hits for every MONTHLY_TOTAL_PATTERNS, and no 總共/月總額/上限 text anywhere on the
screen). The monthly TOTAL therefore cannot be read as evidence today, so
`read_monthly_total(frame, ...)` is two-stage on the SAME frame:
  1. total text: the patterns over the whole remaining line band (MONTHLY_TOTAL_ROI);
  2. otherwise infer from that frame's pre-exchange remaining count (remaining_before)
     and return it as the total's upper-bound anchor.
An inferred value is NOT evidence: the caller must still require it to equal the plan's
monthly_limit (shop_run.verify_monthly_limit does exactly that). Reading neither stage
raises ShopEntryUnavailable (missing 'monthly_total') with both stages' raw OCR text; no
default total is ever returned. MONTHLY_TOTAL_ROI is an ESTIMATE (union of the two
remaining ROIs), not an independently evidenced total ROI: when a real frame shows a
total, tighten it per that frame and drop the inference branch.
"""
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import re
import threading
import unicodedata
import uuid

try:
    from .monthly_shop import ExchangeObservation, plan_exchange
    from .monthly_shop_ocr import _text, _valid_box, _valid_score, read_limit, read_number
    from .shop_submit import ExchangeConfirmation, ExchangeReceipt, ShopSubmitError
    from .shop_ledger import ShopOperation
    from .shop_prepare import ShopPrepareRequest, snapshot_digest
    from .trainer_shop_period import trainer_confirmation_deadline
    from .nav_lib import TapResultUnknown
except ImportError:
    from monthly_shop import ExchangeObservation, plan_exchange
    from monthly_shop_ocr import _text, _valid_box, _valid_score, read_limit, read_number
    from shop_submit import ExchangeConfirmation, ExchangeReceipt, ShopSubmitError
    from shop_ledger import ShopOperation
    from shop_prepare import ShopPrepareRequest, snapshot_digest
    from trainer_shop_period import trainer_confirmation_deadline
    from nav_lib import TapResultUnknown

IDENTITY = ('month', 'shop', 'product', 'category', 'currency')
NUMBERS = ('quantity', 'unit_price', 'total_price', 'balance', 'monthly_limit', 'remaining')
FORBIDDEN = ('寶石', '宝石', '有償', '有偿', '蘿蔔', '萝卜', '鑽石', '钻石',
             'ジュエル', 'jewel', 'gem', '有料')


def _no_gems(value):
    if type(value) is not str or not value.strip():
        raise ShopSubmitError('消费文字缺失，不能核实无宝石消费')
    normalized = ''.join(unicodedata.normalize('NFKC', value).split()).casefold()
    # 胡蘿蔔果凍是恢复道具商品名；只排除完整名称中的蘿蔔别名。
    # 同一文本的其他蘿蔔/宝石/付费字样仍逐字阻断，不授予使用道具的权限。
    gem_text = normalized.replace('胡蘿蔔果凍', '').replace('胡萝卜果冻', '')
    if any(word.casefold() in gem_text for word in FORBIDDEN):
        raise ShopSubmitError('禁止宝石/付费消费')


@dataclass(frozen=True)
class VerifiedDialogLayout:
    """Explicit integration configuration checked against a reference screenshot.

    rois: heading, IDENTITY, NUMBERS, plus submit for confirmation.
    labels: each nonnumeric field -> (exact OCR label, canonical stable value).
    heading's canonical value is kind. full_roi covers ALL popup spend text.
    For receipts, balance/remaining mean the observed post-payment values.
    verified must be literally True; evidence identifies the reference screenshot.
    """
    kind: str
    full_roi: tuple
    rois: dict
    labels: dict
    evidence: str
    verified: bool = False


def _roi(value):
    return (type(value) in (tuple, list) and len(value) == 4
            and all(type(n) is int and n >= 0 for n in value)
            and value[2] > 0 and value[3] > 0)


def read_shop_modal_from_layout(frame, *, ocr_saved_frame, layout):
    """Read only the supplied verified ROI dictionary; never invent coordinates.

    layout accepts the exact VerifiedDialogLayout fields as a dictionary (or the
    dataclass itself). All OCR, including the whole popup, must be reliable and
    bounded. A confirmation button must be unique inside its explicit ROI.
    """
    try:
        if type(layout) is dict:
            layout = VerifiedDialogLayout(**deepcopy(layout))
        else:
            layout = deepcopy(layout)
        if (type(layout) is not VerifiedDialogLayout or layout.verified is not True
                or layout.kind not in ('confirmation', 'receipt')
                or type(layout.evidence) is not str or not layout.evidence.strip()
                or not _roi(layout.full_roi) or not callable(ocr_saved_frame)):
            raise ShopSubmitError('弹窗ROI尚未实机核实')
        fields = {'heading', *IDENTITY, *NUMBERS}
        if layout.kind == 'confirmation':
            fields.add('submit')
        if (type(layout.rois) is not dict or type(layout.labels) is not dict
                or set(layout.rois) != fields or set(layout.labels) != fields - set(NUMBERS)):
            raise ShopSubmitError('弹窗字段未全部核实')
        for roi in layout.rois.values():
            if not _roi(roi) or not _valid_box({'box': roi}, layout.full_roi):
                raise ShopSubmitError('弹窗字段ROI越界')
        whole = ocr_saved_frame(frame, layout.full_roi, scale=3)
        if type(whole) not in (list, tuple) or not whole:
            raise ShopSubmitError('未知或空白弹窗')
        texts = []
        for b in whole:
            if type(b) is not dict or type(b.get('text')) is not str:
                raise ShopSubmitError('弹窗OCR结构非法')
            if b['text'].strip():
                _no_gems(b['text'])  # Even low-confidence gem words block input.
                if not _valid_score(b) or not _valid_box(b, layout.full_roi):
                    raise ShopSubmitError('弹窗全文OCR未核实')
                texts.append(b['text'])
        if not texts:
            raise ShopSubmitError('弹窗消费文字为空')
        result = {}
        for field, roi in layout.rois.items():
            raw = ocr_saved_frame(frame, roi, scale=3)
            if type(raw) not in (list, tuple):
                raise ShopSubmitError('弹窗字段OCR非法')
            for b in raw:
                if type(b) is not dict or type(b.get('text')) is not str:
                    raise ShopSubmitError('弹窗字段OCR非法')
                if b['text'].strip():
                    _no_gems(b['text'])
            blocks = [b for b in raw if b['text'].strip()]
            if (len(blocks) != 1 or not _valid_score(blocks[0])
                    or not _valid_box(blocks[0], roi)):
                raise ShopSubmitError('弹窗字段OCR不唯一或不可靠')
            if field in NUMBERS:
                result[field] = read_number(blocks)
            else:
                label, value = layout.labels[field]
                if (type(label) is not str or not label.strip()
                        or type(value) is not str or not value.strip()):
                    raise ShopSubmitError('弹窗标签映射非法')
                if _text(blocks[0]['text']) != _text(label):
                    raise ShopSubmitError('未知弹窗或字段发生变化')
                result[field] = value
                if field == 'submit':
                    result['submit_box'] = deepcopy(blocks[0])
        if result.pop('heading') != layout.kind:
            raise ShopSubmitError('弹窗类型不符')
        result.pop('submit', None)
        result.update(kind=layout.kind, source_frame=frame, confirmed=True,
                      no_gem_spend=True, text=' '.join(texts))
        if layout.kind == 'confirmation':
            result.update(submit_roi=tuple(layout.rois['submit']), button_verified=True)
        else:
            result['balance_after'] = result.pop('balance')
            result['remaining_after'] = result.pop('remaining')
        return result
    except ShopSubmitError:
        raise
    except Exception as exc:
        raise ShopSubmitError('弹窗OCR协议或字段不完整') from exc


# Retain the original helper name for integrations using the evidenced layout.
read_dialog_ocr = read_shop_modal_from_layout


# 「月总额度」ROI：**不是独立取证的总额度框，是估计框**。已核实：确认弹窗的限额行
# 只有余量（trainer「兌換次數 本月還剩10次 ▶ 本月還剩9次」，friend「每次兌換最多
# 9,999個」），整行没有任何总额度文字。这里取余量整行的并集
# remaining_before(249,785,158,41) ▶ remaining_after(455,785,145,41) = (249,785)-(604,826)，
# 好让真总额度文字一出现就落在这框里；真实总额度帧到手后按帧收紧并删掉反推分支。
MONTHLY_TOTAL_ROI = (249, 785, 355, 41)
# 反推用框：兑换前余量。坐标与 shop_native_receipt._CONFIRMATION['remaining_before']
# 相同；那边不能在此导入（shop_native_receipt 在模块级反过来取本文件的 _no_gems）。
MONTHLY_REMAINING_BEFORE_ROI = (249, 785, 158, 41)
# 只认带总额度语义的文字；「本月還剩 N 次」是余量，不能当总额度。数字形态与
# monthly_shop_ocr.read_number 一致（含千分位）。
_N = r"([0-9]+(?:,[0-9]{3})*)"
MONTHLY_TOTAL_PATTERNS = (r"本月總共%s次" % _N, r"本月共%s次" % _N,
                          r"每月總共%s次" % _N, r"總共%s次" % _N)


def _bounded_texts(frame, ocr_saved_frame, roi, scale):
    """读一个已取证子框，返回 (非空块, 规范化文本)。

    外部边界：OCR 结构非法、块坐标越出本框都硬失败（越界块说明读到的不是本框文字，
    不能当本框读数）；空白块只跳过。
    """
    raw = ocr_saved_frame(frame, roi, scale=scale)
    if type(raw) not in (list, tuple):
        raise ShopSubmitError('框 %r 的OCR结构非法：%s' % (roi, type(raw).__name__))
    blocks, texts = [], []
    for block in raw:
        if type(block) is not dict or type(block.get('text')) is not str:
            raise ShopSubmitError('框 %r 的OCR块结构非法：%r' % (roi, block))
        if not block['text'].strip():
            continue
        if not _valid_box(block, roi):
            raise ShopSubmitError('框 %r 的OCR块越界：%r' % (roi, block.get('box')))
        blocks.append(block)
        texts.append(_text(block['text']))
    return blocks, texts


def read_monthly_total(frame, *, ocr_saved_frame, shop, product,
                       roi=MONTHLY_TOTAL_ROI, remaining_roi=MONTHLY_REMAINING_BEFORE_ROI):
    """从同一现场帧读月总额度；两级，读不到两级都抛 ShopEntryUnavailable，无默认值。

    一级：在 roi（余量整行带，估计框）里找总额度文字 MONTHLY_TOTAL_PATTERNS。
    二级：确认弹窗没有总额度文字（已用产物核实），改读 remaining_roi 的兑换前余量
    「本月還剩 N 次」，把该余量当总额度**返回**。这一步是**反推、不是取证**：真实
    总额度 = 本月已消耗 + 余量 ≥ 余量，反推值只会偏小，只有「本月尚未消耗」时才等于
    总额度；所以调用方拿到返回值后仍必须让它与 plan["monthly_limit"] 相等才放行
    （shop_run.verify_monthly_limit 已在做该比较），不许把反推值当独立证据。
    二级只认 monthly_remaining：per_exchange_max 是单次上限、remaining_unspecified
    不限期，都不能当本月总额度，落到统一拒绝。
    """
    if not _roi(roi):
        raise ShopSubmitError('月总额度ROI非法：%r' % (roi,))
    if not _roi(remaining_roi):
        raise ShopSubmitError('月总额度反推ROI非法：%r' % (remaining_roi,))
    if not callable(ocr_saved_frame):
        raise ShopSubmitError('缺少月总额度ROI的只读OCR')
    _, texts = _bounded_texts(frame, ocr_saved_frame, roi, 3)
    for text in texts:
        for pattern in MONTHLY_TOTAL_PATTERNS:
            match = re.search(pattern, text)
            if match:
                return int(match.group(1).replace(',', ''))
    # 只把 OCR 的「未适配文字」折成读不到；结构与越界问题上面已硬失败。
    blocks, remaining_texts = _bounded_texts(frame, ocr_saved_frame, remaining_roi, 4)
    try:
        kind, remaining = read_limit(blocks)
    except ValueError:
        kind = remaining = None
    if kind == 'monthly_remaining':
        # 反推值不是证据：仍要由调用方与 plan["monthly_limit"] 相等才放行。
        return remaining
    try:
        from .shop_entry_callbacks import ShopEntryUnavailable
    except ImportError:
        from shop_entry_callbacks import ShopEntryUnavailable
    raise ShopEntryUnavailable(shop, product, ('monthly_total',),
                               'ROI %r 未读到月总额度文字，余量框 %r 又反推不出兑换前余量：%s，'
                               'OCR 原文：%s；余量原文：%s'
                               % (roi, remaining_roi,
                                  '读到的限额类型是 %s' % kind if kind is not None
                                  else '文字未通过限额格式与置信度校验',
                                  ' | '.join(texts) if texts else '<空>',
                                  ' | '.join(remaining_texts) if remaining_texts else '<空>'))


def validate_navigation_observation(observation, confirmation):
    """Cross-check exact catalog numbers without upgrading its False flags."""
    try:
        o = confirmation.observation
        if type(observation) is not dict or type(observation['tickets']) is not list:
            raise ShopSubmitError('目录结构非法')
        hits = [t for t in observation['tickets'] if t['product'] == o.product]
        if (observation['route'] != o.shop or type(observation['balance']) is not int
                or observation['balance'] != o.balance or len(hits) != 1
                or type(hits[0]['unit_price']) is not int or hits[0]['unit_price'] != o.unit_price
                or hits[0]['limit_kind'] != o.limit_kind
                or type(hits[0]['limit_value']) is not int
                or hits[0]['limit_value'] != (o.exchange_limit if o.limit_kind == 'per_exchange_max' else o.remaining)):
            raise ShopSubmitError('目录route/balance/tickets与现场确认不符')
        return confirmation
    except ShopSubmitError:
        raise
    except Exception as exc:
        raise ShopSubmitError('导航目录未核实') from exc


class ShopLiveAdapter:
    def __init__(self, nav, directory, *, guard=None, serial_owner=True, clock=None,
                 verify_period=None, verify_currency=None, verify_modal=None,
                 verify_receipt=None, clover_parent=None):
        self.nav, self.directory = nav, Path(directory)
        self._clover_parent = clover_parent
        if guard is not None and not callable(guard):
            raise ShopSubmitError('门禁必须可调用')
        self.guard = guard if guard is not None else getattr(nav, 'guard', None)
        self.serial_owner = serial_owner
        self.clock = clock if clock is not None else lambda: datetime.now(timezone.utc)
        for name, callback in (('verify_period', verify_period), ('verify_currency', verify_currency),
                               ('verify_modal', verify_modal), ('verify_receipt', verify_receipt)):
            setattr(self, name, callback if callback is not None else getattr(nav, name, None))
        self._proofs, self._attempted = {}, set()
        self._lock = threading.RLock()

    def _now(self):
        return self._aware(self.clock())

    @staticmethod
    def _aware(value):
        if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
            raise ShopSubmitError('证据时间必须包含时区')
        return value

    def _guard(self):
        owner = self.serial_owner() if callable(self.serial_owner) else self.serial_owner
        if owner is not True:
            raise ShopSubmitError('设备串行归属未核实')
        if self.guard is not None:
            if not callable(self.guard):
                raise ShopSubmitError('实时门禁不可调用')
            result = self.guard()
            # require_paused_idle-style guards return None after successful checks.
            if result is not None and result is not True:
                raise ShopSubmitError('设备门禁拒绝')

    def _require_sources(self, kind='confirmation'):
        if not callable(self.verify_period) or not callable(self.verify_currency):
            raise ShopSubmitError('缺少实机周期、货币或月限额核实回调')
        # 原付款核账不能因缺少付款按钮布局而被迫重走确认页；首次付款仍要求两端齐备。
        sources = (('receipt', self.verify_receipt),) if kind == 'receipt' else (
            ('confirmation', self.verify_modal), ('receipt', self.verify_receipt))
        for kind, callback in sources:
            if callable(callback):
                continue
            if (not callable(getattr(self.nav, 'shop_dialog_layout', None))
                    or not callable(getattr(self.nav, 'ocr_saved_frame', None))):
                raise ShopSubmitError('缺少已取证的确认/结果弹窗核实回调或布局')
            layout = deepcopy(self.nav.shop_dialog_layout(kind))
            if type(layout) is dict:
                layout = VerifiedDialogLayout(**layout)
            if (type(layout) is not VerifiedDialogLayout or layout.kind != kind
                    or layout.verified is not True or not _roi(layout.full_roi)
                    or type(layout.evidence) is not str or not layout.evidence.strip()):
                raise ShopSubmitError('确认及结果弹窗布局必须均已实机取证')
            fields = {'heading', *IDENTITY, *NUMBERS}
            if kind == 'confirmation':
                fields.add('submit')
            if (type(layout.rois) is not dict or set(layout.rois) != fields
                    or type(layout.labels) is not dict
                    or set(layout.labels) != fields - set(NUMBERS)
                    or any(not _roi(roi) or not _valid_box({'box': roi}, layout.full_roi)
                           for roi in layout.rois.values())):
                raise ShopSubmitError('确认或结果弹窗布局字段缺失或越界')

    def _read(self, kind, target):
        self._require_sources(kind)
        self._guard()
        started = self._now()
        self.directory.mkdir(parents=True, exist_ok=True)
        frame = str(self.directory / (uuid.uuid4().hex + '.png'))
        if self.nav.shot(frame) is not True:
            raise ShopSubmitError('商店新帧截图失败')
        shot_finished = self._now() if kind == 'confirmation' else None
        callback = self.verify_modal if kind == 'confirmation' else self.verify_receipt
        if callable(callback):
            data = callback(frame, target)
        else:
            data = read_shop_modal_from_layout(
                frame, ocr_saved_frame=self.nav.ocr_saved_frame,
                layout=self.nav.shop_dialog_layout(kind))
        if (type(data) is not dict or data.get('kind') != kind
                or data.get('source_frame') != frame or data.get('confirmed') is not True
                or data.get('no_gem_spend') is not True):
            raise ShopSubmitError('缺少本次新帧的弹窗或无宝石消费证明')
        data = deepcopy(data)
        if 'captured_at' in data or (kind == 'confirmation' and 'frame_sha256' in data):
            captured = self._aware(data.get('captured_at'))
            window_end = shot_finished if kind == 'confirmation' else self._now()
            if not started <= captured <= window_end:
                raise ShopSubmitError('商店截图不在本次现场读取窗口')
            if kind == 'confirmation':
                self._confirm_frame_digest(frame, data.get('frame_sha256'))
        _no_gems(data.get('text'))
        # Scan all supplied textual identity/evidence fields as well.
        for key in (*IDENTITY, 'evidence'):
            if key in data:
                _no_gems(data[key])
        month, period_current, expiry = self.verify_period(frame, deepcopy(data))
        if (period_current is not True or type(month) is not str
                or re.fullmatch(r'[0-9]{4}-(0[1-9]|1[0-2])', month) is None
                or month != data.get('month')):
            raise ShopSubmitError('实际商店周期未核实')
        until = min(self._aware(expiry), started + timedelta(seconds=30))
        limit_kind = data.get('limit_kind', 'monthly_remaining')
        if kind == 'confirmation' and data['shop'] == 'trainer' and limit_kind == 'monthly_remaining':
            period_end = trainer_confirmation_deadline(month, data.get('captured_at', started))
            until = min(until, period_end)
        currency, limit_verified, remaining = self.verify_currency(
            frame, deepcopy(data), data['shop'], data['product'])
        if (currency != data['shop'] + '_token' or currency != data.get('currency')
                or limit_verified is not True or type(remaining) is not int or remaining < 0):
            raise ShopSubmitError('专用币或限额未核实')
        if limit_kind == 'per_exchange_max':
            cap = data.get('exchange_limit')
            if (type(cap) is not int or cap <= 0 or remaining != cap
                    or data.get('monthly_limit') is not None or data.get('remaining') is not None
                    or data.get('remaining_after') is not None):
                raise ShopSubmitError('单次上限未核实或混入月额度/余量')
            data['_verified_exchange_limit'] = cap
        elif limit_kind == 'monthly_remaining':
            observed_remaining = data.get('remaining' if kind == 'confirmation' else 'remaining_after')
            if (data.get('exchange_limit') is not None
                    or (observed_remaining is not None
                        and (type(observed_remaining) is not int or remaining != observed_remaining))):
                raise ShopSubmitError('月余量未核实或混入单次上限')
            data['_verified_remaining'] = remaining
        else:
            raise ShopSubmitError('未知商店限额类型')
        self._guard()
        if not started <= self._now() < until:
            raise ShopSubmitError('商店周期、串行租约过期或现场读取超时')
        return data, frame, started, until

    @staticmethod
    def _confirm_frame_digest(frame, expected):
        if type(expected) is not str or sha256(Path(frame).read_bytes()).hexdigest() != expected:
            raise ShopSubmitError('最终确认截图摘要已变化或缺失')

    @staticmethod
    def _observation(data, frame):
        obs = ExchangeObservation(*(data[k] for k in IDENTITY),
                                  data['unit_price'], data['balance'], data['monthly_limit'],
                                  data['remaining'], True, frame,
                                  data.get('limit_kind', 'monthly_remaining'), data.get('exchange_limit'))
        quantity = data['quantity']
        settings = {'monthly_shop': {'enabled': True, 'shops': {
            obs.shop: {'enabled': True, 'items': [obs.product],
                       'quantities': {obs.product: quantity}}}}}
        plan = plan_exchange(settings, obs, quantity)
        if plan is None or type(data['total_price']) is not int or plan['total_price'] != data['total_price']:
            raise ShopSubmitError('余额、剩余次数或总价未通过核验')
        return obs, plan

    def _confirmation(self, target, source):
        self._proofs.clear()  # A newer read invalidates old coordinates/proofs.
        data, frame, now, until = self._read('confirmation', source)
        obs, plan = self._observation(data, frame)
        if any(plan[k] != target[k] for k in target if k != 'evidence'):
            raise ShopSubmitError('现场商品、单价、总价或余量与原请求/计划不符')
        button, roi = data.get('submit_box'), data.get('submit_roi')
        if (data.get('button_verified') is not True or type(button) is not dict
                or not _roi(roi) or not _valid_score(button) or not _valid_box(button, roi)):
            raise ShopSubmitError('确认按钮未唯一核实或坐标越界')
        _no_gems(button.get('text'))
        observed_at = data.get('captured_at', now)
        digest = data.get('frame_sha256')
        if digest is not None:
            self._confirm_frame_digest(frame, digest)
        proof = ExchangeConfirmation(obs, data['quantity'], data['total_price'], True, True,
                                     obs.month, observed_at, until)
        if not observed_at <= self._now() < until:
            raise ShopSubmitError('现场证据读取超时')
        self._proofs[id(proof)] = (proof, deepcopy(proof), deepcopy(button), digest)
        return proof

    def read_offer(self, request, expected):
        try:
            with self._lock:
                self._proofs.clear()
                if type(request) is not ShopPrepareRequest or type(expected) is not tuple:
                    raise ShopSubmitError('缺少原准备请求或完整快照')
                request.validate()
                if (any(type(o) is not ShopOperation or o.state != 'completed' for o in expected)
                        or snapshot_digest(expected) != request.history_sha256
                        or any(o.operation_id == request.operation_id for o in expected)):
                    raise ShopSubmitError('原准备快照或历史不符')
                if (request.shop, request.product) == ('clover', 'shoes_sprint'):
                    if __package__:
                        from .shop_clover_preview_offer import read_parent_offer
                    else:
                        from shop_clover_preview_offer import read_parent_offer
                    return read_parent_offer(self._clover_parent, self.nav, request, expected)
                return self._confirmation({k: getattr(request, k) for k in
                                           ('month', 'shop', 'product', 'quantity')}, request)
        except ShopSubmitError:
            raise
        except Exception as exc:
            raise ShopSubmitError('商品读取协议未核实') from exc

    def read_confirmation(self, op):
        try:
            with self._lock:
                self._proofs.clear()
                if type(op) is not ShopOperation or op.state not in ('prepared', 'submitting'):
                    raise ShopSubmitError('原操作状态不允许确认')
                plan = op.plan
                if 'clover_preview' in plan:
                    raise ShopSubmitError('鞋预览计划待独立付款确认与收据取证')
                proof = self._confirmation(plan, op)
                self._proofs[id(proof)] += (op.operation_id, op.payload)
                return proof
        except ShopSubmitError:
            raise
        except Exception as exc:
            raise ShopSubmitError('确认读取协议未核实') from exc

    def click_once(self, op, proof):
        with self._lock:
            try:
                self._guard()
                if (type(proof) is not ExchangeConfirmation
                        or not proof.observed_at <= self._now() < self._aware(proof.valid_until)):
                    raise ShopSubmitError('确认凭证已过期')
                stored = self._proofs.get(id(proof))
                if (type(op) is not ShopOperation or op.state != 'submitting'
                        or not stored or len(stored) != 6 or stored[0] is not proof
                        or stored[1] != proof or stored[4:] != (op.operation_id, op.payload)
                        or op.operation_id in self._attempted):
                    raise ShopSubmitError('未签发的确认、篡改操作或重复派发')
                op.plan
                if not callable(getattr(self.nav, 'tap_box', None)):
                    raise ShopSubmitError('缺少单次按钮派发器')
                # Check again immediately before dispatch; guard may have taken time.
                self._guard()
                if stored[3] is not None:
                    self._confirm_frame_digest(proof.observation.evidence, stored[3])
                button = deepcopy(stored[2])
                if not proof.observed_at <= self._now() < proof.valid_until:
                    raise ShopSubmitError('实际派发前确认凭证已过期')
                self._attempted.add(op.operation_id)  # Latch BEFORE uncertain dispatch.
                del self._proofs[id(proof)]
                self.nav.tap_box(button, '月度商店单次兑换', wait=0)
            except ShopSubmitError:
                raise
            except TapResultUnknown as exc:
                # 输入可能已送达；与其它异常保持相同未决语义，已锁存意图不能重发。
                raise ShopSubmitError('兑换输入结果未确认，保留原付款未决') from exc
            except Exception as exc:
                raise ShopSubmitError('单次兑换结果未知，禁止重放') from exc

    def read_receipt(self, op):
        try:
            with self._lock:
                self._proofs.clear()
                if type(op) is not ShopOperation or op.state != 'submitting':
                    raise ShopSubmitError('只有未决原操作可以核对')
                data, frame, now, until = self._read('receipt', op)
                plan = op.plan
                if any(data[k] != plan[k] for k in ('month', 'shop', 'product', 'currency')):
                    raise ShopSubmitError('结果凭证身份与原计划不符')
                for key in ('category', 'quantity', 'unit_price', 'total_price', 'monthly_limit'):
                    if key in data and (type(data[key]) is not type(plan[key]) or data[key] != plan[key]):
                        raise ShopSubmitError('结果弹窗消费与原计划不符')
                balance, remaining = data.get('balance_after'), data.get('remaining_after')
                limit_kind = plan.get('limit_kind', 'monthly_remaining')
                if data.get('limit_kind', 'monthly_remaining') != limit_kind:
                    raise ShopSubmitError('结果限额类型与原计划不符')
                if limit_kind == 'per_exchange_max':
                    if (data['_verified_exchange_limit'] != plan['exchange_limit']
                            or remaining is not None or type(balance) is not int
                            or balance != plan['balance_before'] - plan['total_price']):
                        raise ShopSubmitError('单次上限结果须有实际币扣减且上限保持原值')
                else:
                    if balance is None and remaining is None:
                        raise ShopSubmitError('结果凭证缺少资源扣减')
                    for value, expected in ((balance, plan['balance_before'] - plan['total_price']),
                                            (remaining, plan['remaining_before'] - plan['quantity'])):
                        if value is not None and (type(value) is not int or value < 0 or value != expected):
                            raise ShopSubmitError('兑换结果余额或限额扣减不符')
                    if data['_verified_remaining'] != plan['remaining_before'] - plan['quantity']:
                        raise ShopSubmitError('结果核实回调余量与原计划不符')
                observed_at = data.get('captured_at', now)
                evidence = frame
                if 'captured_at' in data:
                    if sha256(Path(frame).read_bytes()).hexdigest() != data.get('frame_sha256'):
                        raise ShopSubmitError('本次收据图在核对期间变化')
                    evidence = data['evidence']
                if not observed_at <= self._now() < until:
                    raise ShopSubmitError('结果读取超时')
                return ExchangeReceipt(data['month'], data['shop'], data['product'], data['currency'],
                                       evidence, balance, remaining, True, True, observed_at)
        except ShopSubmitError:
            raise
        except Exception as exc:
            raise ShopSubmitError('结果弹窗未核实，保留未决') from exc
