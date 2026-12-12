"""指定姓名的保存帧观察；ready仅交接当前帧复核，不授予选卡或报名。"""
import json
from hashlib import sha256
from pathlib import Path

from daily_race_plan import NeedsReview
from legend_catalog_scan import read_legend_new_sequence
from legend_catalog_navigate import read_legend_card_names_saved
from legend_catalog_target_name import resolve_target_name


def name_outcome(cells, name, *, captured_range_verified):
    """阴性必须逐卡姓名明确；已看到的同名卡只交接观察，不制造稳定身份。"""
    matches = [c for c in cells if c.get("name") == name and c.get("verified") is True]
    unknown = [dict(row=c["row"], column=c["column"])
               for c in cells if c.get("verified") is not True]
    if captured_range_verified is not True:
        status, reason = "needs_review", "catalog_incomplete"
    elif len(matches) > 1:
        status, reason = "needs_review", "ambiguous_name"
    elif matches:
        status, reason = "ready", "observed_exact_name"
    elif unknown or not cells:
        status, reason = "needs_review", "names_unknown"
    else:
        status, reason = "not_found", "complete_observed_names_without_target"
    return dict(status=status, reason=reason, requested_name=name,
                target=matches[0] if status == "ready" else None,
                unknown_positions=unknown, observed_cells=len(cells),
                captured_range_verified=captured_range_verified is True,
                scope="saved_catalog_observation", ready_for="current_target_recheck"
                if status == "ready" else None,
                stable_identity_verified=False, scan_complete=False,
                historical_account_verified=False, requires_current_frame=True,
                can_select=False, can_skip=False, can_submit=False)


def read_named_catalog(capture_file, *, request_id, source_identity, name,
                       ocr_saved_frame, recognize_image=None):
    path = Path(capture_file)
    raw = path.read_bytes()
    state = json.loads(raw)
    if (state.get("schema") != "legend_catalog_capture/1"
            or state.get("request_id") != request_id
            or state.get("source_identity") != source_identity):
        raise NeedsReview("姓名观察不属于原目录请求")
    if state.get("status") != "captured":
        return name_outcome([], name, captured_range_verified=False)
    # 不能信任result中的覆盖布尔值；重跑真实布局、首尾、配准和角标读取。
    # 保留L5原帧复核链，不把姓名入口变成绕过NEW复核的选择入口。
    pages, bottom = state.get("pages"), state.get("bottom")
    if not bottom:
        return name_outcome([], name, captured_range_verified=False)
    try:
        sequence = read_legend_new_sequence(
            pages, ocr_saved_frame=ocr_saved_frame, bottom_observations=bottom)
    except NeedsReview:
        raise
    except (ValueError, KeyError, TypeError) as exc:
        raise NeedsReview("姓名目录原帧范围复核失败") from exc
    if sequence["conflicts"]:
        raise NeedsReview("姓名目录存在原卡位角标冲突")
    frames = {str(Path(p["frame"]).resolve()): p["sha256"] for p in pages + bottom}
    names = {}
    cells = []
    for cell in sequence["cells"]:
        observed = []
        for item in cell["observations"]:
            frame = str(Path(item["frame"]).resolve())
            if frame not in names:
                names[frame] = read_legend_card_names_saved(
                    frame, ocr_saved_frame=ocr_saved_frame)["cards"]
            found = [n for n in names[frame] if tuple(n["box"]) == tuple(item["box"])]
            if len(found) != 1:
                raise NeedsReview("姓名观察没有唯一原卡框")
            original = found[0]
            proof = None
            if recognize_image is not None:
                try:
                    proof = resolve_target_name(
                        frame, original, recognize_image=recognize_image)
                except NeedsReview:
                    # OCR观察不足不是目标缺失；保留未知，不以请求姓名强套校正模板。
                    pass
            observed.append(dict(frame=frame, frame_sha256=frames[frame],
                                 box=list(item["box"]), name=proof["name"] if proof else None,
                                 name_evidence=proof or original, verified=proof is not None))
        known = {o["name"] for o in observed if o["verified"]}
        if len(known) > 1:
            raise NeedsReview("同一卡位姓名观察冲突")
        # 阴性要求此卡的全部观察明确，不能用一个高分观察掩盖其余未知。
        verified = bool(observed) and all(o["verified"] for o in observed)
        exact = next((o for o in observed if o["verified"] and o["name"] == name), None)
        cells.append(dict(row=cell["row"], column=cell["column"],
                          name=name if exact else next(iter(known), None),
                          verified=verified or exact is not None,
                          evidence=exact or (observed[0] if verified else None),
                          observations=observed))
    if (path.read_bytes() != raw or any(
            sha256(Path(p).read_bytes()).hexdigest() != h for p, h in frames.items())):
        raise NeedsReview("姓名目录证据在读取期间变化")
    result = name_outcome(cells, name,
                          captured_range_verified=sequence["captured_range_verified"])
    result.update(schema="legend_named_catalog/1", request_id=request_id,
                  source_identity=source_identity, capture_sha256=sha256(raw).hexdigest(),
                  cells=cells)
    return result
