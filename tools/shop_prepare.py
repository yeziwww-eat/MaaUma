"""明确商品与数量的原准备请求；无设备、无初始化、无自动补买。"""
from dataclasses import dataclass
import hashlib
import json
import re
try:
    from .shop_driver import ShopDriver
    from .shop_submit import ShopSubmitError, ExchangeConfirmation
    from .shop_ledger import _text
    from .shop_route import ShopRequest, verify_shop_request
    from .monthly_shop import SHOPS
except ImportError:
    from shop_driver import ShopDriver
    from shop_submit import ShopSubmitError, ExchangeConfirmation
    from shop_ledger import _text
    from shop_route import ShopRequest, verify_shop_request
    from monthly_shop import SHOPS


def snapshot_digest(rows):
    if type(rows) is not tuple:
        raise ShopSubmitError("商店准备历史必须是完整快照")
    return hashlib.sha256(json.dumps(
        [[o.operation_id,o.payload,o.state,o.receipt] for o in rows],
        ensure_ascii=False,separators=(",",":")).encode("utf8")).hexdigest()


@dataclass(frozen=True)
class ShopPrepareRequest:
    ledger_id: str
    operation_id: str
    history_sha256: str
    month: str
    shop: str
    product: str
    quantity: int

    def validate(self):
        _text(self.operation_id)
        if (type(self.ledger_id) is not str or re.fullmatch(r"[a-f0-9]{32}",self.ledger_id) is None
                or type(self.history_sha256) is not str or re.fullmatch(r"[a-f0-9]{64}",self.history_sha256) is None
                or type(self.month) is not str or re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])",self.month) is None
                or type(self.shop) is not str or self.shop not in SHOPS
                or type(self.product) is not str or re.fullmatch(r"[A-Za-z0-9_-]{1,100}",self.product) is None
                or type(self.quantity) is not int or self.quantity<=0):
            raise ShopSubmitError("商店准备请求身份、周期、商品或明确数量非法")
        return self


def make_prepare_request(ledger, *, operation_id, month, shop, product, quantity):
    """调用方明确指定目标；只读完整历史，不创建/随机重建付款ID。"""
    identity=ledger._identity()
    rows=ledger.snapshot()
    if ledger._identity()!=identity or any(o.state!="completed" for o in rows):
        raise ShopSubmitError("准备前账本身份变化或已有未决付款")
    if any(o.operation_id==operation_id for o in rows):
        raise ShopSubmitError("原操作已存在，必须沿用原准备请求")
    return ShopPrepareRequest(identity,operation_id,snapshot_digest(rows),
                              month,shop,product,quantity).validate()


def prepare_shop_request(ledger, request, *, read_offer, read_settings, clock=None):
    """新请求仅准备一个操作；重启只返回原记录，不读页面、不付款。
    
    request须由调用方持久保留。商品ID/数量不能由适配器替换。
    None表示原白名单/余额条件未满足，未创建记录。
    """
    if type(request) is not ShopPrepareRequest:
        raise ShopSubmitError("缺少原商店准备请求")
    request.validate()
    if ledger._identity()!=request.ledger_id:
        raise ShopSubmitError("商店准备所属账本已变化")
    rows=ledger.snapshot()
    if ledger._identity()!=request.ledger_id:
        raise ShopSubmitError("商店准备读取期间身份变化")
    existing=next((o for o in rows if o.operation_id==request.operation_id),None)
    if existing is not None:
        if (rows[-1]!=existing or snapshot_digest(rows[:-1])!=request.history_sha256
                or any(existing.plan[k]!=getattr(request,k) for k in ("month","shop","product","quantity"))):
            raise ShopSubmitError("原准备请求与已存计划或历史不符")
        routed=ShopRequest(request.ledger_id,existing.operation_id,
                           hashlib.sha256(existing.payload.encode("utf8")).hexdigest())
        verify_shop_request(ledger,routed)
        return routed
    if snapshot_digest(rows)!=request.history_sha256:
        raise ShopSubmitError("准备请求历史已变化，不选择其他商品")
    if not callable(read_offer):
        raise ShopSubmitError("缺少真实只读商品适配器")
    def bound_offer(expected):
        proof=read_offer(request,expected)
        if (request.shop, request.product) == ("clover", "shoes_sprint"):
            if __package__:
                from .shop_clover_plan import CloverPlanBinding
            else:
                from shop_clover_plan import CloverPlanBinding

            return CloverPlanBinding(read_offer, proof, request, expected, clock)
        if (type(proof) is not ExchangeConfirmation
                or proof.quantity!=request.quantity
                or type(proof.quantity) is not int
                or any(getattr(proof.observation,k,None)!=getattr(request,k) for k in ("month","shop","product"))
                or ledger._identity()!=request.ledger_id):
            raise ShopSubmitError("现场商品数量或账本身份与原准备请求不符")
        return proof
    driver=ShopDriver(ledger,read_settings=read_settings,clock=clock)
    step=driver.prepare_once(rows,operation_id=request.operation_id,read_offer=bound_offer,
                             ledger_identity=request.ledger_id)
    if step.state=="not_planned":
        return None
    op=step.operation
    routed=ShopRequest(request.ledger_id,op.operation_id,
                       hashlib.sha256(op.payload.encode("utf8")).hexdigest())
    verify_shop_request(ledger,routed)
    return routed
