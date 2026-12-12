"""新版返回选择回执的只读校验和唯一后续目录绑定；回执不授予报名许可。"""
import json
from pathlib import Path
from legend_return_select import select_returned_legend
from legend_catalog_return import _claim
from legend_catalog_scroll import _digest
from daily_race_plan import NeedsReview


def returned_selection_binding(selection,selection_file,directory):
    path=Path(selection_file).resolve();root=Path(directory).resolve()
    if root==path.parent or root.is_relative_to(path.parent) or path.is_relative_to(root):
        raise NeedsReview("赛事后续目录必须独立于原选择证据")
    raw=path.read_bytes();saved=json.loads(raw)
    bound=saved.get("binding",{})
    if (saved!=selection or bound.get("schema")!="legend_return_select/1"
            or saved.get("status")!="completed" or saved.get("submitted") is not False
            or saved.get("can_submit") is not False):
        raise NeedsReview("新版选择必须匹配原落盘完成回执，不转换旧许可字段")
    def forbidden(*a,**k):raise NeedsReview("交接只能读取完成回执")
    verified=select_returned_legend(None,path.parent,sequence_file=bound["sequence_file"],
        request_id=bound["request_id"],source_identity=bound["source_identity"],
        guard=forbidden,wait_ready=forbidden,ocr_saved_frame=forbidden,
        recognize_image=forbidden,clock=forbidden,monotonic=forbidden)
    detail=saved.get("detail",{})
    frame=saved.get("selected_frame")
    if (not frame or saved.get("selected_sha256")!=_digest(frame)
            or saved.get("evidence",{}).get(frame)!=saved["selected_sha256"]
            or detail.get("target")!=saved.get("target") or detail.get("new_verified") is not True
            or detail.get("tickets_before")!=1 or detail.get("can_submit") is not False
            or detail.get("detail",{}).get("race_summary")!=saved.get("race_summary")):
        raise NeedsReview("选择详情身份或截图凭据不符")
    if verified!=saved or path.read_bytes()!=raw:
        raise NeedsReview("原选择回执在交接期间变化")
    binding=dict(target=saved["target"],source=saved["selected_frame"],
        selection_file=str(path),selection_sha256=_digest(path),
        source_identity=bound["source_identity"],game_day=bound["game_day"],
        original_request_id=bound["request_id"])
    claim=path.parent/"race-handoff.json"
    identity=dict(schema="legend_selected_handoff/1",binding=binding,directory=str(root))
    if claim.exists():
        if json.loads(claim.read_bytes())!=identity:
            raise NeedsReview("原选择已绑定其他后续目录或回执，不另建赛事请求")
    else:
        if root.exists() and any(root.iterdir()):
            raise NeedsReview("后续已有证据但缺原交接，不接管旧局")
        _claim(claim,identity)
    return binding
