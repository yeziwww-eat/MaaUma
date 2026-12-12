"""单步返回目录前方；只有持锁父任务可提供导航，未接真实启动器。"""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from daily_race_plan import NeedsReview, game_day
from legend_catalog_scroll import _digest, verify_legend_scroll_pair
from legend_catalog_layout import read_legend_card_boxes
from legend_catalog_ocr import read_legend_catalog_controls
from task_click_chain import _write_journal

GESTURE = [680,750,680,850,850]


def verify_return_pair(before, after):
    # 反向输入时，交换实帧沿用已有正向配准；不反转截图/伪造位移分数。
    proof = verify_legend_scroll_pair(after,before)
    return json.loads(json.dumps(dict(direction="toward_start",row_shift=-proof["row_shift"],
                displacement_px=[-v for v in proof["displacement_px"]],
                movement="stationary" if proof["movement"]=="stationary" else "backward",
                reverse_pair_proof=proof,top_verified=False,can_select=False)))


def _claim(path,value):
    with path.open("x",encoding="utf8") as stream:
        json.dump(value,stream,ensure_ascii=False,indent=2)
        stream.flush()
        os.fsync(stream.fileno())


def return_legend_catalog_once(nav,directory,*,request_id,source_identity,expected_before,
                               expected_game_day,guard,wait_ready,clock=None):
    """一次固定手势，最多三次后继观察。历史完成回执不证明当前现场。"""
    if (any(type(v) is not str or not v.strip() for v in
            (request_id,source_identity,expected_game_day))
            or not callable(guard) or not callable(wait_ready)):
        raise NeedsReview("目录返回缺少原请求、来源、游戏日或父接口")
    root=Path(directory).resolve()
    journal=root/"return.json"
    dispatch=root/"dispatch.json"
    before=json.loads(json.dumps(expected_before))
    before["frame"]=str(Path(before["frame"]).resolve())
    binding=dict(schema="legend_catalog_return/1",request_id=request_id,source_identity=source_identity,
                 game_day=expected_game_day,directory=str(root),gesture=GESTURE,predecessor=before)
    # 上一步所有行须仍可从原图重算，既有成功回执也不能绕过。
    verify_legend_scroll_pair(before,before)
    if journal.exists():
        state=json.loads(journal.read_bytes())
        if state.get("binding")!=binding:
            raise NeedsReview("目录返回日志不属于原请求或前驱")
        if state.get("status")=="observed":
            if (any(state.get(k) is not False for k in ("can_select","can_skip","can_submit"))
                    or state.get("proof")!=verify_return_pair(state["before"],state["after"])):
                raise NeedsReview("目录返回完成证据变化")
            return state
        if state.get("status")!="intent":
            raise NeedsReview("目录返回原状态待复核，不重建")
        if _digest(state["before"]["frame"])!=state["before"]["sha256"]:
            raise NeedsReview("目录返回原截图变化")
    else:
        if root.exists() and any(root.iterdir()):
            raise NeedsReview("目录返回已有证据但缺原日志，不重建")
        state=dict(binding=binding,status="new")
    clock=clock or (lambda:datetime.now(timezone.utc))
    def ready():
        if guard() is not True or game_day(clock())!=expected_game_day:
            raise NeedsReview("目录返回父许可或游戏日不符")
        wait_ready()
        if guard() is not True or game_day(clock())!=expected_game_day:
            raise NeedsReview("等待后目录返回父许可或游戏日变化")
        if _digest(before["frame"])!=before["sha256"]:
            raise NeedsReview("目录返回前驱原图变化")
    def read(*a,**k):
        ready()
        result=nav.ocr_saved_frame(*a,**k)
        ready()
        return result
    def observe():
        ready()
        frame=root/("return-"+uuid4().hex+".png")
        if nav.shot(str(frame)) is not True:
            raise NeedsReview("目录返回截图失败")
        ready()
        digest=_digest(frame)
        controls=read_legend_catalog_controls(str(frame),ocr_saved_frame=read)
        layout=read_legend_card_boxes(frame)
        ready()
        if not layout["cards"] or _digest(frame)!=digest:
            raise ValueError("目录返回完整卡框缺失或原图变化")
        return dict(frame=str(frame),sha256=digest,layout=layout,controls=controls)
    def save():
        _write_journal(journal,state)
    ready()
    if state["status"]=="new":
        root.mkdir(parents=True,exist_ok=True)
        state["status"]="preparing"
        _claim(journal,state)
        # 截图中断时保持preparing，不以新目录绕过此原请求。
        current=observe()
        continuity=verify_legend_scroll_pair(before,current)
        matches=[c for c in continuity["link"]["candidates"] if c["worst_mae"]<=10]
        rows={c["row"] for c in before["layout"]["cards"]}
        if (continuity["movement"]!="stationary" or before["layout"]!=json.loads(json.dumps(current["layout"]))
                or {(c["first_row"],c["second_row"]) for c in matches}!={(r,r) for r in rows}):
            raise NeedsReview("返回起点与原前驱全部完整行不连续")
        state.update(status="intent",before=current,successor_checks=0)
        save()
        ready()
        # 独立一次性派发凭证；未知结果不会再次发送。
        _claim(dispatch,dict(binding=binding,status="unknown",before_sha256=current["sha256"]))
        try:
            result=nav.swipe(*GESTURE[:4],ms=GESTURE[4])
            if result is False:raise NeedsReview("目录返回派发回执未知")
        except Exception as exc:
            state["dispatch_error_type"]=type(exc).__name__
            save()
            raise NeedsReview("目录返回派发未知，原意图只允许后继观察") from exc
    checks=state.get("successor_checks")
    if type(checks) is not int or not 0<=checks<3:
        state.update(status="needs_review",reason="后继截图预算耗尽或非法")
        save()
        raise NeedsReview("目录返回后继预算耗尽，不重发")
    state["successor_checks"]=checks+1
    save()
    try:
        after=observe()
        state["after"]=after
        proof=verify_return_pair(state["before"],after)
    except NeedsReview:
        raise
    except ValueError as exc:
        state.update(status="needs_review",reason=str(exc))
        save()
        raise NeedsReview("目录返回方向或重叠未核实，不重发") from exc
    ready()
    state.update(status="observed",proof=proof,can_select=False,can_skip=False,can_submit=False)
    save()
    return state
