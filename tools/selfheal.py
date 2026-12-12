"""卡死自愈：无人值守时卡住了自己爬回来。

场景：夜里跑育成/竞技场，游戏卡在某个画面不动了 —— 同一屏反复出现、
判成 `unknown`、或者整屏一个字都识别不出来。调度器只知道「这轮失败了」，
不知道该怎么办；这个模块负责按由轻到重的四级把它救回来。

    LEVELS = ["dismiss", "home", "restart_game", "restart_emulator"]

设计原则（和 nav_lib 一致，但更保守）：

  * **只做后退，不做前进**。自愈全程只允许「退出 / 返回 / 关闭 / 重进」，
    任何「確認 / 確定 / 購買 / 抽 / 轉蛋 / 開始」类按钮一律不点 —— 见
    `FORBIDDEN_TAP_WORDS`，所有 tap 都要先过 `_tap_block` / `_tap_at` 的闸。
    这是 2026-11-01 红线的最高优先级：宝石（抽卡资源）一分都不能花。
  * **每一级都有硬超时**，超时就返回 False 交给下一级，绝不卡死在某一级。
  * **每一级都留现场**：动手之前先 `nav_lib.shot()` 存图到 `_debug/heal/`，
    并把当时 OCR 文本前 200 字写进日志。夜里出事只有这些线索。
  * **异常不外抛**：自愈模块自己抛异常是最糟的情况（调用方还得为它写 try），
    所有动作都包在 try 里，失败只记日志 + 返回 False。
  * **判成功看 OCR，不看动作有没有发出去**：点一下不代表点到了，只有事后
    重新 OCR 认出「已知画面」才算真的回来了。

用法：
    import selfheal
    lvl = selfheal.should_heal(repeat, unknown_streak, elapsed)   # 纯函数，好测
    if lvl:
        r = selfheal.escalate(lvl)
        if r["level"] is None:
            ...告警，叫人工...

命令行：
    python tools/selfheal.py --status          # 只读：现在能不能识别、建议从哪级开始
    python tools/selfheal.py --status --from-text "維護公告 確定"   # 离线试判定，不碰设备
    python tools/selfheal.py --level dismiss   # 手动跑一级
    python tools/selfheal.py --escalate        # 从最轻级开始逐级升级

注意：本文件只依赖标准库 + 复用 nav_lib / power / restart_game.py，
**不修改**它们中的任何一个。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:          # 让 `import nav_lib` 在任何入口下都成立
    sys.path.insert(0, str(TOOLS))

import nav_lib as nav                    # noqa: E402  (只读复用，不改它)

PY = sys.executable
HEAL_DIR = ROOT / "_debug" / "heal"      # 现场截图/文字落盘处
NO_WINDOW = 0x08000000
_SUBPROC_KW = {"creationflags": NO_WINDOW} if os.name == "nt" else {}

__all__ = [
    "LEVELS", "TIMEOUTS", "FORBIDDEN_TAP_WORDS", "SAFE_CLOSE_WORDS",
    "heal", "escalate", "should_heal", "status", "classify_screen", "is_home",
    "is_forbidden",
]


# ======================================================================
# 分级与超时
# ======================================================================
LEVELS = ["dismiss", "home", "restart_game", "restart_emulator"]   # 由轻到重

TIMEOUTS = {
    "dismiss": 20.0,            # 关遮罩 / 按返回
    "home": 45.0,               # 点「前往主頁面」等，再不行按返回键多次
    "restart_game": 180.0,      # 杀游戏进程 + restart_game.py 拉起来
    "restart_emulator": 300.0,  # 重启 MuMu + 等 ADB + 拉起游戏
}


# ======================================================================
# 红线：禁止点击的词
# ======================================================================
# 自愈只做「后退」，所以任何带前进/消费语义的按钮都不许点。
# 注意这里比 nav_lib.dismiss 的按钮表更严：nav_lib.dismiss 会点「確定/確認」，
# 那对自愈来说是违规的（红线最高优先级），所以下面自己实现了一份安全版关闭逻辑。
FORBIDDEN_TAP_WORDS = (
    # 前进 / 确认 / 消费
    "確定", "确定", "確認", "确认", "決定", "决定",
    "購買", "购买", "兌換", "兑换", "付費", "付费",
    "抽", "轉蛋", "转蛋",
    # 宝石 = 抽卡资源，一分都不能花（最高优先级）
    "寶石", "宝石", "有償", "有偿", "彩虹結晶", "彩虹结晶",
    # 「開始」也算前进式（開始培育 / 開始遊戲）
    "開始", "开始",
)

# 允许点的「关闭类」文案（全部是后退语义）
SAFE_CLOSE_WORDS = ("繼續", "關閉", "知道了", "取消", "返回", "略過", "OK")

# 模块加载自检：安全词表绝不能和禁止词表相交。
# 这条 assert 是红线的一部分 —— 有人以后往 SAFE_CLOSE_WORDS 里塞「確定」，
# import 阶段就会炸，而不是半夜把宝石点掉。
for _w in SAFE_CLOSE_WORDS:
    assert not any(f in _w for f in FORBIDDEN_TAP_WORDS), \
        f"红线冲突：安全关闭词「{_w}」含禁止词"

# 屏幕底部这一带是「前进式按钮」的地盘：盲点这里的坐标风险最高。
ACTION_ZONE_Y = 1050


def is_forbidden(text: str) -> str:
    """文案里有没有禁止词；有就返回命中的那个词（空串 = 干净）。"""
    t = (text or "").replace(" ", "")
    for w in FORBIDDEN_TAP_WORDS:
        if w in t:
            return w
    return ""


# ======================================================================
# 画面识别（自愈自己的轻量版，不 import train_* 那些正在被改的文件）
# ======================================================================
# 顺序 = 优先级，抄的是 tools/train_start.py / train_settle.py 的判屏顺序。
# 这里只求「认得出这是个已知画面」，不求分得多细 —— 自愈只需要知道
# 「当前是不是一个正常页面」，好判断自己救没救回来。
HOME_BUTTONS = ("前往主頁面", "回到主頁面", "返回")


def is_home(blocks: list[dict]) -> bool:
    """Treat only the TP bar plus the main-hub theater entry as home."""
    t = nav.text_of(blocks)
    if "TP" not in t or "/100" not in t or not any(k in t for k in ("劇場", "剧场")):
        return False
    non_home = ("前往主頁面", "回到主頁面", "自訂配對賽", "隊伍競技場", "競賽活動",
                "友誼賽", "選擇劇本", "選擇培育", "選擇繼承", "編組支援",
                "評價分數", "統計成績", "獲得報酬", "培育履歷", "辛苦了")
    return not any(k in t for k in non_home)


def classify_screen(blocks: list[dict]) -> str | None:
    """认屏；认不出（或整屏没字）返回 None —— 也就是状态机眼里的 `unknown`。"""
    t = nav.text_of(blocks)
    if not t:
        return None

    if ("將消耗" in t or "將花費" in t) and ("確定要繼續嗎" in t or "要繼續嗎" in t):
        return "spend_confirm"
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
    # 结算/结束页必须先于主页判断（它也有「前往主頁面」）
    if "再次培育" in t or "辛苦了" in t or "前往主頁面" in t:
        return "end_page"
    if is_home(blocks):
        return "home"
    if "歡迎來到" in t or "歡迎来到" in t or "DESIGNYOURISLAND" in t.replace(" ", ""):
        return "popup"
    if any(k in t for k in ("NOWLOADING", "遊戲啟動中", "下載中", "載入中",
                            "連接中", "CONNECTING", "正在下載")):
        return "loading"
    if any(k in t for k in ("親密度", "支援Pt", "獲得道具", "累計粉絲數",
                            "培育等級", "評價分數", "因子獲得", "培育履歷",
                            "培育履歴", "賽馬娘詳情")):
        return "reward"
    # 活动界面（全國巡演之类）：只准退出
    if "請選擇巡演" in t or "全國巡演" in t or "確認完畢" in t or "縮短時間" in t:
        return "event_screen"
    return None


# ======================================================================
# 可被测试替换的底层动作（测试全部 monkeypatch 这几个）
# ======================================================================
def _now() -> float:
    """单调时钟。测试里换成虚拟时钟，才能不真等 20/45/180/300 秒。"""
    return time.monotonic()


def _sleep(seconds: float) -> None:
    time.sleep(max(0.0, float(seconds)))


def _ocr_blocks() -> list[dict]:
    return nav.ocr()


def _tap_raw(x, y, wait: float = 1.2) -> None:
    nav.tap(int(x), int(y), wait=wait)


def _back() -> None:
    nav.back()


def _shot(path) -> bool:
    return bool(nav.shot(str(path)))


def _power():
    """延迟 import power：自愈模块不该在 import 阶段就被别人的改动拖死。"""
    import power as _p
    return _p


def _power_quit_game(log) -> bool:
    log("  · power.quit_game()：退出游戏（模拟器保留）")
    return bool(_power().quit_game())


def _power_quit_vm(log) -> bool:
    log("  · power.quit_vm()：关闭模拟器")
    return bool(_power().quit_vm())


def _power_ensure_vm(timeout: float, log) -> bool:
    log(f"  · power.ensure_vm(timeout={timeout:.0f}s)：等模拟器 + ADB 就绪")
    return bool(_power().ensure_vm(timeout))


def _run_restart_game(timeout: float, log) -> int:
    """跑 restart_game.py，返回它的返回码（0 = 已在主页）；超时/异常返回 -1。"""
    script = TOOLS / "restart_game.py"
    if not script.exists():
        log(f"  ⚠️ 找不到 {script}，无法拉起游戏")
        return -1
    budget = int(max(20, min(timeout, 600)))
    log(f"  · 拉起游戏：restart_game.py --timeout {budget}s")
    try:
        cp = subprocess.run(
            [PY, "-u", str(script), "--timeout", str(budget)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=budget + 30, **_SUBPROC_KW,
        )
    except subprocess.TimeoutExpired:
        log(f"  ⏱ restart_game.py 超过 {budget + 30}s 没返回，放弃这一级")
        return -1
    except Exception as exc:
        log(f"  ❌ 拉起游戏失败 {type(exc).__name__}: {exc}")
        return -1
    for line in (cp.stdout or "").strip().splitlines()[-3:]:
        log(f"    │ {line}")
    return int(cp.returncode)


# ======================================================================
# 带闸门的点击
# ======================================================================
def _tap_block(b: dict, why: str, log, wait: float = 1.2) -> bool:
    """点一个有文案的块。文案命中禁止词就跳过（返回 False）。"""
    text = (b.get("text") or "")
    hit = is_forbidden(text)
    if hit:
        log(f"  🚫 拦下：目标「{text}」含禁止词「{hit}」，不点（{why}）")
        return False
    x, y = nav.center(b)
    log(f"  → 点「{text}」({x},{y})  [{why}]")
    _tap_raw(x, y, wait=wait)
    return True


def _tap_at(x: int, y: int, why: str, log, blocks=None, wait: float = 1.2) -> bool:
    """盲点固定坐标前的最后一道闸。

    盲点没有「目标文案」可查，所以改查**当前整屏**：
      * 宝石/付费界面 → 一律拒绝（红线）；
      * 底部动作区（y >= ACTION_ZONE_Y）且画面里有禁止词 → 拒绝，
        因为那一带正是「確定 / 確認 / 購買 / 抽轉蛋」按钮的位置。
    右上角 X 这类关闭位不受第二条限制（X 永远不是确认按钮）。
    """
    if blocks is None:
        blocks = _ocr_blocks()
    gem = nav.gem_screen(blocks)
    if gem:
        log(f"  🚫 拦下盲点 ({x},{y})：当前是宝石/付费界面（命中「{gem}」），自愈不点")
        return False
    if y >= ACTION_ZONE_Y:
        hit = is_forbidden(nav.text_of(blocks))
        if hit:
            log(f"  🚫 拦下盲点 ({x},{y})：底部动作区且画面含禁止词「{hit}」，不点")
            return False
    log(f"  → 点固定位置 ({x},{y})  [{why}]")
    _tap_raw(x, y, wait=wait)
    return True


def _press_back(log) -> None:
    log("  → 按系统返回键")
    try:
        _back()
    except Exception as exc:
        log(f"  ⚠️ 返回键失败 {type(exc).__name__}: {exc}")


def _escape_gem(blocks: list[dict], log) -> str:
    """从宝石/转蛋界面安全退出：只点取消类文案，没有就按返回键。"""
    b = nav.find(blocks, "取消", "返回", "關閉")
    if b and _tap_block(b, "🚫 宝石界面 → 安全退出", log):
        return "取消类按钮"
    _press_back(log)
    return "返回键"


def _dismiss_overlay(blocks: list[dict], level: int, log) -> str:
    """红线安全版 `nav_lib.dismiss`：逐级关遮罩，但绝不点「確定/確認」。

    与 nav_lib.dismiss 的差别只有一条，但很关键：它的按钮表里有「確定/確認」，
    自愈里那两个词是禁止的，所以这里换成 SAFE_CLOSE_WORDS（繼續/關閉/知道了/
    取消/返回/略過/OK）。找不到安全按钮时才退到坐标层。
    """
    b = nav.find(blocks, *SAFE_CLOSE_WORDS)
    if b and _tap_block(b, "关闭遮罩（安全文案）", log):
        return "安全按钮"
    t = nav.text_of(blocks)
    if level <= 1 and ("已獲得以上內容" in t or "登入獎勵" in t or "登久逸勵" in t):
        if _tap_at(360, 1230, "奖励面板 → 关闭", log, blocks):
            return "奖励面板底部"
    if level <= 2:
        if _tap_at(690, 68, "右上角关闭", log, blocks):
            return "右上角X"
    if _tap_at(360, 1230, "底部中央（关闭位）", log, blocks):
        return "底部中央"
    return "无可用动作"


# ======================================================================
# 留现场
# ======================================================================
def _snapshot(level: str, log) -> None:
    """自愈动手前存一张图 + 把 OCR 文本前 200 字写进日志。永不抛异常。"""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    try:
        Path(HEAL_DIR).mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        log(f"  ⚠️ 现场目录建不出来 {HEAL_DIR}：{exc}")
    png = Path(HEAL_DIR) / f"{ts}_{level}.png"

    ok = False
    try:
        ok = bool(_shot(png))
    except Exception as exc:
        log(f"  ⚠️ 截图异常 {type(exc).__name__}: {exc}")

    blocks: list[dict] = []
    try:
        blocks = _ocr_blocks() or []
    except Exception as exc:
        log(f"  ⚠️ 现场 OCR 失败 {type(exc).__name__}: {exc}")
    text = nav.text_of(blocks) if blocks else ""
    state = classify_screen(blocks) or "unknown"

    log(f"  📷 现场：{png.name if ok else '（截图失败）'}｜画面 {state}｜{len(blocks)} 块文字")
    log(f"  📝 OCR 前 200 字：{text[:200] or '（整屏没识别到文字）'}")
    if not ok:
        log("  ⚠️ 截图失败（常驻 OCR 服务可能挂了），现场只剩这段文字")
    try:
        png.with_suffix(".txt").write_text(text, encoding="utf-8")
    except Exception as exc:
        log(f"  ⚠️ 现场 OCR 文字没落成 txt {png.with_suffix('.txt').name}："
            f"{type(exc).__name__}: {exc}")


# ======================================================================
# 四级实现
# ======================================================================
def _level_dismiss(log) -> bool:
    """dismiss：关遮罩 / 按返回。成功 = 关完后能认出一个非 unknown 的画面。

    判「有进展」：必须**和刚进来时不是同一屏**才算成功。否则同一屏反复出现时
    按一下返回键画面纹丝不动，我们会误报成功、把后面的级全跳过。
    """
    deadline = _now() + TIMEOUTS["dismiss"]
    entry_text = None
    acted = 0
    overlay_level = 0
    while _now() < deadline:
        try:
            blocks = _ocr_blocks() or []
        except Exception as exc:
            log(f"  ⚠️ OCR 失败 {type(exc).__name__}: {exc}")
            _sleep(1.0)
            continue
        text = nav.text_of(blocks)
        state = classify_screen(blocks)
        if entry_text is None:
            entry_text = text
        elif state and text != entry_text:
            log(f"  ✅ 画面已变化且可识别：{state}")
            return True

        gem = nav.gem_screen(blocks)
        if gem:
            log(f"  🚫 宝石/付费界面（命中「{gem}」）→ 只做安全退出")
            _escape_gem(blocks, log)
        elif nav.looks_like_overlay(blocks):
            did = _dismiss_overlay(blocks, overlay_level, log)
            log(f"  · 第{acted + 1}次：遮罩（{did}），重看画面")
            overlay_level += 1
        else:
            log(f"  · 第{acted + 1}次：画面 {state or 'unknown'}"
                f"（{len(blocks)} 块），没有遮罩 → 按一次返回键")
            _press_back(log)
        acted += 1
        _sleep(1.5)

    log(f"  ⏱ dismiss 超时（{TIMEOUTS['dismiss']:.0f}s，做了 {acted} 次动作）")
    return False


def _level_home(log) -> bool:
    """home：依次点「前往主頁面/回到主頁面/返回」，再不行按返回键多次。"""
    deadline = _now() + TIMEOUTS["home"]
    backs = 0
    rounds = 0
    while _now() < deadline:
        rounds += 1
        try:
            blocks = _ocr_blocks() or []
        except Exception as exc:
            log(f"  ⚠️ OCR 失败 {type(exc).__name__}: {exc}")
            _sleep(1.0)
            continue
        if is_home(blocks):
            log("  ✅ 已在主頁面")
            return True

        state = classify_screen(blocks) or "unknown"
        gem = nav.gem_screen(blocks)
        if gem:
            log(f"  🚫 宝石/付费界面（命中「{gem}」）→ 只做安全退出")
            _escape_gem(blocks, log)
            _sleep(1.2)
            continue
        if nav.looks_like_overlay(blocks):
            did = _dismiss_overlay(blocks, 0, log)
            log(f"  · 第{rounds}次：先关遮罩（{did}）")
            _sleep(1.2)
            continue

        # 依次尝试三个「回家」文案（顺序固定，别用 find 一次挑最优——那样不可预测）
        tapped = False
        for word in HOME_BUTTONS:
            b = nav.find(blocks, word)
            if b and _tap_block(b, f"回主页 · 点「{word}」", log, wait=1.5):
                tapped = True
                break
        if tapped:
            _sleep(1.5)
            continue

        if backs < 6:
            backs += 1
            log(f"  · 第{rounds}次：没有回家按钮（当前 {state}），按返回键第 {backs} 次")
            _press_back(log)
            _sleep(1.5)
            continue

        log("  · 返回键已按够 6 次，等画面自己变（不盲点）")
        _sleep(2.0)

    log(f"  ⏱ home 超时（{TIMEOUTS['home']:.0f}s，{rounds} 轮）")
    return False


def _level_restart_game(log) -> bool:
    """restart_game：杀进程 → restart_game.py 拉起 → 等回主页。成功 = 返回码 0。"""
    t0 = _now()
    budget = TIMEOUTS["restart_game"]
    try:
        _power_quit_game(log)
    except Exception as exc:
        log(f"  ⚠️ 退出游戏失败 {type(exc).__name__}: {exc}（继续尝试拉起）")

    left = budget - (_now() - t0)
    if left <= 15:
        log(f"  ⏱ 只剩 {left:.0f}s，不够拉起游戏，放弃这一级")
        return False
    rc = _run_restart_game(timeout=left, log=log)
    if rc == 0:
        log("  ✅ restart_game.py 返回 0（已到主页）")
        return True
    log(f"  ❌ restart_game.py 返回码 {rc}（0=主页，2=超时，3=拉不起来）")
    return False


def _level_restart_emulator(log) -> bool:
    """restart_emulator：重启 MuMu → 等 ADB → 拉起游戏。成功 = 能 OCR 出画面。"""
    t0 = _now()
    budget = TIMEOUTS["restart_emulator"]

    try:
        _power_quit_vm(log)
    except Exception as exc:
        log(f"  ⚠️ 关闭模拟器失败 {type(exc).__name__}: {exc}（继续尝试启动）")

    left = budget - (_now() - t0)
    vm_budget = max(30.0, min(left * 0.6, 200.0))
    try:
        vm_ok = _power_ensure_vm(vm_budget, log)
    except Exception as exc:
        log(f"  ⚠️ 启动模拟器异常 {type(exc).__name__}: {exc}")
        vm_ok = False
    if not vm_ok:
        log("  ❌ 模拟器/ADB 没起来，这一级失败")

    left = budget - (_now() - t0)
    if vm_ok and left > 20:
        rc = _run_restart_game(timeout=left, log=log)
        log(f"  · restart_game.py 返回码 {rc}")
    else:
        log("  · 跳过拉起游戏（模拟器没起来 / 时间不够）")

    # 成功判据（按需求）：能 OCR 出画面
    try:
        blocks = _ocr_blocks() or []
    except Exception as exc:
        log(f"  ⚠️ 收尾 OCR 失败 {type(exc).__name__}: {exc}")
        return False
    text = nav.text_of(blocks)
    if text:
        log(f"  ✅ 能 OCR 出画面（{len(blocks)} 块 / {len(text)} 字，"
            f"画面 {classify_screen(blocks) or 'unknown'}）")
        return True
    log("  ❌ OCR 仍然一片空白（黑屏 / ADB 没通）")
    return False


_HANDLERS = {
    "dismiss": _level_dismiss,
    "home": _level_home,
    "restart_game": _level_restart_game,
    "restart_emulator": _level_restart_emulator,
}


# ======================================================================
# 对外 API
# ======================================================================
def _default_log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] [selfheal] {msg}", flush=True)


def _mk_log(log):
    return log if callable(log) else _default_log


def heal(level: str, *, log=None) -> bool:
    """执行某一级自救，返回是否成功（成功 = 事后能识别出一个已知画面）。

    永不抛异常；未知级别返回 False。
    """
    log = _mk_log(log)
    if level not in LEVELS:
        log(f"❌ 未知级别「{level}」，可用：{' / '.join(LEVELS)}")
        return False

    t0 = _now()
    log(f"▶ 自愈 [{level}] 开始（超时 {TIMEOUTS[level]:.0f}s）")
    _snapshot(level, log)

    ok = False
    try:
        ok = bool(_HANDLERS[level](log))
    except Exception as exc:                       # 自愈自己绝不能把调用方带崩
        log(f"❌ [{level}] 异常 {type(exc).__name__}: {exc}")
        ok = False
    dt = _now() - t0
    log(f"{'✅' if ok else '❌'} 自愈 [{level}] {'成功' if ok else '失败'}，用时 {dt:.1f}s")
    return ok


def escalate(start_level: str | None = None, *, log=None) -> dict:
    """从 start_level（默认最轻）开始逐级尝试，成功就停。

    返回 {"level": 实际成功的那一级 或 None, "tried": [...], "elapsed": 秒}
    """
    log = _mk_log(log)
    if start_level is None:
        start = 0
    elif start_level in LEVELS:
        start = LEVELS.index(start_level)
    else:
        log(f"⚠️ 未知级别「{start_level}」，改从最轻级开始")
        start = 0

    t0 = _now()
    tried: list[str] = []
    log(f"▶ 逐级自愈开始：{' → '.join(LEVELS[start:])}")
    for lvl in LEVELS[start:]:
        tried.append(lvl)
        if heal(lvl, log=log):
            dt = _now() - t0
            log(f"✅ 自愈成功：{lvl}（试了 {len(tried)} 级，共 {dt:.1f}s）")
            return {"level": lvl, "tried": tried, "elapsed": round(dt, 1)}
        log(f"↘️ {lvl} 未成功，升级到下一级")

    dt = _now() - t0
    log(f"❌ 自愈全部失败（试了 {len(tried)} 级，共 {dt:.1f}s）→ 需要人工介入")
    return {"level": None, "tried": tried, "elapsed": round(dt, 1)}


# 判定阈值（集中放这里，方便调；测试直接引用这些常量）
THRESHOLDS = {
    #                repeat  unknown_streak  elapsed_s
    "dismiss":          (4,      2,            None),
    "home":             (8,      5,            900),    # 15 分钟
    "restart_game":     (15,     10,           1800),   # 30 分钟
    "restart_emulator": (25,     15,           3600),   # 60 分钟
}


def _num(v) -> float:
    """把入参洗成 >= 0 的 float；垃圾输入当 0（这个函数不能因为脏数据抛异常）。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    if f != f or f in (float("inf"), float("-inf")):   # NaN / inf
        return 0.0
    return max(0.0, f)


def should_heal(repeat: int, unknown_streak: int, elapsed_s: float) -> str | None:
    """纯函数：判断该不该自愈、从哪一级开始。不碰设备，方便单测。

    三个信号取「最严重的那个」：
      repeat         同一屏连续出现的次数（画面没变化 = 点了没生效）
      unknown_streak 连续判成 unknown 的次数（认不出 = 遮罩/黑屏/新页面）
      elapsed_s      当前任务已耗时（兜底：再卡也不能一直卡）

    返回 LEVELS 里的某一级（作为 escalate 的起点），或 None（还不用自愈）。
    """
    r, u, e = _num(repeat), _num(unknown_streak), _num(elapsed_s)

    t_re, t_em = THRESHOLDS["restart_emulator"][0], THRESHOLDS["restart_emulator"][1]
    t_rg = THRESHOLDS["restart_game"]
    t_hm = THRESHOLDS["home"]
    t_ds = THRESHOLDS["dismiss"]

    if e >= THRESHOLDS["restart_emulator"][2] or r >= t_re or u >= t_em:
        return "restart_emulator"
    if e >= t_rg[2] or r >= t_rg[0] or u >= t_rg[1]:
        return "restart_game"
    if e >= t_hm[2] or r >= t_hm[0] or u >= t_hm[1]:
        return "home"
    if r >= t_ds[0] or u >= t_ds[1]:
        return "dismiss"
    return None


def status(*, log=None, blocks: list[dict] | None = None) -> dict:
    """只读体检：当前能不能识别、在什么画面、建议从哪级开始。不动设备（不点）。"""
    log = _mk_log(log)
    if blocks is None:
        try:
            blocks = _ocr_blocks() or []
        except Exception as exc:
            log(f"⚠️ OCR 失败 {type(exc).__name__}: {exc}")
            blocks = []
    text = nav.text_of(blocks)
    state = classify_screen(blocks)
    gem = nav.gem_screen(blocks)
    overlay = nav.looks_like_overlay(blocks)
    home = is_home(blocks)

    if gem:
        suggest, why = "dismiss", f"宝石/付费界面（命中「{gem}」）→ 先安全退出"
    elif state and not overlay:
        suggest, why = None, f"已识别「{state}」，无需自愈"
    elif overlay:
        suggest, why = "dismiss", "有公告/维护类遮罩 → 先关遮罩"
    elif not text:
        suggest, why = "home", "整屏没识别到文字（黑屏/过场）→ 回主页"
    else:
        suggest, why = "dismiss", f"画面未识别（{len(text)} 字）→ 先试关遮罩"

    info = {
        "ok": bool(state) and not overlay and not gem,
        "state": state or "unknown",
        "home": home,
        "overlay": overlay,
        "gem": gem,
        "blocks": len(blocks),
        "text_len": len(text),
        "suggest": suggest,
        "why": why,
        "head": text[:120],
    }
    log(f"识别：{'✅ ' + state if state else '❌ unknown'}"
        f"｜遮罩 {'有' if overlay else '无'}｜宝石界面 {gem or '无'}"
        f"｜主页 {'是' if home else '否'}")
    log(f"文字 {len(text)} 字 / {len(blocks)} 块：{text[:80] or '（空）'}")
    log(f"建议：{suggest or '无需自愈'}（{why}）")
    return info


# ======================================================================
# 命令行
# ======================================================================
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="selfheal", description="卡死自愈：按由轻到重四级把游戏救回来（只后退不前进）")
    ap.add_argument("--status", action="store_true",
                    help="只读：现在能不能识别、在什么画面、建议从哪级开始（不点屏幕）")
    ap.add_argument("--from-text", default=None,
                    help="离线：用给定文字代替 OCR 做判定（完全不碰设备，用于排查/单测）")
    ap.add_argument("--level", default=None, choices=LEVELS, help="只执行某一级")
    ap.add_argument("--escalate", action="store_true", help="逐级自愈直到成功")
    ap.add_argument("--start", default=None, choices=LEVELS, help="逐级自愈的起始级别")
    args = ap.parse_args(argv)

    if args.from_text is not None:
        blocks = [{"text": args.from_text, "score": 1.0, "box": [0, 0, 1, 1]}]
        status(blocks=blocks)
        return 0

    if args.level:
        return 0 if heal(args.level) else 1
    if args.escalate:
        return 0 if escalate(args.start)["level"] else 1

    # 默认 = --status
    return 0 if status()["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
