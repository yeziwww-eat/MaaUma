from PIL import Image

if __package__:
    from .nationwide_tour import Character
    from .tour_setup_ocr import read_roster
    from .tour_submit import TourSubmitError
else:
    from nationwide_tour import Character
    from tour_setup_ocr import read_roster
    from tour_submit import TourSubmitError

_ROWS = (483, 640, 797)
_COLUMNS = (26, 160, 294, 428, 562)


def _read_frame(frame, count, *, ocr_saved_frame):
    try:
        with Image.open(frame) as source:
            if source.size != (720, 1280):
                raise TourSubmitError(f'巡演人员帧 {frame} 尺寸为 {source.size}，要求720×1280')
            image = source.convert('RGB')
    except OSError as exc:
        raise TourSubmitError(f'巡演人员帧 {frame} 无法读取：{exc}') from exc
    if image.getpixel((697, 488)) != (123, 121, 140):
        raise TourSubmitError(f'巡演人员帧 {frame} 未核实列表位于顶部')
    roster = read_roster(frame, ocr_saved_frame=ocr_saved_frame)
    if (roster.selected_count, roster.displayed_capacity) != (count, 5):
        raise TourSubmitError(f'巡演人员帧 {frame} 人数为{roster.selected_count}/{roster.displayed_capacity}，要求{count}/5')
    if not (roster.affinity_sort_label and roster.ascending_verified):
        raise TourSubmitError(f'巡演人员帧 {frame} 未核实亲密度升序')
    return image


def read_position_selection(before_frame, selected_frame, *, batch_key, ocr_saved_frame):
    before = _read_frame(before_frame, 0, ocr_saved_frame=ocr_saved_frame)
    selected = _read_frame(selected_frame, 5, ocr_saved_frame=ocr_saved_frame)
    candidates, marked = [], []
    for row, top in enumerate(_ROWS, 1):
        for col, left in enumerate(_COLUMNS, 1):
            badge = (left + 2, top + 26)
            if before.getpixel(badge) == (255, 51, 118):
                raise TourSubmitError(f'巡演初帧r{row}c{col}已有选中徽标')
            if selected.getpixel(badge) == (255, 51, 118):
                marked.append((row, col))
            ribbon = before.crop((left + 10, top + 1, left + 45, top + 9))
            orange = sum(rgb == (255, 80, 49) for rgb in ribbon.getdata())
            if orange == 0:
                candidates.append((row, col))
            elif orange < 20:
                raise TourSubmitError(f'巡演初帧r{row}c{col}重复标记不明确（{orange}像素）')
    if len(candidates) < 5:
        raise TourSubmitError(f'巡演初帧仅核实{len(candidates)}个无重复标记卡位，要求至少五个')
    expected = candidates[:5]
    if marked != expected:
        raise TourSubmitError(f'巡演末帧选中卡位{marked}与应选卡位{expected}不符')
    ids = tuple(f'position:{batch_key}:r{row}c{col}' for row, col in expected)
    return dict(characters=tuple(Character(key, None, True, False) for key in ids),
        character_ids=ids, before_frame=before_frame, selected_frame=selected_frame,
        position_order_verified=True)
