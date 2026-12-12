"""有界返回原首NEW目标；调用方必须持设备锁并验证原目录交接。无CLI。"""
import json
from datetime import datetime,timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from daily_race_plan import NeedsReview,game_day
from legend_catalog_return import return_legend_catalog_once,_claim
from legend_catalog_scroll import verify_legend_scroll_pair,_digest
from legend_catalog_layout import read_legend_card_boxes
from legend_catalog_overlap import measure_legend_overlap
from legend_catalog_ocr import read_legend_catalog_controls
from legend_target_relocation import read_relocated_target
from task_click_chain import _write_journal


def run_legend_return(nav,directory,*,request_id,source_identity,target,expected_start,
                      expected_game_day,guard,wait_ready,ocr_saved_frame,
                      recognize_image=None,clock=None,max_steps=40):
    if (type(max_steps) is not int or not 1<=max_steps<=40
            or any(type(v) is not str or not v.strip() for v in
                   (request_id,source_identity,expected_game_day))
            or not all(callable(f) for f in (guard,wait_ready,ocr_saved_frame))):
        raise NeedsReview("目录返回缺少原身份、父接口或有界预算")
    target=json.loads(json.dumps(target))
    start=json.loads(json.dumps(expected_start))
    start["frame"]=str(Path(start["frame"]).resolve())
    if (target.get("schema")!="legend_catalog_target/1" or target.get("status")!="observed_target"
            or target.get("request_id")!=request_id or target.get("source_identity")!=source_identity
            or not target.get("name") or target.get("can_select") is not False
            or target.get("can_submit") is not False):
        raise NeedsReview("目录返回原目标身份或权限不符")
    original=Path(target["frame"]).resolve()
    if _digest(original)!=target["frame_sha256"]:
        raise NeedsReview("目录返回目标原图变化")
    original_cards=read_legend_card_boxes(original)["cards"]
    cards=[c for c in original_cards if list(c["box"])==target["box"]]
    if len(cards)!=1:raise NeedsReview("原目标卡框不属于原图")
    original_card=cards[0]
    verify_legend_scroll_pair(start,start)
    root=Path(directory).resolve();journal=root/"sequence.json"
    if original.is_relative_to(root) or Path(start["frame"]).is_relative_to(root):
        raise NeedsReview("返回步骤目录不能包含原始来源证据")
    binding=dict(schema="legend_return_sequence/1",directory=str(root),request_id=request_id,
        source_identity=source_identity,game_day=expected_game_day,max_steps=max_steps,
        target=target,start=start)
    if journal.exists():
        state=json.loads(journal.read_bytes())
        if state.get("binding")!=binding:raise NeedsReview("目录返回只能续接原身份、目标及预算")
    else:
        if root.exists() and any(root.iterdir()):
            raise NeedsReview("返回目录已有证据但原编排日志丢失")
        state=dict(binding=binding,status="new",steps=[],evidence={})
    def evidence_unchanged():
        if _digest(original)!=target["frame_sha256"] or _digest(start["frame"])!=start["sha256"]:
            raise NeedsReview("返回原目标或起点证据变化")
        for name,digest in state["evidence"].items():
            path=Path(name).resolve()
            if not path.is_relative_to(root) or _digest(path)!=digest:
                raise NeedsReview("目录返回步骤证据变化")
    evidence_unchanged()
    if state["status"]=="observed_target":
        result=state.get("result",{})
        if (result.get("request_id")!=request_id or result.get("source_identity")!=source_identity
                or result.get("name")!=target["name"]
                or result.get("frame")!=state["current"]["frame"]
                or result.get("frame_sha256")!=state["current"]["sha256"]
                or any(state.get(k) is not False or result.get(k) is not False
                       for k in ("can_select","can_skip","can_submit"))):
            raise NeedsReview("目录返回完成回执归属或权限不符")
        return state
    if state["status"] not in ("new","inspecting","scrolling","verifying_target"):
        raise NeedsReview("原返回编排待复核，不继续导航")
    clock=clock or (lambda:datetime.now(timezone.utc))
    def ready():
        if guard() is not True or game_day(clock())!=expected_game_day:
            raise NeedsReview("目录返回父许可或游戏日变化")
        wait_ready()
        if guard() is not True or game_day(clock())!=expected_game_day:
            raise NeedsReview("等待后目录返回父许可或游戏日变化")
        evidence_unchanged()
        return True
    def read(*a,**k):
        ready();value=ocr_saved_frame(*a,**k);ready()
        return value
    def save():_write_journal(journal,state)
    def remember(path):
        state["evidence"][str(Path(path).resolve())]=_digest(path)
    def stop(reason):
        state.update(status="needs_review",reason=reason)
        save()
        raise NeedsReview(reason)
    ready()
    if state["status"]=="new":
        root.mkdir(parents=True,exist_ok=True)
        state["status"]="starting"
        _claim(journal,state)
        ready()
        frame=root/"start.png"
        if frame.exists():raise NeedsReview("返回新截图不能覆盖")
        if nav.shot(str(frame)) is not True:raise NeedsReview("返回起点截图失败")
        ready()
        digest=_digest(frame)
        controls=read_legend_catalog_controls(str(frame),ocr_saved_frame=read)
        layout=json.loads(json.dumps(read_legend_card_boxes(frame)))
        current=dict(frame=str(frame),sha256=digest,controls=controls,layout=layout)
        proof=verify_legend_scroll_pair(start,current)
        matches=[c for c in proof["link"]["candidates"] if c["worst_mae"]<=10]
        rows={c["row"] for c in start["layout"]["cards"]}
        if (proof["movement"]!="stationary" or layout!=start["layout"]
                or {(c["first_row"],c["second_row"]) for c in matches}!={(r,r) for r in rows}
                or _digest(frame)!=digest):
            stop("返回初始截图与原目录末帧不连续")
        remember(frame);state.update(current=current,status="inspecting");save()
    while True:
        ready()
        if state["status"]=="inspecting":
            measured=measure_legend_overlap(str(original),state["current"]["frame"])
            matches=[c for c in measured["candidates"]
                     if c["first_row"]==original_card["row"] and c["worst_mae"]<=10]
            if len(matches)>1:stop("返回目标所在行配准有歧义")
            if matches:
                match=matches[0]
                cols=[v["column"] for v in match["cards"]]
                visible=[c for c in state["current"]["layout"]["cards"]
                         if c["row"]==match["second_row"] and c["column"]==original_card["column"]]
                if len(cols)<2 or original_card["column"] not in cols or len(visible)!=1:
                    stop("返回目标未完整可见或同排证据不足")
                state["status"]="verifying_target";save()
            else:
                if len(state["steps"])>=max_steps:stop("目录返回步数预算耗尽")
                state["status"]="scrolling";save()
        if state["status"]=="verifying_target":
            result=read_relocated_target(target,state["current"]["frame"],request_id=request_id,
                source_identity=source_identity,guard=ready,ocr_saved_frame=read,
                recognize_image=recognize_image)
            ready()
            state.update(status="observed_target",result=result,
                         can_select=False,can_skip=False,can_submit=False)
            save()
            return state
        if state["status"]=="scrolling":
            index=len(state["steps"])
            if index>=max_steps:stop("目录返回步骤超出预算")
            step_root=root/("step-%03d"%index)
            child=return_legend_catalog_once(SimpleNamespace(shot=nav.shot,swipe=nav.swipe,ocr_saved_frame=read),
                step_root,request_id=request_id+":return:%03d"%index,source_identity=source_identity,
                expected_before=state["current"],expected_game_day=expected_game_day,
                guard=ready,wait_ready=wait_ready,clock=clock)
            ready()
            remember(step_root/"return.json")
            for page in (child["before"],child["after"]):remember(page["frame"])
            if (step_root/"dispatch.json").exists():remember(step_root/"dispatch.json")
            state["steps"].append(dict(index=index,journal=str(step_root/"return.json"),
                                       movement=child["proof"]["movement"]))
            state["current"]=child["after"]
            if child["proof"]["movement"]!="backward":
                stop("目录返回静止，不算进度或继续试探")
            state["status"]="inspecting";save()
