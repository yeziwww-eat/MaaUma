import numpy as np
from PIL import Image


_COLUMNS = ((32, 240), (256, 464), (480, 688))
_VIEW_TOP = 470
_CONTROLS_TOP = 969
_CARD_HEIGHT = 152


def read_legend_card_boxes(frame):
    # 行列从 0 起，box 为 (x, y, 宽, 高)。
    with Image.open(frame) as source:
        if source.size != (720, 1280):
            width, height = source.size
            raise ValueError(f"传奇目录截图 {frame} 为 {width}×{height}，要求 720×1280")
        pixels = np.asarray(source.convert("RGB"), dtype=np.int16)

    red, green, blue = pixels.transpose(2, 0, 1)
    gray = (abs(red - green) <= 8) & (blue - red >= 4) & (blue - red <= 36)
    side = gray & (red >= 100) & (red <= 216)
    lip = gray & (red >= 80) & (red <= 135) & (blue - red >= 15)
    bottom_lines = np.stack([
        lip[_VIEW_TOP:_CONTROLS_TOP, left + 20:right - 20].mean(axis=1) >= 0.9
        for left, right in _COLUMNS
    ], axis=1)
    lines = np.flatnonzero(bottom_lines.any(axis=1))
    runs = np.split(lines, np.flatnonzero(np.diff(lines) > 1) + 1)

    row_boxes = []
    for run in runs:
        if not run.size:
            continue
        # 深灰底边下约有两像素抗锯齿。视口顶线最多与三像素卡顶重叠。
        bottom = _VIEW_TOP + int(run[-1]) + 3
        top = bottom - _CARD_HEIGHT
        if top < _VIEW_TOP - 3 or bottom > _CONTROLS_TOP:
            continue
        top = max(top, _VIEW_TOP)
        columns = []
        for column, (left, right) in enumerate(_COLUMNS):
            if not bottom_lines[run, column].any():
                continue
            # 左上角标会挡住圆角，检查角标下方两条灰色直边。
            edges = side[top + 30:bottom - 12]
            if (edges[:, left:left + 2].any(axis=1).mean() >= 0.9
                    and edges[:, right - 2:right].any(axis=1).mean() >= 0.9):
                columns.append(column)
        if columns == [0, 1, 2] or columns == [0, 1]:
            row_boxes.append((top, bottom, columns))

    cards = []
    bottom_empty_slot = None
    row = 0
    for top, bottom, columns in row_boxes:
        if columns == [0, 1]:
            left, right = _COLUMNS[2]
            slot = pixels[top:bottom, left:right]
            panel = (slot.min(axis=2) >= 230) & (np.ptp(slot, axis=2) <= 14)
            if bottom != row_boxes[-1][1] or panel.mean() < 0.98:
                continue
            bottom_empty_slot = {"row": row, "column": 2, "box": (left, top, right - left, bottom - top)}
        for column in columns:
            left, right = _COLUMNS[column]
            cards.append({"row": row, "column": column, "box": (left, top, right - left, bottom - top)})
        row += 1
    return {"cards": cards, "bottom_empty_slot": bottom_empty_slot}
