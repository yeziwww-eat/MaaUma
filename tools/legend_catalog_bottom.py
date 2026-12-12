from pathlib import Path
from hashlib import sha256
from PIL import Image


STATIC_BOTTOM_REGIONS = (
    (36, 499, 234, 550),
    (36, 578, 234, 614),
    (32, 612, 239, 620),
    (36, 745, 234, 780),
    (36, 911, 459, 948),
    (470, 800, 680, 960),
    (695, 482, 704, 1014),
)


def read_legend_bottom_structure(frame):
    frame = Path(frame)
    with Image.open(frame) as source:
        if source.size != (720, 1280):
            raise ValueError(f'传奇目录图尺寸 {source.size!r}，期望 (720, 1280)')
        image = source.convert('RGB')
        thumb = [y for y in range(482, 1025)
                 if max(image.getpixel((699, y))) < 180]
        if not thumb or (min(thumb), max(thumb)) != (942, 1013):
            raise ValueError('传奇末页滑块位置不是已取证的942..1013')
        if image.getpixel((699, 1009)) != (123, 121, 140):
            raise ValueError('传奇末页滑块未覆盖已取证轨道末端1009')
        edges = {}
        for y, minimum in ((614, 580), (781, 590), (948, 390)):
            count = sum(max(abs(a - b) for a, b in zip(image.getpixel((x, y)),
                        image.getpixel((x, y + 1)))) >= 20 for x in range(30, 688))
            if count < minimum:
                raise ValueError(f'传奇末页卡底边y={y}仅{count}个梯度点，期望至少{minimum}')
            edges[y] = count
        signatures = [sha256(image.crop(roi).tobytes()).hexdigest()
                      for roi in STATIC_BOTTOM_REGIONS]
    return {'frame': str(frame.resolve()), 'sha256': sha256(frame.read_bytes()).hexdigest(),
            'thumb': (942, 1013), 'track_core_end': 1009, 'edges': edges,
            'static_regions': STATIC_BOTTOM_REGIONS, 'static_signatures': signatures,
            'new_marker_verified': False, 'stable_targets_verified': False,
            'scan_complete': False, 'can_submit': False}


def verify_legend_bottom_pair(first, second):
    before = read_legend_bottom_structure(first)
    after = read_legend_bottom_structure(second)
    if before['edges'] != after['edges'] or before['static_signatures'] != after['static_signatures']:
        raise ValueError('传奇末页静态结构或内容变化，不能核实同一目录终点')
    return {'status': 'bottom_structure_verified', 'observations': (before, after),
            'scan_complete': False, 'stable_targets_verified': False, 'can_submit': False}


def read_legend_bottom_catalog(frame, *, ocr_saved_frame):
    if __package__:
        from .legend_catalog_ocr import read_legend_catalog_controls
        from .legend_catalog_layout import read_legend_card_boxes
        from .story_catalog_ocr import line_text
    else:
        from legend_catalog_ocr import read_legend_catalog_controls
        from legend_catalog_layout import read_legend_card_boxes
        from story_catalog_ocr import line_text
    structure = read_legend_bottom_structure(frame)
    controls = read_legend_catalog_controls(frame, ocr_saved_frame=ocr_saved_frame)
    layout = read_legend_card_boxes(frame)
    if len(layout['cards']) != 8 or layout['bottom_empty_slot'] is None:
        raise ValueError('传奇末页不是已取证的八卡和末行第三空槽布局')
    roi = (600, 0, 100, 45)
    blocks = ocr_saved_frame(str(frame), roi, scale=3)
    text = line_text(blocks, roi)
    if text not in ('0/1', '1/1'):
        raise ValueError(f'传奇次数读到{text!r}，期望0/1或1/1')
    return {'page': 'legend_list', 'structure': structure, 'controls': controls,
            'layout': layout, 'tickets': int(text[0]), 'ticket_blocks': blocks,
            'scan_complete': False, 'stable_targets_verified': False, 'can_submit': False}
