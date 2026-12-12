"""720×1280实证数量弹窗，只读字段与非付款控件；不签发付款凭证。"""
from dataclasses import dataclass
import re
from monthly_shop_ocr import _text, _valid_score, _valid_box, read_number, read_limit
from shop_catalog import get_shop_catalog
from shop_submit import ShopSubmitError
import nav_lib

FULL = (8,296,704,692)
ROIS = dict(heading=(280,305,165,50),title=(300,496,125,40),
            quantity=(340,652,42,46),held_before=(340,720,70,35),held_after=(530,720,70,35),
            balance_before=(350,752,60,35),balance_after=(540,752,65,35),
            limit=(360,787,250,38),cost=(160,830,410,40),cancel=(150,886,105,65))
COIN_ROIS = dict(ROIS, held_before=(250,720,155,35), held_after=(440,720,160,35),
                 limit=(330,787,275,38), quantity_per_unit=(310,455,110,38))
# Buffers for complete six-digit balances and the trainer modal's two
# independently displayed monthly remaining counts.
TWO_SHOP_ROIS = dict(ROIS, held_before=(333,722,71,33), held_after=(529,722,69,33),
                    balance_before=(286,753,119,34), balance_after=(479,753,120,35))
FRIEND_KEY = ('friend', 'observed_077806832f3e1f21ed7f')
TRAINER_DRINK = ('trainer', 'observed_9d32cf87fbf2cbaab621')
LIVE_ITEM_LAYOUTS = {
    FRIEND_KEY: dict(TWO_SHOP_ROIS, held_before=(365,722,39,32), held_after=(556,722,41,32)),
    TRAINER_DRINK: dict(TWO_SHOP_ROIS, limit=(249,785,158,41), remaining_after=(455,785,145,41),
                        cost=(146,827,427,43)),
}
# This grants only preview parsing. Quantity, monthly capacity and payment
# receipt evidence are independent of the supported modal layout.
VERIFIED_PREVIEW_PRODUCTS = frozenset((('clover','alarm_clock'), ('clover','coins'), *LIVE_ITEM_LAYOUTS))
VERIFIED_COST_TEXT = {
    '確定要使用四葉草兌換選擇的道具嗎?': ('clover', 'clover_token'),
    '確定要使用好友Pt兌換選擇的道具嗎?': ('friend', 'friend_token'),
    '確定要使用訓練員獎章兌換選擇的道具嗎?': ('trainer', 'trainer_token'),
}


@dataclass(frozen=True)
class QuantityPreview:
    shop: str
    product: str
    title: str
    quantity: int
    held_before: int
    held_after: int
    balance_before: int
    balance_after: int
    total_price: int
    unit_price: int
    limit_kind: str
    limit_value: int
    cost_text: str
    cancel_box: dict
    frame: str
    currency: str
    can_submit: bool = False
    quantity_per_unit: int = 1
    remaining_after: int | None = None


def _one(blocks, roi):
    found = [b for b in blocks if b.get('text','').strip()]
    if len(found) != 1 or not _valid_score(found[0]) or not _valid_box(found[0], roi):
        raise ShopSubmitError('数量弹窗字段不唯一、低分或越界')
    return found[0]


def read_quantity_preview(frame, *, selection, ocr_saved_frame):
    """用同帧消费原文绑定专用币，并由份数及余额差核价；原列表用于交叉核对。"""
    identity = selection.shop, selection.product
    if identity not in VERIFIED_PREVIEW_PRODUCTS:
        raise ShopSubmitError('该商品数量弹窗布局尚未实机取证')
    items = get_shop_catalog()[selection.shop]['items']
    rows = [x for x in items if x['id']==selection.product]
    if len(rows)!=1 or rows[0]['title']!=selection.title or rows[0]['category']!=selection.category:
        raise ShopSubmitError('原商品ID或目录变化')
    rois = LIVE_ITEM_LAYOUTS.get(identity, COIN_ROIS if selection.product == 'coins' else ROIS)
    units = 1 if identity in LIVE_ITEM_LAYOUTS else rows[0].get('quantity_per_unit')
    return _read_preview(frame, selection, ocr_saved_frame, FULL, rois, units)


def _read_preview(frame, selection, ocr_saved_frame, full_roi, rois, units, *,
                  derive_single_unit=False):
    full = ocr_saved_frame(str(frame), full_roi, scale=2)
    if not full or nav_lib.gem_screen(full) or nav_lib.spend_guard(full)[0]!='ok':
        raise ShopSubmitError('数量弹窗未通过原资源闸')
    if derive_single_unit:
        labels = [_text(block['text']) for block in full if block['text'].strip()]
        if any(labels.count(label) != 1 for label in ('確認兌換', _text(selection.title), '取消')):
            raise ShopSubmitError('鞋原预览全文缺少唯一标题、商品或取消文字')
        if ''.join(labels).count('確定要使用') != 1:
            raise ShopSubmitError('鞋原预览全文的消费文字不唯一')
    fields={}
    for name,roi in rois.items():
        # 大号数字走文字框内单行识别，不把背景箭头当数字。
        block = _one(ocr_saved_frame(str(frame),roi,scale=4,only_rec=name=='quantity'),roi)
        fields[name]=block
    if _text(fields['heading']['text'])!='確認兌換' or _text(fields['title']['text'])!=_text(selection.title):
        raise ShopSubmitError('数量弹窗标题或商品与本次选择不符')
    cost = _text(fields['cost']['text'])
    shop_currency = VERIFIED_COST_TEXT.get(cost)
    if (shop_currency is None or shop_currency[0] != selection.shop
            or _text(fields['cancel']['text']) != '取消'):
        raise ShopSubmitError('专用币消费方向或取消按钮未核实')
    shop, currency = shop_currency
    numbers = {k:read_number([fields[k]]) for k in
               ('quantity','held_before','held_after','balance_before','balance_after')}
    if derive_single_unit:
        if numbers['quantity'] != 1:
            raise ShopSubmitError('鞋原预览必须实读一份')
        units = numbers['held_after'] - numbers['held_before']
    if type(units) is not int or units <= 0:
        raise ShopSubmitError('商品每份数量尚未核实')
    if selection.product == 'coins' or 'quantity_per_unit' in fields:
        raw = _text(fields['quantity_per_unit']['text'])
        match = re.fullmatch(r'[xX×]([0-9][0-9,]*)', raw)
        if not match or read_number([dict(fields['quantity_per_unit'], text=match[1])]) != units:
            raise ShopSubmitError('弹窗每份数量与目录不符')
    elif not derive_single_unit and units != 1:
        raise ShopSubmitError('单件商品每份数量变化')
    quantity = numbers['quantity']
    kind, limit = read_limit([fields['limit']])
    remaining_after = None
    if 'remaining_after' in fields:
        after_kind, remaining_after = read_limit([fields['remaining_after']])
        if kind != 'monthly_remaining' or after_kind != kind or remaining_after != limit - quantity:
            raise ShopSubmitError('训练员弹窗拟兑换后月余量与份数不符')
    if (type(limit) is not int or kind != selection.limit_kind or limit != selection.limit_value
            or not 1 <= quantity <= 9 or quantity > limit
            or numbers['balance_before'] != selection.balance
            or numbers['held_after'] - numbers['held_before'] != quantity * units):
        raise ShopSubmitError('数量、持有增量、余额或限额与原行不符')
    # 已取证的弹窗显示拟扣前后余额和份数，价格由这三个同帧数值计算。
    total_price = numbers['balance_before'] - numbers['balance_after']
    unit_price, remainder = divmod(total_price, quantity)
    if (unit_price <= 0 or remainder or type(selection.unit_price) is not int
            or unit_price != selection.unit_price):
        raise ShopSubmitError('同帧币扣减与份数无法核实原行单价')
    return QuantityPreview(
        shop, selection.product, selection.title, **numbers,
        total_price=total_price, unit_price=unit_price,
        limit_kind=kind, limit_value=limit, cost_text=cost,
        cancel_box=fields['cancel'], frame=str(frame), currency=currency,
        quantity_per_unit=units, remaining_after=remaining_after,
    )
