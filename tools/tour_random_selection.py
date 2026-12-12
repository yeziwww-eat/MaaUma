import json
from hashlib import sha256
from math import isfinite
from pathlib import Path

if __package__:
    from .nationwide_tour import Character
    from .tour_catalog_ocr import normalized
    from .tour_setup_ocr import read_roster
    from .tour_submit import TourSubmitError
else:
    from nationwide_tour import Character
    from tour_catalog_ocr import normalized
    from tour_setup_ocr import read_roster
    from tour_submit import TourSubmitError

_RANDOM_ROI = (375, 965, 280, 52)
_RANDOM_TEXT = str.maketrans('随选择机', '隨選擇機')


def random_button(frame, *, ocr_saved_frame):
    matches = []
    for block in ocr_saved_frame(frame, _RANDOM_ROI, scale=4):
        text, score = block.get('text'), block.get('score')
        if (isinstance(text, str) and normalized(text).translate(_RANDOM_TEXT) == '隨機選擇'
                and type(score) in (int, float) and isfinite(score) and .9 <= score <= 1):
            matches.append(block)
    if len(matches) != 1:
        raise TourSubmitError(f'巡演人员帧{frame}需要唯一高置信隨機選擇，实际{len(matches)}个')
    box = matches[0].get('box')
    if (not isinstance(box, (tuple, list)) or len(box) != 4
            or any(type(v) not in (int, float) for v in box)):
        raise TourSubmitError(f'巡演人员帧{frame}的隨機選擇框无效：{box!r}')
    x, y, w, h = box
    left, top, width, height = _RANDOM_ROI
    if not (left <= x < x+w <= left+width and top <= y < y+h <= top+height):
        raise TourSubmitError(f'巡演人员帧{frame}的隨機選擇框未完整落在ROI：{box!r}')
    return matches[0]


def read_random_selection(before_frame, selected_frame, *, batch_key, chain_journal, ocr_saved_frame):
    if Path(before_frame).samefile(selected_frame):
        raise TourSubmitError('巡演随机选择前后帧必须为不同文件')
    for frame, count in ((before_frame, 0), (selected_frame, 5)):
        roster = read_roster(frame, ocr_saved_frame=ocr_saved_frame)
        actual = (roster.selected_count, roster.displayed_capacity)
        if actual != (count, 5):
            raise TourSubmitError(f'巡演人员帧{frame}人数{actual}，要求{count}/5')
    x, y, w, h = random_button(before_frame, ocr_saved_frame=ocr_saved_frame)['box']
    segments = (('game_random', ((x+w/2, y+h/2, 3),), 'selected'),)
    expected = dict(plan=sha256(json.dumps(segments, allow_nan=False).encode()).hexdigest(),
        task_id='tour-game-random', status='completed', segment_index=0,
        segment='game_random', checkpoint_id='selected')
    journal = json.loads(Path(chain_journal).read_text(encoding='utf8'))
    if not isinstance(journal, dict):
        raise TourSubmitError(f'巡演随机动作日志{chain_journal}根节点应为JSON对象')
    for field, required in expected.items():
        if field not in journal:
            raise TourSubmitError(f'巡演随机动作日志{chain_journal}缺少字段{field}')
        value = journal[field]
        if type(value) is not type(required) or value != required:
            raise TourSubmitError(f'巡演随机动作日志{chain_journal}字段{field}为{value!r}，要求{required!r}')
    ids = tuple(f'selection:{batch_key}:slot{i}' for i in range(1, 6))
    return dict(characters=tuple(Character(key, None, True, False) for key in ids),
        character_ids=ids, game_random_groups=(ids,), random_reset_confirmed=True,
        before_frame=before_frame, selected_frame=selected_frame)
