"""队伍竞技场：单场自动打（识图版）。

为什么重写
----------
老的 `MaaUma/assets/resource/pipeline/team_race.json` 是「全屏 OCR 关键词 + 固定坐标」，
认不出画面时会"底部盲点试探"（真机日志里出现过），而且踩不到"選擇道具"那条红线屏。
这里按项目规矩重做：**屏身份一律用模板 + ROI 认**（`tools/nav/identify.py`），
OCR 只用来读按钮文字和做红线断言。

流程（2026-11-01 手工巡游实测）
------------------------------
    主页 --点「競賽」导航(545,1215)--> 竞赛页 --点「隊伍競技場」-->
    大厅 --点「隊伍競賽」--> 选对手 --点第 N 行--> 报名页 --点「繼續」-->
    選擇道具页（**红线**）--直接点「參賽！」--> 战斗中 --(TAP 演出只等不点)-->
    结果页 --点「觀看所有競賽結果」--> 演出 --回到大厅/主页

用法
----
    python tools/arena.py --opponent 1            # 打第 1 个对手
    python tools/arena.py --opponent 2 --dry-run  # 安全退出，不读取或操作设备
    python tools/arena.py --opponent 1 --timeout 420

退出码：0 打完（回到大厅/主页）／1 失败／2 红线拒绝／79 原检查点待核
"""

from __future__ import annotations

import argparse
from contextvars import ContextVar
import os
from pathlib import Path
import sys
import tempfile
import time
import uuid

REPO_ROOT = Path(__file__).resolve().parents[1]
_TOOLS = REPO_ROOT / "tools"
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))

import nav_lib as _nav                          # noqa: E402
from task_input_gate import TaskGameExited, TaskLoadingCancelled, TaskLoadingTimeout  # noqa: E402

ROOT = REPO_ROOT
TMP_SHOT = ROOT / "_debug" / "_arena_ident.png"
_capture_path: ContextVar[Path | None] = ContextVar("arena_capture_path", default=None)
FULL_SCREEN = (0, 0, 720, 1280)
ITEM_SUBMIT_ROI = (442, 878, 128, 40)
ENTRY_FRAME_WINDOW = 30.0
ENTRY_CHECKPOINT_ATTEMPTS = 3

# ---------------------------------------------------------------- 坐标（真机实测，720×1280）
NAV_RACE = (545, 1215)          # 底部导航「競賽」
# ⚠️ 底部导航各页签 x 坐标实测：主頁面≈355、競賽≈545、轉蛋≈575（**别点 575，那是转蛋**）
OPPONENT_Y = {1: 370, 2: 670, 3: 980}   # 选对手页第 N 行的中心 y（行高约 280）
OPPONENT_X = 135                        # 点左端队伍徽章那块，避开右侧角色立绘
ENTRY_CONTINUE = (357, 1085)            # 报名页「繼續」
RACE_END_CONTINUE = (371, 1104)         # 「競賽結束」五场结果页底部的「繼續」
# ---- 赛后收尾三屏的真实按钮（2026-11-02 15:15 实拍取证）----
# 以前只有 RACE_END_CONTINUE=(371,1104)，实测那个点在按钮**上方空白**（差 75px），
# 点 10 次都推不动，只能人工点（用户原话"盲点点不通，我手动点的"）。
WIN_TAP = (360, 640)                    # 胜利/失败演出：TAP 任意处推进
REWARD_CONTINUE = (360, 1179)           # 「勝利報酬」底部绿色大按钮
DONE_CONTINUE = (573, 1179)             # 竞技场结算页右下「繼續」
DONE_REMATCH = (190, 1179)              # ⚠️ 左边「再次參賽」会再花 RP —— 永远不点
RACE_END_CONTINUE2 = (360, 1114)        # 「競賽結束」五场结果列表底部绿色「繼續」
ITEM_ENTRY_OK = (505, 905)              # 選擇道具页「參賽！」
RESULT_WATCH = (360, 1180)              # 结果页「觀看所有競賽結果」

# 红线：这些字样出现在屏幕上就立即退出，绝不点
# 注意：**不能**把「轉蛋」本身当红线 —— 主页/底部导航到处都有「轉蛋」入口，
# 整屏一搜就误报（2026-11-01 实测：脚本刚起步就把自己判成红线退出）。
# 转蛋页的身份交给模板锚点 gacha；这里只留"花钱"字样。
REDLINE_WORDS = ("購買寶石", "购买宝石", "兌換寶石", "兑换宝石", "有償", "彩虹結晶", "付費")


def _leave_shop() -> None:
    """买完后离开商店：优先点「返回」回竞技场；售罄时也走这条路。

    2026-11-02 17:45 用户指出的收尾：商店全买完后页面提示
    「抱歉，目前商品已經賣完了 / 本日開放次數 還剩 0 次」，
    左下角有个「返回」——点它回到竞技场继续跑，不用回主页。
    """
    for _ in range(2):
        blocks = screen_blocks()
        t = text_above_nav(blocks) if blocks else ""
        if "商店" not in t and "商店" not in t.replace(" ", ""):
            return
        b = find_btn(("返回",), blocks, y_min=1000, y_max=1150)
        if b is None:
            return
        print(f"  → 点「{b['text']}」｜离开商店 → 回竞技场", flush=True)
        _nav.tap_box(b, "离开商店", wait=2.6)


def _frame_path() -> Path:
    return _capture_path.get() or TMP_SHOT


def _save_win_sample() -> None:
    """演出屏只出现几秒，遇到就悄悄存一份，方便之后做/改模板。"""
    try:
        import shutil
        dst = ROOT / "_debug" / "win_sample.png"
        frame = _frame_path()
        if not dst.exists() and frame.exists():
            shutil.copy(frame, dst)
            print("  📸 已存演出屏样本 _debug/win_sample.png", flush=True)
    except Exception:
        pass


def shot_to_identify() -> dict | None:
    """截一帧做识图，返回 identify 的结果（失败返回 None）。"""
    try:
        from nav.identify import identify
        from story_dialogs import identify_dialog
    except Exception as exc:
        print(f"❌ 识图模块不可用：{exc}", flush=True)
        return None
    try:
        frame = _frame_path()
        frame.parent.mkdir(parents=True, exist_ok=True)
        observed_at = time.time()
        if not _nav.shot(str(frame)):
            return None
        if identify_dialog(frame) == "connection_error":
            return {"sid": "connection_error"}
        r = identify(str(frame))
        r["observed_at"] = observed_at
        # 认不出来的屏自动取证（2026-11-02 15:10 用户反馈"盲点点不通"）：
        # 存图 + 存这一帧的 OCR 文字，之后照着实拍做模板，别再靠固定坐标盲点。
        try:
            if isinstance(r, dict) and str(r.get("sid")) == "unknown":
                _dbg = ROOT / "_debug"
                _dbg.mkdir(parents=True, exist_ok=True)
                _n = len(list(_dbg.glob("unk_arena_*.png")))
                if _n < 40:
                    import shutil as _sh
                    _sh.copy(frame, _dbg / f"unk_arena_{_n:02d}.png")
                    (_dbg / f"unk_arena_{_n:02d}.txt").write_text(
                        _nav.text_of(_nav.ocr_saved_frame(str(frame), FULL_SCREEN)),
                        encoding="utf-8")
        except Exception as exc:
            _nav._warn_once("arena-unknown-forensics",
                            f"认不出的屏取证失败，这张实拍/OCR 没留下（不是判屏失败）"
                            f"（{type(exc).__name__}: {exc}）")
        return r
    except Exception as exc:
        print(f"⚠️ 识图失败：{exc}", flush=True)
        return None


NAV_TOP = 1150          # 底部导航栏的上沿；导航栏里的「轉蛋」是页签名，不是转蛋页


def screen_blocks() -> list[dict]:
    try:
        return _nav.ocr()
    except Exception as exc:
        _nav._warn_once("arena-screen-blocks",
                        f"整屏 OCR 失败，本次按「屏幕上没文字」处理"
                        f"（{type(exc).__name__}: {exc}）")
        return []


def screen_text(blocks: list[dict] | None = None) -> str:
    """整屏 OCR 文本：只用来读按钮文字/做红线断言，**不用来判屏**。"""
    b = blocks if blocks is not None else screen_blocks()
    try:
        return _nav.text_of(b)
    except Exception as exc:
        _nav._warn_once("arena-screen-text",
                        f"整屏 OCR 文字拼接失败，本次按空文本处理（红线断言会漏）"
                        f"（{type(exc).__name__}: {exc}），块数 {len(b or [])}")
        return ""


def text_above_nav(blocks: list[dict]) -> str:
    """只看底部导航栏以上部分的文字。

    底部导航永远写着「轉蛋」，整屏搜「轉蛋」会把每个页面都判成红线
    （2026-11-01 实测：竞技场脚本刚起步就自己退出了）。
    """
    return " ".join(str(b.get("text") or "") for b in blocks
                    if int((b.get("box") or [0, 0])[1]) < NAV_TOP)


def nav_bar_visible(blocks: list[dict]) -> bool:
    """底部导航栏在不在：用它在底部 ROI 里的三个页签名做断言。"""
    low = " ".join(str(b.get("text") or "") for b in blocks
                   if int((b.get("box") or [0, 0])[1]) >= NAV_TOP)
    # 实测：底部五个页签里 OCR 通常只能稳定认出「主頁面」（其余是小图标+小字）。
    # 所以只要在底部区域认到「主頁面」就认导航栏存在；整屏正文里的「主頁面」不会落在
    # 这个 y 区间，误判风险很低。
    return any(w in low for w in ("主頁面", "主页面", "MY PAGE"))


def redline_hit(text: str) -> str | None:
    for w in REDLINE_WORDS:
        if w in text:
            return w
    return None


def find_btn(text_words, blocks=None, y_min: int | None = None, y_max: int | None = None):
    """按文字找按钮。

    y_min / y_max 用来排除"同名的标题文字"——2026-11-02 17:30 实测：
    兑换确认框的标题是「確定要使用金幣兌換選擇的道具嗎？」，
    里面含「兌換」二字，子串匹配会命中标题(357,1045)而不是按钮(519,1180)，
    点下去毫无反应，白点一次。
    """
    b = blocks if blocks is not None else _nav.ocr()
    cands = [x for x in b if any(w in x.get("text", "") for w in text_words)]
    if y_min is not None or y_max is not None:
        def _cy(x):
            bx = x.get("box") or [0, 0, 0, 0]
            return bx[1] + bx[3] / 2
        cands = [x for x in cands
                 if (y_min is None or _cy(x) >= y_min)
                 and (y_max is None or _cy(x) <= y_max)]
    if not cands:
        return None
    # 优先完全等于关键词的（按钮通常就是短词），再按面积取最大
    exact = [x for x in cands if x.get("text", "").strip() in text_words]
    pool = exact or cands
    return max(pool, key=lambda x: (x.get("box") or [0, 0, 0, 0])[2])


def find_shop_select(blocks=None):
    """Find the shop toolbar's 全選 button, excluding product names and other text."""
    return find_btn(("全選", "全选"), blocks, y_min=850, y_max=1040)


def submitted_race_results_visible(entry_submitted: bool, blocks: list[dict]) -> bool:
    """A submitted race may skip the watch-all button and land on results.

    Record only explicit post-race headings, never a lobby/shop template or
    an entry page. Completion still requires a subsequent verified lobby.
    """
    if not entry_submitted:
        return False
    labels = {str(b.get("text") or "").replace(" ", "").strip() for b in blocks
              if 0 <= _nav.center(b)[1] < 1150}
    return bool(labels & {"競賽結束", "竞赛结束", "勝利報酬", "胜利报酬"})


def arena_completion_verified(sid: str, watched: bool, blocks: list[dict]) -> bool:
    if not watched or sid not in ("arena_lobby", "arena_race"):
        return False
    text = text_above_nav(blocks)
    return any(w in text for w in ("隊伍競技場", "队伍竞技场", "隊伍競賽", "队伍竞赛", "自訂配對賽"))


def same_frame_race_button(home_blocks, race_blocks):
    """Fail closed unless one frame proves home and one bounded race label."""
    from train_start import is_home_screen
    if not is_home_screen(home_blocks):
        return None
    text = _nav.text_of(home_blocks)
    if any(word in text for word in ("確認", "確定", "取消", "繼續培育", "刪除資料", "選擇道具", "編組支援", "开始培育", "開始培育", "寶石", "宝石")):
        return None
    matches = [b for b in race_blocks
               if str(b.get("text") or "").strip() in ("競賽", "竞赛", "競赛", "竞賽")
               and float(b.get("score") or 0) >= 0.55
               and 490 <= _nav.center(b)[0] <= 555 and 1220 <= _nav.center(b)[1] <= 1275]
    return matches[0] if len(matches) == 1 else None


def fresh_home_race_button():
    """Require two freshly captured, independently corroborated home frames."""
    points = []
    for _ in range(2):
        if not _nav.shot(str(_frame_path())):
            return None
        full = _nav.ocr_saved_frame(str(_frame_path()), (0, 0, 720, 1280))
        race = _nav.ocr_saved_frame(str(_frame_path()), (450, 1150, 150, 130), 4)
        button = same_frame_race_button(full, race)
        if button is None:
            return None
        points.append(_nav.center(button))
    if abs(points[0][0] - points[1][0]) > 8 or abs(points[0][1] - points[1][1]) > 8:
        return None
    return button


def opponent_cards_visible(blocks):
    """Recognize selection only with title, arena context and three ranked rows."""
    text = _nav.text_of(blocks)
    if not ('選擇對戰對手' in text and '隊伍競技場' in text):
        return False
    if any(w in text for w in ('取消', '確認', '确认', '寶石', '宝石', '選擇道具')):
        return False
    ranks = [b for b in blocks if 'TEAM' in str(b.get('text') or '').upper()
             and 'RANK' in str(b.get('text') or '').upper() and 50 <= _nav.center(b)[0] <= 240]
    return all(sum(1 for b in ranks if lo <= _nav.center(b)[1] <= hi) == 1
               for lo, hi in ((250, 330), (520, 600), (790, 870)))


def shop_exchange_completed(blocks):
    """Require the explicit result heading, including OCR mixed glyphs."""
    labels = {a + b + c + d for a in ('兌', '兑') for b in ('換', '换') for c, d in (('完', '畢'), ('完', '毕'), ('完', '成'))}
    return any(str(b.get('text') or '').strip() in labels and 15 <= _nav.center(b)[1] <= 140 for b in blocks or [])


def class_promotion_continue(blocks):
    """晋级领奖不等于参赛：双奖励锚点、等级行及唯一限定按钮才推进。

    2026-11-16：每周晋级页盖住大厅，旧模板连续 unknown 后退出。
    宝石可能是晋级奖励，不能仅因奖励含宝石就拒绝；消费词仍硬拒绝。
    """
    text = ''.join(_nav.text_of(blocks).split())
    if not (any(w in text for w in ('CLASS晉級', 'CLASS晋級', 'CLASS晋级', 'CLASS普級'))
            and any(w in text for w in ('首次晉級報酬', '首次晋級報酬', '首次晋级報酬', '首次晋级报酬'))
            and any('Lv.' in str(b.get('text') or '') for b in blocks)):
        return None
    if any(w in text for w in ('消耗', '購買', '购买', '有償', '回復', '取消', '再次參賽', '再次参赛')):
        return None
    buttons = [b for b in blocks if ''.join(str(b.get('text') or '').split()) in ('繼續', '继续')
               and float(b.get('score') or 0) >= .8
               and 300 <= _nav.center(b)[0] <= 420 and 1030 <= _nav.center(b)[1] <= 1130]
    return buttons[0] if len(buttons) == 1 else None


def story_unlock_close(blocks):
    """Close only the uniquely identified story-unlock notice, never a story."""
    text = _nav.text_of(blocks)
    if not ('開放賽馬娘故事' in text and '已可開放賽馬娘故事' in text):
        return None
    if any(w in text for w in ('消耗', '寶石', '宝石', '回復', '回复', '確認', '确认', '取消')):
        return None
    buttons = [b for b in blocks if str(b.get('text') or '').strip() in ('關閉', '关闭')
               and float(b.get('score') or 0) >= .7
               and 300 <= _nav.center(b)[0] <= 420 and 1140 <= _nav.center(b)[1] <= 1225]
    return buttons[0] if len(buttons) == 1 else None


def arena_done_continue(blocks):
    """Locate the explicit bottom-right continue on the race summary screen."""
    text = _nav.text_of(blocks)
    if not (any(w in text for w in ('隊伍競技場', '队伍竞技场'))
            and any(w in text for w in ('WIN', 'LOSE'))):
        return None
    if any(w in text for w in ('確認', '确认', '取消', '寶石', '宝石', '再次參賽', '再次参赛')):
        return None
    matches = [b for b in blocks if str(b.get('text') or '').strip() in ('繼續', '继续', '繼', '继')
               and 460 <= _nav.center(b)[0] <= 620
               and 1160 <= _nav.center(b)[1] <= 1260
               and float(b.get('score') or 0) >= .6]
    return matches[0] if len(matches) == 1 else None


def _post_race_layout(blocks):
    """Return a proven result layout; no button coordinates or actions."""
    text = _nav.text_of(blocks)
    if not (any(w in text for w in ('隊伍競技場', '队伍竞技场'))
            and any(w in text for w in ('LOSE', 'WIN'))):
        return None
    dual = (any(w in text for w in ('所有競賽結果', '所有競赛結果', '所有竞赛结果'))
            and any(w in text for w in ('再次參賽', '再次参賽', '再次参赛', '再次參赛')))
    # Some summary variants omit the 親密度/粉絲 heading. Require fan gains
    # in all three result rows instead; a lobby cannot prove completion.
    import re
    gains = [b for b in blocks if re.fullmatch(r"\+?[\d,]+人", str(b.get('text') or '').strip())]
    fan_rows = all(sum(1 for b in gains if lo <= _nav.center(b)[1] <= hi) >= 3
                   for lo, hi in ((640, 710), (840, 910), (1040, 1110)))
    single = (any(w in text for w in ('親密度', '亲密度')) and any(w in text for w in ('粉絲', '粉丝'))) or fan_rows
    if not (dual or single):
        return None
    if any(w in text for w in ('確認', '确认', '取消', '寶石', '宝石', '選擇道具')):
        return None
    return "dual" if dual else "single"


def post_race_continue(blocks):
    """Find an observed continuation in the proven result layout."""
    layout = _post_race_layout(blocks)
    if layout is None:
        return None
    matches = [b for b in blocks if str(b.get('text') or '').strip() in ('繼續', '继续', '繼', '继')
               and ((layout == 'dual' and 460 <= _nav.center(b)[0] <= 620)
                    or (layout == 'single' and 300 <= _nav.center(b)[0] <= 420))
               and 1160 <= _nav.center(b)[1] <= 1250
               and float(b.get('score') or 0) >= .6]
    return matches[0] if len(matches) == 1 else None


def post_race_continue_saved(frame, read_roi=None):
    """Read identity and enlarged button from one saved frame; never click."""
    read = read_roi or _nav.ocr_saved_frame
    full = read(str(frame), (0,0,720,1280), 1)
    forbidden = ('消耗','花費','花费','回復','恢复','回復','是否使用','購買','购买','取消','寶石','宝石')
    layout = _post_race_layout(full)
    if layout is None or any(w in _nav.text_of(full) for w in forbidden):
        return None
    known_buttons = [b for b in full if 1160 <= _nav.center(b)[1] <= 1250
                     and str(b.get('text') or '').strip() in ('繼續','继续','繼','继')]
    if len(known_buttons) > 1:
        return None
    roi = (440,1130,200,130) if layout == 'dual' else (280,1130,170,130)
    buttons = read(str(frame), roi, 3)
    if any(w in _nav.text_of(buttons) for w in forbidden):
        return None
    # ROI text cannot supply missing page identity; keep observed buttons only.
    candidates = [b for b in buttons if str(b.get('text') or '').strip() in ('繼續','继续','繼','继')]
    return post_race_continue([b for b in full if b not in known_buttons] + candidates)


def high_score_tap(blocks):
    """Identify only the post-race high-score overlay's explicit TAP."""
    text = _nav.text_of(blocks)
    if not any(s in text for s in ("更新高分紀錄", "更新高分纪录")):
        return None
    matches = [b for b in blocks if str(b.get("text") or "").strip().translate(str.maketrans("ＴＡＰｔａｐ", "TAPtap")).upper() == "TAP"
               and 250 <= _nav.center(b)[0] <= 470 and 1000 <= _nav.center(b)[1] <= 1150]
    return matches[0] if len(matches) == 1 else None


def arena_result_button(blocks):
    labels = {"觀看所有競賽結果", "观看所有竞赛结果"}
    matches = [b for b in blocks if str(b.get("text") or "").strip() in labels
               and 1050 <= _nav.center(b)[1] <= 1240]
    return matches[0] if len(matches) == 1 else None


def arena_entry_button(blocks):
    """Only a uniquely recognized, exact entry label can start the race."""
    words = {word + suffix for word in ("參賽", "参赛", "參赛", "参賽") for suffix in ("", "！", "!")}
    matches = [b for b in blocks if str(b.get("text") or "").strip() in words
               and 800 <= _nav.center(b)[1] <= 1050]
    return matches[0] if len(matches) == 1 else None


def _saved_entry_blocks(roi=FULL_SCREEN, scale=1):
    try:
        return _nav.ocr_saved_frame(str(_frame_path()), roi, scale)
    except OSError as exc:
        print(f"⚠️ 竞技场短链保存帧 OCR 失败：{exc}", flush=True)
        return []


def _unique_label(blocks, label, bounds=FULL_SCREEN, *, ignore_spaces=False):
    left, top, width, height = bounds
    matches = []
    for block in blocks:
        text = block.get("text")
        if ignore_spaces and isinstance(text, str):
            text = "".join(text.split())
        if text != label:
            continue
        x, y = _nav.center(block)
        if left <= x < left + width and top <= y < top + height:
            matches.append(block)
    if len(matches) == 1 and matches[0].get("score", 0) >= .8:
        return matches[0]
    return None


def _entry_continue_verified(blocks):
    button = _unique_label(blocks, "繼續")
    if button is None or _unique_label(blocks, "隊伍競技場", (0, 0, 180, 70)) is None:
        return False
    x, y, width, height = button["box"]
    click_x, click_y = ENTRY_CONTINUE
    return x <= click_x < x + width and y <= click_y < y + height


def _item_checkpoint_button(blocks, *, allow_local=False):
    if (_unique_label(blocks, "選擇道具", (260, 290, 200, 85)) is None
            or _unique_label(blocks, "消耗RP1", (420, 900, 185, 65), ignore_spaces=True) is None):
        return None
    button = arena_entry_button(blocks)
    if button is None:
        return None
    labels = ("參賽！", "參賽!")
    if allow_local and (button["text"] not in labels or button.get("score", 0) < .8):
        # 全屏已核实标题、RP 和唯一按钮候选，只补读同帧的按钮文字。
        x, y = _nav.center(button)
        left, top, width, height = ITEM_SUBMIT_ROI
        if left <= x < left + width and top <= y < top + height:
            blocks = _saved_entry_blocks(ITEM_SUBMIT_ROI, 4)
            button = arena_entry_button(blocks)
    if (button is not None and button["text"] in labels
            and _unique_label(blocks, button["text"], (430, 850, 155, 68)) is button):
        return button
    return None


def _connection_owner():
    return (os.environ.get("MAAUMA_CONNECTION_JOB"), os.environ.get("MAAUMA_LOADING_ADDRESS"))


def tap_xy(x: int, y: int, why: str, dry: bool) -> None:
    print(f"  → 点 ({x},{y})｜{why}" + ("（dry-run 不点）" if dry else ""), flush=True)
    if not dry:
        _nav.tap_at(x, y, why, wait=1.8)




def handle_shop(dry: bool = False) -> str:
    """限时商店：全选 → 购买 → 确认 → 关闭。

    用户口述（2026-11-01）：竞技场过程中有几率弹出限时商店，里面商品**只花金币**，
    收益很高，必须清空；商店里有个「全选」按钮，点一下再点「购买」就行。

    红线：只要这一屏出现宝石/有偿字样就立刻退出，绝不购买。
    """
    blocks = screen_blocks()
    text = text_above_nav(blocks) if blocks else screen_text()
    # 用户说明（2026-11-01 23:07）：限时商店的商品只花金币，没有宝石商品。
    # 所以不能因为页面上出现「寶石」两个字（顶部余额里就有）就中止，
    # 只在真的出现「有偿 / 花宝石购买」这类字样时才拦。
    if any(w in text for w in ("有償", "有偿", "花費寶石", "花费宝石",
                               "消耗寶石", "消耗宝石", "寶石購買", "宝石购买")):
        print("🚫 限时商店出现有偿/花宝石字样 —— 按红线不买，退出商店", flush=True)
        for w in ("關閉", "关闭", "返回", "取消"):
            b = find_btn((w,))
            if b is not None:
                _nav.tap_box(b, f"退出商店({w})", wait=2.0)
                break
        return "redline"
    # 留一张样本，方便以后做锚点
    try:
        import shutil
        frame = _frame_path()
        if frame.exists():
            shutil.copy(frame, ROOT / "_debug" / "shop_sample.png")
    except Exception:
        pass
    # ---- 第一段：限時特賣彈窗 → 進入商店 ----
    # 2026-11-02 17:22 真机取证：竞技场里先弹「限時特賣開放 / 限時特賣現在開放了N次！
    # 本日開放次數 還剩N次」，按钮是「取消」和「前往限時特賣」(516,833)。
    # 不点进去就什么也买不到 —— 这也是"出了限时商店没去买"的一层原因。
    entered = False
    for _ in range(2):
        blocks0 = screen_blocks()
        t0 = text_above_nav(blocks0) if blocks0 else ""
        if "前往限時特賣" in t0 or "前往限时特卖" in t0:
            go = find_btn(("前往限時特賣", "前往限时特卖"), blocks0)
            if go is not None:
                print(f"  → 点「{go['text']}」｜限時特賣弹窗 → 进入商店", flush=True)
                if not dry:
                    _nav.tap_box(go, "前往限時特賣", wait=3.0)
                    entered = True
                    time.sleep(1.0)
                continue
        break
    if entered:
        blocks = screen_blocks()
        text = text_above_nav(blocks) if blocks else screen_text()
    if entered:
        # The popup dismissal animation can outlast the tap call; don't inspect
        # the shop toolbar until fresh OCR has had time to see the loaded page.
        for _ in range(8):
            time.sleep(0.7)
            blocks = screen_blocks()
            b = find_shop_select(blocks)
            if b is not None:
                break
    else:
        blocks = screen_blocks()
        b = find_shop_select(blocks)
    if b is None:
        print("  ⚠️ 等待后仍未在商店工具栏找到「全選」，安全退出（不乱点）", flush=True)
        for w in ("關閉", "关闭", "返回"):
            c = find_btn((w,))
            if c is not None:
                _nav.tap_box(c, f"退出商店({w})", wait=2.0)
                break
        return "no_buy"
    print(f"  → 点「{b['text']}」｜限时商店 → 全选", flush=True)
    if not dry:
        _nav.tap_box(b, "商店全选", wait=1.8)
    # 2026-11-02 16:57 真机实测（用户指出现场）：
    #   商店页按钮是「全選」→「決定」(360,1077)，**没有「購買」**。
    #   以前这里找「購買」，找不到就 no_buy 退出 —— 所以从来没买成过。
    #   点「決定」→ 弹「確定要使用金幣兌換選擇的道具嗎？」→ 确认键在 (516,1180)
    #   → 「兌換完畢」结果页 → 「關閉」回商店。
    # 售罄短路：页面上已经写明没货了，就别再点了
    if ("賣完" in text) or ("卖完" in text) or ("還剩 0 次" in text and "兌換" not in text):
        print("  ℹ️ 商店已售罄（本日開放次數用完），直接离开", flush=True)
        _leave_shop()
        return "sold_out"
    ok = find_btn(("決定",))
    if ok is None:
        print("  ⚠️ 全选后没找到「決定」，退出商店", flush=True)
        for w in ("關閉", "关闭", "返回"):
            c = find_btn((w,))
            if c is not None:
                _nav.tap_box(c, f"退出商店({w})", wait=2.0)
                break
        return "no_buy"
    print("  → 点「決定」｜提交兑换清单", flush=True)
    if not dry:
        _nav.tap_box(ok, "商店決定", wait=2.4)
        # 二次确认框：再查一次红线（真出现花宝石字样就不确认，退回）
        blocks = screen_blocks()
        t2 = text_above_nav(blocks) if blocks else ""
        if any(w in t2 for w in ("有償", "有偿", "花費寶石", "花费宝石",
                                 "消耗寶石", "消耗宝石")):
            print("🚫 确认框出现宝石消费字样 —— 取消，按红线不买", flush=True)
            c = find_btn(("取消",), blocks)
            if c is not None:
                _nav.tap_box(c, "取消兑换（红线）", wait=2.0)
            return "redline"
        # Require affirmative currency evidence on the current confirmation;
        # absence of gem text alone is not proof of a gold-only transaction.
        confirm_text = "".join(str(b.get("text") or "") for b in (blocks or [])
                               if 700 <= (b.get("box") or [0, 0, 0, 0])[1] <= 1120)
        if (any(w in confirm_text for w in ("寶石", "宝石", "有償", "有偿"))
                or not any(w in confirm_text for w in ("金幣", "金币"))
                or not any(w in confirm_text for w in ("兌換", "兑换"))):
            print("⚠️ 未明确识别金币兑换确认，保留现场停止", flush=True)
            return "no_buy"
        # Exact button labels only; substring matches can hit unrelated text.
        labels = {"兌換", "兑换", "確認兌換", "确认兑换", "確定", "确定"}
        matches = [b for b in blocks if str(b.get("text") or "").strip() in labels
                   and 1100 <= _nav.center(b)[1] <= 1240]
        conf = matches[0] if len(matches) == 1 else None
        if conf is not None:
            print(f"  → 点「{conf['text']}」｜确认兑换", flush=True)
            _nav.tap_box(conf, "确认兑换", wait=3.0)
        else:
            print("⚠️ 兑换确认按钮未识别，保留现场停止，不猜坐标", flush=True)
            return "no_buy"
    if not dry:
        for _ in range(5):
            result_blocks = screen_blocks()
            if shop_exchange_completed(result_blocks):
                break
            time.sleep(0.8)
        else:
            print("⚠️ 未确认兑换完成，保留现场停止", flush=True)
            return "no_buy"
    # 结果页「兌換完畢」→ 關閉，回到商店
    for _ in range(3):
        c = find_btn(("關閉", "关闭"))
        if c is None:
            break
        _nav.tap_box(c, "兑换结果 → 關閉", wait=2.2)
    print("  ✅ 限时商店已清空（金币商品，无宝石消费）", flush=True)
    _leave_shop()
    return "bought"

def date_change_ok(modal: list[dict], buttons: list[dict]) -> dict | None:
    """只接受同帧日期通知的唯一 OK，不接受通用确认或资源消费弹窗。"""
    text = _nav.text_of(modal + buttons)
    if not ('變更日期' in text and '日期已變更' in text):
        return None
    if any(word in text for word in ('消耗', '寶石', '宝石', '回復', '恢復', '購買', '取消')):
        return None
    candidates = []
    for b in buttons:
        x, y, w, h = b.get('box', (0, 0, 0, 0))
        if (str(b.get('text') or '').replace(' ', '').upper() in ('OK', 'ＯＫ')
                and float(b.get('score') or 0) >= .6
                and 280 <= x + w / 2 <= 440 and 780 <= y + h / 2 <= 900):
            candidates.append(b)
    return candidates[0] if len(candidates) == 1 else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--opponent", type=int, default=int(os.environ.get("ARENA_OPPONENT", "1")),
                    choices=[1, 2, 3], help="打选对手页的第几个（从上往下）")
    ap.add_argument("--no-shop", action="store_true",
                    help="遇到限时商店不清空（默认清空：只花金币，见宝石就停）")
    ap.add_argument("--timeout", type=float, default=420.0)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    dry = args.dry_run
    if dry:
        # Several nested shop/navigation helpers contain device actions; a
        # partial mock cannot guarantee a non-interactive preview.
        print("🧪 竞技场 dry-run 暂不支持流程模拟，安全退出（未操作设备）", flush=True)
        return 0
    # 整局只复用这一个帧文件（_frame_path() 每次返回同一路径），所以不起目录：
    # TemporaryDirectory 建的目录恒 0o700，沙箱里 shot() 写不进去、退出 rmtree 还抛 PermissionError。
    # 帧直接落 %TEMP% 根 + uuid4 唯一名避让并发，整局存活，只在最外层退出删一次。
    frame = Path(tempfile.gettempdir()) / f"maauma-arena-{uuid.uuid4().hex}{TMP_SHOT.suffix}"
    token = _capture_path.set(frame)
    try:
        return _run(args)
    finally:
        _capture_path.reset(token)
        Path(frame).unlink(missing_ok=True)


def _run(args) -> int:
    from connection_recovery import REVIEW_RC, child_checkpoint

    dry = args.dry_run
    t0 = time.time()
    seen: list[str] = []
    watched = False            # 是否已点过「觀看所有競賽結果」
    entry_submitted = False    # 参赛已提交后，旧页面模板不能触发二次报名
    entry_intent = None         # 原报名帧的派发窗口，在本局内只建立一次
    entry_confirmed = False
    entry_misses = 0
    relogged_for_entry = False
    owner = _connection_owner()
    finished = False
    idle = 0
    nav_fallback_used = 0      # 导航栏兜底只允许用 1 次
    shop_done = False          # 本局是否已清空过限时商店
    unknown_streak = 0         # 连续 unknown 次数（演出页会连续 unknown，属正常）
    no_action_streak = 0       # 识别结果交替变化但始终没有动作也必须有上限
    visit: dict[str, int] = {}  # 每个屏出现次数，用来抓死循环

    print(f"=== 竞技场开始：打第 {args.opponent} 个对手"
          f"{'（dry-run）' if dry else ''} ===", flush=True)

    while time.time() - t0 < args.timeout:
        awaiting_items = entry_intent is not None and not entry_confirmed
        r = shot_to_identify()
        if r is None:
            if relogged_for_entry:
                return REVIEW_RC
            idle += 1
            if idle > 8:
                print("❌ 连续认不出画面，放弃（不做盲点）", flush=True)
                return REVIEW_RC if awaiting_items else 1
            time.sleep(2.0)
            continue
        idle = 0  # only consecutive screenshot failures count toward the limit
        sid = str(r.get("sid") or "unknown")
        score = float(r.get("score") or 0.0)
        if sid == "connection_error":
            if relogged_for_entry or not owner[0]:
                return REVIEW_RC
            checkpoint = (entry_intent, entry_confirmed, entry_submitted, watched, shop_done)

            def original_checkpoint():
                return (_connection_owner() == owner
                        and checkpoint == (entry_intent, entry_confirmed, entry_submitted, watched, shop_done))

            if not child_checkpoint(original_checkpoint) or not original_checkpoint():
                return REVIEW_RC
            if entry_submitted or watched or shop_done:
                return REVIEW_RC
            if entry_intent is not None:
                relogged_for_entry = True
                continue
            # 原场尚未报名，只恢复主页→大厅的导航预算。
            seen.clear()
            nav_fallback_used = unknown_streak = no_action_streak = 0
            continue

        short_chain_items = sid == "arena_item_select" and entry_intent is not None
        blocks = _saved_entry_blocks() if sid == "arena_entry" or short_chain_items else None
        item_button = (_item_checkpoint_button(blocks, allow_local=awaiting_items)
                       if short_chain_items else None)
        if awaiting_items or relogged_for_entry:
            if item_button is None:
                entry_misses += 1
                if relogged_for_entry or entry_misses >= ENTRY_CHECKPOINT_ATTEMPTS:
                    print("⚠️ 道具页未核实，保留原报名检查点待核", flush=True)
                    return REVIEW_RC
                time.sleep(2.5)
                continue
            entry_confirmed = True
            relogged_for_entry = False
            seen.clear()

        seen.append(sid)
        # 只数"最近 10 帧里同一屏出现了几次"。
        # 2026-11-02 01:20 踩过：以前用全局累加，而竞技场本来就要在大厅/竞赛页之间
        # 正常来回走几趟（竞赛页→大厅→队伍竞赛→…），累加到第 3 次就被当成"卡死在打转"，
        # 自愈一按返回键反而把人踢回上一屏，于是 大厅↔竞赛页 无限弹。
        window = seen[-10:]
        visit[sid] = window.count(sid)
        print(f"[{time.time() - t0:5.1f}s] 屏={sid} {score:.2f}", flush=True)
        # 防死循环：
        #   ① 认得出的屏反复出现 → 在打转，立刻退出
        #   ② unknown 是"兜底态"（加载/TAP 演出/战斗都算它），连续出现是正常的，
        #      只设一个较宽的容忍上限（约 60 秒），不用来判循环
        if sid == "unknown":
            unknown_streak += 1
            # 打完之后的收尾链更长（结果→報酬→大厅结算），容忍度放宽
            limit = 40 if watched else 25
            if unknown_streak >= limit:
                print(f"❌ 连续 {unknown_streak} 次认不出画面，放弃（不做盲点）", flush=True)
                return 1
        else:
            unknown_streak = 0
            # Repeated lobby visits can be legitimate between different pages;
            # only consecutive appearances indicate a stuck screen.
            if len(seen) >= 4 and all(s == sid for s in seen[-4:]):
                print(f"⚠️ 「{sid}」连续出现 4 次，保留现场停止，不做盲目自愈", flush=True)
                return 1

        if blocks is None:
            blocks = screen_blocks()
            text = text_above_nav(blocks) if blocks else screen_text()
        else:
            text = text_above_nav(blocks)
        if submitted_race_results_visible(entry_submitted, blocks):
            watched = True  # also covers direct results without the watch-all screen

        # 跨日弹窗可能在进入竞技场后才出现，不能只依赖启动预检。
        # 同一截图验证标题、正文和唯一 OK；失败保留现场，绝不猜坐标。
        if _nav.has(blocks, '變更日期') and _nav.has(blocks, '日期已變更'):
            modal = _nav.ocr_saved_frame(str(_frame_path()), (200, 380, 320, 300), 2)
            buttons = _nav.ocr_saved_frame(str(_frame_path()), (200, 780, 320, 110), 3)
            button = date_change_ok(modal, buttons)
            if button is None:
                print('⚠️ 日期变更按钮未确认，保留现场', flush=True)
                return 1
            _nav.tap_box(button, '竞技场日期变更 → OK', wait=3.0)
            unknown_streak = no_action_streak = 0
            seen.clear()
            continue

        # 晋级通知可在进大厅时出现，不代表本次已参赛/已完成。
        # 从同一模板截图读取锚点与按钮，避免动画帧错配；不改变 watched。
        promotion_blocks = (_nav.ocr_saved_frame(str(_frame_path()), (0, 0, 720, 1150), 1)
                            if any(w in text for w in ('晉級', '晋级')) else [])
        promotion_button = class_promotion_continue(promotion_blocks)
        if promotion_button is not None:
            _nav.tap_box(promotion_button, '竞技场晋级奖励 → 继续', wait=2.5)
            unknown_streak = no_action_streak = 0
            seen.clear()
            continue

        # A story unlock can appear after results; this is not a race entry.
        story_button = story_unlock_close(blocks)
        if story_button is not None:
            _nav.tap_box(story_button, '赛后故事开放提示 → 关闭', wait=2.0)
            no_action_streak = 0
            unknown_streak = 0
            continue
        if '開放賽馬娘故事' in text:
            print('⚠️ 故事开放提示关闭按钮不明确，保留现场', flush=True)
            return 1

        # Factor-research progress is a post-race overlay, not a new race.
        research_button = _nav.research_increase_continue(blocks)
        if research_button is not None:
            _nav.tap_box(research_button, '因子研究进度 → 继续', wait=2.0)
            no_action_streak = 0
            continue

        # Only close a uniquely identified menu control from the same OCR frame.
        if "關閉選單" in text:
            matches = [b for b in blocks if str(b.get("text") or "").strip() == "關閉選單"]
            if len(matches) == 1:
                print("  → 关掉误开的主選單", flush=True)
                _nav.tap_box(matches[0], "关闭選單", wait=2.0)
                continue
            print("⚠️ 选单关闭按钮不明确，保留现场停止", flush=True)
            return 1

        # 限时商店：竞技场途中有几率弹出，商品只花金币、收益高 → 默认清空
        # 2026-11-02 17:20 修：以前触发条件要文字里出现「購買」，
        # 但实测商店里根本没有「購買」二字（按钮是「全選」+「決定」），
        # 所以这个分支**从来没进去过** —— 这就是用户说的"出了限时商店没有去购买"。
        if (not args.no_shop) and (
            "限時商店" in text or "限时商店" in text
            or "限時特賣" in text or "限时特卖" in text      # 2026-11-02 17:22 真机：弹窗用词是「限時特賣」
            or "前往限時特賣" in text
            or ("全選" in text and ("消耗金幣" in text or "兑换次数" in text))
            or ("全选" in text and "兑换次数" in text)
        ):
            # 以前用 shop_done 只买一次；实际一局里可能多次弹出商店，
            # 所以改成"每次遇到都清空"，靠 handle_shop 内部处理已兑换状态
            print("🛒 遇到限时商店 → 清空", flush=True)
            res = handle_shop(dry)
            print(f"  🛒 商店处理结果：{res}", flush=True)
            if res in ("no_buy", "redline"):
                print("⚠️ 商店状态未安全完成，保留现场停止", flush=True)
                return 1
            shop_done = True
            unknown_streak = 0
            time.sleep(1.0)
            continue

        # RP 不足弹窗：「RP不足。確定要回復嗎？」——回复可能花宝石/道具，
        # 无人值守时必须拒绝并按"等待"处理（交给调度器按恢复时间重排）。
        if "RP不足" in text or ("回復" in text and "確定" in text and "RP" in text):
            # 这个弹窗本身就是"RP 一定是 0"的铁证 → 写给调度器当校准依据
            try:
                import json as _json
                (ROOT / "_debug" / "rp_calibrate.json").write_text(
                    _json.dumps({"rp": 0, "at": time.time(), "why": "RP不足弹窗"}),
                    encoding="utf-8")
            except Exception:
                pass
            print("⏸ 竞技场：RP 不足，游戏在问要不要回復 —— 按红线点「否」，本次不打了", flush=True)
            if not dry:
                no_buttons = [b for b in blocks if str(b.get("text") or "").strip() in ("否", "取消")
                              and 650 <= _nav.center(b)[1] <= 1100]
                if len(no_buttons) == 1:
                    _nav.tap_box(no_buttons[0], "拒绝回復 RP", wait=2.0)
                else:
                    print("⚠️ 未识别唯一的拒绝按钮，保留弹窗停止", flush=True)
                    return 1
            return 4

        hit = redline_hit(text)
        if hit:
            print(f"🚫 红线：屏幕上出现「{hit}」，立即退出（不点任何按钮）", flush=True)
            return 2

        # ---- 打完后的收尾：点过「观看所有结果」之后，等回到大厅/主页即为完成
        result_continue = post_race_continue(blocks) if watched else None
        if watched and result_continue is None:
            result_continue = post_race_continue_saved(_frame_path())
        if result_continue is not None:
            _nav.tap_box(result_continue, "赛后结果右侧继续（OCR）", wait=2.0)
            no_action_streak = 0
            continue
        high_score = high_score_tap(blocks) if watched else None
        if high_score is not None:
            _nav.tap_box(high_score, "赛后高分纪录 TAP（OCR）", wait=2.0)
            no_action_streak = 0
            continue
        if arena_completion_verified(sid, watched, blocks):
            print("✅ 竞技场一场结束，已回到大厅/竞赛页", flush=True)
            finished = True
            break

        if watched and sid in ("arena_race", "arena_lobby"):
            # A template alone may be a result transition; never navigate back
            # into another race after finishing without corroborating the lobby.
            print("⏳ 赛后大厅模板缺少文字佐证，只等待", flush=True)
            time.sleep(2.5)
            continue

        acted = True
        if sid == "arena_race":
            b = find_btn(("隊伍競技場", "队伍竞技场", "隊伍競技"))
            if b is None:
                acted = False
            else:
                print(f"  → 点「{b['text']}」｜竞赛页 → 队伍竞技场", flush=True)
                if not dry:
                    _nav.tap_box(b, "进入队伍竞技场", wait=2.2)
        elif sid == "arena_lobby":
            b = find_btn(("隊伍競賽", "队伍竞赛", "隊伍競赛"))
            if b is None:
                acted = False
            else:
                print(f"  → 点「{b['text']}」｜大厅 → 队伍竞赛", flush=True)
                if not dry:
                    _nav.tap_box(b, "进入队伍竞赛", wait=2.2)
        elif sid == "arena_entry":
            if entry_intent is not None or entry_submitted or watched:
                print("⏳ 已处理原报名检查点，等待画面变化", flush=True)
                acted = False
            elif not _entry_continue_verified(blocks):
                print("⚠️ 报名页「繼續」或页面身份未核实", flush=True)
                acted = False
            else:
                observed_at = r["observed_at"]
                entry_intent = (observed_at, observed_at + ENTRY_FRAME_WINDOW)
                print(f"  → 点 {ENTRY_CONTINUE}｜报名页「繼續」", flush=True)
                try:
                    _nav.tap(*ENTRY_CONTINUE, wait=1.8, input_window=entry_intent)
                except (TaskLoadingCancelled, TaskLoadingTimeout, TaskGameExited):
                    raise
                except (OSError, RuntimeError) as exc:
                    print(f"⚠️ 报名点击回执未知，只核实道具页：{exc}", flush=True)
                continue
        elif sid == "arena_select" or (sid == "unknown" and not watched and opponent_cards_visible(blocks)):
            if sid == "unknown":
                print('  选对手模板未匹配，已用同帧标题及三行排名确认', flush=True)
            y = OPPONENT_Y.get(args.opponent, OPPONENT_Y[1])
            tap_xy(OPPONENT_X, y, f"选对手页 → 第 {args.opponent} 个对手", dry)
        elif sid == "arena_item_select":
            # 直接进入道具页时沿用旧入口的参赛按钮识别。短链使用原道具帧的按钮和时效。
            entry = item_button if short_chain_items else arena_entry_button(blocks)
            if entry is None:
                print("⚠️ 未识别参赛按钮，不点击道具页", flush=True)
                acted = False
            elif entry_submitted:
                print('⚠️ 参赛已提交，拒绝重复提交，等待画面变化', flush=True)
                acted = False
            elif not dry:
                entry_submitted = True
                if short_chain_items:
                    observed_at = r["observed_at"]
                    try:
                        _nav.tap_box(entry, "不选道具，参赛（OCR）", wait=1.8,
                                     input_window=(observed_at, observed_at + ENTRY_FRAME_WINDOW))
                    except (TaskLoadingCancelled, TaskLoadingTimeout, TaskGameExited):
                        raise
                    except (OSError, RuntimeError) as exc:
                        print(f"⚠️ 参赛回执未知，保留现场待核：{exc}", flush=True)
                        return REVIEW_RC
                else:
                    _nav.tap_box(entry, "不选道具，参赛（OCR）", wait=1.8)
        elif sid == "arena_result":
            button = arena_result_button(blocks)
            if button is not None:
                _nav.tap_box(button, "觀看所有競賽結果（OCR）", wait=1.8)
                watched = True
            else:
                print("⏳ 结果按钮未明确识别，等待", flush=True)
                acted = False
        elif "開放" in text and "故事" in text and "關閉" in text:
            # 活动公告弹窗（如「黃金船 故事第6話開放」）会盖在赛后页面上，
            # 让"点繼續"完全失效 —— 2026-11-02 16:30 实测：报酬页点了 4 次都没反应，
            # 关掉公告后一次就过。优先关弹窗。
            b = find_btn(("關閉",), blocks)
            if b is not None:
                _nav.tap_box(b, "公告弹窗 → 關閉", wait=2.0)
                acted = True
            else:
                acted = False
        elif sid == "arena_race_end":
            tap_xy(*RACE_END_CONTINUE2, "競賽結束列表 → 底部「繼續」", dry)
        elif sid == "arena_win":
            # 演出屏：点中央推进（右下角 ⏩ 也行，但中央最稳）
            _save_win_sample()
            tap_xy(*WIN_TAP, "胜利演出 → 点中央跳过", dry)
        elif sid == "arena_reward":
            tap_xy(*REWARD_CONTINUE, "勝利報酬 → 「繼續」", dry)
        elif sid == "arena_done":
            button = post_race_continue(blocks) or arena_done_continue(blocks)
            if button is None:
                print("⏳ 结果按钮不可见，返回主循环重新识别覆盖弹窗", flush=True)
                time.sleep(2)
                continue
            if dry:
                print(f"  → dry-run OCR匹配继续按钮 { _nav.center(button) }", flush=True)
            else:
                _nav.tap_box(button, "竞技场结算 → OCR继续", wait=2.0)
        elif sid == "arena_done2":
            button = post_race_continue(blocks) or arena_done_continue(blocks)
            if button is None:
                print("⏳ 结果变体按钮不可见，返回主循环重新识别覆盖弹窗", flush=True)
                time.sleep(2)
                continue
            if dry:
                print(f"  → dry-run OCR匹配继续按钮 { _nav.center(button) }", flush=True)
            else:
                _nav.tap_box(button, "竞技场结算变体 → OCR继续", wait=2.0)
        elif sid == "gacha":
            print("🚫 认到宝石/转蛋界面，立即退出", flush=True)
            return 2
        elif "競賽結束" in text or ("競賽" in text and "WIN" in text):
            # 五场结果列表页（点完「觀看所有競賽結果」之后出现），底部有「繼續」。
            # 这一屏没进模板表（内容随比赛变化），靠文字识别按钮是安全的：
            # 它只可能是"继续"，不会花钱。
            tap_xy(*RACE_END_CONTINUE2, "競賽結束列表（文字兜底）→ 底部「繼續」", dry)
        else:
            # 认不出具体屏：如果底部导航栏在，就点「競賽」页签往前推
            # （导航栏是固定组件，页签坐标固定；不在导航栏上就绝不动）
            if nav_fallback_used < 1 and not watched and sid in ("home", "unknown"):
                race = fresh_home_race_button()
                if race is None:
                    acted = False
                else:
                    nav_fallback_used += 1
                    _nav.tap_box(race, "双帧确认主页 → 竞赛（OCR）", wait=1.8)
            elif watched and "繼續" in text and unknown_streak <= 14:
                # 兜底也要有依据：**屏幕上真的读到「繼續」**才点，且点按钮真位置。
                # 2026-11-02 15:15 的教训：以前无条件点 (360,1160)，而实际按钮在
                # y≈1179，差 20~75px 就永远点不到，白耗 200 秒后放弃。
                b = find_btn(("繼續",), blocks)
                if b is not None:
                    _nav.tap_box(b, "赛后收尾 → 「繼續」(按文字定位)", wait=1.6)
                    acted = True
                else:
                    acted = False
            elif watched and unknown_streak <= 14:
                # Unknown post-race screens are not proof of a continue button.
                acted = False
            else:
                # loading / 战斗 / TAP 演出：**只等不点**（TAP 页 15~20 秒会自己跳过）
                acted = False

        no_action_streak = 0 if acted else no_action_streak + 1
        if no_action_streak >= 25:
            print("❌ 连续 25 次未找到安全动作，保留现场停止", flush=True)
            return 1
        if acted and dry:
            print("  ⏹ dry-run：认出这一屏就停", flush=True)
            break
        # 动作分支里 tap_box(...wait=1.8/1.6) 已经睡过一整屏刷新时间，这里只补一点余量；
        # 未动作分支是在等 loading/演出自己过去，抓不到画面就只能下一轮再看，
        # 1.0 是「不多睡、也不至于把 OCR 次数翻倍」的下限。
        time.sleep(0.3 if acted else 1.0)

    if finished:
        print(f"✅ 完成，用时 {time.time() - t0:.0f}s", flush=True)
        return 0
    print(f"❌ 超时/未完成，用时 {time.time() - t0:.0f}s；经过的屏："
          f"{' → '.join(seen[-8:])}", flush=True)
    if relogged_for_entry or (entry_intent is not None and not entry_confirmed):
        return REVIEW_RC
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
