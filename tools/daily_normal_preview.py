"""Bounded Moonlight NORMAL navigation from home to the ticket confirmation."""
from dataclasses import asdict
import json
from pathlib import Path

import numpy as np
from PIL import Image

from bounded_daily_session import NormalDetailRequest
from bounded_catalog_session import sha
from daily_catalog_checkpoint import locate_difficulty_card, read_normal_entry
from daily_final_confirmation import inspect_confirmation
from daily_home_start import verify_home_start
from daily_race_entry_ocr import read_daily_hub_entry, read_moonlight_entry, read_race_hub_entry
from daily_race_plan import (FIRST_CARD_POINT, SELECTION_DECIDE_POINT, NeedsReview)
from daily_race_vision import identify
from race_character_filter import (APPLY_INTENT_POINT, FILTER_CELLS, FILTER_INTENT_POINT,
                                   SETTINGS_INTENT_POINT, filter_race_characters,
                                   read_filter_options, read_race_requirements, verify_first_candidate)
from story_catalog_ocr import line_text
from task_click_chain import run_click_chain

REQUIREMENTS = dict(ground="草地", distance="一哩", text="京都草地1600m(一哩)順·外")
SETTINGS_ROI = (250,32,220,66)
FILTER_ROI = (460,105,145,54)
SORT_LABELS = ("評價", "技能數", "場地資質", "距離資質", "腳質資質",
               "速度", "持久力", "力量", "意志力", "智力", "粉絲數",
               "培育完成時間", "培育完成順序", "培育完成日期", "登錄順序")
HOME_ACTIONS = ("home-race", "race-daily", "daily-events", "moonlight")


class NormalPreviewRequest(NormalDetailRequest):
    """One home-to-confirmation run with no production batch or submit permission."""

    def __init__(self, path, catalog, *, previous=None, hub_report=None):
        super().__init__(path, catalog)
        self.previous = None
        self.hub_report = None
        self.resume_sources = {}
        if hub_report is not None:
            if previous is not None:
                raise NeedsReview("NORMAL 预览续接来源必须唯一")
            self._bind_hub_report(hub_report)
        if previous is None:
            return
        previous = Path(previous).resolve()
        root = previous.parent
        request = super().read()
        result = json.loads(previous.read_bytes())
        events = root / "events.jsonl"
        rows = [json.loads(line) for line in events.read_bytes().splitlines()]
        attempts = [row for row in rows if row["event"] == "input_intent"]
        receipts = [row for row in rows if row["event"] == "native_input_receipt"]
        returned = [row for row in rows if row["event"] == "input_returned"]
        last_frame = Path(result["frame"]).resolve()
        if (previous.name != "result.json" or root.parent != self.path.parent / request["operation_id"]
                or result.get("request_id") != request["operation_id"]
                or result.get("can_submit") is not False or result.get("status") != "needs_review"
                or type(result.get("hub_tickets")) is not int or not 1 <= result["hub_tickets"] <= 3
                or [row["action"]["key"] for row in attempts][-1:] != ["normal-entry"]
                or any(row["action"]["key"].startswith(("filter:", "selection:")) for row in attempts)
                or [r["action"] for r in attempts] != [r["action"] for r in returned]
                or [r["action"] for r in attempts] != [r["action"] for r in receipts if r["succeeded"]]
                or rows[-1]["event"] != "lease_released" or not last_frame.is_relative_to(root)
                or not any(r["event"] == "frame" and Path(r["path"]) == last_frame
                           and r["sha256"] == result["frame_sha256"] for r in rows)):
            raise NeedsReview("旧预览未在候选阶段干净释放，拒绝重新导航")
        self.resume_sources = {previous: sha(previous), events: sha(events), last_frame: result["frame_sha256"]}
        self.previous = result

    def _bind_hub_report(self, path):
        path = Path(path).resolve()
        request = super().read()
        result = json.loads(path.read_bytes())
        frame = Path(result["frame"]).resolve()
        events = path.parent / "events.jsonl"
        rows = [json.loads(line) for line in events.read_bytes().splitlines()]
        action_rows = [row for row in rows if "action" in row]
        expected_events = ("input_intent", "input_permit", "native_input_started",
                           "native_input_receipt", "input_returned")
        if (path.name != "observation.json" or path.parent.parent != self.path.parent / request["operation_id"]
                or result.get("request_id") != request["operation_id"] or result.get("day") != request["day"]
                or result.get("sid") != "daily_hub" or result.get("hub_tickets") != 3
                or not rows or rows[-1]["event"] != "lease_released"
                or frame.parent != path.parent or sha(frame) != result["sha256"]
                or not any(row["event"] == "frame" and row["path"] == str(frame)
                           and row["sha256"] == result["sha256"] for row in rows)
                or [row["event"] for row in action_rows] != list(expected_events) * 2
                or any(row["action"]["key"] != key or row["action"]["request_id"] != request["operation_id"]
                       or (row["event"] == "native_input_receipt" and row.get("succeeded") is not True)
                       for key, segment in zip(HOME_ACTIONS, (action_rows[:5], action_rows[5:]))
                       for row in segment)):
            raise NeedsReview("每日大厅原导航未完成或回执不匹配")
        self.resume_sources = {path: sha(path), events: sha(events), frame: result["sha256"]}
        self.hub_report = result

    def read(self):
        if any(sha(path) != digest for path, digest in self.resume_sources.items()):
            raise NeedsReview("候选阶段续接的原始证据发生变化")
        return super().read()


def text_at(read, frame, roi):
    return line_text(read(frame, roi, scale=3), roi)


def race_requirements(read, frame):
    roi = (28, 104, 343, 45)
    blocks = read(frame, roi, scale=4)
    accepted = (REQUIREMENTS["text"], "京都草地1600m(一哩)順-外")
    if line_text(blocks, roi) not in accepted:
        raise NeedsReview("月光賞 NORMAL 赛事栏未完整读到京都草地 1600m（一哩）")
    return dict(read_race_requirements(blocks), text=REQUIREMENTS["text"])


def selection_page(read, frame, blocks):
    return (text_at(read, frame, (92,65,235,42)) == "月光賞NORMAL"
            and text_at(read, frame, (303,1048,118,65)) == "決定"
            and text_at(read, frame, (35,1050,90,60)) == "返回"
            and race_requirements(read, frame) == REQUIREMENTS)


def list_scroll_top(frame):
    # The observed rail is x=698–702. Both the scroll thumb and track
    # survive OCR changes and avatar movements in the adjoining list.
    with Image.open(frame) as image:
        pixels = np.asarray(image.convert("RGB"))[628:1018, 698:703].astype(int)
    dark = ((pixels.max(axis=2) < 170) & (np.ptp(pixels, axis=2) < 55)).sum(axis=1) >= 3
    edges = np.flatnonzero(np.diff(np.r_[False, dark, False]))
    spans = [(int(start)+628, int(end)+628) for start, end in zip(edges[::2], edges[1::2])
             if end-start >= 60]
    if len(spans) != 1:
        raise NeedsReview("候选列表滚动条位置未核实")
    return 645 <= spans[0][0] <= 652


def first_card_selected(frame):
    # Bright lime selection marks sit outside the portrait in the card's bottom corners.
    with Image.open(frame) as image:
        pixels = np.asarray(image.convert("RGB")).astype(int)
    corners = (pixels[752:781,19:53], pixels[752:781,119:157])
    def mark(patch):
        red, green, blue = patch.transpose(2,0,1)
        return np.count_nonzero((green >= 170) & (green-red >= 30) & (red-blue >= 55) & (blue <= 95))
    return all(mark(patch) >= 35 for patch in corners)


def filter_tab(read, frame):
    return (text_at(read, frame, SETTINGS_ROI) == "顯示設定"
            and text_at(read, frame, FILTER_ROI) == "篩選")


def selected_aptitude(read, frame):
    from daily_catalog_checkpoint import _layout_identity

    root = Path(__file__).resolve().parents[1] / "_debug"
    references = {
        "A": (root / "daily-normal-detail/2026-12-07/0cab2bbd838944378a0d00cea5e7d5dd"
              / "5a3f2379b1234f529b17b80d9ceda071/entry-successor.png",
              "e368f01b91224acfd2551274b421a0482db6a0444d2348088802bf48dfa81987"),
        "S": (root / "daily-normal-preview/28bbb4b5e43746bf9dd9daffbc5c1323/2026-12-07"
              / "5ce8645e043e4df1bec1f725da0e82ca/45ac7cddc2174561b4621ee45a6dc70f/selected-1.png",
              "fc5b0c697a9e7e673b28c91d715f2ae3f8acb1a6437a886a70ae72cfaa656a46"),
    }
    lines = {}
    for label, y in (("草地", 194), ("一哩", 240)):
        roi = (454, y - 6, 128, 46)
        if line_text(read(frame, roi, scale=4), roi) != label:
            raise NeedsReview("所选候选的资质标签未核实：" + label)
        badge = (535, y, 45, 40)
        grades = [grade for grade, (ref, digest) in references.items()
                  if _layout_identity(frame, ref, digest, (badge,), grade)["page"] == grade]
        if len(grades) != 1:
            raise NeedsReview("所选候选的资质徽标未核实：" + label)
        lines[label] = grades[0]
    return lines


def center(block):
    x,y,w,h = block["box"]
    return [round(x+w/2), round(y+h/2)]


def verify_minus(frame):
    from daily_catalog_checkpoint import _layout_identity

    reference = Path(__file__).resolve().parents[1] / (
        "_debug/daily-normal-preview/6694d2fa5d034aefbbad5d5a81ce54bf/2026-12-07/"
        "703632d200d14c20a05a5678e5e40293/0373f1b606dc4c8d96c52f3cda18e5d8/confirmation-1.png")
    digest = "a6f16e91acbdb9ab3a3129c8e0cbc2058685fe061d296bb3914687de245b7df4"
    if _layout_identity(frame, reference, digest, ((155,606,86,84),), "minus")["page"] != "minus":
        raise NeedsReview("未核实可点击的减号")


def filter_point(nav, key):
    state = nav.read(nav.directory / "runner-filter/filter.json")
    last = state["actions"][-1]
    if (state["schema"] != "race_character_filter/2"
            or state["request_identity"] != "daily:" + nav.request["operation_id"]
            or state["requirements"] != REQUIREMENTS or state["phase"] != last["phase"]):
        raise NeedsReview("筛选意图缺少原赛事或原请求")
    phase = state["phase"]
    read, frame = nav.ocr_saved_frame, nav.latest
    if phase == "settings_intent":
        nav.read_preview_selection()
        if text_at(read, frame, (410,963,155,53)) not in SORT_LABELS:
            raise NeedsReview("候选页排序控件未核实")
        expected = list(SETTINGS_INTENT_POINT)
    elif phase == "filter_intent":
        if "filter:settings_intent" not in nav.issued or not filter_tab(read, frame):
            raise NeedsReview("筛选标签未在新设置帧上核实")
        expected = list(FILTER_INTENT_POINT)
    elif phase in ("toggle_intent", "apply_intent"):
        blocks = read(frame, (0,0,720,1280), scale=1)
        options = read_filter_options(frame, blocks, ocr_saved_frame=read)
        desired = {"草地","一哩"}
        if phase == "toggle_intent":
            pending = state["pending"]
            label = pending["label"]
            if pending["checked"] != (label in desired) or options[label]["checked"] == pending["checked"]:
                raise NeedsReview("筛选切换与当前状态或赛事要求不符")
            phase += ":" + label
            expected = list(FILTER_CELLS[label])
        else:
            if {label for label, option in options.items() if option["checked"]} != desired:
                raise NeedsReview("应用前未核实草地和一哩独占")
            expected = list(APPLY_INTENT_POINT)
    else:
        raise NeedsReview("未知筛选阶段")
    if key != "filter:" + phase or expected != last["point"]:
        raise NeedsReview("筛选动作不属于落盘意图")
    return expected


def preview_point(nav, key):
    frame, read = nav.latest, nav.ocr_saved_frame
    prerequisites = dict(zip((*HOME_ACTIONS[1:], "normal-detail", "normal-entry",
                              "filter:settings_intent", "filter:filter_intent",
                              "selection:first", "selection:decide"),
                             (*HOME_ACTIONS, "normal-detail", "normal-entry",
                              "filter:settings_intent", "filter:apply_intent", "selection:first")))
    previous = prerequisites.get(key)
    if previous is not None and previous not in nav.issued:
        raise NeedsReview("NORMAL 前序导航没有输入许可")
    if key == "home-race" and verify_home_start(frame, read):
        return "click", [541,1227]
    if key == "race-daily" and identify(frame)["sid"] == "race_hub":
        return "click", center(read_race_hub_entry(frame, ocr_saved_frame=read))
    if key == "daily-events" and identify(frame)["sid"] == "daily_hub":
        return "click", center(read_daily_hub_entry(frame, ocr_saved_frame=read))
    if key == "moonlight" and identify(frame)["sid"] == "daily_events":
        return "click", center(read_moonlight_entry(frame, ocr_saved_frame=read))
    if key == "normal-detail" or key in ("scroll-1", "scroll-2"):
        if "moonlight" not in nav.issued or "normal-detail" in nav.issued:
            raise NeedsReview("NORMAL 难度目录前序不符")
        page, block = locate_difficulty_card(frame, "NORMAL", read)
        if key == "normal-detail" and page == "moonlight_bottom" and block is not None:
            return "click", center(block)
        next_scroll = 1 + sum(k.startswith("scroll-") for k in nav.issued)
        if key == f"scroll-{next_scroll}" and page == "moonlight_top" and block is None:
            return "swipe", [650,970,650,650,600]
    if key == "normal-entry":
        _, block = read_normal_entry(frame, read)
        return "click", center(block)
    if key in ("quantity-3-to-2", "quantity-2-to-1"):
        current, prior = (3, "selection:decide") if key == "quantity-3-to-2" else (2, "quantity-3-to-2")
        if nav.normal_hub_report is None or prior not in nav.issued:
            raise NeedsReview("减号仅用于原 NORMAL 确认页的单场预览")
        values = inspect_confirmation(frame, ocr_saved_frame=read, allow_partial=True)
        if values.before != 3 or values.selected != current:
            raise NeedsReview("减号前票数或选定场次不符")
        verify_minus(frame)
        return "click", [197,648]
    if key.startswith("filter:"):
        return "click", filter_point(nav, key)
    if key.startswith("candidate-top-"):
        nav.read_preview_selection()
        next_scroll = 1 + sum(k.startswith("candidate-top-") for k in nav.issued)
        if ("filter:apply_intent" not in nav.issued or "selection:first" in nav.issued
                or key != f"candidate-top-{next_scroll}" or next_scroll > 3 or list_scroll_top(frame)):
            raise NeedsReview("候选列表滚动前状态不符")
        return "swipe", [640,680,640,874,400]
    if key in ("selection:first", "selection:decide"):
        chain = nav.chain(nav.directory / "selection-chain.json", "first-runner-and-decide")
        if chain["task_id"] != "daily:" + nav.request["operation_id"]:
            raise NeedsReview("选人意图不属于原 NORMAL 请求")
        nav.read_preview_selection(require_candidate=True)
        if not list_scroll_top(frame):
            raise NeedsReview("候选列表未在顶部")
        if key == "selection:decide":
            if not first_card_selected(frame):
                raise NeedsReview("首卡选中标记未核实")
            selected_aptitude(read, frame)
        return "click", list(FIRST_CARD_POINT) if key == "selection:first" else list(SELECTION_DECIDE_POINT)
    raise NeedsReview("当前画面未核实所请求的 NORMAL 导航动作")


def run_preview(nav, *, previous=None, adjust_to_one=True, holdings_max=3):
    from daily_race_probe import CONTENT_REGIONS, scaled_roi_reader
    from daily_race_content import read_hub_tickets
    from daily_race_navigate import observe_normal_detail

    directory, read = nav.directory, nav.ocr_saved_frame
    ready = nav.engine._wait_loading_ready
    result = dict(status="needs_review", race="moonlight", difficulty="normal", can_submit=False,
                  request_id=nav.request["operation_id"])

    def capture(label, check=lambda frame: True):
        for attempt in range(1, 4):
            frame = directory / f"{label}-{attempt}.png"
            if nav.shot(frame) is not True:
                raise NeedsReview("截图失败")
            result.update(frame=str(frame), frame_sha256=sha(frame))
            if check(frame):
                return frame
            if attempt < 3:
                nav.engine.stop_flag.wait(1)
        raise NeedsReview(label + " 的预期后继未核实")

    def move(key):
        kind, point = preview_point(nav, key)
        nav.normal_input(key, *point)

    def is_page(page):
        return lambda frame: identify(frame)["sid"] == page

    try:
        if previous is None:
            if nav.normal_hub_report is None:
                capture("home", lambda frame: verify_home_start(frame, read))
                move("home-race")
                capture("race-hub", is_page("race_hub"))
                move("race-daily")
            hub = capture("daily-hub", is_page("daily_hub"))
            read_daily_hub_entry(hub, ocr_saved_frame=read)
            tickets = read_hub_tickets(scaled_roi_reader(read)(hub, CONTENT_REGIONS["daily_hub"][0]), "daily")
            result["hub_tickets"] = tickets
            if nav.normal_hub_report is not None and tickets != nav.normal_hub_report["hub_tickets"]:
                raise NeedsReview("每日大厅票数自原回执后变化")
            if tickets == 0:
                raise NeedsReview("每日免费票为零")
            move("daily-events")
            capture("daily-events", is_page("daily_events"))
            move("moonlight")
            capture("difficulty", is_page("daily_difficulties"))

            detail = observe_normal_detail(nav)
            result.update(detail=detail)
            if detail["status"] != "observed":
                raise NeedsReview(detail.get("reason", "NORMAL 详情未核实"))
            move("normal-entry")
        else:
            tickets = previous["hub_tickets"]
            result.update(hub_tickets=tickets, detail=previous["detail"])
        capture("candidates", lambda frame: selection_page(read, frame, read(frame, (0,0,720,1280), scale=1)))
        def verify_candidates(frame, blocks):
            return selection_page(read, frame, blocks) and verify_first_candidate(frame, blocks)
        filtered = filter_race_characters(nav, directory / "runner-filter",
            request_identity="daily:" + nav.request["operation_id"], guard=nav.guard,
            wait_ready=ready, verify_candidates=verify_candidates,
            expected_requirements=REQUIREMENTS, verify_start=lambda p,b: selection_page(read,p,b),
            verify_filter_tab=lambda p,b: filter_tab(read,p),
            read_requirements=lambda frame: race_requirements(read, frame))
        result["filter"] = filtered
        for index in range(4):
            frame = capture(f"list-position-{index}")
            nav.read_preview_selection()
            if list_scroll_top(frame):
                break
            if index == 3:
                raise NeedsReview("三次候选滚动后仍未核实列表顶部")
            move(f"candidate-top-{index+1}")
        chosen = {}

        class Selection:
            def tap(self, x, y, wait):
                if (x,y) == FIRST_CARD_POINT:
                    capture("filtered")
                    nav.read_preview_selection(require_candidate=True)
                    return nav.normal_input("selection:first", x, y)
                if (x,y) != SELECTION_DECIDE_POINT:
                    raise NeedsReview("未知选人坐标")
                frame = capture("selected")
                nav.read_preview_selection(require_candidate=True)
                chosen.update(aptitude=selected_aptitude(read, frame), frame=str(frame), sha256=sha(frame))
                result["selected"] = chosen
                return nav.normal_input("selection:decide", x, y)

        def confirmation(_):
            frame = capture("confirmation", is_page("daily_batch_confirm"))
            values = inspect_confirmation(frame, ocr_saved_frame=read, holdings_max=holdings_max)
            result["confirmation"] = dict(ticket_type="每日竞赛免费票", **asdict(values))
            if values.before != tickets:
                raise NeedsReview("最终弹窗持有票数与本次大厅实读不符")
            return True

        def failed():
            raise NeedsReview("决定后未核实最终确认弹窗")

        run_click_chain(Selection(), task_id="daily:" + nav.request["operation_id"], start_check=lambda: True,
            segments=[("first-runner-and-decide",
                       [(*FIRST_CARD_POINT, 2),(*SELECTION_DECIDE_POINT, 2)], "final-confirmation")],
            checkpoint=confirmation, recover=lambda *_: None, restart_home=failed,
            journal=directory / "selection-chain.json", guard=nav.guard, wait_ready=ready)
        if nav.normal_hub_report is not None and adjust_to_one:
            for selected in (2, 1):
                move(f"quantity-{selected+1}-to-{selected}")
                frame = capture(f"confirmation-{selected}-races", is_page("daily_batch_confirm"))
                values = inspect_confirmation(frame, ocr_saved_frame=read, allow_partial=True)
                result["confirmation"] = dict(ticket_type="每日竞赛免费票", **asdict(values))
                if values.selected != selected or values.before != tickets:
                    raise NeedsReview("减号后场次或持票变化与预期不符")
        result["status"] = "observed"
    except (OSError, RuntimeError, ValueError) as exc:
        result.update(reason=str(exc))
        if nav.latest is not None:
            result.update(frame=str(nav.latest), frame_sha256=nav.latest_sha)
    return result
