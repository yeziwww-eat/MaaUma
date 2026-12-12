"""从真实截图里裁出模板（一次性、可复现）。

为什么不手工截图存图：模板的"来源"必须留痕 —— 哪张图、哪个坐标、什么时候裁的。
否则半年后没人说得清这张 11 KB 的小图代表什么，也没法判断它是不是在错误的分辨率下裁的。

用法：
    python tools/nav/build_templates.py            # 全量重建
    python tools/nav/build_templates.py --list     # 只看会裁哪些
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

from nav.screens import templates_dir     # noqa: E402

# 每个模板的来源：[源图相对路径, (x1, y1, x2, y2)]
# 源图都是 `_debug/` 下今天真机抓到的截图；坐标已目视核对过（见 _debug/anchor_candidates.png）
SOURCES: dict[str, tuple[str, tuple[int, int, int, int]]] = {
    "home_选单.png":    ("_debug/home.png",         (617, 28, 706, 98)),
    # 主页首选锚点：底部导航栏「主頁面」页签图标（固定控件，不随段位/活动横幅变）。
    # 原 home_badge 是 TEAM-RANK 徽章，升到 UF4 后 UF3 样本就匹配不上
    # —— 2026-11-02 17:50 实测主页被认成 unknown 0.45。
    "home_tab.png":     ("_debug/final.png",        (280, 1195, 440, 1280)),
    "home_badge.png":   ("_debug/home.png",         (18, 18, 140, 112)),
    # 履历页标题「自主訓練培育履歷」：样本原先取自 now2.png（那其实是因子页），
    # 导致 history 屏 TP 0.102 一直认不出 → 结算在履历页空转。改成真机履历帧。
    "history_title.png": ("_debug/stuck2.png",      (88, 18, 540, 78)),
    "gacha_banner.png": ("_debug/after_cancel.png", (0, 8, 205, 62)),
    "gacha_btn1.png":   ("_debug/after_cancel.png", (258, 983, 412, 1078)),

    # ---- 以下 4 张来自 2026-11-01 16:09 那次真实开局（被动采集 + 重命名后的样本）----
    # 选模式 / 选马娘 / 编组支援 / 消耗确认 —— 练级流程里最关键的 4 屏
    # 坐标来自 _debug/grid_top.png 的网格目视核对（别再猜）
    "mode_title.png":   ("_debug/shots/1101-160910_mode.png",          (235, 45, 485, 92)),
    "spend_title.png":  ("_debug/shots/1101-160930_spend_confirm.png", (235, 45, 485, 92)),
    "uma_title.png":    ("_debug/shots/1101-160916_uma.png",           (8, 185, 205, 220)),
    "home_icons.png":   ("_debug/home.png",                            (505, 1048, 700, 1108)),

    # ---- 赛后收尾三屏（2026-11-02 15:15 真机取证，源图是 unk_arena_*.png）----
    # 以前这三屏认不出，全靠盲点固定坐标 (371,1104) —— 实测那个点落在按钮上方空白处，
    # 点 10 次都推不动，只能人工点（用户 15:07 反馈"盲点点不通"）。
    # 演出屏不能用 WIN 徽标 —— 结算页中央也有 WIN 大字，会 1.0 误判。
    # 改用演出屏独有的「右下角 ⏩ 快进键」（655,1165 附近）。
    "arena_win.png":    ("_debug/unk_arena_08.png", (620, 1120, 700, 1210)),
    # ROI 收到「勝利報酬」四个金字本身（原来取的是整条浅色标题带，
    # 结果在「限時特賣開放」弹窗上 FP=0.95 —— 两者那块区域都是浅色空白）
    "arena_reward.png": ("_debug/reward_now.png", (225, 95, 495, 165)),
    "arena_done.png":   ("_debug/unk_arena_18.png", (196, 336, 520, 470)),  # 「WIN 最高分數」块
    "arena_race_end.png": ("_debug/race_end_sample.png", (155, 30, 520, 88)),  # 「競賽結束」标题字
    "arena_done2.png":  ("_debug/arena_done_sample2.png", (196, 336, 520, 470)),  # WIN 块（無「再次參賽」变体）
    "arena_done_lose.png": ("_debug/arena_after.png", (196, 336, 520, 470)),  # LOSE 变体，同一居中「繼續」出口
    # ---- 竞技场三屏（2026-11-01 手工巡游采集，坐标按 _debug/arena_grid.png 网格目视核对）----
    "arena_race_title.png":  ("_debug/shots/1101-164349_arena_step1.png", (15, 170, 175, 220)),
    "arena_lobby_logo.png":  ("_debug/shots/1101-164418_arena_top.png",   (130, 330, 600, 400)),
    "arena_select_title.png":("_debug/shots/1101-164452_arena_match.png", (280, 196, 450, 236)),

    # ---- 首页：两个锚点必须同时命中（单锚点都撞过，见 screens.py 注释）----
    "home_menu.png":       ("_debug/home.png", (612, 44, 676, 88)),
    "home_nav_active.png": ("_debug/home.png", (492, 1182, 658, 1268)),

    # ---- 竞技场另三屏（2026-11-01 手工巡游采集，坐标按 _debug/arena3grid.png 核对）----
    "arena_entry_race2.png": ("_debug/shots/1101-165115_arena_entry.png",       (20, 765, 205, 802)),
    "arena_item_title.png":  ("_debug/shots/1101-165223_arena_item_select.png", (368, 872, 648, 942)),
    "arena_result_btn.png":  ("_debug/shots/1101-165437_arena_result.png",      (228, 1142, 492, 1218)),

    # ---- 资源补充两屏（2026-11-01 真机采集）----
    # 只留"宝石那一行"的图标+文字：同一块在 回復TP 和 回復RP 两个面板里完全一样，
    # 所以一张图能覆盖两种资源；而数值/数量一直在变，不能进模板。
    "refill_panel.png":  ("_debug/refill_panel.png",   (142, 138, 205, 205)),
    # 使用道具的确认框：取「取消 + OK」这一行按钮，这是要动手的地方，结构也最独特
    "refill_confirm.png":("_debug/refill_confirm.png", (55, 858, 670, 940)),

    # team（編組支援）暂时没有真实样本：16:09 那批"team"其实是「最後確認」页，
    # 已在 selfcheck 里被 FP=1.000 抓出来。等下次开局的被动采集补上再登记。

    # ---- 育成结算流程五屏（2026-11-01 19:1x~20:1x 真机走通那一次的真实截图）----
    # 这一轮把「主页点育成卡 → 前往培育 → 履历 → 培育結束確認 → 技能加点 →
    # 进化 → 评价 → 回主页」全程走完，坐标都是当场目视核对过的。
# 面板取「前往培育」这颗按钮：绿标题条太通用，实测 FP=1.000（被别的绿条命中）
    "train_panel.png": ("_debug/s1_after_card.png", (376, 796, 658, 869)),
    "train_end.png":   ("_debug/r20_confirm.png",   (8, 4, 215, 44)),
    "skill_page.png":  ("_debug/r4_skill.png",      (8, 4, 165, 44)),
# 进化页取底部固定说明「請選擇技能的進化」，绿标题条同样太通用
    "train_evo.png":   ("_debug/r22_ended.png",     (245, 1090, 480, 1130)),
    # 评价页取「主要獲勝經歷」这个固定标题，不取"9 戰 9 勝"（每局都会变）
    # 评价页每局内容都变，只能用固定标题「主要獲勝經歷」；样本换成 22:09 的真机帧
    "train_rank.png":  ("_debug/now7.png",         (345, 694, 692, 726)),
    # 进化页左侧的勾选框（多组/多屏都要靠它定位，所以单独留一张小图）
    "evo_check.png":   ("_debug/r22_ended.png",     (40, 325, 86, 368)),
    # 「選擇覺醒技能進化」：红字提示是这屏独有的固定文案（绿标题条会撞车）
    "awaken_warn.png": ("_debug/stuck_now.png",     (195, 1098, 535, 1130)),
    # 同一屏左侧的单选框（进化项在上、不進化在下 → 取最上面那个）
    "awaken_radio.png": ("_debug/stuck_now.png",    (40, 448, 82, 486)),
    # 底部绿色「繼續」按钮：白字绿底 OCR 常读不出，靠这张小图兜住所有结果页
    "btn_continue.png": ("_debug/now7.png",         (220, 1130, 500, 1216)),
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", help="只列出会裁什么，不写文件")
    args = ap.parse_args()

    try:
        from PIL import Image
    except Exception:
        print("❌ 需要 Pillow（py_libs 里已有）")
        return 1

    out = templates_dir()
    if not args.list:
        out.mkdir(parents=True, exist_ok=True)

    rc = 0
    for name, (src, box) in SOURCES.items():
        p = ROOT / src
        if not p.exists():
            print(f"⚠️ 跳过 {name}：源图不存在 {src}")
            rc = 1
            continue
        x1, y1, x2, y2 = box
        w, h = x2 - x1, y2 - y1
        print(f"{name:20} ← {src}  box=({x1},{y1},{x2},{y2})  {w}×{h}")
        if args.list:
            continue
        im = Image.open(p).convert("RGB")
        if im.size != (720, 1280):
            print(f"  ❌ 源图分辨率 {im.size} 不是 720×1280，裁出来的模板会错位")
            rc = 1
            continue
        crop = im.crop(box)
        dst = out / name
        crop.save(dst)
        print(f"  ✅ {dst.relative_to(ROOT)}  {dst.stat().st_size} B")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
