"""竞赛大厅→每日挑战入口局部OCR；不选赛事、不消费或推断可参赛。"""
from dataclasses import dataclass

try:
    from .story_catalog_ocr import line_text, normalized
except ImportError:
    from story_catalog_ocr import line_text, normalized

RACE_HEADING = (45,155,100,65)
DAILY_CARD = (110,1055,185,55)
DAILY_HEADING = (315,755,190,55)
DAILY_LABEL = (140,975,145,55)
LEGEND_LABEL = (405,975,205,55)
MODAL_TITLE = (245,385,235,65)
EVENT_HEADING = (5,5,220,60)
MOON_LABEL = (250,630,160,60)
JUPITER_LABEL = (250,770,170,60)


@dataclass(frozen=True)
class DailyRaceEntryListing:
    page: str
    # 仅目录身份，无票券、货币或提交凭证。


def _text(blocks, roi):
    # 两种“内容”字形均已由独立实帧OCR读到，不扩展其他模糊近似。
    return line_text(blocks,roi).replace("内容","內容")


def _modal_guard(frame, read):
    blocks = read(frame,MODAL_TITLE,scale=4)
    for b in blocks:
        text = b.get("text","")
        if type(text) is not str:
            raise ValueError("弹窗区域OCR文字非法")
        if any(word in normalized(text) for word in
               ("確認","确认","錯誤","错误","連線","连线","限定商店","故事播放")):
            raise ValueError("存在确认或错误弹窗，目录入口不处理")


def read_race_hub_entry(frame, *, ocr_saved_frame):
    """弹窗区、标题及入口文字读取来自同一保存帧；任一锚点不清即拒绝，不合成点击框。"""
    read = ocr_saved_frame
    _modal_guard(frame,read)
    if _text(read(frame,RACE_HEADING,scale=4),RACE_HEADING) != "競賽":
        raise ValueError("竞赛大厅标题未核实")
    blocks = read(frame,DAILY_CARD,scale=4)
    if _text(blocks,DAILY_CARD) != "每日挑戰內容":
        raise ValueError("每日挑战入口未核实")
    visible = [b for b in blocks if b.get("text","").strip()]
    if len(visible) != 1:
        raise ValueError("每日挑战入口不是唯一明确文字框")
    return visible[0]


def _daily_hub_blocks(frame, read, target_roi=DAILY_LABEL):
    _modal_guard(frame,read)
    entry_blocks = None
    for roi,label in ((DAILY_HEADING,"每日挑戰內容"),(DAILY_LABEL,"每日競賽"),
                      (LEGEND_LABEL,"每日傳奇競賽")):
        blocks = read(frame,roi,scale=4)
        if _text(blocks,roi) != label:
            raise ValueError("每日挑战页面文字未完整核实")
        if roi == target_roi:
            entry_blocks = blocks
    return entry_blocks


def read_daily_hub_listing(frame, *, ocr_saved_frame):
    _daily_hub_blocks(frame,ocr_saved_frame)
    return DailyRaceEntryListing("daily_hub")


def read_daily_hub_entry(frame, *, ocr_saved_frame):
    """核实整个挑战页后返回每日竞赛文字框；调用方另读同帧票数，零票不点。"""
    blocks = _daily_hub_blocks(frame,ocr_saved_frame)
    visible = [b for b in blocks if b.get("text","").strip()]
    if len(visible) != 1:
        raise ValueError("每日竞赛入口不是唯一明确文字框")
    return visible[0]


def read_moonlight_entry(frame, *, ocr_saved_frame):
    """已取证每日赛事目录的月光赏入口；不提供难度、角色或免费票消费许可。"""
    read = ocr_saved_frame
    _modal_guard(frame,read)
    target = None
    for roi,label in ((EVENT_HEADING,"每日競賽"),(MOON_LABEL,"月光賞"),(JUPITER_LABEL,"木星盃")):
        blocks = read(frame,roi,scale=4)
        if _text(blocks,roi) != label:
            raise ValueError("每日赛事目录标题或两项赛事文字未核实")
        if roi == MOON_LABEL:
            target = blocks
    visible = [b for b in target if b.get("text","").strip()]
    if len(visible) != 1:
        raise ValueError("月光赏入口不是唯一明确文字框")
    return visible[0]


def read_legend_hub_entry(frame, *, ocr_saved_frame):
    """核实整个挑战页后返回传奇文字框；次数须另读，不能当作开赛授权。"""
    blocks = _daily_hub_blocks(frame,ocr_saved_frame,target_roi=LEGEND_LABEL)
    visible = [b for b in blocks if b.get("text","").strip()]
    if len(visible) != 1:
        raise ValueError("每日传奇入口不是唯一明确文字框")
    return visible[0]
