"""已取证转蛋券商品的局部OCR；只读目录，不创建兑换计划/凭证。"""
from dataclasses import dataclass
import math
import re
import unicodedata

TICKET_NAMES = {
    "培育賽馬娘轉蛋券": "character_gacha_ticket",
    "支援卡片轉蛋券": "support_gacha_ticket",
}


def _text(value):
    return "".join(unicodedata.normalize("NFKC", value).split()).replace("兑", "兌").replace("换", "換").replace("赛", "賽")


def _valid_score(block):
    score = block.get("score")
    return type(score) in (int, float) and math.isfinite(score) and 0.9 <= score <= 1.0


def _valid_box(block, roi):
    box = block.get("box")
    if type(box) not in (tuple, list) or len(box) != 4:
        return False
    if any(type(v) not in (int, float) or not math.isfinite(v) for v in box):
        return False
    x, y, w, h = box
    rx, ry, rw, rh = roi
    return w > 0 and h > 0 and rx <= x and ry <= y and x + w <= rx + rw and y + h <= ry + rh


def read_number(blocks):
    non_empty = [b for b in blocks if b.get("text", "").strip()]
    values = [_text(b["text"]) for b in non_empty]
    if (len(values) != 1 or any(not _valid_score(b) for b in non_empty)
            or re.fullmatch(r"(?:0|[1-9][0-9]*|[1-9][0-9]{0,2}(?:,[0-9]{3})+)", values[0]) is None):
        raise ValueError("商店数字未准确读取")
    return int(values[0].replace(",", ""))


def read_limit(blocks):
    non_empty = [b for b in blocks if b.get("text", "").strip()]
    values = [_text(b["text"]) for b in non_empty]
    if len(values) != 1 or any(not _valid_score(b) for b in non_empty):
        raise ValueError("兑换次数文字未准确读取")
    text = values[0]
    if text == "已兌換":
        return "sold_out", None
    for pattern, kind in ((r"本月還剩([0-9]+)次", "monthly_remaining"),
                          (r"還剩([0-9]+)次", "remaining_unspecified"),
                          (r"每次兌換最多(0|[1-9][0-9]*|[1-9][0-9]{0,2}(?:,[0-9]{3})+)個", "per_exchange_max")):
        match = re.fullmatch(pattern, text)
        if match:
            return kind, int(match.group(1).replace(",", ""))
    raise ValueError("未适配的兑换限额文字")


@dataclass(frozen=True)
class TicketListing:
    product: str
    title: str
    unit_price: int
    limit_kind: str
    limit_value: int | None


@dataclass(frozen=True)
class ShopListing:
    product: str
    title: str
    category: str
    unit_price: int | None
    limit_kind: str
    limit_value: int | None
    extra: str | None = None


CLOVER_OTHER_NAMES = {
    "金幣": ("coins", "currency_item"),
    "鬧鐘": ("alarm_clock", "consumable_item"),
}

CRYSTAL_TABS = {
    "rainbow": ("彩虹結晶片", "彩虹開放結晶", "rainbow_release_crystal", (130, 468, 140, 40)),
    "gold": ("黃金結晶片", "黃金開放結晶", "gold_release_crystal", (470, 468, 140, 40)),
}


def read_crystal_listings(frame, *, ocr_saved_frame, tab="rainbow"):
    """只读结晶片商店（彩虹/黄金开放结晶）；只返回单次兑换上限，不宣称月总限额。"""
    if tab not in CRYSTAL_TABS:
        raise ValueError("未适配的结晶片标签")
    tab_label, item_title, product, _tab_roi = CRYSTAL_TABS[tab]
    heading = ocr_saved_frame(frame, (5, 4, 90, 50), scale=3)
    if not any(_text(b.get("text", "")) == "商店" and b.get("score", 0) >= .9 for b in heading):
        raise ValueError("未核实商店页")
    title_blocks = ocr_saved_frame(frame, (145, 540, 160, 40), scale=3)
    hits = [b for b in title_blocks if _text(b.get("text", "")) == item_title and b.get("score", 0) >= .9]
    if len(hits) != 1:
        raise ValueError("未核实当前结晶片商品名称")
    price = read_number(ocr_saved_frame(frame, (260, 582, 80, 38), scale=4))
    kind, value = read_limit(ocr_saved_frame(frame, (260, 612, 260, 40), scale=4))
    return (ShopListing(product, item_title, "crystal_fragment", price, kind, value, extra=tab_label),)


def read_clover_extra_listings(frame, *, ocr_saved_frame):
    """只读四叶草商店除转蛋券外的已取证商品（金币、闹钟）。"""
    heading = ocr_saved_frame(frame, (5, 4, 90, 50), scale=3)
    if not any(_text(b.get("text", "")) == "商店" and _valid_score(b) for b in heading):
        raise ValueError("未核实商店页")
    names_roi = (140, 460, 415, 535)
    names = ocr_saved_frame(frame, names_roi, scale=3)
    for b in names:
        if b.get("text", "").strip() and not _valid_box(b, names_roi):
            raise ValueError("商店商品框坐标越界")
    rows = []
    for title, (product, category) in CLOVER_OTHER_NAMES.items():
        hits = [b for b in names if _text(b.get("text", "")) == title and _valid_score(b)]
        if not hits:
            continue
        if len(hits) != 1:
            raise ValueError("同一商品条目重复")
        y = round(hits[0]["box"][1])
        if y < 0 or y + 67 + 37 > 995:
            continue
        price = read_number(ocr_saved_frame(frame, (260, y + 33, 120, 38), scale=4))
        kind, value = read_limit(ocr_saved_frame(frame, (260, y + 67, 275, 37), scale=4))
        rows.append(ShopListing(product, title, category, price, kind, value))
    return tuple(rows)


def read_goddess_statue_listings(frame, *, ocr_saved_frame):
    """只读女神像商店可见碎片条目；右侧递增价格不硬编码映射，仅记录剩余次数。"""
    heading = ocr_saved_frame(frame, (5, 4, 90, 50), scale=3)
    if not any(_text(b.get("text", "")) == "商店" and _valid_score(b) for b in heading):
        raise ValueError("未核实商店页")
    rows_roi = (140, 460, 415, 560)
    rows_raw = ocr_saved_frame(frame, rows_roi, scale=3)
    for b in rows_raw:
        if b.get("text", "").strip() and not _valid_box(b, rows_roi):
            raise ValueError("女神像商品框坐标越界")
    shards = [
        b for b in rows_raw
        if _valid_score(b) and _text(b.get("text", "")).endswith("的碎片")
    ]
    seen_titles = set()
    for item in shards:
        title = _text(item["text"])
        if title in seen_titles:
            raise ValueError("女神像同屏商品条目重复")
        seen_titles.add(title)
    rows = []
    for item in sorted(shards, key=lambda b: b["box"][1]):
        title = _text(item["text"])
        y = round(item["box"][1])
        if y < 0 or y + 65 + 38 > 1015:
            continue
        kind, value = read_limit(ocr_saved_frame(frame, (260, y + 65, 130, 38), scale=4))
        rows.append(ShopListing(title, title, "goddess_statue", None, kind, value))
    return tuple(rows)


def read_ticket_listings(frame, *, ocr_saved_frame, layout="friend"):
    """只适配已取证商店列表布局；不核实币种、月份、月总限额或可兑换性。"""
    if layout not in ("friend", "clover", "hoof"):
        raise ValueError("未适配的商品行布局")
    price_dy, price_h, limit_dy, limit_h = {
        "friend": (36, 42, 72, 45), "clover": (33, 38, 67, 37),
        "hoof": (33, 38, 67, 37),
    }[layout]
    heading = ocr_saved_frame(frame, (5, 4, 90, 50), scale=3)
    if not any(_text(b.get("text", "")) == "商店" and b.get("score", 0) >= .9 for b in heading):
        raise ValueError("未核实商店页")
    names = ocr_saved_frame(frame, (140, 460, 415, 535), scale=3)
    rows = []
    for title, product in TICKET_NAMES.items():
        hits = [b for b in names if _text(b.get("text", "")) == title and b.get("score", 0) >= .9]
        if not hits:
            continue
        if len(hits) != 1:
            raise ValueError("同一商品条目重复")
        y = round(hits[0]["box"][1])
        if y + limit_dy + limit_h > 995:
            continue  # 不读取底部截断条目的价格或限额。
        price = read_number(ocr_saved_frame(frame, (260, y+price_dy, 120, price_h), scale=4))
        kind, value = read_limit(ocr_saved_frame(frame, (260, y+limit_dy, 275, limit_h), scale=4))
        rows.append(TicketListing(product, title, price, kind, value))
    return tuple(rows)
