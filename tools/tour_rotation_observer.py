"""归档后在父 Engine 独占会话内读取当前巡演目录。"""
from dataclasses import asdict
from datetime import datetime, timedelta
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

if __package__:
    from .daily_race_plan import game_day
    from .nationwide_tour import Venue, TourObservation
    from .tour_catalog_navigate import TourCatalogNavigation, observe_catalog_frame
    from .tour_catalog_ocr import VENUE_NAMES, exact
    from .tour_catalog_page import (
        HEADER, TourCatalogGeometry, TourCatalogPage, physical_overlap, read_page,
    )
    from .tour_hub_ocr import read_hub_body
    from .tour_live_adapters import BODY, FULL, TourLiveAdapter, _checked, _fixed_hub_shorten_control, _utc
    from .tour_rotation import ROTATION_FRAME_WINDOW, RotationObservation
    from .tour_route import verify_tour_state_request
    from .tour_submit import TourSubmitError
    from .tour_verified_source import _write_source
else:
    from daily_race_plan import game_day
    from nationwide_tour import Venue, TourObservation
    from tour_catalog_navigate import TourCatalogNavigation, observe_catalog_frame
    from tour_catalog_ocr import VENUE_NAMES, exact
    from tour_catalog_page import (
        HEADER, TourCatalogGeometry, TourCatalogPage, physical_overlap, read_page,
    )
    from tour_hub_ocr import read_hub_body
    from tour_live_adapters import BODY, FULL, TourLiveAdapter, _checked, _fixed_hub_shorten_control, _utc
    from tour_rotation import ROTATION_FRAME_WINDOW, RotationObservation
    from tour_route import verify_tour_state_request
    from tour_submit import TourSubmitError
    from tour_verified_source import _write_source


MAX_CATALOG_PAGES = 8
# 六页实测首尾大厅 56.904s，最多八页另含主页入口；全程仍要求相邻帧连续。
ROTATION_SESSION_WINDOW = timedelta(minutes=2)
CATALOG_BACK = (30, 1050, 110, 60)


class _RotationNav:
    def __init__(self, nav, directory, *, guard, serial_owner, clock):
        self.nav, self.clock = nav, clock
        self.safety = TourLiveAdapter(self, directory, guard=guard,
                                      serial_owner=serial_owner, clock=clock)
        self._read = lru_cache(maxsize=None)(nav.ocr_saved_frame)
        self.frame = self.frame_digest = None
        self.captured_at = self.started_at = self.checked_at = None

    @property
    def deadline(self):
        return self.started_at + ROTATION_SESSION_WINDOW

    def _check_time(self, now):
        if self.started_at is None:
            self.started_at = now
        if self.checked_at is not None and now < self.checked_at:
            raise TourSubmitError("巡演观察时钟倒退")
        if game_day(now) != game_day(self.started_at):
            raise TourSubmitError("巡演观察跨游戏日")
        if now >= self.deadline:
            raise TourSubmitError("巡演整轮观察超过期限")
        self.checked_at = now

    def begin_capture(self):
        self.safety._ready()
        observed_at = _utc(self.clock())
        self._check_time(observed_at)
        if (self.captured_at is not None
                and not self.captured_at < observed_at < self.captured_at + ROTATION_FRAME_WINDOW):
            raise TourSubmitError("巡演相邻截图时间不连续")
        self.captured_at = observed_at
        return observed_at

    def shot(self, frame):
        self._read.cache_clear()
        self.frame = self.frame_digest = None
        if self.nav.shot(frame) is not True or not Path(frame).is_file():
            return False
        self.frame = frame
        self.frame_digest = sha256(Path(frame).read_bytes()).digest()
        return True

    def ocr_saved_frame(self, frame, roi, scale=1):
        if roi == BODY and scale == 3:
            return read_hub_body(frame, ocr_saved_frame=self._read)
        return self._read(frame, roi, scale=scale)

    def ready(self):
        self.safety._ready()
        now = _utc(self.clock())
        self._check_time(now)
        if not self.captured_at <= now < self.captured_at + ROTATION_FRAME_WINDOW:
            raise TourSubmitError("巡演当前帧已过期")
        return True

    def check_current_frame(self):
        header = self.ocr_saved_frame(self.frame, HEADER, scale=3)
        hub_read = len(exact(header, "全國巡演")) == 1
        self.safety._safe(self.frame, hub_read=hub_read)
        blocks = self.ocr_saved_frame(self.frame, FULL, scale=2)
        if hub_read:
            blocks = [block for block in blocks if not _fixed_hub_shorten_control(block)]
        if self.nav.spend_guard(blocks)[0] != "ok" or self.nav.gem_screen(blocks):
            raise TourSubmitError("巡演目录导航消费闸拒绝")
        self.verify_current_frame()

    def verify_current_frame(self):
        if sha256(Path(self.frame).read_bytes()).digest() != self.frame_digest:
            raise TourSubmitError("巡演当前帧内容已变化")
        return self.ready()

    def tap_box(self, block, why, *, wait):
        _checked([block], minimum_score=.85)
        self.check_current_frame()
        if self.nav.tap_box_checked(block, why, wait=wait, before_input=self.verify_current_frame) is not True:
            raise TourSubmitError("巡演目录导航输入未核实")

    def scroll(self, gesture):
        if (type(gesture) is not tuple or len(gesture) != 4
                or any(type(value) is not int for value in gesture)):
            raise TourSubmitError("巡演目录缺经核实的翻页手势")
        x1, y1, x2, y2 = gesture
        if not (0 < x1 == x2 < 720 and 0 < y2 < y1 < 1280):
            raise TourSubmitError("巡演目录翻页手势超出范围")
        self.check_current_frame()
        if self.nav.swipe_checked(gesture, before_input=self.verify_current_frame) is not True:
            raise TourSubmitError("巡演目录翻页输入未核实")


def _merge_page(venues, page, frame, previous):
    if (type(page) is not TourCatalogPage or page.frame != frame
            or type(page.at_top) is not bool
            or type(page.at_bottom) is not bool or type(page.venues) is not tuple
            or not page.venues or any(type(v) is not Venue
                or v.venue_id not in VENUE_NAMES.values() or type(v.available) is not bool
                or (v.completed is not None and type(v.completed) is not bool) for v in page.venues)):
        raise TourSubmitError("巡演目录页缺同帧场地身份、明确可用状态或页边界")
    ids = tuple(v.venue_id for v in page.venues)
    if len(set(ids)) != len(ids):
        raise TourSubmitError("同一巡演目录页场地重复")
    if (page.at_top != (previous is None)
            or type(page.geometry) is not TourCatalogGeometry
            or len(page.geometry.row_centers) * 2 != len(ids)):
        return None
    if previous is None:
        return page.venues

    previous_ids = tuple(v.venue_id for v in previous.venues)
    overlap = next((count for count in range(min(len(previous_ids), len(ids)), 0, -1)
                    if previous_ids[-count:] == ids[:count]), 0)
    if not overlap or (overlap == len(ids) and not page.at_bottom):
        return None
    if (previous.venues[-overlap:] != page.venues[:overlap]
            or set(ids[overlap:]).intersection(v.venue_id for v in venues)):
        raise TourSubmitError("巡演目录翻页重叠状态冲突或场地重复")
    if not physical_overlap(previous, page, overlap):
        return None
    return venues + page.venues[overlap:]


def observe_tour_rotation(predecessor, *, state_root, nav, directory,
                          guard, serial_owner, clock, read_page=read_page):
    """持设备串行许可时采集当期证据，只做目录导航。

    read_page(frame, *, observed_at, ocr_saved_frame) -> TourCatalogPage | None。
    页读取器只读该帧；截图、翻页、返回及时间由本观察器控制。
    """
    if not callable(read_page):
        return None
    if not callable(guard) or not all(callable(getattr(nav, name, None))
                                      for name in ("tap_box_checked", "swipe_checked")):
        raise TourSubmitError("巡演轮换缺少父串行门禁或原生输入复核")
    prior = verify_tour_state_request(state_root, predecessor)
    if prior.job.state != "completed" or _utc(clock()) < prior.job.updated_at:
        raise TourSubmitError("巡演现场观察要求已归档的原请求")

    directory = Path(directory).resolve() / predecessor.ledger_id / uuid4().hex
    io = _RotationNav(nav, directory, guard=guard, serial_owner=serial_owner, clock=clock)
    route = TourCatalogNavigation(io, directory, rotation=True, clock=io.begin_capture)
    for _ in range(3):
        status = route.advance_once()
        if status == "catalog_ready":
            break
        if status in ("waiting", "no_capacity"):
            return None
    else:
        return None

    first_hub = route.hub_observation
    frame = route.observation["evidence"]
    captured_at = datetime.fromisoformat(route.observation["observed_at"])
    venues, pages, previous = (), [], None
    for index in range(MAX_CATALOG_PAGES):
        if len(exact(io.ocr_saved_frame(frame, HEADER, scale=3), "選擇賽場")) != 1:
            return None
        io.ready()
        page = read_page(frame, observed_at=captured_at, ocr_saved_frame=io.ocr_saved_frame)
        if page is None:
            return None
        merged = _merge_page(venues, page, frame, previous)
        if merged is None:
            return None
        overlap = len(page.venues) - (len(merged) - len(venues))
        pages.append(dict(page=asdict(page), observed_at=captured_at.isoformat(),
                          overlap=[v.venue_id for v in page.venues[:overlap]]))
        venues, previous = merged, page
        if page.at_bottom:
            back = exact(_checked(io.ocr_saved_frame(frame, CATALOG_BACK, scale=3),
                                  minimum_score=0), "返回")
            if page.scroll is not None or len(back) != 1:
                return None
            io.tap_box(back[0], "巡演轮换目录返回大厅", wait=3)
            break
        if index == MAX_CATALOG_PAGES - 1:
            return None
        io.scroll(page.scroll)
        frame, captured_at, _ = route.capture()

    frame, captured_at, read = route.capture()
    if len(exact(read(frame, HEADER, scale=3), "全國巡演")) != 1:
        return None
    _, hub = observe_catalog_frame(frame, observed_at=captured_at, ocr_saved_frame=read)
    if hub["rotation_slots"] is None:
        return None
    if (hub["rotation_slots"] != first_hub["rotation_slots"]
            or [row["status"] for row in hub["slots"]] !=
               [row["status"] for row in first_hub["slots"]]):
        raise TourSubmitError("巡演返回大厅后未核实原三槽状态")

    io.check_current_frame()
    evidence = directory / "rotation.json"
    _write_source(evidence, dict(predecessor=asdict(predecessor), slot=route.slot,
                                 first_hub=first_hub, pages=pages, final_hub=hub))
    io.verify_current_frame()
    slots = hub["rotation_slots"]
    return RotationObservation(predecessor, TourObservation(
        venues=venues, confirmed=True, evidence=str(evidence), active_count=slots.count("occupied")),
        captured_at, min(io.deadline, captured_at + ROTATION_FRAME_WINDOW), True, slots,
        requires_verified_setup=True)
