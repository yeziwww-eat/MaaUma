"""队伍竞技场自动化（MaaFramework 驱动 + OCR 断言）。

用法:
  python tools/team_race.py --races 1          # 跑 1 场
  python tools/team_race.py --races 5 --dry    # 只检查当前界面状态

流程: 主页 → 競賽 → 隊伍競技場 → 隊伍競賽 → 选对手(最下) → VS 繼續
      → 選擇道具「參賽！」→ 跳过演出 → 觀看所有競賽結果 → 繼續 → 結算 → 繼續 → 顶部
"""

import argparse
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import task_input_gate
from device import add_device_arguments, config_from_args, load_runtime_config, resolve_mumu_address
from device_config import DeviceConfigError

ROOT = Path(__file__).resolve().parents[1]

ASSET = (ROOT / "MaaUma" / "assets" / "resource")

# 常用坐标（720x1280）
TAP = {
    "nav_race": (525, 1210),      # 底部导航「競賽」
    "team_card": (215, 890),      # 競賽页「隊伍競技場」卡片
    "team_race_btn": (296, 825),  # 队伍竞技场页「隊伍競賽」
    "opponent_bottom": (360, 930),  # 对手选择：最下面（最弱）
    "vs_continue": (360, 1105),   # VS 页「繼續」
    "entry_ok": (528, 922),       # 選擇道具弹窗「參賽！」
    "skip": (660, 1168),          # 演出跳过
    "watch_result": (360, 1160),  # 觀看所有競賽結果
    "continue_bottom": (360, 1200),
    "back": (48, 1065),
}


def adb(*args: str, config=None) -> str:
    cfg = load_runtime_config(config=config)
    address = resolve_mumu_address(config=cfg)
    result = subprocess.run(
        [str(cfg.adb_executable), "-s", address, *args],
        capture_output=True, text=True, timeout=60, shell=False,
    )
    return result.stdout.strip()


class Uma:
    def __init__(self, *, config=None) -> None:
        cfg = load_runtime_config(config=config)
        address = resolve_mumu_address(config=cfg)
        self._device_config = replace(cfg, adb_address=address)

        from maa.controller import AdbController
        from maa.define import MaaAdbInputMethodEnum, MaaAdbScreencapMethodEnum
        from maa.pipeline import JOCR, JRecognitionType
        from maa.resource import Resource
        from maa.tasker import Tasker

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
            raise SystemExit("controller connect failed")
        self.res = Resource()
        if not self.res.post_bundle(ASSET).wait().succeeded:
            raise SystemExit("resource load failed")
        self.tasker = Tasker()
        self.tasker.bind(self.res, self.ctrl)

    # ---------- 基础能力 ----------
    def snap(self):
        self.ctrl.post_screencap().wait()
        return self.ctrl.cached_image

    def ocr(self, roi=(0, 0, 0, 0)) -> list[dict]:
        img = self.snap()
        job = self.tasker.post_recognition(self._RT.OCR, self._JOCR(roi=tuple(roi)), img)
        job.wait()
        td = job.get()
        if not td.nodes:
            return []
        rd = td.nodes[0].recognition
        return (rd.raw_detail or {}).get("all", []) or []

    def texts(self, roi=(0, 0, 0, 0)) -> str:
        return " | ".join(r["text"] for r in self.ocr(roi))

    def has(self, *keys: str, roi=(0, 0, 0, 0)) -> bool:
        joined = self.texts(roi)
        return any(k in joined for k in keys)

    def tap(self, name_or_xy, wait: float = 1.0) -> None:
        x, y = TAP[name_or_xy] if isinstance(name_or_xy, str) else name_or_xy
        task_input_gate.wait_ready()
        self.ctrl.post_click(x, y).wait()
        if wait:
            time.sleep(wait)

    def tap_text(self, keys, roi=(0, 0, 0, 0), wait: float = 1.5) -> bool:
        """OCR 找到文字就点它的中心。keys 可以是字符串或字符串列表（任一命中即可）"""
        keys = [keys] if isinstance(keys, str) else list(keys)
        for r in self.ocr(roi):
            if any(k in r["text"] for k in keys):
                x, y, w, h = r["box"]
                task_input_gate.wait_ready()
                self.ctrl.post_click(x + w // 2, y + h // 2).wait()
                time.sleep(wait)
                return True
        return False

    def wait_text(self, *keys: str, timeout: float = 20.0, roi=(0, 0, 0, 0), poll: float = 1.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if self.has(*keys, roi=roi):
                return True
            time.sleep(poll)
        return False

    # ---------- 业务步骤 ----------
    def ensure_home(self, tries: int = 10) -> bool:
        for i in range(tries):
            # 主页判定：仅认 (430,1050) 附近的「培育」大按钮（底部导航的主頁面不算，
            # 转蛋等页面也有「主頁面」三个字）
            if self.has("培育", roi=(430, 1040, 220, 120)):
                print("  [home] 已在主页面")
                return True
            if any(k in self.texts() for k in ("轉蛋詳情", "1日1次限定", "培育赛馬娘詳情")):
                print("  [home] 在转蛋页，按返回键")
                task_input_gate.wait_ready()
                adb("shell", "input", "keyevent", "4", config=self._device_config)
                time.sleep(2)
                continue
            if self.has("取消", roi=(0, 600, 720, 500)):
                self.tap_text("取消", roi=(0, 600, 720, 500))
                continue
            if self.has("關閉", "關閉", roi=(0, 600, 720, 500)):
                self.tap_text("關閉", roi=(0, 600, 720, 500))
                continue
            if self.has("繼續", "繼", "確定", roi=(0, 1000, 720, 280)):
                self.tap_text(["繼續", "繼", "確定"], roi=(0, 1000, 720, 280))
                continue
            if self.has("返回", roi=(0, 900, 400, 380)):
                self.tap_text("返回", roi=(0, 900, 400, 380))
                continue
            print(f"  [home] 第{i + 1}次尝试：按返回键")
            task_input_gate.wait_ready()
            adb("shell", "input", "keyevent", "4", config=self._device_config)
            time.sleep(2)
        return self.has("培育", roi=(0, 1000, 720, 280))

    def to_team_page(self) -> bool:
        self.tap("nav_race", wait=2.5)
        if not self.wait_text("競賽活動", "友誼賽", "每日挑戰", timeout=15):
            print("  !! 没进到競賽页：", self.texts())
            return False
        print("  [race] 已进入競賽页")
        self.tap("team_card", wait=3)
        if not self.wait_text("隊伍競賽", "CLASS", timeout=20):
            print("  !! 没进到队伍竞技场：", self.texts())
            return False
        print("  [race] 已进入隊伍競技場")
        return True

    def start_match(self) -> bool:
        # OCR 把「賽」认成简体「赛」很常见，两个都试；都不行再退回固定坐标
        if not self.tap_text(["隊伍競賽", "隊伍競赛", "競赛", "競賽"], roi=(150, 760, 420, 140), wait=3):
            self.tap("team_race_btn", wait=3)
        if not self.wait_text("對手", "重新整理", timeout=20):
            print("  !! 没进到对手选择：", self.texts())
            return False
        print("  [match] 对手选择界面")
        self.tap("opponent_bottom", wait=3)
        if not self.wait_text("繼續", timeout=20):
            print("  !! 没进到 VS 页：", self.texts())
            return False
        print("  [match] VS 页")
        self.tap("vs_continue", wait=3)
        if not self.wait_text("參賽", "選擇道具", timeout=20):
            print("  !! 没进到道具弹窗：", self.texts())
            return False
        print("  [match] 道具弹窗")
        if not self.tap_text("參賽", roi=(300, 850, 400, 160), wait=2):
            self.tap("entry_ok", wait=2)
        print("  [match] 已报名参赛")
        return True

    def dismiss_popup(self) -> bool:
        """清掉随机弹窗：限时特卖 / 领取完毕 / 各种确认框。命中并点击返回 True"""
        joined = self.texts()
        if "限時特賣" in joined:
            print("  [popup] 限时特卖弹窗 → 取消")
            if not self.tap_text("取消", roi=(0, 600, 720, 500), wait=2):
                self.tap((200, 833), wait=2)
            return True
        if any(k in joined for k in ("領取完畢", "確認", "確定", "關閉")) and "培育" not in self.texts((430, 1040, 220, 120)):
            for k in ("確認", "確定", "關閉"):
                if self.tap_text(k, roi=(0, 600, 720, 600), wait=2):
                    print(f"  [popup] 点掉「{k}」")
                    return True
        return False

    def run_match(self, max_seconds: float = 240.0) -> bool:
        """比赛中循环识别并点击流程按钮，直到回到竞技场顶部。

        注意：绝不盲点固定坐标——(660,1168) 那类位置在部分页面正下方是底栏「轉蛋」，
        误触会跳出比赛流程（真实事故：比赛已结束但识别慢半拍时点到轉蛋页）。
        """
        end = time.time() + max_seconds
        idle = 0
        while time.time() < end:
            joined = self.texts()
            # 顶部页特征：「編組隊伍」只在此页出现。OCR 常把繁体「賽」认成简体「赛」，
            # 所以不能用「隊伍競賽」做精确判断——之前两场间 70-80s 的长等待就是这个原因
            if "再次" in joined or "編組隊伍" in joined or "编組隊伍" in joined:
                print("  [match] 比赛结束，已回到竞技场")
                return True
            if self.dismiss_popup():
                idle = 0
                continue
            # 转蛋页自救（历史上曾误触进入）
            if any(k in joined for k in ("轉蛋詳情", "1日1次限定", "培育赛馬娘詳情")):
                print("  [match] !! 误入转蛋页，按返回键自救")
                task_input_gate.wait_ready()
                adb("shell", "input", "keyevent", "4", config=self._device_config)
                time.sleep(2)
                continue
            if "觀看" in joined:
                if not self.tap_text(["觀看"], roi=(0, 1080, 720, 200), wait=2):
                    self.tap("watch_result", wait=2)
                idle = 0
                continue
            if any(k in joined for k in ("競賽結束", "獲得報酬", "勝利報酬", "勝利")):
                if not self.tap_text(["繼續", "繼"], roi=(0, 1050, 720, 230), wait=2):
                    self.tap("continue_bottom", wait=2)
                idle = 0
                continue
            if self.tap_text(["繼續", "繼"], roi=(0, 1050, 720, 230), wait=2):
                idle = 0
                continue
            # 演出播放中：OCR 通常为空，点屏幕中央安全（不碰底栏）
            idle += 1
            self.tap((360, 640), wait=1.2)
            if idle % 10 == 0:
                print(f"  [match] 演出中… ({int(time.time() - end + max_seconds)}s)")
        print("  !! 比赛超时未结束")
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--races", type=int, default=1)
    ap.add_argument("--dry", action="store_true")
    add_device_arguments(ap)
    args = ap.parse_args()

    try:
        u = Uma(config=config_from_args(args))
    except DeviceConfigError as exc:
        ap.error(str(exc))
    if args.dry:
        print("当前画面:", u.texts())
        return 0

    if not u.ensure_home():
        print("!! 回主页失败")
        return 1
    if not u.to_team_page():
        return 1

    done = 0
    for i in range(args.races):
        print(f"\n===== 第 {i + 1} 场 =====")
        # RP 用尽时顶部页的「隊伍競賽」按钮会消失，先探一下
        if not u.has("隊伍競赛", "隊伍競賽", roi=(150, 780, 420, 120)):
            print("  !! RP 用尽或不在顶部页，停止")
            break
        if not u.start_match():
            break
        if not u.run_match():
            break
        done += 1
        joined = u.texts(roi=(380, 20, 320, 60))
        print("  RP 区域 OCR:", joined)

    print(f"\n完成 {done} 场")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
