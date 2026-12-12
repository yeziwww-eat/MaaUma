"""设备层：MaaFramework AdbController + OCR 断言。所有游戏交互统一走这里。

设计原则（都是踩过的坑）：
1. 一切判断基于 OCR 文本，不基于"我以为屏幕上有什么"。
2. OCR 常把繁体认成简体（賽→赛、繼→继），所以匹配前统一归一化。
3. 屏幕断言用 wait(...)，超时就报错并打印当前画面，绝不静默继续。
4. 固定 UI（底栏、大按钮）才用固定坐标，且必须先断言页面正确。
5. 绝不盲点危险位置：底部导航右侧是「轉蛋」，点错会跳出流程。
"""

import subprocess
import time
from dataclasses import replace
from pathlib import Path

from device import load_runtime_config, resolve_mumu_address

ROOT = Path(__file__).resolve().parents[1]

ASSET = (ROOT / "MaaUma" / "assets" / "resource")
SHOTS = (ROOT / "_shots")

# OCR 常见的简繁/形近混淆，统一成繁体再比较
_PAIRS = {
    "赛": "賽", "练": "練", "举": "舉", "游": "遊", "鸟": "島", "岛": "島",
    "级": "級", "闭": "閉", "续": "續", "择": "擇", "训": "訓", "员": "員",
    "览": "覽", "组": "組", "选": "選", "战": "戰", "确": "確", "认": "認",
    "关": "關", "开": "開", "决": "決", "继": "繼", "竞": "競", "费": "費",
    "争": "爭", "键": "鍵", "赛": "賽", "门": "門", "问": "問", "对": "對",
}
_TABLE = str.maketrans(_PAIRS)


def norm(s: str) -> str:
    return s.translate(_TABLE)


class Device:
    def __init__(self, verbose: bool = True, *, config=None) -> None:
        cfg = load_runtime_config(config=config)
        address = resolve_mumu_address(config=cfg)
        self._device_config = replace(cfg, adb_address=address)

        from maa.controller import AdbController
        from maa.define import MaaAdbInputMethodEnum, MaaAdbScreencapMethodEnum
        from maa.pipeline import JOCR, JRecognitionType
        from maa.resource import Resource
        from maa.tasker import Tasker

        self.verbose = verbose
        self._JOCR = JOCR
        self._RT = JRecognitionType
        self.ctrl = AdbController(
            adb_path=str(cfg.adb_executable),
            address=address,
            screencap_methods=int(MaaAdbScreencapMethodEnum.Default),
            input_methods=int(MaaAdbInputMethodEnum.Default),
            config={},
        )
        if not self.ctrl.post_connection().wait().succeeded:
            raise SystemExit("!! 模拟器连接失败，请检查所选实例是否可连接")
        self.res = Resource()
        if not self.res.post_bundle(ASSET).wait().succeeded:
            raise SystemExit("!! 资源包加载失败")
        self.tasker = Tasker()
        self.tasker.bind(self.res, self.ctrl)

    # ---------- 看 ----------
    def _ocr(self, roi=None) -> list[dict]:
        self.ctrl.post_screencap().wait()
        img = self.ctrl.cached_image
        job = self.tasker.post_recognition(self._RT.OCR, self._JOCR(roi=tuple(roi or (0, 0, 0, 0))), img)
        job.wait()
        td = job.get()
        if not td.nodes:
            return []
        rd = td.nodes[0].recognition
        return (rd.raw_detail or {}).get("all", []) or []

    def items(self, roi=None) -> list[tuple[str, tuple]]:
        """[(归一化文本, box)]"""
        return [(norm(r["text"]), tuple(r["box"])) for r in self._ocr(roi)]

    def text(self, roi=None) -> str:
        return " | ".join(t for t, _ in self.items(roi))

    def has(self, *keys, roi=None) -> bool:
        t = self.text(roi)
        return any(norm(k) in t for k in keys)

    def dump(self, title: str = "", roi=None) -> list[tuple[str, tuple]]:
        items = self.items(roi)
        if self.verbose:
            print(f"  [{title}] " + " | ".join(t for t, _ in items if t.strip()))
        return items

    # ---------- 动 ----------
    def tap(self, x: int, y: int, wait: float = 1.2) -> None:
        self.ctrl.post_click(x, y).wait()
        time.sleep(wait)

    def tap_text(self, *keys, roi=None, wait: float = 1.5) -> bool:
        for t, (x, y, w, h) in self.items(roi):
            if any(norm(k) in t for k in keys):
                self.ctrl.post_click(x + w // 2, y + h // 2).wait()
                time.sleep(wait)
                return True
        return False

    def wait(self, *keys, timeout: float = 20.0, roi=None, poll: float = 1.2) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if self.has(*keys, roi=roi):
                return True
            time.sleep(poll)
        return False

    def wait_gone(self, *keys, timeout: float = 20.0, roi=None) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if not self.has(*keys, roi=roi):
                return True
            time.sleep(1.2)
        return False

    def back(self, wait: float = 1.8) -> None:
        cfg = self._device_config
        address = resolve_mumu_address(config=cfg)
        subprocess.run(
            [str(cfg.adb_executable), "-s", address, "shell", "input", "keyevent", "4"],
            capture_output=True, timeout=30, shell=False,
        )
        time.sleep(wait)

    def shot(self, name: str) -> Path:
        from PIL import Image

        self.ctrl.post_screencap().wait()
        SHOTS.mkdir(parents=True, exist_ok=True)
        p = SHOTS / f"{name}.png"
        Image.fromarray(self.ctrl.cached_image[:, :, ::-1]).save(p)
        return p

    # ---------- 通用界面 ----------
    HOME_MARK = ("培育",)              # 主页右下「培育」大按钮
    HOME_ROI = (430, 1040, 220, 120)

    def on_home(self) -> bool:
        return self.has(*self.HOME_MARK, roi=self.HOME_ROI)

    POPUPS = {
        "限時特賣": ("取消",),
        "確認自動選擇": ("取消", "確定", "確認"),
        "領取完畢": ("關閉",),
        "每日任務": ("關閉",),
    }

    def clear_popup(self) -> bool:
        """清掉已知弹窗。命中返回 True。只在弹窗特征词出现时动手，绝不乱点。"""
        t = self.text()
        for mark, buttons in self.POPUPS.items():
            if norm(mark) in t:
                if self.tap_text(*buttons, roi=(0, 560, 720, 640), wait=1.8):
                    print(f"  [popup] {mark} → 已点 {buttons}")
                    return True
        return False

    def ensure_home(self, tries: int = 12) -> bool:
        for i in range(tries):
            if self.on_home():
                print("  [home] 已在主页面")
                return True
            if self.clear_popup():
                continue
            # 底部导航「主頁面」是固定 UI，先试它（比按返回键可靠）
            if self.has("主頁面", roi=(240, 1180, 240, 100)) and not self.on_home():
                self.tap(355, 1245, wait=2.5)
                continue
            if self.has("繼續", "繼", roi=(0, 1000, 720, 280)):
                self.tap_text("繼續", "繼", roi=(0, 1000, 720, 280), wait=2)
                continue
            if self.has("返回", roi=(0, 900, 400, 380)):
                self.tap_text("返回", roi=(0, 900, 400, 380), wait=2)
                continue
            print(f"  [home] 第{i + 1}次：按返回键")
            self.back()
        ok = self.on_home()
        if not ok:
            print("  !! 回主页失败，当前画面：", self.text()[:300])
        return ok
