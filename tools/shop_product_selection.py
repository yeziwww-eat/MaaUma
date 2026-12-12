"""已核商品行定位与数量预览入口；仅准备界面，不提供付款能力。"""
from dataclasses import dataclass, asdict
from copy import deepcopy
from pathlib import Path
import time
from PIL import Image
from monthly_shop_ocr import _text, _valid_box, read_number
from shop_catalog_rows import read_catalog_rows
from shop_catalog import get_shop_catalog
from shop_submit import ShopSubmitError

BODY = (130, 465, 550, 535)
BALANCE = (555, 3, 145, 48)


@dataclass(frozen=True)
class ProductSelection:
    shop: str
    product: str
    title: str
    category: str
    unit_price: int
    balance: int
    limit_kind: str
    limit_value: int
    row_anchor_y: float
    preview_point: tuple
    frame: str


def read_product_selection(frame, *, shop, product, ocr_saved_frame, body_blocks=None):
    """调用方须已从本任务入口核店铺归属；标题不推断店铺或付款许可。

    完整行OCR绑定商品/价格/限额；固定按钮布局由live382预览前PNG取证，
    绿色内部+外框位置验证可用性，不提升低分按钮文字，也不将其作支付凭证。
    body_blocks 允许调用方传入同帧的定点补读结果（蹄铁店价格列需 scale=4
    窄框补读），避免同一行出现两套解析；None 时仍按原路径读取。
    """
    catalog = get_shop_catalog().get(shop)
    if not catalog or product in catalog['excluded_item_ids']:
        raise ShopSubmitError('商品不在可选目录')
    items = [x for x in catalog['items'] if x['id'] == product]
    if len(items) != 1:
        raise ShopSubmitError('商品ID缺失或重复')
    return _read_catalog_item_row(frame, shop=shop, item=items[0],
                                  ocr_saved_frame=ocr_saved_frame, body_blocks=body_blocks)


def reread_row_price(frame, row, ocr_saved_frame, body):
    """行内单价在本帧主体 OCR 缺失时的定点补读，返回 (补读后的行, 合并后的主体块)。

    主体 OCR 在描边/高亮价格上会漏字（彩虹 008 的「1」就是这样漏掉的），
    monthly_shop_capture 采集首屏价时也用同一条窄框放大补读。补读只覆盖该行
    价格单元格，且标题、限额必须与原行完全一致才成立，否则返回 None 让调用方
    保持「未核实」——绝不猜价格。
    """
    ax, ay, aw, ah = row.anchor_block.box
    roi = (260, int(ay), 50, int(ah + 13))
    bx, by, bw, bh = BODY
    if (roi[0] < bx or roi[1] < by or roi[0] + roi[2] > bx + bw
            or roi[1] + roi[3] > by + bh):
        return None
    extra = ocr_saved_frame(str(frame), roi, scale=4)
    if not isinstance(extra, (list, tuple)) or not extra:
        return None
    if any(type(b) is not dict or not _valid_box(b, roi) or not _valid_box(b, BODY)
           for b in extra):
        return None
    dropped = {(b.text, tuple(b.box)) for b in
               (*row.name_blocks, row.anchor_block, *row.limit_blocks, *row.price_blocks)}
    blocks = [b for b in body if (b.get('text'), tuple(b.get('box') or ())) not in dropped]
    for block in (*row.name_blocks, row.anchor_block, *row.limit_blocks):
        blocks.append(dict(text=block.text, score=block.score, box=list(block.box)))
    blocks.extend(dict(b) for b in extra)
    parsed = read_catalog_rows(blocks)
    hits = [r for r in parsed.rows
            if r.title_text and _text(r.title_text) == _text(row.title_text or '')]
    if len(hits) != 1:
        return None
    fixed = hits[0]
    if (not fixed.title_verified or not fixed.price_verified
            or (fixed.limit_kind, fixed.limit_value) != (row.limit_kind, row.limit_value)):
        return None
    return fixed, blocks


def _read_catalog_item_row(frame, *, shop, item, ocr_saved_frame, body_blocks=None):
    """读取已绑定目录身份的行；店铺、专用币和目录覆盖由调用方核实。"""
    blocks = (ocr_saved_frame(str(frame), BODY, scale=3)
              if body_blocks is None else body_blocks)
    rows = read_catalog_rows(blocks).rows
    hits = [r for r in rows if r.title_text and _text(r.title_text) == _text(item['title'])]
    if len(hits) != 1:
        raise ShopSubmitError('当前完整商品行不唯一')
    row = hits[0]
    if row.title_verified and not row.price_verified:
        rechecked = reread_row_price(str(frame), row, ocr_saved_frame, blocks)
        if rechecked is not None:
            row, blocks = rechecked
    if (not row.title_verified or not row.price_verified
            or row.limit_kind not in ('monthly_remaining', 'per_exchange_max', 'remaining_unspecified')
            or type(row.limit_value) is not int or row.limit_value <= 0):
        raise ShopSubmitError('商品名、单价或限额未核实/已售罄')
    balance_blocks = ocr_saved_frame(str(frame), BALANCE, scale=4)
    # 同样的数字可能来自商品价格或弹窗；必须留在本次顶栏余额ROI内。
    if (not isinstance(balance_blocks, (list, tuple))
            or any(type(b) is not dict or type(b.get('text')) is not str
                   or (b['text'].strip() and not _valid_box(b, BALANCE))
                   for b in balance_blocks)):
        raise ShopSubmitError('顶栏余额OCR结构非法或坐标越界')
    balance = read_number(balance_blocks)
    if balance < row.unit_price:
        raise ShopSubmitError('余额不足，不打开数量预览')
    y = row.anchor_block.cy
    if not 515 <= y <= 965:
        raise ShopSubmitError('商品行按钮未完整位于可见区')
    # 固定列表行按钮：左/右内侧为绿色、外围为白色卡片；不依赖OCR按钮低分。
    with Image.open(frame) as im:
        if im.size != (720, 1280):
            raise ShopSubmitError('商品选择布局尺寸不符')
        im = im.convert('RGB')
        green = [(568, round(y-7)), (650, round(y-7)), (568, round(y+7)), (650, round(y+7))]
        for point in green:
            r,g,b = im.getpixel(point)
            if not (90 <= r <= 205 and 160 <= g <= 255 and b <= 100 and g-r >= 35):
                raise ShopSubmitError('行内预览按钮非已核绿色可用布局')
        for point in ((545,round(y)), (678,round(y))):
            if min(im.getpixel(point)) < 205:
                raise ShopSubmitError('行内按钮边界或遮罩未核实')
    return ProductSelection(shop, item['id'], item['title'], item['category'], row.unit_price,
                            balance, row.limit_kind, row.limit_value, y, (611, round(y)), str(frame))


class CatalogSelection:
    """当前进程只打开一次预览；不含提交/兑换确认动作。失败或中断须新现场重绑。"""
    def __init__(self, nav, *, shop, route_verified, guard):
        if route_verified is not True or not callable(guard):
            raise ShopSubmitError('缺本任务店铺入口绑定或设备门禁')
        self.nav, self.shop, self.guard = nav, shop, guard
        self.attempted = False

    def _guard(self):
        permitted = self.guard()
        if permitted is not None and permitted is not True:
            raise ShopSubmitError('商品预览设备门禁拒绝')

    def open_preview(self, frame, *, product, record):
        if self.attempted or not callable(record):
            raise ShopSubmitError('数量预览已派发或缺持久动作日志，禁止重放')
        self._guard()
        if Path(frame).exists():
            raise ShopSubmitError('必须独立新帧，不复用保存截图点击')
        started = time.monotonic()
        if self.nav.shot(str(frame)) is not True:
            raise ShopSubmitError('商品选择新帧截图失败')
        selection = read_product_selection(frame, shop=self.shop, product=product,
                                           ocr_saved_frame=self.nav.ocr_saved_frame)
        if self.nav.spend_guard(self.nav.ocr_saved_frame(str(frame),(0,0,720,1280),scale=1))[0] != 'ok':
            raise ShopSubmitError('列表消费闸拒绝')
        if self.nav.gem_screen(self.nav.ocr_saved_frame(str(frame),(0,0,720,1280),scale=1)):
            raise ShopSubmitError('列表宝石闸拒绝')
        self._guard()
        if time.monotonic() - started >= 30:
            raise ShopSubmitError('商品行新帧读取超时')
        self.attempted = True
        record(deepcopy(asdict(selection)))  # 必须先保存原目标；调用失败也不在本对象重放。
        self._guard()
        if time.monotonic() - started >= 30:
            raise ShopSubmitError('预览入口派发前新帧过期')
        if self.nav.tap(*selection.preview_point, wait=3) is False:
            # 输入可能已到达设备；保留已记录的目标和attempted，不在此重发。
            raise ShopSubmitError('商品预览输入结果未确认，保留原意图')
        return selection
