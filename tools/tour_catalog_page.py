"""从巡演目录保存帧核实两列完整卡片与滚动条。"""
from dataclasses import dataclass

if __package__:
    from .nationwide_tour import Venue
    from .tour_catalog_ocr import VENUE_NAMES, exact, normalized
    from .tour_live_adapters import _checked, _utc
else:
    from nationwide_tour import Venue
    from tour_catalog_ocr import VENUE_NAMES, exact, normalized
    from tour_live_adapters import _checked, _utc


HEADER = (5, 5, 125, 50)
LIST_TOP, LIST_BOTTOM = 616, 1028
CARD_HALF_HEIGHT, ROW_PITCH = 63, 144
CATALOG_SCROLL = (600, 920, 600, 818)
CATALOG_SCROLL_MS = 800
# 文字区域、卡片底色采样位置、圆角侧边
COLUMNS = ((174, 327, 347, 350), (509, 662, 682, 686))


@dataclass(frozen=True)
class TourCatalogGeometry:
    track: tuple[int, int]
    thumb: tuple[int, int]
    row_centers: tuple[float, ...]


@dataclass(frozen=True)
class TourCatalogPage:
    """同帧按行排列的完整卡片，以及已核实的首尾与翻页依据。"""
    frame: str
    venues: tuple[Venue, ...]
    at_top: bool
    at_bottom: bool
    scroll: tuple[int, int, int, int] | None = None
    geometry: TourCatalogGeometry | None = None


def _runs(np, mask):
    bounds = np.flatnonzero(np.diff(np.r_[False, mask, False])) + LIST_TOP
    return [(int(start), int(end)) for start, end in zip(bounds[::2], bounds[1::2])]


def _scrollbar(np, rgb):
    stripe = np.median(rgb[LIST_TOP:LIST_BOTTOM, 699:702], axis=1)
    thumb_mask = np.max(np.abs(stripe - (123, 121, 140)), axis=1) <= 4
    track_mask = np.max(np.abs(stripe - (211, 210, 217)), axis=1) <= 6
    thumbs, tracks = _runs(np, thumb_mask), _runs(np, track_mask | thumb_mask)
    if len(thumbs) != 1 or not tracks:
        return None
    thumb_start, thumb_end = thumbs[0]
    start, end = tracks[0][0], tracks[-1][1]
    # 圆角交界可有少量抗锯齿像素。缺段或滑块超出轨道均待核实。
    joints = ((prev[1], after[0]) for prev, after in zip(tracks, tracks[1:]))
    if (abs(start - 632) > 3 or abs(end - 1013) > 3 or thumb_end - thumb_start < 12
            or any(right - left > 4 or not (left == thumb_end or right == thumb_start)
                   for left, right in joints)):
        return None
    return (start, end), (thumb_start, thumb_end)


def _complete_centers(np, rgb, inner, edge):
    contrast = rgb[LIST_TOP:LIST_BOTTOM, inner] - rgb[LIST_TOP:LIST_BOTTOM, edge]
    runs = _runs(np, np.all((14 <= contrast) & (contrast <= 48), axis=1))
    centers = []
    for start, end in runs:
        if start == LIST_TOP or end == LIST_BOTTOM or end - start <= 2:
            continue
        if not 108 <= end - start <= 119:
            return None
        center = (start + end) / 2
        if LIST_TOP + CARD_HALF_HEIGHT <= center <= LIST_BOTTOM - CARD_HALF_HEIGHT:
            centers.append(center)
    return centers


def _row_centers(np, rgb, at_top, at_bottom):
    left, right = (_complete_centers(np, rgb, inner, edge) for _, _, inner, edge in COLUMNS)
    if not left or right is None or len(left) != len(right):
        return None
    if any(abs(a - b) > 3 for a, b in zip(left, right)):
        return None
    centers = tuple((a + b) / 2 for a, b in zip(left, right))
    if any(abs(b - a - ROW_PITCH) > 3 for a, b in zip(centers, centers[1:])):
        return None
    first, last = centers[0], centers[-1]
    if at_top:
        if abs(first - (LIST_TOP + 80)) > 6:
            return None
    elif first - ROW_PITCH >= LIST_TOP + CARD_HALF_HEIGHT:
        return None
    if at_bottom:
        if abs(last - (LIST_BOTTOM - 86)) > 6:
            return None
    elif last + ROW_PITCH <= LIST_BOTTOM - CARD_HALF_HEIGHT:
        return None
    return centers


def _card_availability(np, rgb, x, y):
    patch = rgb[y - 24:y + 24, x - 8:x + 8]
    for available, color in ((True, (255, 255, 255)), (False, (162, 159, 164))):
        if np.mean(np.max(np.abs(patch - color), axis=2) <= 8) >= .95:
            return available
    return None


def _title_in_row(blocks, x, y):
    hits = []
    for block in blocks:
        left, top, width, height = block["box"]
        if x + 15 <= left and left + width <= x + 151 and abs(top + height / 2 - y) <= 8:
            hits.append(block)
    if len(hits) == 1 and hits[0]["score"] >= .9:
        return normalized(hits[0]["text"])
    return None


def read_page(frame, *, observed_at, ocr_saved_frame) -> TourCatalogPage | None:
    """使用同一原图的目录标题、卡片侧边与底色、卡片 OCR 和滚动条。"""
    import numpy as np
    from PIL import Image

    try:
        _utc(observed_at)
        header = _checked(ocr_saved_frame(frame, HEADER, scale=3), minimum_score=0)
        if len(exact(header, "選擇賽場")) != 1:
            return None
        with Image.open(frame) as image:
            if image.size != (720, 1280):
                return None
            rgb = np.asarray(image.convert("RGB"), dtype=np.int16)
        bar = _scrollbar(np, rgb)
        if bar is None:
            return None
        track, thumb = bar
        at_top = thumb[0] - track[0] <= 4
        at_bottom = track[1] - thumb[1] <= 4
        centers = _row_centers(np, rgb, at_top, at_bottom)
        if centers is None:
            return None

        columns = [_checked(ocr_saved_frame(frame, (x, 621, 171, 407), scale=3),
                            minimum_score=0) for x, *_ in COLUMNS]
        venues = []
        seen = set()
        for center in centers:
            y = round(center)
            for (x, color_x, _, _), blocks in zip(COLUMNS, columns):
                title = _title_in_row(blocks, x, y)
                if title is None:
                    focused = _checked(ocr_saved_frame(frame, (x + 16, y - 23, 132, 46), scale=4),
                                       minimum_score=0)
                    title = _title_in_row(focused, x, y)
                venue_id = VENUE_NAMES.get(title)
                available = _card_availability(np, rgb, color_x, y)
                if venue_id is None or venue_id in seen or available is None:
                    return None
                seen.add(venue_id)
                venues.append(Venue(venue_id, available))
    except (OSError, ValueError):
        return None
    return TourCatalogPage(frame, tuple(venues), at_top, at_bottom,
                           None if at_bottom else CATALOG_SCROLL,
                           TourCatalogGeometry(track, thumb, centers))


def physical_overlap(previous, current, count):
    """相邻两帧相同卡片须向上移动，位移须与实际滑块移动一致。"""
    first, second = previous.geometry, current.geometry
    rows = count // 2
    thumb_height = first.thumb[1] - first.thumb[0]
    next_thumb_height = second.thumb[1] - second.thumb[0]
    delta = second.thumb[0] - first.thumb[0]
    if (not 0 < rows <= min(len(first.row_centers), len(second.row_centers))
            or count % 2 or delta <= 0 or thumb_height <= 0
            or any(abs(a - b) > 3 for a, b in zip(first.track, second.track))
            or abs(thumb_height - next_thumb_height) > 3):
        return False
    # 滑块高度对应名单视口高度，将滑块移动换算成卡片移动。
    expected = delta * (LIST_BOTTOM - LIST_TOP) / thumb_height
    return all(before > after and abs((before - after) - expected) <= 10
               for before, after in zip(first.row_centers[-rows:], second.row_centers[:rows]))
