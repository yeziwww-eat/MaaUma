"""从实际保存帧计算相邻完整卡行重叠，不使用调用者提供的分数。"""
import numpy as np
from PIL import Image
from legend_catalog_layout import read_legend_card_boxes


def _rows(frame):
    layout = read_legend_card_boxes(frame)
    with Image.open(frame) as image:
        array = np.asarray(image.convert("RGB"), dtype=np.int16)
    rows = {}
    for card in layout["cards"]:
        x,y,w,h = card["box"]
        # 静态内区排除NEW动画；保留原比例，不生成新图片。
        rows.setdefault(card["row"], {})[card["column"]] = array[y+38:y+136,x+10:x+198]
    if not rows:
        raise ValueError("传奇配准没有完整可见行")
    return rows


def measure_legend_overlap(first_frame, second_frame):
    first, second = _rows(first_frame), _rows(second_frame)
    candidates = []
    for ra,a in first.items():
        for rb,b in second.items():
            columns = sorted(set(a) & set(b))
            if len(columns) < 2:
                continue
            scores = []
            for col in columns:
                variants = []
                for dy in range(-2,3):
                    for dx in range(-2,3):
                        aa = a[col][2:96,2:186]
                        bb = b[col][2+dy:96+dy,2+dx:186+dx]
                        variants.append((float(np.abs(aa-bb).mean()),dx,dy))
                scores.append(dict(column=col,best=min(variants)))
            candidates.append(dict(first_row=ra,second_row=rb,
                worst_mae=max(v["best"][0] for v in scores),cards=scores))
    candidates.sort(key=lambda value:value["worst_mae"])
    return dict(first_frame=first_frame,second_frame=second_frame,candidates=candidates)
