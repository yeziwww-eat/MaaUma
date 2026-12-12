"""只读好友 PT 鑑賞室鑰匙与训练员能量飲料30的原生兑换收据。"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
import re

try:
    from .monthly_shop_ocr import _text, _valid_box, _valid_score, read_limit, read_number
    from .shop_ledger import ShopOperation
    from .shop_live_adapters import _no_gems
    from .shop_route import ShopRequest
    from .shop_submit import ShopSubmitError
except ImportError:
    from monthly_shop_ocr import _text, _valid_box, _valid_score, read_limit, read_number
    from shop_ledger import ShopOperation
    from shop_live_adapters import _no_gems
    from shop_route import ShopRequest
    from shop_submit import ShopSubmitError


@dataclass(frozen=True)
class NativeShopDispatch:
    """由串行调用方从原确认、派发和本次截图记录中核实。

    request 绑定账本身份、操作 ID 和原计划摘要。captured_at 是本次实际
    截图时间。调用方须读取本次动作和截图记录，不能用当前时间重标旧帧。
    """

    request: ShopRequest
    confirmation_frame: str
    confirmation_sha256: str
    confirmed_at: datetime
    dispatched_at: datetime
    captured_at: datetime
    receipt_sha256: str
    # True 表示派发回执未知（点击可能已到设备）：收据核账照旧，owner 据此知道
    # 这次「已派发」是推断而不是回执确认。旧调用点不传时按已确认处理。
    unconfirmed: bool = False


# 两店真实付款确认与「兌換完畢」布局，见各自 receipt.json 的 dispatch 与收据原图。
_PRODUCTS = {
    ("friend", "observed_077806832f3e1f21ed7f"): (
        "鑑賞室鑰匙", "friend_token", "per_exchange_max",
        "確定要使用好友Pt兌換選擇的道具嗎?"),
    ("trainer", "observed_9d32cf87fbf2cbaab621"): (
        "能量飲料30", "trainer_token", "monthly_remaining",
        "確定要使用訓練員獎章兌換選擇的道具嗎?"),
}
_CONFIRMATION = {
    "full": (8, 296, 704, 692),
    "heading": (280, 305, 165, 50),
    "cancel": (150, 886, 105, 65),
    "title": (290, 496, 145, 40),
    "held_before": (333, 722, 71, 33),
    "held_after": (529, 722, 69, 33),
    "balance_before": (286, 753, 119, 34),
    "balance_after": (479, 753, 120, 35),
    "cap": (360, 787, 250, 38),
    "remaining_before": (249, 785, 158, 41),
    "remaining_after": (455, 785, 145, 41),
    "cost": (146, 827, 427, 43),
}
_RECEIPT = {
    "full": (8, 380, 704, 521),
    "heading": (282, 395, 155, 43),
    "message": (254, 612, 217, 41),
    "close": (311, 807, 102, 59),
    "quantity": (371, 571, 46, 28),
    "held_before": (337, 679, 69, 36),
    "held_after": (531, 679, 67, 36),
    "balance_before": (279, 710, 125, 35),
    "balance_after": (468, 710, 130, 35),
    "cap": (360, 744, 247, 37),
    "remaining_before": (249, 744, 155, 37),
    "remaining_after": (455, 744, 145, 37),
}


def require_native_shop_pending(op):
    if type(op) is not ShopOperation or op.state != "submitting":
        raise ShopSubmitError("原生收据只核对已有原付款未决")
    plan = op.plan
    spec = _PRODUCTS.get((plan["shop"], plan["product"]))
    if spec is None or (plan["currency"], plan.get("limit_kind", "monthly_remaining")) != spec[1:3]:
        raise ShopSubmitError("原商品、专用币或限额类型缺少原生收据取证")
    return plan


def _read_blocks(read, frame, roi, scale):
    blocks = read(frame, roi, scale=scale)
    if (type(blocks) not in (tuple, list)
            or any(type(b) is not dict or type(b.get("text")) is not str for b in blocks)):
        raise ShopSubmitError("原生商店弹窗 OCR 结构非法")
    blocks = [b for b in blocks if b["text"].strip()]
    for block in blocks:
        _no_gems(block["text"])
        if not _valid_box(block, roi):
            raise ShopSubmitError("原生商店弹窗 OCR 坐标越界")
    return blocks


def _field(read, frame, roi, scale):
    blocks = _read_blocks(read, frame, roi, scale)
    if len(blocks) != 1 or not _valid_score(blocks[0]):
        raise ShopSubmitError("原生商店弹窗字段缺失、重复或低分")
    return blocks[0]


def _read_resources(read, frame, layout, plan, scale):
    values = {
        key: read_number([_field(read, frame, layout[key], scale)])
        for key in ("held_before", "held_after", "balance_before", "balance_after")
    }
    if (values["balance_before"] != plan["balance_before"]
            or values["balance_before"] - values["balance_after"] != plan["total_price"]
            or values["held_after"] - values["held_before"] != plan["quantity"]):
        raise ShopSubmitError("原生弹窗余额或持有变化与原付款不符")
    if plan.get("limit_kind") == "per_exchange_max":
        cap = read_limit([_field(read, frame, layout["cap"], scale)])
        if cap != ("per_exchange_max", plan["exchange_limit"]):
            raise ShopSubmitError("原生弹窗单次上限与原付款不符")
        values["remaining_after"] = None
        return values
    for key, expected in (("remaining_before", plan["remaining_before"]),
                          ("remaining_after", plan["remaining_before"] - plan["quantity"])):
        limit = read_limit([_field(read, frame, layout[key], scale)])
        if limit != ("monthly_remaining", expected):
            raise ShopSubmitError("原生弹窗实读月余变化与原付款不符")
        values[key] = limit[1]
    return values


def _image(frame):
    import numpy as np
    from PIL import Image

    with Image.open(frame) as image:
        if image.format != "PNG" or image.size != (720, 1280):
            raise ShopSubmitError("原生商店弹窗须为实证尺寸的 PNG")
        return np.asarray(image.convert("RGB"), dtype=np.int16)


def _matches_icon(before, after, box, *, dy, error_limit):
    import numpy as np

    x, y, w, h = box
    reference = before[y:y+h, x:x+w]
    # 两份原图的锚点平移。物品裁剪避开右下角印在收据上的数量。
    return min(
        np.abs(reference - after[y+sy:y+sy+h, x+sx:x+sx+w]).mean()
        for sx in range(-3, 4) for sy in range(dy-3, dy+4)
    ) <= error_limit


def read_native_shop_receipt(frame, op, request, dispatch, *, ocr_saved_frame):
    plan = require_native_shop_pending(op)
    if (type(request) is not ShopRequest or type(dispatch) is not NativeShopDispatch
            or type(dispatch.request) is not ShopRequest or dispatch.request != request
            or request.operation_id != op.operation_id
            or request.plan_sha256 != sha256(op.payload.encode("utf8")).hexdigest()
            or type(dispatch.unconfirmed) is not bool
            or not callable(ocr_saved_frame)):
        raise ShopSubmitError("本次收据缺少同一原请求的派发与截图证据")
    times = dispatch.confirmed_at, dispatch.dispatched_at, dispatch.captured_at
    if (any(type(t) is not datetime or t.utcoffset() is None for t in times)
            or not times[0] <= times[1] < times[0] + timedelta(seconds=30)
            or not times[1] < times[2]):
        raise ShopSubmitError("原确认、付款派发与收据截图顺序未核实")
    before = dispatch.confirmation_frame
    sources = ((before, dispatch.confirmation_sha256), (frame, dispatch.receipt_sha256))

    def verify_hashes():
        if (dispatch.confirmation_sha256 == dispatch.receipt_sha256
                or any(sha256(Path(path).read_bytes()).hexdigest() != digest for path, digest in sources)):
            raise ShopSubmitError("原确认或本次收据图的摘要不符")

    verify_hashes()
    title, currency, limit_kind, cost = _PRODUCTS[plan["shop"], plan["product"]]
    before_text = "".join(_text(b["text"]) for b in
                          _read_blocks(ocr_saved_frame, before, _CONFIRMATION["full"], 2))
    if any(label in before_text for label in ("兌換完畢", "確認購買", "日期已變更")):
        raise ShopSubmitError("原确认帧含有未知消费或日期警告")
    for key, label in (("heading", "確認兌換"), ("title", title), ("cost", cost), ("cancel", "取消")):
        if _text(_field(ocr_saved_frame, before, _CONFIRMATION[key], 4)["text"]) != _text(label):
            raise ShopSubmitError("原付款确认帧未核实同商品与专用币")
    for key, label in (("heading", "兌換完畢"), ("message", "已兌換選擇的道具"), ("close", "關閉")):
        if _text(_field(ocr_saved_frame, frame, _RECEIPT[key], 3)["text"]) != label:
            raise ShopSubmitError("未知画面，未核实原生兌換完畢收据")

    text = " ".join(b["text"] for b in _read_blocks(ocr_saved_frame, frame, _RECEIPT["full"], 2))
    if any(label in _text(text) for label in ("確認兌換", "確定要使用", "確認購買", "日期已變更")):
        raise ShopSubmitError("付款后画面仍含确认或日期警告")
    before_image, after_image = _image(before), _image(frame)
    for box, dy, threshold in (((310, 383, 100, 78), 109, 10),
                               ((184, 753, 42, 34), -43, 17)):
        if not _matches_icon(before_image, after_image, box, dy=dy, error_limit=threshold):
            raise ShopSubmitError("本次收据的商品或专用币图标与原付款不同")
    quoted = _read_resources(ocr_saved_frame, before, _CONFIRMATION, plan, 4)
    actual = _read_resources(ocr_saved_frame, frame, _RECEIPT, plan, 3)
    quantity = re.fullmatch(r"[xX×]([1-9][0-9]*)",
                            _text(_field(ocr_saved_frame, frame, _RECEIPT["quantity"], 3)["text"]))
    if quoted != actual or quantity is None or int(quantity[1]) != plan["quantity"]:
        raise ShopSubmitError("原生收据实读份数、持有数或资源与原确认不符")
    verify_hashes()
    return dict(kind="receipt", source_frame=frame, confirmed=True, no_gem_spend=True, text=text,
                month=plan["month"], shop=plan["shop"], product=plan["product"], currency=currency,
                limit_kind=limit_kind, exchange_limit=plan.get("exchange_limit"),
                balance_after=actual["balance_after"], remaining_after=actual["remaining_after"],
                captured_at=dispatch.captured_at, frame_sha256=dispatch.receipt_sha256,
                evidence=f"{frame} sha256={dispatch.receipt_sha256} confirmation_sha256={dispatch.confirmation_sha256}")
