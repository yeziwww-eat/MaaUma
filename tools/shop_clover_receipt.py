"""四叶草金币原付款的列表核账；只读实际余额，绝不使用弹窗拟扣数值。

布局来源：live384/coins-list.png、returned.png 及 coins-inspection.json。
这里只适配金币的单次兑换上限；店铺/专用币/周期仍须由独立来源核实。
"""
from PIL import Image

try:
    from .monthly_shop_ocr import _text, _valid_box, _valid_score, read_number
    from .shop_catalog_rows import read_catalog_rows
    from .shop_ledger import ShopOperation
    from .shop_submit import ShopSubmitError
    from .shop_live_adapters import _no_gems
except ImportError:
    from monthly_shop_ocr import _text, _valid_box, _valid_score, read_number
    from shop_catalog_rows import read_catalog_rows
    from shop_ledger import ShopOperation
    from shop_submit import ShopSubmitError
    from shop_live_adapters import _no_gems

FULL = (0, 0, 720, 1280)
HEADING = (5, 4, 90, 50)
BODY = (130, 465, 550, 535)
BALANCE = (555, 3, 145, 48)


def require_clover_coins_pending(op):
    if type(op) is not ShopOperation or op.state != "submitting":
        raise ShopSubmitError("只核对已有原付款未决，不创建或提交兑换")
    plan = op.plan
    if (plan["shop"] != "clover" or plan["product"] != "coins"
            or plan["category"] != "currency_item" or plan["currency"] != "clover_token"
            or plan.get("limit_kind") != "per_exchange_max"
            or plan["monthly_limit"] is not None or plan["remaining_before"] is not None):
        raise ShopSubmitError("仅有四叶草金币单次上限列表核账证据")
    return plan


def read_clover_coins_receipt(frame, op, *, ocr_saved_frame):
    """返回本帧列表观测；不是付款许可，也不自行证明周期或店铺归属。

    month/shop/currency 是待独立核实的原身份，ShopLiveAdapter 必须再调用
    verify_period / verify_currency。余额来自列表顶栏；0 是有效实读数，
    不要求仍能再买一份，不检查购买按钮是否绿色。
    """
    plan = require_clover_coins_pending(op)
    if not callable(ocr_saved_frame):
        raise ShopSubmitError("缺少保存帧只读OCR")
    with Image.open(frame) as im:
        if im.size != (720, 1280):
            raise ShopSubmitError("未取证的商店列表尺寸")
    full = ocr_saved_frame(str(frame), FULL, scale=1)
    if type(full) not in (tuple, list) or not full:
        raise ShopSubmitError("缺少同帧商店列表")
    texts = []
    for block in full:
        if type(block) is not dict or type(block.get("text")) is not str:
            raise ShopSubmitError("列表OCR结构非法")
        if block["text"].strip():
            texts.append(block["text"])
    text = " ".join(texts)
    _no_gems(text)
    # 原预览也展示扣减后的数字；只要仍有确认/使用文字，就不能当已付款。
    if any(word in _text(text) for word in ("確認兌換", "確定要使用", "確認購買", "使用道具", "恢復", "回復")):
        raise ShopSubmitError("仍为预览或其他消费弹窗，拟扣余额不是付款结果")
    headings = [b for b in full if _text(b["text"]) == "商店"
                and _valid_score(b) and _valid_box(b, HEADING)]
    if len(headings) != 1:
        raise ShopSubmitError("未核实返回的实际商店列表")
    raw = ocr_saved_frame(str(frame), BODY, scale=3)
    if (type(raw) not in (tuple, list)
            or any(type(b) is not dict or type(b.get("text")) is not str
                   or (b["text"].strip() and not _valid_box(b, BODY)) for b in raw)):
        raise ShopSubmitError("商品行OCR结构或边界非法")
    rows = read_catalog_rows(raw).rows
    hits = [row for row in rows if row.title_text and _text(row.title_text) == "金幣"]
    if len(hits) != 1:
        raise ShopSubmitError("金币实际列表行缺失或重复")
    row = hits[0]
    if (not row.title_verified or not row.price_verified
            or type(row.unit_price) is not int or row.unit_price != plan["unit_price"]
            or row.limit_kind != "per_exchange_max"
            or type(row.limit_value) is not int or row.limit_value != plan["exchange_limit"]):
        raise ShopSubmitError("原商品单价或单次上限不符，不推断月额度")
    blocks = ocr_saved_frame(str(frame), BALANCE, scale=4)
    if (type(blocks) not in (tuple, list)
            or any(type(b) is not dict or type(b.get("text")) is not str
                   or (b["text"].strip() and not _valid_box(b, BALANCE)) for b in blocks)):
        raise ShopSubmitError("实际余额OCR结构或边界非法")
    balance = read_number(blocks)
    # 必须精确匹配原付款，不用按钮返回成功、上限不变或预览数字代替扣款。
    if balance != plan["balance_before"] - plan["total_price"]:
        raise ShopSubmitError("实际列表余额未匹配原付款扣减，保留未决")
    return dict(kind="receipt", source_frame=frame, confirmed=True, no_gem_spend=True,
                text=text, month=plan["month"], shop=plan["shop"], product=plan["product"],
                currency=plan["currency"], category=plan["category"],
                unit_price=row.unit_price, limit_kind=row.limit_kind,
                exchange_limit=row.limit_value, monthly_limit=None, remaining=None,
                balance_after=balance, remaining_after=None)
