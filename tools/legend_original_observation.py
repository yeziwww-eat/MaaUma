"""原传奇未决现场目录观察：只开放挑战页到目录一次，不授予赛事/选人/结算输入。"""
import time
import json
import os
from pathlib import Path
from bounded_catalog_session import CatalogSession, sha
from daily_race_vision import identify
from daily_race_entry_ocr import read_legend_hub_entry
from nav_lib import gem_screen


def verified_entry(frame, read):
    if identify(frame)["sid"] != "daily_hub":
        raise RuntimeError("原局观察仅接受已核每日挑战页")
    blocks = read(frame, (0, 0, 720, 1280), scale=1)
    text = "".join(b.get("text", "") for b in blocks).replace(" ", "")
    if gem_screen(blocks) or any(w in text for w in
            ("Connecting", "連線中", "繼續競賽", "日期已變更", "是否繼續")):
        raise RuntimeError("连接/弹窗/原继续状态禁止目录输入")
    block = read_legend_hub_entry(frame, ocr_saved_frame=read)
    x, y, w, h = block["box"]
    return [x+w/2, y+h/2]


class OriginalLegendObservationSession(CatalogSession):
    def __init__(self, engine, directory, guard):
        super().__init__(engine, directory, guard)
        self.pending = None
        self.dispatch_claim = self.directory / "original-dispatch-intent.json"

    def tap_checked(self, x, y, *, wait, before_input):
        """Only the original hub-to-catalog action; no selection authority."""
        if not callable(before_input) or wait != 2:
            raise RuntimeError("原目录回调或动画间隔不符")
        action = dict(key="original-legend-catalog", kind="click", args=[x, y])
        return self.engine._catalog_input(self, action, before_input=before_input, wait=wait)

    def final_dispatch_check(self, action, before_input):
        if action != self.pending or self.dispatch_claim.read_bytes() != self.claim_raw:
            raise RuntimeError("原动作身份已变化")
        self.revalidate_dispatch()
        if before_input is not None and before_input() is not True:
            raise RuntimeError("原目录最终回调拒绝")
        if (self.guard() is not True or self.engine.stop_flag.is_set()
                or not 0 <= time.monotonic()-self.source_at <= 30
                or sha(self.source_frame) != self.source_sha
                or self.dispatch_claim.read_bytes() != self.claim_raw):
            raise RuntimeError("最终复核期间原请求/帧过期或变化")
        return True

    def open_catalog(self, frame):
        if self.guard() is not True:
            raise RuntimeError("原父请求拒绝")
        point = verified_entry(frame, self.ocr_saved_frame)
        self.bind_checkpoint("original-legend-hub", frame)
        return self.tap_checked(*point, wait=2, before_input=self.guard)

    def validate_action(self, action):
        if self.guard() is not True:
            raise RuntimeError("原父请求拒绝")
        if self.engine.stop_flag.is_set() or self.inputs or self.issued or self.dispatch_claim.exists():
            raise RuntimeError("原目录观察动作已尝试或任务停止，不重发")
        if (self.stage != "original-legend-hub" or self.source_frame is None
                or time.monotonic()-self.source_at > 30
                or sha(self.source_frame) != self.source_sha):
            raise RuntimeError("原目录观察缺少新鲜同帧身份")
        point = verified_entry(self.source_frame, self.ocr_saved_frame)
        expected = dict(key="original-legend-catalog", kind="click", args=point)
        if action != expected:
            raise RuntimeError("只允许原挑战页传奇文字框一次，禁止其他动作")
        # Exclusive durable claim survives restart even if post_click receipt is lost.
        with self.dispatch_claim.open("x", encoding="utf8") as stream:
            json.dump(dict(action=expected, source_sha256=self.source_sha, outcome="unknown"), stream)
            stream.flush()
            os.fsync(stream.fileno())
        self.claim_raw = self.dispatch_claim.read_bytes()
        self.issued.add("original-legend-catalog")
        self.pending = expected

    def revalidate_dispatch(self):
        # 父许可等待后重新截图、识别；旧页或旧文字框不能授予当前输入。
        if self.guard() is not True:
            raise RuntimeError("原父请求拒绝")
        if (self.pending is None or self.inputs or self.engine.stop_flag.is_set()
                or time.monotonic()-self.source_at > 30
                or sha(self.source_frame) != self.source_sha):
            raise RuntimeError("原目录输入意图无效或证据已变")
        fg = self.foreground_state_for_home(self.home, address=self.address)
        if fg["kind"] != "game":
            raise RuntimeError("派发前包名不符")
        fresh = self.directory/"before-catalog-dispatch.png"
        if fresh.exists():
            raise RuntimeError("已有派发复核，不覆盖或重试")
        self.shot(fresh)
        point = verified_entry(fresh, self.ocr_saved_frame)
        if point != self.pending["args"]:
            raise RuntimeError("等待后传奇入口文字框已变化")
        self.event("original_legend_dispatch_reverified", frame=str(fresh), sha256=sha(fresh))
