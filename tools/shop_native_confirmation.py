"""从两店已取证布局读取原计划的单份最终确认帧。"""
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path

if __package__:
    from .monthly_shop_ocr import _text, _valid_box, read_number
    from .shop_ledger import ShopOperation
    from .shop_native_receipt import _CONFIRMATION, _PRODUCTS, _field, _image, _read_blocks, _read_resources
    from .shop_route import ShopRequest
    from .shop_submit import ShopSubmitError
else:
    from monthly_shop_ocr import _text, _valid_box, read_number
    from shop_ledger import ShopOperation
    from shop_native_receipt import _CONFIRMATION, _PRODUCTS, _field, _image, _read_blocks, _read_resources
    from shop_route import ShopRequest
    from shop_submit import ShopSubmitError


@dataclass(frozen=True)
class NativeShopCapture:
    """使用串行截图记录的路径、摘要及采集时间。调用方从原记录读出时间。"""

    request: ShopRequest
    source_frame: str
    frame_sha256: str
    captured_at: datetime


# 裁剪是两张 dispatch-*-payment PNG 经原生回执关联的 RGB 像素。
_BUTTON_ROI = (376, 880, 283, 79)
_BUTTON_SHA256 = "e6c416cb3ccfc89a1d31539a05172d888ca978f6d4996946d3bba3ba9dcfdb7e"
_LABEL_ROI = (479, 898, 78, 39)
_NATIVE_POINT = (518, 918)
_QUANTITY_ROI = (340, 652, 42, 46)
_CURRENCY_ROI = (184, 753, 42, 34)
_PRODUCT_ROI = (310, 383, 100, 78)
_ICON_SHA256 = {
    ("friend", "observed_077806832f3e1f21ed7f"): (
        "59c589dbf49527a37e0743188fd9bb820fa49c6fd82e712974e5c51940be3027",
        "d5ad2b4cbd823add70fe65d7f42005fc171e84d067a9ae885036de9ea84e7b8f",
    ),
    ("trainer", "observed_9d32cf87fbf2cbaab621"): (
        "d83e4e9b377c3bb3fe798e2b8932dc73b97ce8ca5b0d3d263e704ba157edb346",
        "9b0d0799cc8b5eacaa2b5184b9d97328ca978443ce45b465f83ef0d6e8910818",
    ),
}


def _crop(image, roi):
    x, y, w, h = roi
    return image[y:y+h, x:x+w]


def _rgb_sha256(pixels):
    return sha256(pixels.astype("uint8").tobytes()).hexdigest()


def _unique_button(image):
    import numpy as np

    x, y, width, height = _BUTTON_ROI
    template = _crop(image, _BUTTON_ROI)
    if _rgb_sha256(template) != _BUTTON_SHA256:
        raise ShopSubmitError("最终兑换按钮像素与原生实证不符")
    rows, cols = image.shape[0] - height + 1, image.shape[1] - width + 1
    candidates = np.ones((rows, cols), dtype=bool)
    for dy, dx in ((0, 142), (12, 24), (38, 142), (48, 44), (58, 244), (73, 145)):
        candidates &= np.all(image[dy:dy+rows, dx:dx+cols] == template[dy, dx], axis=2)
    positions = [(int(cx), int(cy)) for cy, cx in np.argwhere(candidates)
                 if np.array_equal(image[cy:cy+height, cx:cx+width], template)]
    if positions != [(x, y)]:
        raise ShopSubmitError("最终兑换按钮模板并非唯一")


def require_native_shop_confirmation(op):
    if type(op) is not ShopOperation or op.state not in ("prepared", "submitting"):
        raise ShopSubmitError("最终确认需要原已准备或正提交的操作")
    plan = op.plan
    identity = plan["shop"], plan["product"]
    spec = _PRODUCTS.get(identity)
    if (spec is None or identity not in _ICON_SHA256 or plan["quantity"] != 1
            or (plan["currency"], plan.get("limit_kind", "monthly_remaining")) != spec[1:3]):
        raise ShopSubmitError("最终确认只支持已取证店铺、商品、专用币及单份")
    return plan


def read_native_shop_confirmation(frame, op, request, capture, *, ocr_saved_frame):
    """只读确认帧，月份沿用原计划供外部核对。月总额度保留为未知。"""
    plan = require_native_shop_confirmation(op)
    if (type(request) is not ShopRequest or type(capture) is not NativeShopCapture
            or type(capture.request) is not ShopRequest or capture.request != request
            or request.operation_id != op.operation_id
            or request.plan_sha256 != sha256(op.payload.encode("utf8")).hexdigest()
            or capture.source_frame != frame or not callable(ocr_saved_frame)):
        raise ShopSubmitError("确认帧缺少同一原请求与截图记录")
    request.validate()
    if type(capture.captured_at) is not datetime or capture.captured_at.utcoffset() is None:
        raise ShopSubmitError("确认帧缺少带时区的采集时间")

    def verify_hash():
        if sha256(Path(frame).read_bytes()).hexdigest() != capture.frame_sha256:
            raise ShopSubmitError("确认帧与截图记录摘要不符")

    verify_hash()
    image = _image(frame)
    identity = plan["shop"], plan["product"]
    title, currency, limit_kind, cost = _PRODUCTS[identity]
    icons = tuple(_rgb_sha256(_crop(image, roi)) for roi in (_CURRENCY_ROI, _PRODUCT_ROI))
    if icons != _ICON_SHA256[identity]:
        raise ShopSubmitError("最终确认商品或专用币图标不符")
    _unique_button(image)

    blocks = _read_blocks(ocr_saved_frame, frame, _CONFIRMATION["full"], 2)
    text = " ".join(block["text"] for block in blocks)
    normalized = _text(text).replace("变", "變")
    if any(label in normalized for label in ("兌換完畢", "確認購買", "日期已變更")):
        raise ShopSubmitError("最终确认帧含有结果页、异常消费或日期警告")
    for label, roi in (("兌換", _BUTTON_ROI), ("取消", _CONFIRMATION["cancel"]),
                       ("確認兌換", _CONFIRMATION["heading"]), (title, _CONFIRMATION["title"])):
        hits = [block for block in blocks if _text(block["text"]) == _text(label)]
        if len(hits) != 1 or not _valid_box(hits[0], roi):
            raise ShopSubmitError("弹窗全文未能唯一定位标题、商品或控件")
    if normalized.count("確定要使用") != 1:
        raise ShopSubmitError("弹窗消费原文不唯一")
    for key, label in (("heading", "確認兌換"), ("title", title), ("cost", cost), ("cancel", "取消")):
        if _text(_field(ocr_saved_frame, frame, _CONFIRMATION[key], 4)["text"]) != _text(label):
            raise ShopSubmitError("最终确认标题、商品、消费原文或取消控件不符")

    button = _field(ocr_saved_frame, frame, _LABEL_ROI, 3)
    x, y = _NATIVE_POINT
    if _text(button["text"]) != "兌換" or not _valid_box({"box": (x, y, 1, 1)}, button["box"]):
        raise ShopSubmitError("兑换按钮标签或原生派发位置不符")
    quantity = read_number([_field(ocr_saved_frame, frame, _QUANTITY_ROI, 4)])
    if quantity != 1:
        raise ShopSubmitError("最终确认帧未实读一份")
    resources = _read_resources(ocr_saved_frame, frame, _CONFIRMATION, plan, 4)
    total = resources["balance_before"] - resources["balance_after"]
    unit_price = total // quantity
    if unit_price != plan["unit_price"]:
        raise ShopSubmitError("最终确认帧的实读单价与原计划不符")

    verify_hash()
    return dict(
        kind="confirmation", source_frame=frame, confirmed=True, no_gem_spend=True, text=text,
        month=plan["month"], shop=plan["shop"], product=plan["product"],
        category=plan["category"], currency=currency, quantity=quantity, unit_price=unit_price,
        total_price=total, balance=resources["balance_before"], monthly_limit=None,
        remaining=resources.get("remaining_before"), limit_kind=limit_kind,
        exchange_limit=plan.get("exchange_limit"),
        # Use the verified native center, keeping the OCR score and label.
        submit_box=dict(button, box=(x-1, y-1, 2, 2)), submit_roi=_LABEL_ROI, button_verified=True,
        captured_at=capture.captured_at, frame_sha256=capture.frame_sha256,
    )
