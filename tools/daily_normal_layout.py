"""Moonlight NORMAL confirmation and settlement checks derived from the D3 saved frames."""
from pathlib import Path

try:
    from .daily_catalog_checkpoint import (TOP_REFERENCE, TOP_SHA, TOP_REGIONS, _layout_identity,
                                           verify_bottom, locate_difficulty_card)
    from .daily_final_confirmation import inspect_confirmation
    from .daily_post_submit_observation import CONNECTING
    from .daily_race_control_ocr import SETTLEMENT_CONTROLS
    from .daily_race_entry_ocr import _modal_guard
    from .daily_race_plan import NeedsReview
    from .daily_race_vision import identify, THRESHOLD
    from .story_catalog_ocr import line_text, normalized
except ImportError:
    from daily_catalog_checkpoint import (TOP_REFERENCE, TOP_SHA, TOP_REGIONS, _layout_identity,
                                          verify_bottom, locate_difficulty_card)
    from daily_final_confirmation import inspect_confirmation
    from daily_post_submit_observation import CONNECTING
    from daily_race_control_ocr import SETTLEMENT_CONTROLS
    from daily_race_entry_ocr import _modal_guard
    from daily_race_plan import NeedsReview
    from daily_race_vision import identify, THRESHOLD
    from story_catalog_ocr import line_text, normalized


D3 = Path(__file__).resolve().parents[1] / "_debug/daily-normal-experiment/2026-12-07"
ONE = D3 / "normal-one-ticket"
TWO = D3 / "normal-two-tickets/continue-confirmation"
CONFIRMATION_REGIONS = ((92, 65, 225, 40), (35, 109, 325, 31))
CONFIRMATION_SHA = "8ddf9f67948bf19e8a0c005a35b981d9deee1de4b4294db23f0b85a3a67da10c"
SUMMARY_LAYOUTS = {
    1: (ONE, "21e98af171e2b8c66393683afe91aa6dec95e87849ee2d1647605e9eb9efda0a",
        ((20, 518, 668, 83), (24, 617, 263, 132), (285, 574, 414, 220), (214, 1140, 291, 89))),
    2: (TWO, "d76bff8eeebd8461fbf4621a8ba9a71fba0ff1bffcaff26c5b44c591a3c2d39e",
        ((20, 518, 668, 83), (28, 617, 396, 128), (427, 574, 272, 220), (214, 1140, 291, 89))),
}
EMPTY_REFERENCE = TWO / "verified-return/after-sale_cancel.png"
EMPTY_SHA = "2e367fbc44f3a9044f0834ae8a3263a30a09fb5481ddec1295b7ee37f1c9e60e"
EMPTY_REGIONS = ((12, 11, 105, 31), (528, 8, 40, 32), (37, 635, 214, 119),
                 (39, 781, 212, 116), (13, 1042, 128, 80))
TRANSITION_SHA = "e9766789c57355304f4e0ab8feb6c5b1bea6ad24e1846dc4ceca5fc2e07de071"


def normal_cost(tickets):
    return {3: 1, 2: 2}.get(tickets)


def read_normal_confirmation(frame, read, tickets, *, selected):
    if tickets not in (2, 3):
        raise NeedsReview("NORMAL 确认缺少已取证的持票数量")
    values = inspect_confirmation(frame, ocr_saved_frame=read, allow_partial=tickets == 3,
                                  holdings_max=tickets)
    if (values.before, values.selected, values.cost, values.after) != (
            tickets, selected, selected, tickets - selected):
        raise NeedsReview("NORMAL 确认的持票、场次、消耗或余额不符")
    # The blurred race and course fields are static. Candidate art does not identify the race.
    _require_layout(frame, ONE / "pre-submit.png", CONFIRMATION_SHA,
                    CONFIRMATION_REGIONS, "NORMAL 确认背景")
    return values


def _require_layout(frame, reference, digest, regions, name):
    try:
        verified = _layout_identity(frame, reference, digest, regions, name)["page"] == name
    except (OSError, ValueError) as exc:
        raise NeedsReview(name + "的原帧来源不可核验") from exc
    if not verified:
        raise NeedsReview(name + "与原帧布局不符")


def read_normal_summary(frame, read, expected_count):
    if identify(frame)["sid"] != "daily_batch_summary" or expected_count not in SUMMARY_LAYOUTS:
        raise NeedsReview("未识别 NORMAL 参赛结果")
    root, digest, regions = SUMMARY_LAYOUTS[expected_count]
    _require_layout(frame, root / "first-readonly-successor/successor.png", digest, regions,
                    "NORMAL 参赛报酬")
    for roi in ((42, 695, 104, 46), (305, 695, 115, 46))[:expected_count]:
        amount = line_text(read(frame, roi, scale=3), roi).upper().replace("×", "X")
        if amount not in ("X2000", "2000"):
            raise NeedsReview("NORMAL 参赛报酬未实读到 2000")
    return expected_count


def verify_normal_summary_transition(frame, read):
    # D3 double-ticket animation showed a disabled 結束 button before 關閉.
    _require_layout(frame, TWO / "post-submit-002.png", TRANSITION_SHA,
                    ((278, 41, 165, 41), (20, 518, 668, 83), (28, 617, 396, 128),
                     (214, 1140, 291, 89)), "NORMAL 双票结果过渡")
    roi = SETTLEMENT_CONTROLS["summary_close"][1]
    if line_text(read(frame, roi, scale=4), roi) != "結束":
        raise NeedsReview("NORMAL 结果过渡按钮未核实")


# 2026-12-09 现场：第 1 名已 CLEAR 时单票结果页的名次報酬区是空白（12-08 参考帧里那 4 个占位格
# 与 1 个圆点当天不再出现），參賽報酬礼盒也整体重绘并有像素位移。两块都只是奖励外观：既不是
# 扣票证据，也不构成任何按钮许可，因此不参与布局判据，现场也不再去读它们——判据里不放诊断 OCR。
SINGLE_RESULT_STRUCTURE = ((20, 519, 667, 43), (275, 565, 172, 145), (24, 724, 661, 33),
                           (25, 924, 660, 30), (214, 1140, 291, 89))
SINGLE_RESULT_TEXTS = (((312, 523, 87, 37), 3, ("第1次",)),
                       ((23, 925, 104, 30), 3, ("名次報酬",)),
                       (SETTLEMENT_CONTROLS["summary_close"][1], 4, ("結束",)))


def verify_normal_single_result_transition(frame, read):
    """Recognize the first-place result with unpopulated rank rewards for observation only.

    只有结构与身份文字参与判定：标题条、第1次绿条、第1名勋章、名次/合计行、名次報酬标签行、
    結束按钮的布局，加上第1次、名次報酬、結束三条文字。奖励礼盒与名次報酬占位属于奖励外观，
    缺读或重绘都不算失败，也不为此多发一次 OCR。扣票仍须原赛后稳定汇总 + 大厅 2/3 实读。
    """
    _require_layout(
        frame, Path(__file__).resolve().parents[1] / (
            "_research/feature-evidence/d7-normal-single-result-20261208/single-result-transition.png"),
        "e855e64bdcbb08f2ae6384b9ae4011d6d7aac621c6573a4993162c381420fc65",
        SINGLE_RESULT_STRUCTURE, "NORMAL 单票结果过渡")
    evidence = {"page": "NORMAL 单票结果过渡", "role": "observation",
                "grant": {"tickets_debited": False, "control": None}, "texts": {}}
    for roi, scale, expected in SINGLE_RESULT_TEXTS:
        try:
            label = line_text(read(frame, roi, scale=scale), roi).upper().replace("×", "X")
        except (ValueError, TypeError, KeyError) as exc:
            raise NeedsReview("NORMAL 单票结果过渡文字未核实") from exc
        if label not in expected:
            raise NeedsReview("NORMAL 单票结果过渡文字未核实")
        evidence["texts"][str(roi)] = label
    return evidence


def verify_normal_post_submit(frame, read, page, count):
    if count == 1 and page == "unknown":
        verify_normal_single_result_transition(frame, read)
        return
    if count == 1 and page == "daily_batch_confirm":
        _require_layout(frame, ONE / "post-submit-001.png",
                        "a21f9c19eb93cbf67079880f50756282d801d3317751275da867dea565c956b0",
                        (*CONFIRMATION_REGIONS, (286, 390, 145, 45), (397, 794, 224, 78)),
                        "NORMAL 单票提交后弹窗")
        return
    if count == 2 and page == "unknown":
        connecting = (480, 45, 235, 60)
        if any(block.get("text") == "Connecting" for block in read(frame, connecting, scale=4)):
            _modal_guard(frame, read)
            for roi, label in ((connecting, "Connecting"), ((5, 5, 210, 45), "選擇參賽賽馬娘"),
                               ((100, 65, 265, 42), "月光賞NORMAL"),
                               ((30, 108, 360, 40), "京都草地1600m(一哩)順·外")):
                if line_text(read(frame, roi, scale=4), roi) != label:
                    raise NeedsReview("NORMAL Connecting 赛事身份未核实")
        else:
            verify_normal_summary_transition(frame, read)
        return
    raise NeedsReview("未识别原 NORMAL 提交的只读后继")


def read_normal_directory_back(frame, read, remaining):
    if remaining == 0:
        visual = identify(frame)
        if visual["sid"] == "daily_difficulties":
            # 彩色卡片必须同时符合零票目录固定锚点和月光賞顶部卡片。
            fixed_regions = (EMPTY_REGIONS[0], EMPTY_REGIONS[1], EMPTY_REGIONS[-1])
            _require_layout(frame, EMPTY_REFERENCE, EMPTY_SHA, fixed_regions, "NORMAL 零票目录")
            _require_layout(frame, TOP_REFERENCE, TOP_SHA, TOP_REGIONS, "NORMAL 月光賞顶部目录")
            # Now Loading at the bottom and Connecting at the top can leave the card anchors visible.
            for roi, scale in (((380, 1205, 227, 60), 3), (CONNECTING, 4)):
                words = "".join(normalized(block["text"]) for block in read(frame, roi, scale=scale)).casefold()
                if words == "now" or any(word in words for word in ("loading", "connecting", "連線中", "连线中")):
                    raise NeedsReview("NORMAL 零票目录仍在加载或连接，保留原意图")
        else:
            _require_layout(frame, EMPTY_REFERENCE, EMPTY_SHA, EMPTY_REGIONS, "NORMAL 零票目录")
            difficulty = next((row for row in visual["candidates"]
                               if row["sid"] == "daily_difficulties"), None)
            if visual["sid"] != "unknown" or difficulty is None or difficulty["score"] < THRESHOLD:
                raise NeedsReview("零票目录的原难度字形未核实")
        _modal_guard(frame, read)
        for roi, label in (((12, 6, 117, 41), "每日競賽"), ((612, 10, 68, 29), "0/3")):
            if line_text(read(frame, roi, scale=3), roi) != label:
                raise NeedsReview("零票目录标题或余额未核实")
    elif remaining == 2:
        page, _ = locate_difficulty_card(frame, "NORMAL", read)
        if page == "moonlight_bottom":
            verify_bottom(frame, read)
    else:
        raise NeedsReview("未知 NORMAL 赛后目录余额")
    _, roi, label = SETTLEMENT_CONTROLS["difficulty_back"]
    blocks = read(frame, roi, scale=4)
    if len(blocks) != 1 or line_text(blocks, roi) != label:
        raise NeedsReview("NORMAL 目录返回文字框未核实")
    return blocks[0]
