"""单次传奇目录滚动：持久意图、同请求只读恢复。仅由持锁父任务调用。"""
import json
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from daily_race_plan import NeedsReview, game_day
from legend_catalog_layout import read_legend_card_boxes
from legend_catalog_ocr import read_legend_catalog_controls
from legend_catalog_overlap import measure_legend_overlap
from task_click_chain import _write_journal

SCHEMA = "legend_catalog_scroll/1"
GESTURE = [680,850,680,750,850]


def _digest(frame):
    return sha256(Path(frame).read_bytes()).hexdigest()


def verify_legend_scroll_pair(before, after):
    """重算原图布局和相邻匹配；静止不是目录到底的证明。"""
    for page in (before,after):
        if _digest(page["frame"]) != page["sha256"]:
            raise ValueError("滚动取证原帧摘要变化")
        actual = read_legend_card_boxes(page["frame"])
        if json.loads(json.dumps(actual)) != json.loads(json.dumps(page["layout"])):
            raise ValueError("滚动取证布局与原帧不符")
    link = measure_legend_overlap(before["frame"],after["frame"])
    matches = [c for c in link["candidates"] if c["worst_mae"] <= 10]
    shifts = {c["first_row"]-c["second_row"] for c in matches}
    if len(shifts)!=1 or not shifts.issubset({0,1}):
        raise ValueError("滚动后继重叠缺失、反向或跨越范围")
    positions = []
    layouts = [{(c["row"],c["column"]):c["box"] for c in p["layout"]["cards"]}
               for p in (before,after)]
    for candidate in matches:
        for card in candidate["cards"]:
            col = card["column"]
            positions.append(layouts[0][candidate["first_row"],col][1]
                             -layouts[1][candidate["second_row"],col][1])
    if (not positions or min(positions)<-2 or max(positions)>220
            or max(positions)-min(positions)>4):
        raise ValueError("滚动方向、幅度或同排位移不一致")
    for page in (before,after):
        if _digest(page["frame"]) != page["sha256"]:
            raise ValueError("滚动原帧在配准期间变化")
    return dict(link=link,row_shift=next(iter(shifts)),displacement_px=positions,
                movement="stationary" if max(abs(v) for v in positions)<=2 else "forward",
                bottom_verified=False)


def advance_legend_catalog_once(nav, directory, *, journal, request_id, source_identity,
                                guard, wait_ready, clock=None, expected_before=None):
    """不拥有设备租约；父任务必须在guard中核实租约、来源及原未决保护。"""
    if any(type(v) is not str or not v.strip() for v in (request_id,source_identity)):
        raise NeedsReview("滚动请求和来源身份必须明确")
    directory,journal = Path(directory).resolve(),Path(journal).resolve()
    clock = clock or (lambda:datetime.now(timezone.utc))
    binding = dict(schema=SCHEMA,request_id=request_id,source_identity=source_identity,
                   directory=str(directory),gesture=GESTURE)
    if expected_before is not None:
        binding["predecessor"] = dict(frame=str(Path(expected_before["frame"]).resolve()),
                                     sha256=expected_before["sha256"])
    try:
        state = json.loads(journal.read_text(encoding="utf8"))
    except FileNotFoundError:
        state = dict(**binding,status="new",game_day=game_day(clock()))
    if (any(state.get(k)!=v for k,v in binding.items())
            or ("predecessor" in state and "predecessor" not in binding)):
        raise NeedsReview("滚动日志不属于原请求、来源或动作")
    if state.get("status")=="observed":
        return state
    if state.get("status") not in ("new","intent"):
        raise NeedsReview("滚动原请求待复核，不创建新输入")

    def save():
        journal.parent.mkdir(parents=True,exist_ok=True)
        _write_journal(journal,state)

    def ready():
        if game_day(clock()) != state["game_day"]:
            raise NeedsReview("目录滚动跨游戏日，不输入或重发")
        if guard() is not True:
            raise NeedsReview("父任务未明确允许目录滚动")
        wait_ready()
        if game_day(clock()) != state["game_day"] or guard() is not True:
            raise NeedsReview("等待后目录滚动门禁不符")

    def observe():
        ready()
        directory.mkdir(parents=True,exist_ok=True)
        frame = directory/("scroll-"+uuid4().hex+".png")
        if nav.shot(str(frame)) is not True:
            raise NeedsReview("目录滚动截图失败")
        digest = _digest(frame)
        controls = read_legend_catalog_controls(str(frame),ocr_saved_frame=nav.ocr_saved_frame)
        layout = read_legend_card_boxes(frame)
        if not layout["cards"] or _digest(frame)!=digest:
            raise ValueError("滚动目录布局为空或截图在读取期间变化")
        return dict(frame=str(frame),sha256=digest,controls=controls,layout=layout)

    if state["status"]=="new":
        try:
            before = observe()
            if expected_before is not None:
                continuity = verify_legend_scroll_pair(expected_before,before)
                expected_layout = json.loads(json.dumps(expected_before["layout"]))
                current_layout = json.loads(json.dumps(before["layout"]))
                expected_rows = {c["row"] for c in expected_layout["cards"]}
                matches = [c for c in continuity["link"]["candidates"] if c["worst_mae"]<=10]
                if (continuity["movement"]!="stationary" or expected_layout!=current_layout
                        or {(c["first_row"],c["second_row"]) for c in matches}
                           != {(row,row) for row in expected_rows}):
                    raise ValueError("新滚动起点与上一步全部行不连续")
        except ValueError as exc:
            raise NeedsReview("滚动前目录未核实") from exc
        state.update(status="intent",before=before)
        save()
        # 此后无论门禁、调用还是回执失败，下一次调用只能观察。
        ready()
        try:
            nav.swipe(*GESTURE[:4],ms=GESTURE[4])
        except Exception as exc:
            state["dispatch_error_type"]=type(exc).__name__
            save()
            raise NeedsReview("目录滚动派发结果未知，保留意图不重发") from exc

    checks = state.get("successor_checks",0)
    if type(checks) is not int or not 0 <= checks < 3:
        state.update(status="needs_review",reason="滚动后继核验次数耗尽或非法")
        save()
        raise NeedsReview("滚动后继核验次数耗尽，不重发")
    state["successor_checks"] = checks+1
    save()
    try:
        if _digest(state["before"]["frame"]) != state["before"]["sha256"]:
            raise ValueError("原滚动前帧已变化")
        after = observe()
        state["after"] = after
        proof = verify_legend_scroll_pair(state["before"],after)
    except NeedsReview:
        raise
    except ValueError as exc:
        state.update(status="needs_review",reason=str(exc))
        save()
        raise NeedsReview("目录滚动后继未核实，不重发") from exc
    state.update(status="observed",proof=proof,scan_complete=False,can_submit=False)
    save()
    return state
