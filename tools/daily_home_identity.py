"""每日固定段首页身份：三处UI同时命中，不修改全局nav识别。"""
from pathlib import Path
import numpy as np
from PIL import Image, UnidentifiedImageError
try:
    from .nav.imgmatch import match_in_roi
except ImportError:
    from nav.imgmatch import match_in_roi

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "MaaUma/assets/templates/daily_home"
THRESHOLD = .90
MAX_RGB_MAE = 8.0
ANCHORS = (
    ("home_label.png", (315,1235,90,32), True),
    ("menu_text.png", (630,54,52,31), False),
    ("training_text.png", (475,1075,141,57), False),
)


def white_label(rgb):
    # 固定像素预处理提取白字，移除动画蓝底；不是降低NCC匹配门槛。
    return ((rgb.min(axis=2) > 205) &
            (rgb.max(axis=2) - rgb.min(axis=2) < 40)).astype(np.uint8) * 255


def identify_home(frame):
    """只接受720×1280 RGB原帧。缺文件/坏图/任一锚点不符均拒绝。"""
    result = dict(sid="unknown", score=0.0, anchors=[])
    try:
        if isinstance(frame, (str, Path)):
            with Image.open(frame) as image:
                if image.size != (720,1280) or image.mode != "RGB":
                    return result
                rgb = np.asarray(image).copy()
        else:
            rgb = np.asarray(frame)
        if rgb.shape != (1280,720,3) or rgb.dtype != np.uint8:
            return result
        for name, roi, masked in ANCHORS:
            with Image.open(ASSETS / name) as image:
                template = np.asarray(image.convert("RGB"))
            observed = white_label(rgb) if masked else rgb
            expected = white_label(template) if masked else template
            score,x,y = match_in_roi(observed, expected, roi)
            h,w = template.shape[:2]
            mae = (float(np.abs(rgb[y:y+h,x:x+w].astype(float)-template).mean())
                   if x >= 0 and y >= 0 else float("inf"))
            # 白字区允许背景动画；另外两处RGB均差拒绝相关系数不敏感的暗罩/过曝。
            accepted = score >= THRESHOLD and (masked or mae <= MAX_RGB_MAE)
            result["anchors"].append(dict(name=name,score=score,rgb_mae=mae,accepted=accepted))
        result["score"] = min(item["score"] for item in result["anchors"])
        if all(item["accepted"] for item in result["anchors"]):
            result["sid"] = "home"
    except (OSError, ValueError, TypeError, UnidentifiedImageError):
        pass
    return result
