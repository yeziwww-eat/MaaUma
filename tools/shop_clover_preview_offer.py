"""Read-only shoe offer from the active catalog parent's original successor."""
from dataclasses import dataclass, field
from datetime import datetime

if __package__:
    from .shop_catalog import get_clover_shoe_planning_item
else:
    from shop_catalog import get_clover_shoe_planning_item
if __package__:
    from .shop_quantity_preview import FULL, ROIS, _read_preview
else:
    from shop_quantity_preview import FULL, ROIS, _read_preview
if __package__:
    from .shop_submit import ShopSubmitError
else:
    from shop_submit import ShopSubmitError


@dataclass(frozen=True)
class CloverPreviewLayout:
    """已核鞋弹窗布局：固定 ROI + 出处原帧摘要 + 留档出处，不带任何整帧图。

    旧登记还带一个 720×1280 `reference` 路径，运行时对它跑 `pixels()` 只核格式与摘要，
    从不与当次场景比对；真正判定全部落在 `full`/`rois` 的固定坐标上。因此整帧参考
    不再随包分发，也不再从私有证据目录读文件：
    `reviewed_frame` 只保留布局出处那张已复核原预览的摘要，唯一用途是拒绝「把已复核
    原帧当成本次现场帧」，不解码、不比较像素；`receipt` 是留档出处说明，不参与判定。
    """

    full: tuple
    rois: dict
    reviewed_frame: str
    receipt: str


# 弹窗标题带左沿必须落在首字墨迹格起点：共用 ROIS['title']=(300,496,125,40) 的左沿 300
# 落在首格 [290,310] 内部，切掉 [290,299] 十列笔画，两帧都读成「豆距離運動鞋」。
# 282 = 首格起点 290 留 8px 余量（与 catalog_proof.reread_roi 的 cut[0]-8 同口径），
# 六字全部落在 282…435 内，未压到 y≈551 的描述行。
SHOE_TITLE_ROI = (282, 496, 153, 40)
SHOE_LAYOUT = CloverPreviewLayout(
    full=FULL,
    rois=dict(ROIS, title=SHOE_TITLE_ROI),
    # 布局就是在 field17 那张已复核原预览上量出来的（081-preview-successor.png）。
    reviewed_frame="1e2d358e1590741a0ceabde1ca9a4802360c617e99758dc4fea4f8c1e264f934",
    receipt=("S3 鞋弹窗布局留档 20261209：081-preview-successor.png 量出固定 ROI，"
             "独立帧 001-dialog.png 8f9ab9a0a93ef39a29179796f100f67864599305e3b4258abbeb44d44f441700 "
             "同 ROI 复现同一读数"),
)


@dataclass(frozen=True)
class CloverPreviewOffer:
    ledger_id: str
    operation_id: str
    history_sha256: str
    month: str
    shop: str
    product: str
    category: str
    currency: str
    parent_session: str
    field_session: str
    catalog_sha256: str
    source_frame: str
    frame_sha256: str
    observed_at: datetime
    valid_until: datetime
    quantity: int
    quantity_per_unit: int
    unit_price: int
    total_price: int
    held_before: int
    held_after: int
    balance_before: int
    balance_after: int
    limit_kind: str
    exchange_limit: int
    can_submit: bool = field(default=False, init=False)


def read_original_preview(frame, selection, read):
    """Run the existing field reader on the original frame, using a reviewed layout."""
    if __package__:
        from .catalog_proof import pixels
    else:
        from catalog_proof import pixels

    layout = SHOE_LAYOUT
    if layout is None:
        raise ShopSubmitError('四叶草鞋缺可验证原预览布局，保留待核')
    # 当次活动的原帧：摘要先对上父会话记下的那一份，再按同一路径解一次 720×1280 原 PNG。
    frame.require_unchanged()
    if frame.sha256 == layout.reviewed_frame:
        raise ShopSubmitError('鞋布局的已复核原帧不得充当本次现场帧')
    pixels(frame.path)
    preview = _read_preview(frame.path, selection, read, layout.full, layout.rois, None,
                            derive_single_unit=True)
    frame.require_unchanged()
    return preview


def read_parent_offer(parent, nav, request, expected):
    """Accept only the original in-process parent object, never a proof dictionary."""
    if __package__:
        from .verified_preview import _VerifiedRun
    else:
        from verified_preview import _VerifiedRun

    if type(parent) is not _VerifiedRun or parent.nav is not nav:
        raise ShopSubmitError('缺同一受信父会话的当次完整目录和原预览帧，保留待核')
    frame, selection, observed, expires = parent.require_quote_source(request, expected)
    parent.quote_started = True
    preview = read_original_preview(frame, selection, nav.ocr_saved_frame)
    original, checked_selection, checked_at, checked_expiry = parent.require_quote_source(
        request, expected, reviewing=True)
    if original is not frame or (checked_selection, checked_at, checked_expiry) != (
            selection, observed, expires):
        raise ShopSubmitError('读图期间原鞋目录或预览绑定变化')
    item = get_clover_shoe_planning_item(request.shop, request.product)
    if (preview.shop, preview.product, preview.quantity, preview.currency) != (
            request.shop, request.product, request.quantity, parent.binding["currency"]):
        raise ShopSubmitError('鞋预览身份、专用币或份数与原请求不符')
    offer = CloverPreviewOffer(
        request.ledger_id, request.operation_id, request.history_sha256, request.month,
        preview.shop, preview.product, item['category'], preview.currency,
        parent.binding['parent_session'], parent.binding['field_session'], parent.snapshot_sha,
        str(frame.path), frame.sha256, observed, expires,
        preview.quantity, preview.quantity_per_unit, preview.unit_price, preview.total_price,
        preview.held_before, preview.held_after, preview.balance_before, preview.balance_after,
        preview.limit_kind, preview.limit_value,
    )
    if __package__:
        from .shop_clover_plan import encode_quote
    else:
        from shop_clover_plan import encode_quote

    parent._issued_preview_offer = (offer, frame, encode_quote(offer))
    return offer
