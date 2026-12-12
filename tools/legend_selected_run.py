"""已核NEW目标后的选人、单票比赛和结算链。"""
import json
import hashlib
import time
from pathlib import Path
from uuid import uuid4
from task_click_chain import run_click_chain, _write_journal
from legend_race_ocr import read_legend_race_page
from legend_race_chain import _templates, _image, _mismatches
from daily_race_entry_ocr import read_daily_hub_listing
from daily_race_content import read_hub_tickets
from daily_race_plan import NeedsReview

LEGEND_SELECTED_SEGMENTS=[
    ("open-hard",[(144,729,3)],"details"),
    ("enter-selection",[(512,1180,4)],"selection"),
    ("first-runner",[(83,710,2)],"runner"),
    ("decide",[(360,1080,8)],"roster"),
    ("roster-continue",[(360,1175,3)],"items"),
    ("submit",[(499,897,8)],"prerace"),
    ("watch",[(253,1174,8)],"place"),
    ("place",[(360,1060,5)],"win"),
    ("win-continue",[(516,1176,5)],"reward"),
    ("reward-continue",[(360,1176,5)],"hub"),
]

def run_selected_legend(nav,directory,*,selection,guard,wait_ready,restart_home,resume_roster=None,
                        selection_file=None,submission_guard=None,clock=None):
    returned=selection_file is not None
    if returned:
        if resume_roster is not None or not callable(submission_guard):
            raise NeedsReview("新版选择须独立报名门禁，不能接管其他局")
        from legend_selected_handoff import returned_selection_binding
        binding=returned_selection_binding(selection,selection_file,directory)
    if not returned and (selection.get("schema")!="legend_new_select/1" or selection.get("status")!="completed"
            or (selection.get("target_mode")!="sequence" and selection.get("new_verified") is not True)
            or selection.get("tickets_before")!=1):
        raise NeedsReview("缺少已完成NEW选择凭证")
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    if not returned:binding={"target":selection["target"],"source":selection["source"]}
    record=directory/"race.json"
    try:
        state=json.loads(record.read_text(encoding="utf8"))
        if state["binding"]!=binding:raise NeedsReview("传奇后续日志绑定变化")
    except FileNotFoundError:
        if returned and any(directory.iterdir()):
            raise NeedsReview("新版后续日志缺失，不重建原点击")
        state=dict(binding=binding,request_id=binding["original_request_id"] if returned else uuid4().hex,
                   frames=[],runner=None,status="running")
    if returned and state.get("request_id")!=binding["original_request_id"]:
        raise NeedsReview("后续请求身份与原选择不符")
    if state["status"]=="completed":return state
    if returned:
        from datetime import datetime,timezone
        from daily_race_plan import game_day
        original_guard=guard
        current_clock=clock or (lambda:datetime.now(timezone.utc))
        def guard():
            if original_guard() is not True or game_day(current_clock())!=binding["game_day"]:
                raise NeedsReview("新版传奇父门禁或原游戏日变化")
            if returned_selection_binding(selection,selection_file,directory)!=binding:
                raise NeedsReview("新版传奇选择证据变化")
            return True
    if state.get("legacy_result_only"):
        saved_resume=state.get("resume_roster")
        if not saved_resume or (resume_roster is not None and str(Path(resume_roster).resolve())!=str(Path(saved_resume).resolve())):
            raise NeedsReview("原结果接续来源变化")
        resume_roster=saved_resume
    target=binding["target"]
    resume_page=None
    resume_index=0
    if resume_roster is not None:
        previous=json.loads((Path(resume_roster)/"race.json").read_text(encoding="utf8"))
        checkpoint=json.loads((Path(resume_roster)/"chain.json").read_text(encoding="utf8"))
        if (previous["binding"]!=binding or not previous.get("runner")
                or checkpoint.get("status")!="error" or checkpoint.get("segment") not in ("decide","submit","watch","place","win-continue","reward-continue")):
            raise NeedsReview("原名单页接续凭证不符")
        resume_page,resume_index={"decide":("roster",4),"submit":("prerace",6),"watch":("place",7),"place":("win",8),"win-continue":("reward",9),"reward-continue":("hub",10)}[checkpoint["segment"]]
        state["runner"]=previous["runner"]
        state["resume_roster"]=str(resume_roster)
        state["request_id"]=previous.get("request_id")
    legacy_result_only=(resume_roster is not None and checkpoint["segment"] in
                        ("watch","place","win-continue","reward-continue")
                        and (not previous.get("request_id") or not previous.get("filter")))
    if not isinstance(state.get("request_id"),str) or not state["request_id"]:
        if not legacy_result_only:
            raise NeedsReview("原传奇日志缺少请求身份，不自动迁移或重报名")
    filter_identity=("legend:"+state["request_id"]+":"+
                     hashlib.sha256(json.dumps(binding,ensure_ascii=False,sort_keys=True).encode("utf8")).hexdigest()
                     if state.get("request_id") else None)
    if legacy_result_only:
        state.update(selection_verified=False,legacy_result_only=True)
    def save():_write_journal(record,state)
    # 在检查点/截图之前保存来源；中断复调只能回到同一原结果链。
    save()
    def original_selection(frame,blocks):
        from race_character_filter import read_race_requirements
        good=[b for b in blocks if b.get("score",0)>=.9]
        valid=(any(b["text"].replace(" ","")=="VS"+target and 40<=b["box"][1]<110 for b in good)
               and any(b["text"]=="HARD" and 40<=b["box"][1]<110 for b in good)
               and any(b["text"]=="決定" and 1000<=b["box"][1]<1130 for b in good))
        return valid and read_race_requirements(blocks)==state.get("requirements")
    def candidates(frame,blocks):
        from race_character_filter import verify_first_candidate
        good=[b for b in blocks if b.get("score",0)>=.9]
        return ((not returned or original_selection(frame,blocks)) and verify_first_candidate(frame,blocks)
                and any(b["text"].replace(" ","")=="VS"+target and 40<=b["box"][1]<110 for b in good)
                and any(b["text"]=="HARD" and 40<=b["box"][1]<110 for b in good))
    class CheckedFilterNavigation:
        def shot(self,path):
            guard()
            return nav.shot(path)
        def ocr_saved_frame(self,*args,**kwargs):
            guard()
            result=nav.ocr_saved_frame(*args,**kwargs)
            guard()
            return result
        def tap(self,x,y,wait):
            guard()
            return nav.tap(x,y,wait=wait)
    def ensure_filter():
        from race_character_filter import filter_race_characters
        state["filter"]=filter_race_characters(CheckedFilterNavigation() if returned else nav,directory/"runner-filter",
            guard=guard,wait_ready=wait_ready,request_identity=filter_identity,
            verify_candidates=candidates,**(dict(expected_requirements=state["requirements"],
                verify_start=original_selection) if returned else {}))
        if returned and (state["filter"].get("schema")!="race_character_filter/2"
                or state["filter"].get("phase")!="completed"
                or state["filter"].get("request_identity")!=filter_identity
                or state["filter"].get("requirements")!=state["requirements"]
                or state["filter"].get("candidates_verified") is not True):
            raise NeedsReview("新版传奇筛选回执与原请求赛事不符")
        save()
    def observe(page):
        # 筛选属于进入选人页的检查点；恢复在此续核原筛选，不把未完成筛选误作已点首卡。
        if page=="selection" and (directory/"runner-filter"/"filter.json").exists():
            ensure_filter()
        if guard() is False:raise NeedsReview("传奇门禁拒绝")
        wait_ready()
        p=str(directory/(page+"-"+uuid4().hex+".png"))
        if nav.shot(p) is not True:raise NeedsReview("传奇截图失败")
        blocks=nav.ocr_saved_frame(p,(0,0,720,1280),scale=1)
        Path(p).with_suffix(".json").write_text(json.dumps(blocks,ensure_ascii=False,indent=2),encoding="utf8")
        state["frames"].append(dict(page=page,frame=p));save()
        good=[b for b in blocks if b.get("score",0)>=.9]
        def has(text,y0=0,y1=1280):
            return any(b["text"].replace(" ","").replace("！","!")==text and y0<=b["box"][1]<y1 for b in good)
        if page=="opponent" and returned:
            from legend_return_select import read_selected_target_detail
            try:detail=read_selected_target_detail(p,target_name=target,ocr_saved_frame=nav.ocr_saved_frame)
            except NeedsReview:raise
            except ValueError:return False
            return detail["detail"]["race_summary"]==selection["race_summary"]
        if page=="opponent":
            from legend_detail_ocr import read_legend_detail
            try:detail=read_legend_detail(p,ocr_saved_frame=nav.ocr_saved_frame)
            except ValueError:return False
            # 顺序目标不保证带NEW角标（原选人已按名字核过详情）；NEW目标照旧要求角标。
            return (detail.tickets==1 and has(target,0,350)
                    and (selection.get("target_mode")=="sequence" or has("NEW",600,750)))
        if page=="details":
            return has("競賽詳情") and has(target,500,650) and has("HARD")
        if page in ("selection","runner"):
            valid=has("VS"+target,40,110) and has("決定",1000,1130) and has("HARD",40,110)
            if not valid:return False
            if page=="selection":
                if returned:
                    from race_character_filter import read_race_requirements
                    requirements=read_race_requirements(blocks)
                    if state.get("requirements") is not None and state["requirements"]!=requirements:
                        raise NeedsReview("新版传奇筛选前后赛事变化")
                    state["requirements"]=requirements;save()
                ensure_filter()
                return True
            if state.get("filter",{}).get("phase")!="completed":return False
            if returned and not original_selection(p,blocks):
                raise NeedsReview("已选候选的原赛事条件变化，不决定")
            names=[b["text"] for b in good if 25<=b["box"][0]<150 and 495<=b["box"][1]<530]
            if len(names)!=1:return False
            if state["runner"] is not None and state["runner"]!=names[0]:return False
            state["runner"]=names[0];save();return True
        if page=="roster":
            return (any("HARD" in b["text"] and b["box"][1]<120 for b in good)
                    and has(state["runner"],200,340) and has("繼續",1100,1230) and has("返回",1100,1230))
        if page=="items":
            seen=read_legend_race_page(p,ocr_saved_frame=nav.ocr_saved_frame)
            return (seen.page=="item_confirmation" and seen.tickets_before==1 and seen.tickets_after==0
                    and seen.ticket_cost==1 and seen.empty_slots==2 and "submit" in seen.controls)
        if page=="prerace":
            return any("HARD" in b["text"] and b["box"][1]<100 for b in good) and has(state["runner"],750,950) and has("觀看結果",1100,1230) and has("前往競賽",1100,1230)
        if page=="place":
            seen=read_legend_race_page(p,ocr_saved_frame=nav.ocr_saved_frame)
            if seen.page!="place":return False
            state["placing"]=seen.placing;save();return True
        if page=="win":
            return (has("WIN",850,1050) or has("LOSE",850,1050)) and has(target,130,250) and has(state["runner"],1040,1140) and has("繼續",1130,1230)
        if page=="reward":
            seen=read_legend_race_page(p,ocr_saved_frame=nav.ocr_saved_frame)
            return seen.page=="reward" and "continue" in seen.controls
        if page=="hub":
            try:
                read_daily_hub_listing(p,ocr_saved_frame=nav.ocr_saved_frame)
                b=nav.ocr_saved_frame(p,(560,820,80,40),scale=4)
                if not all(x.get("score",0)>=.9 for x in b if x.get("text","").strip()):return False
                if read_hub_tickets(b,"legend")!=0:return False
            except ValueError:return False
            state["tickets_after"]=0;state["debit_frame"]=p;save();return True
        raise NeedsReview("未知传奇检查点")
    segments=list(LEGEND_SELECTED_SEGMENTS)
    if resume_roster is not None:
        if not legacy_result_only and (previous.get("filter",{}).get("phase")!="completed"
                or previous["filter"].get("request_identity")!=filter_identity
                or previous["filter"].get("candidates_verified") is not True):
            raise NeedsReview("原局未经赛事筛选，不能作为合格选人继续验收")
        if not legacy_result_only:
            state["filter"]=previous["filter"]
        segments=segments[resume_index:]
    class FilteredRunner:
        def tap(self,x,y,wait):
            if (x,y)==(83,710):
                if state.get("filter",{}).get("request_identity")!=filter_identity:
                    raise NeedsReview("候选点击前缺少原请求筛选回执")
                # completed回执只证明原操作；输入前重新核当前页面，防止离开后复用旧画面。
                if not observe("selection"):
                    raise NeedsReview("筛选后当前选人页未核实")
                latest=state["frames"][-1]["frame"]
                blocks=json.loads(Path(latest).with_suffix(".json").read_text(encoding="utf8"))
                if not candidates(latest,blocks):
                    raise NeedsReview("当前筛选候选未核实，不选人")
            if returned:
                wait_ready();guard()
                if (x,y)==(360,1080) and not observe("runner"):
                    raise NeedsReview("决定前原选手及赛事未核实")
                guard()
                if (x,y)==(499,897):
                    if submission_guard() is not True:
                        raise NeedsReview("原选择回执不授予报名许可")
                    guard()
            return nav.tap(x,y,wait=wait)
    result=run_click_chain(FilteredRunner(),task_id="legend-selected",start_check=lambda:observe(resume_page or "opponent"),
        segments=segments,checkpoint=observe,recover=lambda *_:time.sleep(3),
        restart_home=restart_home,journal=directory/"chain.json",guard=guard,wait_ready=wait_ready)
    if result["status"]!="completed":raise NeedsReview("传奇后续链未完成")
    # 名次只写 race.json（RaceRun 账本字段是精确集合，不加字段）。
    if "placing" in state:
        placing=state["placing"]
    else:
        # 老日志（升级前已过名次页）当时不存名次，按已存的名次帧补读。
        place_frames=[f["frame"] for f in state["frames"] if f["page"]=="place"]
        if not place_frames:raise NeedsReview("传奇名次帧缺失")
        placing=read_legend_race_page(place_frames[-1],ocr_saved_frame=nav.ocr_saved_frame).placing
    state.update(status="completed",result="win" if placing==1 else "lose",placing=placing,
                 selection_verified=not legacy_result_only);save();return state
