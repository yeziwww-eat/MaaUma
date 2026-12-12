"""从已保存采集凭证提取首个NEW候选；不导航，不赋予点击许可。"""
import json
from hashlib import sha256
from pathlib import Path
from daily_race_plan import NeedsReview
from legend_catalog_navigate import read_legend_card_names_saved
from legend_catalog_layout import read_legend_card_boxes
from legend_catalog_marker import read_legend_new_marker


def _recheck_prefix(pages, cells, chosen, *, ocr_saved_frame):
    """摘要不能代替原图，否则前序NEW被写成阴性后会静默换到后卡。"""
    checked = {}
    seen = set()
    for cell in cells:
        for observation in cell["observations"]:
            try:
                frame = Path(observation["frame"]).resolve(strict=True)
                matches = [p for p in pages if Path(p["frame"]).resolve() == frame]
                if len(matches) != 1:
                    raise NeedsReview("前序或目标角标不属于唯一原采集帧")
                page = matches[0]
                if sha256(frame.read_bytes()).hexdigest() != page["sha256"]:
                    raise NeedsReview("前序或目标角标原帧摘要变化")
                box = tuple(observation["box"])
                identity = (frame, box)
                if identity in seen:
                    raise NeedsReview("前序或目标角标观察重复")
                seen.add(identity)
                if frame not in checked:
                    layout = read_legend_card_boxes(str(frame))
                    if json.loads(json.dumps(layout)) != json.loads(json.dumps(page["layout"])):
                        raise NeedsReview("前序或目标卡框布局与原帧不符")
                    checked[frame] = page["sha256"]
                if box not in [tuple(c["box"]) for c in page["layout"]["cards"]]:
                    raise NeedsReview("前序或目标卡框不属于原帧")
                value, proof = read_legend_new_marker(
                    str(frame), box, ocr_saved_frame=ocr_saved_frame)
                if (value is not observation["new"]
                        or (value is False and proof.get("negative_verified") is not True)):
                    raise NeedsReview("前序或目标NEW原帧重读与采集摘要不一致")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise NeedsReview("前序或目标NEW原帧复核失败") from exc
        if cell is chosen:
            break
    return checked


def read_first_new_target(capture_file, *, request_id, source_identity, ocr_saved_frame,
                          recognize_image=None):
    path = Path(capture_file)
    raw = path.read_bytes()
    state = json.loads(raw)
    if (state.get("schema") != "legend_catalog_capture/1" or state.get("status") != "captured"
            or state.get("request_id") != request_id or state.get("source_identity") != source_identity):
        raise NeedsReview("NEW交接不属于原已采集请求")
    result = state["result"]
    if result.get("captured_range_verified") is not True or result.get("conflicts") != []:
        raise NeedsReview("目录范围未核实或存在冲突")
    cells = result["cells"]
    positions = [(c["row"], c["column"]) for c in cells]
    if (not positions or positions != sorted(set(positions))
            or positions != [(r,c) for r in range(positions[-1][0]+1)
                             for c in range(2 if r==positions[-1][0] else 3)]):
        raise NeedsReview("目录交接卡位不连续")
    chosen = None
    for cell in cells:
        if cell.get("conflict") is not False:
            raise NeedsReview("目录卡位冲突")
        observations = cell["observations"]
        known = {o["new"] for o in observations if type(o.get("new")) is bool}
        if any(o.get("new") is not None and type(o["new"]) is not bool for o in observations):
            raise NeedsReview("角标不是三态观察")
        if len(known)!=1 or cell["new"] is not next(iter(known)):
            raise NeedsReview("首个NEW之前的角标未知或不一致")
        if cell["new"] is False:
            if any(o["new"] is False and o["evidence"].get("negative_verified") is not True
                   for o in observations):
                raise NeedsReview("前序阴性缺少结构证明")
            continue
        chosen = cell
        break
    if chosen is None:
        raise NeedsReview("已观察目录无NEW，尚不授予跳过许可")
    position = dict(row=chosen["row"],column=chosen["column"])
    if result.get("first_new") != position:
        raise NeedsReview("首个NEW摘要与逐卡顺序不符")
    checked = _recheck_prefix(state["pages"], cells, chosen, ocr_saved_frame=ocr_saved_frame)
    # 固定使用首个阳性观察，姓名不明不能择后卡或择优换帧。
    observation = next(o for o in chosen["observations"] if o["new"] is True)
    frame = Path(observation["frame"]).resolve()
    pages = [p for p in state["pages"] if Path(p["frame"]).resolve()==frame]
    if len(pages)!=1 or sha256(frame.read_bytes()).hexdigest()!=pages[0]["sha256"]:
        raise NeedsReview("目标原帧缺失或摘要变化")
    box = tuple(observation["box"])
    if box not in [tuple(c["box"]) for c in pages[0]["layout"]["cards"]]:
        raise NeedsReview("目标卡框不属于原采集帧")
    names = read_legend_card_names_saved(str(frame),ocr_saved_frame=ocr_saved_frame)
    matches = [c for c in names["cards"] if tuple(c["box"])==box]
    if len(matches)!=1:
        raise NeedsReview("首个NEW姓名未知，不能选择后续目标")
    if not matches[0].get("name"):
        if recognize_image is None:
            raise NeedsReview("首个NEW姓名未知，不能选择后续目标")
        from legend_catalog_target_name import resolve_target_name
        matches[0] = resolve_target_name(str(frame),matches[0],recognize_image=recognize_image)
    if (path.read_bytes()!=raw or any(sha256(p.read_bytes()).hexdigest()!=digest
                                     for p,digest in checked.items())):
        raise NeedsReview("NEW交接证据在读取期间变化")
    return dict(schema="legend_catalog_target/1",status="observed_target",
                request_id=request_id,source_identity=source_identity,
                capture_sha256=sha256(raw).hexdigest(),position=position,
                frame=str(frame),frame_sha256=pages[0]["sha256"],box=list(box),
                name=matches[0]["name"],name_evidence=matches[0],
                stable_identity_verified=False,requires_current_frame=True,
                can_select=False,can_submit=False)
