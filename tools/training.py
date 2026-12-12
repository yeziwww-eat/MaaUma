"""培育（自主訓練培育）—— 从零重写版。

一次育成 = 三段：
  1. 选配：主页 → 培育 → 選擇劇本 → 培育模式 → 培育賽馬娘 → 繼承賽馬娘 → 編組支援
     → 最後確認（在这里选「自主訓練培育」）→ 開始培育（消耗 TP）
  2. 等待：官方内置自动育成，约 50 分钟（脚本每 3 分钟看一眼，顺手清弹窗）
  3. 结算：一堆「繼續」翻页 → 回主页

用法:
  python tools/training.py --status     # 只看当前画面
  python tools/training.py --start      # 从主页开始走完整选配并启动（消耗 TP）
  python tools/training.py --resume     # 已经停在「最後確認」时直接启动
  python tools/training.py --monitor    # 监控 + 结算
  python tools/training.py --watch      # --resume 之后接着 --monitor

硬性约定（都是实机踩出来的）：
  * 「自主訓練培育」在**最後確認弹窗**里（和「一般培育」并排），不是「選擇培育模式」页。
  * 进培育会先加载（Connecting）再弹「訓練員引導」浮层，必须关掉才是真页面。
  * OCR 会把繁体认成简体，匹配一律走 Device 的归一化。
  * 只在确认弹窗里点「取消/確定」，绝不盲点底栏右侧（那是「轉蛋」）。
"""

import argparse
import time

from device import add_device_arguments, config_from_args
from device_config import DeviceConfigError
from uma import Device

# ---- 已实机核对的坐标（720x1280）----
HOME_TRAIN = (542, 1100)       # 主页「培育」
PAGE_CONTINUE = (356, 1078)    # 各选配页右下「繼續」
MODE_CARD = (300, 230)         # 選擇培育模式：一般模式卡片
MODE_DECIDE = (516, 1181)      # 該页「決定」
INHERIT_AUTO = (586, 953)      # 繼承页「自動選擇」
INHERIT_OK = (520, 833)        # 確認自動選擇弹窗：右侧确认（不勾租借）
START_BTN = (391, 1077)        # 編組支援页「開始培育！」
FINAL_AUTO_TAB = (526, 219)    # 最後確認弹窗：「自主訓練培育」标签
FINAL_START = (508, 1181)      # 最後確認弹窗：「開始培育！」


def _clear_overlays(d: Device, rounds: int = 1) -> None:
    """清掉挡路的浮层：訓練員引導 / 新劇本公告 / 限時特賣 等。"""
    for _ in range(rounds):
        if d.tap_text("關閉", wait=2.5):
            continue
        if d.clear_popup():
            continue
        break


def start_from_home(d: Device) -> bool:
    if not d.ensure_home():
        print("!! 回主页失败")
        return False

    # ---- 1. 进培育，等加载，关浮层 ----
    d.tap(*HOME_TRAIN, wait=5)
    for i in range(10):
        t = d.text()
        if "Connecting" in t or "下載中" in t:
            print(f"  …加载中({i + 1})")
            time.sleep(3)
            continue
        if d.tap_text("關閉", wait=3):
            print("  …关掉浮层")
            time.sleep(2)
            continue
        if d.has("選擇劇本", roi=(0, 120, 320, 90)):
            break
        time.sleep(2)
    else:
        print("!! 没进到選擇劇本：", d.text()[:200])
        return False
    print("[1/6] 選擇劇本")

    # ---- 2. 選擇劇本 → 培育模式 ----
    d.tap(*PAGE_CONTINUE, wait=4)
    if not d.wait("選擇培育模式", timeout=20):
        print("!! 没到選擇培育模式：", d.text()[:200])
        return False
    print("[2/6] 選擇培育模式 → 一般模式")
    d.tap(*MODE_CARD, wait=2)
    d.tap(*MODE_DECIDE, wait=4)

    # ---- 3. 選擇培育賽馬娘 ----
    if not d.wait("選擇培育賽馬娘", timeout=20):
        print("!! 没到選擇培育賽馬娘：", d.text()[:200])
        return False
    print("[3/6] 選擇培育賽馬娘（用超推薦默认）")
    d.tap(*PAGE_CONTINUE, wait=4)

    # ---- 4. 繼承賽馬娘 → 自動選擇 ----
    if not d.wait("選擇繼承賽馬娘", timeout=20):
        print("!! 没到選擇繼承賽馬娘：", d.text()[:200])
        return False
    print("[4/6] 選擇繼承賽馬娘 → 自動選擇")
    d.tap(*INHERIT_AUTO, wait=3)
    if d.wait("確認自動選擇", timeout=8):
        d.tap(*INHERIT_OK, wait=3)
        print("  …已确认自动选择（不含租借）")
    d.tap(*PAGE_CONTINUE, wait=4)

    # ---- 5. 編組支援 ----
    if not d.wait("編組支援", "開始培育", timeout=20):
        print("!! 没到編組支援：", d.text()[:200])
        return False
    print("[5/6] 編組支援 → 開始培育！")
    d.tap(*START_BTN, wait=5)

    # ---- 6. 最後確認：选「自主訓練培育」再开始 ----
    if not d.wait("最後確認", timeout=15):
        print("!! 没弹出最後確認：", d.text()[:200])
        return False
    return confirm_auto_train(d)


def confirm_auto_train(d: Device) -> bool:
    """最後確認弹窗：点「自主訓練培育」标签 → 開始培育！"""
    print("[6/6] 最後確認 → 自主訓練培育")
    if not d.tap_text("自主訓練", wait=2.5):
        print("  …未 OCR 到标签，用固定坐标", FINAL_AUTO_TAB)
        d.tap(*FINAL_AUTO_TAB, wait=2.5)
    tp = [t for t, _ in d.items() if "TP" in t or "/100" in t]
    print("  TP 现状：", tp)
    # 只在按钮区域匹配「開始培育！」——弹窗说明句「將消耗15TP開始培育。確定要繼續嗎？」
    # 里也有这四个字，全局匹配会点到说明文字上（实测踩过）
    if not d.tap_text("開始培育", roi=(300, 1120, 420, 130), wait=8):
        print(f"  …按钮未 OCR 到，用固定坐标 {FINAL_START}")
        d.tap(*FINAL_START, wait=8)
    time.sleep(8)
    d.dump("启动后画面")
    if d.on_home():
        print("!! 回到主页了，可能没启动成功")
        return False
    return True


def monitor(d: Device, minutes: float = 70.0, poll: float = 3.0) -> bool:
    """每 poll 分钟看一次。育成中只有倒计时，无需操作；结束会出结算按钮。"""
    end = time.time() + minutes * 60
    last = ""
    while time.time() < end:
        t = d.text()
        if t[:120] != last:
            print(f"  [{time.strftime('%H:%M:%S')}] {t[:120]}")
            last = t[:120]
        if d.clear_popup():
            continue
        if d.on_home():
            print("  已回主页 → 育成结束")
            return True
        # 育成进行中：有倒计时/自主訓練字样，什么都别点。
        # poll 的单位是「分钟」，poll=3.0 就一次睡满 180 秒，育成结束也要等最多
        # 3 分钟才被发现、才进结算；这里把实际睡眠夹到 45 秒（多花几次 OCR 换及时
        # 结算），参数语义与可配性不变（poll 仍按分钟给）。
        if any(k in t for k in ("還有", "剩餘時間", "自主訓練中", "自主訓練培育中")):
            time.sleep(min(45, poll * 60))
            continue
        # 出现「繼續/確定/關閉/領取」等按钮 → 判定为结算流程
        if any(k in t for k in ("繼續", "繼", "確定", "確認", "關閉", "領取", "培育完了", "結果", "評價")):
            print("  检测到结算界面")
            return settle(d)
        time.sleep(min(45, poll * 60))
    print("!! 监控超时（育成可能还在跑）")
    return False


def settle(d: Device, seconds: float = 420.0) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if d.on_home():
            print("  结算完成，已回主页")
            return True
        if d.clear_popup():
            continue
        if d.tap_text("繼續", "繼", "關閉", "確定", roi=(0, 880, 720, 400), wait=3):
            continue
        time.sleep(3)
    print("!! 结算超时：", d.text()[:200])
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--start", action="store_true", help="从主页开始（消耗 TP）")
    ap.add_argument("--resume", action="store_true", help="已在最後確認时直接启动")
    ap.add_argument("--monitor", action="store_true")
    ap.add_argument("--watch", action="store_true", help="resume 后直接进入监控")
    ap.add_argument("--minutes", type=float, default=70.0)
    add_device_arguments(ap)
    args = ap.parse_args()

    try:
        d = Device(config=config_from_args(args))
    except DeviceConfigError as exc:
        ap.error(str(exc))
    if args.status:
        d.dump("当前画面")
        print("on_home =", d.on_home())
        return 0
    if args.start:
        return 0 if start_from_home(d) else 1
    if args.resume or args.watch:
        if not confirm_auto_train(d):
            return 1
        if args.watch:
            return 0 if monitor(d, args.minutes) else 1
        return 0
    if args.monitor:
        return 0 if monitor(d, args.minutes) else 1
    print("用法见文件头注释")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
