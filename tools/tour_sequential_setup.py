"""Current-catalog preparation support for the isolated sequential acceptance."""
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from tour_sequential_acceptance import ROOT, digest, read_json, require
from tools import tour_prepare, tour_rotation, tour_setup_navigate, tour_setup_ocr
from tools.tour_catalog_ocr import VENUE_NAMES, exact, normalized
from tools.tour_catalog_page import COLUMNS, physical_overlap, read_page

EVIDENCE = ROOT / "_debug/tour-fukushima-live-prepare-20261208"
FUKUSHIMA_TITLE = "【福島賽場】迷你演唱會"
FRAME_WINDOW = tour_rotation.ROTATION_FRAME_WINDOW


def verify_preparation_files():
    from device_lease import DEFAULT_LOCK

    live = EVIDENCE / "live"
    result = read_json(EVIDENCE / "result.json")
    exit_receipt = read_json(EVIDENCE / "parent-exit.json")
    lease = read_json(EVIDENCE / "final-post-exit-lease.json")
    require(exit_receipt["rc"] == exit_receipt["python_rc"] == result["rc"] == 0
            and exit_receipt["pid"] == result["parent_pid"] == 29228
            and not exit_receipt["matching"] and lease["pid"] != exit_receipt["pid"]
            and lease["released"] is True and Path(lease["lock"]) == DEFAULT_LOCK
            and datetime.fromisoformat(exit_receipt["checked_at"])
            <= datetime.fromisoformat(lease["acquired_at"]) <= datetime.fromisoformat(lease["released_at"]),
            "前任退出与独立标准租约回执不符")

    def bind(frame, sha):
        frame = Path(frame)
        require(frame.parent == live and frame.resolve(strict=True) == frame and digest(frame) == sha,
                f"旧准备截图摘要或路径不符：{frame.name}")
        return frame

    import json
    events = [json.loads(line) for line in (live / "events.jsonl").read_text(encoding="utf8").splitlines()]
    chain = ("input_intent", "input_permit", "native_input_started", "native_input_receipt")
    rows = [row for row in events if row["event"] in chain]
    captures = {Path(row["path"]): row for row in events if row["event"] == "frame"}
    require(len(rows) == 25 * len(chain), "旧准备原生动作数不符")
    actions = {}
    for index in range(0, len(rows), len(chain)):
        group = rows[index:index+len(chain)]
        action = group[0]["action"]
        frame = bind(action["frame"], action["sha256"])
        require(tuple(row["event"] for row in group) == chain
                and all(row["action"] == action and row["pid"] == result["parent_pid"] for row in group)
                and group[-1]["succeeded"] is True
                and action["sha256"] == captures[frame]["sha256"]
                and 0 <= (datetime.fromisoformat(captures[frame]["captured_at"])
                          - datetime.fromisoformat(action["time"])).total_seconds() < 3
                and action["key"] not in actions,
                f"旧准备原生许可或回执不符：{frame.name}")
        actions[action["key"]] = action
    saved = result["fukushima_evidence"]
    require(len(saved) == 17, "缺福島准备及返回原帧")
    for record in saved.values():
        frame = bind(record["frame"], record["sha256"])
        require(captures[frame]["sha256"] == record["sha256"]
                and 0 <= (datetime.fromisoformat(captures[frame]["captured_at"])
                          - datetime.fromisoformat(record["observed_at"])).total_seconds() < 3, "旧准备采集回执不符")
    catalog_file = EVIDENCE / "current-catalog.json"
    catalog = read_json(catalog_file)
    require(Path(result["catalog_file"]) == catalog_file and digest(catalog_file) == result["catalog_sha256"]
            and catalog["pages"] == result["catalog_pages"] and len(catalog["pages"]) == 6
            and len(catalog["venues"]) == 14 and catalog["slot"] == result["slot"],
            "旧完整目录来源不符")
    for record in catalog["pages"]:
        bind(record["page"]["frame"], record["sha256"])
    return result, catalog, actions, captures


def read_catalog_page(frame, *, observed_at, ocr_saved_frame):
    def read(path, roi, *, scale):
        rows = ocr_saved_frame(path, roi, scale=scale)
        if scale != 4 or roi[2:] != (132, 46):
            return rows
        if any(normalized(row["text"]) in VENUE_NAMES and row["score"] >= .9 for row in rows):
            return rows
        focused = ocr_saved_frame(path, roi, scale=2)
        if len(focused) == 1 and normalized(focused[0]["text"]) in VENUE_NAMES:
            return focused
        return rows

    return read_page(frame, observed_at=observed_at, ocr_saved_frame=read)


class FrameCatalogSetup(tour_setup_navigate.TourSetupNavigation):
    """Reopen the current catalog and match each page before choosing a card."""

    def __init__(self, *args, catalog_rows, clock, **kwargs):
        super().__init__(*args, **kwargs)
        self.catalog_rows = catalog_rows
        self.clock = clock

    def advance_once(self):
        if self.expected is not None:
            return super().advance_once()
        previous = None
        for row in self.catalog_rows:
            observed = self.clock()
            frame = self.nav.fresh()
            read = self.nav.ocr_saved_frame
            page = read_catalog_page(frame, observed_at=observed, ocr_saved_frame=read)
            saved = row["page"]
            require(page is not None and page.at_top == saved["at_top"]
                    and page.at_bottom == saved["at_bottom"]
                    and [asdict(venue) for venue in page.venues] == saved["venues"],
                    "重进目录的场地、可用状态或页面边界与本轮完整目录不符")
            if previous is not None:
                require(physical_overlap(previous, page, len(row["overlap"])),
                        "重进目录缺少相邻完整卡片的物理重叠")
            for index, venue in enumerate(page.venues):
                if venue.venue_id != self.venue:
                    continue
                require(venue.available, "本轮计划场地已不可用")
                x = COLUMNS[index % 2][0]
                y = round(page.geometry.row_centers[index // 2])
                target = exact(read(frame, (x + 16, y - 23, 132, 46), scale=4), self.venue_name)
                if not target:
                    target = exact(read(frame, (x + 16, y - 23, 132, 46), scale=2), self.venue_name)
                require(len(target) == 1, "同帧完整场地卡片名称不唯一")
                self.expected = "detail"
                self.nav.tap_box(target[0], f"查看{self.venue_name}选项", wait=2)
                return "detail"

            require(page.scroll is not None, "本轮完整目录未找到计划场地")
            sha = digest(frame)

            def permit():
                return (self.nav.guard() is True and self.nav.frame == frame
                        and observed <= self.clock() < observed + FRAME_WINDOW and digest(frame) == sha)

            require(self.nav.nav.swipe_checked(page.scroll, before_input=permit) is True,
                    "重进目录原生翻页未确认，保留原准备停点")
            previous = page
        require(False, "未定位本轮计划场地")


@contextmanager
def preparation_scope(clock, rotation_source):
    """Attach only within this isolated process after the original source is verified."""
    def setup(*args, **kwargs):
        return FrameCatalogSetup(*args, catalog_rows=rotation_source(), clock=clock, **kwargs)

    with ExitStack() as stack:
        stack.enter_context(patch.object(tour_setup_ocr, "_VERIFIED_CATALOG_TITLES",
                                       tour_setup_ocr._VERIFIED_CATALOG_TITLES | {FUKUSHIMA_TITLE}))
        stack.enter_context(patch.object(tour_setup_navigate, "_VERIFIED_CATALOG_TITLES",
                                       tour_setup_ocr._VERIFIED_CATALOG_TITLES))
        for module in (tour_prepare, tour_rotation):
            stack.enter_context(patch.object(module, "PREPARABLE_VENUES",
                                           module.PREPARABLE_VENUES | {"fukushima"}))
        stack.enter_context(patch.object(tour_prepare, "TourSetupNavigation", setup))
        yield
