"""将原首NEW观察与另一保存帧配准；不证明现场新鲜度或授权点击。"""
import json
from hashlib import sha256
from pathlib import Path
from daily_race_plan import NeedsReview
from legend_catalog_layout import read_legend_card_boxes
from legend_catalog_overlap import measure_legend_overlap
from legend_catalog_ocr import read_legend_catalog_controls
from legend_catalog_marker import read_legend_new_marker
from legend_catalog_navigate import read_legend_card_names_saved
from legend_catalog_target_name import resolve_target_name


def read_relocated_target(target,frame,*,request_id,source_identity,guard,ocr_saved_frame,
                          recognize_image=None):
    return _read_relocated_target(target,frame,request_id=request_id,source_identity=source_identity,
        guard=guard,ocr_saved_frame=ocr_saved_frame,recognize_image=recognize_image,mode="new")


def read_relocated_name_target(target,frame,*,request_id,source_identity,guard,ocr_saved_frame,
                               recognize_image=None):
    """姓名有独立schema与原请求摘要；不接受NEW目标来冒充姓名请求。"""
    if (type(target) is not dict or target.get("mode")!="name"
            or type(target.get("name_request_sha256")) is not str
            or len(target["name_request_sha256"])!=64):
        raise NeedsReview("姓名重新定位缺少原姓名请求摘要")
    return _read_relocated_target(target,frame,request_id=request_id,source_identity=source_identity,
        guard=guard,ocr_saved_frame=ocr_saved_frame,recognize_image=recognize_image,mode="name")


def _read_relocated_target(target,frame,*,request_id,source_identity,guard,ocr_saved_frame,
                           recognize_image,mode):
    """仅共享图像配准和卡框核名；姓名分支不借用NEW许可。"""
    if (type(target) is not dict or target.get("schema")!=("legend_catalog_target/1" if mode=="new" else "legend_name_target/1")
            or target.get("status")!="observed_target" or target.get("request_id")!=request_id
            or target.get("source_identity")!=source_identity
            or not isinstance(target.get("name"),str) or not target["name"]
            or target.get("can_select") is not False or target.get("can_submit") is not False):
        raise NeedsReview("重新定位缺少原目录目标观察")
    original=json.dumps(target,ensure_ascii=False,sort_keys=True)
    source=Path(target["frame"]).resolve();frame=Path(frame).resolve()
    if source==frame:raise NeedsReview("重新定位不能复用目标原帧路径")
    digest=sha256(frame.read_bytes()).hexdigest()
    def ready():
        if guard() is not True:raise NeedsReview("父任务拒绝目标重新定位")
        if (json.dumps(target,ensure_ascii=False,sort_keys=True)!=original
                or sha256(source.read_bytes()).hexdigest()!=target["frame_sha256"]
                or sha256(frame.read_bytes()).hexdigest()!=digest):
            raise NeedsReview("重新定位期间原目标或帧证据变化")
    def read(*a,**k):
        ready();result=ocr_saved_frame(*a,**k);ready()
        return result
    def recognize(*a,**k):
        ready();result=recognize_image(*a,**k);ready()
        return result
    ready()
    controls=read_legend_catalog_controls(str(frame),ocr_saved_frame=read)
    prior=read_legend_card_boxes(source)
    originals=[c for c in prior["cards"] if list(c["box"])==target["box"]]
    if len(originals)!=1:raise NeedsReview("原目标卡框已不属于原图")
    card=originals[0]
    current=read_legend_card_boxes(frame)
    measured=measure_legend_overlap(str(source),str(frame))
    matches=[c for c in measured["candidates"]
             if c["first_row"]==card["row"] and c["worst_mae"]<=10
             and len(c["cards"])>=2 and card["column"] in [v["column"] for v in c["cards"]]]
    if len(matches)!=1:raise NeedsReview("目标所在行未唯一配准，不能按旧坐标选择")
    match=matches[0]
    choices=[c for c in current["cards"] if c["row"]==match["second_row"] and c["column"]==card["column"]]
    if len(choices)!=1:raise NeedsReview("重新定位目标不是完整可见卡")
    chosen=choices[0]
    evidence=None
    if mode=="new":
        marker,evidence=read_legend_new_marker(str(frame),chosen["box"],ocr_saved_frame=read)
        if marker is not True:raise NeedsReview("重新定位目标NEW未核实")
    names=read_legend_card_names_saved(str(frame),ocr_saved_frame=read)["cards"]
    names=[c for c in names if tuple(c["box"])==tuple(chosen["box"])]
    if len(names)!=1:raise NeedsReview("重新定位目标姓名卡框不符")
    name=names[0]
    if not name.get("name"):
        if recognize_image is None:raise NeedsReview("重新定位目标姓名未知")
        name=resolve_target_name(str(frame),name,recognize_image=recognize)
    if name["name"]!=target["name"]:raise NeedsReview("重新定位姓名与原请求目标不同")
    ready()
    return dict(schema="legend_target_relocation/1" if mode=="new" else "legend_name_relocation/1",status="observed_local_match",
        request_id=request_id,source_identity=source_identity,
        target_sha256=sha256(original.encode()).hexdigest(),original_position=target["position"],
        original_frame=str(source),original_frame_sha256=target["frame_sha256"],
        frame=str(frame),frame_sha256=digest,name=name["name"],box=list(chosen["box"]),
        local_position=dict(row=chosen["row"],column=chosen["column"]),
        row_match=match,catalog_controls=controls,new_evidence=evidence,name_evidence=name,
        current_frame_verified=False,stable_identity_verified=False,
        can_select=False,can_skip=False,can_submit=False)
