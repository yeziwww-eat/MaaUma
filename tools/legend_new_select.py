"""从当前传奇目录自动选择可见NEW目标；不指定姓名，不消耗票券。"""
import json,time
from pathlib import Path
from uuid import uuid4
from legend_catalog_navigate import read_legend_card_names_saved
from legend_catalog_ocr import read_legend_catalog_controls
from legend_catalog_marker import read_legend_new_marker
from legend_detail_ocr import read_legend_detail
from task_click_chain import _write_journal
from daily_race_plan import NeedsReview

def select_new_legend(nav,directory,*,journal,guard,wait_ready,restart_home):
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    journal=Path(journal)
    try:state=json.loads(journal.read_text(encoding="utf8"))
    except FileNotFoundError:state=dict(schema="legend_new_select/1",status="new")
    if state.get("schema")!="legend_new_select/1":raise NeedsReview("传奇选择日志不符")
    if state["status"]=="completed":return state
    if state["status"]=="error":raise NeedsReview("原NEW选择失败，不重放")
    def ready():
        if guard() is False:raise NeedsReview("传奇选择门禁拒绝")
        wait_ready()
    def shot():
        ready();p=directory/("select-"+uuid4().hex+".png")
        if nav.shot(str(p)) is not True:raise NeedsReview("传奇选择截图失败")
        return str(p)
    if state["status"]=="new":
        frame=shot()
        try:
            controls=read_legend_catalog_controls(frame,ocr_saved_frame=nav.ocr_saved_frame)
        except ValueError as exc:
            raise NeedsReview("传奇NEW目录控件未核实，不选择目标") from exc
        cards=read_legend_card_names_saved(frame,ocr_saved_frame=nav.ocr_saved_frame)["cards"]
        candidates=[]
        for card in cards:
            marker,evidence=read_legend_new_marker(frame,card["box"],ocr_saved_frame=nav.ocr_saved_frame)
            if marker is False and evidence.get("negative_verified") is True:
                continue
            if marker is not True:
                raise NeedsReview("前序卡NEW状态未核实，不越过选择后续目标")
            if not card["name"]:
                raise NeedsReview("首个NEW卡姓名未核实，不选择后续目标")
            candidates.append(dict(card=card,new=evidence))
            break
        if not candidates:raise NeedsReview("当前完整可见卡无已核NEW目标，不选其他模式")
        chosen=candidates[0];x,y,w,h=chosen["card"]["box"]
        state.update(status="intent",target=chosen["card"]["name"],source=frame,
                     chosen=chosen,candidates=candidates,catalog_controls=controls,failures=0,point=[x+w/2,y+h/2])
        _write_journal(journal,state)
        ready();nav.tap(x+w/2,y+h/2,wait=4)
    if state["status"]!="intent":raise NeedsReview("传奇选择阶段未知")
    while state["failures"]<3:
        frame=shot()
        try:
            detail=read_legend_detail(frame,ocr_saved_frame=nav.ocr_saved_frame)
            blocks=nav.ocr_saved_frame(frame,(0,0,720,1280),scale=1)
            name=any(b["score"]>=.9 and b["text"]==state["target"] and b["box"][1]<350 for b in blocks)
            new=any(b["score"]>=.9 and b["text"]=="NEW" and 600<b["box"][1]<750 for b in blocks)
            if detail.tickets==1 and name and new:
                state.update(status="completed",selected_frame=frame,race_summary=detail.race_summary,
                             tickets_before=1,new_verified=True)
                _write_journal(journal,state);return state
        except ValueError:pass
        state["failures"]+=1;_write_journal(journal,state)
        if state["failures"]<3:time.sleep(2)
    state.update(status="error",error="NEW目标选择后三次未核实")
    _write_journal(journal,state);restart_home();raise NeedsReview(state["error"])
