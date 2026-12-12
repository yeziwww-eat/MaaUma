"""从原返回目标到详情的一次点击；不报名，不消耗票券，不重置未决派发。"""
import json
import math
import time
from hashlib import sha256
from datetime import datetime,timezone
from pathlib import Path
from uuid import uuid4
from dataclasses import asdict

from daily_race_plan import NeedsReview,game_day
from legend_catalog_return import _claim
from legend_evidence_boundary import scope as evidence_scope
from legend_catalog_scroll import _digest
from legend_target_relocation import read_relocated_target, read_relocated_name_target
from legend_detail_ocr import read_legend_detail
from task_click_chain import _write_journal

MAX_CAPTURE_AGE_SECONDS=30


def read_selected_target_detail(frame,*,target_name,ocr_saved_frame):
    return _read_selected_detail(frame,target_name=target_name,ocr_saved_frame=ocr_saved_frame,require_new=True)


def read_selected_name_detail(frame,*,target_name,ocr_saved_frame):
    """复用已取证HARD详情布局，姓名必须独立精确核实；其他布局仍拒绝。"""
    return _read_selected_detail(frame,target_name=target_name,ocr_saved_frame=ocr_saved_frame,require_new=False)


def _read_selected_detail(frame,*,target_name,ocr_saved_frame,require_new):
    detail=read_legend_detail(frame,ocr_saved_frame=ocr_saved_frame)
    if detail.tickets!=1:raise ValueError("目标详情剩余票数不是1")
    blocks=ocr_saved_frame(frame,(0,0,720,1280),scale=1)
    if type(blocks) not in (list,tuple):raise ValueError("详情OCR结构不符")
    def matches(text,top,bottom):
        found=[]
        for b in blocks:
            if type(b) is not dict or b.get("text")!=text:continue
            score=b.get("score");box=b.get("box")
            if (type(score) not in (int,float) or not math.isfinite(score) or not .9<=score<=1
                    or type(box) not in (list,tuple) or len(box)!=4
                    or any(type(v) not in (int,float) or not math.isfinite(v) for v in box)):
                continue
            x,y,w,h=box
            if 0<=x and w>0 and x+w<=720 and top<=y and h>0 and y+h<=bottom:
                found.append(b)
        return found
    names=matches(target_name,40,350)
    markers=matches("NEW",600,750)
    if len(names)!=1 or (require_new and len(markers)!=1):
        raise ValueError("详情目标完整姓名或NEW不是唯一高置信观察")
    return dict(detail=asdict(detail),name_evidence=names[0],new_evidence=markers[0] if require_new else None,
                target=target_name,tickets_before=1,new_verified=True if require_new else None,can_submit=False)


def select_returned_legend(nav,directory,*,sequence_file,request_id,source_identity,
                           guard,wait_ready,ocr_saved_frame,recognize_image=None,
                           clock=None,monotonic=None):
    if (any(type(v) is not str or not v.strip() for v in (request_id,source_identity))
            or not all(callable(f) for f in (guard,wait_ready,ocr_saved_frame))):
        raise NeedsReview("目标选择缺少原请求或父接口")
    sequence_path=Path(sequence_file).resolve();raw=sequence_path.read_bytes()
    sequence=json.loads(raw);bound=sequence.get("binding",{});target=bound.get("target",{})
    if (bound.get("schema")!="legend_return_sequence/1" or sequence.get("status")!="observed_target"
            or bound.get("request_id")!=request_id or bound.get("source_identity")!=source_identity
            or not bound.get("game_day") or target.get("request_id")!=request_id
            or target.get("source_identity")!=source_identity
            or any(sequence.get(k) is not False for k in ("can_select","can_skip","can_submit"))):
        raise NeedsReview("目标选择只接受原已完成返回观察")
    current=sequence["current"];observed=sequence.get("result",{})
    if (observed.get("request_id")!=request_id or observed.get("source_identity")!=source_identity
            or observed.get("name")!=target.get("name") or not target.get("name")
            or observed.get("frame")!=current["frame"] or observed.get("frame_sha256")!=current["sha256"]
            or any(observed.get(k) is not False for k in ("can_select","can_skip","can_submit","current_frame_verified"))):
        raise NeedsReview("返回结果与原目标或证据不符")
    root=Path(directory).resolve()
    if root==sequence_path.parent or root.is_relative_to(sequence_path.parent) or sequence_path.is_relative_to(root):
        raise NeedsReview("选择证据不能覆盖原返回目录")
    journal=root/"selection.json";dispatch=root/"dispatch.json"
    binding=dict(schema="legend_return_select/1",request_id=request_id,source_identity=source_identity,
        game_day=bound["game_day"],directory=str(root),sequence_file=str(sequence_path),
        sequence_sha256=_digest(sequence_path),max_capture_age_seconds=MAX_CAPTURE_AGE_SECONDS)
    evidence=sequence.get("evidence",{})
    if evidence.get(current["frame"])!=current["sha256"]:
        raise NeedsReview("原返回结果缺少当前帧凭证")
    def original_unchanged():
        if sequence_path.read_bytes()!=raw or _digest(target["frame"])!=target["frame_sha256"]:
            raise NeedsReview("选择期间原返回或目标证据变化")
        for path,digest in evidence.items():
            if not Path(path).resolve().is_relative_to(sequence_path.parent) or _digest(path)!=digest:
                raise NeedsReview("选择期间原返回步骤证据变化")
    original_unchanged()
    return _select_target_once(nav,root,binding=binding,target=target,
        original_unchanged=original_unchanged,guard=guard,wait_ready=wait_ready,
        ocr_saved_frame=ocr_saved_frame,recognize_image=recognize_image,
        clock=clock,monotonic=monotonic,mode="new")


def _select_target_once(nav,root,*,binding,target,original_unchanged,guard,wait_ready,
                        ocr_saved_frame,recognize_image=None,clock=None,monotonic=None,mode,
                        boundary=None,original_unchanged_strict=None):
    """复用原NEW意图/单次派发/详情状态机；模式由已核原入口确定。"""
    if mode not in ("new","name"):raise NeedsReview("选择模式未知")
    journal=root/"selection.json";dispatch=root/"dispatch.json"
    name_mode=mode=="name"
    journal_raw=journal.read_bytes() if journal.exists() else None
    original_unchanged()
    if journal.exists():
        state=json.loads(journal_raw)
        if state.get("binding")!=binding:raise NeedsReview("选择只能续接原返回请求")
        for path,digest in state.get("evidence",{}).items():
            if not Path(path).resolve().is_relative_to(root) or _digest(path)!=digest:
                raise NeedsReview("原选择截图变化")
        if state.get("status")=="completed":
            if (state.get("target")!=target["name"] or state.get("can_submit") is not False
                    or (state.get("new_verified") is not None if name_mode else state.get("new_verified") is not True)
                    or state.get("tickets_before")!=1):
                raise NeedsReview("选择完成回执不符")
            if not name_mode:return state
        if state.get("status") not in (("observing","intent","completed") if name_mode else ("observing","intent")):
            raise NeedsReview("原选择待复核，不重建")
    else:
        if root.exists() and any(root.iterdir()):raise NeedsReview("选择已有证据但日志缺失")
        state=dict(binding=binding,status="new",candidate_checks=0,detail_checks=0,evidence={})
    clock=clock or (lambda:datetime.now(timezone.utc));monotonic=monotonic or time.monotonic
    def ready():
        # 提交边界：活条件每次照旧复核；同一份原目录证据在本边界内只按原字节核对一次。
        with evidence_scope(boundary):
            if guard() is not True or game_day(clock())!=binding["game_day"]:
                raise NeedsReview("选择父许可或游戏日变化")
            wait_ready()
            if journal_raw is not None and journal.read_bytes()!=journal_raw:
                raise NeedsReview("选择日志读中变化，不覆盖")
            if guard() is not True or game_day(clock())!=binding["game_day"]:
                raise NeedsReview("等待后选择父许可或游戏日变化")
            original_unchanged()
            for path,digest in state["evidence"].items():
                if _digest(path)!=digest:raise NeedsReview("选择过程中截图变化")
        return True
    def read(*a,**k):
        ready();value=ocr_saved_frame(*a,**k);ready()
        return value
    def save():
        nonlocal journal_raw
        if journal_raw is not None and journal.read_bytes()!=journal_raw:
            raise NeedsReview("选择日志变化，不覆盖")
        _write_journal(journal,state)
        journal_raw=journal.read_bytes()
    def shot(prefix):
        ready();frame=root/(prefix+"-"+uuid4().hex+".png")
        if nav.shot(str(frame)) is not True:raise NeedsReview("目标选择截图失败")
        ready();state["evidence"][str(frame)]=_digest(frame);save()
        return str(frame)
    def budget(key):
        value=state.get(key)
        if type(value) is not int or not 0<=value<3:
            state.update(status="needs_review",reason=key+" exhausted")
            save();raise NeedsReview("原选择观察预算耗尽，不重发")
        state[key]=value+1;save()
    ready()
    if name_mode:
        # 派发锚点独立于可更新日志；旧intent只读详情，缺失或回滚均不重发。
        if state["status"]=="observing" and dispatch.exists():
            raise NeedsReview("姓名选择已有派发，不允许回滚观察")
        if state["status"] in ("intent","completed"):
            proof=state.get("candidate",{})
            point=state.get("point")
            box=proof.get("box",[])
            if (state.get("target")!=target["name"] or proof.get("name")!=target["name"]
                    or proof.get("request_id")!=binding["request_id"]
                    or proof.get("source_identity")!=binding["source_identity"]
                    or proof.get("schema")!="legend_name_relocation/1"
                    or proof.get("target_sha256")!=sha256(json.dumps(target,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
                    or proof.get("original_frame")!=target["frame"]
                    or proof.get("original_frame_sha256")!=target["frame_sha256"]
                    or proof.get("original_position")!=target["position"]
                    or len(box)!=4 or point!=[box[0]+box[2]/2,box[1]+box[3]/2]
                    or state["evidence"].get(proof.get("frame"))!=proof.get("frame_sha256")
                    or not dispatch.is_file()
                    or json.loads(dispatch.read_bytes())!=dict(binding=binding,point=point,outcome="unknown",
                                                              candidate_sha256=proof.get("frame_sha256"))):
                raise NeedsReview("姓名原意图或派发日志缺失/不符，不重建")
        if state["status"]=="completed":
            if (state.get("selected") is not True or state.get("submitted") is not False
                    or state["evidence"].get(state.get("selected_frame"))!=state.get("selected_sha256")):
                raise NeedsReview("姓名完成详情凭据不符")
            result=read_selected_name_detail(state["selected_frame"],target_name=target["name"],ocr_saved_frame=read)
            ready()
            if json.loads(json.dumps(result))!=state.get("detail") or result["detail"]["race_summary"]!=state.get("race_summary"):
                raise NeedsReview("姓名旧详情回执复核不一致，不覆盖")
            return state
    if state["status"]=="new":
        root.mkdir(parents=True,exist_ok=True)
        state["status"]="observing";_claim(journal,state)
        journal_raw=journal.read_bytes()
    if state["status"]=="observing":
        budget("candidate_checks")
        started=monotonic()
        # 读取与选择意图前的提交边界：截图和重新定位这一串纯OCR只整份核对一次。
        with evidence_scope(boundary):
            frame=shot("candidate")
            locator=read_relocated_name_target if name_mode else read_relocated_target
            proof=locator(target,frame,request_id=binding["request_id"],source_identity=binding["source_identity"],
                guard=ready,ocr_saved_frame=read,recognize_image=recognize_image)
        ready()
        elapsed=monotonic()-started
        if not 0<=elapsed<=MAX_CAPTURE_AGE_SECONDS:
            raise NeedsReview("选择截图已过有效期，只能重新观察")
        x,y,w,h=proof["box"];point=[x+w/2,y+h/2]
        # 意图落盘前：退出边界去重，按当前原字节把原目录证据整份复核一次（等待之后）。
        if original_unchanged_strict is not None:
            original_unchanged_strict()
        state.update(status="intent",target=target["name"],candidate=proof,point=point,
                     capture_age_at_intent=elapsed)
        save()
        ready()
        # 意图后门禁/时间/调用结果不明时，只能恢复详情观察，绝不重新选卡。
        elapsed=monotonic()-started
        if not 0<=elapsed<=MAX_CAPTURE_AGE_SECONDS:
            raise NeedsReview("选择派发前截图过期，原意图不重发")
        _claim(dispatch,dict(binding=binding,point=point,outcome="unknown",candidate_sha256=_digest(frame)))
        try:
            if nav.tap(*point,wait=4) is False:raise NeedsReview("点击回执未知")
        except Exception as exc:
            state["dispatch_error_type"]=type(exc).__name__;save()
            raise NeedsReview("目标点击派发未知，保留原意图只读详情") from exc
    budget("detail_checks")
    detail_started=monotonic() if name_mode else None
    with evidence_scope(boundary):
        frame=shot("detail")
        try:
            reader=read_selected_name_detail if name_mode else read_selected_target_detail
            result=reader(frame,target_name=state["target"],ocr_saved_frame=read)
        except NeedsReview:
            raise
        except ValueError as exc:
            state["last_detail_error"]=str(exc);save()
            raise NeedsReview("目标详情未核实，保留原意图不重选") from exc
    ready()
    if name_mode and not 0<=monotonic()-detail_started<=MAX_CAPTURE_AGE_SECONDS:
        raise NeedsReview("姓名详情新帧读取超时，保留原意图不重选")
    state.update(status="completed",selected_frame=frame,selected_sha256=_digest(frame),
                 race_summary=result["detail"]["race_summary"],detail=result,
                 tickets_before=1,new_verified=None if name_mode else True,can_submit=False,submitted=False)
    if name_mode:state.update(selected=True,can_select=False,runnable=False,mode="name")
    save()
    return state
