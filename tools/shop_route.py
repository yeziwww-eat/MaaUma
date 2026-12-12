"""已有商店计划到串行脚本的绑定；不创建商品计划或操作ID。"""
from dataclasses import dataclass
import hashlib
import re

try:
    from .shop_ledger import ShopLedger, _text
    from .shop_submit import ShopSubmitError
    from .shop_run import run_shop
    from .route_spec import (RouteSpec, select_state_request as _select_state_request,
                             verify_state_request as _verify_state_request)
except ImportError:
    from shop_ledger import ShopLedger, _text
    from shop_submit import ShopSubmitError
    from shop_run import run_shop
    from route_spec import (RouteSpec, select_state_request as _select_state_request,
                            verify_state_request as _verify_state_request)


@dataclass(frozen=True)
class ShopRequest:
    ledger_id: str
    operation_id: str
    plan_sha256: str

    def validate(self):
        _text(self.operation_id)
        for value,length in ((self.ledger_id,32),(self.plan_sha256,64)):
            if type(value) is not str or re.fullmatch(r"[a-f0-9]{%d}" % length,value) is None:
                raise ShopSubmitError("商店原请求身份或摘要非法")
        return self

    def argv(self):
        self.validate()
        return ["--engine-owned","--ledger-id",self.ledger_id,
                "--operation-id",self.operation_id,"--plan-sha256",self.plan_sha256]


def _digest(op):
    return hashlib.sha256(op.payload.encode("utf8")).hexdigest()


def select_shop_request(ledger):
    """仅读已有账本，只有一个原未决操作才返回请求；没有记录则不启动设备。"""
    identity=ledger._identity()
    rows=ledger.snapshot()
    if ledger._identity()!=identity:
        raise ShopSubmitError("商店账本读取期间身份变化")
    pending=[op for op in rows if op.state!="completed"]
    if len(pending)>1:
        raise ShopSubmitError("商店多个付款未决")
    if not pending:
        return None
    op=pending[0]
    return ShopRequest(identity,op.operation_id,_digest(op)).validate()


def verify_shop_request(ledger,request):
    if type(request) is not ShopRequest:
        raise ShopSubmitError("缺少原商店请求")
    request.validate()
    if ledger._identity()!=request.ledger_id:
        raise ShopSubmitError("商店请求所属账本已变化")
    rows=ledger.snapshot()
    if ledger._identity()!=request.ledger_id:
        raise ShopSubmitError("商店请求核对期间账本身份变化")
    op=next((row for row in rows if row.operation_id==request.operation_id),None)
    if op is None or _digest(op)!=request.plan_sha256:
        raise ShopSubmitError("原商店操作缺失或计划摘要不符")
    if any(row.operation_id!=request.operation_id and row.state!="completed" for row in rows):
        raise ShopSubmitError("其他原付款未决，不接管")
    return op


def run_shop_request(ledger,request,*,adapters,read_settings,clock=None,max_steps=2):
    """只接已有计划；prepared最多提交+核对两阶段，submitting只核对，不准备新计划。"""
    verify_shop_request(ledger,request)
    result=run_shop(ledger,operation_id=request.operation_id,adapters=adapters,
                    read_settings=read_settings,clock=clock,max_steps=max_steps)
    op=verify_shop_request(ledger,request)
    if result!={"status":"completed","operation_id":request.operation_id} or op.state!="completed":
        raise ShopSubmitError("原商店请求尚未核实完成")
    return result


STATE_SPEC = RouteSpec("shop.sqlite3", ShopLedger, select_shop_request, verify_shop_request)


def select_state_request(root):
    return _select_state_request(STATE_SPEC, root)


def verify_state_request(root,request):
    return _verify_state_request(STATE_SPEC, root, request)
