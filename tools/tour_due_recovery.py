"""原已开始巡演的有界领取接续；不导航、不准备、不创建或重启场次。"""
from dataclasses import asdict,replace
from datetime import datetime,timezone
from hashlib import sha256
import json,os
from pathlib import Path
try:
    from .tour_route import verify_tour_request,request_outcome,run_tour_request
    from .tour_verified_source import source_path,load_tour_source
    from .tour_live_adapters import TourLiveAdapter
    from .tour_live_binding import _SavedFrameNav
    from .tour_due_binding import read_due_binding
    from .tour_submit import TourSubmitError
except ImportError:
    from tour_route import verify_tour_request,request_outcome,run_tour_request
    from tour_verified_source import source_path,load_tour_source
    from tour_live_adapters import TourLiveAdapter
    from tour_live_binding import _SavedFrameNav
    from tour_due_binding import read_due_binding
    from tour_submit import TourSubmitError


def _claim(path,value):
    with path.open("x",encoding="utf8") as f:
        json.dump(value,f,ensure_ascii=False,sort_keys=True)
        f.flush();os.fsync(f.fileno())


def run_tour_due_recovery(store,request,nav,*,read_configuration,guard,serial_owner,clock=None):
    clock=clock or (lambda:datetime.now(timezone.utc))
    original=verify_tour_request(store,request)
    outcome=request_outcome(store,request,now=clock())
    if outcome["status"] in ("waiting","completed"):
        return outcome  # 原实际计时未到/已归档：零设备、零配置、零来源读取。
    def origin(p):
        if (any(v.state not in ("running","due_unclaimed","claim_uncertain","completed") for v in p.venues)
                or any(v.intent_at is None or v.actual_end_at is None for v in p.venues)):
            raise TourSubmitError("领取接续仅允许原已开始且有实际计时的场次")
        return [(v.ordinal,v.venue_id,v.character_ids,v.intent_at,v.actual_end_at) for v in p.venues]
    original_identity=origin(original)
    if not callable(guard) or not callable(read_configuration):
        raise TourSubmitError("领取接续缺少父门禁或原配置读取器")
    sf=source_path(store.path.parent,request)
    source_digest=sha256(sf.read_bytes()).hexdigest()
    source=load_tour_source(sf,store,request)
    if sha256(sf.read_bytes()).hexdigest()!=source_digest:
        raise TourSubmitError("原来源读取期间变化")
    if set(source["entries"])!={v.ordinal for v in original.venues}:
        raise TourSubmitError("原场次缺少完整槽位来源")
    directory=store.path.resolve().parent/"tour-recovery"/sf.stem
    binding=directory/"request.json"
    identity=dict(schema="tour_due_recovery/1",request=asdict(request),source_sha256=source_digest)
    bound=binding.exists()
    def ready():
        owner=serial_owner() if callable(serial_owner) else serial_owner
        if owner is not True:raise TourSubmitError("领取接续缺少排他设备归属")
        if origin(verify_tour_request(store,request))!=original_identity:
            raise TourSubmitError("原开始身份或实际计时变化")
        permitted=guard()
        if permitted is not None and permitted is not True:
            raise TourSubmitError("领取接续父门禁拒绝")
        if origin(verify_tour_request(store,request))!=original_identity or sha256(sf.read_bytes()).hexdigest()!=source_digest:
            raise TourSubmitError("父许可检查期间原场次或来源变化")
        if bound and (not binding.is_file() or json.loads(binding.read_bytes())!=identity):
            raise TourSubmitError("原领取接续绑定变化")
    ready()
    if binding.exists():
        if json.loads(binding.read_bytes())!=identity:raise TourSubmitError("原领取接续身份不符")
    else:
        if directory.exists() and any(directory.iterdir()):raise TourSubmitError("原领取目录缺绑定，不重建")
        directory.mkdir(parents=True,exist_ok=True);_claim(binding,identity)
    bound=True
    class DueAdapter(TourLiveAdapter):
        def _shot(self,*,hub_read=False):
            frame,observed=super()._shot(hub_read=hub_read)
            self.capture=frame,observed
            return frame,observed
        def due_binding(self,frame,expected,ordinal,stage):
            if stage!="status" or self.capture[0]!=frame:
                raise TourSubmitError("领取接续禁止开始或旧帧绑定")
            return read_due_binding(frame,expected,ordinal,slot=source["entries"][ordinal]["slot"],
                observed_at=self.capture[1],ocr_saved_frame=self.nav.ocr_saved_frame)
    adapter=DueAdapter(_SavedFrameNav(nav),directory,guard=ready,serial_owner=serial_owner,clock=clock)
    adapter.read_binding=adapter.due_binding
    result=adapter.result_adapters(slot_by_ordinal={i:e["slot"] for i,e in source["entries"].items()})
    def forbidden(*args,**kwargs):raise TourSubmitError("原领取接续禁止准备或开始新场次")
    def finish(expected,ordinal):
        ready()
        item=expected.venues[ordinal]
        mark=dict(job_id=expected.job.id,ordinal=ordinal,claim_at=item.claim_at.isoformat(),
                  claim_evidence=item.claim_evidence)
        marker=directory/("finish-started-%d.json"%ordinal)
        journal=directory/("claim-%s-%d.json"%(expected.job.id,ordinal))
        if marker.exists():
            if json.loads(marker.read_bytes())!=mark or not journal.is_file():
                raise TourSubmitError("原结果已开始但日志缺失或身份变化，禁止重建")
        else:_claim(marker,mark)
        return result.finish_claim(expected,ordinal)
    adapters=replace(result,read_start=forbidden,click_start=forbidden,prepare_start=forbidden,finish_claim=finish)
    return run_tour_request(store,request,adapters=adapters,read_configuration=read_configuration,clock=clock)
