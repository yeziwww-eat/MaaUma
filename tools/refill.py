"""TP / RP 补充导航：资源不够时进游戏把点数补上来（判屏状态机，只做「补充」这一件事）。

为什么是状态机而不是一条点击链
------------------------------
补充流程的屏数不多，但每屏都可能夹着活动弹窗、确认框、道具不足提示；一条顺序链中途
一次点击没生效就整条废掉，而且**废掉时人不知道停在哪一屏**。这里沿用 train_start.py
的写法：每轮整屏 OCR → 判断当前是哪一屏 → 决定这一轮的动作。任何一屏都能接上，
认不出来就等着，连续认不出就失败退出（上一版盲点花了 15 TP，就是这个毛病）。

三条红线（写死在代码里，不靠调用方自觉）
----------------------------------------
1. **宝石默认绝对禁止**：`--mode gem` 必须显式带 `--allow-gem`，否则**不进游戏、
   不读屏**，直接退出码 2。这是调度器之外的第二道闸（调度器里那道是 refill_allow_gem）。
2. **只补充，不抽卡**：`FORBIDDEN_TAP_WORDS`（轉蛋/抽/購買/兌換…）是常量，
   *每一次*带文字的点击前都断言目标文案不含这些词；屏幕上出现转蛋确认类文案
   （`GACHA_DANGER_WORDS`）就地退出码 2。
3. **不谎报成功**：补完必须重新 OCR 读一次数值，`after - before >= points` 才算成功；
   对不上就退出码 1，并在最后一行的 RESULT 里写清楚差了几个点。

用法（命令行契约固定，调度器 tools/webui/scheduler.py 就是这么调的）
------------------------------------------------------------------
    python tools/refill.py --kind tp --points 3 --mode item
    python tools/refill.py --kind rp --points 1 --mode gem --allow-gem
    python tools/refill.py --kind tp --points 3 --mode item --dry-run   # 只判屏，一下都不点

退出码：0 成功 / 1 失败（认不到界面、点了没反应、校验不过）/ 2 参数或红线拒绝

结构化结果（最后一行，给调度器和人看）：
    RESULT ok=True kind=tp before=8 after=11 spent_items=3 spent_gem=0

只读外部依赖
------------
只 import tools/nav_lib.py 的 OCR / 点击 / 文本工具，**不改它**；也不 import nav/ 里的
模板识别（那套目前只覆盖 home/history/gacha 三屏，没有补充面板的模板）。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
import unicodedata
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
_TMP_SHOT = REPO_ROOT / "_debug" / "_refill_ident.png"
_TOOLS = REPO_ROOT / "tools"
if str(_TOOLS) not in sys.path:                 # 允许 `python -m` / 直接 import 两种调法
    sys.path.insert(0, str(_TOOLS))

import nav_lib as _nav                          # noqa: E402  只读依赖，不修改

# ================================================================ 红线常量
# 绝不允许点的按钮文案。点击前对「目标文案」逐个断言（见 Refiller.assert_safe）。
# 注意：这里放的是**按钮级**的词，不放「轉蛋」以外的泛词；「轉蛋」两个字在首页底部
# 是页签（每个页面都有），只能用在「目标文案」判定上，不能用在整屏判定上。
FORBIDDEN_TAP_WORDS = (
    "轉蛋", "转蛋", "抽", "購買", "购买", "購入", "购入", "兌換", "兑换",
    "抽卡", "十連", "十连", "單抽", "单抽", "轉蛋券", "转蛋券",
)

# 宝石类资源：默认绝对禁止；只有 --allow-gem（且 --mode gem）才放行。
# 只用于「目标文案」判定 —— 补充面板在道具模式下也会把宝石选项列出来，那是正常的。
GEM_WORDS = ("寶石", "宝石", "有償", "有偿", "彩虹結晶", "彩虹结晶")

# 「走错片场」的整屏特征：转蛋/购买页独有，任何模式下一律立刻退出码 2。
# 刻意不收「轉蛋」二字：首页底部导航就有它，收进来会让每一屏都被判成危险页。
GACHA_DANGER_WORDS = (
    "轉蛋確認", "转蛋确认", "抽轉蛋", "抽转蛋", "抽1次", "抽10次", "抽一次", "抽十次",
    "十連", "十连", "單抽", "单抽", "轉蛋券", "转蛋券",
    "購買寶石", "购买宝石", "兌換寶石", "兑换宝石", "購買有償", "购买有偿",
)

# ================================================================ 判屏关键词
# 补充面板的标题/说明（繁中服 + 简中 OCR 误识的兜底）
REFILL_WORDS = ("補充", "补充", "回復", "回复", "恢復", "恢复", "補滿", "补满")
# 道具路径的文案
ITEM_WORDS = ("使用道具", "道具使用", "回復道具", "回复道具", "恢復道具", "恢复道具",
              "道具回復", "道具回复", "道具恢復", "道具恢复", "回復藥", "回复药",
              "恢復藥", "恢复药", "物品", "持有", "數量", "数量")
# 道具不足 / 已满 / 买不了
INSUFFICIENT_WORDS = (
    "道具不足", "數量不足", "数量不足", "持有不足", "持有數不足", "数量不夠",
    "數量不夠", "沒有可用的", "没有可用的", "已用完", "已經用完", "已经用完",
    "無法使用", "无法使用", "寶石不足", "宝石不足",
)
AT_MAX_WORDS = ("已達上限", "已达上限", "已達最大值", "已达最大值",
                "無法再補充", "无法再补充")
# 最终确认框的句子（比按钮词更长、更不容易误命中）
CONFIRM_WORDS = ("確定要", "确认要", "要使用", "將使用", "将使用", "將消耗", "将消耗",
                 "最終確認", "最终确认", "確認使用", "确认使用", "使用確認", "使用确认",
                 "要消耗", "真的要用")
# 主页特征
HOME_WORDS = ("主頁面", "主页面", "選單", "选单", "MY PAGE")

# 每个资源的最大值与标签。分母对不上就**不认**（宁可报认不出来，也不猜）。
MAX_BY_KIND = {
    "tp": int(os.environ.get("REFILL_TP_MAX") or 100),
    "rp": int(os.environ.get("REFILL_RP_MAX") or 5),
}
LABELS = {
    "tp": ("TP", "訓練點數", "训练点数"),
    "rp": ("RP",),
}

# ================================================================ 数值解析
_SLASH = re.compile(r"(?<!\d)(\d{1,3})\s*[/∕⁄]\s*(\d{1,3})(?!\d)")
# 「标签式」写法：数字必须**紧跟**在资源标签后面（`TP 8`、`TP8`、`TP：8`）。
# 不能用「文本里有 TP 就随便抓一个数字」—— 确认框里的「將使用1個TP回復藥」会被抓成 1 点，
# 这是本次自测（用例③）真实抓到的 bug：数值从 8 变成 1，后续判断全乱。
_LABEL_NUM = {
    "tp": re.compile(r"(?:TP|訓練點數|训练点数)[:：]?(\d{1,3})(?!\d)"),
    "rp": re.compile(r"RP[:：]?(\d{1,3})(?!\d)"),
}
# OCR 常见的字符混淆：数字位上的 O/o/〇 当成 0，l/I/| 当成 1
_CONFUSE = (("|", "1"), ("l", "1"), ("I", "1"), ("O", "0"), ("o", "0"),
            ("〇", "0"), ("D", "0"))


def _norm(text: str) -> str:
    """归一化 OCR 文本：全角转半角、去空格、修数字误识。

    NFKC 会把 ８→8、／→/、　→空格；之后再删空格，OCR 把 "8 / 100" 切成三段也能拼回去。
    「8|100」里的竖线是**斜杠被认错**（不是数字 1），夹在数字中间时先按斜杠修。
    """
    s = unicodedata.normalize("NFKC", str(text))
    s = s.replace(" ", "").replace("\u3000", "").replace("\u00a0", "")
    s = re.sub(r"(?<=\d)[|｜](?=\d)", "/", s)      # 数字中间的竖线 = 被认错的斜杠
    for a, b in _CONFUSE:
        s = s.replace(a, b)
    return s


def _score_from_text(text: str, kind: str) -> tuple[int, int | None] | None:
    """从一段文本里抠出 (当前值, 分母)；抠不出返回 None。

    支持 `8/100`、`8 / 100`、`８/１００`、`8|100`、`8/1OO`、`TP8/100`、`TP：8/100`。
    没有分母时**只认**带本资源标签的写法（`TP 8`），并且标记为「低置信」由调用方降级处理。
    """
    s = _norm(text)
    m = _SLASH.search(s)
    if m:
        cur, mx = int(m.group(1)), int(m.group(2))
        if 0 <= cur <= 999 and 0 < mx <= 999:
            return cur, mx
        return None
    up = s.upper()
    m2 = _LABEL_NUM[kind].search(up)
    if m2:
        return int(m2.group(1)), None
    return None


def _line_texts(blocks: list[dict]):
    """产出 (文本, 代表块)：先给单块原文，再给「同一行相邻两块拼起来」。

    后者是因为 OCR 经常把 `8/100` 切成 `8/` + `100` 两块（字号大、字距宽时尤其明显）。
    """
    for b in blocks:
        yield b["text"], b
    ordered = sorted(blocks, key=lambda b: (b["box"][1], b["box"][0]))
    for i, b in enumerate(ordered):
        x, y, w, h = b["box"]
        for nb in ordered[i + 1: i + 4]:
            nx, ny, nw, nh = nb["box"]
            if abs(ny - y) <= 14 and -8 <= (nx - (x + w)) <= 60:
                yield b["text"] + nb["text"], b


# 顶部资源栏的小块区域（真机实测能稳定读到数值；整屏 OCR 读不到）
# 关掉它 = 完全不碰设备，只认传进来的 blocks（打桩测试必须关）
USE_ROI_FALLBACK = True
ROI_BY_KIND = {"tp": (150, 20, 210, 52), "rp": (420, 20, 210, 52)}
# 倒计时（「還剩0:00:00」）会和数字粘在一起，先剥掉再解析
_TIMER_RE = re.compile(r"\d+(?:[:：]\d+){1,2}")


def _roi_blocks(kind: str) -> list[dict]:
    """只读顶部资源栏那一小块，并把倒计时去掉。失败返回空列表。"""
    roi = ROI_BY_KIND.get(kind)
    if not roi:
        return []
    try:
        blocks = _nav.ocr(roi="%d,%d,%d,%d" % roi)
    except Exception:
        return []
    out = []
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        nb = dict(b)
        nb["text"] = _TIMER_RE.sub("", str(b.get("text") or ""))
        out.append(nb)
    return out


def parse_score(blocks: list[dict], kind: str,
                _allow_roi: bool = True) -> tuple[int | None, dict | None]:
    """解析当前点数，返回 (值, 该值所在的文本块)。解析不出来返回 (None, None)。

    置信分层（越小越可信），同层里取**最靠上**的块 —— 主页/面板的资源条都在顶部：
      0 带本资源标签 + 分母等于上限（`TP 8/100`）
      1 分母等于上限（`8/100`）
      2 无分母但带本资源标签（`TP 8`）
    分母对不上一律**丢弃**（日期 `10/31`、粉丝数 `1/3` 这类都不该被当成点数）。
    """
    want = MAX_BY_KIND[kind]
    best: tuple[tuple, int, dict] | None = None
    for text, blk in _line_texts(blocks):
        got = _score_from_text(text, kind)
        if not got:
            continue
        val, mx = got
        up = _norm(text).upper()
        has_label = any(lab in up for lab in LABELS[kind])
        if mx is not None:
            if mx != want:                 # 分母不是本资源的上限 → 不认
                continue
            tier = 0 if has_label else 1
        else:
            if not has_label:              # 没分母又没标签 → 不猜
                continue
            tier = 2
        if val > want:                     # 超过上限的数不可能是当前点数
            continue
        key = (tier, blk["box"][1], -float(blk.get("score") or 0.0))
        if best is None or key < best[0]:
            best = (key, val, blk)
    if best is None and _allow_roi and USE_ROI_FALLBACK:
        # 兜底：整屏 OCR 经常把顶部资源栏的小字号数字读丢（真机实测：
        # 整屏只回「CHECK!TEAMRANK编組強化…」，一个字都没有 "86/100"）。
        # 但把那一小块框出来单独 OCR 就能稳定读到 —— 引擎启动校准用的就是这条路。
        # 只在解析失败时才多这一次 OCR，正常路径不增加开销。
        cleaned = _roi_blocks(kind)
        if cleaned:
            return parse_score(cleaned, kind, _allow_roi=False)
        return None, None
    if best is None:
        return None, None
    return best[1], best[2]


def parse_gem_cost(text: str) -> int:
    """从确认框文案里抠「这一次要花多少宝石」。抠不出返回 0（调用方会标注未知）。"""
    s = _norm(text)
    m = re.search(r"(\d{1,5})\s*[個个颗顆]?\s*寶石|寶石\s*[x×*]?\s*(\d{1,5})", s)
    if not m:
        return 0
    return int(m.group(1) or m.group(2) or 0)


# ================================================================ 红线拒绝
class RedLineError(RuntimeError):
    """命中红线：必须整体退出码 2，且不能再有任何点击。"""


# ================================================================ 设备薄封装（测试替换点）
def ocr() -> list[dict]:
    """整屏 OCR。打桩测试替换这一个函数即可。"""
    return _nav.ocr()


def tap(x: int, y: int, wait: float = 1.2) -> None:
    """点一下屏幕。打桩测试替换这一个函数即可。"""
    _nav.tap(x, y, wait=wait)


def press_back() -> None:
    """系统返回键。打桩测试替换这一个函数即可。"""
    _nav.back()


# ================================================================ 状态机
UNKNOWN_LIMIT = 8          # 连续认不出多少轮就失败退出（绝不瞎点）
STALL_LIMIT = 6            # 同一屏 + 数值/消耗都不动，多少轮算「点了没反应」
MAX_ROUNDS = 300
HOME_MENU_FALLBACK = 3     # （已废弃）原「選單」兜底，见 act() 里的说明
# 主页资源条右边的「+」按钮坐标（720×1280 实测，_debug/topbar_grid.png 核对）
PLUS_XY = {"tp": (370, 59), "rp": (577, 59)}


class Refiller:
    """一次补充任务 = 一个实例。所有判断都基于当场 OCR，不缓存上一轮结论。"""

    def __init__(self, kind: str, points: int, mode: str, allow_gem: bool,
                 dry_run: bool = False, timeout: float = 240.0,
                 dump_blocks: bool = False):
        self.kind = kind
        self.points = points
        self.mode = mode
        self.allow_gem = bool(allow_gem)
        self.dry_run = bool(dry_run)
        self.timeout = float(timeout)
        self.dump_blocks = bool(dump_blocks)

        self.before: int | None = None
        self.cur: int | None = None
        self.consumed = 0                 # 已确认的消耗次数（点了多少次「使用/確定」）
        self.spent_items = 0
        self.spent_gem = 0
        self.gem_unit_unknown = False
        self.home_taps = 0
        self._last_blocks: list[dict] = []
        self._state = "unknown"

    # ------------------------------------------------------------ 小工具
    def say(self, msg: str) -> None:
        print(msg, flush=True)

    def label(self) -> str:
        return self.kind.upper()

    def target(self) -> int | None:
        return None if self.before is None else self.before + self.points

    def fmt_score(self) -> str:
        if self.cur is None:
            return "未知"
        return f"{self.cur}/{MAX_BY_KIND[self.kind]}"

    def glance(self, text: str, n: int = 26) -> str:
        t = (text or "").replace("\n", "")
        return t if len(t) <= n else t[:n] + "…"

    def reached(self) -> bool:
        return self.cur is not None and self.target() is not None and self.cur >= self.target()

    # ------------------------------------------------------------ 红线断言
    def assert_safe(self, text: str) -> None:
        """带文字的点击前必过：目标文案不许是抽卡/购买/兑换，道具模式不许碰宝石。"""
        t = (text or "").replace(" ", "")
        for w in FORBIDDEN_TAP_WORDS:
            if w in t:
                raise RedLineError(f"目标按钮文案「{t}」命中禁点词「{w}」（只做补充，不抽卡不购买）")
        if self.mode != "gem":
            for w in GEM_WORDS:
                if w in t:
                    raise RedLineError(
                        f"道具模式下目标按钮文案「{t}」含宝石词「{w}」（宝石默认绝对禁止）")

    def gem_danger(self, blocks: list[dict], state: str) -> str:
        """整屏红线判定，返回命中的原因（空串=没事）。"""
        t = _nav.text_of(blocks)
        for w in GACHA_DANGER_WORDS:
            if w in t:
                return f"转蛋/购买类页面（命中「{w}」）"
        gem = _nav.gem_screen(blocks)
        if not gem:
            return ""
        if not self.allow_gem:
            return f"宝石界面（命中「{gem}」）但没带 --allow-gem"
        if state == "use_item" and self.mode != "gem":
            return f"道具模式却到了宝石确认屏（命中「{gem}」）"
        # 开了 --allow-gem 也只允许「补充」用途：屏幕上必须能看出是在补 TP/RP
        if not (any(w in t for w in REFILL_WORDS)
                or any(w in t for w in ("使用道具", "補充TP", "補充RP", "回復TP", "回復RP"))
                or self.label() in t.upper()
                or any(w in t for w in ("點數", "点数"))):
            return f"宝石界面（命中「{gem}」）但看不出是补充用途"
        return ""

    # ------------------------------------------------------------ 判屏
    # ---------------------------------------------------------------- 识图判屏
    # 规矩（用户 2026-11-01 明确定下）：**屏身份用模板 + ROI 认**，OCR 只用来读数字
    # 和做红线断言。这里把 identify() 的结果映射成状态机的状态名；
    # 认不出（unknown）才退回下面的 OCR 规则，保证不会因为缺模板就罢工。
    SID_TO_STATE = {
        "refill_panel": "refill_panel",
        "refill_confirm": "use_confirm",
        "gacha": "gem_danger",
        "home": "home",
    }
    _ident_warned = False

    def identify_screen(self) -> str | None:
        """截一帧跑模板认屏。返回状态名；认不出/关闭/异常返回 None。"""
        if os.environ.get("NAV_USE_TEMPLATES", "1") == "0":
            return None
        try:
            from nav.identify import identify
        except Exception as exc:
            if not self._ident_warned:
                self._ident_warned = True
                self.say(f"  ⚠️ 识图模块不可用（{type(exc).__name__}），本次只用 OCR 判屏")
            return None
        try:
            tmp = _TMP_SHOT
            tmp.parent.mkdir(parents=True, exist_ok=True)
            if not _nav.shot(str(tmp)):
                return None
            r = identify(str(tmp))
        except Exception as exc:
            if not self._ident_warned:
                self._ident_warned = True
                self.say(f"  ⚠️ 识图失败（{type(exc).__name__}: {exc}），本次只用 OCR 判屏")
            return None
        sid = str(r.get("sid") or "unknown")
        score = float(r.get("score") or 0.0)
        state = self.SID_TO_STATE.get(sid)
        if state:
            self.say(f"  [sid] {sid} {score:.2f} → {state}")
            return state
        if sid != "unknown":
            self.say(f"  [sid] {sid} {score:.2f}（本流程不关心这一屏）")
        return None

    def classify(self, blocks: list[dict]) -> str:
        """当前是哪一屏。返回 home / refill_panel / use_item / use_gem / confirm /
        insufficient / at_max / unknown。顺序=优先级，具体页面必须优先于弹窗兜底。"""
        by_sid = self.identify_screen()
        if by_sid:
            return by_sid

        t = _nav.text_of(blocks)
        tu = t.upper()

        if any(w in t for w in AT_MAX_WORDS):
            return "at_max"
        if any(w in t for w in INSUFFICIENT_WORDS):
            return "insufficient"
        if any(w in t for w in CONFIRM_WORDS):
            return "confirm"

        panel_hint = any(w in t for w in REFILL_WORDS)
        item_hint = any(w in t for w in ITEM_WORDS)
        gem_hint = any(w in t for w in GEM_WORDS)
        has_use = bool(_nav.find(blocks, "使用", "選用", "选用"))
        # 道具列表的独有特征：一排道具 + 「數量/持有/×N」这类计数
        has_count = bool(_nav.find(blocks, "數量", "数量", "持有", "×", "x1", "x2", "個", "个"))
        if item_hint and has_use and has_count:
            return "use_item"
        if gem_hint and has_use and not item_hint:
            return "use_gem"
        if panel_hint:
            return "refill_panel"
        if any(w in t for w in HOME_WORDS):
            return "home"
        # 主页兜底：右上角「選單」按钮（实测 ROI 在 [590,8,130,110]、坐标约 (654,67)）
        b = _nav.find(blocks, "選單", "选单")
        if b and b["box"][1] < 160:
            return "home"
        if any(w in tu for w in ("TEAMRANK", "TEAM RANK")):
            return "home"
        return "unknown"

    # ------------------------------------------------------------ 点击（唯一出口）
    def _do_tap(self, x: int, y: int, why: str, wait: float = 1.2) -> None:
        if self.dry_run:
            self.say(f"  🧪 打算点 ({int(x)},{int(y)})｜{why}（试运行：真的不点）")
            return
        self.say(f"  → 点 ({int(x)},{int(y)})｜{why}")
        tap(int(x), int(y), wait=wait)

    def tap_box(self, b: dict, why: str, wait: float = 1.2) -> None:
        """点某个文字块的中心。**带文字就必须先过红线断言。**"""
        self.assert_safe(b.get("text") or "")
        x, y = _nav.center(b)
        txt = (b.get("text") or "").replace(" ", "")
        if self.dry_run:
            self.say(f"  🧪 打算点「{txt}」的中心 ({x},{y})｜{why}（试运行：真的不点）")
            return
        self.say(f"  → 看到「{txt}」→ 点中心 ({x},{y})｜{why}")
        tap(x, y, wait=wait)

    def tap_at(self, x: int, y: int, why: str, wait: float = 1.2) -> None:
        """点固定坐标。固定坐标没有文案可断言，所以只用于「已知安全」的入口。"""
        self._do_tap(x, y, why, wait=wait)

    # ------------------------------------------------------------ 按钮挑选
    def _buttons(self, blocks: list[dict], words, *, bottom: bool = True,
                 avoid=(), maxlen: int = 10) -> list[dict]:
        """筛「像按钮」的文本块：文案命中 + 不是取消/返回 + 不能是整句话。

        maxlen 这一条是防呆：确认框里那句「將使用 1 個 TP回復藥」也含「使用」，
        不卡长度就可能把整句当按钮点（点正文不会有任何反应，然后卡死）。
        """
        out = []
        for b in blocks:
            t = (b.get("text") or "").replace(" ", "")
            if not any(w in t for w in words):
                continue
            if any(w in t for w in ("取消", "返回", "關閉", "关闭", "離開", "离开")):
                continue
            if any(w in t for w in avoid):
                continue
            if len(t) > maxlen:
                continue
            if bottom and b["box"][1] < 900:      # 只认屏幕下半区的按钮
                continue
            out.append(b)
        out.sort(key=lambda b: (-b["box"][1], -float(b.get("score") or 0.0)))
        return out

    def pick(self, blocks: list[dict], words, *, avoid=(), bottom: bool = True,
             maxlen: int = 10) -> dict | None:
        """挑一个「文案命中 + 不含禁点词」的按钮；一个都没有就返回 None（绝不猜）。"""
        for b in self._buttons(blocks, words, bottom=bottom, avoid=avoid, maxlen=maxlen):
            t = (b.get("text") or "").replace(" ", "")
            try:
                self.assert_safe(t)
            except RedLineError as exc:
                self.say(f"  ⛔ 跳过「{t}」：{exc}")
                continue
            return b
        return None

    def pick_row_action(self, blocks: list[dict], action_words=("使用", "使用道具"),
                        forbid=None, band: int = 45) -> dict | None:
        """在道具列表/补充面板里挑按钮，并**确认同一行里没有宝石词**。

        真实面板（繁中，2026-11-01 用 RP 的「+」实测）：
            寶石            持有數 13,643   回復量 1   [使用]
            胡蘿蔔果凍（小）  持有數 90       回復量 1   [使用]
        两个按钮文案一模一样 —— 只按文案挑，等于掷硬币，一半概率花宝石。
        所以这里按"行"判断：按钮纵向 ±band 内的所有文字算同一行，
        行里出现宝石词就跳过。
        """
        forbid = GEM_WORDS if forbid is None else forbid
        acts = []
        for b in blocks:
            t = (b.get("text") or "").replace(" ", "")
            if any(w in t for w in action_words):
                acts.append(b)
        for a in acts:
            ay = a["box"][1] + a["box"][3] / 2.0
            row = [b for b in blocks
                   if abs((b["box"][1] + b["box"][3] / 2.0) - ay) <= band]
            rowtext = " ".join((b.get("text") or "") for b in row)
            if any(w in rowtext for w in forbid):
                self.say(f"  ⛔ 跳过同一行含宝石词的按钮：{rowtext[:40]}")
                continue
            return a
        return None

    # ------------------------------------------------------------ 数值记账
    def note_score(self, val: int) -> None:
        if self.cur is not None and val != self.cur:
            self.say(f"  ↻ 数值更新：{self.cur} → {val}")
        self.cur = val
        if self.before is None:
            self.before = val

    def consume(self, unit: int = 0) -> None:
        """确认「消耗一次」。试运行只打印、不记账（也就不会影响判重）。"""
        n = self.consumed + 1
        if self.dry_run:
            self.say(f"  🧪 打算消耗第 {n} 次（试运行：不记账、不消耗）")
            return
        self.consumed = n
        if self.mode == "gem":
            if unit:
                self.spent_gem += unit
            else:
                self.gem_unit_unknown = True
            self.say(f"  💎 已消耗第 {n} 次（累计宝石 {self.spent_gem if unit else '未知'}）")
        else:
            self.spent_items += 1
            self.say(f"  🎒 已消耗第 {n} 次（累计道具 {self.spent_items}）")

    # ------------------------------------------------------------ 基准读取
    def read_baseline(self) -> int | None:
        """开跑前读一次当前点数。返回 None=成功，否则是退出码。"""
        self.say(f"[基准] 读当前 {self.label()}（上限 {MAX_BY_KIND[self.kind]}）…")
        for i in range(6):
            blocks = ocr()
            if not blocks:
                self.say("[基准] OCR 空，重试")
                time.sleep(0.6)
                continue
            state = self.classify(blocks)
            danger = self.gem_danger(blocks, state)
            if danger:
                return self.abort_gem(danger, state)
            val, _blk = parse_score(blocks, self.kind)
            self._last_blocks, self._state = blocks, state
            if self.dump_blocks:
                self.dump(blocks)
            self.say(f"[基准] 屏={state} 数值={val if val is not None else '未知'}"
                     f" 看到「{self.glance(_nav.text_of(blocks))}」")
            if val is not None:
                self.note_score(val)          # 先把读数记下来，失败时 RESULT 里也有 before
            if state == "at_max":
                return self.fail("屏幕提示已经满点，没法再补", slug="already_full")
            if state == "insufficient":
                return self.fail("屏幕提示道具/宝石不足，补不了", slug="insufficient")
            if val is not None:
                if self.cur is not None and self.cur >= MAX_BY_KIND[self.kind]:
                    return self.fail(f"当前已经满点（{self.cur}/{MAX_BY_KIND[self.kind]}），不需要补",
                                     slug="already_full")
                self.say(f"[基准] 当前 {self.cur} → 目标 {self.target()}（+{self.points}）"
                         f" 模式={'宝石' if self.mode == 'gem' else '道具'}")
                return None
            if state == "unknown" and i >= 3:
                break
            time.sleep(0.6)
        return self.fail("读不到当前点数（认不出界面，不猜数值）", slug="no_baseline")

    def dump(self, blocks: list[dict]) -> None:
        for b in sorted(blocks, key=lambda b: b["box"][1]):
            self.say(f"    · 「{b['text']}」 box={b['box']} score={b.get('score')}")

    # ------------------------------------------------------------ 单屏动作
    def act(self, state: str, blocks: list[dict], blk: dict | None) -> int | None:
        """对当前这一屏做一个动作。返回退出码（None=继续下一轮）。"""
        t = _nav.text_of(blocks)

        if state == "home":
            self.home_taps += 1
            # 真机实测：点"数值文字"没有任何反应，真正的入口是资源条右边那个「+」。
            # 「選單」那条兜底已经删掉 —— 菜单里就有「購買寶石」，走进去必被红线拦，
            # 白白多一次风险，不如直接按类型点「+」。
            if self.home_taps <= 2:
                px, py = PLUS_XY.get(self.kind, (0, 0))
                self.tap_at(px, py, f"主页 → 点 {self.label()} 右边的「+」，打开补充面板")
                return None
            return self.fail("主页上点不开补充面板（数值条和選單都试过了）", slug="home_stuck")

        if state == "use_confirm":
            # 点「使用」后弹出的确认框。之前漏了这一步，导致既没补上、还把弹窗留在屏上。
            # 红线：这一屏必须确认"不是宝石消费"，才允许点 OK。
            t = _nav.text_of(blocks)
            if any(w in t for w in ("購買寶石", "购买宝石", "兌換寶石", "兑换宝石")):
                return self.abort_redline("确认框里出现宝石购买字样")
            # 这道确认框（真机 22:50 实测）版式固定：
            #   左「取消」(201,916)  右「使用」(516,916)
            #   正文里那句「使用之後RP會回復1。」会被 find("使用") 命中，
            #   于是 22:59 那次点在了正文上 —— 所以这里**不做文字匹配**，直接点右侧。
            if "取消" not in t and "回復RP" not in t:
                self.say("  ⏳ 没看到取消/回復RP，可能不是道具确认框，等一轮")
                return None
            self.tap_at(516, 916, "确认框 → 点右侧「使用」（固定坐标）")
            self.consume(1)
            self.confirmed_once = True
            return None

        if state == "refill_panel":
            if self.mode == "gem":
                b = self.pick(blocks, ("使用寶石", "使用宝石", "寶石補充", "宝石补充",
                                       "寶石", "宝石"), bottom=False)
                if b is None:
                    self.say("  ⏳ 补充面板上没找到宝石入口，等一轮")
                    return None
                self.tap_box(b, "补充面板 → 选「宝石补充」（--allow-gem 已显式开启）")
                return None
            b = self.pick(blocks, ("使用道具", "道具補充", "道具补充",
                                   "回復道具", "回复道具", "恢復道具", "恢复道具"),
                          avoid=GEM_WORDS, bottom=False) or self.pick_row_action(blocks)
            if b is None:
                self.say("  ⏳ 补充面板上没找到道具入口，等一轮")
                return None
            self.tap_box(b, "补充面板 → 选「道具补充」")
            return None

        if state == "use_item":
            if self.consumed >= self.points:
                return self.verify()
            b = self.pick_row_action(blocks, ("使用", "使用道具", "選用", "选用"))
            if b is not None:
                self.tap_box(b, f"道具列表 → 使用 1 个道具（第 {self.consumed + 1}/{self.points} 次）")
                return None
            # 没有「使用」按钮：先选中本资源的道具行，下一轮再点使用
            row = self.pick(blocks, (self.label(), "回復", "回复", "恢復", "恢复", "道具"),
                            avoid=GEM_WORDS, bottom=False)
            if row is not None:
                self.tap_box(row, "道具列表 → 选中本资源的恢复道具")
                return None
            self.say("  ⏳ 道具列表上没找到可用的「使用」按钮，等一轮（不盲点）")
            return None

        if state == "use_gem":
            if self.mode != "gem" or not self.allow_gem:
                raise RedLineError("道具模式下不允许走宝石界面")
            b = self.pick(blocks, ("使用", "確定", "确定", "確認", "确认", "決定", "决定"), bottom=False)
            if b is None:
                self.say("  ⏳ 宝石补充页没找到「使用」按钮，等一轮")
                return None
            self.tap_box(b, "宝石补充 → 使用（--allow-gem 已显式开启）")
            return None

        if state == "confirm":
            if self.mode != "gem":
                for w in GEM_WORDS:
                    if w in t:
                        raise RedLineError(f"道具模式的确认框里出现宝石词「{w}」，拒绝确认")
            if self.consumed >= self.points:
                return self.verify()
            unit = parse_gem_cost(t) if self.mode == "gem" else 0
            b = self._buttons(blocks, ("確定", "确定", "確認", "确认", "決定", "决定", "使用"),
                              bottom=False)
            if not b:
                self.say("  ⏳ 确认框上没找到确认按钮，等一轮（不盲点）")
                return None
            btn = b[0]
            self.consume(unit)
            self.tap_box(btn, f"最终确认 · 第 {self.consumed or (1 if self.dry_run else 0)} 次消耗"
                              f"（目标 +{self.points} 点）")
            return None

        if state in ("insufficient", "at_max"):
            return self.fail(f"屏幕提示：{self.glance(t, 40)}", slug=state)

        return None

    # ------------------------------------------------------------ 等界面更新
    def await_change(self, prev: int | None) -> bool:
        """点完之后等数值真的变了再读。变了就更新 cur，返回 True。

        这一段是「不多补」的关键：数值没刷新就再点一次，会把点数补过头。
        """
        if self.dry_run:
            return False
        for i in range(8):
            blocks = ocr()
            val, _blk = parse_score(blocks, self.kind)
            if val is not None and (prev is None or val > prev):
                self.say(f"  ✅ 界面已更新：{prev if prev is not None else '未知'} → {val}")
                self.note_score(val)
                return True
            time.sleep(0.6)
        self.say("  ⚠️ 约 5 秒内数值没变化（可能还在动画 / 刚才那一下没生效）")
        return False

    # ------------------------------------------------------------ 收尾校验
    def verify(self) -> int:
        """补完之后**重新读一次**数值，对不上就失败。绝不在没校验的情况下返回 0。"""
        self.say("[校验] 重新读一次数值…")
        after = None
        for i in range(6):
            blocks = ocr()
            val, _blk = parse_score(blocks, self.kind)
            state = self.classify(blocks)
            self._last_blocks, self._state = blocks, state
            if val is not None:
                after = val
                break
            time.sleep(0.6)
        if after is None:
            return self.fail("补完读不到数值，无法校验（不谎报成功）", slug="verify_unreadable")

        if self.before is None:
            return self.fail("没有基准值，无法判断补了几个点", slug="no_baseline", after=after)

        gained = after - self.before
        self.cur = after
        # 没看到确认框就消耗的情况：按「每点 1 个道具」估算，并在日志里说清楚是估算
        if self.mode == "item" and self.spent_items == 0 and gained > 0:
            self.spent_items = gained
            self.say(f"  ℹ️ 没经过确认框就补上了（道具数按每点 1 个估算 = {gained}）")

        if gained < self.points:
            return self.fail(
                f"校验不过：只补了 {gained} 点（{self.before} → {after}），要求 {self.points} 点",
                slug="verify_short", after=after)
        if gained > self.points:
            self.say(f"  ℹ️ 实际补了 {gained} 点，多于要求的 {self.points} 点（以实际数值为准，已记录）")
        if self.consumed > self.points:
            self.say(f"  ⚠️ 消耗次数 {self.consumed} 超过计划 {self.points} 次，请核查")
        if self.mode == "gem" and self.gem_unit_unknown:
            self.say("  ⚠️ 没解析出每点宝石成本，spent_gem 只能记 0（不准确，请人工核对）")

        ok_line = (f"RESULT ok=True kind={self.kind} before={self.before} after={after} "
                   f"spent_items={self.spent_items} spent_gem={self.spent_gem}")
        self.say(f"✅ 补充完成：{self.label()} {self.before} → {after}（+{gained}），"
                 f"消耗道具 {self.spent_items} / 宝石 {self.spent_gem}")
        self.say(ok_line)
        return 0

    # ------------------------------------------------------------ 失败出口
    def fail(self, reason: str, slug: str = "failed", after: int | None = None) -> int:
        self.say(f"❌ {reason}")
        self.say(f"RESULT ok=False kind={self.kind} before={self.before} "
                 f"after={after if after is not None else 'None'} "
                 f"spent_items={self.spent_items} spent_gem={self.spent_gem} reason={slug}")
        return 1

    def abort_gem(self, danger: str, state: str) -> int:
        self.say(f"🚫 红线拦截：{danger}")
        self.say("   只做补充这一件事；宝石/转蛋/购买一律不碰，本次立即退出")
        if not self.dry_run and state not in ("home", "unknown"):
            try:                                  # 尽量把面板关掉，别给下一个任务留个弹窗
                b = _nav.find(self._last_blocks, "取消", "返回")
                if b is not None:
                    self.tap_box(b, "🚫 退出宝石界面（只点取消）")
                else:
                    press_back()
            except Exception as exc:
                self.say(f"   （退出宝石界面时出错，忽略：{exc}）")
        self.say(f"RESULT ok=False kind={self.kind} before={self.before} "
                 f"after={self.cur if self.cur is not None else 'None'} "
                 f"spent_items={self.spent_items} spent_gem={self.spent_gem} reason=gem_redline")
        return 2

    # ------------------------------------------------------------ 主循环
    def run(self) -> int:
        self.say(f"=== refill 开始 kind={self.kind} points={self.points} "
                 f"mode={self.mode} allow_gem={self.allow_gem} dry_run={self.dry_run} ===")
        code = self.read_baseline()
        if code is not None:
            return code
        if self.dry_run:
            return self.dry_run_once()
        return self.loop()

    def dry_run_once(self) -> int:
        """试运行：只判屏 + 打印「打算点哪里」，一下都不点。"""
        state, blocks = self._state, self._last_blocks
        self.say(f"[试运行] 当前屏={state} 数值={self.fmt_score()}")
        if state == "unknown":
            return self.fail("认不出当前是哪一屏（试运行到此为止，不会再点）",
                             slug="unknown_screen")
        if state in ("insufficient", "at_max"):
            return self.fail(f"屏幕提示补不了（{state}）", slug=state)
        blk = parse_score(blocks, self.kind)[1]
        try:
            self.act(state, blocks, blk)
        except RedLineError as exc:
            self.say(f"🚫 红线拦截：{exc}")
            return 2
        self.say(f"[试运行] 计划：从 {self.before} 补到 {self.target()}（+{self.points} 点），"
                 f"按「一次 +1 点」最多点 {self.points} 次；每点完一次重读数值，到数即停")
        self.say("[试运行] 一次都没点（dry-run）")
        return 0

    def loop(self) -> int:
        t0 = time.time()
        rounds = 0
        unknown = 0
        stall = 0
        last_sig = None
        self._last_blocks = []

        while rounds < MAX_ROUNDS and (time.time() - t0) < self.timeout:
            rounds += 1
            blocks = ocr()
            if not blocks:
                unknown += 1
                self.say(f"[轮 {rounds}] OCR 空（连续 {unknown} 次）")
                if unknown >= UNKNOWN_LIMIT:
                    return self.fail("连续读不到画面", slug="ocr_empty")
                time.sleep(0.6)
                continue

            state = self.classify(blocks)
            danger = self.gem_danger(blocks, state)
            if danger:
                self._last_blocks = blocks
                return self.abort_gem(danger, state)

            t = _nav.text_of(blocks)
            # ⚠️ 确认框里会出现"使用后预览值"：真机实测「胡蘿蔔果凍(小) 使用之後RP會回復1」
            #    那一屏上写着「1/5」，被当成当前值 → 误判"已补好"，于是既不确认也不消耗，
            #    RP 一直是 0（2026-11-01 22:43 就栽在这里）。所以确认屏一律不取值。
            if state in ("use_confirm", "confirm"):
                val, blk = None, None
            else:
                val, blk = parse_score(blocks, self.kind)
                if val is not None:
                    self.note_score(val)
            self._last_blocks, self._state = blocks, state
            if self.dump_blocks:
                self.dump(blocks)

            self.say(f"[轮 {rounds}] 屏={state} 数值={self.fmt_score()} "
                     f"已补={self.consumed} 次 看到「{self.glance(t)}」")

            if state == "unknown":
                unknown += 1
                if _nav.looks_like_overlay(blocks):
                    btn = _nav.find(blocks, "繼續", "關閉", "確定", "知道了")
                    if btn is not None:
                        self.tap_box(btn, "遮罩层 → 关闭")
                    else:
                        self.say("  ⊘ 遮罩层没有可点的文字按钮，等待（不盲点）")
                        time.sleep(0.6)
                else:
                    self.say("  ? 未识别画面，等待（不盲点）")
                    time.sleep(0.6)
                if unknown >= UNKNOWN_LIMIT:
                    return self.fail(f"连续 {UNKNOWN_LIMIT} 轮认不出界面", slug="unknown_screen")
                continue
            unknown = 0

            if state in ("insufficient", "at_max"):
                return self.fail(f"屏幕提示：{self.glance(t, 40)}", slug=state)

            if self.reached():
                self.say(f"  ✔ 已到目标 {self.target()}（当前 {self.cur}），停止补充")
                return self.verify()
            if self.consumed >= self.points:
                self.say(f"  ℹ️ 已按计划消耗 {self.consumed} 次但数值还没到目标，转入校验")
                return self.verify()

            # 同一屏 + 数值/消耗都不动 → 认为「点了没反应」
            sig = (state, self.cur, self.consumed)
            stall = stall + 1 if sig == last_sig else 0
            last_sig = sig
            if stall >= STALL_LIMIT:
                return self.fail(f"同一屏 {state} 反复出现且数值不动（点了没反应）",
                                 slug="stuck")
            if stall:
                self.say(f"  ⏳ 同屏第 {stall + 1} 次（{state}），数值/消耗都没变化")

            try:
                code = self.act(state, blocks, blk)
            except RedLineError as exc:
                return self.abort_gem(f"点击前断言失败：{exc}", state)
            if code is not None:
                return code

            if state == "confirm" and not self.dry_run and self.consumed:
                # 点完确认必须等数值真的变了，才允许下一次消耗：
                # 数值没刷新就再点一次，是「补过头」的唯一成因。
                if not self.await_change(self.cur):
                    self.say("  ℹ️ 确认后没看到数值变化：停止继续消耗，转入校验（绝不重复点）")
                    return self.verify()

        return self.fail(f"超时/超过 {MAX_ROUNDS} 轮仍未补完", slug="timeout")


# ================================================================ 命令行
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="refill.py",
        description="TP/RP 补充（判屏状态机）。默认禁止宝石：--mode gem 必须额外带 --allow-gem。",
    )
    ap.add_argument("--kind", required=True, choices=["tp", "rp"], help="补哪种资源")
    ap.add_argument("--points", type=int, default=1,
                    help="要补多少点。补满时实际点数可能少于它（脚本会二次确认上限）")
    ap.add_argument("--mode", required=True, choices=["item", "gem"],
                    help="item=用恢复道具；gem=用宝石（必须再加 --allow-gem）")
    ap.add_argument("--allow-gem", action="store_true",
                    help="显式允许走宝石路径（红线开关，默认关）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只判屏、只打印打算点哪里，一下都不点（唯一零消耗的验证方式）")
    ap.add_argument("--timeout", type=float, default=240.0, help="总超时秒数")
    ap.add_argument("--dump-blocks", action="store_true", help="每轮把 OCR 文本块全打印出来")
    ap.add_argument("--probe", action="store_true",
                    help="只判一次屏并打印结果就退出（0 点击，调试识图链路用）")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    # ---- 参数闸（在碰设备之前就把错的挡掉）--------------------------------
    if not (1 <= args.points <= 20):
        print(f"❌ --points 必须在 1..20 之间，收到 {args.points}", flush=True)
        print(f"RESULT ok=False kind={args.kind} before=None after=None "
              f"spent_items=0 spent_gem=0 reason=bad_points", flush=True)
        return 2
    if args.mode == "gem" and not args.allow_gem:
        print("❌ 拒绝执行：--mode gem 需要显式 --allow-gem", flush=True)
        print("   宝石（寶石/有償/彩虹結晶）默认绝对禁止；没带 --allow-gem 就不进游戏、不读屏、不点任何东西。", flush=True)
        print("   如果确实要用宝石补充，请重复调用并加上 --allow-gem。", flush=True)
        print(f"RESULT ok=False kind={args.kind} before=None after=None "
              f"spent_items=0 spent_gem=0 reason=gem_not_allowed", flush=True)
        return 2

    if args.probe:
        # 调试用：看看当前这一屏被判成什么状态、数字读到多少
        r = Refiller(kind=args.kind, points=1, mode=args.mode,
                     allow_gem=args.allow_gem, dry_run=True, timeout=30)
        blocks = _nav.ocr()
        state = r.classify(blocks)
        value, _blk = parse_score(blocks, args.kind)
        print(f"PROBE state={state} value={value} kind={args.kind}", flush=True)
        print(f"文字: {_nav.text_of(blocks)[:120]}", flush=True)
        return 0

    r = Refiller(kind=args.kind, points=args.points, mode=args.mode,
                 allow_gem=args.allow_gem, dry_run=args.dry_run,
                 timeout=args.timeout, dump_blocks=args.dump_blocks)
    try:
        return r.run()
    except RedLineError as exc:
        return r.abort_gem(f"点击前断言失败：{exc}", r._state)
    except KeyboardInterrupt:
        print("⏹ 被手动中断", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
