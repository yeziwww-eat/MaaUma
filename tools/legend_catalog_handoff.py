"""采集后只读目标交接。产物不授予现场定位、选择、跳过或参赛许可。"""
import json
import os
from hashlib import sha256
from pathlib import Path
from daily_race_plan import NeedsReview
from legend_catalog_target import read_first_new_target
from legend_catalog_no_new import read_no_new_observation


def prepare_catalog_target(directory, *, request_id, source_identity, guard,
                           ocr_saved_frame, recognize_image=None):
    root = Path(directory).resolve()
    request_path = root/"request.json"
    capture_path = root/"capture/capture.json"
    output = root/"target.json"
    request_raw = request_path.read_bytes()
    capture_raw = capture_path.read_bytes()
    request, capture = json.loads(request_raw), json.loads(capture_raw)
    if (request.get("schema")!="legend_catalog_research/1"
            or request.get("directory")!=str(root)
            or request.get("request_id")!=request_id or request.get("source_identity")!=source_identity
            or capture.get("schema")!="legend_catalog_capture/1" or capture.get("status")!="captured"
            or capture.get("directory")!=str(root/"capture")
            or capture.get("request_id")!=request_id or capture.get("source_identity")!=source_identity
            or not request.get("game_day") or capture.get("game_day")!=request["game_day"]
            or capture.get("max_steps")!=request.get("max_steps")):
        raise NeedsReview("目标交接的原研究请求与采集归属不符")
    # 全部帧都必须属于本次采集目录；旧目录路径不能伪装成本次结果。
    frames = {}
    for page in capture["pages"]+capture["bottom"]:
        frame = Path(page["frame"]).resolve()
        if not frame.is_relative_to(root/"capture") or frame in frames:
            raise NeedsReview("目标交接存在越界或重复帧")
        frames[frame] = page["sha256"]
    if not frames:
        raise NeedsReview("目标交接没有原始采集帧")
    def unchanged():
        try:
            if request_path.read_bytes()!=request_raw or capture_path.read_bytes()!=capture_raw:
                raise NeedsReview("目标交接期间原请求或采集日志变化")
            if any(sha256(p.read_bytes()).hexdigest()!=digest for p,digest in frames.items()):
                raise NeedsReview("目标交接原始采集帧变化")
        except OSError as exc:
            raise NeedsReview("目标交接原请求、采集日志或原帧缺失") from exc
    binding = dict(request_id=request_id,source_identity=source_identity,
                   request_sha256=sha256(request_raw).hexdigest(),
                   capture_sha256=sha256(capture_raw).hexdigest())
    unchanged()
    saved_raw = output.read_bytes() if output.exists() else None
    if saved_raw is not None:
        saved = json.loads(saved_raw)
        if (saved.get("schema")!="legend_catalog_handoff/1"
                or saved.get("binding")!=binding
                or saved.get("status") not in ("observed_target","observed_no_new")
                or saved.get("can_select") is not False or saved.get("can_submit") is not False
                or saved.get("can_skip") is not False):
            raise NeedsReview("已有目标交接不属于原观察，不覆盖")
        key="no_new" if saved["status"]=="observed_no_new" else "target"
        target=saved.get(key,{})
        if key=="no_new" and (target.get("status")!="observed_no_new" or target.get("can_skip") is not False):
            raise NeedsReview("已有全阴性观察状态或权限不符")
        if (target.get("request_id")!=request_id or target.get("source_identity")!=source_identity
                or target.get("capture_sha256")!=binding["capture_sha256"]
                or target.get("can_select") is not False or target.get("can_submit") is not False):
            raise NeedsReview("已有目标内部归属或权限不符")
        # 旧缓存曾绕过新增NEW复核；绑定摘要相同也不能证明它经过当前校验。
        # 每次沿原帧重算，并在返回前完整比较；不补版本、不覆盖历史观察。
    def ready():
        if guard() is not True:
            raise NeedsReview("父任务拒绝只读目标交接")
        unchanged()
    def read(*args,**kwargs):
        ready()
        value=ocr_saved_frame(*args,**kwargs)
        ready()
        return value
    def recognize(*args,**kwargs):
        ready()
        value=recognize_image(*args,**kwargs)
        ready()
        return value
    ready()
    if capture.get("result",{}).get("status")=="observed_no_new":
        key,status="no_new","observed_no_new"
        observation=read_no_new_observation(capture_path,request_id=request_id,
            source_identity=source_identity,ocr_saved_frame=read)
    else:
        key,status="target","observed_target"
        observation=read_first_new_target(capture_path,request_id=request_id,source_identity=source_identity,
            ocr_saved_frame=read,recognize_image=recognize if recognize_image is not None else None)
    ready()
    saved=dict(schema="legend_catalog_handoff/1",status=status,binding=binding,
               historical_account_verified=False,requires_current_frame=True,
               scan_complete=False,can_select=False,can_skip=False,can_submit=False)
    saved[key]=observation
    # 卡框等元组落盘为列表，首次和重入必须使用同一种JSON表示。
    saved=json.loads(json.dumps(saved,ensure_ascii=False))
    if saved_raw is not None:
        ready()
        try:
            same_bytes=output.read_bytes()==saved_raw
        except OSError as exc:
            raise NeedsReview("已有目标交接在复核期间缺失，不重建") from exc
        if (not same_bytes or json.dumps(json.loads(saved_raw),sort_keys=True,ensure_ascii=False)
                !=json.dumps(saved,sort_keys=True,ensure_ascii=False)):
            raise NeedsReview("已有目标交接与本次原帧复核不符，不覆盖")
        return saved
    # 独占创建，已有结果即使损坏也不会覆盖。写入中断只留下待复核记录。
    try:
        with output.open("x",encoding="utf8") as stream:
            json.dump(saved,stream,ensure_ascii=False,indent=2)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as exc:
        raise NeedsReview("目标交接已由另一调用创建，不覆盖") from exc
    return saved
