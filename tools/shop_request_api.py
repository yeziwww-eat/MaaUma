"""明确商店请求写入入口；保存不执行，不修改白名单或调度。"""
try:
    from .shop_prepare import ShopPrepareRequest
    from .shop_prepare_store import save_explicit_request
    from .shop_ledger import ShopLedger
except ImportError:
    from shop_prepare import ShopPrepareRequest
    from shop_prepare_store import save_explicit_request
    from shop_ledger import ShopLedger


def save_shop_notification(path, payload):
    fields={'operation_id','month','shop','product','quantity'}
    if type(payload) is not dict or set(payload)!=fields:
        raise ValueError('兑换请求必须明确编号、月份、商店、商品ID和数量')
    # Validate before any filesystem effect. Explicit notification alone may
    # initialize a new ledger; missing/replaced history is never reconstructed.
    ShopPrepareRequest('0'*32,payload['operation_id'],'0'*64,payload['month'],
                       payload['shop'],payload['product'],payload['quantity']).validate()
    ledger=ShopLedger(path)
    ledger.initialize()
    request=save_explicit_request(ledger,**payload)
    op=next((o for o in ledger.snapshot() if o.operation_id==request.operation_id),None)
    return {'request':{**{k:getattr(request,k) for k in fields},
                       'state':op.state if op else 'saved'},'runnable':False}
