"""原返回任务的一次选卡研究适配；不报名，父任务必须持有原设备租约。"""
import json
import time
from datetime import datetime,timezone
from pathlib import Path
from types import SimpleNamespace
from daily_race_plan import NeedsReview,game_day
from daily_device_source import read_device_source
from task_input_gate import wait_ready as parent_wait_ready
from legend_catalog_research import _permit_environment,_paused,_source
from legend_catalog_return import _claim
from legend_checked_input import checked_tap, recheck_candidate
from legend_catalog_scroll import _digest
from legend_return_research import run_return_research
from legend_return_select import select_returned_legend,MAX_CAPTURE_AGE_SECONDS


def select_returned_research(nav,catalog_directory,return_directory,directory,*,request_id,
                             expected_protected,read_protected,read_settings,guard,ocr_saved_frame,
                             recognize_image=None,read_current_source=read_device_source,
                             wait_ready=parent_wait_ready,clock=None,monotonic=None):
    catalog=Path(catalog_directory).resolve();returned=Path(return_directory).resolve();root=Path(directory).resolve()
    if any(root==p or root.is_relative_to(p) or p.is_relative_to(root) for p in (catalog,returned)):
        raise NeedsReview("选择研究目录必须独立")
    def forbidden(*a,**k):raise NeedsReview("选择只接受已经完成的原返回观察")
    sequence_path=returned/"sequence/sequence.json"
    if (not sequence_path.is_file() or json.loads(sequence_path.read_bytes()).get("status")!="observed_target"):
        raise NeedsReview("选择没有原返回完成观察")
    # 原返回验证必须零输入；不能借选择入口启动缺失的目录返回。
    result=run_return_research(SimpleNamespace(shot=forbidden,swipe=forbidden),catalog,returned,
        request_id=request_id,expected_protected=expected_protected,read_protected=read_protected,
        read_settings=read_settings,guard=guard,ocr_saved_frame=ocr_saved_frame,
        recognize_image=recognize_image,read_current_source=read_current_source,
        wait_ready=wait_ready,clock=clock,max_steps=40)
    request=json.loads((catalog/"request.json").read_bytes())
    capture=json.loads((catalog/"capture/capture.json").read_bytes())
    files=[catalog/"request.json",catalog/"capture/capture.json",catalog/"target.json",
           returned/"request.json",sequence_path]
    evidence={str(p):_digest(p) for p in files}
    evidence.update({str(Path(p["frame"]).resolve()):p["sha256"] for p in capture["pages"]+capture["bottom"]})
    evidence.update(result["evidence"])
    binding=dict(schema="legend_selection_research/1",request_id=request_id,directory=str(root),
        game_day=request["game_day"],source_identity=request["source_identity"],originals=evidence)
    path=root/"request.json";selection=root/"selection"
    def unchanged():
        if any(_digest(p)!=h for p,h in evidence.items()):raise NeedsReview("选择研究原证据变化")
        if path.exists() and json.loads(path.read_bytes())!=binding:raise NeedsReview("选择研究请求变化")
    if path.exists():
        if json.loads(path.read_bytes())!=binding:raise NeedsReview("选择研究只允许原绑定恢复")
    elif root.exists() and any(root.iterdir()):
        raise NeedsReview("选择研究已有证据但请求缺失")
    unchanged()
    def run(navigation,ready,wait,read,recognize,current_clock,current_monotonic):
        return select_returned_legend(navigation,selection,sequence_file=sequence_path,
            request_id=request_id,source_identity=request["source_identity"],guard=ready,wait_ready=wait,
            ocr_saved_frame=read,recognize_image=recognize,clock=current_clock,monotonic=current_monotonic)
    journal=selection/"selection.json"
    if path.exists() and journal.exists() and json.loads(journal.read_bytes()).get("status")=="completed":
        return run(nav,forbidden,forbidden,forbidden,forbidden,forbidden,forbidden)
    clock=clock or (lambda:datetime.now(timezone.utc));monotonic=monotonic or time.monotonic
    env=_permit_environment()
    def parent_ready():
        if guard() is not True or _permit_environment()!=env:raise NeedsReview("选择研究父许可拒绝或变化")
    def local_ready():
        parent_ready();_paused(read_settings())
        if read_protected()!=expected_protected or game_day(clock())!=request["game_day"]:
            raise NeedsReview("选择研究原保护或游戏日变化")
        parent_ready()
    def final_ready():
        local_ready()
        actual=_source(read_current_source(),env["MAAUMA_LOADING_ADDRESS"])
        local_ready()
        if actual!=request["source"]:raise NeedsReview("选择研究实时来源变化")
        unchanged()
        return True
    def ready():
        local_ready();wait_ready()
        return final_ready()
    ready()
    if not path.exists():
        root.mkdir(parents=True,exist_ok=True);_claim(path,binding)
    fresh=None
    class Navigation:
        def shot(self,destination):
            nonlocal fresh
            ready();dest=Path(destination).resolve()
            if dest.parent!=selection or dest.exists():raise NeedsReview("选择截图越界或试图覆盖")
            started=monotonic()
            value=nav.shot(str(dest))
            if value is True and dest.name.startswith("candidate-"):
                fresh=dict(frame=str(dest),sha256=_digest(dest),started=started)
            return value
        def tap(self,x,y,wait):
            intent_raw=journal.read_bytes()
            def before_input():
                return self.check_input(x,y,wait,intent_raw)
            return checked_tap(nav,x,y,wait=wait,recheck=before_input)
        def check_input(self,x,y,wait,intent_raw):
            def check():
                final_ready()
                if journal.read_bytes()!=intent_raw:
                    raise NeedsReview("NEW等待期间或最终复核期间原意图变化")
                return True
            check()
            intent=json.loads(intent_raw);proof=intent.get("candidate",{})
            bound=intent.get("binding",{})
            if (intent.get("status")!="intent" or bound.get("request_id")!=request_id
                    or bound.get("source_identity")!=request["source_identity"]
                    or bound.get("game_day")!=request["game_day"]
                    or intent.get("target")!=result["result"]["name"]
                    or proof.get("name")!=intent["target"] or intent.get("point")!=[x,y] or wait!=4
                    or not (selection/"dispatch.json").is_file()
                    or json.loads((selection/"dispatch.json").read_bytes())!=dict(
                        binding=bound,point=[x,y],outcome="unknown",candidate_sha256=proof.get("frame_sha256"))):
                raise NeedsReview("选择派发缺少原目标意图")
            if (fresh is None or proof.get("frame")!=fresh["frame"] or proof.get("frame_sha256")!=fresh["sha256"]
                    or _digest(fresh["frame"])!=fresh["sha256"]):
                raise NeedsReview("选择必须使用本次调用新采集的候选帧")
            bx,by,bw,bh=proof["box"]
            if [x,y]!=[bx+bw/2,by+bh/2]:raise NeedsReview("选择点击不是已核目标卡框中心")
            if not 0<=monotonic()-fresh["started"]<=MAX_CAPTURE_AGE_SECONDS:
                raise NeedsReview("父许可等待后候选帧已过期")
            _claim(root/"dispatch.json",dict(binding=binding,point=[x,y],outcome="unknown",
                                            candidate_sha256=fresh["sha256"]))
            parent_dispatch=(root/"dispatch.json").read_bytes()
            child_dispatch=(selection/"dispatch.json").read_bytes()
            recheck_candidate(result["binding"]["target"],proof,mode="new",guard=check,
                ocr_saved_frame=ocr_saved_frame,recognize_image=recognize_image)
            check()
            if ((root/"dispatch.json").read_bytes()!=parent_dispatch
                    or (selection/"dispatch.json").read_bytes()!=child_dispatch
                    or _digest(fresh["frame"])!=fresh["sha256"]):
                raise NeedsReview("NEW最终复核期间派发或新帧变化")
            # OCR、来源核对及落盘也计入期限；这里之后没有再次等待许可。
            if not 0<=monotonic()-fresh["started"]<=MAX_CAPTURE_AGE_SECONDS:
                raise NeedsReview("最终派发前候选帧已过期")
            return True
    selected=run(Navigation(),ready,wait_ready,ocr_saved_frame,recognize_image,clock,monotonic)
    ready()
    return selected
