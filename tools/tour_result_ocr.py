"""从同一张保存帧核实巡演领取结果和继续按钮。"""
import re

if __package__:
    from .tour_catalog_ocr import VENUE_NAMES, normalized
    from .tour_live_adapters import FULL, _checked
    from .tour_submit import TourSubmitError
else:
    from tour_catalog_ocr import VENUE_NAMES, normalized
    from tour_live_adapters import FULL, _checked
    from tour_submit import TourSubmitError


_FORBIDDEN = ("消耗", "消費", "有償", "縮短時間", "加速", "購買", "回復TP", "回復RP")


class TourResultNotReady(TourSubmitError):
    """原场地结果已核实，但动画中的继续按钮尚未出现。"""


def read_tour_result(frame, *, venue_id, ocr_saved_frame):
    try:
        blocks = ocr_saved_frame(frame, FULL, scale=2)
    except (OSError, ValueError) as exc:
        raise TourSubmitError("巡演结果页保存帧OCR失败") from exc

    headings, venues, buttons = [], [], []
    reward_heading = False
    for block in _checked(blocks, minimum_score=0):
        text = normalized(block["text"])
        if any(word in text for word in _FORBIDDEN):
            raise TourSubmitError("巡演结果页含消费、加速或恢复提示")
        if block["score"] < .9:
            continue
        x, y, w, h = block["box"]
        if y < 200 and text.rstrip("/!") == "巡演完成":
            headings.append(block)
        if 440 <= y <= 520:
            title = re.match(r"【([^【】]+)】", text)
            if title:
                venues.append(VENUE_NAMES.get(title[1]))
        if text == "獲得道具":
            reward_heading = True
        if text == "繼續" and 250 <= x + w / 2 <= 470 and 1120 <= y + h / 2 <= 1220:
            buttons.append(block)

    if len(headings) != 1:
        raise TourSubmitError("缺少唯一的巡演完成结果页标题")
    if len(venues) != 1 or venues[0] is None or venues[0] != venue_id:
        raise TourSubmitError("缺少唯一且与原场次一致的结果页场地")
    if not reward_heading:
        raise TourSubmitError("巡演结果页缺少獲得道具标题")
    if not buttons:
        raise TourResultNotReady("巡演结果页繼續按钮尚未出现")
    if len(buttons) != 1:
        raise TourSubmitError("巡演结果页缺少唯一的繼續按钮")
    return {"venue_id": venue_id, "continue_box": buttons[0], "evidence": frame}


def read_tour_reward_received(frame, *, ocr_saved_frame):
    blocks = _checked(ocr_saved_frame(frame, FULL, scale=2), minimum_score=0)
    if any(word in normalized(b['text']) for b in blocks for word in _FORBIDDEN):
        raise TourSubmitError('领取完毕弹窗含消费或恢复提示')
    good = [b for b in blocks if b['score'] >= .9]
    headings = [b for b in good if normalized(b['text']) == '領取完畢']
    receipts = [b for b in good if normalized(b['text']) == '已領取以上報酬']
    buttons = [b for b in good if normalized(b['text']) == '關閉'
               and 250 <= b['box'][0] + b['box'][2]/2 <= 470]
    if len(headings) != 1 or len(receipts) != 1 or len(buttons) != 1:
        raise TourSubmitError('领取完毕标题、实际收据或唯一关闭按钮未核实')
    heading_y = headings[0]['box'][1]
    close_y = buttons[0]['box'][1] + buttons[0]['box'][3]/2
    centered = 350 <= heading_y <= 450 and 780 <= close_y <= 890
    fullscreen = (20 <= heading_y <= 100 and 1080 <= receipts[0]['box'][1] <= 1140
                  and 1140 <= close_y <= 1230)
    if not (centered or fullscreen):
        raise TourSubmitError('领取完毕标题、回执与关闭按钮不属于同一已核布局')
    return {'evidence': frame, 'received': True, 'close_box': buttons[0]}


def read_tour_event_result(frame, *, ocr_saved_frame):
    blocks = _checked(ocr_saved_frame(frame, FULL, scale=2), minimum_score=0)
    if any(word in normalized(b['text']) for b in blocks for word in _FORBIDDEN):
        raise TourSubmitError('巡演活动Pt结果含消费或恢复提示')
    good = [b for b in blocks if b['score'] >= .9]
    headings = [b for b in good if normalized(b['text']).rstrip('/!') == '巡演完成' and b['box'][1] < 200]
    labels = {normalized(b['text']) for b in good}
    buttons = [b for b in good if normalized(b['text']) == '繼續'
               and 250 <= b['box'][0] + b['box'][2]/2 <= 470
               and 1120 <= b['box'][1] + b['box'][3]/2 <= 1220]
    if len(headings) != 1 or not {'獲得活動Pt', '目前進度', '活動Pt報酬'} <= labels:
        raise TourSubmitError('巡演活动Pt汇总标题或进度未核实')
    if not buttons:
        raise TourResultNotReady('巡演活动Pt汇总繼續按钮尚未出现')
    if len(buttons) != 1:
        raise TourSubmitError('巡演活动Pt汇总继续按钮不唯一')
    return {'evidence': frame, 'continue_box': buttons[0]}


def read_tour_return_home(frame, *, ocr_saved_frame):
    blocks = _checked(ocr_saved_frame(frame, FULL, scale=2), minimum_score=0)
    if any(word in normalized(b['text']) for b in blocks for word in _FORBIDDEN):
        raise TourSubmitError('巡演最终结果含消费或恢复提示')
    good = [b for b in blocks if b['score'] >= .9]
    headings = [b for b in good if normalized(b['text']).rstrip('/!') == '巡演完成' and b['box'][1] < 200]
    homes = [b for b in good if normalized(b['text']) == '全國巡演首頁'
             and 90 <= b['box'][0] + b['box'][2]/2 <= 300
             and 1120 <= b['box'][1] + b['box'][3]/2 <= 1220]
    again = [b for b in good if normalized(b['text']) == '再次巡演'
             and b['box'][0] > 400 and b['box'][1] > 1100]
    if len(headings) != 1 or len(homes) != 1 or len(again) != 1:
        raise TourSubmitError('巡演最终结果与首页/再次巡演按钮未区分')
    return {'evidence': frame, 'home_box': homes[0]}


def read_tour_event_reward(frame, *, ocr_saved_frame):
    blocks = _checked(ocr_saved_frame(frame, FULL, scale=2), minimum_score=0)
    if any(word in normalized(b['text']) for b in blocks for word in _FORBIDDEN):
        raise TourSubmitError('巡演活动报酬含消费或恢复提示')
    good = [b for b in blocks if b['score'] >= .9]
    headings = [b for b in good if normalized(b['text']) == '活動報酬' and b['box'][1] < 160]
    rewards = [b for b in good if normalized(b['text']) == '可獲得的輪盤幣']
    buttons = [b for b in good if normalized(b['text']) == '繼續'
               and 250 <= b['box'][0] + b['box'][2]/2 <= 470
               and 1120 <= b['box'][1] + b['box'][3]/2 <= 1220]
    if len(headings) != 1 or len(rewards) != 1 or len(buttons) != 1:
        raise TourSubmitError('活动报酬标题、可获得说明或唯一继续按钮未核实')
    return {'evidence': frame, 'continue_box': buttons[0]}
