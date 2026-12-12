"""技能列表全量体检：从顶部滑到底，逐屏记录「有哪些技能行、几颗 +」。

用途（2026-11-03 用户反馈"正常来说 pt 是可以花完的"）：
    脚本一局只买到 9 个技能、Pt 还剩 3335 花不掉。到底是
      (a) 列表本来就那么短（这局角色可买的技能少），还是
      (b) 我的滑动漏行了（fling 惯性一次跳好几屏）？
    光看日志分不清，所以把整个列表拍下来数一遍。

用法（需要游戏停在「獲得技能」页）：
    PYTHONPATH=py_libs python tools/skill_probe.py
输出：_debug/probe/screen_01.png + screen_01.txt ... 以及屏幕上的汇总。
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np
from PIL import Image

import nav_lib as N
import skill_buy as SB

OUT = Path(__file__).resolve().parent.parent / "_debug" / "probe"
# 缓拖：800ms 走 320px ≈ 400px/s，远低于会触发惯性滑行的速度，
# 保证一次只滚一屏，不会跳行（fling 是"漏买"的头号嫌疑）
DRAG_X = 360
DRAG_FROM_Y = 950
DRAG_TO_Y = 630
DRAG_MS = 800


def grab(tag: str) -> tuple[np.ndarray, list[dict]]:
    p = OUT / f"{tag}.png"
    N.shot(str(p))
    img = np.asarray(Image.open(p).convert("RGB")).astype(int)
    return img, [b for b in N.ocr() if b.get("box")]


def row_names(blocks: list[dict]) -> list[tuple[int, str]]:
    """列表行名：x 在 130~300 之间、y>460 的文字块（技能名都在这一列）。"""
    out = []
    for b in blocks:
        x, y, w, h = b["box"]
        if 120 <= x <= 300 and y > 460 and len(b.get("text", "")) >= 2:
            out.append((y + h // 2, b["text"]))
    return sorted(out)


def drag_up() -> None:
    subprocess.run(
        [SB.ADB, "-s", SB.ADDR, "shell", "input", "swipe",
         str(DRAG_X), str(DRAG_FROM_Y), str(DRAG_X), str(DRAG_TO_Y), str(DRAG_MS)],
        capture_output=True, timeout=20,
    )
    time.sleep(1.4)


def drag_down() -> None:
    subprocess.run(
        [SB.ADB, "-s", SB.ADDR, "shell", "input", "swipe",
         str(DRAG_X), str(DRAG_TO_Y), str(DRAG_X), str(DRAG_FROM_Y), str(DRAG_MS)],
        capture_output=True, timeout=20,
    )
    time.sleep(1.4)


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    img, blocks = grab("screen_00")
    txt = "".join(b.get("text", "") for b in blocks)
    if not any(k in txt for k in ("技能篩選", "獲得技能", "進化技能")):
        print("❌ 当前不在技能页，先让游戏停在「獲得技能」页")
        print("   画面文字：", txt[:120])
        return 2
    if "省略說明OFF" in txt:
        print("🔧 先切紧凑模式（展开模式一屏只放 3 行）")
        N.tap_at(99, 990, "省略說明", wait=2.0)
        img, blocks = grab("screen_00")

    # ① 先回到列表顶部：反复下拖直到画面不动
    print("⬆️ 回到列表顶部…")
    prev = SB.list_sig(img)
    for _ in range(8):
        drag_down()
        img, blocks = grab("top")
        cur = SB.list_sig(img)
        if float(np.abs(cur - prev).mean()) <= 3.0:
            break
        prev = cur
    print("   已在顶部")

    # ② 一屏一屏往下，记录每屏的行名与 + 数量
    seen: list[str] = []
    total_plus = 0
    prev_sig = SB.list_sig(img)
    for i in range(1, 21):
        img, blocks = grab(f"screen_{i:02d}")
        plus = SB.plus_ys(img)
        total_plus += len(plus)
        names = row_names(blocks)
        (OUT / f"screen_{i:02d}.txt").write_text(
            "\n".join(f"{y:>5}  {'★' if any(abs(y - p) < 60 for p in plus) else ' '}  {t}"
                      for y, t in names)
            + f"\n\n+ 的 y：{plus}\n",
            encoding="utf-8",
        )
        print(f"\n— 第 {i} 屏（+ {len(plus)} 个）—")
        for y, t in names:
            mark = "★可买" if any(abs(y - p) < 60 for p in plus) else "   "
            print(f"   {mark} {t}")
            if t not in seen:
                seen.append(t)

        cur_sig = SB.list_sig(img)
        moved = float(np.abs(cur_sig - prev_sig).mean()) > 3.0
        if not moved:
            print("\n列表到底（拖动后画面不动）")
            break
        prev_sig = cur_sig
        drag_up()

    print("\n" + "=" * 46)
    print(f"合计：滚了 {i} 屏，累计见到 {len(seen)} 个技能，可买 + 共 {total_plus} 个")
    print("技能名：", "、".join(seen))
    print(f"截图与明细在 {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
