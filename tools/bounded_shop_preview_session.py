"""Two authorized shops, with fresh-frame validation under the catalog Engine."""
import json
import os
from pathlib import Path
import time
from uuid import uuid4

from bounded_catalog_session import CatalogSession, sha
from connection_recovery import is_title, return_button
from daily_home_start import verify_home_start
from daily_race_vision import identify
from monthly_shop_navigate import ENTRY as HISTORICAL_ENTRY
from monthly_shop_ocr import _text, _valid_box, _valid_score
from nav_lib import LOGIN_TAP_TO_START, gem_screen, spend_guard
from shop_product_selection import read_product_selection
from story_dialogs import identify_dialog

SHOPS = ("friend", "trainer")
BACK = (35, 1054, 90, 49)
SHOP_BUTTON = (210, 1108, 70, 40)
HEADING = (12, 9, 68, 40)
PREVIEW = (280, 300, 165, 65)
CANCEL = (145, 884, 120, 65)
ENTRY = dict(HISTORICAL_ENTRY, trainer=("訓練員獎章", (475, 515, 170, 37)))


def block_for(read, frame, roi, label, *, scale=4):
    rows = [b for b in read(frame, roi, scale=scale) if b.get("text", "").strip()]
    if (len(rows) != 1 or not _valid_box(rows[0], roi)
            or not _valid_score(rows[0]) or _text(rows[0]["text"]) != _text(label)):
        raise ValueError(f"{label} 控件未核实，OCR={rows!r}")
    return rows[0]


def center(block):
    x, y, w, h = block["box"]
    return [round(x+w/2), round(y+h/2)]


class ShopPreviewSession(CatalogSession):
    def __init__(self, engine, directory, guard, request):
        super().__init__(engine, directory, guard)
        self.request_path = Path(request).resolve()
        self.request_sha = sha(self.request_path)
        self.request = json.loads(self.request_path.read_bytes())
        if (self.request.get("schema") != "two-shop-device-test/1"
                or self.request.get("shops") != list(SHOPS)
                or self.request.get("quantity") != 1
                or self.request.get("preview_only") is not True):
            raise ValueError("缺少原两店单份测试请求")
        self.active_shop = None
        self.pending = None
        self.received = set()

    def shot(self, value):
        path = self.path(value)
        if path.name != "loading.png":
            self.guard()
            if self._dispatch_thread is None:
                self.engine._wait_loading_ready()
            if path.exists():
                raise RuntimeError("证据原图不可覆盖")
        return super().shot(path)

    def frame(self, label):
        p = self.directory / f"{label}-{uuid4().hex}.png"
        when = time.monotonic()
        self.shot(p)
        return p, when

    def category(self, frame):
        read = self.ocr_saved_frame
        block_for(read, frame, HEADING, "商店")
        return {shop: block_for(read, frame, roi, name, scale=3)
                for shop, (name, roi) in ENTRY.items()}

    def safe_frame(self, frame):
        blocks = self.ocr_saved_frame(frame, (0, 0, 720, 1280), scale=1)
        # The list can show item names containing these literal characters.
        text = "".join(_text(b["text"]) for b in blocks)
        if (gem_screen(blocks) or spend_guard(blocks)[0] != "ok"
                or any(word in text for word in ("繼續競賽", "日期已變更", "是否繼續"))):
            raise ValueError("页面有资源、继续竞赛或日期警告")

    def verify_store_currency(self, frame, shop):
        from PIL import Image
        import numpy as np
        from bounded_catalog_session import ROOT
        references = {
            "friend": ("friend-p0-60c4a6c5a3.png", "7386dd0e0b1461f0a70b0c65a0cd624b028aa9a4e7eff51929c01dd4cab89887"),
            "trainer": ("continued-trainer-p0-b1d5c863f1.png", "b9f1cf7e6fc51b8b970099f27cf01e1dd9540fc8f930a4858815cd600bc50820"),
        }
        roi = (485, 9, 517, 40)
        def pixels(path):
            with Image.open(path) as img:
                return np.asarray(img.convert("RGB").crop(roi), dtype=np.int16)
        actual = pixels(frame)
        scores = {}
        for candidate, (name, digest) in references.items():
            reference = ROOT / "_research" / "feature-evidence" / "live347" / name
            if sha(reference) != digest:
                raise ValueError("商店专用币图标参考原图变化")
            scores[candidate] = np.abs(actual - pixels(reference)).mean()
        other = "trainer" if shop == "friend" else "friend"
        if not scores[shop] <= 7 or not scores[other] - scores[shop] >= 10:
            raise ValueError(f"现场专用币图标未与 {shop} 唯一绑定: {scores}")
        return True

    def verify_target(self, frame, key, product):
        read = self.ocr_saved_frame
        if key == "connection-return":
            button = return_button(frame, read)
            if button is None:
                raise ValueError("缺已核实的自然连线错误")
            return center(button)
        if key == "connection-start":
            if not is_title(frame, read):
                raise ValueError("未核实登录标题")
            return list(LOGIN_TAP_TO_START)
        if identify_dialog(frame) == "connection_error":
            raise ValueError("原商店检查点出现自然连线错误")
        self.safe_frame(frame)
        if key in ("leave-legend_list", "leave-daily_hub", "leave-daily_events"):
            if identify(frame)["sid"] != key.removeprefix("leave-"):
                raise ValueError("返回前原比赛页面未核实")
            return center(block_for(read, frame, BACK, "返回"))
        if key == "race-menu-home":
            block_for(read, frame, (12, 9, 110, 40), "競賽")
            block = block_for(read, frame, (311, 1237, 86, 34), "主頁面")
            return center(block)
        if key == "home-shop":
            if not verify_home_start(frame, read):
                raise ValueError("主页身份未核实")
            x, _ = center(block_for(read, frame, SHOP_BUTTON, "商店", scale=3))
            return [x, 1097]
        if key in ("enter-friend", "enter-trainer"):
            shop = key.split("-", 1)[1]
            if self.active_shop is not None:
                raise RuntimeError("上一个店铺未退出")
            return center(self.category(frame)[shop])
        if self.active_shop not in SHOPS:
            raise RuntimeError("缺少本会话店铺入口回执")
        if key.startswith("scroll-"):
            block_for(read, frame, HEADING, "商店")
            block_for(read, frame, BACK, "返回")
            return [600, 928, 600, 606, 500]
        if key == f"back-{self.active_shop}":
            block_for(read, frame, HEADING, "商店")
            return center(block_for(read, frame, BACK, "返回"))
        if key == f"preview-{self.active_shop}":
            block_for(read, frame, HEADING, "商店")
            from shop_catalog import get_shop_catalog
            rows = [item for item in get_shop_catalog()[self.active_shop]["items"]
                    if item["id"] == product and item["category"] in
                    ("consumable_item", "hint_book", "currency_item", "recovery_item")]
            if len(rows) != 1:
                raise ValueError("预览要求唯一普通商品")
            self.verify_store_currency(frame, self.active_shop)
            row = read_product_selection(frame, shop=self.active_shop, product=product,
                                         ocr_saved_frame=read)
            if row.unit_price > 500 or row.limit_value < 1:
                raise ValueError("预览须为一份低价在售商品")
            return list(row.preview_point)
        if key == f"cancel-{self.active_shop}" and f"preview-{self.active_shop}" in self.received:
            block_for(read, frame, PREVIEW, "確認兌換")
            return center(block_for(read, frame, CANCEL, "取消"))
        raise ValueError("商店预览动作不在授权范围")

    def act(self, key, frame, observed, *, product=None):
        if self.pending is not None:
            raise RuntimeError("上一步原意图未完成")
        args = self.verify_target(frame, key, product)
        action = dict(key=key, args=args, kind="swipe" if key.startswith("scroll-") else "click",
                      source_sha256=sha(frame), request_sha256=self.request_sha, product=product)
        self.pending = action, Path(frame), observed
        self.engine._catalog_input(self, action, before_input=self.guard, wait=2)
        self.pending = None
        self.received.add(key)
        if key in ("enter-friend", "enter-trainer"):
            self.active_shop = key.split("-", 1)[1]
        elif key == f"back-{self.active_shop}":
            self.active_shop = None

    def validate_action(self, action):
        if (self.pending is None or self.pending[0] != action or action["key"] in self.issued
                or self.inputs >= 28 or self.guard() is not True):
            raise RuntimeError("商店动作原意图、范围或设备许可不符")
        self._verify_source(action)
        intent = self.directory / (action["key"] + "-intent.json")
        with intent.open("x", encoding="utf8") as stream:
            json.dump(dict(action=action, frame=str(self.pending[1]), outcome="unknown"), stream)
            stream.flush()
            os.fsync(stream.fileno())
        self.issued.add(action["key"])

    def _verify_source(self, action):
        _, frame, observed = self.pending
        if (not 0 <= time.monotonic()-observed < 30
                or sha(frame) != action["source_sha256"] or sha(self.request_path) != self.request_sha):
            raise RuntimeError("商店原图或请求过期或发生变化")

    def final_dispatch_check(self, action, before_input):
        if self.pending is None or self.pending[0] != action or before_input() is not True:
            raise RuntimeError("商店原动作或许可失效")
        self._verify_source(action)
        if self.foreground_state_for_home(self.home, address=self.address)["kind"] != "game":
            raise RuntimeError("配置实例游戏离开前台")
        frame, observed = self.frame("dispatch-" + action["key"])
        args = self.verify_target(frame, action["key"], action["product"])
        self._verify_source(action)
        # Both captures verify the same green interior; its four color probes
        # extend seven pixels vertically on each side of the original center.
        tolerance = 2
        if action["key"].startswith("preview-"):
            def row_at(path):
                row = read_product_selection(path, shop=self.active_shop, product=action["product"],
                                             ocr_saved_frame=self.ocr_saved_frame)
                return row.title, row.category, row.unit_price, row.balance, row.limit_kind, row.limit_value
            if row_at(self.pending[1]) != row_at(frame):
                raise RuntimeError("两次同帧商品、价格、余额或限额不一致")
            tolerance = 6
            self._verify_source(action)
        if (time.monotonic()-observed >= 30 or len(args) != len(action["args"])
                or any(abs(a-b) > tolerance for a, b in zip(args, action["args"]))):
            raise RuntimeError("商店待派发控件在新帧发生变化")
        return True

    def dispatch(self, action, *, before_input=None, wait=2):
        self._dispatch_consumed = False
        return super().dispatch(action, before_input=before_input, wait=wait)
