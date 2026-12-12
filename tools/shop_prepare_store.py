"""保存明确兑换请求与恢复原准备；不初始化账本，不导航，不付款。"""
try:
    from .shop_prepare import make_prepare_request, prepare_shop_request
    from .shop_submit import ShopSubmitError
except ImportError:
    from shop_prepare import make_prepare_request, prepare_shop_request
    from shop_submit import ShopSubmitError


def save_explicit_request(ledger, *, operation_id, month, shop, product, quantity):
    """显式请求最多存一笔；重复通知原请求不覆盖，未完成不换商品。"""
    stored=ledger.load_prepare_request()
    if stored is not None and stored.operation_id==operation_id:
        if any(getattr(stored,k)!=v or type(getattr(stored,k)) is not type(v)
               for k,v in dict(month=month,shop=shop,product=product,quantity=quantity).items()):
            raise ShopSubmitError('重复商店请求不能变更商品、月份或数量')
        return stored
    request=make_prepare_request(ledger,operation_id=operation_id,month=month,
                                 shop=shop,product=product,quantity=quantity)
    expected=ledger.snapshot()
    saved=ledger.save_prepare_request(request,expected=expected)
    if ledger.load_prepare_request()!=saved:
        raise ShopSubmitError('明确商店请求持久化读回不符')
    return saved


def prepare_stored_request(ledger, *, read_offer, read_settings, clock=None):
    """只有原持久请求才能建立计划；无请求时零页面读取。"""
    request=ledger.load_prepare_request()
    if request is None:
        return None
    result=prepare_shop_request(ledger,request,read_offer=read_offer,
                                read_settings=read_settings,clock=clock)
    if ledger.load_prepare_request()!=request:
        raise ShopSubmitError('准备期间原持久请求发生变化')
    return result
