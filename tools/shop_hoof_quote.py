"""S4–S6 蹄铁店普通常驻项只读报价；不打开预览、不付款、不签发许可。

为什么单独成文件：正式树里蹄铁店只有 MonthlyShopNavigation 的
「商店/返回/三标签 + 余额 + 两张转蛋券行」，顶栏专用币图标从未核过
（observation['currency_verified'] 恒为 False），也没有任何普通常驻项的
行报价。于是 S4–S6 要求的「当次目录、最低价、可兑状态」在付款前无法核，
只能靠 _debug 下的离线脚本。本模块把这段只读报价接进正式树。

五条铁律（违反会重演事故）：
1. 报价恒定 can_submit=False。付款确认与收据必须另有实机原图，本模块不替代。
2. 单帧不等于完整目录。单帧报价的 ranking_confirmed 恒 False，只能报告
   「本帧可见行」；最低价只有在首帧滑块到顶、末帧滑块到底、相邻帧有同
   商品同价同限额重叠、且各帧余额一致时才确认（历史事故：把首屏当全目录）。
   目录完整也不等于最低价可核：整段连续到底而最低可购价仍未知（未绑定行
   更便宜、未核价、全已售罄）时 ranking_confirmed 必须为 False，而
   catalog_complete 照实报 True——两者独立，不互相顶替。
3. 未知行不得被静默忽略。存在未绑定标题、未核价或未核限额的行时，可兑
   最低价返回 None 并给出原因，绝不用「已知行里最低」冒充「全目录最低」。
4. 店铺归属不能靠通用「商店」标题。必须三标签文字 + 选中底色 + 同帧顶栏
   专用币图标三项同时成立，币种校准补丁按 SHA-256 固定。
5. 币种校准资产随本模块同包分发（MaaUma/assets/templates/shop_hoof_currency），
   运行时只读这三份 31×30 补丁并核大小与摘要；不读研究归档原图，也
   没有缺资产时回退原图的分支——资产缺失或变化即停。
"""
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

try:
    from .monthly_shop_ocr import _text, _valid_box, _valid_score, read_number
    from .monthly_shop_navigate import HOOF_TABS
    from .shop_catalog import get_shop_catalog
    from .shop_catalog_rows import read_catalog_rows
    from .shop_product_selection import (BALANCE, BODY, read_product_selection,
                                     reread_row_price)
    from .shop_submit import ShopSubmitError
except ImportError:
    from monthly_shop_ocr import _text, _valid_box, _valid_score, read_number
    from monthly_shop_navigate import HOOF_TABS
    from shop_catalog import get_shop_catalog
    from shop_catalog_rows import read_catalog_rows
    from shop_product_selection import (BALANCE, BODY, read_product_selection,
                                    reread_row_price)
    from shop_submit import ShopSubmitError

HOOF_SHOPS = ("rainbow", "gold", "silver")
HOOF_CURRENCY = {"rainbow": "rainbow_token", "gold": "gold_token",
                 "silver": "silver_token"}
FULL = (0, 0, 720, 1280)
HEADING = (5, 4, 90, 50)
BACK = (30, 1050, 110, 55)
# 顶栏专用币图标：三店同位置同尺寸（31×30），只有图标颜色不同。
ICON = (485, 10, 516, 40)
ICON_SIZE = (ICON[2] - ICON[0], ICON[3] - ICON[1])
ICON_BYTES = ICON_SIZE[0] * ICON_SIZE[1] * 3
ICON_ASSET_DIR = (Path(__file__).resolve().parents[1]
                  / "MaaUma/assets/templates/shop_hoof_currency")
TAB_X = (51, 273, 509)
# 蹄铁列表的滑块扫描范围（与 monthly_shop_capture 的 hoof 分支一致）。
THUMB_RANGE = (535, 1012)
# 端点容差按原图实测收紧：首帧滑块顶 535、末帧底 1011，只允许 1px 误差，
# 否则第 8 张（555）会被误判成「首帧到顶」，把半段目录当成完整目录。
THUMB_TOLERANCE = 1
# 币种校准补丁是各店原始归档帧 ICON 盒的独立裁片（非全屏、不含余额），
# 由固定原图 SHA-256 核完后裁出，随模块同包分发；缺资产或摘要变化即停。
ICON_REFERENCE = {
    "rainbow": ("rainbow_icon.png",
                "08c9796c0a2056bf904547fbd74a43c1593e8ee981fd6b4403728d593d85a937", 2269),
    "gold": ("gold_icon.png",
             "217638c400631271b95ef8c1cadfc96ed1ee66cf235e11bde5d071773baa2ab3", 2198),
    "silver": ("silver_icon.png",
               "f9b2120f5736b6d1cca51209a4dae797e4772b5445e468dedf73523b85311d72", 2269),
}
ICON_MAX_SCORE = 4.0
ICON_MIN_MARGIN = 6.0
# 「普通常驻商品」判定口径：转蛋券、支援卡、优胜锦旗、结晶片、女神像、
# 账号升级项都不算（抽卡资源或一次性解锁）。运动鞋计入——S3 四叶草授权
# 已按「短距離運動鞋 4 为最低价普通常驻项」取证，两处口径必须一致。
ORDINARY_CATEGORIES = frozenset({"hint_book", "consumable_item", "currency_item",
                                 "recovery_item", "training_material"})
REPO_ROOT = Path(__file__).resolve().parents[1]


def _rel(path):
    try:
        return str(Path(path).resolve().relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def _image(frame):
    from PIL import Image
    with Image.open(frame) as image:
        if image.format != "PNG" or image.size != (720, 1280):
            raise ShopSubmitError("蹄铁报价只接受 720×1280 原始 PNG")
        return image.convert("RGB")


def _patch(image):
    x1, y1, x2, y2 = ICON
    return tuple(image.crop((x1, y1, x2, y2)).tobytes())


def _icon_patch(raw, name):
    """解码一份 31×30 校准资产：只核尺寸，不做缩放或颜色变换。

    参数是「已经核过大小与摘要的同一份字节」，不是资产路径：校验与解码必须
    绑定同一份 raw，核过的 PNG 字节就是拿来比币种的字节。旧实现先 read_bytes
    核大小与摘要、再按路径第二次打开解码，两次读取之间资产被替换时，核过的
    是 A、用的是 B；这里解码同一份 raw，不再碰文件系统。
    """
    from io import BytesIO
    from PIL import Image
    try:
        with Image.open(BytesIO(raw)) as image:
            if image.size != ICON_SIZE:
                raise ShopSubmitError(f"蹄铁币种校准资产尺寸不符：{name}")
            return tuple(image.convert("RGB").tobytes())
    except OSError as exc:
        raise ShopSubmitError(f"蹄铁币种校准资产不可读：{name}") from exc


def _scores(patch, references):
    return {shop: round(sum(abs(a - b) for a, b in zip(patch, ref)) / len(patch), 3)
            for shop, ref in references.items()}


def icon_identity(scores, shop):
    """同店参考帧得分 0.0，跨店 ≥21；4/6 阈值留容差且拒绝非蹄铁币（四叶草 60+）。"""
    if shop not in scores:
        raise ShopSubmitError("蹄铁币种参考缺失")
    best = scores[shop]
    return best <= ICON_MAX_SCORE and all(
        value - best >= ICON_MIN_MARGIN for key, value in scores.items() if key != shop)


def load_icon_references():
    """只读随包分发的校准补丁；文件缺失、大小或摘要变化即停，不猜币种。

    这里不读研究归档原图，也没有「原图缺失就回退」的分支：正式树与
    交付候选都只依赖 MaaUma/assets/templates/shop_hoof_currency 下的三份裁片。
    每份资产只读一次：核大小、核摘要、解码全部落在同一份 raw 上，避免
    「核过一份、用的是另一份」。
    """
    cached = getattr(load_icon_references, "_cache", None)
    if cached is not None:
        return cached
    references = {}
    for shop, (name, expected, expected_bytes) in ICON_REFERENCE.items():
        path = ICON_ASSET_DIR / name
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise ShopSubmitError(f"蹄铁币种校准资产不可读：{name}") from exc
        if len(raw) != expected_bytes:
            raise ShopSubmitError(f"蹄铁币种校准资产大小不符：{name}")
        if sha256(raw).hexdigest() != expected:
            raise ShopSubmitError(f"蹄铁币种校准资产摘要不符：{name}")
        references[shop] = _icon_patch(raw, name)
    load_icon_references._cache = references
    return references


def active_tabs(image):
    """选中标签底色判定（与 monthly_shop_capture 同一条像素规则）。"""
    return [key for key, x in zip(HOOF_TABS, TAB_X)
            for r, g, b in (image.getpixel((x, 480)),)
            if g >= 135 and g - b >= 65 and r - b >= 45]


def scroll_thumb(image):
    """列表滑块位置；长度不连续即视为读不准，返回 None。"""
    lo, hi = THUMB_RANGE
    ys = [y for y in range(lo, hi) if max(image.getpixel((701, y))) < 190]
    if len(ys) >= 8 and len(ys) == ys[-1] - ys[0] + 1:
        return (ys[0], ys[-1])
    return None


def _exact(blocks, label, roi):
    hits = [b for b in blocks if _text(b.get("text", "")) == label
            and _valid_score(b) and _valid_box(b, roi)]
    return len(hits) == 1


@dataclass(frozen=True)
class HoofRow:
    title: str | None
    product: str | None
    category: str | None
    unit_price: int | None
    limit_kind: str
    limit_value: int | None
    availability: str          # available / sold_out / limit_unknown / unresolved
    affordable: bool | None
    anchor_y: float
    rechecked: bool
    issues: tuple


@dataclass(frozen=True)
class HoofQuote:
    shop: str
    currency: str
    active_tab: str
    currency_verified: bool
    icon_scores: dict
    balance: int
    rows: tuple
    lowest_priced_ordinary: int | None
    lowest_priced_titles: tuple
    lowest_available_ordinary: int | None
    lowest_available_titles: tuple
    ranking_reason: str
    price_floor: int | None
    scroll_thumb: tuple | None
    top_edge: bool
    bottom_edge: bool
    frame: str
    frame_sha256: str
    catalog_complete: bool = False
    ranking_confirmed: bool = False
    can_submit: bool = False
    body_blocks: list = field(default_factory=list, repr=False)
    overlaps: tuple = ()


def _availability(row):
    if not row.title_verified or not row.price_verified or row.unit_price is None:
        return "unresolved"
    if any(issue.field == "title_text" for issue in row.issues):
        return "unresolved"
    if row.limit_kind == "sold_out":
        return "sold_out"
    if row.limit_kind == "unknown" or row.limit_value is None:
        return "limit_unknown"
    if row.limit_value <= 0:
        return "sold_out"
    return "available"


def read_hoof_quote(frame, *, shop, ocr_saved_frame):
    """只读一张蹄铁列表原帧；返回行报价与（受限的）最低价结论。"""
    if shop not in HOOF_SHOPS:
        raise ShopSubmitError("非蹄铁店，不适用本报价")
    if not callable(ocr_saved_frame):
        raise ShopSubmitError("缺少保存帧 OCR 接口")
    path = Path(frame)
    raw = path.read_bytes()
    image = _image(path)
    import nav_lib
    full = ocr_saved_frame(str(path), FULL, scale=1)
    if not full or nav_lib.gem_screen(full) or nav_lib.spend_guard(full)[0] != "ok":
        raise ShopSubmitError("蹄铁列表未通过原资源闸")
    if any(_text(b.get("text", "")) == "確認兌換" for b in full):
        raise ShopSubmitError("当前帧仍在数量预览，不能当作列表报价")
    # 店铺归属：通用「商店」标题不能定店，必须三标签文字 + 选中底色 + 同帧专用币图标。
    if not _exact(ocr_saved_frame(str(path), HEADING, scale=3), "商店", HEADING):
        raise ShopSubmitError("蹄铁列表标题未核实")
    if not _exact(ocr_saved_frame(str(path), BACK, scale=3), "返回", BACK):
        raise ShopSubmitError("蹄铁列表返回按钮未核实")
    for key, (label, roi) in HOOF_TABS.items():
        if not _exact(ocr_saved_frame(str(path), roi, scale=3), label, roi):
            raise ShopSubmitError(f"蹄铁标签文字未核实：{key}")
    tabs = active_tabs(image)
    if tabs != [shop]:
        raise ShopSubmitError(f"错店或激活标签不明，预期 {shop}，实际 {tabs}")
    scores = _scores(_patch(image), load_icon_references())
    if not icon_identity(scores, shop):
        raise ShopSubmitError(f"顶栏专用币图标不匹配：{scores}")
    balance_blocks = ocr_saved_frame(str(path), BALANCE, scale=4)
    if (not isinstance(balance_blocks, (list, tuple))
            or any(not isinstance(b, dict) or
                   (b.get("text", "").strip() and not _valid_box(b, BALANCE))
                   for b in balance_blocks)):
        raise ShopSubmitError("顶栏余额块结构非法或越界")
    balance = read_number(balance_blocks)
    catalog = get_shop_catalog().get(shop)
    if not catalog:
        raise ShopSubmitError("静态目录缺少该蹄铁店")
    definitions = {}
    for item in catalog["items"]:
        definitions.setdefault(_text(item["title"]), item)
    body = ocr_saved_frame(str(path), BODY, scale=3)
    parsed = read_catalog_rows(body)
    if not parsed.rows:
        raise ShopSubmitError("蹄铁列表未读到商品行")
    corrected = list(body)
    rows = []
    for row in parsed.rows:
        current, rechecked = row, False
        if row.title_verified and not row.price_verified:
            recheck = reread_row_price(str(path), row, ocr_saved_frame, corrected)
            if recheck is not None:
                current, corrected = recheck
                rechecked = True
        item = definitions.get(_text(current.title_text)) if current.title_verified else None
        rows.append(HoofRow(
            title=current.title_text, product=item["id"] if item else None,
            category=item["category"] if item else None,
            unit_price=current.unit_price, limit_kind=current.limit_kind,
            limit_value=current.limit_value, availability=_availability(current),
            affordable=(None if current.unit_price is None else balance >= current.unit_price),
            anchor_y=round(current.anchor_block.cy, 1), rechecked=rechecked,
            issues=tuple((issue.field, issue.code) for issue in current.issues),
        ))
    thumb = scroll_thumb(image)
    lo, hi = THUMB_RANGE
    quote = _compose(
        shop=shop, scores=scores, balance=balance, rows=tuple(rows),
        page_issues=tuple(parsed.issues), thumb=thumb,
        top=bool(thumb and thumb[0] <= lo + THUMB_TOLERANCE),
        bottom=bool(thumb and thumb[1] >= hi - THUMB_TOLERANCE),
        frame=str(path), frame_sha256=sha256(raw).hexdigest(), body=corrected,
        complete=False, confirmed=False)
    if path.read_bytes() != raw:
        raise ShopSubmitError("读取期间原帧变化")
    return quote


def _compose(*, shop, scores, balance, rows, page_issues, thumb, top, bottom,
             frame, frame_sha256, body, complete, confirmed, overlaps=()):
    priced = [r for r in rows if r.category in ORDINARY_CATEGORIES
              and r.unit_price is not None and r.availability != "unresolved"]
    lowest_priced = min((r.unit_price for r in priced), default=None)
    lowest_priced_titles = tuple(sorted({_text(r.title) for r in priced
                                         if r.unit_price == lowest_priced})) if priced else ()
    # 未绑定静态目录的行（例如白银店实拍的运动鞋、彩虹店的锦旗）同样是未知行：
    # 它可能比已知行更便宜，不能因为静态目录没有它就被排除在最低价之外。
    unknown_rows = [r for r in rows if r.availability in ("unresolved", "limit_unknown")
                    or (r.title is not None and r.product is None)]
    available = [r for r in priced if r.availability == "available"]
    lowest_available = min((r.unit_price for r in available), default=None)
    titles = (tuple(sorted({_text(r.title) for r in available
                            if r.unit_price == lowest_available}))
              if lowest_available is not None else ())
    # 单价下限是 1：已知可兑最低价一旦到 1，未知行只可能并列、不可能更低。
    floor = min((r.unit_price for r in rows if r.unit_price is not None), default=None)
    if lowest_available is not None and lowest_available <= 1:
        reason = "absolute_floor_unknown_rows_can_only_tie" if unknown_rows else "ok"
    elif lowest_available is None:
        reason, titles = "no_available_ordinary_row", ()
    elif page_issues:
        reason, lowest_available, titles = "trailing_row_without_price_anchor", None, ()
    elif any(r.unit_price is None for r in unknown_rows):
        reason, lowest_available, titles = "unbound_or_unpriced_row", None, ()
    elif any(r.unit_price < lowest_available for r in unknown_rows):
        # 未知行比已绑定行更便宜：必须先把它绑定进目录，才能谈最低价。
        reason, lowest_available, titles = "unknown_row_cheaper_than_bound", None, ()
    else:
        reason = "unknown_rows_only_tie"
    # 目录完整与「可核最低价」是两件独立的事：整段目录连续到底（complete=True）
    # 之后仍可能每一行都未绑定/未核价、未知行比已绑定行更便宜、或全部已售罄，
    # 这时最低可购价是「未知」而不是 0/1。报价状态必须跟着最低价结论走：complete
    # 只说明目录本身没漏行，不能顺手宣布分档已确认（历史事故：complete 原样传进
    # confirmed，对外报 ranking_confirmed=True 而 lowest_available_ordinary=None）。
    ranking_confirmed = bool(confirmed and lowest_available is not None)
    return HoofQuote(
        shop=shop, currency=HOOF_CURRENCY[shop], active_tab=shop,
        currency_verified=True, icon_scores=scores, balance=balance, rows=rows,
        lowest_priced_ordinary=lowest_priced, lowest_priced_titles=lowest_priced_titles,
        lowest_available_ordinary=lowest_available, lowest_available_titles=titles,
        ranking_reason=reason, price_floor=floor,
        scroll_thumb=thumb, top_edge=top, bottom_edge=bottom,
        frame=frame, frame_sha256=frame_sha256, catalog_complete=complete,
        ranking_confirmed=ranking_confirmed, body_blocks=body, overlaps=tuple(overlaps))


def _viewport(rows):
    return {(_text(r.title) if r.title else None, r.unit_price, r.limit_kind,
             r.limit_value, r.anchor_y) for r in rows}


def _witnesses(before, after):
    """相邻两帧的同商品重叠：标题+单价+限额一致且各出现一次才计入。"""
    left, right = {}, {}
    for rows, book in ((before, left), (after, right)):
        for row in rows:
            if (row.title and row.unit_price is not None
                    and row.limit_kind not in ("unknown", "sold_out")
                    and row.availability != "unresolved"):
                book.setdefault((_text(row.title), row.unit_price,
                                 row.limit_kind, row.limit_value), []).append(row)
    return [dict(identity=key, before_anchor=book[0].anchor_y, after_anchor=right[key][0].anchor_y,
                 shift=round(right[key][0].anchor_y - book[0].anchor_y, 3))
            for key, book in left.items()
            if len(book) == len(right.get(key, ())) == 1]


def _merge(quotes):
    """合并各帧行；同一标题的截断副本让位给唯一完整行，两处都完整则保留并阻断。"""
    order, merged = [], {}
    for quote in quotes:
        for row in quote.rows:
            key = (_text(row.title) if row.title else None, row.unit_price,
                   row.limit_kind, row.limit_value)
            if key not in merged:
                merged[key] = row
                order.append(key)
            elif row.availability == "sold_out":
                merged[key] = row
    complete_by_title = {}
    for key in order:
        row = merged[key]
        if row.title and row.availability in ("available", "sold_out"):
            complete_by_title.setdefault(_text(row.title), []).append(key)
    dropped = set()
    for key in order:
        row = merged[key]
        if not row.title or row.availability not in ("unresolved", "limit_unknown"):
            continue
        if len(complete_by_title.get(_text(row.title), ())) == 1:
            dropped.add(key)
    return tuple(merged[key] for key in order if key not in dropped)


def _row_pitch(rows):
    """同一帧内的最小行距；用它判断一次翻页有没有可能跨过整行。"""
    ys = sorted({r.anchor_y for r in rows if r.title and r.unit_price is not None})
    gaps = [round(second - first, 3) for first, second in zip(ys, ys[1:])]
    return min([gap for gap in gaps if gap > 1], default=None)


def _step_verified(shifts, pitch, stationary):
    """一次翻页算不算连续：位移一致、方向向上，且不超过一行的行距。

    超过一行行距时，中间可能有整行从未出现在任何一帧里，因此不能算连续。
    """
    if stationary:
        return True
    if not shifts or pitch is None:
        return False
    reach = pitch + 2
    return -reach <= min(shifts) and max(shifts) <= -1 and max(shifts) - min(shifts) <= 2


def read_hoof_catalog(frames, *, shop, ocr_saved_frame):
    """按拍摄顺序读整段翻页原帧，合并可见行并逐对审计重叠。

    连续性判据比源采集更严：除逐对同商品同价同限额见证外，还要求单步位移
    不超过该帧最小行距（超过就可能整行跳过，从未出现在任何帧里）。三店的
    源 catalog 都记为 captured_overlap_unverified，原因是主体 OCR 漏价导致
    见证行不可用；补读恢复价格后重叠可重新核算，本模块按自己的证据判定。
    """
    quotes = [read_hoof_quote(frame, shop=shop, ocr_saved_frame=ocr_saved_frame)
              for frame in frames]
    if not quotes:
        raise ShopSubmitError("缺少蹄铁目录原帧")
    if len({quote.balance for quote in quotes}) != 1:
        raise ShopSubmitError("同一目录各帧余额不一致")
    overlaps = []
    for before, after in zip(quotes, quotes[1:]):
        witnesses = _witnesses(before.rows, after.rows)
        shifts = [item["shift"] for item in witnesses]
        # 末页连续两帧滑块与整屏一致＝原采集的 bottom_stable 证据，按同一段处理。
        stationary = (before.scroll_thumb == after.scroll_thumb
                      and before.scroll_thumb is not None
                      and _viewport(before.rows) == _viewport(after.rows))
        overlaps.append(dict(before=before.frame, after=after.frame, witnesses=witnesses,
                             pitch=_row_pitch(before.rows), scrolled=bool(shifts),
                             stationary=stationary,
                             verified=_step_verified(shifts, _row_pitch(before.rows),
                                                     stationary)))
    page_issues = () if quotes[-1].bottom_edge else (("row", "catalog_bottom_unverified"),)
    complete = bool(quotes[0].top_edge and quotes[-1].bottom_edge and overlaps
                    and len(overlaps) == len(quotes) - 1
                    and all(item["verified"] for item in overlaps))
    return _compose(
        shop=shop, scores=quotes[0].icon_scores, balance=quotes[0].balance,
        rows=_merge(quotes), page_issues=page_issues,
        thumb=quotes[-1].scroll_thumb, top=quotes[0].top_edge,
        bottom=quotes[-1].bottom_edge, frame=quotes[0].frame,
        frame_sha256=quotes[0].frame_sha256, body=quotes[-1].body_blocks,
        # complete 只是「整段目录证据齐」；它同时作为 confirmed 的候选前提，但
        # _compose 还要再看最低可购价是否真的核出来了，才决定 ranking_confirmed。
        complete=complete, confirmed=complete, overlaps=tuple(overlaps))


@dataclass(frozen=True)
class HoofProductQuote:
    quote: HoofQuote
    selection: object
    product: str
    currency: str
    can_submit: bool = False


def read_hoof_product_quote(frame, *, shop, product, ocr_saved_frame):
    """单商品报价：先核店与币种，再走正式行选择（含绿色按钮与余额校验）。"""
    quote = read_hoof_quote(frame, shop=shop, ocr_saved_frame=ocr_saved_frame)
    hits = [row for row in quote.rows if row.product == product]
    if len(hits) != 1:
        raise ShopSubmitError("当前帧该商品行不唯一或未绑定")
    row = hits[0]
    selection = read_product_selection(
        frame, shop=shop, product=product, ocr_saved_frame=ocr_saved_frame,
        body_blocks=quote.body_blocks)
    if (selection.unit_price, selection.limit_kind, selection.limit_value,
            selection.balance) != (row.unit_price, row.limit_kind, row.limit_value,
                                   quote.balance):
        raise ShopSubmitError("报价行与正式行选择结果不一致")
    return HoofProductQuote(quote=quote, selection=selection, product=product,
                            currency=quote.currency)


def _local_ocr():
    """离线只读 OCR：只处理保存帧，不连设备（与 _debug 入口同一条路径）。"""
    from maa.tasker import Tasker
    from legend_saved_ocr import SavedCatalogOCR

    Tasker._set_api_properties()
    Tasker.set_log_dir("")
    Tasker.set_save_draw(False)
    Tasker.set_save_on_error(False)
    return SavedCatalogOCR(REPO_ROOT / "MaaUma/assets/resource")


def main():
    import argparse
    import json
    from dataclasses import asdict

    parser = argparse.ArgumentParser(description="蹄铁店普通常驻项只读报价（零设备）")
    parser.add_argument("--shop", choices=HOOF_SHOPS, required=True)
    parser.add_argument("--frame", type=Path, nargs="+", required=True)
    parser.add_argument("--product", help="只报该商品并跑正式行选择")
    parser.add_argument("--ocr", choices=("local", "server"), default="local")
    args = parser.parse_args()
    payload = dict(shop=args.shop, device_inputs=0, payment_inputs=0)
    try:
        if args.ocr == "local":
            read = _local_ocr().ocr_saved_frame
        else:
            import nav_lib
            read = nav_lib.ocr_saved_frame
        frames = [path.resolve(strict=True) for path in args.frame]
        if args.product:
            if len(frames) != 1:
                raise ShopSubmitError("单商品报价只接受一张帧")
            result = read_hoof_product_quote(frames[0], shop=args.shop,
                                             product=args.product, ocr_saved_frame=read)
            payload.update(status="quoted", quote=asdict(result.quote),
                           selection=asdict(result.selection), product=result.product)
        else:
            quote = (read_hoof_quote(frames[0], shop=args.shop, ocr_saved_frame=read)
                     if len(frames) == 1 else
                     read_hoof_catalog(frames, shop=args.shop, ocr_saved_frame=read))
            payload.update(status="quoted", quote=asdict(quote))
    except (ShopSubmitError, OSError, ValueError) as exc:
        payload.update(status="refused", reason=str(exc))
        print(json.dumps(payload, ensure_ascii=False), flush=True)
        return 2
    payload["quote"].pop("body_blocks", None)
    payload["frames"] = [_rel(path) for path in args.frame]
    print(json.dumps(payload, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
