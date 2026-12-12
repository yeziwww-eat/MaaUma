"""每日挑战的内容读取，不负责判屏，也不操作设备。

调用方必须先用模板及ROI确认页面身份，再传同一帧的OCR。
2026-12-02实机：挑战入口左卡3/3、右卡1/1；详情有一併參賽ON。
票数被OCR成313、开关只剩ON等情况一律未知，不能猜后点击参赛。
"""
from __future__ import annotations

import math
import re
import unicodedata

try:
    from .daily_race_plan import NeedsReview
except ImportError:
    from daily_race_plan import NeedsReview


def _text(block: dict) -> str:
    return "".join(unicodedata.normalize("NFKC", str(block.get("text") or "")).split()).upper()


def _inside(block: dict, roi: tuple[int, int, int, int], minimum: float = .8) -> bool:
    try:
        box = block["box"]
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            return False
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in box):
            return False
        x, y, width, height = box
        score = block.get("score")
        if type(score) not in (int, float) or not minimum <= score <= 1:
            return False
        left, top, right, bottom = roi
        return (width > 0 and height > 0
                and left <= x and top <= y
                and x + width <= right and y + height <= bottom)
    except (KeyError, TypeError, ValueError):
        return False


# 卡片 ROI 与该卡唯一合法的上限；daily 必须 3，legend 必须 1。
HUB_TICKET_REGIONS = {"daily": ((250, 810, 350, 880), 3),
                      "legend": ((550, 810, 650, 880), 1)}


def read_hub_fraction(blocks: list[dict], kind: str) -> tuple[int, int]:
    """只读已确认卡片上唯一的显式 N/M，原样交回 (当前, 上限)；不猜、不补。

    与 read_hub_tickets 同一把尺子：ROI 内含、score>=0.8、完整斜杠正则、必须唯一。
    区别只是把上限也交回，供「多尺度一致」判据核对上限是否被读花。
    """
    if kind not in HUB_TICKET_REGIONS:
        raise NeedsReview("未知票券类型")
    roi, _ = HUB_TICKET_REGIONS[kind]
    if type(blocks) is not list:
        raise NeedsReview("识别结果必须为列表，禁止猜测内容")
    values = []
    for block in blocks:
        if not isinstance(block, dict) or not _inside(block, roi):
            continue
        match = re.fullmatch(r"(0|[1-9][0-9]?)/([1-9][0-9]?)", _text(block))
        if match:
            values.append(tuple(map(int, match.groups())))
    if len(values) != 1:
        raise NeedsReview("票数未能唯一识别，禁止猜测剩余次数")
    return values[0]


def read_hub_tickets(blocks: list[dict], kind: str) -> int:
    """只读已确认每日挑战入口卡片上的票数；未知/重复/上限变化须核实。"""
    current, maximum = read_hub_fraction(blocks, kind)
    if maximum != HUB_TICKET_REGIONS[kind][1] or not 0 <= current <= maximum:
        raise NeedsReview("票券上限或数量变化，先核实游戏规则")
    return current


def read_batch_mode(blocks: list[dict]) -> bool:
    """只认完整的一并参赛标签；返回True为批量，False为单场。"""
    if type(blocks) is not list:
        raise NeedsReview("识别结果必须为列表，禁止猜测内容")
    values = []
    for block in blocks:
        if not isinstance(block, dict) or not _inside(block, (250, 1040, 470, 1130)):
            continue
        match = re.fullmatch(r"(?:一併參賽|一并参赛):(ON|OFF)", _text(block))
        if match:
            values.append(match.group(1) == "ON")
    if len(values) != 1:
        raise NeedsReview("未能唯一识别一并参赛开关，不点击参赛")
    return values[0]
