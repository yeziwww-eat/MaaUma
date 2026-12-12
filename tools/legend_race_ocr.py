"""Read the Round341 legend race route from one saved 720x1280 frame."""
from dataclasses import dataclass, field
import math
import re
import unicodedata

REGIONS = {
    'details': (278,42,166,49), 'cup': (280,215,160,63), 'hard': (285,277,153,49),
    'details_opponent': (152,577,70,38), 'enter': (452,1158,118,52),
    'selection': (15,11,165,36), 'selection_hard': (104,57,95,40), 'selection_opponent': (242,57,58,40), 'selection_cup': (176,102,78,38),
    'selected_runner': (30,499,125,34), 'decide': (302,1054,116,52), 'back': (41,1061,84,40),
    'items': (280,306,163,48), 'items_prompt': (282,421,156,45),
    'owned': (135,832,54,35), 'before': (324,828,76,39), 'after': (418,824,79,37),
    'cost': (473,917,91,28), 'submit': (453,877,111,40), 'cancel': (153,887,108,48),
    'prerace_cup': (289,24,84,40), 'prerace_hard': (375,24,88,40), 'prerace_runner': (309,825,130,39),
    'watch': (182,1150,145,52), 'go_race': (396,1150,143,50),
    'place_rank': (245,705,275,175), 'place_tap': (312,1037,101,43),
    'win': (10,908,225,120), 'lose': (10,908,250,120),
    'win_opponent': (363,172,87,47), 'win_runner': (18,1067,116,51),
    'win_continue': (464,1151,105,50), 'reward': (214,208,291,95),
    'victory_reward': (25,507,100,37),
    'reward_continue': (308,1151,104,52), 'legend_list': (16,11,144,37), 'list_tickets': (604,4,75,26),
    'hub': (315,755,190,55), 'hub_legend': (405,975,205,55), 'hub_daily': (140,975,145,55),
    'hub_tickets': (575,829,58,31),
}
_GLYPHS = str.maketrans('竞赛详选传鹰杯兑兌观继续获报请决内战胜择参树车', '競賽詳選傳鷹盃盃盃觀繼續獲報請決內戰勝擇參樹車')
_CUP, _OPPONENT, _HARD, _OGURI = '日本盃', '神鷹', 'HARD', '小栗帽'


@dataclass(frozen=True)
class LegendRacePage:
    page: str = 'unknown'
    opponent: str | None = None
    race: str | None = None
    difficulty: str | None = None
    runner: str | None = None
    tickets: int | None = None
    ticket_capacity: int | None = None
    tickets_before: int | None = None
    tickets_after: int | None = None
    ticket_cost: int | None = None
    empty_slots: int | None = None
    won: bool | None = None
    placing: int | None = None
    controls: dict = field(default_factory=dict)


def _unique(blocks, roi):
    if not isinstance(blocks, list) or len(blocks) != 1 or not isinstance(blocks[0], dict):
        return '', None
    block = blocks[0]
    score, text, box = block.get('score'), block.get('text'), block.get('box')
    if (type(score) not in (int, float) or not .90 <= score <= 1 or not isinstance(text, str)
            or not isinstance(box, (list, tuple)) or len(box) != 4
            or not all(type(v) in (int, float) and math.isfinite(v) for v in box)):
        return '', None
    x, y, w, h = box
    left, top, width, height = roi
    if not (w > 0 and h > 0 and left <= x and top <= y
            and x + w <= left + width and y + h <= top + height):
        return '', None
    return ''.join(unicodedata.normalize('NFKC', text).split()).translate(_GLYPHS), block


def _tickets(text):
    return (int(text[0]), 1) if text in ('0/1', '1/1') else (None, None)


def _empty_slots(frame):
    from PIL import Image

    try:
        with Image.open(frame) as source:
            if source.size != (720,1280):
                return None
            image = source.convert('RGB')
    except OSError:
        return None
    # Confirm the recessed shadow and neutral interior of each slot.
    for left in (234,367):
        edge = image.crop((left + 32, 701, left + 88, 705))
        interior = image.crop((left + 10, 714, left + 108, 806))
        if not all(max(px) - min(px) <= 5 and 185 <= min(px) <= 233 for px in edge.getdata()):
            return None
        if not all(max(px) - min(px) <= 5 and min(px) >= 235 for px in interior.getdata()):
            return None
    return 2


def read_legend_race_page(frame, *, ocr_saved_frame):
    """Return page-local fields and original OCR control blocks.

    ``tickets`` observes the list or hub. The item modal displays a projection
    in ``tickets_before`` and ``tickets_after``.
    """
    def read(key, scale=4):
        roi = REGIONS[key]
        return _unique(ocr_saved_frame(frame, roi, scale=scale), roi)

    def text(key, scale=4):
        return read(key, scale)[0]

    def control(key, label, scale=4):
        value, raw = read(key, scale)
        return raw if value == label else None

    def result(page, *, controls=(), **observations):
        return LegendRacePage(page, controls={key: box for key, box in controls if box is not None},
                              **observations)

    if text('items') == '選擇道具' and text('items_prompt') == '請選擇道具':
        owned = text('owned') == '持有'
        before, before_max = _tickets(text('before', 2)) if owned else (None, None)
        after, after_max = _tickets(text('after')) if owned else (None, None)
        cost = 1 if text('cost', 2) == '消耗1' else None
        slots = _empty_slots(frame)
        submit = None
        if (before, after, before_max, after_max, cost, slots) == (1, 0, 1, 1, 1, 2):
            submit = control('submit', '參賽!')
        return result('item_confirmation', tickets_before=before, tickets_after=after,
                      ticket_capacity=before_max if before_max == after_max else None,
                      ticket_cost=cost, empty_slots=slots,
                      controls=(('submit', submit), ('cancel', control('cancel', '取消'))))

    if (text('victory_reward') == '勝利報酬'
            and text('reward', 2) == '獲得報酬'):
        return result('reward', controls=(('continue', control('reward_continue', '繼續')),))

    if text('place_tap', 1) == 'TAP':
        # 游戏在此页印大字「第N」，不是「N着」；读不到名次不能回落到 1。
        rank = text('place_rank', 1)
        match = re.fullmatch(r'第(\d{1,2})', rank)
        if match is None:
            raise ValueError(f'传奇名次未核实：读到 {rank!r}')
        return result('place', placing=int(match.group(1)))

    if (text('win_opponent') == _OPPONENT and text('win_runner') == _OGURI):
        verdict = text('win', 1).upper()
        if verdict not in ('WIN', 'LOSE') and text('lose', 1).upper() == 'LOSE':
            verdict = 'LOSE'
        if verdict in ('WIN', 'LOSE'):
            return result('win', opponent=_OPPONENT, runner=_OGURI, won=verdict == 'WIN',
                          controls=(('continue', control('win_continue', '繼續')),))

    if (text('prerace_cup', 3) == _CUP and text('prerace_hard', 3) == _HARD and text('prerace_runner') == _OGURI
            and text('go_race') == '前往競賽'):
        return result('pre_race', race=_CUP, difficulty=_HARD, runner=_OGURI,
                      controls=(('watch', control('watch', '觀看結果')),))

    if (text('details') == '競賽詳情' and text('details_opponent') == _OPPONENT
            and text('cup', 2) == _CUP and text('hard') == _HARD):
        return result('race_details', opponent=_OPPONENT, race=_CUP, difficulty=_HARD,
                      controls=(('enter', control('enter', '參賽!', 2)),))

    if (text('selection') == '選擇參賽賽馬娘' and text('selection_hard', 3) == _HARD
            and text('selection_opponent', 3) == _OPPONENT
            and text('selection_cup') == _CUP):
        selected = text('selected_runner')
        runner = selected if selected in (_OGURI, '大樹快車') else None
        decide = control('decide', '決定') if runner == _OGURI else None
        return result('horse_selection', opponent=_OPPONENT, race=_CUP, difficulty=_HARD,
                      runner=runner, controls=(('back', control('back', '返回', 2)), ('decide', decide)))

    if text('legend_list') == '每日傳奇競賽':
        back = control('back', '返回', 2)
        if back is not None:
            tickets, capacity = _tickets(text('list_tickets', 1))
            return result('legend_list', tickets=tickets, ticket_capacity=capacity,
                          controls=(('back', back),))

    if (text('hub') == '每日挑戰內容' and text('hub_daily') == '每日競賽'
            and text('hub_legend') == '每日傳奇競賽'):
        tickets, capacity = _tickets(text('hub_tickets'))
        return result('daily_hub', tickets=tickets, ticket_capacity=capacity)

    return LegendRacePage()
