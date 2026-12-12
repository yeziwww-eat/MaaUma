"""已取证巡演目录文字；不把完成文字或零计时当作原批次领取凭证。"""
from dataclasses import dataclass
import unicodedata

VENUE_NAMES = {
    "札幌賽場": "sapporo", "函館賽場": "hakodate", "盛岡賽場": "morioka",
    "新潟賽場": "niigata", "福島賽場": "fukushima", "中山賽場": "nakayama",
    "東京賽場": "tokyo", "船橋賽場": "funabashi", "大井賽場": "oi",
    "川崎賽場": "kawasaki", "中京賽場": "chukyo", "京都賽場": "kyoto",
    "阪神賽場": "hanshin", "小倉賽場": "kokura",
}


def normalized(text):
    return "".join(unicodedata.normalize("NFKC", text).split()).replace("国", "國").replace("赛", "賽").replace("复", "複")


def exact(blocks, label, threshold=.9):
    return [b for b in blocks if normalized(b.get("text", "")) == label
            and b.get("score", 0) >= threshold]


def require_heading(blocks, label):
    if len(exact(blocks, label)) != 1:
        raise ValueError("巡演目录标题未核实")


@dataclass(frozen=True)
class TourSlotListing:
    slot: int
    label: str  # empty / completion_shown / unknown；不等于可开始或可领取。


@dataclass(frozen=True)
class TourVenueListing:
    venue_id: str
    title: str
    row: int
    column: int
    # 可用性、已完成和完整顺序均未从文字推断。


SLOT_ROWS = ((470, 700), (700, 855), (855, 1000))


def read_hub_slot(index, blocks):
    empty = exact(blocks, "請選擇巡演")
    completed = [b for b in blocks if normalized(b.get("text", "")).rstrip("/!") == "巡演完成"
                 and b.get("score", 0) >= .9]
    if len(empty) > 1 or len(completed) > 1 or (empty and completed):
        raise ValueError("巡演槽位文字重复或矛盾")
    return TourSlotListing(index, "empty" if empty else "completion_shown" if completed else "unknown")


def read_hub_slots(header, body):
    require_heading(header, "全國巡演")
    return tuple(read_hub_slot(index, [b for b in body if top <= b["box"][1] < bottom])
                 for index, (top, bottom) in enumerate(SLOT_ROWS, 1))


def read_visible_venues(header, body):
    require_heading(header, "選擇賽場")
    rows = []
    seen = set()
    for block in body:
        title = normalized(block.get("text", ""))
        if title not in VENUE_NAMES:
            if title.endswith("賽場"):
                raise ValueError("场地名称尚未适配")
            continue
        x, y, w, h = block["box"]
        if block.get("score", 0) < .9 or not (170 <= x < 660 and 660 <= y and y+h <= 1000):
            raise ValueError("场地文字未准确读取或不在已取证区域")
        row = next((i for i,(top,bottom) in enumerate(((660,750),(800,895),(945,1000)),1)
                    if top <= y and y+h <= bottom), None)
        column = 1 if x < 370 else 2
        if row is None or title in seen or any((r.row,r.column)==(row,column) for r in rows):
            raise ValueError("场地位置不完整或重复")
        seen.add(title)
        rows.append(TourVenueListing(VENUE_NAMES[title],title,row,column))
    if not rows:
        raise ValueError("没有准确读到可见场地")
    return tuple(sorted(rows,key=lambda item:(item.row,item.column)))
