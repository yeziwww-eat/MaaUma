"""返回目标的原目录研究适配。只使用已有交接及独立底部稳定帧。"""
import json
from datetime import datetime,timezone
from hashlib import sha256
from pathlib import Path
from daily_race_plan import NeedsReview,game_day
from daily_device_source import read_device_source
from task_input_gate import wait_ready as parent_wait_ready
from legend_catalog_research import _permit_environment,_paused,_source
from legend_catalog_handoff import prepare_catalog_target
from legend_catalog_bounds import verify_legend_sequence_bounds
from legend_catalog_layout import read_legend_card_boxes
from legend_catalog_return import GESTURE,_claim
from legend_return_sequence import run_legend_return


def run_return_research(nav,catalog_directory,directory,*,request_id,expected_protected,
                        read_protected,read_settings,guard,ocr_saved_frame,
                        recognize_image=None,read_current_source=read_device_source,
                        wait_ready=parent_wait_ready,clock=None,max_steps=40):
    if (type(request_id) is not str or not request_id.strip()
            or type(expected_protected) is not dict or not expected_protected
            or type(max_steps) is not int or not 1<=max_steps<=40):
        raise NeedsReview("返回研究缺少原请求、保护基线或预算")
    catalog=Path(catalog_directory).resolve();root=Path(directory).resolve()
    if catalog==root or root.is_relative_to(catalog) or catalog.is_relative_to(root):
        raise NeedsReview("返回研究与原采集目录必须分离")
    originals={str(p):p.read_bytes() for p in
               (catalog/"request.json",catalog/"capture/capture.json",catalog/"target.json")}
    request=json.loads(originals[str(catalog/"request.json")])
    capture=json.loads(originals[str(catalog/"capture/capture.json")])
    if (request.get("request_id")!=request_id or request.get("protected")!=expected_protected
            or sha256(json.dumps(request.get("source"),sort_keys=True,ensure_ascii=False).encode()).hexdigest()
                !=request.get("source_identity")):
        raise NeedsReview("返回研究原请求来源或保护不符")
    def forbidden(*a,**k):raise NeedsReview("返回研究须已有完成目标交接")
    if len(capture.get("bottom",[]))!=2:
        raise NeedsReview("返回研究没有阳性目标或独立底部稳定帧")
    pages=capture["pages"];bottom=capture["bottom"]
    try:
        verify_legend_sequence_bounds(pages[0]["frame"],pages[-1]["frame"],bottom[0]["frame"],bottom[1]["frame"])
    except ValueError as exc:
        raise NeedsReview("返回研究原首尾稳定帧无效") from exc
    # 只从原第二独立稳定底帧开始；不接受调用方任意起点。
    start=dict(frame=bottom[1]["frame"],sha256=bottom[1]["sha256"],
               layout=json.loads(json.dumps(read_legend_card_boxes(bottom[1]["frame"]))))
    frames={str(Path(p["frame"]).resolve()):p["sha256"] for p in pages+bottom}
    def unchanged():
        if any(Path(p).read_bytes()!=raw for p,raw in originals.items()):
            raise NeedsReview("返回研究原请求、采集或目标交接变化")
        if any(sha256(Path(p).read_bytes()).hexdigest()!=h for p,h in frames.items()):
            raise NeedsReview("返回研究原始采集帧变化")
    unchanged()
    binding=dict(schema="legend_return_research/1",request_id=request_id,directory=str(root),
        source_identity=request["source_identity"],game_day=request["game_day"],max_steps=max_steps,
        originals={p:sha256(raw).hexdigest() for p,raw in originals.items()})
    path=root/"request.json"
    if path.exists():
        if json.loads(path.read_bytes())!=binding:raise NeedsReview("返回研究只能续接原请求和预算")
    elif root.exists() and any(root.iterdir()):
        raise NeedsReview("返回研究已有证据但请求丢失")
    sequence=root/"sequence"
    def run(navigation,ready,wait,read,recognize,current_clock):
        return run_legend_return(navigation,sequence,request_id=request_id,
            source_identity=request["source_identity"],target=handoff["target"],expected_start=start,
            expected_game_day=request["game_day"],guard=ready,wait_ready=wait,ocr_saved_frame=read,
            recognize_image=recognize,clock=current_clock,max_steps=max_steps)
    state_file=sequence/"sequence.json"
    clock=clock or (lambda:datetime.now(timezone.utc))
    env=_permit_environment()
    def parent_ready():
        if guard() is not True or _permit_environment()!=env:
            raise NeedsReview("返回研究父许可拒绝或变化")
    def local_ready():
        parent_ready()
        _paused(read_settings())
        if read_protected()!=expected_protected or game_day(clock())!=request["game_day"]:
            raise NeedsReview("返回研究保护基线或游戏日变化")
        parent_ready()
    def ready():
        local_ready();wait_ready();local_ready()
        actual=_source(read_current_source(),env["MAAUMA_LOADING_ADDRESS"])
        local_ready()
        if actual!=request["source"]:raise NeedsReview("返回研究实时设备来源变化")
        unchanged()
        if path.exists() and json.loads(path.read_bytes())!=binding:
            raise NeedsReview("返回研究请求在运行中变化")
        return True
    ready()
    handoff=prepare_catalog_target(catalog,request_id=request_id,source_identity=request["source_identity"],
        guard=ready,ocr_saved_frame=ocr_saved_frame,recognize_image=recognize_image)
    if handoff["status"]!="observed_target":
        raise NeedsReview("返回研究没有阳性目标交接")
    if path.exists() and state_file.exists() and json.loads(state_file.read_bytes()).get("status")=="observed_target":
        return run(nav,forbidden,forbidden,forbidden,forbidden,forbidden)
    if not path.exists():
        root.mkdir(parents=True,exist_ok=True);_claim(path,binding)
    class Navigation:
        def shot(self,destination):
            ready();dest=Path(destination).resolve()
            if not dest.is_relative_to(sequence) or dest.exists():
                raise NeedsReview("返回截图越界或试图覆盖")
            return nav.shot(str(dest))
        def swipe(self,x1,y1,x2,y2,ms):
            ready()
            if [x1,y1,x2,y2,ms]!=GESTURE:raise NeedsReview("返回研究拒绝其他手势")
            session=json.loads(state_file.read_bytes())
            if session.get("status")!="scrolling" or session.get("binding",{}).get("request_id")!=request_id:
                raise NeedsReview("返回派发缺少原编排状态")
            index=len(session["steps"])
            if not 0<=index<max_steps:raise NeedsReview("返回派发超出预算")
            child_root=sequence/("step-%03d"%index)
            child=json.loads((child_root/"return.json").read_bytes())
            child_binding=child.get("binding",{})
            if (child.get("status")!="intent"
                    or child_binding.get("request_id")!=request_id+":return:%03d"%index
                    or child_binding.get("source_identity")!=request["source_identity"]
                    or child_binding.get("game_day")!=request["game_day"]
                    or child_binding.get("gesture")!=GESTURE
                    or not (child_root/"dispatch.json").is_file()):
                raise NeedsReview("返回派发缺少原子步骤意图")
            before=Path(child["before"]["frame"]).resolve()
            if not before.is_relative_to(child_root) or sha256(before.read_bytes()).hexdigest()!=child["before"]["sha256"]:
                raise NeedsReview("返回派发原截图变化")
            ledger=root/"dispatch";ledger.mkdir(exist_ok=True)
            _claim(ledger/("%03d.json"%index),dict(request_id=request_id,index=index,
                outcome="unknown",gesture=GESTURE,child_sha256=sha256((child_root/"return.json").read_bytes()).hexdigest()))
            return nav.swipe(x1,y1,x2,y2,ms=ms)
    result=run(Navigation(),ready,wait_ready,ocr_saved_frame,recognize_image,clock)
    ready()
    return result
