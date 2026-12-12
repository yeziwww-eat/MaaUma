"""育成「开始」阶段导航：状态机循环，把游戏从任意画面推进到「自主訓練中」。

为什么不用 pipeline 链：育成入口有 10 多屏、每屏都有动画，还夹着位置随机的活动弹窗。
一条 JSON 链只能按顺序往下走，中途任何一次点击没生效整条任务就废了。这里改成
「每轮全屏 OCR → 按当前是哪一屏决定动作」，任何一屏都能接上，弹窗也能就地处理。

用法:
  python tools/train_start.py --dry-run    # 安全退出，不读取或操作设备
  python tools/train_start.py              # 真跑：确认消耗 15TP 并进入自主訓練
返回码: 0 成功（或试运行到达确认框）/ 2 超时 / 3 未识别

安全：只有识别到「將消耗…確定要繼續嗎」的确认框才会点确认；其余任何情况只点
「繼續 / 決定 / 自動選擇 / 一般模式」这类不会消耗资源的按钮。
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable


def _env() -> dict:
    import os
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("PYTHONPATH", str(ROOT / "py_libs"))
    return env


_SHOT_SEEN: set[str] = set()
_SHOTS_DIR = Path(__file__).resolve().parent.parent / "_debug" / "shots"

import nav_lib as _nav

try:
    import selfheal as _heal_mod
except Exception:
    _heal_mod = None

try:
    import navtrace as _trace_mod
except Exception:
    _trace_mod = None


def ocr() -> list[dict]:
    """整屏 OCR，走常驻服务（约 0.9 秒/次）；服务挂了自动退回慢路径。"""
    return _nav.ocr()


def tap(x: int, y: int, wait: float = 1.6) -> None:
    """点一下。常驻服务点击约 0.05 秒，不再每次起 gui.py 子进程。"""
    _nav.tap(x, y, wait=wait)


def joined(blocks: list[dict]) -> str:
    return _nav.text_of(blocks)


def find(blocks: list[dict], *keys: str, near_y: int | None = None) -> dict | None:
    return _nav.find(blocks, *keys, near_y=near_y)


def center(b: dict) -> tuple[int, int]:
    return _nav.center(b)


def tap_box(b: dict, why: str) -> None:
    _nav.tap_box(b, why)



# ---------------------------------------------------------------- 状态识别

# 本次运行里是否真的进到过「自主訓練中」——决定「前往主頁面」能不能算开局成功
_SEEN_TRAINING = False
_TP_CONFIRM_CLICKED = False
_BOOST_DISABLED = False


def confirmed_tp_cost(blocks):
    """Read only the explicit spending sentence, never balance/timer digits."""
    import re
    costs = set()
    for b in blocks:
        if not 1000 <= _block_center(b)[1] <= 1090:
            continue
        t = str(b.get("text") or "").replace(" ", "").translate(str.maketrans("０１２３４５６７８９ＴＰ", "0123456789TP"))
        m = re.search(r"(?:將|将)消耗([0-9O]+)TP(?:開始|开始)培育", t)
        if m:
            costs.add(int(m[1].replace("O", "0")))
    return next(iter(costs)) if len(costs) == 1 else None


def double_tp_option(blocks):
    """The enabled multiplier has its own exact badge in the final form."""
    labels = [b for b in blocks if "".join(str(b.get("text") or "").split()) in ("活動加倍（消耗TP2倍）", "活动加倍（消耗TP2倍）")
              and 900 <= _block_center(b)[1] <= 1000]
    badge = any("".join(str(b.get("text") or "").split()) == "消耗TP2倍" for b in blocks)
    return labels[0] if badge and len(labels) == 1 else None


def _block_center(b: dict) -> tuple[int, int]:
    x, y, w, h = b["box"]
    return x + w // 2, y + h // 2


def home_training_button(blocks: list[dict]) -> dict | None:
    """Find the actual lower-right 育成 card label, never infer it from a fixed point."""
    candidates = []
    for b in blocks:
        text = b.get("text", "").replace(" ", "")
        x, y = _block_center(b)
        if text in ("培育", "育成") and 500 <= x <= 710 and 1020 <= y <= 1170:
            candidates.append(b)
    return max(candidates, key=lambda b: b.get("score", 0)) if candidates else None


def is_home_screen(blocks: list[dict]) -> bool:
    """Use several spatial home anchors; promotional 全國巡演 is not a page type."""
    t = joined(blocks)
    if not ("TP" in t and "/100" in t):
        return False
    if any(k in t for k in ("自訂配對賽", "隊伍競技場", "剩餘時間")):
        return False
    # 底部主页标签实测会被 OCR 读残：主頁面 → 主面（2026-12-11 20:45 活动横幅盖住
    # 招牌后，同一张主页帧同时丢了 劇場 与 主頁面，三个主页判据全灭）。这里只认
    # 「底部 + 以主开头 + 带面/頁」，仍需 TP 条与育成卡同时成立，不放过面板/竞赛页。
    has_home_tab = any(
        (lambda s: s.startswith("主") and ("面" in s or "頁" in s))(b.get("text", "").replace(" ", ""))
        and _block_center(b)[1] >= 1150
        for b in blocks
    )
    return has_home_tab and home_training_button(blocks) is not None


def bottom_popup_button(blocks: list[dict]) -> dict | None:
    """Only accept a real lower dialog action, not a title such as 繼續培育."""
    candidates = []
    for b in blocks:
        text = b.get("text", "").replace(" ", "")
        x, y = _block_center(b)
        if y >= 800 and 160 <= x <= 680 and any(k in text for k in ("繼續", "關閉", "確定")):
            candidates.append(b)
    if not candidates:
        return None
    return max(candidates, key=lambda b: (b.get("score", 0), -abs(_block_center(b)[1] - 930)))


def classify(blocks: list[dict]) -> str:
    t = joined(blocks)

    # 判定顺序 = 优先级，**具体页面必须排在弹窗兜底之前**。
    # 踩过的坑：首页背景常年挂着「活動舉辦中」横幅，把它当弹窗特征，
    # 会让「編組支援」这类正常页面被判成弹窗，于是一直点空白、来回打转。
    if ((any(w in t for w in ("將消耗", "将消耗", "將花費")) and ("TP" in t or "要繼續嗎" in t))
            or ("最後確認" in t and "開始自主訓練培育" in t)):
        return "spend_confirm"
    # Home may display both 自主訓練中 and an unrelated RP 0:00:00 timer.
    if is_home_screen(blocks):
        return "home"
    if "自主訓練中" in t or "剩餘時間" in t:
        return "training"
    if "最後確認" in t:
        return "final_confirm"
    if "選擇培育模式" in t:
        return "mode"
    if "選擇培育赛馬娘" in t or "選擇培育賽馬娘" in t:
        return "uma"
    if "選擇繼承賽馬娘" in t:
        return "inherit"
    if "編組支援" in t or "開始培育！" in t:
        return "team"
    if "自主訓練培育" in t:
        return "auto_train"
    if "選擇劇本" in t:
        return "scenario"
    # 「培育結束」结果页也有「前往主頁面」（夜间报告 L17 踩过），必须靠
    # 「再次培育 / 辛苦了」这类特征先分出来，否则会被当成「育成内菜单」，
    # 直接 return 0 报成功 —— 调度器就会记一笔 15 TP 并排 50 分钟后的空结算。
    if "再次培育" in t or "辛苦了" in t:
        return "end_page"
    if "前往主頁面" in t:
        # 只有本次真的看到过「自主訓練中」之后，「前往主頁面」才代表「开局成功、退回主页」
        return "to_home_menu" if _SEEN_TRAINING else "end_page"
    # 竞赛页也有 TEAMRANK、選單、主頁面、故事和轉蛋等共用元素。
    if ("自訂配對賽" in t or "隊伍競技場" in t
            or ("競賽活動" in t and "友誼賽" in t)):
        return "arena_page"
    # 「劇場」是主画面内入口；故事/轉蛋只是所有页面共享的底栏标签。
    if is_home_screen(blocks) or ("TP" in t and "/100" in t
                                  and any(k in t for k in ("劇場", "剧场"))):
        return "home"

    # 活动界面（全國巡演之类）：只准退出，绝不选「一起 / 縮短時間」这类可能花资源的选项
    if "請選擇巡演" in t or "確認完畢" in t or "縮短時間" in t:
        return "event_screen"

    # 弹窗兜底（只在上面所有具体页面都不匹配时才走到这里）：
    #   1) 真弹窗特征：歡迎來到 / DESIGN YOUR ISLAND 这类公告标题
    #   2) 屏幕底部有「繼續/關閉/確定」前进按钮
    # 注意**不要**把「活動舉辦中」算进来：它是首页横幅，几乎所有正常页面背景都有。
    if "歡迎來到" in t or "歡迎来到" in t or "DESIGNYOURISLAND" in t.replace(" ", ""):
        return "popup"
    _btn = find(blocks, "繼續", "關閉", "確定")
    if _btn and _btn["box"][1] > 1090:
        return "popup"
    return "unknown"


# ---------------------------------------------------------------- 认图前置判屏（增量，可随时关掉）
# 2026-11-01 新增：模板认图优先，认不出来才回到上面那套文字 classify()。
# 关掉：环境变量 NAV_USE_TEMPLATES=0 —— 完全回到改动前的行为，一行都不生效。
#
# 取图方式（本任务唯一需要设计的地方）与取舍
# ------------------------------------------
# 常驻 OCR 进程 tools/ocr_server.py 只暴露 ocr / tap / shot <path> / ping 四条命令：
#   `ocr` 只回文本块、不回图；唯一能拿到画面像素的是 `shot <path>`（存 PNG）。
# 所以「直接调常驻进程的截图能力」这条路的终点就是 nav_lib.shot()，没有更便宜的口子；
# 而 `ocr` 那次截图（server 内部 ctrl.cached_image）又拿不出来 —— 除非改 ocr_server.py，
# 那不在本次改动范围内。
#
# 于是选：nav_lib.shot(临时文件) → identify(路径)。每步额外开销实测（720×1280）：
#     截图 RawByNetcat   247 ms  ← 最大头，和 main() 那次 OCR 截图是重复劳动
#     PNG 编码 + 落盘    185 ms  ← ocr_server 里 compress_level 固定，改不了
#     PNG 解码 + 匹配    119 ms  ← 3 屏 FFT，history 的 ROI 最大占 41 ms
#     ─────────────────────────
#     约 550 ms/步（整轮 2.6 s → 3.1 s，+21%）
# 取舍：**不做**「画面没变就跳过截图」的缓存 —— 那会让宝石页在文字未变的相邻两帧里
# 漏掉一次，红线面前不值当。要更快只有一条路：给 ocr_server 加一条 `ocrshot <path>`
# （截一次图、既 OCR 又落盘），能直接省掉那 247 ms 的重复截图，但需改 ocr_server.py。
#
# 可排查性：每步打一行「模板判定 vs 文字判定」，不一致时额外标出来 —— 这是以后
# 排查「模板认错屏」的唯一线索，不要删。

# 认图 sid → 本脚本状态名。显式写出来，不猜：认不出的 sid 一律当 unknown 交给文字判屏。
_SID_MAP: dict[str, str] = {
    "home": "home",
    "gacha": "gem",     # 危险：宝石/转蛋界面 → 立刻退出（红线），绝不点右侧绿色按钮
}

# 文字判屏里「高危」的状态：模板若把它们覆盖掉，多打一行告警（只影响日志，不改行为）
_HIGH_RISK_TEXT = ("spend_confirm", "final_confirm", "end_confirm", "training_running", "training")


def _resolved_template_state(mapped: str, text_state: str) -> str:
    """A home-tab template can remain visible while training is active; honor that state."""
    if mapped == "home" and text_state in _HIGH_RISK_TEXT:
        return text_state
    return mapped


_IDENT_WARNED = False       # 同一进程只告警一次，别刷屏


def _shot_path() -> Path:
    """当前画面截图的落盘位置：每进程固定一个名字、反复覆盖，不会堆临时文件。"""
    return Path(tempfile.gettempdir()) / f"nav_shot_{os.getpid()}.png"


def _warn_once(msg: str) -> None:
    global _IDENT_WARNED
    if _IDENT_WARNED:
        return
    _IDENT_WARNED = True
    print(f"⚠️ 模板认屏不可用，本次及后续一律按 unknown 处理（只报这一次）：{msg}", flush=True)


def _grab_shot() -> str | None:
    """把当前画面落成临时 PNG 并返回路径；拿不到返回 None。

    这是本文件里唯一碰设备的认图代码，单独拆出来是为了能在**离线**测试里替换掉它。
    """
    p = _shot_path()
    try:
        p.unlink(missing_ok=True)       # 先删：截图失败时绝不能让 identify 读到上一帧的旧图
        if not _nav.shot(str(p)):
            return None
        return str(p) if p.exists() else None
    except Exception as exc:
        _warn_once(f"取当前画面异常 {type(exc).__name__}: {exc}（临时图 {p}）")
        return None


def _identify_state(blocks: list[dict]) -> str | None:
    """认图判屏：返回本脚本的状态名；没启用 / 认不出 / 出错一律返回 None（交给 classify）。"""
    if os.environ.get("NAV_USE_TEMPLATES", "1") == "0":
        return None                     # 关掉了：完全走老路径
    try:
        from nav.identify import identify       # 懒加载：缺 numpy/PIL 也不能影响 import 本脚本
    except Exception as exc:
        _warn_once(f"import nav.identify 失败 {type(exc).__name__}: {exc}")
        return None
    img = _grab_shot()
    if img is None:
        _warn_once("nav_lib.shot() 没拿到画面（常驻 OCR 服务不可用？）")
        return None
    try:
        r = identify(img)
    except Exception as exc:                     # 认图崩了不能拖垮导航
        _warn_once(f"identify() 抛异常 {type(exc).__name__}: {exc}")
        return None

    sid = str(r.get("sid") or "unknown")
    score = float(r.get("score") or 0.0)
    text_state = classify(blocks)                # 只为打日志：让分歧看得见（classify 是纯函数）
    mapped = _SID_MAP.get(sid) if sid != "unknown" else None
    if mapped is None:
        print(f"[sid] {sid} {score:.2f} → 用文字判屏 classify={text_state}", flush=True)
        return None
    if mapped == text_state:
        print(f"[sid] {sid} {score:.3f} (模板) / classify={text_state} (文字)", flush=True)
        return mapped
    resolved = _resolved_template_state(mapped, text_state)
    source = "文字" if resolved == text_state else "模板"
    print(f"[sid] {sid} {score:.3f} (模板) / classify={text_state} (文字)"
          f"  ⚠️ 不一致，采用{source}", flush=True)
    if text_state in _HIGH_RISK_TEXT:
        print(f"  ⚠️ 文字判屏是 {text_state}（高危），最终状态={resolved}", flush=True)
    return resolved


BUTTON_WORDS = ("決定", "確定", "確認", "繼續", "開始", "下一步")


def press_main_button(blocks: list[dict], why: str) -> bool:
    """点屏幕上最主要的主按钮（右下角/底部那个），不猜危险按钮。"""
    b = find(blocks, *BUTTON_WORDS, near_y=1180)
    if b:
        tap_box(b, why)
        return True
    return False


# ---------------------------------------------------------------- 主流程

def step(blocks: list[dict], dry_run: bool, repeat: int = 0) -> tuple[bool, int | None]:
    """处理当前画面一次。返回 (是否做了动作, 结束码)。

    repeat = 同一画面连续出现的次数，用来在同一屏上分步动作（先选卡片、再点决定）。
    """
    global _TP_CONFIRM_CLICKED
    text = _nav.text_of(blocks)
    if '變更日期' in text and '日期已變更' in text:
        # 不起目录：TemporaryDirectory 建的目录在沙箱里是 0o700，不可写 —— shot() 静默失败、
        # 退出时 rmtree 抛 PermissionError 顶成 rc1。帧直接落 %TEMP% 根，uuid4 唯一名避让并发，
        # finally 只 unlink。
        path = str(Path(tempfile.gettempdir()) / f'uma-date-start-{uuid.uuid4().hex}.png')
        try:
            if not _nav.shot(path):
                return False, 3
            modal = _nav.ocr_saved_frame(path, (200, 380, 320, 300), 2)
            buttons = _nav.ocr_saved_frame(path, (200, 780, 320, 110), 3)
            candidates = [b for b in buttons if str(b.get('text') or '').replace(' ', '').upper() in ('OK', 'ＯＫ')
                          and float(b.get('score') or 0) >= .6 and 280 <= center(b)[0] <= 440 and 780 <= center(b)[1] <= 900]
            if not (_nav.has(modal, '變更日期') and _nav.has(modal, '日期已變更') and len(candidates) == 1):
                print('⚠️ 日期变更按钮未确认，保留现场', flush=True)
                return False, 3
            _nav.tap_at(*center(candidates[0]), '开局日期变更 → OK', wait=3.0)
            return True, None
        finally:
            Path(path).unlink(missing_ok=True)
    # 05:00 跨日可能在已通过预检、进入开局之后展示登录奖励。
    # 只复用同帧文字+跳过图标双重验证，不恢复未知遮罩层的盲点。
    if '已獲得以上內容' in text:
        action = _nav.dismiss_daily_popup(blocks)
        if action:
            print(action, flush=True)
            return True, None
        print('⏳ 登录奖励跳过图标未确认，保留现场等待', flush=True)
        time.sleep(2.5)
        return False, None
    state = _identify_state(blocks) or classify(blocks)   # ← 认图优先，未中走老办法
    print(f"[state] {state} (repeat={repeat})", flush=True)

    if state == "gem":
        # 认图判定为宝石/转蛋界面：红线里唯一「绝对不许」的东西。
        # 什么都不点（尤其不能点右侧绿色按钮），直接退出。
        print("🚫 认图判定为宝石界面，立即退出", flush=True)
        return False, 4

    _t = _nav.text_of(blocks)
    # These dialogs cover the TP confirmation: handle only the explicit
    # schedule controls, never the obscured resource-spending button below.
    schedule_load = any(s in _t for s in ('確認載入我的賽程表', '确认载入我的赛程表'))
    schedule_done = any(s in _t for s in ('競賽預約完畢', '竞赛预约完毕'))
    if schedule_load or schedule_done:
        if any(s in _t for s in ('寶石', '宝石', '回復', '回复', '不足')):
            print('⚠️ 赛程弹窗含资源警示，保留现场', flush=True)
            return False, 3
        labels = ('決定', '决定') if schedule_load and not schedule_done else ('關閉', '关闭') if schedule_done and not schedule_load else ()
        candidates = [b for b in blocks if str(b.get('text') or '').strip() in labels
                      and 780 <= _block_center(b)[1] <= 900
                      and (380 <= _block_center(b)[0] <= 650 if schedule_load else 220 <= _block_center(b)[0] <= 500)]
        # OCR can mix traditional and simplified glyphs within one phrase.
        normalized = _t.translate(str.maketrans('确认载入这份赛程表竞预约毕关闭', '確認載入這份賽程表競預約畢關閉'))
        evidence = ('要載入這份我的賽程表' in normalized if schedule_load
                    else '已載入我的賽程表' in normalized)
        if evidence and len(candidates) == 1:
            tap_box(candidates[0], '载入赛程表' if schedule_load else '关闭赛程预约完成')
            return True, None
        print('⏳ 赛程弹窗或按钮不明确，等待重新识别，不猜点', flush=True)
        time.sleep(2)
        return False, None
    # TP 不足框：真实 TP 比账本少时就弹这个（用户 2026-11-03 反馈"卡在tp不足的界面"）。
    # 处理：点「否/取消」退出，返回 rc=4 让调度器延后 —— 绝不点「是」（会用道具/宝石恢复）。
    if ("TP不足" in _t or "TP 不足" in _t or "TP點數不足" in _t
            or ("TP" in _t and "不足" in _t and ("回復" in _t or "回复" in _t))):
        print("⛔ 画面提示 TP 不足 → 点「否/取消」退出（不恢复、不消耗道具）", flush=True)
        choices = [b for b in blocks if str(b.get("text") or "").strip() in ("否", "取消")
                   and 650 <= _block_center(b)[1] <= 1100]
        if len(choices) == 1:
            tap_box(choices[0], "TP不足 → 否")
        else:
            print("⚠️ 未识别唯一拒绝按钮，保留弹窗，不猜坐标", flush=True)
            return False, 3
        return True, 8 if "--scheduler-resume-code" in sys.argv else 4

    if state in ("training", "auto_train") and ("培育結束" in _t or
            ("剩餘時間" in _t and any("0:00:00" in b.get("text", "") or
                                     "0：00：00" in b.get("text", "")
                                     for b in blocks if 500 <= _block_center(b)[1] <= 950))):
        # 面板写着「培育結束！/剩餘 0:00:00」：这局已经跑完、只等结算，
        # 这时候去点「前往培育」是结算脚本的活，start 脚本应立即交棒。
        print("⏭ 检测到育成已结束待结算（培育結束）→ 交给结算脚本", flush=True)
        b = find(blocks, "取消")
        if b:
            tap_box(b, "关掉育成面板")
        return True, 7 if "--scheduler-resume-code" in sys.argv else 4

    if state == "training":
        # 育成已经在游戏内后台跑起来了。把它放后台、退回主界面，
        # 这样调度器可以接着穿插别的任务（领奖励、竞技场），不用干等 50 分钟。
        print("✅ 已进入自主訓練（游戏内后台计时）", flush=True)
        b = find(blocks, "前往主頁面")
        if b:
            tap_box(b, "返回主页面 · 育成后台继续")
            return True, None
        print("  → 打开右下角菜单，准备返回主页面", flush=True)
        tap(642, 1230)
        return True, None       # 下一轮 OCR 会看到菜单里的「前往主頁面」

    if state == "spend_confirm":
        if dry_run:
            b = find(blocks, "取消")
            if b:
                tap_box(b, "试运行：取消消耗")
            print("🧪 试运行：已到达 TP 消耗确认框，已取消（未消耗资源）", flush=True)
            return True, 0
        if _TP_CONFIRM_CLICKED:
            print("本次TP确认已发出，结果未核实，保留原意图", flush=True)
            return False, 79
        verdict, word = _nav.spend_guard(blocks)
        if verdict == "forbid":
            print(f"🚫 确认框里出现「{word}」（宝石/有偿资源），按红线绝不点确认，退出", flush=True)
            return False, 4
        if verdict == "ask":
            print(f"❓ 确认框里出现「{word}」（用道具恢复），需要你确认，先不动", flush=True)
            return False, 5
        cost = confirmed_tp_cost(blocks)
        boost = double_tp_option(blocks)
        global _BOOST_DISABLED
        if boost is not None and cost in (30, 60):
            if _BOOST_DISABLED:
                print("🚫 双倍TP选项未关闭，保留现场", flush=True)
                return False, 3
            _BOOST_DISABLED = True
            # Checkbox is immediately to the left of the uniquely located label.
            tap(74, _block_center(boost)[1])
            print("⏳ 已取消活动双倍TP，下一帧重新核验正常费用", flush=True)
            return True, None
        if cost not in (15, 30) or boost is not None:
            print("🚫 未识别唯一正常TP费用（15或30），拒绝确认", flush=True)
            return False, 3
        print(f"[TRAIN_TP_COST] {cost}", flush=True)
        button_blocks = [b for b in blocks if 380 <= _block_center(b)[0] <= 680
                         and 1100 <= _block_center(b)[1] <= 1240]
        b = find(button_blocks, "開始自主訓練培育", "開始培育")
        if b:
            _TP_CONFIRM_CLICKED = True  # set before input: delivery may be uncertain
            tap_box(b, f"确认消耗 {cost}TP 开始育成")
            return True, None
        print("⚠️ 找到确认框但没找到确认按钮", flush=True)
        return False, 3

    if state == "event_screen":
        b = find(blocks, "返回", near_y=1080)
        if b and _block_center(b)[1] >= 800:
            tap_box(b, "活动界面 → 返回（不选任何选项）")
            return True, None
        # Never guess here: (79,1079) is the 社团 icon on the real home screen.
        print("⚠️ 活动页未识别到明确的返回按钮，停止猜点并等待", flush=True)
        time.sleep(2.0)
        return False, None

    if state == "end_page":
        # 这是「上一次培育的结算结果页」：说明这次还没开局。
        # 回主页重新走一遍入口流程，**不能**当成成功（否则会凭空记 15 TP 账）。
        b = find(blocks, "前往主頁面")
        if b:
            tap_box(b, "结算结果页 → 先回主页")
        else:
            tap(128, 916)
        print("  ℹ️ 当前是上次培育的结果页，先回主页再重新进育成", flush=True)
        return True, None

    if state == "to_home_menu":
        b = find(blocks, "前往主頁面")
        if b:
            tap_box(b, "返回主页面 · 育成后台继续")
            return True, None
        return False, 3

    if state == "final_confirm":
        print("⏳ 最终确认页尚无明确TP说明，等待，不提前点击开始", flush=True)
        time.sleep(2)
        return False, None

    if state == "popup":
        b = bottom_popup_button(blocks)
        if b:
            tap_box(b, "关闭活动弹窗")
        else:
            # 以前这里盲点 (360,1207)。实测这一下在「消耗確認」框上正好落在
            # 取消(201,1180) 和 確認(509,1181) 之间 —— 会替用户确认花钱，
            # 在转蛋页则可能点进抽卡。宁可等，也不盲点。
            print("  ⏳ 弹窗没有可点的文字按钮，等待（不盲点）", flush=True)
            time.sleep(2.0)
            return False, None
        return True, None

    if state == "scenario":
        if "培育劇本一覽" in _t or "培育剧本一览" in _t:
            close = find([b for b in blocks if _block_center(b)[1] >= 1100], "關閉", "关闭")
            if not close:
                print("⚠️ 剧本列表没有明确关闭按钮，停止", flush=True)
                return False, 3
            tap_box(close, "关闭剧本列表，保留原剧本")
            return True, None
        if "無人島" in _t or "无人岛" in _t:
            cont = find([b for b in blocks if 980 <= _block_center(b)[1] <= 1130], "繼續", "继续")
            if cont:
                tap_box(cont, "继续当前无人岛剧本")
                return True, None
        b = find(blocks, "一般培育", "一般模式")
        if b:
            tap_box(b, "选择一般剧本")
        else:
            print("⏳ 剧本画面或原定入口尚未识别，等待稳定，不猜坐标", flush=True)
            time.sleep(2)
            return False, None
        return True, None

    if state == "mode":
        # 第一次：点「一般模式」卡片；之后：点「決定」确认
        if repeat == 0:
            b = find(blocks, "般模式")
            if b and b["box"][1] < 320:
                tap_box(b, "选一般模式")
                return True, None
        if press_main_button(blocks, "选培育模式 → 决定"):
            return True, None
        return False, 3

    if state == "uma":
        # A previously selected character can already be shown in the detail
        # pane. Continue that selection without choosing a different character.
        title = [b for b in blocks if b.get('text', '').strip() in ('選擇培育賽馬娘', '選擇培育赛馬娘') and _block_center(b)[1] < 220]
        detail = [b for b in blocks if b.get('text', '').strip() in ('培育資訊', '培育资讯') and 380 <= _block_center(b)[1] <= 470]
        cont = [b for b in blocks if b.get('text', '').strip() in ('繼續', '继续') and 270 <= _block_center(b)[0] <= 440 and 1020 <= _block_center(b)[1] <= 1130]
        if len(title) == len(detail) == len(cont) == 1 and not any(w in _t for w in ('取消', '確認', '确认', '寶石', '宝石')):
            tap_box(cont[0], '继续当前已选赛马娘')
            return True, None
        b = find(blocks, "自動選擇", "自動选择")
        if b:
            tap_box(b, "自动选择赛马娘")
        else:
            print("⏳ 未识别自动选择按钮，等待，不猜坐标", flush=True)
            time.sleep(2)
            return False, None
        return True, None

    if state == "inherit":
        b = find(blocks, "確認自動選擇", "確認", "繼續")
        if b:
            tap_box(b, "确认继承")
            return True, None
        print("⏳ 未识别继承确认按钮，等待，不猜坐标", flush=True)
        time.sleep(2)
        return False, None

    if state == "team":
        if press_main_button(blocks, "编组支援 → 确认"):
            return True, None
        print("⏳ 未识别编组确认按钮，等待，不猜坐标", flush=True)
        time.sleep(2)
        return False, None

    if state == "auto_train":
        b = find(blocks, "自主訓練培育")
        if b:
            tap_box(b, "选自主训练培育")
            return True, None
        return False, 3

    if state == "arena_page":
        b = find(blocks, "主頁面", near_y=1215)
        if b:
            tap_box(b, "競賽頁 → 主頁面")
            return True, None
        print("⚠️ 竞赛页未识别到底部主頁面标签，等待下一帧", flush=True)
        return False, None

    if state == "home":
        # 本次已经进过「自主訓練中」又回到主页 = 开局其实已经成功。
        # 2026-11-02 05:37 踩过：training 分支点右下菜单后直接落回主页，
        # 下一轮又被判成 home → 再点育成卡 → 面板显示"自主訓練中" → 又进 training …
        # 5 秒一圈死循环，一直转到 250s 超时，调度器再重试，整夜空转。
        if _SEEN_TRAINING or "自主訓練中" in _t:
            if not _TP_CONFIRM_CLICKED:
                print("✅ 检测到既有育成正在后台运行，交由调度器接管", flush=True)
                return True, 6 if "--scheduler-resume-code" in sys.argv else 0
            print("✅ 本次开局已进入自主训练并回到主页", flush=True)
            return True, 0
        b = home_training_button(blocks)
        if not b:
            print("⏳ 主页未识别到右下「培育」卡，等待画面稳定，不盲点", flush=True)
            time.sleep(2.5)
            return False, None
        x, y = _block_center(b)
        print(f"  → 主页 → 育成OCR按钮 ({x},{y})", flush=True)
        tap_box(b, "主页 → 右下培育卡")
        return True, None

    # 未知画面：先判断是不是过夜/跨日产生的遮罩层（日期已變更、登入獎勵、公告…），
    # 是就按层级关掉；真认不出来才等（乱点会把游戏点回标题页）
    if _nav.looks_like_overlay(blocks):
        print('⏳ 未识别的遮罩层，等待画面稳定，不执行盲点', flush=True)
        time.sleep(2.5)
        return False, None
    print("  ? 未识别画面，等待", flush=True)
    time.sleep(2.5)
    return False, None


def _reset_run_state() -> None:
    global _SEEN_TRAINING, _TP_CONFIRM_CLICKED, _BOOST_DISABLED
    _SEEN_TRAINING = False
    _TP_CONFIRM_CLICKED = False
    _BOOST_DISABLED = False


def main() -> int:
    _reset_run_state()
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="安全退出，不操作设备（暂不支持流程模拟）")
    ap.add_argument("--timeout", type=int, default=240)
    ap.add_argument("--scheduler-resume-code", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.dry_run:
        print("🧪 育成开局 dry-run 暂不支持流程模拟，安全退出（未操作设备）", flush=True)
        return 0
    _trc = _trace_mod.Trace(script="train_start") if _trace_mod else None

    t0 = time.time()
    last_key = None
    same = 0
    while time.time() - t0 < args.timeout:
        blocks = ocr()
        if not blocks:
            print("OCR 空，重试", flush=True)
            time.sleep(2)
            continue
        from connection_recovery import child_checkpoint, idle_words, REVIEW_RC
        if idle_words(_nav.text_of(blocks)):
            if not child_checkpoint() or _TP_CONFIRM_CLICKED:
                return REVIEW_RC
            last_key, same = None, 0
            continue
        # 宝石硬闸：任何一步进到宝石/转蛋界面都必须立刻退出（新红线唯一禁止项）
        gem = _nav.gem_screen(blocks)
        if gem:
            how = _nav.escape_gem(blocks)
            print(f"🚫 检测到宝石界面（命中「{gem}」），已退出（{how}）", flush=True)
            continue
        key = classify(blocks) + joined(blocks)[:40]
        # 金标图集：每个「屏」第一次出现时存一张，给以后的模板认屏量 TP/FP 用。
        # 只在第一次存，不拖慢后续循环；失败也不影响主流程。
        _st_name = classify(blocks)   # 文件名只用判屏状态，别把整屏文字塞进去
        if _st_name not in _SHOT_SEEN:
            _SHOT_SEEN.add(_st_name)
            try:
                (_SHOTS_DIR).mkdir(parents=True, exist_ok=True)
                _nav.shot(str(_SHOTS_DIR / f"{time.strftime('%m%d-%H%M%S')}_{_st_name}.png"))
            except Exception:
                pass

        same = same + 1 if key == last_key else 0
        last_key = key
        if same >= 6:
            if child_checkpoint():
                if _TP_CONFIRM_CLICKED:
                    return REVIEW_RC
                last_key, same = None, 0
                continue
            # Generic self-healing may press Back or restart on an unknown
            # spending/result screen. Preserve evidence rather than guessing.
            print("⚠️ 同一画面反复出现，保留现场停止，不执行盲目自愈", flush=True)
            return 3

        global _SEEN_TRAINING
        if classify(blocks) == "training":
            _SEEN_TRAINING = True
        acted, code = step(blocks, args.dry_run, same)
        # 记一步轨迹（判屏结果 + 实际动作 + 当时的 OCR 块），失败时能直接看现场。
        # 必须放在 step() 之后：动作说明要在 step 里点完才有，code 也要等它返回。
        if _trc is not None:
            _trc.step(_st_name, _nav.last_action(), code=code, blocks=blocks, repeat=same)
        if code is not None:
            return code
        if not acted:
            time.sleep(1.5)

    print("⚠️ 超时未到达自主訓練", flush=True)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
