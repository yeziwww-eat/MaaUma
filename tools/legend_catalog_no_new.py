"""重新读取已采集原帧的全目录阴性观察；不授予当前任务跳过许可。"""
import json
from pathlib import Path
from hashlib import sha256
from daily_race_plan import NeedsReview
from legend_catalog_scan import read_legend_new_sequence


def _negative(result):
    if (result.get("status")!="observed_no_new" or result.get("captured_range_verified") is not True
            or result.get("first_new") is not None or result.get("conflicts")!=[]
            or not result.get("cells")):
        raise NeedsReview("原目录不是边界已核的全阴性观察")
    for cell in result["cells"]:
        if cell.get("new") is not False or cell.get("conflict") is not False or not cell.get("observations"):
            raise NeedsReview("全阴性目录含未知或冲突卡位")
        for observation in cell["observations"]:
            if (observation.get("new") is not False
                    or observation.get("evidence",{}).get("negative_verified") is not True):
                raise NeedsReview("全阴性目录含未知或未证实角标")
    return [(c["row"],c["column"],len(c["observations"])) for c in result["cells"]]


def read_no_new_observation(capture_file, *, request_id, source_identity, ocr_saved_frame):
    path=Path(capture_file)
    original=path.read_bytes()
    capture=json.loads(original)
    if (capture.get("schema")!="legend_catalog_capture/1" or capture.get("status")!="captured"
            or capture.get("request_id")!=request_id or capture.get("source_identity")!=source_identity):
        raise NeedsReview("全阴性观察不属于原采集请求")
    expected=_negative(capture["result"])
    try:
        measured=read_legend_new_sequence(capture["pages"],ocr_saved_frame=ocr_saved_frame,
                                         bottom_observations=capture["bottom"])
    except NeedsReview:
        raise
    except ValueError as exc:
        raise NeedsReview("全阴性原帧重新核验失败") from exc
    actual=_negative(measured)
    if actual!=expected or path.read_bytes()!=original:
        raise NeedsReview("全阴性重读与原目录不一致")
    return dict(schema="legend_catalog_no_new/1",status="observed_no_new",
                request_id=request_id,source_identity=source_identity,
                capture_sha256=sha256(original).hexdigest(),cells=len(actual),
                observations=sum(count for row,column,count in actual),proof=measured,
                historical_account_verified=False,requires_current_frame=True,
                scan_complete=False,can_select=False,can_skip=False,can_submit=False)
