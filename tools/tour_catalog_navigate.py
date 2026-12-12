"""主页→巡演空位→可见场地，只读目录；不选择场地、开始、缩时或领取。"""
from dataclasses import asdict
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
import uuid

try:
    from .tour_catalog_ocr import SLOT_ROWS, exact, read_visible_venues
    from .tour_live_adapters import BODY, FULL, _utc, hub_observation, inspect_tour_hub_blocks
except ImportError:
    from tour_catalog_ocr import SLOT_ROWS, exact, read_visible_venues
    from tour_live_adapters import BODY, FULL, _utc, hub_observation, inspect_tour_hub_blocks


def observe_catalog_frame(frame, *, observed_at, ocr_saved_frame):
    """只读一张保存帧；时间来自采集方，没有截图、点击或补时。"""
    read = ocr_saved_frame
    header = read(frame, (5,5,125,50), scale=3)
    if exact(header, "全國巡演"):
        body = read(frame, BODY, scale=3)
        slots = inspect_tour_hub_blocks(header, body, read(frame, FULL, scale=2),
                                        observed_at, partial=True)
        return "hub", hub_observation(frame, observed_at, slots)
    if exact(header, "選擇賽場"):
        venues = read_visible_venues(header, read(frame, (10,250,700,745), scale=2))
        return "venues", {"venues": [asdict(v) for v in venues], "evidence": str(frame),
                          "observed_at": _utc(observed_at).isoformat(), "catalog_complete": False,
                          "roster_complete": False, "availability_verified": False,
                          "started": False, "claimed": False}
    return "unknown", None


class TourCatalogNavigation:
    def __init__(self, nav, directory, *, reserved=(), rotation=False, clock=None):
        self.nav, self.directory = nav, Path(directory)
        self.expected = None
        self.observation = None
        self.slot = None
        self.reserved = frozenset(reserved)
        self.hub_observation = None
        self.rotation = rotation
        self.clock = clock if clock is not None else lambda: datetime.now(timezone.utc)

    def capture(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        frame = str(self.directory / (uuid.uuid4().hex + ".png"))
        observed_at = _utc(self.clock())
        if self.nav.shot(frame) is not True:
            raise ValueError("巡演截图失败")
        return frame, observed_at, lru_cache(maxsize=None)(self.nav.ocr_saved_frame)

    def advance_once(self):
        if self.observation is not None:
            return "catalog_ready"
        frame, observed_at, read = self.capture()
        if self.rotation and exact(read(frame, (5, 5, 125, 50), scale=3), "選擇賽場"):
            if self.expected != "venues" or self.hub_observation is None:
                raise ValueError("轮换目录缺少本次大厅空槽入口")
            self.observation = dict(evidence=frame, observed_at=observed_at.isoformat(),
                                    hub=self.hub_observation)
            return "catalog_ready"
        page, observation = observe_catalog_frame(frame, observed_at=observed_at, ocr_saved_frame=read)
        if page == "venues":
            if self.expected not in (None,"venues"):
                raise ValueError("未到预期巡演目录")
            self.observation = dict(observation, hub=self.hub_observation)
            return "catalog_ready"
        if page == "hub":
            if self.expected not in (None,"hub"):
                raise ValueError("未离开巡演目录，不重复点击空位")
            self.hub_observation = observation
            if self.rotation:
                slots = observation["rotation_slots"]
                if slots is None or "empty" not in slots:
                    return "no_capacity"
            if any(row["blocked"] for row in observation["slots"]):
                raise ValueError("大厅存在冲突或受限槽位，暂停目录导航")
            empty = next((row["slot"] for row in observation["slots"] if row["status"] == "empty"
                          and row["slot"] not in self.reserved
                          and self.slot in (None, row["slot"])), None)
            if empty is None:
                raise ValueError("没有核实空位；保留既有巡演，不领取或替换")
            self.slot = empty
            top,bottom=SLOT_ROWS[empty-1]
            body=read(frame, BODY, scale=3)
            hits=exact([b for b in body if top<=b["box"][1]<bottom],"請選擇巡演")
            self.expected="venues"
            self.nav.tap_box(hits[0],"只查看巡演空位目录",wait=3)
            return "venues"
        entry=read(frame,(275,1080,125,85),scale=4)
        home=read(frame,(300,1225,110,50),scale=2)
        hits=exact(entry,"全國巡演",.85)
        if len(hits)==1 and exact(home,"主頁面",.85):
            if self.expected is not None:
                raise ValueError("未离开主页，不重复点击巡演入口")
            self.expected="hub"
            self.nav.tap_box(hits[0],"只读全国巡演目录",wait=3)
            return "hub"
        return "waiting"


def main():
    import argparse
    import json
    import time
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inspect",action="store_true",help="只到场地目录，不选择或开始")
    args=parser.parse_args()
    if not args.inspect:
        parser.print_help()
        return 0
    try:
        from . import nav_lib
        from .device_lease import DeviceLease
        from .daily_race_probe import require_paused_idle
        from .webui.run_via_api import call
    except ImportError:
        import nav_lib
        from device_lease import DeviceLease
        from daily_race_probe import require_paused_idle
        from webui.run_via_api import call
    root=Path(__file__).resolve().parents[1]/"_research/feature-evidence/tour_catalog"
    with DeviceLease():
        route=TourCatalogNavigation(nav_lib,root)
        for _ in range(10):
            require_paused_idle(call("/api/state"))
            status=route.advance_once()
            if status=="catalog_ready":
                print(json.dumps(route.observation,ensure_ascii=False),flush=True)
                return 0
            if status=="waiting":time.sleep(1)
        raise ValueError("巡演目录观察超时；不恢复或重复派发")


if __name__=="__main__":raise SystemExit(main())
