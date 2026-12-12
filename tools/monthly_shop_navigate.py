"""按已取证文字进入月度商店，只到商品列表；不选择商品或兑换。

调用方全程持DeviceLease。店铺归属来自本次分类点击，不能从通用“商店”标题恢复。
"""
import argparse
import json
from pathlib import Path
import time
import uuid
from dataclasses import asdict

try:
    from .monthly_shop_ocr import _text, read_number, read_ticket_listings
    from .story_catalog_ocr import line_text, read_story_page
except ImportError:
    from monthly_shop_ocr import _text, read_number, read_ticket_listings
    from story_catalog_ocr import line_text, read_story_page

HOME_SHOP_ROI = (210, 1108, 70, 40)

ENTRY = {
    "friend": ("好友Pt兌換", (130,520,170,65)),
    "trainer": ("訓練員獎章", (470,500,180,100)),
    "clover": ("四葉草兌換", (470,665,190,60)),
}


HOOF_ENTRY = ("蹄鐵兌換", (135,670,150,55))
HOOF_TABS = {
    "rainbow": ("彩虹蹄鐵", (75,460,150,55)),
    "gold": ("黃金蹄鐵", (300,460,155,55)),
    "silver": ("白銀蹄鐵", (535,460,145,55)),
}
SHOPS = tuple(ENTRY) + tuple(HOOF_TABS)


def _match(blocks, label):
    return [b for b in blocks if _text(b.get("text", "")) == label and b.get("score", 0) >= .9]


class MonthlyShopNavigation:
    def __init__(self, nav, directory, shop):
        if shop not in SHOPS:
            raise ValueError("店铺入口尚未取证")
        self.nav, self.directory, self.shop = nav, Path(directory), shop
        self.home_shop_attempted = False
        self.entered = False
        self.observation = None
        self.tab_attempted = False
        self.tab_selected = False

    def advance_once(self):
        if self.observation is not None:
            return "catalog_ready"
        self.directory.mkdir(parents=True, exist_ok=True)
        frame = str(self.directory / (uuid.uuid4().hex + ".png"))
        if self.nav.shot(frame) is not True:
            raise ValueError("商店截图失败")
        read = self.nav.ocr_saved_frame
        heading = read(frame, (5,4,90,50), scale=3)
        if not _match(heading, "商店"):
            if self.entered or self.home_shop_attempted:
                return "waiting"
            if read_story_page(frame, ocr_saved_frame=read, allow_entry=True).page != "story_entry_home":
                return "waiting"
            blocks = read(frame, HOME_SHOP_ROI, scale=3)
            hits = [b for b in blocks if _text(b.get("text", "")) == "商店"]
            if len(hits) != 1:
                return "waiting"
            try:
                label = line_text(hits, HOME_SHOP_ROI)
            except ValueError:
                return "waiting"
            if label != "商店":
                return "waiting"
            self.home_shop_attempted = True
            self.nav.tap_box(hits[0], "主页商店入口", wait=3)
            return "home_shop_tapped"
        entries = {key: _match(read(frame, roi, scale=3), label)
                   for key, (label, roi) in ENTRY.items()}
        if all(len(hits) == 1 for hits in entries.values()):
            if self.entered:
                raise ValueError("未离开商店分类，禁止重复点击入口")
            if self.shop in HOOF_TABS:
                label, roi = HOOF_ENTRY
                hits = _match(read(frame, roi, scale=3), label)
                if len(hits) != 1:
                    raise ValueError("蹄铁入口完整文字未核实")
                target = hits[0]
            else:
                target = entries[self.shop][0]
            self.entered = True  # 派发结果未知时，当前进程不得再次进入。
            self.nav.tap_box(target, "只读店铺目录", wait=3)
            return "entered"
        if not self.entered:
            if self.home_shop_attempted:
                return "waiting"
            raise ValueError("须从商店分类开始；通用标题不能证明店铺归属")
        if self.shop in HOOF_TABS:
            tabs = {key: _match(read(frame, roi, scale=3), label)
                    for key, (label, roi) in HOOF_TABS.items()}
            if not all(len(hits) == 1 for hits in tabs.values()):
                return "waiting"
            if self.tab_attempted and not self.tab_selected:
                raise ValueError("蹄铁标签派发未决，禁止重放")
            if not self.tab_attempted:
                self.tab_attempted = True
                self.nav.tap_box(tabs[self.shop][0], "只读蹄铁币种标签", wait=2)
                self.tab_selected = True
                return "tab_selected"
        back = read(frame, (30,1050,110,55), scale=3)
        rows = read(frame, (140,465,415,530), scale=2)
        visible = any(b.get("score",0) >= .9 and
                      (b.get("text","") == "所需" or "觀看主線故事" in b.get("text",""))
                      for b in rows)
        if not _match(back, "返回") or not visible:
            return "waiting"
        balance = read_number(read(frame, (555,3,145,48), scale=4))
        tickets = () if self.shop == "trainer" else read_ticket_listings(
            frame, ocr_saved_frame=read, layout="hoof" if self.shop in HOOF_TABS else self.shop)
        self.observation = {"route": self.shop, "balance": balance,
                            "tickets": [asdict(item) for item in tickets],
                            "evidence": frame, "currency_verified": False,
                            "monthly_limit_verified": False, "exchange_submitted": False}
        return "catalog_ready"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shop", choices=SHOPS, required=True)
    args = parser.parse_args()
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
    root = Path(__file__).resolve().parents[1] / "_research/feature-evidence/monthly_shop"
    with DeviceLease():
        route = MonthlyShopNavigation(nav_lib, root, args.shop)
        for _ in range(10):
            require_paused_idle(call("/api/state"))
            status = route.advance_once()
            if status == "catalog_ready":
                print(json.dumps(route.observation, ensure_ascii=False), flush=True)
                return 0
            if status == "waiting":
                time.sleep(1)
        raise ValueError("商店页面观察超时，不恢复或重复进入")


if __name__ == "__main__":
    raise SystemExit(main())
