"""技能加点（新流程，坐标实测于 720x1280 繁中服）。

流程（用户指定）：
  预设 → 灵感Lv → OK → 降序 → 看见绿色 + 就按 → 每次滚动 200px → 加完 → 决定

无 + 可点后向上滚 200px 再找，连续 3 次滚完都没有 + 就判定加完。
坐标全部实测，不要再猜：

  预设按钮 (496,996)   显示设定弹窗：灵感Lv 单选 (354,220)、OK (516,1180)
  降序按钮 (644,996)   列表绿色 + 列 x 630..674, y 555..1015
  决定按钮 (378,1078)  重置 (620,1078)  返回 (80,1169)

用法:
  python tools/skill_buy.py --dry      # 只打印会点哪
  python tools/skill_buy.py            # 真买（不含决定）
  python tools/skill_buy.py --commit   # 买完按「决定」
  python tools/skill_buy.py --skip-settings   # 已经设过 预设/灵感，直接买

设备配置沿用 MAA_DEVICE_CONFIG。--dry 仍需读取当前画面。
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from PIL import Image  # noqa: E402
import numpy as np  # noqa: E402

import device  # noqa: E402
from device import ADB as ADB  # noqa: E402
import nav_lib as N  # noqa: E402
import task_input_gate  # noqa: E402


def __getattr__(name: str) -> str:
    # skill_probe 仍用 SB.ADB / SB.ADDR 拼接命令，访问地址时才查询。
    if name == "ADDR":
        return device.resolve_mumu_address()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


ROOT = Path(__file__).resolve().parents[1]
DBG = ROOT / "_debug"

# ---- 实测坐标 ----
BTN_PRESET = (496, 996)
RADIO_INSPIRE = (354, 220)
BTN_DIALOG_OK = (516, 1180)
BTN_SORT_DESC = (644, 996)
BTN_DECIDE = (378, 1078)

PLUS_X = (630, 674)
PLUS_Y = (555, 1015)
SCROLL_PX = 350
SCROLL_X = 360
SCROLL_FROM_Y = 900
SCROLL_MS = 250          # 60 帧下 250ms 即可触发滚动，再慢就卡手感
SETTLE_AFTER_TAP = 0.9   # 点完等界面反应
SETTLE_AFTER_SWIPE = 1.1 # 滑完等列表停稳（等不够会截到旧帧 → 点空）
MAX_EMPTY_SCROLL = 12   # 连续这么多屏都没有新 + 就收工（买一行后列表会跳回顶部，12 屏够重滚）
MAX_SCROLL = 25         # 单次买入最多滑这么多屏，硬上限，保证一定停
PT_FLOOR = 160           # 最便宜技能的价格；Pt 低于它就没得买了（用户 10:05 提议的保险）


def shoot(name: str) -> np.ndarray:
    p = DBG / f"skill_{name}.png"
    N.shot(str(p))
    return np.asarray(Image.open(p).convert("RGB")).astype(int)


def plus_ys(img: np.ndarray) -> list[int]:
    """右列绿色 + 按钮的 y 中心（自上而下）。"""
    r = img[:, :, 0]
    g = img[:, :, 1]
    b = img[:, :, 2]
    band = (slice(PLUS_Y[0], PLUS_Y[1]), slice(PLUS_X[0], PLUS_X[1]))
    hit_rows = (
        (g[band] > 150) & (g[band] - r[band] > 45) & (g[band] - b[band] > 55)
    ).any(axis=1)

    raw: list[tuple[int, int]] = []
    run = None
    for i, hit in enumerate(hit_rows):
        y = PLUS_Y[0] + i
        if hit and run is None:
            run = y
        elif not hit and run is not None:
            if y - run >= 14:
                raw.append((run, y))
            run = None
    if run is not None:
        raw.append((run, PLUS_Y[0] + len(hit_rows)))

    # 合并挨得极近的两段（同一颗 + 被抗锯齿/文字噪点切开），
    # 否则会给同一行返回两个 y，点两次就把技能从购物车取消。
    merged: list[list[int]] = []
    for a, b in raw:
        if merged and a - merged[-1][1] < 40:
            merged[-1][1] = b
        else:
            merged.append([a, b])
    return [(a + b) // 2 for a, b in merged]


def _swipe(from_y: int, to_y: int, ms: int) -> None:
    task_input_gate.wait_ready()
    config = device.load_runtime_config()
    address = device.resolve_mumu_address(config=config)
    subprocess.run(
        [str(config.adb_executable), "-s", address, "shell", "input", "swipe",
         str(SCROLL_X), str(from_y), str(SCROLL_X), str(to_y), str(ms)],
        capture_output=True, timeout=20,
    )


def swipe_up(do: bool) -> None:
    """列表区上滑 SCROLL_PX（看下面的技能）。"""
    print(f"  滚动 {SCROLL_PX}px", flush=True)
    if do:
        _swipe(SCROLL_FROM_Y, SCROLL_FROM_Y - SCROLL_PX, SCROLL_MS)


def pt_value() -> int | None:
    """读出「現有技能Pt」的数值（读不到返回 None）。

    2026-11-02 10:05 用户提议：直接看 Pt —— 低于最便宜技能的价格（约 160）
    就说明买不动了。这比"滑到底"硬可靠，所以既当收工判据，也当买完后的自检。
    实测布局：「現有技能Pt」在 (320,405)，数值在它右边同一行，如 '107' (555,404)。
    """
    return pt_from_blocks(N.ocr())


def pt_from_blocks(blocks: list[dict]) -> int | None:
    """Extract the on-screen balance, never a skill price on a lower row."""
    anchor: tuple[int, int, int] | None = None
    for b in blocks:
        if "Pt" in b.get("text", "") or "PT" in b.get("text", ""):
            x, y, w, _h = b["box"]
            anchor = (x + w, y)
            break
    best: int | None = None
    for b in blocks:
        x, y, w, _h = b["box"]
        digits = "".join(c for c in b.get("text", "") if c.isdigit())
        if not digits or len(digits) > 5:
            continue
        if anchor is not None:
            ax, ay = anchor
            if abs(y - ay) <= 14 and x >= ax - 20:
                return int(digits)
        elif 390 <= y <= 455:                       # 兜底：只认表头那一条
            best = int(digits)
    return best


APPLY_FILTER = False      # 2026-11-03 19:30 关掉：见下面 open_settings 的注释


def open_settings(do: bool) -> None:
    """（已停用）切「预设筛选 + 灵感Lv」。

    停用原因（2026-11-03 19:30 实机）：技能页改版后，筛选区移到了**顶部**
    （「技能篩選 / 未設定 / 變更」在 y≈330），而这里用的坐标还是旧版右下角的
    (496,996) —— 在现在的布局里那是**列表行**，点下去会打开技能详情而不是筛选，
    而且「未設定」本来就代表没加筛选、列表是全的，根本不需要设。
    """
    if not APPLY_FILTER:
        print("[1] 跳过筛选设定（列表已是「未設定」全量，且旧坐标会点错行）",
              flush=True)
        return
    if not do:
        print(f"[1] 会点 预设{BTN_PRESET} → 灵感Lv{RADIO_INSPIRE} → OK{BTN_DIALOG_OK}")
        return
    N.tap_at(*BTN_PRESET, "预设", wait=1.6)
    N.tap_at(*RADIO_INSPIRE, "灵感Lv", wait=1.2)
    N.tap_at(*BTN_DIALOG_OK, "OK", wait=1.8)


def sort_desc(do: bool) -> None:
    """「升序/降序」是同一个开关，标签显示当前顺序：写「升序」才需要点一下。"""
    blk = N.find(N.ocr(), "升序", "降序", near_y=BTN_SORT_DESC[1])
    label = (blk or {}).get("text", "")
    if "升序" not in label:
        print(f"[2] 已是降序（标签「{label or '未读到'}」），不再点")
        return
    if not do:
        print(f"[2] 会点 降序{BTN_SORT_DESC}（标签「{label}」）")
        return
    N.tap_at(*BTN_SORT_DESC, "降序", wait=1.8)


def owned_rows() -> list[int]:
    """已加进购物车（显示「已獲得」）的行中心 y，用来跳过它的 + 按钮。

    重复点同一行会把技能从购物车移掉，所以必须先排除。
    """
    ys: list[int] = []
    for b in N.ocr():
        if "已獲得" in b.get("text", "") or "已获得" in b.get("text", ""):
            x, y, w, h = b["box"]
            ys.append(y + h // 2)
    return ys


def candidates(img: np.ndarray) -> list[int]:
    """当前屏「还能买」的 + 按钮 y。

    2026-11-02 09:44 实证（截图 skill_t2.png）：已加进购物车的行，右侧 + 会变成
    **暗绿色（禁用）**，左侧「−」才是亮绿；所以"亮绿 +"本身就已经排除了买过的行。
    以前每轮都再跑一次 OCR 找「已獲得」做二次过滤 —— 又慢（一次 1~3 秒）
    又不可靠（OCR 偶尔漏读 → 重复点同一行 → 把技能从购物车**取消**掉）。
    现在只用颜色，不再依赖 OCR。
    """
    return plus_ys(img)


def list_hash(img: np.ndarray) -> bytes:
    """列表可视区的指纹，用来判断「滚到底了、画面不再变化」。"""
    return img[560:1010, 20:700].tobytes()


def list_sig(img: np.ndarray) -> np.ndarray:
    """列表可视区的**容忍式**签名（缩到 32×24 灰度），用来判断"这一屏内容换没换"。

    不能用 list_hash 逐字节比：滑到底时列表会回弹、还有滚动动画，
    像素级必然不同 → 会被误判成"滚动了" → 一直往下滑不停
    （2026-11-02 10:02 用户当场看到"脚本会一直往下滑，不会停止"）。
    """
    band = img[560:1010, 20:700, :3].astype(np.float32)
    h, w = band.shape[:2]
    bh, bw = h // 24, w // 32
    small = band[: bh * 24, : bw * 32].reshape(24, bh, 32, bw, 3).mean(axis=(1, 3))
    return small.mean(axis=2)                      # 24×32 灰度


def _moved(a: np.ndarray, b: np.ndarray, tol: float = 5.0) -> bool:
    """两帧的列表内容是否"真的换了位置"（平均灰度差超过 tol 才算）。"""
    return float(np.abs(a - b).mean()) > tol


def scroll_to_top(max_tries: int = 8) -> None:
    """把列表滚到最顶：反复**下拖**直到画面不动。

    为什么需要它（2026-11-03 19:55）：技能页会记住上次的滚动位置，
    如果上次看到一半，这一局就只从中间开始买，上面的技能永远买不到 ——
    表现就是"Pt 花不完"。所以每次进入购买流程都先归位到顶部。
    """
    prev = None
    for _ in range(max_tries):
        cur = list_sig(shoot("top"))
        if prev is not None and float(np.abs(cur - prev).mean()) <= 3.0:
            print("  已在列表顶部", flush=True)
            return
        _swipe(SCROLL_FROM_Y - 320, SCROLL_FROM_Y, 800)
        time.sleep(1.2)
        prev = cur
    print("  ⚠️ 归位到顶部试了 8 次仍有余量，继续往下买（可能漏掉顶部几行）", flush=True)


def scroll_list() -> bool:
    """向下滚一屏，并**验证列表真的移动了**；返回是否移动。

    两处历史教训：
      1. 2026-11-02 10:00：`input swipe` 在这张列表上会静默失败（列表没动），
         代码却以为滚了 → 误判"加完"。
      2. 2026-11-02 10:02：反过来，用逐字节比指纹，滑到底的回弹/动画也算"变了"
         → 一直往下滑不停。所以改成 32×24 灰度 + 平均差阈值。
    """
    before = list_sig(shoot("mv"))
    # 2026-11-03 19:55 用户提醒"pt 是可以花完的"：怀疑快滑触发惯性滑行（fling），
    # 一次跳过好几行 → 只买到 9 个就"到底"。改成缓拖（约 400px/s，低于惯性阈值），
    # 一次只滚一屏，宁可慢也不能漏行。
    for dist, ms in ((SCROLL_PX, 800), (420, 900), (500, 1000)):
        _swipe(SCROLL_FROM_Y, SCROLL_FROM_Y - dist, ms)
        time.sleep(1.3)                            # 等回弹/动画停稳再取帧
        if _moved(before, list_sig(shoot("mv"))):
            return True
    return False


def buy_loop(do: bool, limit: int) -> int:
    """循环买技能：本屏有 + 就点，没有就向下滑，直到"滑了也没变化"才收工。

    ⚠️ 2026-11-02 08:47 用户发现评分只有 2.9w~3w（正常应 3.7w~4w）：
    昨晚为防"滑动两次"加的补丁里，**第一张无 + 的帧就被记进了 last**，
    于是 0.7 秒后重拍还是同一帧 → 立刻判定"到底"→ 一次都没滑过，
    每局只买到首屏那 2 个技能（skill_pt 一直卡在 4900 上下不动）。
    现在的判据只有一条：**滑动之后画面完全没变** 才算到底。
    """
    tapped = 0
    empty = 0
    scrolls = 0
    recoveries = 0
    last_recovery_tapped = -1
    done_ys: list[int] = []
    # 进场取证（纯 OCR，不截图，不影响帧序列）：记下这一屏到底有什么。
    try:
        _bl = [b for b in N.ocr() if b.get("box")]
        _txt = "".join(b.get("text", "") for b in _bl)
        (DBG / "skill_rows_start.txt").write_text(
            chr(10).join(f"{b['box']}  {b.get('text','')}" for b in _bl),
            encoding="utf-8")
        print(f"  🗒 进场取证：{len(_bl)} 块文字 → _debug/skill_rows_start.txt",
              flush=True)
        # 2026-11-03 19:00 实证：结算脚本第二次进 buy_loop 时，画面其实还停在
        # 「培育結束確認」面板上（那屏没有列表），于是永远"找不到 +"→ 直接收工。
        # 这里先认页，不在技能页就干净退出，让调用方自己回去点「技能」。
        if not any(k in _txt for k in ("技能篩選", "技能筛选", "獲得技能", "进化技能", "進化技能")):
            print("  ⚠️ 当前不在技能页（没看到「技能篩選/獲得技能」）→ 不买，交给调用方",
                  flush=True)
            return 0
        # 展开的说明让一屏只能放 3 行，切成紧凑模式能放 4~5 行，少滑好几次
        if "省略說明OFF" in _txt or "省略说明OFF" in _txt:
            print("  🔧 列表是展开模式 → 点「省略說明」切紧凑", flush=True)
            N.tap_at(99, 990, "省略說明", wait=2.0)
        if do:
            # 技能页会记住上次的滚动位置，不归位就会从中间开始买 → Pt 花不完
            scroll_to_top()
    except RuntimeError:
        # An input may already have happened; never continue on an uncertain click.
        raise
    except Exception as _e:
        print(f"  ⚠️ 进场取证失败：{_e}", flush=True)
    pt0 = pt_value()
    if pt0 is not None:
        print(f"  起始 Pt={pt0}", flush=True)
        if pt0 < PT_FLOOR:
            print(f"  Pt={pt0} < {PT_FLOOR}（最便宜技能价格）→ 无可买，直接收工", flush=True)
            return 0
    for _ in range(limit):
        img = shoot("scan")
        ys = candidates(img)
        # 同一屏里已经点过的行别再点（点第二次会把技能从购物车取消）
        ys = [y for y in ys if all(abs(y - d) > 25 for d in done_ys)]
        if ys:
            empty = 0
            y = ys[0]
            print(f"  + y={y} → 点 (645,{y})", flush=True)
            if not do:
                break
            N.tap_at(645, y, "加点", wait=0.8)
            done_ys.append(y)
            time.sleep(SETTLE_AFTER_TAP)
            tapped += 1
            continue

        print(f"  本屏无 +（已买 {tapped}），准备下滑", flush=True)
        if not do:
            break
        done_ys = []                 # 换了屏，行位置全变了，清空
        # 先等一帧，确认上一张不是"列表还在惯性滚动"时截到的旧帧
        time.sleep(0.6)
        if candidates(shoot("scan")):
            continue
        # 三道保险：滑不动 / 连续多屏没有 + / 总滑动次数上限
        if not scroll_list():
            pt = pt_value()
            print(f"  滑动后列表未变，当前Pt={pt if pt is not None else '未读到'}", flush=True)
            # A failed swipe can leave the list at a stale offset. If points remain,
            # rewind once and rescan already-visible rows before declaring the list exhausted.
            if ((pt is None or pt >= PT_FLOOR) and recoveries < 3
                    and tapped > last_recovery_tapped):
                before = list_sig(shoot("recover_before"))
                scroll_to_top()
                after = list_sig(shoot("recover_after"))
                if _moved(before, after):
                    recoveries += 1
                    last_recovery_tapped = tapped
                    empty = 0
                    done_ys = []
                    print(f"  ⚠️ Pt仍可用且列表未动：回顶重扫（{recoveries}/3）", flush=True)
                    continue
                print("  ⚠️ 回顶后画面仍未变化；停止并保留未花完Pt的证据", flush=True)
            # Keep an OCR snapshot to distinguish an exhausted list from a failed swipe.
            try:
                _bl = [b for b in N.ocr() if b.get("box")]
                (DBG / "skill_rows.txt").write_text(
                    chr(10).join(f"{b['box']}  {b.get('text','')}" for b in _bl),
                    encoding="utf-8")
                print(f"  🗒 列表取证：{len(_bl)} 块文字 → _debug/skill_rows.txt",
                      flush=True)
            except Exception as _e:
                print(f"  ⚠️ 取证失败：{_e}", flush=True)
            # Keep a fresh balance even when the list is genuinely exhausted.
            break
        scrolls += 1
        empty += 1
        # 最硬的一道，按用户 10:08 的要求：**每滑 3 屏查一次 Pt**。
        # 低于最便宜技能的价格（160）就买不动了，收工；否则继续往下找。
        if scrolls % 3 == 0:
            pt = pt_value()
            if pt is not None:
                print(f"  已滑 {scrolls} 屏，Pt={pt}", flush=True)
                if pt < PT_FLOOR:
                    print(f"  Pt={pt} < {PT_FLOOR} → 买不动了，收工", flush=True)
                    break
        if empty >= MAX_EMPTY_SCROLL:
            print(f"  连续 {empty} 屏没有新 +，判定加完", flush=True)
            break
        if scrolls >= MAX_SCROLL:
            print(f"  已滑 {scrolls} 屏（达上限），收工", flush=True)
            break
    pt_final = pt_value()
    if pt_final is not None:
        print(f"  技能列表结束时剩余 Pt={pt_final}", flush=True)
    return tapped


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="只打印计划，不点击")
    ap.add_argument("--commit", action="store_true", help="买完按「决定」")
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--skip-settings", action="store_true",
                    help="跳过 预设/灵感 设置（已设过时用）")
    args = ap.parse_args()
    do = not args.dry
    t0 = time.perf_counter()

    if not args.skip_settings:
        open_settings(do)
    sort_desc(do)
    n = buy_loop(do, args.limit)
    print(f"共点 {n} 次 +，用时 {time.perf_counter() - t0:.1f}s")

    if args.commit:
        if args.dry:
            print(f"会点 决定{BTN_DECIDE}")
        else:
            N.tap_at(*BTN_DECIDE, "决定", wait=2.0)
            print("已按决定")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
