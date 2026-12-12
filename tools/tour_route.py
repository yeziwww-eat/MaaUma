"""已有逐场巡演请求绑定与结果核对；不创建批次或推算实际结束时间。"""
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import re
import json
import os
from dataclasses import asdict

try:
    from .nationwide_tour import TourStore, _text, _plan_json
    from .tour_venue_start import TourVenueStartStore
    from .tour_submit import TourSubmitError
    from .tour_run import run_tour
    from .route_spec import (RouteSpec, select_state_request as _select_state_request,
                             verify_state_request as _verify_state_request)
except ImportError:
    from nationwide_tour import TourStore, _text, _plan_json
    from tour_venue_start import TourVenueStartStore
    from tour_submit import TourSubmitError
    from tour_run import run_tour
    from route_spec import (RouteSpec, select_state_request as _select_state_request,
                            verify_state_request as _verify_state_request)

TOUR_WAITING = 10


@dataclass(frozen=True)
class TourRequest:
    ledger_id: str
    job_id: str
    plan_sha256: str

    def validate(self):
        _text(self.job_id)
        for value,length in ((self.ledger_id,32),(self.plan_sha256,64)):
            if type(value) is not str or re.fullmatch(r"[a-f0-9]{%d}" % length,value) is None:
                raise TourSubmitError("巡演原请求身份或摘要非法")
        return self

    def argv(self):
        self.validate()
        return ["--engine-owned","--ledger-id",self.ledger_id,
                "--job-id",self.job_id,"--plan-sha256",self.plan_sha256]


def _digest(job):
    return hashlib.sha256(_plan_json(job.plan).encode("utf8")).hexdigest()


def select_tour_request(store):
    identity=store._identity()
    pending=[j for j in store.snapshot() if j.state!="completed"]
    if store._identity()!=identity:
        raise TourSubmitError("巡演账本读取期间身份变化")
    if not pending:
        return None
    if len(pending)!=1 or pending[0].execution_mode!="per_venue":
        raise TourSubmitError("仅支持唯一原逐场批次，不转换整批模式")
    job=pending[0]
    return TourRequest(identity,job.id,_digest(job)).validate()


def verify_tour_request(store,request):
    if type(request) is not TourRequest:
        raise TourSubmitError("缺少原巡演请求")
    request.validate()
    if store._identity()!=request.ledger_id:
        raise TourSubmitError("巡演账本身份已变化")
    jobs=tuple(store.snapshot())
    job=next((j for j in jobs if j.id==request.job_id),None)
    if (job is None or job.execution_mode!="per_venue" or _digest(job)!=request.plan_sha256
            or any(j.id!=request.job_id and j.state!="completed" for j in jobs)):
        raise TourSubmitError("原巡演缺失、计划变化或其他批次未决")
    progress=TourVenueStartStore(store).snapshot(job.id)
    if (progress.job!=job or tuple(store.snapshot())!=jobs
            or store._identity()!=request.ledger_id):
        raise TourSubmitError("巡演请求核对期间快照变化")
    return progress


def request_outcome(store,request,*,now):
    if type(now) is not datetime or now.tzinfo is None or now.utcoffset() is None:
        raise TourSubmitError("巡演结果核对时间必须含时区")
    p=verify_tour_request(store,request)
    if now<p.job.updated_at:
        raise TourSubmitError("巡演核对时间倒退")
    if p.job.state=="completed":
        return {"status":"completed","job_id":request.job_id,"next_check_at":None}
    ends=[v.actual_end_at for v in p.venues if v.state=="running"]
    if (ends and all(v.state in ("running","completed") for v in p.venues)
            and min(ends)>now):
        return {"status":"waiting","job_id":request.job_id,"next_check_at":min(ends).isoformat()}
    return {"status":"needs_review","job_id":request.job_id,"next_check_at":None}


def run_tour_request(store,request,*,adapters,read_configuration,clock=None,max_steps=16):
    verify_tour_request(store,request)
    clock=clock or (lambda:datetime.now(timezone.utc))
    result=run_tour(TourVenueStartStore(store),job_id=request.job_id,adapters=adapters,
                    read_configuration=read_configuration,clock=clock,max_steps=max_steps)
    actual=request_outcome(store,request,now=clock())
    if result!=actual or actual["status"] not in ("waiting","completed"):
        raise TourSubmitError("巡演流程结果与原账本不符")
    return result


def run_tour_request_script(store,request,*,emit=print,**kwargs):
    import json
    result=run_tour_request(store,request,**kwargs)
    emit(json.dumps(result,ensure_ascii=False))
    return 0 if result["status"]=="completed" else TOUR_WAITING


STATE_SPEC = RouteSpec("tour.sqlite3", TourStore, select_tour_request, verify_tour_request)


def select_tour_state_request(root):
    return _select_state_request(STATE_SPEC, root)


def verify_tour_state_request(root,request):
    return _verify_state_request(STATE_SPEC, root, request)


def tour_state_outcome(root,request,*,now):
    return request_outcome(STATE_SPEC.ledger(root),request,now=now)


def verify_tour_execution_source(root, request):
    """正式入口必须有原请求的真实来源；不把请求ID或测试许可当场次证据。"""
    try:
        from .tour_verified_source import source_path, load_tour_source, publish_rotation_source
    except ImportError:
        from tour_verified_source import source_path, load_tour_source, publish_rotation_source
    store = STATE_SPEC.ledger(root)
    progress = verify_tour_request(store, request)
    if progress.job.version == 1 and progress.job.request_key.startswith("rotation-"):
        publish_rotation_source(root, store, request)
    source = load_tour_source(source_path(root, request), store, request)
    required = {v.ordinal for v in progress.venues if v.state != "planned"}
    if not required <= set(source["entries"]):
        raise TourSubmitError("原已开始场次缺少槽位来源，禁止恢复或重新准备")
    if verify_tour_request(store, request) != progress:
        raise TourSubmitError("核来源期间原巡演变化")
    return source


def bind_execution_route(root, request, progress, *, live_directory):
    """路线首次落盘后不可切换，避免未知领取在另一个目录重建结果日志。"""
    try:
        from .tour_verified_source import source_path
    except ImportError:
        from tour_verified_source import source_path
    store = STATE_SPEC.ledger(root)
    if verify_tour_request(store, request) != progress:
        raise TourSubmitError("绑定路线前原巡演变化")
    sf = source_path(root, request)
    directory = Path(root) / "tour_routes" / sf.stem
    marker = directory / "request.json"
    expected = dict(version=1, request=asdict(request))
    if marker.exists():
        value = json.loads(marker.read_bytes())
        if (type(value) is not dict or set(value) != {"version", "request", "mode"}
                or type(value["version"]) is not int or value["version"] != 1
                or value["request"] != expected["request"] or value["mode"] not in ("live", "due")):
            raise TourSubmitError("原执行路线绑定不符")
        return value["mode"]
    # 缺标记但已有任何执行证据，不能靠猜目录接管或抹掉旧日志。
    prior = (Path(live_directory), Path(root)/"tour-recovery"/sf.stem,
             Path(root)/"tour-recovery-navigation"/sf.stem, directory)
    if any(p.exists() and any(p.iterdir()) for p in prior):
        raise TourSubmitError("原执行证据存在但路线绑定缺失，禁止重建")
    mode = "due" if all(v.state in ("running", "due_unclaimed", "claim_uncertain", "completed")
                        and v.actual_end_at is not None for v in progress.venues) else "live"
    directory.mkdir(parents=True, exist_ok=True)
    with marker.open("x", encoding="utf8") as stream:
        json.dump(dict(expected, mode=mode), stream, ensure_ascii=False, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    return mode
