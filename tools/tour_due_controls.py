"""已取证固定导航按钮的保存帧图像核对；不将小字OCR补成高置信度。"""
from pathlib import Path
from hashlib import sha256
from io import BytesIO
import numpy as np
from PIL import Image
try:
    from .nav.imgmatch import match_in_roi
    from .tour_submit import TourSubmitError
except ImportError:
    from nav.imgmatch import match_in_roi
    from tour_submit import TourSubmitError
ROOT=Path(__file__).resolve().parents[1]
REFERENCES={
    "to_home":("_research/feature-evidence/live285/after-entry-stable.png",
        "80efc44953db5c851b1526e836b462e52941b80099822ab10f749cc66be4d1f8",
        (324,1236,65,28),"主頁面"),
    "to_tour":("_research/feature-evidence/live400/first-frame.png",
        "d3f79fc3dc5400560f12e3d889b85cd103bd85d2b7e12a69bcb1f04916a398fd",
        (313,1075,38,36),"全國巡演"),
}
def _image(data):
    with Image.open(BytesIO(data)) as im:
        if im.size!=(720,1280) or im.mode!="RGB":
            raise TourSubmitError("导航按钮只接受原720×1280 RGB帧")
        return np.asarray(im).copy()

def read_navigation_control(frame,stage):
    if stage not in REFERENCES:raise TourSubmitError("未知固定导航按钮")
    name,digest,roi,label=REFERENCES[stage]
    data=(ROOT/name).read_bytes()
    if sha256(data).hexdigest()!=digest:raise TourSubmitError("导航参考帧已变化")
    reference=_image(data);current=_image(Path(frame).read_bytes())
    x,y,w,h=roi;template=reference[y:y+h,x:x+w]
    score,tx,ty=match_in_roi(current,template,(x-3,y-3,w+6,h+6))
    if tx<0 or ty<0:raise TourSubmitError("导航按钮图像匹配失败")
    patch=current[ty:ty+h,tx:tx+w].astype(float)
    mae=float(np.abs(patch-template.astype(float)).mean())
    if score<.9 or mae>8:raise TourSubmitError("导航按钮图像或原始颜色不符")
    return dict(text=label,box=[tx,ty,w,h],score=score,rgb_mae=mae,
                evidence_kind="fixed_navigation_visual",reference_sha256=digest)
