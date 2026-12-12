"""已取证批量确认弹窗：同一保存帧的七个数字ROI与双票券图标，无设备输入。"""
from dataclasses import dataclass

import numpy as np

try:
    from .daily_race_content import _inside, _text
    from .daily_race_plan import NeedsReview
    from . import daily_race_vision as vision
    from .daily_batch_submit import DailyFinalEvidence
except ImportError:
    from daily_race_content import _inside, _text
    from daily_race_plan import NeedsReview
    import daily_race_vision as vision
    from daily_batch_submit import DailyFinalEvidence

# 每个数字独立识别，不把313猜成3/3。不裁斜杠交给OCR推断。
DIGITS = {
    "selected": (303,620,42,56), "selected_max": (374,620,40,56),
    "before": (370,701,23,30), "before_max": (412,701,20,30),
    "after": (466,701,23,30), "after_max": (505,701,20,30),
    "cost": (531,838,22,29),
}
TICKET_ICONS = (
    ("final_ticket_holdings.png", (220,704,34,25)),
    ("final_ticket_cost.png", (403,840,34,24)),
)


@dataclass(frozen=True)
class FinalConfirmation:
    selected: int
    selected_max: int
    before: int
    before_max: int
    after: int
    after_max: int
    cost: int

    def validate(self, *, allow_partial=False, holdings_max=3):
        if any(type(getattr(self, name)) is not int for name in DIGITS):
            raise NeedsReview("批量确认数字类型不成立")
        if (type(holdings_max) is not int or holdings_max not in (2, 3)
                or not 1 <= self.before <= holdings_max
                or self.before_max != holdings_max or self.after_max != holdings_max
                or not 1 <= self.selected <= self.before or self.selected_max != self.before
                or (not allow_partial and self.selected != self.before)
                or self.cost != self.selected or self.after != self.before - self.cost):
            raise NeedsReview("参赛数量、票券上限、消耗及剩余票数不一致")


def read_numbers(read_region, *, allow_partial=False, holdings_max=3):
    """read_region(name, roi)须读取同一帧并返回原图坐标；每区一个高置信度数字。"""
    values = {}
    for name, roi in DIGITS.items():
        blocks = read_region(name, roi)
        if type(blocks) is not list:
            raise NeedsReview("最终确认OCR结构不成立")
        x,y,w,h = roi
        # 坏块、多个数字、313、缺失符号均不猜测或择优。
        usable = [b for b in blocks if isinstance(b, dict)
                  and _inside(b, (x,y,x+w,y+h), minimum=.90)]
        if len(usable) != 1 or _text(usable[0]) not in ("0","1","2","3"):
            raise NeedsReview("最终确认数字未唯一核实：" + name)
        values[name] = int(_text(usable[0]))
    result = FinalConfirmation(**values)
    result.validate(allow_partial=allow_partial, holdings_max=holdings_max)
    return result


def _require_ticket_icons(arr):
    for filename, roi in TICKET_ICONS:
        tpl = vision.load_image(vision.TEMPLATES / filename)
        score,x,y = vision.imgmatch.match_in_roi(arr, tpl, roi)
        h,w = tpl.shape[:2]
        if x < 0 or y < 0:
            raise NeedsReview("票券图标不完整")
        delta = arr[y:y+h,x:x+w].astype(np.float32) - tpl.astype(np.float32)
        if (score < vision.THRESHOLD or float(np.abs(delta).mean()) > vision.MAX_MAE
                or float(np.abs(delta.mean(axis=(0,1))).max()) > vision.MAX_MEAN_SHIFT):
            raise NeedsReview("持有或消费图标不是已核实每日票券")


def inspect_confirmation(frame, *, ocr_saved_frame, allow_partial=False, holdings_max=3):
    """纯保存帧读取；先认确认页与免费票券，再按4倍ROI读取七位数字。

    返回数值不授权输入、不证明所选赛事、赛马娘、游戏日或设备归属；
    后续执行适配器须与原导航链核实。读取过程不调用截图/点击。
    """
    arr = vision.load_image(frame)
    if vision.identify(arr)["sid"] != "daily_batch_confirm":
        raise NeedsReview("不是完整批量参赛确认弹窗")
    _require_ticket_icons(arr)
    return read_numbers(lambda name,roi: ocr_saved_frame(frame,roi,scale=4),
                        allow_partial=allow_partial, holdings_max=holdings_max)


def read_final_evidence(frame, *, entry, runner_confirmed, ocr_saved_frame):
    """把保存帧的实际数值接入提交凭证；entry来自已核实的原导航链。"""
    values = inspect_confirmation(frame, ocr_saved_frame=ocr_saved_frame)
    if values.before != entry.tickets:
        raise NeedsReview("确认页持有票数与原入口证据不符")
    return DailyFinalEvidence(entry, values.selected, values.selected_max,
                              values.after, values.cost, True, runner_confirmed)
