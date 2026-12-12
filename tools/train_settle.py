"""育成结算（识图版状态机）。

2026-11-01 19:1x~20:1x 在真机上一路走通，全部坐标当场量过：

    主页从 OCR 定位右下「培育」卡（绝不点击固定旧坐标）
      → 「自主訓練培育」面板：OCR 定位「前往培育」按钮；⚠️ 取消/刪除資料 绝不点
      → 「自主訓練培育履歷」：OK (360,1178)
      → 「培育結束確認」：技能 (230,1100) → 买技能 → 培育結束！(510,1100)
      → 技能页：预设(496,996) → 灵感Lv(354,220) → OK(516,1180)
                降序(644,996) → 循环点 + (x=645) → 決定(378,1078)
                → 確定(516,1180) → 關閉(359,833) → 返回(80,1169)
      → 結束確認框：結束 (527,783)
      → 「選擇劇本技能進化」：勾选框自动找 → 決定(516,1180) → 確認(517,1181)
                **可能连着出现多屏/多组，循环到不再出现为止**
      → 评价页 / 因子 / 继承 / 累计粉丝：继续 (362,1175) 一直点到主页

旧版为什么会把事情办坏（作废 5000 技能Pt、把主页判成 training 空转 7 分钟）：
全屏 OCR 关键词判屏。现在判屏一律走 nav.identify 的模板锚点，
OCR 只在"读剩余时间 / 读数字"这种内容场景里用，而且框 ROI。

退出码：0=已结算回主页  4=育成还在进行中（调度器会 5 分钟后再试）  2=出错
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import NamedTuple
from urllib import request
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

import nav_lib as N  # noqa: E402
import skill_buy as SB  # noqa: E402
from train_settle_evidence import parse_training_timer  # noqa: E402
from train_start import home_training_button, is_home_screen  # noqa: E402
from nav import identify  # noqa: E402

DBG = ROOT / "_debug"

# ---------------------------------------------------------------- 实测坐标
# Home entry must be found from OCR; never reuse the former guessed (600,1000) point.
CARD = (612, 1097)  # last-resort reference only; callers should require a matched OCR box
HOME_TAB = (355, 1215)
PANEL_GO = (517, 832)
HISTORY_OK = (360, 1178)
END_SKILL = (230, 1100)
END_FINISH = (510, 1100)
SKILL_DECIDE = (378, 1078)
SKILL_CONFIRM = (516, 1180)
SKILL_CLOSE = (359, 833)
SKILL_BACK = (79, 1174)     # 技能页左上「返回」
# 2026-11-03 20:59 实证：买完技能后点左上「返回」**完全没反应**（培育结束流程里
# 那个按钮是禁用的），必须走系统返回键 → 弹「尚未獲得技能並將返回首頁。確定要返回嗎？」
# → 点右边「確認」。以前只点「返回」，于是 skill_page ⇄ unknown 无限打转。
SKILL_LEAVE_CONFIRM = (517, 833)
SKILL_BACK = (80, 1169)
END_DIALOG_END = (527, 783)
EVO_CHECK_X = 60
EVO_DECIDE = (516, 1180)
EVO_CONFIRM = (517, 1181)
CONT = (362, 1175)

ROI_TIME = "200,700,470,90"      # 面板上的「剩餘時間 還有 0：22：18」（全角冒号！）
SHOT_NAME = "settle_now.png"
MAX_STEPS = 90


class SettlementFrame(NamedTuple):
    bgr: np.ndarray
    rgb: np.ndarray
    data: bytes
    observed_at: datetime


def grab_frame() -> SettlementFrame | None:
    """保留同一张 PNG 的原始字节、识图数组和截图时间。

    2026-11-01 23:15 踩过：adb 偶尔吐半张 PNG，`Image.open` 直接抛
    "unrecognized data stream contents"，整个脚本崩掉、结算半途而废。
    无人值守的脚本绝不能因为一次截图失败就死，所以这里重试 + 校验尺寸。
    """
    p = DBG / SHOT_NAME
    for attempt in range(3):
        try:
            p.unlink(missing_ok=True)      # 先删：绝不能让 identify 读到上一帧旧图
            if not N.shot(str(p)):
                raise RuntimeError("shot 返回失败")
            observed_at = datetime.now(timezone.utc)
            data = p.read_bytes()
            if len(data) < 20000:
                raise RuntimeError(f"截图太小({len(data)}B)")
            with Image.open(BytesIO(data)) as image:
                rgb = np.asarray(image.convert("RGB"))
            if rgb.ndim != 3 or rgb.shape[0] < 600:
                raise RuntimeError(f"截图尺寸异常 {rgb.shape}")
            # 保持 uint8（2.7MB）：整帧升 int64 是 22MB，而 .rgb 只进 find_marks 的
            # 灰度乘加和 hash(tobytes())，两者都不需要 int；真正要算的地方由 numpy 自己提升。
            return SettlementFrame(rgb[:, :, ::-1], rgb, data, observed_at)
        except Exception as exc:
            say(f"   ⚠️ 截图失败（第 {attempt + 1}/3 次）：{exc}")
            time.sleep(0.8)
    return None


def grab():
    frame = grab_frame()
    return (frame.bgr, frame.rgb) if frame is not None else (None, None)


def unlock_permitted(url: str, key: str) -> bool:
    """只向原 Engine 查询有界许可，避免剧情采集跟随输入的长时间加载等待。"""
    from task_input_gate import _PermitResponse

    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.netloc or parts.path != '/api/loading/permit':
        return False
    req = request.Request(url, headers={'X-MaaUma-Task': key}, method='GET')
    opener = request.build_opener(request.ProxyHandler({}), _PermitResponse())
    with opener.open(req, timeout=1) as response:
        if response.status != 200:
            return False
        payload = json.loads(response.read(1024))
        return isinstance(payload, dict) and payload.get('ok') is True


SETTLE_OCR = DBG / "settle_ocr.jsonl"


def say(msg: str) -> None:
    print(msg, flush=True)


def dump_ocr(state: str, blocks: list[dict] | None = None) -> None:
    """把结算关键屏的 OCR 原样落盘，供 runs.calibrate_from_ocr 事后提取。

    2026-11-02 00:45 查明：_debug/settle_ocr.jsonl 以前**从来没有脚本写过**，
    所以控制台留档里的 評價分數/粉絲/戰績 一直是空的（不是解析不出来，是压根没数据）。
    结算页只闪几秒，跑完再抓就晚了，只能边跑边存。

    给了 blocks 就不再截新屏：调用点手上的 blocks 正是把这一屏判成该状态的那一份，
    比几百毫秒后再截一帧更贴题，也省掉一次整屏截图+OCR。
    """
    try:
        if blocks is None:
            blocks = N.ocr()
        if not blocks:
            return
        with open(SETTLE_OCR, "a", encoding="utf-8") as f:
            line = json.dumps({"state": state, "blocks": blocks}, ensure_ascii=False)
            f.write(line + chr(10))
        say(f"   📝 落盘 {state} 的 OCR（{len(blocks)} 块）")
    except Exception as exc:
        say(f"   ⚠️ OCR 落盘失败：{exc}")


# 「劇場」是主画面内入口；「故事/轉蛋」属于全局底栏，竞赛页也会显示。
HOME_POS = ("劇場", "剧场")
# 育成流程页、结果页和竞赛页都不是主画面。
HOME_NEG = ("選擇劇本", "选择剧本", "選擇培育", "选择培育", "選擇繼承", "选择继承",
            "開始培育", "开始培育", "自動編組", "自动编组", "劇本連結", "剧本连结",
            "編組支援", "编组支援", "繼承賽馬娘", "继承赛马娘",
            "自訂配對賽", "隊伍競技場", "競賽活動", "友誼賽", "評價分數",
            "統計成績", "獲得報酬", "培育履歷", "培育履歴", "培育結束", "再次培育", "辛苦了")


def reward_fans_gained(blocks: list[dict]) -> int | None:
    """Read only the increment paired with 累計粉絲數 on the reward page."""
    anchors = [b for b in blocks if any(label in b.get("text", "") for label in ("累計粉絲數", "累计粉丝数"))]
    if len(anchors) != 1:
        return None
    ax, ay = N.center(anchors[0])
    candidates = []
    for b in blocks:
        x, y = N.center(b)
        text = b.get("text", "").replace(" ", "").translate(
            str.maketrans("０１２３４５６７８９，＋", "0123456789,+"))
        match = re.fullmatch(r"[0-9,]+人[（(]\+([0-9,]+)人[）)]", text)
        if match and 0 < y - ay < 150 and abs(x - ax) < 350:
            candidates.append(int(match.group(1).replace(",", "")))
    return candidates[0] if len(candidates) == 1 else None


def is_skill_page_text(blocks: list[dict]) -> bool:
    """Require distinct skill-page anchors in their 720x1280 screen regions."""
    def has_at(labels, x0, y0, x1, y1):
        for block in blocks:
            if block.get("text", "").replace(" ", "") not in labels or block.get("score", 0) < .7:
                continue
            x, y = N.center(block)
            if x0 <= x <= x1 and y0 <= y <= y1:
                return True
        return False

    return (has_at(("獲得技能", "获得技能"), 0, 0, 175, 65)
            and has_at(("技能篩選", "技能筛选"), 270, 275, 470, 390)
            and has_at(("現有技能Pt", "现有技能Pt"), 250, 365, 520, 455))


def wait_for_skill_page() -> str:
    """After one tap, verify the transition without sending further input."""
    sid = "unknown"
    for attempt in range(3):
        bgr, _ = grab()
        if bgr is not None:
            sid = identify.identify(bgr)["sid"]
            if sid == "skill_page":
                return sid
            if sid == "unknown" and is_skill_page_text(
                    N.ocr_saved_frame(str(DBG / SHOT_NAME), (0, 0, 690, 465))):
                say("   技能页模板未匹配，已用同帧标题和技能栏确认")
                return "skill_page"
            if sid not in ("unknown", "train_end"):
                return sid
        if attempt < 2:
            time.sleep(1.5)
    return sid


def _lenient_timer(text: str) -> int | None:
    """面板兜底用：容忍 OCR 把后继字粘进秒（「0:24:441目」）。

    只接受全屏（已剔除顶栏）里恰好一种取值，避免与页面其它数字打混。
    """
    hits = re.findall(r"(?<!\d)(\d{1,2})[:：](\d{2})[:：](\d{2})", text)
    values = {tuple(map(int, h)) for h in hits}
    if len(values) != 1:
        return None
    h, m, s = next(iter(values))
    return h * 3600 + m * 60 + s if m < 60 and s < 60 else None


def classify_settlement_text(blocks: list[dict]) -> str | None:
    """Recognize only distinctive settlement labels when image matching misses."""
    t = N.text_of(blocks)
    if N.reward_receipt_close(blocks) is not None:
        return "reward_receipt"
    if N.event_reward_page(blocks):
        return "event_reward"
    # Arena result pages also contain 親密度 and must never be treated as
    # training reward pages by the preflight or settlement state machine.
    if (any(k in t for k in ('隊伍競技場', '队伍竞技场'))
            and any(k in t.upper() for k in ('WIN', 'LOSE'))):
        return None
    # 「選擇劇本技能進化」包含开局词「選擇劇本」；专属标题必须先判。
    if "選擇劇本技能進化" in t:
        return "train_evo"
    # A result page can retain setup text during its entrance animation.
    # Its distinctive title takes precedence over generic start-flow words.
    if any(k in t for k in ("自主訓練培育結果", "自主训练培育结果",
                              "自主訓練培育履歷", "培育履歷", "培育履歴")):
        return "history"
    if any(k in t for k in ("選擇培育模式", "選擇劇本", "選擇培育賽馬娘",
                             "選擇繼承賽馬娘", "編組支援", "最後確認", "開始自主訓練")):
        return "training_setup"
    if "自主訓練培育" in t and any(k in t for k in ("前往培育", "剩餘時間", "培育結束")):
        return "train_panel"
    if "培育結束確認" in t:
        return "train_end"
    # 2026-12-11 19:31 实机事故：育成结束后游戏会自动弹出「賽馬娘詳情」总览
    # （三条资质 + 技能/繼承/培育資訊 页签 + 底部關閉）。标题栏是细绿条，OCR 整条
    # 读不到（实测 82 块里「賽馬娘詳情」「詳情」各 0 次），而弹窗正好盖住底下
    # 结算页的「評價分數」，于是 train_rank 也不成立 → 连续 3 次未知屏、安全退出。
    # 判据改成弹窗自身结构：三条资质行 + 培育資訊 页签 + 底部關閉，只有它同时具备。
    # 必须早于 is_skill_page_text：弹窗里也有「技能」页签和技能名，但缺左上角
    # 「獲得技能」「現有技能Pt」，正常不会互相误判，这里只是把顺序钉住。
    if (all(k in t for k in ("場地資質", "距離資質", "腳質資質"))
            and "培育資訊" in t and "關閉" in t):
        return "detail"
    if any(k in t for k in ("技能獲得完畢", "技能获得完毕", "已獲得技能", "已获得技能")):
        return "skill_complete"
    if is_skill_page_text(blocks):
        return "skill_page"
    if "選擇覺醒技能進化" in t or "可進化的技能" in t:
        return "train_awaken"
    # The evolution animation may show TAP only visually; real OCR recognized
    # 技能進化！ at y=836 but missed TAP. Require its distinctive lower title.
    if any(b.get("text", "").replace(" ", "") in ("技能進化！", "技能進化!", "技能进化！", "技能进化!")
           and 700 <= N.center(b)[1] <= 1000 for b in blocks):
        return "evo_animation"
    if "培育結束" in t and "再次培育" in t:
        return "refill_confirm"
    if "評價分數" in t and ("主要獲勝經歷" in t or "RANK" in t):
        return "train_rank"
    if "前往主頁面" in t and ("再次培育" in t or "開放賽馬娘故事" in t or "开放赛马娘故事" in t):
        return "end_page"
    if any(w in t for w in ("賽馬娘詳情", "赛馬娘詳情", "賽马娘詳情", "赛马娘详情")):
        return "detail"
    if "親密度" in t:
        return "reward1"
    if "支援Pt" in t and "獲得道具" in t:
        return "reward2"
    if "因子獲得" in t or "確定要獲得此因子" in t:
        return "factor"
    return None


TRAIN_SETUP_SIDS = {"mode"}


def is_training_setup_sid(sid: str) -> bool:
    """Known start-flow templates are never valid settlement states."""
    return sid in TRAIN_SETUP_SIDS


def next_evo_round(rounds: int, limit: int) -> int | None:
    """Return the next bounded evolution screen number, or None when stuck."""
    nxt = rounds + 1
    return nxt if nxt <= limit else None



def is_home(blocks: list[dict] | None = None) -> bool:
    """主页判据：顶部 TP/RP 条 + 主页招牌，并排除育成流程页。

    为什么不用模板认屏：home 的锚点实测会误判（選單 FP 0.900 / 两锚点组合 FP 0.991），
    所以 home 没进 SCREENS。这里只在"确认已经回到主页、可以收工"这种终态判断里
    用一次内容读取，不参与任何导航决策。

    2026-11-03 23:23 事故：旧判据只看「TP + /100 + 主頁面/選單」，而
    **育成编组页 / 選擇繼承賽馬娘 / 選擇劇本 / 選擇培育賽馬娘 全都有这套顶栏和底部导航**，
    于是结算脚本以为自己一直在主页，每 35 秒点 3 次育成卡，空转 2 小时 15 分。
    现在以主画面「劇場」入口为主页锚点，并排除竞赛/结果/育成流程页。
    """
    observed = blocks if blocks is not None else N.ocr()
    t = N.text_of(observed)
    settlement_marked = classify_settlement_text(observed) is not None
    # 首页育成卡固定显示「培育结束前」；它包含“培育结束”子串，
    # 不能因此把已确认的主页排除。真正结束弹窗仍由 classify_settlement_text
    # 识别为 refill_confirm/end_page，并会在上面安全处理。
    pending_marker = any(k in t for k in ("培育結束前", "培育结束前", "確定因子前", "确定因子前", "自主訓練中", "自主训练中"))
    blocked = any(k in t for k in HOME_NEG if k not in ("培育結束", "培育结束"))
    terminal = any(k in t for k in ("培育結束", "培育结束")) and not pending_marker
    if settlement_marked or blocked or terminal:
        return False
    if not ("TP" in t and "/100" in t):
        return False
    return any(k in t for k in HOME_POS) or is_home_screen(observed)


def settlement_complete(sid: str, entered: bool, home: bool) -> bool:
    """Only an observed result chain returning home proves settlement."""
    return entered and sid != "train_panel" and home


def leave_competition_page(sid: str, blocks: list[dict]) -> bool:
    """Return from arena/custom-match pages via the labeled bottom home tab."""
    t = N.text_of(blocks)
    if not ("自訂配對賽" in t or "隊伍競技場" in t
            or ("競賽活動" in t and "友誼賽" in t)):
        return False
    # Ignore template-only matches and unrelated buttons above the bottom bar.
    # Result transitions have previously produced false arena detections.
    candidates = [b for b in blocks if "主頁面" in b.get("text", "")
                  and 1120 <= N.center(b)[1] <= 1279]
    if len(candidates) != 1:
        return False
    N.tap_at(*N.center(candidates[0]), "竞赛页 → 主頁面", wait=2.5)
    return True


# ---------------------------------------------------------------- 技能购买
def leave_skill_page() -> bool:
    """离开技能页：系统返回 → 若弹「確定要返回嗎？」就点「確認」。返回是否成功。"""
    for _ in range(3):
        N.back()
        time.sleep(1.8)
        blocks = N.ocr()
        if N.has(blocks, "確定要返回", "確定要返回嗎", "確定要離開"):
            matches = [b for b in blocks if str(b.get("text") or "").strip() in ("確定", "确认", "確認")
                       and 650 <= N.center(b)[1] <= 1100]
            if len(matches) != 1:
                print("⚠️ 离开技能页确认按钮不明确，保留现场停止", flush=True)
                return False
            N.tap_at(*N.center(matches[0]), "確認返回（OCR）", wait=2.5)
            return True
        if not N.has(blocks, "獲得技能", "技能篩選"):
            return True                      # 已经不在技能页了
    return False


def purchase_verified(pt_before: int | None, pt_after: int | None,
                      completion_text: bool = False, selected_pt: int | None = None,
                      confirmed_submit: bool = False) -> bool:
    """Verify submission while honoring a readable post-purchase Pt balance."""
    if pt_after is not None and pt_after >= SB.PT_FLOOR:
        return False
    if completion_text:
        return True
    if confirmed_submit and selected_pt is not None and 0 <= selected_pt < SB.PT_FLOOR:
        return True
    return pt_before is not None and pt_after is not None and pt_after < pt_before


def buy_skills() -> bool:
    """Buy skills and verify a completion label or a lower post-purchase Pt value."""
    say("🎯 开始买技能（预设 / 灵感Lv / 降序 / 循环加点）")
    pt_before = SB.pt_value()
    SB.open_settings(True)
    SB.sort_desc(True)
    n = SB.buy_loop(True, 200)
    if n <= 0:
        # After interruption, low Pt may represent pending choices. Only open
        # the reversible confirmation; submit solely when it lists skills.
        pt_current = SB.pt_value()
        blocks = N.ocr()
        options = [b for b in blocks if str(b.get('text') or '').strip() in ('決定', '决定')
                   and 280 <= N.center(b)[0] <= 440 and 1020 <= N.center(b)[1] <= 1130]
        if pt_current is not None and pt_current < SB.PT_FLOOR:
            say(f"✅ 当前剩余Pt={pt_current}，低于最便宜技能价；没有待购技能，继续原局结算")
            return leave_skill_page()
        if pt_current is None or not (N.has(blocks, '獲得技能') and N.has(blocks, '現有技能Pt')) or len(options) != 1:
            say(f"❌ 没有成功点选技能（购买前Pt={pt_before}）；保留现场")
            return False
        N.tap_at(*N.center(options[0]), '检查待提交技能', wait=2.5)
        pending = N.ocr()
        choices = [b for b in pending if str(b.get('text') or '').strip() == '獲得技能'
                   and 430 <= N.center(b)[0] <= 600 and 1130 <= N.center(b)[1] <= 1230]
        if not (N.has(pending, '技能獲得確認') and N.has(pending, '確定要獲得以上技能') and len(choices) == 1):
            say('❌ 未确认待提交技能清单，保留现场')
            return False
        N.tap_at(*N.center(choices[0]), '提交中断前已选技能', wait=3)
        result = N.ocr()
        if not N.has(result, '技能獲得完畢'):
            say('❌ 未观察到技能获得完成，保留现场')
            return False
        closes = [b for b in result if str(b.get('text') or '').strip() in ('關閉', '关闭')
                  and 280 <= N.center(b)[0] <= 440 and 780 <= N.center(b)[1] <= 900]
        if len(closes) != 1:
            return False
        N.tap_at(*N.center(closes[0]), '关闭技能获得完成', wait=2.5)
        return leave_skill_page()
    say(f"   点了 {n} 次 +，按「決定」提交")
    selected_pt = SB.pt_value()  # 此时仍在技能列表，提交后 OCR 可能漏读个位数

    confirmed_submit = False
    N.tap_at(*SKILL_DECIDE, "決定", wait=2.5)
    if N.has(N.ocr(), "確定要獲得"):
        confirmed_submit = True
        N.tap_at(*SKILL_CONFIRM, "確定獲得", wait=3.0)
        # 2026-11-03 20:52 实测：有些技能会弹二次警告
        # 「不會發動的技能。確定仍要獲得技能嗎？」——不点它就卡在弹框上，
        # 后面「關閉」永远等不到。仍要获得：点右下同一颗「獲得技能」。
        for _ in range(3):
            blocks = N.ocr()
            if N.has(blocks, "不會發動", "不会发动"):
                N.tap_at(*SKILL_CONFIRM, "仍要獲得技能（二次警告）", wait=3.0)
                continue
            break
    completion_blocks = N.ocr()
    completion_text = N.has(completion_blocks, "獲得完畢", "已獲得技能")
    if completion_text:
        N.tap_at(*SKILL_CLOSE, "關閉", wait=2.5)
    remaining_pt = SB.pt_value()
    if remaining_pt is None:
        say("   ⚠️ 技能提交后未能读取剩余 Pt")
    else:
        say(f"   技能提交后剩余 Pt={remaining_pt}")
    dump_ocr("skill_pt_remaining", completion_blocks)
    if not purchase_verified(pt_before, remaining_pt, completion_text, selected_pt,
                              confirmed_submit=confirmed_submit):
        say(f"❌ 无法验证技能已提交（Pt {pt_before}→{remaining_pt}，完成提示={completion_text}）；停止结算")
        return False
    say("   ✅ 技能购买已通过Pt下降/游戏完成提示验证")
    N.tap_at(*SKILL_BACK, "返回", wait=2.5)
    return True


# ---------------------------------------------------------------- 进化
def find_marks(rgb: np.ndarray, tpl_name: str,
               x0: int = 40, y0: int = 80, y1: int | None = None) -> list[int]:
    """找「選擇劇本技能進化」左侧勾选框的中心 y（模板取自真机截图）。"""
    grey = rgb[:, :, 0] * 0.299 + rgb[:, :, 1] * 0.587 + rgb[:, :, 2] * 0.114
    tpl_path = ROOT / "MaaUma" / "assets" / "templates" / "nav" / tpl_name
    if not tpl_path.exists():
        return []
    tpl = np.asarray(Image.open(tpl_path).convert("L")).astype(float)
    ph, pw = tpl.shape
    t = tpl - tpl.mean()
    tn = np.sqrt((t * t).sum()) or 1.0
    scores: list[tuple[float, int]] = []
    top = max(0, y0)
    bottom = grey.shape[0] - ph if y1 is None else min(grey.shape[0] - ph, y1 - ph)
    for y in range(top, bottom):
        w = grey[y:y + ph, x0:x0 + pw]
        wq = w - w.mean()
        d = np.sqrt((wq * wq).sum()) * tn
        scores.append(((wq * t).sum() / d if d > 1e-6 else 0.0, y))
    scores.sort(reverse=True)
    peaks: list[int] = []
    for s, y in scores:
        if s < 0.85:
            break
        if all(abs(y - p) > 60 for p in peaks):
            peaks.append(y)
    return sorted(y + ph // 2 for y in peaks)


def do_evo(rgb: np.ndarray) -> int:
    """勾选可见进化组（最多 2 个，跟游戏「尚可選擇 2 個」一致）→ 決定 → 確認。"""
    ys = find_marks(rgb, "evo_check.png")
    say(f"   进化勾选框 y={ys}")
    picked = ys[:2]
    for y in picked:
        N.tap_at(EVO_CHECK_X, y, "勾选进化", wait=1.0)
    if not picked:
        say("   ⚠️ 没找到勾选框，直接按「決定」")
    N.tap_at(*EVO_DECIDE, "決定(进化)", wait=3.0)
    N.tap_at(*EVO_CONFIRM, "確認進化", wait=3.5)
    for _ in range(2):
        time.sleep(1.2)
        N.tap_at(*CONT, "推进进化动画", wait=2.0)
    return len(picked)


EVO_TPL = ROOT / "MaaUma" / "assets" / "templates" / "nav" / "evo_radio.png"
EVO_DECIDE_XY = (520, 1175)     # 进化页右下角的「決定」（真机实测）


def find_radios(bgr: np.ndarray) -> list[int]:
    """找「未选中」的单选圈中心 y（x 固定在 ~70）。

    原理（2026-11-01 23:35 实测）：未选中的圈是浅灰空心圈，和模板 1.00 贴合；
    选中的圈会变成绿色实心，匹配度掉到 0.8 以下 —— 所以"能匹配到 = 还没选"，
    正好拿来做"还没选的有哪些"的判据，不需要识别颜色。
    """
    if not EVO_TPL.exists():
        return []
    tpl = np.asarray(Image.open(EVO_TPL).convert("L")).astype(float)
    th, tw = tpl.shape
    t = tpl - tpl.mean()
    tn = float(np.sqrt((t * t).sum())) or 1.0
    g = (bgr[:, :, 0] * 0.299 + bgr[:, :, 1] * 0.587 + bgr[:, :, 2] * 0.114).astype(float)
    hits = []
    for y in range(200, min(g.shape[0] - th, 1160)):
        best = 0.0
        for x in (50, 56, 62, 68, 74):
            w = g[y:y + th, x:x + tw]
            wq = w - w.mean()
            d = float(np.sqrt((wq * wq).sum())) * tn
            sc = float((wq * t).sum() / d) if d > 1e-6 else 0.0
            if sc > best:
                best = sc
        if best > 0.80:
            hits.append((y + th // 2, best))
    out = []
    for y, sc in hits:
        if out and y - out[-1][0] <= 8:
            if sc > out[-1][1]:
                out[-1] = (y, sc)
        else:
            out.append((y, sc))
    return [y for y, _ in out]


def do_awaken(rgb: np.ndarray) -> bool:
    """「選擇覺醒技能進化」：把**所有** section 的进化项都选上 → 決定 → 確認。

    教训（2026-11-01 23:24）：这一页会有 技能進化①/② 两个 section，
    底部红字写着「可進化的技能若不只一個，請分開選擇」。
    之前只点最上面一个圈就按決定，結果 ② 没选 → 決定无效 → 在原地死循环，
    还把「不進化」当成进化项点。
    正确做法：每次找"还没选"的圈（见 find_radios），跳过「不進化」那一行，
    一个个点到全都选上，再按決定。
    """
    for _ in range(8):
        blocks = N.ocr()
        skip = [N.center(x)[1] for x in blocks if "不進化" in x.get("text", "")]
        # 「不進化」文字的中心比它的单选圈低 ~46px，容差要够（80）才排除得干净
        ys = [y for y in find_radios(rgb) if all(abs(y - s) > 80 for s in skip)]
        say(f"   觉醒进化：未选圈 y={ys}（跳过不進化 {skip}）")
        if not ys:
            N.tap_at(*EVO_DECIDE_XY, "決定（全部已选）", wait=3.0)
            b2, _ = grab()
            if b2 is None:
                return False
            sid2 = identify.identify(b2)["sid"]
            if sid2 == "train_awaken":
                # 还有没选到的（可能在折叠区）→ 往下滚一点再找
                say("   还停在进化页 → 向下滚动找剩下的 section")
                N.swipe(360, 900, 360, 620)
                time.sleep(1.2)
                b2, _ = grab()
                if b2 is None:
                    return False
                rgb = b2
                continue
            # 就着刚识别过的那张 b2 读，不再为查「確認」重新截一张整屏。
            if "確認" in N.text_of(N.ocr_saved_frame(str(DBG / SHOT_NAME), (0, 0, 720, 1280))):
                N.tap_at(*EVO_CONFIRM, "確認決定", wait=3.0)
            return True
        y = ys[0]
        N.tap_at(70, y, f"单选圈 y={y}", wait=1.4)
        b3, _ = grab()
        if b3 is None:
            return False
        rgb = b3
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--skip-skill", action="store_true",
                    help="技能已经买过（断点续跑用），别再点进技能页")
    args = ap.parse_args()
    if args.dry_run:
        # The state machine includes nested skill purchase and recovery helpers.
        # A partial input mock is unsafe: fail before screenshot, files, or input.
        say("🧪 结算 dry-run 暂不支持流程模拟；安全退出，未执行任何操作")
        return 0

    import train_settle_evidence as evidence
    from connection_recovery import child_checkpoint, idle_words, REVIEW_RC
    from story_unlock_notice import unlock_return_button
    from task_input_gate import TaskInputGateError

    capability_names = ("MAAUMA_LOADING_URL", "MAAUMA_LOADING_KEY", "MAAUMA_LOADING_PARENT_RECOVERY")
    capability = tuple(map(os.environ.get, capability_names))
    permit_url, permit_key, parent = capability
    started_at = evidence.active_start()
    job = os.environ.get("MAAUMA_CONNECTION_JOB")
    address = os.environ.get("MAAUMA_LOADING_ADDRESS")
    if job and not address:
        say("缺少原任务设备，保留育成待核")
        return REVIEW_RC
    checkpoint = evidence.checkpoint_path(DBG, job) if job else None
    snapshot = None
    panel_dispatched = False

    def same_task():
        return ((job, address) == (os.environ.get("MAAUMA_CONNECTION_JOB"),
                                   os.environ.get("MAAUMA_LOADING_ADDRESS"))
                and evidence.active_start() == started_at)

    def still_owned():
        return same_task() and evidence.checkpoint_unchanged(checkpoint, snapshot)

    def owns_unlock_frame():
        def same_owner():
            if not same_task() or tuple(map(os.environ.get, capability_names)) != capability:
                return False
            return still_owned() if snapshot is not None else not checkpoint.parent.exists()

        return (checkpoint is not None and parent == "1" and bool(permit_url and permit_key)
                and same_owner() and unlock_permitted(permit_url, permit_key) and same_owner())

    def queue_unlock(frame, captured):
        def settings():
            return json.loads(evidence.SCHEDULE.read_text(encoding="utf8"))["settings"]

        # 导入放在外面：下面的 except 要用 StoryBindAfterEnqueueError，若它随
        # import 一起失败，处理异常时就会变成 NameError。
        try:
            from story_discovery import StoryBindAfterEnqueueError, StoryDiscoverer
            from story_queue import StoryQueue
        except ImportError as exc:
            say(f"   剧情开放未入队，继续育成结算：{exc}")
            return

        try:
            # discover_saved_unlock 自己就是「入队 + 同一串行窗口内绑持久已核目标」两步；
            # 绑定失败会抛 StoryBindAfterEnqueueError，所以下面要分别说清是哪一步失败，
            # 别把「已入队但没目标」说成「没入队」。
            queue = StoryQueue(evidence.SCHEDULE.parent / "state" / "story.sqlite3")
            jobs = StoryDiscoverer(queue, read_settings=settings).discover_saved_unlock(
                frame=frame, frame_sha256=sha256(captured.data).hexdigest(),
                observed_at=captured.observed_at, ocr_saved_frame=N.ocr_saved_frame,
                still_owned=owns_unlock_frame,
            )
            if jobs:
                say(f"   剧情开放待办已确认并绑定持久目标：{jobs[0].id}")
            else:
                say("   剧情开放身份未核实，跳过入队")
        except StoryBindAfterEnqueueError as exc:
            say(f"   剧情开放已入队但绑定持久目标失败，继续育成结算：{exc}")
        except Exception as exc:
            say(f"   剧情开放未入队，继续育成结算：{exc}")

    def open_checkpoint():
        nonlocal snapshot
        if not same_task():
            raise ValueError("原育成任务身份已变化")
        if snapshot is None:
            snapshot = evidence.open_checkpoint(checkpoint, job, address, started_at)

    def protected_tap(action, point, why, wait):
        nonlocal snapshot
        try:
            if checkpoint:
                open_checkpoint()
                point = tuple(map(int, point))
                if frame.read_bytes() != frame_bytes:
                    raise ValueError("用于识别的原帧已变化")
                snapshot = evidence.save_intent(checkpoint, snapshot, action, point, frame_bytes)
                if not still_owned():
                    raise ValueError("派发前原育成检查点已变化")
            N.tap_at(*point, why, wait=wait)
        except TaskInputGateError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            say(f"{why}未能核实，保留原检查点：{exc}")
            return False
        return True

    def after_reconnect():
        try:
            if not started_at or not same_task():
                raise ValueError("缺少原育成启动交接")
            if snapshot is not None and not still_owned():
                raise ValueError("重登后原育成检查点已变化")
            row = evidence.reconnected_receipt(DBG, job, address, started_at)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            say(f"重登后原局待核：{exc}")
            return REVIEW_RC
        say(f"重登后核实原局已入账：{row['settled_at']}，评价分 {row['score']}")
        return evidence.ALREADY_RECORDED_RC

    if checkpoint and (checkpoint.parent.exists() or evidence.panel_directory(DBG, job, address).exists()):
        # 原执行请求重复进入时只读核对，保留原意图和 OCR。
        return after_reconnect()
    t0 = time.time()
    # 新的一局从零开始记，别把上一局的帧混进来
    try:
        SETTLE_OCR.unlink(missing_ok=True)
    except OSError as exc:
        say(f"❌ 无法清理上次结算 OCR，停止以免污染本次记录：{exc}")
        return 3
    dumped: set[str] = set()
    bought = bool(args.skip_skill)
    back_tries = 0
    evo_rounds = 0
    last_sid = ""
    hist: list[str] = []
    prev_key = None
    frozen = 0            # 同一帧连着出现几次 = 卡死程度
    entered = False       # 已经走进过结算链（履历/结束确认等）
    result_return_requested = False  # only end-page home navigation can prove completion
    unknown_wait = 0      # 未知屏连续等了几次
    animation_taps = 0    # 单次结算动画推进总次数，跨画面也不重置
    result_button_waits = 0  # 已识别结果页但按钮未加载时，有限重读
    research_waits = 0  # 进度动画可能先出现标题，按钮延迟加载
    setup_waits = 0  # never click setup; allow a brief result entrance transition

    for step in range(MAX_STEPS):
        if time.time() - t0 > args.timeout:
            say(f"⏱ 超时（{args.timeout}s），退出")
            return 2

        captured = grab_frame() if checkpoint else None
        if checkpoint:
            bgr, rgb = (captured.bgr, captured.rgb) if captured is not None else (None, None)
        else:
            bgr, rgb = grab()
        if bgr is None:
            say("   截图连续失败，等 2 秒重来")
            time.sleep(2.0)
            continue
        sid = identify.identify(bgr)["sid"]
        if is_training_setup_sid(sid):
            say(f"🚫 结算状态机识别到开局页 {sid}；拒绝点击继续或确认，安全退出")
            return 2
        frame = DBG / SHOT_NAME
        if captured is not None:
            try:
                frame_bytes = captured.data
                page_blocks = N.ocr_saved_frame(str(frame), (0, 0, 720, 1280))
                if frame.read_bytes() != frame_bytes:
                    raise OSError("用于识别的原帧已变化")
            except OSError as exc:
                say(f"原育成帧无法读取，保留检查点：{exc}")
                return REVIEW_RC
        else:
            page_blocks = N.ocr()
        unlock_return = unlock_return_button(page_blocks) if captured is not None else None
        # A long-running training result can be covered by the daily login
        # chain or by the game's idle/network timeout. Handle only explicitly
        # recognized screens; relogin returns to home without starting a new run.
        idle_error = idle_words(N.text_of(page_blocks))
        if idle_error or (sid == "unknown" and unlock_return is None and unknown_wait >= 2):
            if checkpoint:
                try:
                    open_checkpoint()
                except (OSError, ValueError) as exc:
                    say(f"断线前无法保留原育成检查点：{exc}")
                    return REVIEW_RC
                if child_checkpoint(still_owned):
                    return after_reconnect()
            if idle_error:
                return REVIEW_RC
        if N.is_login_error(page_blocks):
            if checkpoint:
                say("会话错误未匹配原任务的断线恢复凭据，保留育成待核")
                return REVIEW_RC
            message = N.relogin(timeout=180)
            say("   " + message)
            return 2 if "失败" in message else REVIEW_RC

        if unlock_return is not None:
            # 领取或返回时都可能先出现弹窗。在当前帧消失前登记，随后由结算收尾推进。
            queue_unlock(frame, captured)
            try:
                if frame.read_bytes() != frame_bytes:
                    raise OSError("开放提示原帧已变化")
            except OSError as exc:
                say(f"   返回按钮需要从新帧核实：{exc}")
                continue
            sid = "end_page"
            page_blocks = [unlock_return]

        event_button = N.event_reward_continue(page_blocks)
        if event_button is not None:
            if not protected_tap("event_reward_continue", N.center(event_button), "育成活动Pt报酬 → 继续", 3.0):
                return REVIEW_RC
            entered = True
            unknown_wait = 0
            result_button_waits = 0
            continue
        receipt_button = N.reward_receipt_close(page_blocks)
        if receipt_button is not None:
            # A receipt overlay alone cannot prove training completion.
            if not protected_tap("reward_receipt_close", N.center(receipt_button), "已领取报酬明细 → 关闭", 3.0):
                return REVIEW_RC
            unknown_wait = 0
            result_button_waits = 0
            continue
        popup_kind = N.is_daily_popup(page_blocks)
        if popup_kind and popup_kind != "date_change":
            action = N.dismiss_daily_popup(page_blocks)
            if action:
                say("   " + action)
                continue
        # An unread-mail invitation can cover the home page after the final
        # return. Only dismiss the verified left cancel button from one frame.
        if '未讀郵件' in N.text_of(page_blocks) and '請前往用戶中心確認' in N.text_of(page_blocks):
            path = str(DBG / 'settle_mail_check.png')
            if not N.shot(path):
                return 2
            modal = N.ocr_saved_frame(path, (60, 370, 600, 520), 2)
            joined = N.text_of(modal)
            cancel = [b for b in modal if str(b.get('text') or '').strip() == '取消'
                      and float(b.get('score') or 0) >= .7
                      and 150 <= N.center(b)[0] <= 250 and 800 <= N.center(b)[1] <= 860]
            if not ('未讀郵件' in joined and '請前往用戶中心確認' in joined and len(cancel) == 1):
                say('❌ 邮件提醒取消按钮未能安全识别，保留现场')
                return 2
            N.tap_at(*N.center(cancel[0]), '结算后未读邮件提醒 → 取消', wait=3.0)
            continue
        research_button = N.research_increase_continue(page_blocks)
        if research_button is not None:
            # A confirmed research-progress overlay occurs inside the result
            # chain; resume without treating it as a new training run.
            entered = True
            unknown_wait = 0
            research_waits = 0
            N.tap_at(*N.center(research_button), '育成结算因子研究 → 继续', wait=3.0)
            continue
        if '因子研究' in N.text_of(page_blocks) and '研究量條提升' in N.text_of(page_blocks):
            research_waits += 1
            if research_waits <= 8:
                say(f'⏳ 因子研究动画按钮未就绪，等待重新识别 {research_waits}/8')
                time.sleep(2.5)
                continue
            say('❌ 因子研究提示按钮持续未能安全识别，保留现场')
            return 2
        research_waits = 0
        if sid in ("arena_done", "arena_done2", "unknown"):
            # A previous arena job may have stopped after spending its RP.
            # Only the guarded result-page helper may advance it; never tap
            # the adjacent replay button or start another race.
            from arena import post_race_continue
            arena_blocks = page_blocks if checkpoint else N.ocr()
            arena_button = post_race_continue(arena_blocks)
            if arena_button is not None:
                N.tap_at(*N.center(arena_button), '竞技场结果 → 继续', wait=3.0)
                continue
            page_blocks = arena_blocks
        if sid == "unknown":
            page_blocks = page_blocks if page_blocks is not None else N.ocr()
            if leave_competition_page(sid, page_blocks):
                continue
            text_sid = classify_settlement_text(page_blocks)
            if text_sid == "training_setup":
                setup_waits += 1
                if setup_waits <= 3:
                    say(f"⏳ 疑似开局/结果入口过渡页，仅等待重读 {setup_waits}/3")
                    time.sleep(3)
                    continue
                say("🚫 结算流程持续落在开局/模式选择页；不点继续、不启动新育成，安全退出")
                return 2
            setup_waits = 0
            if text_sid:
                say(f"   OCR明确识别结算页：{text_sid}")
                sid = text_sid
        elif sid in ("arena_race", "arena_lobby"):
            if not checkpoint:
                page_blocks = N.ocr()
            if leave_competition_page(sid, page_blocks):
                continue
            text_sid = classify_settlement_text(page_blocks)
            if text_sid == "training_setup":
                say("🚫 竞技场模板与开局文字冲突，安全停止")
                return 2
            sid = text_sid or "unknown"

        # 结算关键屏：OCR 落盘（只这几屏，避免把整局杂数字都吸进留档）
        if sid in ("history", "train_rank") and sid not in dumped:
            dumped.add(sid)
            dump_ocr(sid, page_blocks)

        # A date-change dialog can cover a result page. Dismiss only its
        # explicit center OK; never advance the blurred underlying result.
        home_blocks = N.ocr() if sid in ("home", "unknown") else []
        if home_blocks and N.has(home_blocks, '變更日期', '变更日期') and N.has(home_blocks, '日期已變更', '日期已变更'):
            ok = [b for b in home_blocks if str(b.get('text') or '').replace(' ', '').upper() in ('OK', 'ＯＫ')
                  and 280 <= N.center(b)[0] <= 440 and 780 <= N.center(b)[1] <= 900]
            if len(ok) != 1:
                # Recapture and require both title/body on that same image,
                # then scale only the modal button region for OCR.
                path = str(DBG / 'settle_date_check.png')
                if not N.shot(path):
                    return 2
                modal = N.ocr_saved_frame(path, (200, 380, 320, 300), 2)
                bt = N.ocr_saved_frame(path, (200, 780, 320, 110), 3)
                ok = [b for b in bt if str(b.get('text') or '').replace(' ', '').upper() in ('OK', 'ＯＫ')
                      and float(b.get('score') or 0) >= .6 and 280 <= N.center(b)[0] <= 440 and 780 <= N.center(b)[1] <= 900]
                if not (N.has(modal, '變更日期', '变更日期') and N.has(modal, '日期已變更', '日期已变更') and len(ok) == 1):
                    say('❌ 日期变更弹窗按钮未识别，保留现场')
                    return 2
            N.tap_at(*N.center(ok[0]), '日期变更 → OK', wait=3.0)
            continue
        # A home template is shared with dialogs. Inspect text before acting.
        pending_home = ((sid == "home" or is_home(home_blocks)) and N.has(
            home_blocks, "培育結束前", "培育结束前", "確定因子前", "确定因子前", "自主訓練中", "自主训练中"))
        if pending_home and not result_return_requested:
            button = home_training_button(home_blocks)
            if button:
                N.tap_at(*N.center(button), "待结算主页 → 培育卡OCR", wait=4.0)
                continue
            # The card title is sometimes OCR'd but its large green label is not.
            # Only use this bounded fallback after the same frame proves both the
            # home page and the pending-training marker; never click this on a
            # generic home screen.
            if N.has(home_blocks, "培育結束前", "培育结束前"):
                N.tap_at(590, 1100, "待结算主页 → 培育卡区域兜底", wait=4.0)
                continue
            say("❌ 待结算主页未定位到培育卡；拒绝猜点")
            return 2
        if home_blocks and is_home(home_blocks) and classify_settlement_text(home_blocks) is None:
            if settlement_complete(sid, entered and result_return_requested, True):
                say("✅ 已走过本次结果链并回到主页，结算结束")
                return 0
            say("❌ 主页上没有本次结果链；不再把主页误报为结算成功")
            return 2


        if sid == "evo_animation":
            if animation_taps >= 8:
                say("❌ 技能进化动画推进达到上限，保留现场停止")
                return 2
            animation_taps += 1
            entered = True
            say(f"   已识别技能进化动画，推进 {animation_taps}/8")
            N.tap_at(360, 1198, "技能进化动画 TAP", wait=3.0)
            continue

        if sid == "unknown":
            unknown_wait += 1
            if unknown_wait <= 3:
                say(f"   未知屏（未分类），只等待不点击（{unknown_wait}/3）")
                time.sleep(2.5)
                continue
            say("❌ 连续画面未识别；不执行通用继续/关闭/返回点击，安全退出")
            try:
                dump_ocr("unknown_terminal", page_blocks)
                shot_path = DBG / f"settle_unknown_{time.strftime('%Y%m%d-%H%M%S')}.png"
                N.shot(str(shot_path))
                say(f"   未知页现场已保存：{shot_path.name}")
            except Exception as exc:
                say(f"   保存未知页现场失败：{exc}")
            return 2
        unknown_wait = 0

        # ---- 卡死分级自愈：帧完全没变才算卡（同屏翻页内容会变，不能当卡死）----
        key = (sid, hash(rgb.tobytes()))
        frozen = frozen + 1 if key == prev_key else 0
        prev_key = key
        if frozen >= 2:
            say("❌ 结算画面多次完全不变；不执行通用自愈盲点，保留现场")
            dump_ocr(f"frozen_{sid}", page_blocks)
            return 2
        hist.append(sid)
        if sid != last_sid:
            say(f"[{step}] 屏={sid}")
            last_sid = sid

        if sid == "train_panel":
            if panel_dispatched:
                say("前往培育已派发，原面板未推进，保留未决")
                return REVIEW_RC
            # 正式启动有交接时间时，从同一张保存帧读取面板标题、计时和按钮。
            if started_at:
                try:
                    panel = N.ocr_saved_frame(str(frame), (50, 375, 630, 515))
                except OSError as exc:
                    say(f"零倒计时面板无法读取，保留现场：{exc}")
                    return REVIEW_RC
                timer_blocks = [b for b in panel if 325 <= N.center(b)[0] <= 650
                                and 680 <= N.center(b)[1] <= 770 and b.get("score", 0) >= .7]
                txt = N.text_of(timer_blocks)
            else:
                if checkpoint:
                    x, y, w, h = map(int, ROI_TIME.split(","))
                    blocks = [b for b in page_blocks if x <= N.center(b)[0] < x + w
                              and y <= N.center(b)[1] < y + h]
                else:
                    blocks = N.ocr(roi=ROI_TIME)
                txt = N.text_of(blocks)
            # 游戏里的倒计时是**全角冒号**「0：22：18」，不归一化就永远匹配不到
            remaining = parse_training_timer(txt)
            if remaining is None:
                # 实测 ROI 200,700,470,90 的窄裁会把计时整段丢掉（20:10 帧：
                # 整屏读得到「還有 0：24：44」，该 ROI 在 1/2/3/4 倍都是 0 块）。
                # 退一步用整屏块，但先把顶栏的 TP（還有 mm:ss）和 RP（還剩 0:00:00）
                # 剔掉，只留 y>=120 的面板本体。
                wide = [b for b in (page_blocks or []) if N.center(b)[1] >= 120]
                remaining = _lenient_timer(N.text_of(wide))
                if remaining is not None:
                    say(f"   ROI 计时不可读，整屏读到 {remaining}s，据此判定")
            if remaining is None:
                # 零倒计时面板的计时偶尔读不出来，但「前往培育」只在育成结束时才出现
                # 在面板右下（进行中的面板是进度条 + 自主訓練中…，实测没有这个按钮）。
                # 同一帧上按钮唯一且落点在右侧时按「已结束」继续，别让一局 15 TP 白挂。
                probe = page_blocks if page_blocks is not None else N.ocr()
                guess = N.find(probe, "前往培育", near_y=833)
                if guess and 380 <= N.center(guess)[0] <= 680 and 750 <= N.center(guess)[1] <= 900:
                    say("   剩余时间读不到，但面板唯一识别到「前往培育」→ 按已结束继续")
                    remaining = 0
                else:
                    say("❌ 无法确认育成剩余时间，保留现场暂停，不自动重试")
                    return 2
            if remaining > 0:
                say(f"⏳ 育成还在进行中（{txt.strip()[:24]}），本次不结算")
                return 4
            say("   剩余 0:00:00 → 点「前往培育」")
            entered = True
            if started_at:
                def exact(label, blocks, bounds):
                    x0, y0, x1, y1 = bounds
                    return [b for b in blocks if b.get("text") == label and b.get("score", 0) >= .7
                            and x0 <= N.center(b)[0] <= x1 and y0 <= N.center(b)[1] <= y1]

                buttons = exact("前往培育", panel, (380, 750, 680, 900))
                if (len(buttons) != 1 or len(exact("自主訓練培育", panel, (240, 375, 480, 465))) != 1
                        or len(exact("剩餘時間", timer_blocks, (325, 680, 440, 770))) != 1
                        or not same_task()):
                    say("正式交接或零倒计时面板证据不完整，保留现场")
                    return REVIEW_RC
                button = buttons[0]
                try:
                    if frame.read_bytes() != frame_bytes:
                        raise ValueError("零倒计时面板原帧已变化")
                    open_checkpoint()
                    path = evidence.save_panel(DBG, frame_bytes, started_at, timer_blocks, button)
                except (OSError, ValueError) as exc:
                    say(f"面板证据保存失败，保留现场：{exc}")
                    return REVIEW_RC
                say(f"本次育成零倒计时面板已保存：{path}")
            else:
                button = N.find(page_blocks if checkpoint else N.ocr(), "前往培育", near_y=833)
                if not button or not (380 <= N.center(button)[0] <= 680 and 750 <= N.center(button)[1] <= 900):
                    say("❌ 未识别到面板右侧前往培育按钮，不猜点")
                    return 2
            panel_dispatched = True
            if not protected_tap("go_training", N.center(button), "前往培育OCR", 4.0):
                return REVIEW_RC
            time.sleep(2.0)
            continue

        if sid in ("history", "train_end", "skill_page", "train_evo", "train_awaken", "train_rank"):
            entered = True

        if sid == "history":
            N.tap_at(*HISTORY_OK, "OK", wait=2.5)
            continue

        if sid == "train_end":
            if not bought:
                N.tap_at(*END_SKILL, "技能", wait=3.0)
                time.sleep(1.5)
                _sid2 = wait_for_skill_page()
                if _sid2 == "skill_page":
                    if not buy_skills():
                        say("❌ 技能购买未验证，停止结算并保留现场")
                        return 2
                else:
                    say(f"❌ 点入技能页后识别到 {_sid2}；不跳过购技，停止结算")
                    return 2
                bought = True
                continue
            say("   买完 → 点「培育結束！」")
            N.tap_at(*END_FINISH, "培育結束！", wait=3.0)
            time.sleep(1.5)
            if N.has(N.ocr(), "確定要結束"):
                N.tap_at(*END_DIALOG_END, "結束", wait=3.5)
                time.sleep(2.0)
            continue

        if sid == "skill_complete":
            closes = [b for b in (page_blocks or N.ocr())
                      if str(b.get('text') or '').strip() in ('關閉', '关闭')
                      and 280 <= N.center(b)[0] <= 440 and 780 <= N.center(b)[1] <= 900]
            if len(closes) != 1:
                say('❌ 技能完成弹窗关闭按钮未能唯一识别，保留现场')
                return 2
            N.tap_at(*N.center(closes[0]), '关闭技能获得完成', wait=2.5)
            bought = True
            continue

        if sid == "skill_page":
            # 2026-11-03 19:30 实测：买完点「關閉」会回到**技能页**（不是结算确认页），
            # 以前这里无条件再买一遍 → 第二次买时列表已经空了，白跑一趟，
            # 更糟的是第二次的 open_settings 会在列表上乱点。所以买过就返回。
            if bought:
                back_tries += 1
                say("   买完了 → 离开技能页")
                if not leave_skill_page():
                    say("   ⚠️ 技能页退不出去，稍后重试")
                    if back_tries > 4:
                        N.back()
                continue
            if not buy_skills():
                say("❌ 技能购买未验证，停止结算并保留现场")
                return 2
            bought = True
            continue

        if sid == "train_evo":
            next_round = next_evo_round(evo_rounds, 6)
            if next_round is None:
                say("❌ 剧本进化页连续出现超过 6 轮；停止盲目确认并安全退出")
                return 2
            evo_rounds = next_round
            say(f"   进化第 {evo_rounds} 屏")
            do_evo(rgb)
            continue

        if sid == "train_awaken":
            next_round = next_evo_round(evo_rounds, 8)
            if next_round is None:
                say("❌ 觉醒进化页连续出现超过 8 轮；停止盲目确认并安全退出")
                return 2
            evo_rounds = next_round
            say(f"   觉醒技能进化 第 {evo_rounds} 次")
            do_awaken(rgb)
            continue

        if sid == "refill_confirm":
            # Some client versions show the terminal page with a safe
            # 「前往主頁面」 button instead of 「關閉」. It is valid only
            # after the observed result chain; never click 「再次培育」.
            entered = True
            blocks = page_blocks if page_blocks is not None else N.ocr()
            home_button = N.find(blocks, "前往主頁面", near_y=860)
            if home_button and 80 <= N.center(home_button)[0] <= 330 and 820 <= N.center(home_button)[1] <= 980:
                result_return_requested = True
                N.tap_at(*N.center(home_button), "育成结束页 → 前往主頁面（不再次培育）", wait=3.0)
                continue
            button = N.find(blocks, "關閉", "关闭", near_y=840)
            if button and 40 <= N.center(button)[0] <= 360 and 780 <= N.center(button)[1] <= 1000:
                result_return_requested = True
                N.tap_at(*N.center(button), "育成结束 → 关闭（不再次培育）", wait=3.0)
                continue
            say("❌ 育成结束页未定位到安全返回按钮，禁止点击再次培育，保留现场")
            dump_ocr("unhandled_refill_confirm", blocks)
            return 2

        if sid == "train_rank":
            entered = True
            # RANK 页按钮位置会随设备裁切/安全区变化；优先用当前帧底部 OCR，
            # 固定坐标只作同一安全区域内的兜底，避免旧坐标导致无限重复点击。
            blocks = page_blocks if page_blocks is not None else N.ocr()
            button = N.find(blocks, "繼續", "下一步", near_y=1040)
            if button and 180 <= N.center(button)[0] <= 540 and 1040 <= N.center(button)[1] <= 1240:
                N.tap_at(*N.center(button), f"RANK → {button['text']}", wait=3.0)
            else:
                N.tap_at(*CONT, "RANK → 底部繼續（固定兜底）", wait=3.0)
            continue

        if sid in ("detail", "reward1", "reward2"):
            entered = True
            blocks = page_blocks if page_blocks is not None else N.ocr()
            button = N.find(blocks, "繼續", "下一步", "OK", near_y=1160)
            if not button:
                button = N.find(blocks, "繼續", near_y=1160)
            if not button and sid == "detail":
                button = N.find(blocks, "關閉", near_y=1160)
            if button and 180 <= N.center(button)[0] <= 540 and 1050 <= N.center(button)[1] <= 1240:
                if sid == "reward1":
                    gained = reward_fans_gained(blocks)
                    if gained is not None:
                        try:
                            with open(SETTLE_OCR, "a", encoding="utf-8") as f:
                                f.write(json.dumps({"state": "reward1_fans", "fans_gained": gained}, ensure_ascii=False) + "\n")
                            say(f"   📝 本局新增粉丝 {gained:,} 人")
                        except Exception as exc:
                            say(f"   ⚠️ 新增粉丝留档失败：{exc}")
                result_button_waits = 0
                point = N.center(button)
                description = f"结算页 {sid} → {button['text']}"
                if sid == "detail":
                    N.tap_at(*point, description, wait=3.0)
                elif not protected_tap(sid, point, description, 3.0):
                    return REVIEW_RC
            else:
                result_button_waits += 1
                if result_button_waits <= 4:
                    say(f"   结果页 {sid} 按钮未识别，等待重读 {result_button_waits}/4")
                    time.sleep(3.0)
                    continue
                say(f"⚠️ 已识别结算结果页 {sid}，但未找到页底推进按钮；安全停止")
                dump_ocr(f"unhandled_{sid}", blocks)
                return 2

            continue

        if sid in ('reward_receipt', 'event_reward'):
            # Template identity can arrive before the safe OCR button/anchors.
            # Never use the template alone to click; reread bounded fresh frames.
            result_button_waits += 1
            if result_button_waits <= 4:
                say(f'⏳ 报酬页安全按钮尚未就绪，等待重读 {result_button_waits}/4')
                time.sleep(3.0)
                continue
            say('❌ 报酬页未能完整核验，保留现场停止')
            dump_ocr('unverified_reward_page', page_blocks)
            return 2

        if sid == "end_page":
            entered = True
            blocks = page_blocks if page_blocks is not None else N.ocr()
            button = N.find(blocks, "前往主頁面")
            if not button:
                say("⚠️ 已识别育成结束页，但未找到「前往主頁面」；安全停止")
                dump_ocr("unhandled_end_page", blocks)
                return 2
            result_return_requested = True
            N.tap_at(*N.center(button), "育成结束页 → 前往主頁面", wait=3.0)
            continue

        if sid == "factor":
            entered = True
            blocks = page_blocks if page_blocks is not None else N.ocr()
            if N.has(blocks, "確定要獲得此因子"):
                if not protected_tap("factor_acquire_confirm", EVO_CONFIRM, "確定獲得因子", 3.5):
                    return REVIEW_RC
            elif N.has(blocks, "因子獲得"):
                if not protected_tap("factor_acquire_select", (512, 1178), "因子確定", 3.0):
                    return REVIEW_RC
            else:
                say("⚠️ 因子结果页文字不完整；不触碰可能消耗TP的控件")
                dump_ocr("unhandled_factor", blocks)
                return 2
            continue

        # Unhandled identified screens stop here; unknown pages never get guessed actions.
        say(f"❌ 无处理器的结算屏：{sid}；安全停止")
        try:
            dump_ocr(f"unhandled_{sid}", page_blocks)
            shot_path = DBG / f"settle_unhandled_{sid}_{time.strftime('%Y%m%d-%H%M%S')}.png"
            N.shot(str(shot_path))
            say(f"   现场已保存：{shot_path.name}")
        except Exception as exc:
            say(f"   保存现场失败：{exc}")
        return 2
        b = N.ocr()
        hit = None
        for w in ("繼續", "關閉", "OK", "決定"):
            hit = N.find(b, w)
            if hit:
                break
        if hit:
            N.tap_at(*N.center(hit), hit["text"], wait=2.5)
            unknown_wait = 0
        else:
            # OCR 读不出时兜一层：底部绿色「繼續」按钮（白字绿底 OCR 常年失手）
            ys = find_marks(rgb, "btn_continue.png", x0=220, y0=1040, y1=1280)
            if ys:
                N.tap_at(360, ys[0], "绿色繼續按钮", wait=2.5)
                unknown_wait = 0
                continue
            unknown_wait += 1
            if unknown_wait <= 3:
                say(f"   未知屏，等加载（第 {unknown_wait} 次）")
                time.sleep(2.5)
            else:
                # ⚠️ 2026-11-02 05:23 的教训：这一屏认不出来就点右上角X/按返回键，
                #    等于把「培育結束→技能→进化→因子」整条收尾链**退掉**了
                #    （分数入账了，但技能没买、进化没做、因子没领）。
                #    结算链的每一屏底部都有一颗"继续/确定"，先推它，别关窗。
                if unknown_wait <= 5:
                    N.tap_at(360, 1178, "未知结算页 → 底部中央「繼續」", wait=2.6)
                    say(f"🩹 未知屏（第 {unknown_wait} 次）→ 点底部中央推进（不关窗）")
                elif unknown_wait <= 7:
                    N.tap_at(517, 1181, "未知结算页 → 右下「確認」", wait=2.6)
                    say(f"🩹 未知屏（第 {unknown_wait} 次）→ 点右下确认（不关窗）")
                else:
                    lvl = min(unknown_wait - 8, 4)
                    what = N.heal(b, lvl)
                    say(f"🩹 未知屏等不出来（第 {unknown_wait} 次）→ 自愈 L{lvl}：{what}")
        continue

    say(f"⚠️ 步数用完仍未回主页，最近 8 屏: {hist[-8:]}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
