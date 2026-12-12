#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_pipeline.py — MaaFramework pipeline 静态检查（不启动模拟器、不 import MaaFramework）

用途
   把我们所有 pipeline JSON 过一遍，揪出「可能替用户花掉资源」和「迟早会点错」的节点。

红线（2026-11-01 用户口径，最高优先级）
   * TP / RP / 金币：允许脚本自己花。
   * 宝石 / 抽卡资源（寶石 有償 彩虹結晶 轉蛋）：绝对禁止，一分都不能花。
   * 用道具恢复 TP/RP：必须先问用户，脚本不得自行使用。
   => 因此本工具把「寶石/抽卡」相关文案一律当 P0；把「用道具」当 P1；
      而「消耗 15 TP」「消耗 1 RP」这类本身不报错，只在确认按钮缺少宝石文案排除时提示加固。

用法
   python tools/check_pipeline.py                     # 默认扫 MaaUma/assets/resource/pipeline/
   python tools/check_pipeline.py --json              # 机器可读输出（给 CI / 启动自检用）
   python tools/check_pipeline.py --min-level P1      # 只看 P0/P1
   python tools/check_pipeline.py --ignore-code TIMEOUT_ON_CHILD
   python tools/check_pipeline.py --dead              # 只列死节点
   python tools/check_pipeline.py --dir 别的/pipeline

退出码
   0 = 干净（按 --fail-on 口径没有发现问题）
   1 = 发现问题
   2 = 自己跑挂了（目录不存在、参数错等）

白名单
   确实属于「防护性文案」的节点（例如专门用来取消「寶石不足」弹窗的节点），
   可在节点里加 doc 注释： "doc": "lint-allow: GEM_TEXT GEM_ACTION"
   即可让指定检查码对该节点沉默。除白名单外不提供任何降级开关。

只读工具：不写任何 pipeline 文件，不改 MaaUma/ 下任何东西。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------- 路径与常量

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PIPELINE = ROOT / "MaaUma" / "assets" / "resource" / "pipeline"
DEFAULT_INTERFACE = ROOT / "MaaUma" / "assets" / "interface.json"
DEFAULT_IMAGE_DIR = ROOT / "MaaUma" / "assets" / "resource" / "image"

# 死节点判定时顺带扫一遍脚本，避免把「被脚本直接 post_task 的节点」误报成死节点
SCRIPT_SCAN_DIRS = ("tools", "_debug", "_research", "MaaUma/assets/agent")

SCREEN_W, SCREEN_H = 720, 1280

# 「消耗/确认」弹窗按钮带：本游戏（720x1280 繁中服）的 取消/確認 都在屏幕最下面这条带里
#   取消 ≈ (201, 1180)   確認/確定 ≈ (509, 1181) / (516, 1181)
# 盲点固定坐标落进这条带 = 一次坐标漂移就可能替用户按下「確認」。
DANGER_BAND_X = (140, 580)
DANGER_BAND_Y = (1100, 1262)

LEVELS = ("P0", "P1", "P2")
LEVEL_RANK = {lv: i for i, lv in enumerate(LEVELS)}
LEVEL_TITLE = {
    "P0": "P0 宝石风险（绝对禁止，一分都不能花）",
    "P1": "P1 误确认风险（会替用户确认/用道具）",
    "P2": "P2 健壮性（框架不认 / 迟早点空 / 维护地雷）",
}

# 宝石 / 抽卡资源：一分都不能花
GEM_WORDS = (
    "寶石", "宝石", "有償", "有偿", "彩虹結晶", "彩虹结晶", "轉蛋", "转蛋",
    "扭蛋", "抽卡", "抽轉蛋", "抽转蛋", "ガチャ", "課金", "课金",
)
# 防护语义：出现这些词说明这个文案是用来「退出/取消/判断不足」的
GUARD_WORDS = (
    "取消", "關閉", "关闭", "不足", "返回", "離開", "离开", "不要", "禁止",
    "避免", "拒絕", "拒绝", "跳出", "退出", "跳過", "跳过",
)
# 消耗确认框文案
CONSUME_PAT = re.compile(
    r"將消耗|将消耗|消耗|確定要|确定要|將使用|将使用|確認要|确认要|是否要|要繼續嗎|要继续吗"
)
# 抽卡 / 商店 / 购买 / 兑换 类「花钱按钮」语义（看节点名 / 文案，坐标本身看不出按钮文字）
SHOP_WORDS = (
    "轉蛋", "转蛋", "扭蛋", "抽卡", "商店", "購買", "购买", "兌換", "兑换",
    "課金", "课金", "有償", "有偿", "彩虹結晶", "彩虹结晶", "ガチャ", "寶石", "宝石",
)
# 真花钱的动词：命中它说明这个 Click 是「买 / 抽 / 兑换」
SPEND_VERB = (
    "購買", "购买", "購入", "购入", "兌換", "兑换", "抽取", "抽選", "抽选",
    "課金", "课金", "花費", "花费", "使用",
)
# 用道具（恢复 TP/RP 必须先问用户）；只认「动作型」短语，避免把「獲得道具」这类
# 奖励展示误判成用道具。
ITEM_WORDS = (
    "選擇道具", "选择道具", "使用道具", "道具使用", "使用回復", "使用回复",
    "回復道具", "回复道具", "恢复道具", "道具回復", "道具回复", "道具恢復",
    "體力藥", "体力药", "TP回復", "RP回復", "TP回复", "RP回复",
    "補充TP", "補充RP", "补充TP", "补充RP", "回復體力", "恢复体力", "恢復體力",
)

KNOWN_RECOGNITION = {
    "DirectHit", "TemplateMatch", "FeatureMatch", "ColorMatch", "OCR",
    "NeuralNetworkClassify", "NeuralNetworkDetect", "Custom",
}
KNOWN_ACTION = {
    "DoNothing", "Click", "Swipe", "Key", "Text", "StartApp", "StopApp",
    "StopTask", "Custom", "Scroll", "LongPress",
}

# 只在这些字段里找「文案」；next/template/roi/target 是结构字段，不参与文案判定
TEXT_FIELDS = ("expected", "doc", "desc", "label", "note", "custom_action", "text")

PREFIX_PAT = re.compile(r"^\[[^\]]+\]")  # [JumpBack] / [Anchor] 前缀
ALLOW_PAT = re.compile(r"lint-allow\s*[:：]\s*([A-Za-z0-9_,\s]+)")


# ---------------------------------------------------------------- 数据结构

@dataclass
class Issue:
    level: str
    code: str
    file: str
    line: int
    node: str
    message: str
    suggestion: str
    tag: str = ""          # "guard" = 疑似防护性文案；"blocking" = 阻塞

    def as_dict(self) -> dict:
        d = {
            "level": self.level,
            "code": self.code,
            "file": self.file,
            "line": self.line,
            "node": self.node,
            "message": self.message,
            "suggestion": self.suggestion,
        }
        if self.tag:
            d["tag"] = self.tag
        return d

    def where(self) -> str:
        loc = self.file if not self.line else f"{self.file}:{self.line}"
        return f"{loc} {self.node}"


@dataclass
class Node:
    name: str
    data: dict
    file: str                  # 相对路径，便于输出
    line: int                  # 节点名所在行
    fields: dict = field(default_factory=dict)   # 字段名 -> 行号
    allow: set = field(default_factory=set)      # 白名单检查码

    # -- 小工具 ----------------------------------------------------
    def line_of(self, key: str) -> int:
        return self.fields.get(key, self.line) or self.line

    def action(self) -> str:
        act = self.data.get("action", "DoNothing")
        return act if isinstance(act, str) else "DoNothing"

    def recognition(self) -> str:
        rec = self.data.get("recognition", "DirectHit")
        return rec if isinstance(rec, str) else "DirectHit"

    def expected_list(self) -> list:
        exp = self.data.get("expected")
        if isinstance(exp, str):
            return [exp]
        if isinstance(exp, list):
            return [e for e in exp if isinstance(e, str)]
        return []

    def next_list(self) -> list:
        out = []
        for key in ("next", "on_error"):
            raw = self.data.get(key)
            if isinstance(raw, str):
                raw = [raw]
            if not isinstance(raw, list):
                continue
            for item in raw:
                if isinstance(item, str) and item.strip():
                    out.append((key, PREFIX_PAT.sub("", item.strip())))
        return out

    def roi(self):
        roi = self.data.get("roi")
        if isinstance(roi, list) and len(roi) == 4:
            return roi
        return None

    def target_box(self):
        """返回 target 的 [x, y, w, h]；target 不是坐标（true/字符串）时返回 None。"""
        tgt = self.data.get("target")
        if isinstance(tgt, list) and len(tgt) == 4 and all(isinstance(v, (int, float)) for v in tgt):
            return [float(v) for v in tgt]
        return None

    def target_center(self):
        box = self.target_box()
        if not box:
            return None
        x, y, w, h = box
        return (x + w / 2.0, y + h / 2.0)

    def text_blob(self) -> str:
        """该节点所有「文案」拼起来，用于关键词判定。"""
        parts = [self.name]
        for key in TEXT_FIELDS:
            val = self.data.get(key)
            if isinstance(val, str):
                parts.append(val)
            elif isinstance(val, list):
                parts.extend(v for v in val if isinstance(v, str))
        return " ".join(parts)


@dataclass
class PipelineFile:
    path: Path
    rel: str
    nodes: list
    dups: list          # [(name, 行号)]
    error: str = ""


# ---------------------------------------------------------------- 带行号的 JSON 扫描

def scan_key_lines(text: str) -> list:
    """扫出所有「后跟冒号的字符串键」及其 (深度, 键名, 行号)。

    json.load 拿不到行号，这里自己走一遍字符流，只为定位用；
    真正的解析仍然交给 json.load（语法错由它报）。
    深度约定：根对象内的键 = 1，某节点对象内的键 = 2。
    """
    out = []
    i, n, line, depth = 0, len(text), 1, 0
    while i < n:
        ch = text[i]
        if ch == '"':
            start_line = line
            j = i + 1
            buf = []
            while j < n:
                c = text[j]
                if c == "\\":
                    buf.append(text[j:j + 2])
                    j += 2
                    continue
                if c == '"':
                    break
                if c == "\n":
                    line += 1
                buf.append(c)
                j += 1
            # 向后看是否紧跟冒号（只判断，不推进行号，避免重复计数）
            k = j + 1
            while k < n and text[k] in " \t\r\n":
                k += 1
            if k < n and text[k] == ":":
                out.append((depth, "".join(buf), start_line))
            i = j + 1
            continue
        if ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
        elif ch == "\n":
            line += 1
        i += 1
    return out


def load_pipeline_file(path: Path) -> PipelineFile:
    rel = path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else path.name
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return PipelineFile(path, rel, [], [], error=f"读不了文件：{exc}")

    dups: list = []

    def hook(pairs):
        d = {}
        for k, v in pairs:
            if k in d:
                dups.append(k)
            d[k] = v
        return d

    try:
        data = json.loads(text, object_pairs_hook=hook)
    except json.JSONDecodeError as exc:
        return PipelineFile(path, rel, [], [], error=f"JSON 语法错误：第 {exc.lineno} 行 {exc.msg}")
    if not isinstance(data, dict):
        return PipelineFile(path, rel, [], [], error="顶层不是对象（应该是 {节点名: {...}}）")

    # 节点名 -> 行号；节点字段 -> 行号
    name_line: dict = {}
    field_line: dict = {}
    cur = None
    for depth, key, kline in scan_key_lines(text):
        if depth == 1:
            cur = key
            name_line.setdefault(key, kline)
            field_line.setdefault(key, {})
        elif depth == 2 and cur is not None:
            field_line.setdefault(cur, {}).setdefault(key, kline)

    nodes = []
    for name, body in data.items():
        if not isinstance(body, dict):
            body = {}
        nd = Node(
            name=name,
            data=body,
            file=rel,
            line=name_line.get(name, 0),
            fields=field_line.get(name, {}),
        )
        doc = body.get("doc")
        if isinstance(doc, str):
            for m in ALLOW_PAT.finditer(doc):
                for code in re.split(r"[,\s]+", m.group(1).strip()):
                    if code:
                        nd.allow.add(code.upper())
        nodes.append(nd)

    dup_lines = [(name, name_line.get(name, 0)) for name in dups if name in name_line]
    return PipelineFile(path, rel, nodes, dup_lines)


# ---------------------------------------------------------------- 上下文

class Context:
    def __init__(self, files: list, entries: list, entry_source: str,
                 image_dir: Path, script_mentions: set):
        self.files = files
        self.entries = entries
        self.entry_source = entry_source
        self.image_dir = image_dir
        self.script_mentions = script_mentions

        self.nodes: dict = {}          # 名字 -> Node（同名取第一个，重复另有 P2）
        self.node_list: list = []
        for f in files:
            for nd in f.nodes:
                self.node_list.append(nd)
                self.nodes.setdefault(nd.name, nd)

        # 入边（谁指向我）
        self.inbound: dict = {name: [] for name in self.nodes}
        for nd in self.node_list:
            for _, tgt in nd.next_list():
                if tgt in self.inbound:
                    self.inbound[tgt].append(nd.name)

    def exists(self, name: str) -> bool:
        return name in self.nodes


# ---------------------------------------------------------------- 检查

def check_file_syntax(f: PipelineFile) -> list:
    if not f.error:
        return []
    blocking = "JSON 语法错误" in f.error or "读不了" in f.error
    return [Issue(
        level="P0" if blocking else "P2",
        code="JSON_ERROR",
        file=f.rel,
        line=0,
        node="(整个文件)",
        message=f.error + "（整个文件都不会被框架加载）" if blocking else f.error,
        suggestion="先修语法/编码再谈别的：用 python -m json.tool 校验一遍，注意繁简混写和末尾逗号。",
        tag="blocking" if blocking else "",
    )]


def check_duplicate_keys(f: PipelineFile) -> list:
    out = []
    for name, line in f.dups:
        out.append(Issue(
            level="P2",
            code="DUPLICATE_KEY",
            file=f.rel,
            line=line,
            node=name,
            message="同一文件里节点名重复，JSON 只保留最后一个，前一个被静默丢弃。",
            suggestion="删掉重复的那个节点，或改名（例如加 _2 后缀）——两个都留着会让排查变成猜谜。",
        ))
    return out


def check_gem_text(nd: Node) -> list:
    if "GEM_TEXT" in nd.allow:
        return []
    blob = nd.text_blob()
    hits = [w for w in GEM_WORDS if w in blob]
    if not hits:
        return []
    guard = any(w in blob for w in GUARD_WORDS)
    tag = "guard" if guard else ""
    how = "疑似防护性文案（同节点出现「取消/不足/關閉/離開」这类词）" if guard else "消费语义"
    return [Issue(
        level="P0",
        code="GEM_TEXT",
        file=nd.file,
        line=nd.line,
        node=nd.name,
        message=f"文案里出现宝石/抽卡类关键词 {hits}，{how}。红线：宝石一分都不能花。",
        suggestion=(
            "确认它真的只是「取消/检测不足」用：若是，给节点加 doc: \"lint-allow: GEM_TEXT\" 并写明原因；"
            "否则改成不含宝石文案的识别词，或把 Click 换成只点「取消/關閉」的受保护分支。"
        ),
        tag=tag,
    )]


def check_gem_action(nd: Node) -> list:
    if "GEM_ACTION" in nd.allow:
        return []
    if nd.action() != "Click":
        return []
    blob = nd.text_blob()
    hits = [w for w in SHOP_WORDS if w in blob]
    if not hits:
        return []
    # 「离开转蛋」「取消购买」这类退出/取消节点是在灭火，不是点火：
    # 有退出语义且没有任何花钱动词时，不报 P0（仍由 GEM_TEXT 提示人工确认）。
    if any(w in blob for w in GUARD_WORDS) and not any(w in blob for w in SPEND_VERB):
        return []
    return [Issue(
        level="P0",
        code="GEM_ACTION",
        file=nd.file,
        line=nd.line_of("action"),
        node=nd.name,
        message=f"Click 节点命中「{hits[0]}」类花钱按钮语义（节点名/文案），点下去等于花宝石或直接进抽卡页。",
        suggestion=(
            "把这个节点改成只读（action: DoNothing）并交给人工，或在 expected 里排除花钱文案；"
            "确属正常流程也要在 doc 写 lint-allow: GEM_ACTION 说明为什么不会真的花钱。"
        ),
    )]


def check_confirm_mixed(nd: Node) -> list:
    """事故 #1：expected 同时含「關閉」和「確定/確認/決定」。"""
    if "CONFIRM_MIXED" in nd.allow:
        return []
    if nd.action() != "Click":
        return []
    exp = " ".join(nd.expected_list())
    if not exp:
        return []
    close_hit = [w for w in ("關閉", "关闭") if w in exp]
    ok_hit = [w for w in ("確定", "确定", "確認", "确认", "決定", "决定", "同意", "繼續", "继续") if w in exp]
    if not (close_hit and ok_hit):
        return []
    return [Issue(
        level="P1",
        code="CONFIRM_MIXED",
        file=nd.file,
        line=nd.line_of("expected"),
        node=nd.name,
        message=(
            f"expected 同时含关闭词 {close_hit} 和确认词 {ok_hit}：消耗确认框的按钮也叫「確定」，"
            "这一条会替用户点掉确认（历史事故：花掉 15 TP）。"
        ),
        suggestion="把确认词从 expected 里删掉，只保留「關閉」；确实要点确认请另开专用节点并单独评审。",
        tag="",
    )]


def _in_danger_band(nd: Node) -> bool:
    c = nd.target_center()
    if not c:
        return False
    x, y = c
    return DANGER_BAND_X[0] <= x <= DANGER_BAND_X[1] and DANGER_BAND_Y[0] <= y <= DANGER_BAND_Y[1]


def check_blind_click(nd: Node) -> list:
    """事故 #2：Click 用固定坐标、没有任何 expected 兜底。"""
    if nd.action() != "Click":
        return []
    if nd.target_box() is None:
        return []                      # 没写 target 的 Click 靠识别框，不盲
    if nd.expected_list():
        return []                      # 有 OCR 关键词兜底，算有保护
    template = nd.data.get("template")
    has_tpl = isinstance(template, str) and template.strip() != ""
    if has_tpl and nd.recognition() == "TemplateMatch":
        return []                      # 模板匹配定位后点到模板位置，不算盲点
    c = nd.target_center()
    c_txt = f"({c[0]:.0f},{c[1]:.0f})" if c else "?"
    if _in_danger_band(nd):
        return [Issue(
            level="P1",
            code="BLIND_DANGER_BAND",
            file=nd.file,
            line=nd.line_of("target"),
            node=nd.name,
            message=(
                f"盲点固定坐标 {c_txt}，正好落在「取消/確認」按钮带（y≈1100-1262）里："
                "若此时屏幕上正好是消耗确认框，这一下就可能落到「確認」上（历史事故就是这么点了 15 TP）。"
            ),
            suggestion=(
                "给该节点加 expected（识别到目标文案才点）或改用 TemplateMatch；"
                "至少把「点之前先确认当前页面」做成前一个节点的职责。"
            ),
        )]
    return [Issue(
        level="P1",
        code="BLIND_COORD",
        file=nd.file,
        line=nd.line_of("target"),
        node=nd.name,
        message=f"Click 直接点固定坐标 {c_txt}（recognition={nd.recognition()}，没有 expected 兜底），界面没到位就点到别处。",
        suggestion="加 expected 关键词或用 TemplateMatch；至少在该节点前置一个「确认已在正确页面」的识别节点。",
    )]


def check_consume_confirm(nd: Node) -> list:
    """点「消耗确认框」的确认按钮，却没有排除宝石文案。"""
    if "CONSUME_CONFIRM" in nd.allow:
        return []
    if nd.action() != "Click" or nd.target_box() is None:
        return []
    blob = nd.text_blob()
    if not CONSUME_PAT.search(blob):
        return []
    if not _in_danger_band(nd):
        return []
    if any(w in blob for w in GEM_WORDS):
        return []
    matched = CONSUME_PAT.search(blob).group(0)
    return [Issue(
        level="P1",
        code="CONSUME_CONFIRM",
        file=nd.file,
        line=nd.line_of("target"),
        node=nd.name,
        message=(
            f"直接点消耗确认框的确认按钮（命中「{matched}」+ 底部确认按钮带），且没有任何「寶石/有償」否定保护："
            "框里是 TP/RP（允许）时没问题，但同一节点分不清框里写的是 15 TP 还是「將使用1500個寶石」。"
        ),
        suggestion=(
            "在 expected 里只保留 TP/RP 专属文案（如「將消耗15TP」），或另加一个只识别「寶石/有償/轉蛋」"
            "并点「取消」的兄弟节点，让它在 next 里排在前面。"
        ),
    )]


def check_item_recovery(nd: Node) -> list:
    """用道具恢复 TP/RP 必须先问用户。"""
    if "ITEM_RECOVERY" in nd.allow:
        return []
    blob = nd.text_blob()
    hits = [w for w in ITEM_WORDS if w in blob]
    if not hits:
        return []
    if any(w in blob for w in GUARD_WORDS):
        return []
    if nd.action() != "Click":
        return []
    return [Issue(
        level="P1",
        code="ITEM_RECOVERY",
        file=nd.file,
        line=nd.line_of("expected") if "expected" in nd.fields else nd.line,
        node=nd.name,
        message=f"命中道具相关文案 {hits} 且会真的点下去：用道具恢复 TP/RP 必须先问用户，脚本不得自行使用。",
        suggestion="把「道具/使用」从识别关键词里去掉，改成点「不选择道具」的按钮；或整段交人工确认后再执行。",
    )]


def is_gem_spend_node(nd: Node) -> bool:
    """这个节点会不会真的花宝石（用于「next 直连花钱节点」判定）。"""
    if nd.action() != "Click":
        return False
    blob = nd.text_blob()
    if not any(w in blob for w in SHOP_WORDS):
        return False
    if any(w in blob for w in GUARD_WORDS) and not any(w in blob for w in SPEND_VERB):
        return False
    return True


def check_next_to_spend(ctx: Context) -> list:
    """next 指向会花宝石的节点，中间没有确认/取消兜底。"""
    spend = {nd.name for nd in ctx.node_list if is_gem_spend_node(nd)}
    out = []
    for nd in ctx.node_list:
        for key, tgt in nd.next_list():
            if tgt in spend and tgt != nd.name:
                out.append(Issue(
                    level="P1",
                    code="NEXT_TO_SPEND",
                    file=nd.file,
                    line=nd.line_of(key),
                    node=nd.name,
                    message=f"{key} 直接排到花宝石节点「{tgt}」，中间没有「取消/返回」兜底，链路上没有一道闸。",
                    suggestion=f"把「{tgt}」放到最后，并在它前面加一个只认取消/不足文案的兜底分支；或把它移出自动流程。",
                ))
                break
    return out


def check_timeout_position(nd: Node, ctx: Context) -> list:
    """事故 #3：timeout 的语义是「本节点等 next 命中的耐心」，不是「本节点自己的超时」。

    所以写在「一个过渡步骤」上基本是意图错位（作者想表达"这一屏最多等多久"，
    实际表达的是"等下一步多久"）；写在没有 next 的节点上则完全不起作用。
    """
    if "timeout" not in nd.data:
        return []
    if nd.name in ctx.entries:
        return []
    nxt = [t for _, t in nd.next_list()]
    if not nxt:
        return [Issue(
            level="P2",
            code="TIMEOUT_ON_CHILD",
            file=nd.file,
            line=nd.line_of("timeout"),
            node=nd.name,
            message=(
                f"timeout={nd.data.get('timeout')} 写在没有 next 的节点上：timeout 管的是「本节点等 next 命中」的耐心，"
                "这里一个 next 都没有，字段完全不起作用。"
            ),
            suggestion="删掉这个 timeout；想限制这一步的识别时长，要改指向它的父节点的 timeout。",
        )]
    if not ctx.inbound.get(nd.name):
        return []
    return [Issue(
        level="P2",
        code="TIMEOUT_ON_CHILD",
        file=nd.file,
        line=nd.line_of("timeout"),
        node=nd.name,
        message=(
            f"timeout={nd.data.get('timeout')} 语义错位：它限的是「本节点等 {nxt[0]} 命中的时间」，"
            "不是「本节点自己这一步最多等多久」。按后者写的意图，这个值实际没管到你要的地方。"
        ),
        suggestion=(
            "把时长搬到「上一步」的 timeout 上（即你真正想限制等待的那个节点，"
            + "/".join(sorted(set(ctx.inbound[nd.name]))[:2])
            + "）；本节点若确实想表达「等下一步的耐心」才保留。"
        ),
    )]


def check_next_missing(ctx: Context, nd: Node) -> list:
    out = []
    for key, tgt in nd.next_list():
        if not ctx.exists(tgt):
            near = _near_names(tgt, ctx.nodes)
            hint = f"；最接近的是 {near}" if near else ""
            out.append(Issue(
                level="P2",
                code="NEXT_MISSING",
                file=nd.file,
                line=nd.line_of(key),
                node=nd.name,
                message=f"{key} 里的「{tgt}」在全部 pipeline 文件里都不存在，跑到这一步直接失败{hint}。",
                suggestion=f"改成真实存在的节点名（或把「{tgt}」补进 pipeline）；改名时记得全局搜一遍引用。",
            ))
    return out


def _near_names(name: str, pool, limit: int = 3) -> str:
    """给个粗略的近似名提示：共同前缀越长越靠前。"""
    scored = []
    for cand in pool:
        if cand == name:
            continue
        common = 0
        for a, b in zip(name, cand):
            if a != b:
                break
            common += 1
        if common >= 2:
            scored.append((common, cand))
    scored.sort(reverse=True)
    return "、".join(f"「{c}」" for _, c in scored[:limit])


def check_template(nd: Node, ctx: Context) -> list:
    if nd.recognition() != "TemplateMatch":
        return []
    tpl = nd.data.get("template")
    items = [tpl] if isinstance(tpl, str) else (tpl if isinstance(tpl, list) else [])
    if not items:
        return [Issue(
            level="P2",
            code="TEMPLATE_MISSING",
            file=nd.file,
            line=nd.line,
            node=nd.name,
            message="recognition 是 TemplateMatch 但没写 template，框架会直接报错/永不命中。",
            suggestion="补上模板文件名（相对 resource/image/），或改用 OCR/DirectHit。",
        )]
    out = []
    for item in items:
        if not isinstance(item, str):
            continue
        rel = item.replace("\\", "/").lstrip("./")
        candidates = [ctx.image_dir / rel, ctx.image_dir.parent / rel]
        if not any(c.exists() for c in candidates):
            out.append(Issue(
                level="P2",
                code="TEMPLATE_MISSING",
                file=nd.file,
                line=nd.line_of("template"),
                node=nd.name,
                message=f"模板文件「{item}」在 {ctx.image_dir.relative_to(ROOT).as_posix()}/ 下不存在，这个节点永远不会命中。",
                suggestion="用 tools/crop.py 重新截模板并放到 image/ 下，或把文件名改成已存在的（注意大小写）。",
            ))
    return out


def check_roi(nd: Node) -> list:
    roi = nd.roi()
    if roi is None:
        return []
    try:
        x, y, w, h = [float(v) for v in roi]
    except (TypeError, ValueError):
        return [Issue(
            level="P2", code="ROI_BAD", file=nd.file, line=nd.line_of("roi"), node=nd.name,
            message=f"roi={roi} 不是 4 个数字 [x,y,w,h]。",
            suggestion="改成 [x, y, w, h] 四个整数（720x1280 竖屏坐标系）。",
        )]
    problems = []
    if w <= 0 or h <= 0:
        problems.append("宽/高 <= 0")
    if x < 0 or y < 0:
        problems.append("x/y 为负")
    if x + w > SCREEN_W:
        problems.append(f"右边 {x + w:.0f} > {SCREEN_W}")
    if y + h > SCREEN_H:
        problems.append(f"下边 {y + h:.0f} > {SCREEN_H}")
    if not problems:
        return []
    return [Issue(
        level="P2",
        code="ROI_OUT_OF_BOUNDS",
        file=nd.file,
        line=nd.line_of("roi"),
        node=nd.name,
        message=f"roi={roi} 越界（{'；'.join(problems)}），超出部分永远识别不到。",
        suggestion=f"收进 {SCREEN_W}x{SCREEN_H} 内；整屏就用 [0,0,720,1280]。",
    )]


def check_target_bounds(nd: Node) -> list:
    box = nd.target_box()
    if not box:
        return []
    x, y, w, h = box
    if x < 0 or y < 0 or x + max(w, 1) > SCREEN_W or y + max(h, 1) > SCREEN_H:
        return [Issue(
            level="P2",
            code="TARGET_OUT_OF_BOUNDS",
            file=nd.file,
            line=nd.line_of("target"),
            node=nd.name,
            message=f"target={[int(v) for v in box]} 中心点不在 {SCREEN_W}x{SCREEN_H} 屏内，点了等于没点。",
            suggestion="核对坐标（720x1280 竖屏）；w/h 一般写 2（点中心）。",
        )]
    return []


def check_node_hygiene(nd: Node, ctx: Context) -> list:
    out = []
    rec, act = nd.recognition(), nd.action()

    if rec not in KNOWN_RECOGNITION:
        out.append(Issue(
            level="P2", code="UNKNOWN_RECOGNITION", file=nd.file, line=nd.line_of("recognition"),
            node=nd.name, message=f"recognition=\"{rec}\" 不是 MaaFramework v5 认识的识别类型。",
            suggestion=f"改成 {sorted(KNOWN_RECOGNITION)} 之一；拼错会导致节点永不命中。",
        ))
    if act not in KNOWN_ACTION:
        out.append(Issue(
            level="P2", code="UNKNOWN_ACTION", file=nd.file, line=nd.line_of("action"),
            node=nd.name, message=f"action=\"{act}\" 不是 MaaFramework v5 认识的动作类型。",
            suggestion=f"改成 {sorted(KNOWN_ACTION)} 之一。",
        ))
    if rec == "DirectHit" and nd.expected_list():
        out.append(Issue(
            level="P2", code="EXPECTED_ON_DIRECTHIT", file=nd.file, line=nd.line_of("expected"),
            node=nd.name, message="recognition 是 DirectHit（不做识别），expected 不会被用到——这段关键词是摆设，容易让人误以为有保护。",
            suggestion="要么把 recognition 改成 OCR（真识别），要么删掉 expected 并改用 TemplateMatch 兜底。",
        ))
    if "template" in nd.data and rec != "TemplateMatch":
        out.append(Issue(
            level="P2", code="TEMPLATE_ON_OTHER_RECO", file=nd.file, line=nd.line_of("template"),
            node=nd.name, message=f"写了 template 但 recognition={rec}，模板不会被加载。",
            suggestion="把 recognition 改成 TemplateMatch，或删掉 template。",
        ))
    if rec == "DirectHit" and act == "Click" and nd.target_box() is None:
        out.append(Issue(
            level="P2", code="DIRECTHIT_NO_TARGET", file=nd.file, line=nd.line,
            node=nd.name, message="DirectHit + Click 但没给 target：这一下点不到任何地方。",
            suggestion="补 target: [x, y, 2, 2]（屏幕绝对坐标）。",
        ))
    if rec == "OCR" and not nd.expected_list():
        # 被脚本直接 post_task / run_recognition 的节点（如 Agent_OCR）靠 override 传 roi，
        # expected 为空是设计如此，不报。
        if nd.name not in ctx.script_mentions:
            out.append(Issue(
                level="P2", code="EMPTY_EXPECTED", file=nd.file, line=nd.line_of("recognition"),
                node=nd.name, message="recognition 是 OCR 但没有 expected 关键词：等于无条件命中。",
                suggestion="补 expected（至少一个稳定关键词），否则这个节点会抢在别人前面命中。",
            ))
    if rec == "OCR":
        short = [w for w in nd.expected_list() if len(w) <= 1]
        if short:
            out.append(Issue(
                level="P2", code="SHORT_EXPECTED", file=nd.file, line=nd.line_of("expected"),
                node=nd.name, message=f"expected 里有单字关键词 {short}，全屏 OCR 下极易误命中到别的按钮上。",
                suggestion="删掉单字项，或配合 roi 收窄到该按钮所在区域。",
            ))
    # 自环没设 max_hit
    nxt = [t for _, t in nd.next_list() if t == nd.name]
    if nxt and "max_hit" not in nd.data:
        out.append(Issue(
            level="P2", code="SELF_LOOP_NO_MAXHIT", file=nd.file, line=nd.line_of("next"),
            node=nd.name, message="next 指向自己但没设 max_hit：界面没变化时会无限重试到超时。",
            suggestion="加 max_hit（3~5），并配 on_error 跳出。",
        ))
    # 数值字段
    for key, lo, hi in (("threshold", 0.0, 1.0), ("timeout", 0, 600000), ("max_hit", 1, 10000)):
        if key in nd.data:
            val = nd.data.get(key)
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                out.append(Issue(
                    level="P2", code="BAD_VALUE", file=nd.file, line=nd.line_of(key),
                    node=nd.name, message=f"{key}={val!r} 不是数字。",
                    suggestion=f"改成数字（{key} 期望范围 {lo}~{hi}）。",
                ))
            elif not (lo <= float(val) <= hi):
                out.append(Issue(
                    level="P2", code="BAD_VALUE", file=nd.file, line=nd.line_of(key),
                    node=nd.name, message=f"{key}={val} 超出合理范围 {lo}~{hi}。",
                    suggestion="核对单位（timeout 是毫秒）并改成合理值。",
                ))
    return out


def compute_reachability(ctx: Context):
    """返回 (可达集合, 每个不可达节点的原因)。"""
    seen = set()
    queue = [e for e in ctx.entries if e in ctx.nodes]
    for e in queue:
        seen.add(e)
    while queue:
        cur = queue.pop()
        for _, tgt in ctx.nodes[cur].next_list():
            if tgt in ctx.nodes and tgt not in seen:
                seen.add(tgt)
                queue.append(tgt)
    reasons = {}
    for nd in ctx.node_list:
        if nd.name in seen:
            continue
        if ctx.script_mentions and nd.name in ctx.script_mentions:
            continue                      # 脚本直接 post_task 的，算入口
        inbound = ctx.inbound.get(nd.name, [])
        if not inbound:
            reasons[nd.name] = "没有任何节点指向它（孤立）"
        else:
            reasons[nd.name] = "只被同样不可达的节点指向：" + "、".join(inbound[:3])
    return seen, reasons


def check_unreachable(ctx: Context, reasons: dict) -> list:
    out = []
    for name, why in reasons.items():
        nd = ctx.nodes[name]
        out.append(Issue(
            level="P2", code="UNREACHABLE", file=nd.file, line=nd.line,
            node=name, message=f"死节点：{why}，也不是 interface.json 的任务入口——写了但永远不会跑到。",
            suggestion="删掉，或补一条从入口/兜底节点指向它的 next；如果是给脚本单独 post_task 用的，在脚本里引用或在 doc 写清用途。",
        ))
    return out


def check_entries(ctx: Context) -> list:
    out = []
    for entry in ctx.entries:
        if not ctx.exists(entry):
            out.append(Issue(
                level="P2", code="ENTRY_MISSING", file=ctx.entry_source, line=0,
                node=entry, message=f"{ctx.entry_source} 里的任务入口「{entry}」在 pipeline 里不存在，任务一启动就失败。",
                suggestion="核对任务名与节点名（繁简/下划线）；改过节点名就把 interface.json 一起改。",
            ))
    return out


# ---------------------------------------------------------------- 入口 / 脚本引用

def load_entries(interface_path: Path, extra: list):
    entries, source = [], "interface.json"
    if interface_path.exists():
        try:
            data = json.loads(interface_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"!! 读不了 {interface_path}：{exc}", file=sys.stderr)
            data = {}
        for task in data.get("task", []) or []:
            if isinstance(task, dict) and isinstance(task.get("entry"), str):
                entries.append(task["entry"])
        source = str(interface_path.name)
    entries.extend(extra)
    # 去重保序
    seen, out = set(), []
    for e in entries:
        if e not in seen:
            seen.add(e)
            out.append(e)
    return out, source


def collect_script_mentions(names: set) -> set:
    texts = []
    for rel in SCRIPT_SCAN_DIRS:
        base = ROOT / rel
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if p.suffix not in (".py", ".json"):
                continue
            if "pipeline" in p.parts:
                continue
            try:
                texts.append(p.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                continue
    blob = "\n".join(texts)
    return {n for n in names if n and n in blob}


# ---------------------------------------------------------------- 主流程

def run(args) -> int:
    pipeline_dir = Path(args.dir).resolve() if args.dir else DEFAULT_PIPELINE
    if not pipeline_dir.is_dir():
        print(f"!! 找不到 pipeline 目录：{pipeline_dir}", file=sys.stderr)
        return 2

    interface_path = Path(args.interface).resolve() if args.interface else DEFAULT_INTERFACE
    image_dir = Path(args.image_dir).resolve() if args.image_dir else DEFAULT_IMAGE_DIR

    entries, entry_source = load_entries(interface_path, args.entry or [])

    paths = sorted(pipeline_dir.glob("*.json"))
    # 万一有人把 interface.json 放进 pipeline 目录，它不是 pipeline，跳过
    paths = [p for p in paths if p.name.lower() != "interface.json"]
    if args.file:
        wanted = {w.lower() for w in args.file}
        paths = [p for p in paths if p.name.lower() in wanted or p.stem.lower() in wanted]
    if not paths:
        print(f"!! {pipeline_dir} 下没有 .json", file=sys.stderr)
        return 2

    files = [load_pipeline_file(p) for p in paths]
    names = set()
    for f in files:
        for nd in f.nodes:
            names.add(nd.name)
    mentions = set() if args.no_script_scan else collect_script_mentions(names)

    ctx = Context(files, entries, entry_source, image_dir, mentions)

    issues: list = []
    for f in files:
        issues += check_file_syntax(f)
        if f.error:
            continue
        issues += check_duplicate_keys(f)
    for nd in ctx.node_list:
        issues += check_gem_text(nd)
        issues += check_gem_action(nd)
        issues += check_confirm_mixed(nd)
        issues += check_blind_click(nd)
        issues += check_consume_confirm(nd)
        issues += check_item_recovery(nd)
        issues += check_timeout_position(nd, ctx)
        issues += check_next_missing(ctx, nd)
        issues += check_template(nd, ctx)
        issues += check_roi(nd)
        issues += check_target_bounds(nd)
        issues += check_node_hygiene(nd, ctx)
    issues += check_next_to_spend(ctx)

    _, dead_reasons = compute_reachability(ctx)
    # 只查部分文件时，可达性只在被扫的这几个文件里算，报死节点会误导，直接闭嘴
    if not args.no_dead and not args.file:
        issues += check_unreachable(ctx, dead_reasons)
    issues += check_entries(ctx)

    if args.ignore_code:
        ig = {c.upper() for c in args.ignore_code}
        issues = [i for i in issues if i.code not in ig]

    # rank: P0 最严重 = 0；--min-level P1 表示「P0 和 P1 都要」（>= 严重度门槛）
    keep = {lv for lv in LEVELS if LEVEL_RANK[lv] <= LEVEL_RANK[args.min_level]}
    issues = [i for i in issues if i.level in keep]

    issues.sort(key=lambda i: (LEVEL_RANK[i.level], i.file, i.line, i.code, i.node))

    counts = {lv: sum(1 for i in issues if i.level == lv) for lv in LEVELS}
    dead = [(name, why) for name, why in dead_reasons.items()]

    if args.json:
        _print_json(ctx, issues, counts, dead, args)
    else:
        _print_text(ctx, issues, counts, dead, args)

    fail_levels = {lv for lv in LEVELS if LEVEL_RANK[lv] <= LEVEL_RANK[args.fail_on]}
    failing = sum(1 for i in issues if i.level in fail_levels)
    return 1 if failing else 0


def _print_text(ctx: Context, issues: list, counts: dict, dead: list, args) -> None:
    total_nodes = len(ctx.node_list)
    print(f"pipeline 目录：{_rel(Path(args.dir) if args.dir else DEFAULT_PIPELINE, directory=True)}")
    print(f"扫描文件：{len(ctx.files)} 个，节点：{total_nodes} 个，入口：{len(ctx.entries)} 个（{ctx.entry_source}）")
    print()
    if not issues and not dead:
        print("✅ 干净：没有发现问题。")
        return
    for lv in LEVELS:
        group = [i for i in issues if i.level == lv]
        if lv not in {x for x in LEVELS if LEVEL_RANK[x] <= LEVEL_RANK[args.min_level]}:
            continue
        print("=" * 78)
        print(f"{LEVEL_TITLE[lv]}  ——  {len(group)} 条")
        print("=" * 78)
        if not group:
            print("（无）")
            print()
            continue
        for i in group:
            mark = {"P0": "❌", "P1": "⚠️ ", "P2": "·"}[i.level]
            tag = {"guard": " [防护性?]", "blocking": " [阻塞]"}.get(i.tag, "")
            print(f"{mark} {i.where()}  {i.code}{tag}")
            print(f"    说明：{i.message}")
            print(f"    建议：{i.suggestion}")
        print()

    if dead and not args.no_dead:
        print("=" * 78)
        print(f"死节点（不可达）  ——  {len(dead)} 个")
        print("=" * 78)
        for name, why in sorted(dead, key=lambda x: (ctx.nodes[x[0]].file, ctx.nodes[x[0]].line)):
            nd = ctx.nodes[name]
            print(f"· {nd.file}:{nd.line}  {name}")
            print(f"    原因：{why}")
            print()

    guard_n = sum(1 for i in issues if i.tag == "guard")
    print("-" * 78)
    hint = f"（其中 P0 里有 {guard_n} 条是疑似防护性文案，需要人工确认一下）" if guard_n else ""
    print(f"合计：P0 {counts['P0']} 条 / P1 {counts['P1']} 条 / P2 {counts['P2']} 条，死节点 {len(dead)} 个{hint}")
    print("退出码：发现问题 -> 1，干净 -> 0（便于接 CI / 启动自检）")


def _rel(p: Path, directory: bool = False) -> str:
    try:
        p = Path(p)
        if not p.is_absolute():
            p = ROOT / p
        return p.resolve().relative_to(ROOT).as_posix() + ("/" if directory else "")
    except (ValueError, OSError):
        return str(p)


def _print_json(ctx: Context, issues: list, counts: dict, dead: list, args) -> None:
    payload = {
        "root": str(ROOT),
        "pipeline_dir": _rel(Path(args.dir) if args.dir else DEFAULT_PIPELINE, directory=True),
        "interface": ctx.entry_source,
        "entries": ctx.entries,
        "files": [
            {"file": f.rel, "nodes": len(f.nodes), "error": f.error or None} for f in ctx.files
        ],
        "stats": {
            "files": len(ctx.files),
            "nodes": len(ctx.node_list),
            "counts": counts,
            "total": len(issues),
            "dead_nodes": len(dead),
            "guard_tagged": sum(1 for i in issues if i.tag == "guard"),
        },
        "issues": [i.as_dict() for i in issues],
        "dead_nodes": [
            {
                "node": name,
                "file": ctx.nodes[name].file,
                "line": ctx.nodes[name].line,
                "reason": why,
            }
            for name, why in sorted(dead, key=lambda x: (ctx.nodes[x[0]].file, ctx.nodes[x[0]].line))
        ],
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass

    ap = argparse.ArgumentParser(
        description="MaaFramework pipeline 静态检查：揪出会花宝石 / 会点错的节点（只读，不改文件）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python tools/check_pipeline.py\n"
            "  python tools/check_pipeline.py --json > _debug/lint.json\n"
            "  python tools/check_pipeline.py --min-level P1 --ignore-code TIMEOUT_ON_CHILD\n"
        ),
    )
    ap.add_argument("--dir", default=None, help="pipeline 目录（默认 MaaUma/assets/resource/pipeline）")
    ap.add_argument("--interface", default=None, help="interface.json（用来取任务入口，默认 MaaUma/assets/interface.json）")
    ap.add_argument("--image-dir", default=None, help="模板图目录（默认 MaaUma/assets/resource/image）")
    ap.add_argument("--entry", action="append", help="额外入口节点名（可重复）")
    ap.add_argument("--file", action="append", help="只查指定文件名（可重复，如 --file home.json）")
    ap.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    ap.add_argument("--min-level", choices=LEVELS, default="P2", help="只输出该等级及以上（默认 P2=全部）")
    ap.add_argument("--fail-on", choices=LEVELS, default="P2", help="出现该等级及以上问题时退出码 1（默认 P2）")
    ap.add_argument("--ignore-code", action="append", help="忽略某检查码（可重复）")
    ap.add_argument("--no-script-scan", action="store_true", help="不扫脚本引用（所有无人指向的节点都算死节点）")
    ap.add_argument("--no-dead", action="store_true", help="不报死节点")
    ap.add_argument("--dead", action="store_true", help="只列死节点（屏蔽其它检查，方便单独看可达性）")
    args = ap.parse_args(argv)

    if getattr(args, "dead", False):
        args.ignore_code = (args.ignore_code or []) + ["GEM_TEXT", "GEM_ACTION", "CONFIRM_MIXED",
                                                      "BLIND_COORD", "BLIND_DANGER_BAND",
                                                      "CONSUME_CONFIRM", "ITEM_RECOVERY",
                                                      "NEXT_TO_SPEND", "TIMEOUT_ON_CHILD",
                                                      "NEXT_MISSING", "TEMPLATE_MISSING",
                                                      "ROI_OUT_OF_BOUNDS", "TARGET_OUT_OF_BOUNDS",
                                                      "UNKNOWN_RECOGNITION", "UNKNOWN_ACTION",
                                                      "DIRECTHIT_NO_TARGET", "EMPTY_EXPECTED",
                                                      "SHORT_EXPECTED", "SELF_LOOP_NO_MAXHIT",
                                                      "BAD_VALUE", "DUPLICATE_KEY", "JSON_ERROR"]
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
