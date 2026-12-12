"""Four-leaf clover source-frame validation for this isolated preview."""
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import numpy as np
from PIL import Image

from bounded_shop_preview_session import block_for, center
import stationary_proof
from daily_home_start import verify_home_start
from monthly_shop_navigate import ENTRY, HOOF_ENTRY, HOME_SHOP_ROI
from monthly_shop_ocr import _text, _valid_box, read_limit, read_number
from nav_lib import gem_screen, spend_guard
from shop_catalog_rows import read_catalog_rows
from shop_product_selection import BALANCE, BODY
from story_catalog_ocr import line_text
from story_dialogs import identify_dialog

# 目录商品名与顺序：只固定「标题 + 先后」，不含量价、配置、截图或账本；
# 现场每行的读取结果（标题/售价/上限）仍由 catalog_rows 从当前原帧逐行复算。
# 这 48 行按现场 21 页原帧逐行核过；其中「天皇賞(秋)」「JBC短途賽」两行是该轮 15 页
# 扫描未复读出、由原帧重读补齐的。清单随包分发，运行时不再读任何未打包的审核档。
CATALOG_TITLES = (
    "培育賽馬娘轉蛋券",  # 00
    "支援卡片轉蛋券",  # 01
    "金幣",  # 02
    "鬧鐘",  # 03
    "乾勁UP甜點",  # 04
    "晴天娃娃",  # 05
    "雨天娃娃",  # 06
    "內側閘位抽籤球",  # 07
    "外側閘位抽籤球",  # 08
    "短距離運動鞋",  # 09
    "一哩運動鞋",  # 10
    "中距離運動鞋",  # 11
    "長距離運動鞋",  # 12
    "沙地運動鞋",  # 13
    "二月S優勝錦旗",  # 14
    "高松宮紀念優勝錦旗",  # 15
    "大阪盃優勝錦旗",  # 16
    "櫻花賞優勝錦旗",  # 17
    "皋月賞優勝錦旗",  # 18
    "天皇賞(春)優勝錦旗",  # 19
    "NHK一哩C優勝錦旗",  # 20
    "維多利亞一哩賽優勝錦旗",  # 21
    "奧克斯優勝錦旗",  # 22
    "日本打比優勝錦旗",  # 23
    "安田紀念優勝錦旗",  # 24
    "寶塚紀念優勝錦旗",  # 25
    "短途跑者S優勝錦旗",  # 26
    "秋華賞優勝錦旗",  # 27
    "菊花賞優勝錦旗",  # 28
    "天皇賞(秋)優勝錦旗",  # 29
    "一哩CS優勝錦旗",  # 30
    "伊麗莎白女王盃優勝錦旗",  # 31
    "日本盃優勝錦旗",  # 32
    "日本冠軍盃優勝錦旗",  # 33
    "阪神JF優勝錦旗",  # 34
    "朝日盃FS優勝錦旗",  # 35
    "有馬紀念優勝錦旗",  # 36
    "希望S優勝錦旗",  # 37
    "日本沙地打比優勝錦旗",  # 38
    "JBC短途賽優勝錦旗",  # 39
    "JBC經典賽優勝錦旗",  # 40
    "JBC女士經典賽優勝錦旗",  # 41
    "帝王賞優勝錦旗",  # 42
    "東京大賞典優勝錦旗",  # 43
    "川崎紀念優勝錦旗",  # 44
    "全日本新手級優駿優勝錦旗",  # 45
    "柏紀念優勝錦旗",  # 46
    "一哩CS南部盃優勝錦旗",  # 47
)
# 清单本身的摘要：日后候选换清单必须换这个 pin，改字/换序都会立刻对不上。
CATALOG_TITLES_SHA256 = "97b59742fe7dfcb0fc046e57a5ab5e88d70cf603bc18bbf4e4de1f2b18286348"
# 顶栏专用币图标：43×33 已核裁片随包分发，只带这一块区域。
# 原全屏参考帧（live347）仍按摘要钉在出处里，但运行时不再读它、也不回退全帧。
CLOVER_ASSET_DIR = (Path(__file__).resolve().parents[1]
                    / "MaaUma/assets/templates/shop_clover_currency")
CLOVER_ICON = (487, 9, 530, 42)
CLOVER_ICON_SIZE = (CLOVER_ICON[2] - CLOVER_ICON[0], CLOVER_ICON[3] - CLOVER_ICON[1])
CLOVER_ICON_ASSET = ("clover_icon.png",
                     "ef682dcf512f7b2ac78dd42ec43b0bf402b3862afe243d4106c035c251c3cdc5", 2296)
CLOVER_MAX_SCORE = 8.0
SKU, TITLE = "shoes_sprint", "短距離運動鞋"
SHOP, CURRENCY = "clover", "clover_token"
TICKETS = {"培育賽馬娘轉蛋券", "支援卡片轉蛋券"}
HEADING, BACK = (5, 4, 90, 50), (30, 1050, 110, 60)
MODAL = (280, 302, 165, 56)
VIEW_TOP, VIEW_BOTTOM = 484, 1012
# 标题行墨迹：文字是深灰/黑，面板是浅色，取 RGB 最小值判墨。
INK, CLIP_WINDOW, CLIP_GAP, CLIP_MIN = 150, 26, 2, 3


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def digest(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def clover_icon_patch(raw, name):
    """解码一份 43×33 校准资产：只核尺寸，不做缩放或颜色变换。

    参数是「已经核过大小与摘要的同一份字节」，不是资产路径：校验与解码必须绑定
    同一份 raw，核过的 PNG 字节就是拿来比币种的字节。旧实现先核全屏参考帧摘要、
    再按同一路径第二次打开解码，两次读取之间被替换时核的是 A、用的是 B；这里解码
    同一份 raw，不再碰文件系统，也不再有「缺资产就回退全屏原图」的分支。
    """
    try:
        with Image.open(BytesIO(raw), formats=("PNG",)) as image:
            require(image.size == CLOVER_ICON_SIZE, f"四叶草币种校准资产尺寸不符：{name}")
            patch = np.asarray(image.convert("RGB"), dtype=np.int16)
    except OSError as exc:
        raise ValueError(f"四叶草币种校准资产不可读：{name}") from exc
    require(patch.shape == (CLOVER_ICON_SIZE[1], CLOVER_ICON_SIZE[0], 3),
            f"四叶草币种校准资产解码尺寸不符：{name}")
    return patch


def clover_icon_score(rgb):
    """同店参考裁片得 0.0，其它专用币 ≥39；8.0 留容差且拒绝任何非四叶草币。"""
    name, expected, size = CLOVER_ICON_ASSET
    path = CLOVER_ASSET_DIR / name
    require(path.is_file() and not path.is_symlink(), "四叶草币种校准资产缺失")
    raw = path.read_bytes()
    require(len(raw) == size and sha256(raw).hexdigest() == expected,
            "四叶草币种校准资产摘要变化")
    patch = clover_icon_patch(raw, name)
    left, top, right, bottom = CLOVER_ICON
    return float(np.abs(rgb[top:bottom, left:right] - patch).mean())


def catalog_titles():
    """审核后的目录商品名与顺序：只出标题，摘要 pin 守住这份清单本身。"""
    raw = "\n".join(CATALOG_TITLES).encode("utf-8")
    require(len(set(CATALOG_TITLES)) == len(CATALOG_TITLES)
            and sha256(raw).hexdigest() == CATALOG_TITLES_SHA256,
            "目录商品清单或其摘要变化")
    return [_text(title) for title in CATALOG_TITLES]


def pixels(path):
    with Image.open(path, formats=("PNG",)) as image:
        require(image.size == (720, 1280), "只接受 720×1280 原 PNG")
        return np.asarray(image.convert("RGB"), dtype=np.int16)


def ink_columns(rgb, box, x0, x1):
    """标题块横向带上 [x0,x1) 的墨迹列（只用原帧像素）。"""
    _, y0, _, h = box
    top, bottom = int(round(y0)), int(round(y0 + h))
    if bottom <= top or x1 <= x0:
        return np.zeros(0, dtype=np.int64)
    return (np.asarray(rgb[top:bottom, x0:x1], dtype=np.int16).min(axis=2) < INK).sum(axis=0)


def clipped_leading_ink(rgb, box):
    """证明标题块左沿切进了本行首字的同一笔画；返回被切区域 (left, right)。

    不使用任何商品名清单：只看原帧里块左沿左侧一格字宽内、与块左沿横向
    相连的墨迹列。被切到的连续墨迹列数（块左沿到笔画之间的间隙不算）
    少于 CLIP_MIN 时只当反锯齿。
    """
    edge, _, _, _ = box
    edge = int(round(edge))
    start = max(0, edge - CLIP_WINDOW)
    column = ink_columns(rgb, box, start, edge)
    if not column.size:
        return None
    found = np.where(column > 0)[0]
    if not found.size:
        return None
    right = int(found[-1])
    if edge - (start + right) - 1 > CLIP_GAP:
        return None
    left = right
    while left and column[left - 1] > 0:
        left -= 1
    run = column[left:right + 1]
    # run 是连续墨迹列，run.size 即真正被切掉的列数；不计块左沿前的间隙。
    if run.size < CLIP_MIN or int(run.sum()) < 8 or int(run.max()) < 2:
        return None
    return start + left, edge - 1


def title_cells(rgb, box, x0, x1):
    """同一标题行在 [x0,x1) 内的墨迹列分段；一段即一格字。"""
    column = ink_columns(rgb, box, x0, x1)
    cells, start = [], None
    for index, value in enumerate(column > 0):
        if value and start is None:
            start = index
        elif not value and start is not None:
            cells.append((x0 + start, x0 + index - 1))
            start = None
    if start is not None:
        cells.append((x0 + start, x1 - 1))
    return tuple(cells)


def reread_roi(row, cut):
    rects = [b.box for b in row.name_blocks]
    x = max(142, int(min(b[0] for b in rects)) - 8)
    if cut is not None:
        # 被切的那一格必须整格落在重读框内。
        x = max(142, min(x, cut[0] - 8))
    top = max(466, int(min(b[1] for b in rects)) - 6)
    end_x = min(532, int(max(b[0] + b[2] for b in rects)) + 12)
    end_y = min(997, int(max(b[1] + b[3] for b in rects)) + 6)
    return (x, top, end_x - x, end_y - top)


def leading_cell(known, observed, cut, body, rgb, line):
    """BODY 标题首字被切时，判断第二次独立识别是否被几何支持。

    known: BODY 已核实的标题；observed: 重读整串；cut: 被切的墨迹列；
    body: BODY 标题块；line: 重读的同一行块。全部成立才返回完整标题：
    1. 重读整串是 known 的严格后缀延长，且只多出首字一格；
    2. 重读框完整覆盖被切的这一格，该格是延长区内唯一墨迹、且左沿正好
       落在被切的墨迹列上（多出的字必须占据被切掉的那一格）；
    3. 重读框右沿与 BODY 框右沿一致（同一行尾，不是别处的文字）。
    """
    if not observed.endswith(known) or len(observed) - len(known) != 1:
        return None
    body_left, fresh_left = int(round(body.box[0])), int(line["box"][0])
    if fresh_left > cut[0]:
        return None
    cells = title_cells(rgb, body.box, fresh_left, body_left)
    if len(cells) != 1 or cells[0][0] != cut[0]:
        return None
    if abs((line["box"][0] + line["box"][2]) - (body.box[0] + body.box[2])) > 3:
        return None
    return observed


def reread_title(row, frame, read, rgb, cut, known):
    """同一行标题的第二次独立识别；读不出或证据不足时保持原判（宁缺毋滥）。"""
    roi = reread_roi(row, cut)
    body = min(row.name_blocks, key=lambda b: b.box[0])
    seen = {}
    for scale in (4, 3):
        try:
            blocks = read(frame, roi, scale=scale)
            observed = _text(line_text(blocks, roi))
        except ValueError:
            continue
        if not observed:
            continue
        if known is None:
            if row.title_text is None or observed == _text(row.title_text):
                return observed
            continue
        if observed == known:
            return known
        line = [b for b in blocks if b.get("text", "").strip()]
        if cut is not None and len(line) == 1:
            seen[scale] = (observed, line[0])
    if known is None or cut is None or len(seen) != 2:
        return known
    values = {observed for observed, _ in seen.values()}
    if len(values) != 1:
        return known
    observed = values.pop()
    for _, line in seen.values():
        if leading_cell(known, observed, cut, body, rgb, line) != observed:
            return known
    return observed


def clear_screen(frame, read):
    blocks = read(frame, (0, 0, 720, 1280), scale=1)
    labels = "".join(_text(b["text"]) for b in blocks)
    require(blocks and not gem_screen(blocks) and spend_guard(blocks)[0] == "ok"
            and identify_dialog(frame) != "connection_error"
            and not any(label in labels for label in
                        ("確認兌換", "日期已變更", "繼續競賽", "是否繼續")),
            "原帧页面或弹窗未通过检查")


def category_point(frame, read):
    clear_screen(frame, read)
    block_for(read, frame, HEADING, "商店", scale=3)
    block_for(read, frame, ENTRY["friend"][1], ENTRY["friend"][0], scale=3)
    block_for(read, frame, (475, 515, 170, 37), ENTRY["trainer"][0], scale=3)
    block_for(read, frame, HOOF_ENTRY[1], HOOF_ENTRY[0], scale=3)
    label, roi = ENTRY[SHOP]
    return tuple(center(block_for(read, frame, roi, label, scale=3)))


def home_point(frame, read):
    clear_screen(frame, read)
    require(verify_home_start(frame, read), "初始帧须为已核实主页或商店分类")
    x, _ = center(block_for(read, frame, HOME_SHOP_ROI, "商店", scale=3))
    require(210 <= x <= 280, "主页商店坐标越界")
    return x, 1097


@dataclass(frozen=True)
class Frame:
    path: Path
    sha256: str
    captured_at: str
    started: float

    def require_unchanged(self):
        require(digest(self.path) == self.sha256, f"原 PNG 发生变化：{self.path.name}")

    def record(self):
        return {"path": str(self.path), "sha256": self.sha256, "captured_at": self.captured_at}


@dataclass(frozen=True)
class Page:
    frame: Frame
    rgba: np.ndarray
    thumb: tuple
    balance: int

    @property
    def viewport(self):
        return self.rgba[VIEW_TOP:VIEW_BOTTOM, 35:685]

    @property
    def top(self):
        return self.thumb[0] == 486

    @property
    def bottom(self):
        return self.thumb[1] == 1011

    def stationary(self, other):
        """同一目录位置：滚动条与余额逐帧精确相等，位置差由 stationary_proof 测位移判定。"""
        return stationary_proof.same_position(self, other)

    def record(self):
        return {**self.frame.record(), "thumb": self.thumb, "balance": self.balance,
                "viewport_sha256": sha256(self.viewport.tobytes()).hexdigest()}


def inspect_page(frame, read):
    frame.require_unchanged()
    rgb = pixels(frame.path)
    clear_screen(frame.path, read)
    block_for(read, frame.path, HEADING, "商店", scale=3)
    block_for(read, frame.path, BACK, "返回", scale=3)
    require(not any(_text(b["text"]) == "確認兌換"
                    for b in read(frame.path, MODAL, scale=3)), "已出现预览弹窗")
    require(clover_icon_score(rgb) <= CLOVER_MAX_SCORE, "四叶草币种不符")
    marks = np.where(rgb[486:1012, 701].max(axis=1) < 190)[0] + 486
    require(30 <= len(marks) <= 90 and marks[-1] - marks[0] + 1 == len(marks),
            "目录滚动条缺少唯一滑块")
    balance = read(frame.path, BALANCE, scale=4)
    require(all(not b["text"].strip() or _valid_box(b, BALANCE) for b in balance),
            "顶栏余额坐标越界")
    frame.require_unchanged()
    return Page(frame, rgb, (int(marks[0]), int(marks[-1])), read_number(balance))


def overlap(before, after, direction):
    """Measure supported content overlap and independent scrollbar movement."""
    require(before.balance == after.balance, "四叶草实际余额变化")
    left, right = (before, after) if direction == "bottom" else (after, before)
    bar_delta = right.thumb[0] - left.thumb[0]
    require(bar_delta > 0 and right.thumb[1] > left.thumb[1], "滚动条方向未核实")
    a, b = (page.rgba[478:1017, 35:685:3] for page in (left, right))
    expected = bar_delta * 12.4
    low, high = max(1, round(expected) - 35), min(len(a) - 18, round(expected) + 35)
    require(low <= high, "相邻视口缺足够重叠")
    scores = sorted((float(np.abs(a[d:] - b[:-d]).mean()), d) for d in range(low, high + 1))
    score, shift = scores[0]
    rival = min((v for v, d in scores if abs(shift - d) > 2), default=999)
    require(score <= 8 and rival >= score + 2 and np.std(a[shift:]) >= 15,
            f"相邻视口重叠未核实（位移 {shift}px，误差 {score:.2f}）")
    return {"direction": direction, "shift": shift, "overlap_px": len(a) - shift,
            "error": round(score, 4), "before": before.frame.sha256, "after": after.frame.sha256}


def recover_fields(row, frame, read, rgb=None):
    y = round(row.anchor_block.cy)
    title = _text(row.title_text or "") if row.title_verified else None
    cut = None
    if title is not None and row.name_blocks and rgb is not None:
        cut = clipped_leading_ink(rgb, min(row.name_blocks, key=lambda b: b.box[0]).box)
    if row.name_blocks and (title is None or cut is not None):
        # BODY 未核实标题，或已核实但块左沿切进首字：按原帧几何重读同一行。
        # 切字时的采用口径见 leading_cell：整串延长一格 + 该格墨迹唯一 +
        # 重读框整格覆盖并与 BODY 框同尾，三者缺一即保持原判（冲突照旧拒绝）。
        title = reread_title(row, frame, read, rgb, cut, title)
    price = row.unit_price if row.price_verified else None
    if price is None:
        roi = (265, max(465, y - 16), 80, 32)
        for scale, only_rec in ((4, False), (4, True), (3, False), (3, True)):
            try:
                price = read_number(read(frame, roi, scale=scale, only_rec=only_rec))
            except ValueError:
                continue
            break
    kind, limit = row.limit_kind, row.limit_value
    if kind == "unknown" and 930 <= y < 975:
        roi = (140, 930, 396, 106)
        blocks = [b for b in read(frame, roi, scale=4) if 245 <= b["box"][0] <= 385
                  and 24 <= b["box"][1] + b["box"][3] / 2 - y <= 46]
        try:
            kind, limit = read_limit(blocks)
        except ValueError:
            pass
    return title, price, (kind, limit) if kind != "unknown" else None


def page_rows(page, read):
    page.frame.require_unchanged()
    frame = page.frame.path
    parsed = read_catalog_rows(read(frame, BODY, scale=3))
    require(parsed.rows and all(row.anchor_block.score >= .9 for row in parsed.rows),
            "目录缺少可信价格行锚点")
    output = [(row.anchor_block.cy, recover_fields(row, frame, read, page.rgba))
              for row in parsed.rows]
    page.frame.require_unchanged()
    return output


def catalog_rows(pages, links, read):
    """Resolve every scrolling-position row with OCR of the current PNGs."""
    require(len(pages) >= 3 and len(links) == len(pages) - 1
            and pages[0].top and pages[-1].bottom, "目录缺少首尾与连续重叠")
    groups, positions = [], []
    offset = 0
    for index, page in enumerate(pages):
        if index:
            link = links[index - 1]
            require(link["before"] == pages[index - 1].frame.sha256
                    and link["after"] == page.frame.sha256 and link["direction"] == "bottom",
                    "目录相邻帧顺序或摘要不符")
            offset += link["shift"]
        positions.append((offset, page))
        for y, fields in page_rows(page, read):
            world = offset + y
            matching = [group for group in groups if abs(group["y"] - world) <= 10]
            require(len(matching) <= 1, "目录相邻帧行身份重叠")
            if not matching:
                matching = [{"y": world, "observations": []}]
                groups.extend(matching)
            matching[0]["observations"].append((page.frame.sha256, fields))
    rows = []
    last_y = None
    for group in sorted(groups, key=lambda group: group["y"]):
        y, observations = group["y"], group["observations"]
        require(last_y is None or 118 <= y - last_y <= 151,
                f"目录行间距不连续：{last_y} → {y}")
        last_y = y
        if all(row[0] is None for _, row in observations):
            for page_offset, page in positions:
                anchor = round(y - page_offset)
                if not 975 <= anchor <= 1011:
                    continue
                # The verified overlap binds a bottom-cropped row to its continuation.
                roi = (145, anchor - 74, 380, 55)
                try:
                    title = _text(line_text(read(page.frame.path, roi, scale=4), roi))
                    block_for(read, page.frame.path, (150, anchor - 15, 70, 30), "所需", scale=4)
                except ValueError:
                    continue
                if title:
                    page.frame.require_unchanged()
                    observations.append((page.frame.sha256, (title, None, None)))
        fields = [{row[i] for _, row in observations if row[i] is not None} for i in range(3)]
        require(all(len(values) == 1 for values in fields), f"目录有未决或冲突行：{observations}")
        title, price, (kind, limit) = (next(iter(values)) for values in fields)
        require(type(price) is int and price > 0, "目录存在未核实售价")
        rows.append(dict(title=title, price=price, kind=kind, limit=limit, y=round(y, 2),
                         frames=sorted({sha for sha, _ in observations})))
    require([row["title"] for row in rows] == catalog_titles(),
            "现场目录商品或顺序与本隔离范围不符")
    return rows


def lowest_shoe(rows, balance):
    available = [row for row in rows if row["title"] not in TICKETS
                 and row["kind"] != "sold_out" and type(row["limit"]) is int and row["limit"] > 0]
    require(available, "缺在售普通常驻项")
    lowest = min(row["price"] for row in available)
    tied = sorted(row["title"] for row in available if row["price"] == lowest)
    target = [row for row in available if row["title"] == TITLE]
    require(TITLE in tied and len(target) == 1, "当前最低价并列规则无法选择短距離運動鞋")
    row = target[0]
    require((row["price"], row["kind"], row["limit"]) == (4, "per_exchange_max", 9999)
            and balance >= row["price"], "鞋报价、单次上限或四叶草余额超出本次许可")
    return {"sku": SKU, "title": TITLE, "shop": SHOP, "currency": CURRENCY,
            "quantity_requested": 1, "price": lowest, "ties": tied, "balance": balance,
            "limit_kind": row["kind"], "limit": row["limit"], "position": row["y"]}


def read_shoe(page, read):
    """Use the same verified row/green button geometry as the formal list selector."""
    page.frame.require_unchanged()
    rows = read_catalog_rows(read(page.frame.path, BODY, scale=3)).rows
    matches = [row for row in rows if _text(row.title_text or "") == TITLE]
    require(len(matches) == 1, "当前新帧未见唯一鞋行")
    row = matches[0]
    y = round(row.anchor_block.cy)
    require(row.title_verified and row.price_verified
            and (row.unit_price, row.limit_kind, row.limit_value) == (4, "per_exchange_max", 9999)
            and page.balance >= row.unit_price and 515 <= y <= 965,
            "鞋行报价、余额、单次上限或可见位置未核实")
    for x, dy in ((568, -7), (650, -7), (568, 7), (650, 7)):
        r, g, b = page.rgba[y + dy, x]
        require(90 <= r <= 205 and 160 <= g <= 255 and b <= 100 and g - r >= 35,
                "鞋行绿色预览按钮未核实")
    require(min(page.rgba[y, 545]) >= 205 and min(page.rgba[y, 678]) >= 205,
            "鞋行按钮边界或遮罩未核实")
    page.frame.require_unchanged()
    return dict(sku=SKU, title=TITLE, shop=SHOP, currency=CURRENCY, point=(611, y),
                price=row.unit_price, limit_kind=row.limit_kind, limit=row.limit_value, balance=page.balance)


def preview_point(page, read, target, offset):
    row = read_shoe(page, read)
    require(all(row[key] == target[key] for key in
                ("sku", "shop", "title", "currency", "price", "limit_kind", "limit", "balance"))
            and abs(row["point"][1] + offset - target["position"]) <= 12,
            "当前鞋行、报价、余额或目录位置与快照不符")
    return row["point"]
