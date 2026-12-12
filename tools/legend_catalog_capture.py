"""有界目录采集会话。父Engine持设备租约；无CLI，不自动回顶、选卡或参赛。"""
import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from daily_race_plan import NeedsReview, game_day
from task_click_chain import _write_journal
from legend_catalog_scroll import advance_legend_catalog_once, _digest
from legend_catalog_bounds import read_legend_top_structure
from legend_catalog_bottom import read_legend_bottom_structure
from legend_catalog_layout import read_legend_card_boxes
from legend_catalog_ocr import read_legend_catalog_controls
from legend_catalog_scan import read_legend_new_sequence


def capture_legend_catalog(nav, directory, *, request_id, source_identity, guard,
                           wait_ready, clock=None, max_steps=40):
    if (type(max_steps) is not int or not 1<=max_steps<=40
            or any(type(v) is not str or not v.strip() for v in (request_id,source_identity))):
        raise NeedsReview("目录采集身份或步数预算非法")
    directory=Path(directory).resolve()
    journal=directory/"capture.json"
    clock=clock or (lambda:datetime.now(timezone.utc))
    binding=dict(schema="legend_catalog_capture/1",request_id=request_id,
                 source_identity=source_identity,directory=str(directory),max_steps=max_steps)
    try:
        state=json.loads(journal.read_text(encoding="utf8"))
    except FileNotFoundError:
        # 遗留子动作不能通过删除/另建父日志获得重发机会。
        if directory.exists() and any(directory.iterdir()):
            raise NeedsReview("采集目录已有证据但父日志缺失，不创建新会话")
        state=dict(**binding,status="starting",game_day=game_day(clock()),pages=[],steps=[],bottom=[])
    if any(state.get(k)!=v for k,v in binding.items()):
        raise NeedsReview("目录采集日志归属或预算不符")
    if state.get("status")=="captured":
        return state
    if state.get("status") not in ("starting","scrolling","stabilizing","analyzing"):
        raise NeedsReview("原目录采集待复核，不重新采集")

    def save():
        directory.mkdir(parents=True,exist_ok=True)
        _write_journal(journal,state)

    def active_guard():
        return game_day(clock())==state["game_day"] and guard() is True

    def ready():
        if not active_guard():
            raise NeedsReview("目录采集日切或父门禁拒绝")
        wait_ready()
        if not active_guard():
            raise NeedsReview("等待后目录采集门禁变化")

    def observe():
        ready()
        frame=directory/("capture-"+uuid4().hex+".png")
        if nav.shot(str(frame)) is not True:
            raise NeedsReview("目录采集截图失败")
        digest=_digest(frame)
        controls=read_legend_catalog_controls(str(frame),ocr_saved_frame=nav.ocr_saved_frame)
        layout=read_legend_card_boxes(frame)
        if not layout["cards"] or _digest(frame)!=digest:
            raise ValueError("采集帧布局为空或内容变化")
        return dict(frame=str(frame),sha256=digest,controls=controls,layout=layout)

    ready()
    save()
    try:
        if state["status"]=="starting":
            page=observe()
            read_legend_top_structure(page["frame"])
            state.update(status="scrolling",pages=[page])
            save()
        while state["status"]=="scrolling":
            index=len(state["steps"])
            if index>=max_steps:
                raise ValueError("目录滚动预算耗尽，不能证明到底")
            ready()
            child_dir=directory/("step-%03d"%index)
            if (child_dir.exists() and any(child_dir.iterdir())
                    and not (child_dir/"scroll.json").exists()):
                raise ValueError("子滚动已有证据但日志缺失，不创建新动作")
            result=advance_legend_catalog_once(nav,child_dir,journal=child_dir/"scroll.json",
                request_id=request_id+":scroll:%03d"%index,source_identity=source_identity,
                guard=active_guard,wait_ready=wait_ready,clock=clock,
                expected_before=state["pages"][-1])
            if result["status"]!="observed":
                raise ValueError("子滚动没有核实原后继")
            # 子日志为固定路径；父提交前中断将重读同一observed结果而非新滚动。
            state["pages"].extend([result["before"],result["after"]])
            state["steps"].append(dict(journal=str(child_dir/"scroll.json"),
                                       sha256=_digest(child_dir/"scroll.json"),
                                       movement=result["proof"]["movement"]))
            if result["proof"]["movement"]=="stationary":
                read_legend_bottom_structure(result["after"]["frame"])
                state["status"]="stabilizing"
            save()
        if state["status"]=="stabilizing":
            while len(state["bottom"])<2:
                # 独立底部读取最多三次，含中断；不会额外滚动。
                attempts=state.get("bottom_attempts",0)
                if type(attempts) is not int or not 0<=attempts<3:
                    raise ValueError("稳定底部取证次数耗尽")
                state["bottom_attempts"]=attempts+1
                save()
                state["bottom"].append(observe())
                save()
            state["status"]="analyzing"
            save()
        ready()
        result=read_legend_new_sequence(state["pages"],ocr_saved_frame=nav.ocr_saved_frame,
                                        bottom_observations=state["bottom"])
        if not result["captured_range_verified"] or result["conflicts"]:
            raise ValueError("目录范围未核实或角标有冲突")
        state.update(status="captured",result=result,scan_complete=False,
                     can_skip=False,can_submit=False)
        save()
        return state
    except NeedsReview:
        raise
    except ValueError as exc:
        state.update(status="needs_review",reason=str(exc))
        save()
        raise NeedsReview("目录采集失败，保留原日志不重新开始") from exc
