"""Persist and recheck the one original preview; keep payment confirmation independent."""
from dataclasses import asdict
from datetime import datetime, timedelta
import json
import re


def encode_quote(quote):
    fields = asdict(quote)
    for key in ("observed_at", "valid_until"):
        fields[key] = fields[key].isoformat()
    return json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def validate_preview(preview, observation, quantity):
    """Canonical plan validation also runs when decoding the original SQLite row."""
    if __package__:
        from .shop_clover_preview_offer import CloverPreviewOffer
    else:
        from shop_clover_preview_offer import CloverPreviewOffer
    if __package__:
        from .shop_ledger import _text
    else:
        from shop_ledger import _text

    if type(preview) is not dict or preview.get("can_submit") is not False:
        raise ValueError("缺少仅供计划的原鞋预览报价")
    fields = {key: value for key, value in preview.items() if key != "can_submit"}
    observed, expires = (datetime.fromisoformat(fields.pop(key))
                         for key in ("observed_at", "valid_until"))
    quote = CloverPreviewOffer(**fields, observed_at=observed, valid_until=expires)
    if json.loads(encode_quote(quote)) != preview:
        raise ValueError("鞋预览计划证据格式不符")
    if (observed.utcoffset() is None or expires.utcoffset() is None
            or not observed < expires <= observed + timedelta(seconds=30)):
        raise ValueError("鞋预览报价有效期非法")
    for key, length in (("ledger_id", 32), ("history_sha256", 64),
                        ("catalog_sha256", 64), ("frame_sha256", 64)):
        value = getattr(quote, key)
        if type(value) is not str or re.fullmatch(f"[0-9a-f]{{{length}}}", value) is None:
            raise ValueError("鞋预览报价身份或摘要非法")
    for key in ("parent_session", "field_session", "operation_id", "source_frame"):
        _text(getattr(quote, key))
    for key in ("quantity", "quantity_per_unit", "unit_price", "total_price", "held_before",
                "held_after", "balance_before", "balance_after", "exchange_limit"):
        value = getattr(quote, key)
        if type(value) is not int or value < 0:
            raise ValueError("鞋预览报价数字非法")
    if (quantity != 1 or quote.quantity != quantity or quote.quantity_per_unit <= 0
            or quote.held_after - quote.held_before != quote.quantity_per_unit
            or quote.total_price != quote.unit_price * quantity
            or quote.balance_before - quote.balance_after != quote.total_price
            or quote.limit_kind != "per_exchange_max"
            or any(getattr(quote, key) != getattr(observation, key) for key in
                   ("month", "shop", "product", "category", "currency", "unit_price",
                    "limit_kind", "exchange_limit"))
            or quote.balance_before != observation.balance
            or quote.source_frame != observation.evidence):
        raise ValueError("鞋预览报价与计划份数、发放量、价格、余额或身份不符")


class CloverPlanBinding:
    def __init__(self, read_offer, quote, request, history, clock):
        if __package__:
            from .shop_live_adapters import ShopLiveAdapter
        else:
            from shop_live_adapters import ShopLiveAdapter
        if __package__:
            from .shop_submit import ShopSubmitError
        else:
            from shop_submit import ShopSubmitError
        if __package__:
            from .verified_preview import _VerifiedRun, utc
        else:
            from verified_preview import _VerifiedRun, utc

        adapter = getattr(read_offer, "__self__", None)
        if (type(adapter) is not ShopLiveAdapter
                or getattr(read_offer, "__func__", None) is not ShopLiveAdapter.read_offer
                or type(adapter._clover_parent) is not _VerifiedRun
                or adapter._clover_parent.nav is not adapter.nav):
            raise ShopSubmitError("鞋计划须使用原父会话的只读报价入口")
        self.parent = adapter._clover_parent
        self.request = request
        self.history = history
        self.clock = utc if clock is None else clock
        self.quote = quote
        self.issued = getattr(self.parent, "_issued_preview_offer", None)
        self.check()
        fields = json.loads(self.issued[2])
        self.observation = self._observation(fields)
        self.quantity, self.total_price = fields["quantity"], fields["total_price"]

    @staticmethod
    def _observation(fields):
        if __package__:
            from .monthly_shop import ExchangeObservation
        else:
            from monthly_shop import ExchangeObservation

        return ExchangeObservation(
            fields["month"], fields["shop"], fields["product"], fields["category"],
            fields["currency"], fields["unit_price"], fields["balance_before"],
            None, None, True, fields["source_frame"], fields["limit_kind"],
            fields["exchange_limit"], fields,
        )

    def check(self):
        if __package__:
            from .shop_clover_preview_offer import CloverPreviewOffer
        else:
            from shop_clover_preview_offer import CloverPreviewOffer
        if __package__:
            from .shop_submit import ShopSubmitError, ShopSubmitter
        else:
            from shop_submit import ShopSubmitError, ShopSubmitter

        parent, quote = self.parent, self.quote
        if (type(quote) is not CloverPreviewOffer or self.issued is None
                or self.issued is not parent._issued_preview_offer or self.issued[0] is not quote
                or encode_quote(quote) != self.issued[2]
                or any(getattr(quote, key) != getattr(self.request, key) for key in
                       ("ledger_id", "operation_id", "history_sha256", "month", "shop", "product", "quantity"))):
            raise ShopSubmitError("鞋报价已换签或不属于原准备请求")
        frame, selection, observed, expires = parent.require_quote_source(
            self.request, self.history, reviewing=True)
        if (frame is not self.issued[1]
                or (quote.source_frame, quote.frame_sha256) != (str(frame.path), frame.sha256)
                or (quote.parent_session, quote.field_session, quote.catalog_sha256) != (
                    parent.binding["parent_session"], parent.binding["field_session"], parent.snapshot_sha)
                or (quote.observed_at, quote.valid_until) != (observed, expires)
                or (quote.unit_price, quote.balance_before, quote.limit_kind, quote.exchange_limit) != (
                    selection.unit_price, selection.balance, selection.limit_kind, selection.limit_value)):
            raise ShopSubmitError("原鞋预览帧、目录或父会话绑定变化")
        if not observed <= ShopSubmitter._aware(self.clock()) < expires:
            raise ShopSubmitError("鞋报价已过期")

    def require_plan(self, plan, request, expected, operation_id, ledger_id):
        if __package__:
            from .shop_submit import ShopSubmitError
        else:
            from shop_submit import ShopSubmitError

        if (request != self.request or expected != self.history
                or (operation_id, ledger_id) != (self.request.operation_id, self.request.ledger_id)
                or json.loads(self.issued[2]) != plan["clover_preview"]):
            raise ShopSubmitError("鞋报价与落盘计划、原请求或历史不符")
        self.check()
