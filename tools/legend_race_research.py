"""原选择后的单票研究赛事；独立许可、固定计划和独占派发记录。"""
import json
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime,timezone
from daily_race_plan import NeedsReview,game_day
from daily_device_source import read_device_source
from task_input_gate import wait_ready as parent_wait
from legend_catalog_research import _permit_environment,_paused,_source
from legend_catalog_return import _claim
from legend_catalog_scroll import _digest
from legend_selection_research import select_returned_research
from legend_selected_run import run_selected_legend,LEGEND_SELECTED_SEGMENTS
from race_character_filter import (FILTER_CELLS,SETTINGS_INTENT_POINT,FILTER_INTENT_POINT,APPLY_INTENT_POINT)

AUTH_FIELDS={"schema","authorized","request_id","source_identity","game_day",
             "selection_sha256","tickets","approval_id","user_confirmation_reference"}


def validate_authorization(auth,selection_file):
    path=Path(selection_file);selection=json.loads(path.read_bytes());b=selection.get("binding",{})
    if (type(auth) is not dict or set(auth)!=AUTH_FIELDS
            or auth["schema"]!="legend-race-authorization/1" or auth["authorized"] is not True
            or type(auth["tickets"]) is not int or auth["tickets"]!=1
            or any(type(auth[k]) is not str or not auth[k].strip()
                   for k in ("approval_id","user_confirmation_reference","request_id","source_identity","game_day"))
            or any(auth[k]!=b.get(k) for k in ("request_id","source_identity","game_day"))
            or auth["selection_sha256"]!=_digest(path)
            or selection.get("status")!="completed" or selection.get("new_verified") is not True
            or selection.get("tickets_before")!=1 or selection.get("submitted") is not False
            or selection.get("can_submit") is not False):
        raise NeedsReview("传奇单票授权与原选择回执不符")
    return auth


def run_race_research(nav,catalog_directory,return_directory,selection_directory,directory,*,
                      authorization,read_authorization,expected_protected,read_protected,
                      read_settings,guard,ocr_saved_frame,read_current_source=read_device_source,
                      wait_ready=parent_wait,clock=None,recognize_image=None):
    catalog=Path(catalog_directory).resolve();returned=Path(return_directory).resolve()
    selected=Path(selection_directory).resolve();root=Path(directory).resolve()
    if any(root==p or root.is_relative_to(p) or p.is_relative_to(root) for p in (catalog,returned,selected)):
        raise NeedsReview("赛事研究目录必须独立")
    selection_file=selected/"selection/selection.json"
    auth=json.loads(json.dumps(validate_authorization(authorization,selection_file)))
    def forbidden(*a,**k):raise NeedsReview("赛事研究不重做选择或回主页")
    selection=select_returned_research(SimpleNamespace(shot=forbidden,tap=forbidden),
        catalog,returned,selected,request_id=auth["request_id"],expected_protected=expected_protected,
        read_protected=read_protected,read_settings=read_settings,guard=guard,ocr_saved_frame=ocr_saved_frame,
        recognize_image=recognize_image,read_current_source=read_current_source,
        wait_ready=wait_ready,clock=clock,monotonic=forbidden)
    source=json.loads((catalog/"request.json").read_bytes())
    prior=json.loads((selected/"request.json").read_bytes())
    evidence=dict(prior["originals"])
    evidence.update(selection["evidence"])
    evidence.update({str(p):_digest(p) for p in (selected/"request.json",selection_file)})
    binding=dict(schema="legend_race_research/1",directory=str(root),authorization=auth,originals=evidence)
    request=root/"request.json";execution=root/"race";completion=root/"completion.json"
    def unchanged():
        if any(_digest(p)!=h for p,h in evidence.items()):
            raise NeedsReview("传奇赛事原选择证据变化")
        if request.exists() and json.loads(request.read_bytes())!=binding:
            raise NeedsReview("传奇赛事原请求或授权变化")
    unchanged()
    if not request.exists() and root.exists() and any(root.iterdir()):
        raise NeedsReview("赛事已有证据但原请求缺失")
    def run(navigation,check,wait,authorize,current_clock):
        return run_selected_legend(navigation,execution,selection=selection,selection_file=selection_file,
            guard=check,wait_ready=wait,restart_home=forbidden,submission_guard=authorize,clock=current_clock)
    if completion.exists():
        receipt=json.loads(completion.read_bytes())
        if receipt.get("binding")!=binding:raise NeedsReview("完成赛事绑定变化")
        for p,h in receipt["evidence"].items():
            if not Path(p).resolve().is_relative_to(root) or _digest(p)!=h:
                raise NeedsReview("完成赛事证据变化")
        result=run(None,forbidden,forbidden,forbidden,forbidden)
        if result!=receipt["result"]:raise NeedsReview("完成赛事结果变化")
        return result
    clock=clock or (lambda:datetime.now(timezone.utc))
    env=_permit_environment()
    def local():
        if guard() is not True or _permit_environment()!=env:
            raise NeedsReview("传奇赛事父许可变化")
        _paused(read_settings())
        if (read_protected()!=expected_protected or game_day(clock())!=auth["game_day"]
                or read_authorization()!=auth):
            raise NeedsReview("传奇赛事原保护、游戏日或报名许可变化")
        if guard() is not True or _permit_environment()!=env:
            raise NeedsReview("传奇赛事检查后父许可变化")
    def ready():
        local();wait_ready();local()
        actual=_source(read_current_source(),env["MAAUMA_LOADING_ADDRESS"])
        local()
        if actual!=source["source"]:raise NeedsReview("传奇赛事实时来源变化")
        unchanged()
        return True
    ready()
    if not request.exists():
        root.mkdir(parents=True,exist_ok=True);_claim(request,binding)
    dispatch=root/"dispatch";dispatch.mkdir(exist_ok=True)
    class Navigation:
        def shot(self,destination):
            ready();dest=Path(destination).resolve()
            if not dest.is_relative_to(execution) or dest.exists():
                raise NeedsReview("赛事截图越界或覆盖")
            return nav.shot(str(dest))
        def ocr_saved_frame(self,frame,*args,**kwargs):
            ready();p=Path(frame).resolve()
            if not p.is_relative_to(execution) or not p.is_file():raise NeedsReview("赛事OCR越界")
            before=_digest(p);value=ocr_saved_frame(str(p),*args,**kwargs)
            ready()
            if _digest(p)!=before:raise NeedsReview("赛事OCR原帧变化")
            return value
        def tap(self,x,y,wait):
            ready()
            race=json.loads((execution/"race.json").read_bytes())
            if race.get("request_id")!=auth["request_id"] or race.get("status")!="running":
                raise NeedsReview("赛事派发缺少原运行请求")
            filt=execution/"runner-filter/filter.json"
            point=[x,y]
            if tuple(point) in (SETTINGS_INTENT_POINT,FILTER_INTENT_POINT,APPLY_INTENT_POINT,*FILTER_CELLS.values()):
                state=json.loads(filt.read_bytes())
                identity="legend:"+auth["request_id"]+":"+sha256(json.dumps(race["binding"],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
                actions=state.get("actions",[])
                if (state.get("request_identity")!=identity or not actions or wait!=1
                        or actions[-1].get("phase")!=state.get("phase") or actions[-1].get("point")!=point):
                    raise NeedsReview("赛事筛选派发缺少原意图")
                phase=state["phase"]
                expected={"settings_intent":SETTINGS_INTENT_POINT,"filter_intent":FILTER_INTENT_POINT,"apply_intent":APPLY_INTENT_POINT}
                if phase=="toggle_intent":
                    pending=state.get("pending",{})
                    if pending.get("label") not in FILTER_CELLS:
                        raise NeedsReview("未知筛选选项")
                    expected[phase]=FILTER_CELLS[pending["label"]]
                if expected.get(phase)!=tuple(point):raise NeedsReview("筛选意图坐标不符")
                key="filter-%03d"%(len(actions)-1);intent=filt
            else:
                intent=execution/"chain.json";state=json.loads(intent.read_bytes())
                index=state.get("segment_index")
                if type(index) is not int or not 0<=index<len(LEGEND_SELECTED_SEGMENTS):
                    raise NeedsReview("赛事步骤索引不符")
                name,taps,checkpoint=LEGEND_SELECTED_SEGMENTS[index]
                plan=sha256(json.dumps(LEGEND_SELECTED_SEGMENTS,allow_nan=False).encode()).hexdigest()
                if (state.get("status")!="intent" or state.get("task_id")!="legend-selected"
                        or state.get("plan")!=plan or state.get("segment")!=name
                        or state.get("checkpoint_id")!=checkpoint or taps!=[(x,y,wait)]):
                    raise NeedsReview("赛事派发不属于原固定步骤")
                key="chain-"+name
            _claim(dispatch/(key+".json"),dict(binding=binding,key=key,point=point,wait=wait,
                 intent_sha256=_digest(intent),outcome="unknown"))
            ready()  # 许可/保护在落盘后变化时不发送，原意图仍不重放。
            return nav.tap(x,y,wait=wait)
    result=run(Navigation(),ready,wait_ready,ready,clock)
    ready()
    if (result.get("status")!="completed" or result.get("tickets_after")!=0
            or result.get("selection_verified") is not True or result.get("result") not in ("win","lose")
            or not (dispatch/"chain-submit.json").is_file()):
        raise NeedsReview("传奇赛事完成结果或原报名记录不足")
    recorded={str(p):_digest(p) for p in root.rglob("*") if p.is_file()}
    _claim(completion,dict(binding=binding,result=result,evidence=recorded))
    return result
