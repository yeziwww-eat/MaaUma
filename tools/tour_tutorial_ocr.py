"""巡演教学局部OCR识别；不产生开始、选人或消费凭证，不发送输入。"""
from dataclasses import dataclass
import math
try:
    from .tour_catalog_ocr import normalized
except ImportError:
    from tour_catalog_ocr import normalized

BODY_ROI = (15,960,690,150)
FOOTER_ROI = (10,1110,690,150)
HEADER_ROI = (0,0,250,60)


@dataclass(frozen=True)
class TourTutorialListing:
    page: int
    primary_label: str
    tp_shortening_warning: bool
    # 仅教学上下文；不是可开始、可领取、名单或无消费凭证。


def _inside(block, roi):
    box = block.get("box")
    if type(box) not in (list,tuple) or len(box) != 4:
        return False
    if any(type(v) not in (int,float) or not math.isfinite(v) for v in box):
        return False
    x,y,w,h = box
    rx,ry,rw,rh = roi
    return w > 0 and h > 0 and rx <= x and ry <= y and x+w <= rx+rw and y+h <= ry+rh


def _text(block):
    return normalized(block.get("text", "")).rstrip("。!！,，")


def _matches(blocks, label, roi):
    result = []
    for block in blocks:
        score = block.get("score",0)
        if (type(score) in (int,float) and math.isfinite(score) and score >= .9
                and _inside(block,roi) and _text(block) == normalized(label).rstrip("。!！,，")):
            result.append(block)
    return result


def read_tutorial(frame, *, ocr_saved_frame):
    read = ocr_saved_frame
    header = read(frame,HEADER_ROI,scale=3)
    # 教学没有页面标题；选人或开始确认有标题时不使用教学的底部按钮。
    if any(b.get("text","").strip() for b in header):
        raise ValueError("存在非教学页面标题，停止教学识别")
    body = read(frame,BODY_ROI,scale=3)
    footer = read(frame,FOOTER_ROI,scale=3)
    rules = {
        1: ("炒熱全國賽場的氣氛吧",),
        2: ("便可開始巡演", "巡演完成後,即可獲得報酬"),
        3: ("使用TP可以縮短完成所需的時間", "已消耗的TP無法恢復,所以在縮短時間時"),
    }
    pages = [p for p,labels in rules.items()
             if all(len(_matches(body,label,BODY_ROI)) == 1 for label in labels)]
    if len(pages) != 1:
        raise ValueError("巡演教学文字缺失、重复或页面矛盾")
    page = pages[0]
    # 同帧混有其他教学页的锚点也拒绝，避免错误裁剪或拼帧。
    for other,labels in rules.items():
        if other != page and any(_matches(body,label,BODY_ROI) for label in labels):
            raise ValueError("巡演教学页文字混合")
    label = "關閉" if page == 3 else "繼續"
    if len(_matches(footer,label,FOOTER_ROI)) != 1:
        raise ValueError("教学主控件不唯一或不在教学页底部")
    if _matches(footer,"關閉" if page < 3 else "繼續",FOOTER_ROI):
        raise ValueError("教学主控件矛盾")
    return TourTutorialListing(page,label,page==3)
