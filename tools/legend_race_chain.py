"""Round341 single-race chain from the caller-bound item confirmation page."""

from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

import numpy as np
from PIL import Image

from legend_race_ocr import read_legend_race_page
from task_click_chain import write_json_atomic


class LegendChainError(RuntimeError):
    pass


_SIZE = (720, 1280)
_IDENTITY = ('神鷹', '日本盃HARD', '小栗帽')
_REFERENCE_DIR = Path(__file__).resolve().parents[1] / '_research/feature-evidence/live341'
# Per ROI: maximum mean RGB error and fraction of pixels changed by more than 25.
_PAGES = {
    'item_confirmation': ('legend-submit-verified.png', (
        ('heading', (285, 300, 160, 60), 8, .10),
        ('left_empty', (232, 699, 123, 123), 4, .025),
        ('right_empty', (365, 699, 123, 123), 4, .025),
        ('ticket_transition', (320, 820, 185, 55), 2, .009),
        ('ticket_icon', (393, 916, 44, 27), 8, .15),
        ('cost', (460, 910, 120, 45), 3, .025),
    )),
    'pre_race': ('legend-submit-after.png', (
        ('race_title', (275, 10, 210, 65), 15, .24),
        ('horse_name', (320, 827, 102, 34), 10, .15),
        ('watch', (175, 1140, 160, 65), 12, .17),
    )),
    'place': ('legend-first-place.png', (
        ('tap', (312, 1037, 101, 43), 28, .40),
    )),
    'win': ('legend-win-verified.png', (
        ('win', (24, 922, 184, 96), 24, .38),
        ('opponent_name', (371, 177, 69, 37), 9, .14),
        ('horse_name', (22, 1072, 116, 37), 11, .16),
        ('continue', (473, 1158, 87, 42), 12, .20),
    )),
    'reward': ('legend-reward-before-close.png', (
        ('reward_title', (226, 227, 267, 66), 18, .28),
        ('continue', (316, 1158, 87, 42), 12, .20),
    )),
    'daily_hub': ('legend-debit-verified.png', (
        ('hub_title', (325, 766, 172, 33), 11, .17),
        ('legend_label', (411, 982, 211, 37), 12, .17),
    )),
}
_STEPS = (
    ('submit', 'item_confirmation', (499, 897), 'pre_race'),
    ('watch', 'pre_race', (253, 1174), 'place'),
    ('place', 'place', (360, 1060), 'win'),
    ('win_continue', 'win', (516, 1176), 'reward'),
    ('reward_continue', 'reward', (360, 1176), 'daily_hub'),
)
_NAMES = tuple(step[0] for step in _STEPS)


def _image(path):
    with Image.open(path) as image:
        if image.size != _SIZE:
            raise LegendChainError(f'画面尺寸 {image.size}，期望 {_SIZE}，证据 {path}')
        return np.asarray(image.convert('RGB'), dtype=np.int16)


def _crop(image, box):
    x, y, width, height = box
    return image[y:y + height, x:x + width]


def _templates(pages):
    templates = {}
    for page in pages:
        filename, regions = _PAGES[page]
        reference = _image(_REFERENCE_DIR / filename)
        templates[page] = tuple(
            (name, box, mean, changed, _crop(reference, box).copy())
            for name, box, mean, changed in regions
        )
    return templates


def _mismatches(image, templates):
    mismatches = []
    for name, box, mean, changed, template in templates:
        delta = np.abs(_crop(image, box) - template)
        actual_mean = float(delta.mean())
        actual_changed = float((delta.max(axis=2) > 25).mean())
        if actual_mean > mean or actual_changed > changed:
            mismatches.append(f'{name}={actual_mean:.2f}/{actual_changed:.3f}')
    return mismatches


def create_legend_operation(path, *, target, race, horse, evidence):
    """Bind the caller's verified target and horse to the final confirmation PNG path."""
    if (target, race, horse) != _IDENTITY:
        raise LegendChainError(f'单局原目标/赛事/角色需为 {_IDENTITY}')
    path = Path(path).absolute()
    evidence = Path(evidence).resolve(strict=True)
    template = _templates(('item_confirmation',))['item_confirmation']
    mismatches = _mismatches(_image(evidence), template)
    if mismatches:
        raise LegendChainError(f'原始证据不是空槽、免费单票确认页 {evidence} {mismatches}')
    operation = {
        'schema': 'legend_race_chain/1', 'operation_id': uuid4().hex,
        'target': target, 'race': race, 'horse': horse,
        'tickets_before': 1, 'ticket_cost': 1, 'items': [],
        'evidence': {'frame': str(evidence), 'sha256': sha256(evidence.read_bytes()).hexdigest()},
        'phase': 'ready', 'current_step': 'submit', 'steps': {},
    }
    write_json_atomic(path, operation, exclusive=True)
    return operation


def _load_operation(path):
    operation = json.loads(path.read_text(encoding='utf-8'))
    if (operation.get('schema') != 'legend_race_chain/1'
            or tuple(operation.get(key) for key in ('target', 'race', 'horse')) != _IDENTITY
            or type(operation.get('tickets_before')) is not int or operation['tickets_before'] != 1
            or type(operation.get('ticket_cost')) is not int or operation['ticket_cost'] != 1
            or operation.get('items') != []):
        raise LegendChainError(f'操作日志身份或原始单票配置不符 {path}')
    phase, current, steps = (operation[key] for key in ('phase', 'current_step', 'steps'))
    if phase in ('ready', 'intent') and current in _NAMES:
        index = _NAMES.index(current)
    elif (phase, current) in (('verify_tickets', 'read_final_tickets'), ('completed', None)):
        index = len(_NAMES)
    else:
        raise LegendChainError(f'操作日志阶段不符 {phase!r}/{current!r}')
    pending = int(phase == 'intent')
    if (set(steps) != set(_NAMES[:index + pending])
            or any(not steps[name].get('intent') or not steps[name].get('after') for name in _NAMES[:index])
            or (pending and (not steps[current].get('intent') or 'after' in steps[current]))):
        raise LegendChainError(f'操作日志逐步证据与阶段不符 {phase!r}/{current!r}')
    if phase == 'completed' and (type(operation.get('tickets_after')) is not int
                                 or operation['tickets_after'] != 0 or not operation.get('debit_evidence')):
        raise LegendChainError('完成日志缺少实际零票证据')
    if index == 0 and phase == 'ready':
        evidence = operation['evidence']
        if sha256(Path(evidence['frame']).read_bytes()).hexdigest() != evidence['sha256']:
            raise LegendChainError('原始起点证据已改变')
    return operation, index


def run_legend_chain(nav, directory, *, operation_path, guard, read_final_tickets, clock=None):
    """Guard checks the caller-held device and operation lease. Readers receive saved paths."""
    operation_path = Path(operation_path).absolute()
    operation, index = _load_operation(operation_path)
    if operation['phase'] == 'completed':
        return operation
    clock = clock if clock is not None else lambda: datetime.now(timezone.utc)
    templates = _templates(_PAGES)
    directory = Path(directory).absolute()
    directory.mkdir(parents=True, exist_ok=True)

    def check_guard():
        if guard() is False:
            raise LegendChainError('传奇单局门禁拒绝')

    def observe(page, label):
        check_guard()
        frame = str(directory / f'legend-{label}-{uuid4().hex}.png')
        if nav.shot(frame) is not True:
            raise LegendChainError(f'传奇新帧保存失败，期望 {page}，路径 {frame}')
        mismatches = _mismatches(_image(frame), templates[page])
        if mismatches:
            try:
                blocks = nav.ocr_saved_frame(frame, (0, 0, *_SIZE), 1)
                diagnostic = ' | '.join(block['text'] for block in blocks) or '无识别文字'
            except Exception as exc:
                diagnostic = f'OCR 诊断失败 {exc!r}'
            raise LegendChainError(f'传奇目标页未命中 {page}，帧 {frame}，ROI {mismatches}，OCR {diagnostic}')
        seen = {'page': page, 'frame': frame, 'at': clock().isoformat()}
        if page == 'place':
            # tap ROI 只能证明是名次页，不能证明名次；名次必须真读。
            unread = read_legend_race_page(frame, ocr_saved_frame=nav.ocr_saved_frame)
            if unread.page != 'place':
                raise LegendChainError(f'传奇名次页未核实，帧 {frame}，识别为 {unread.page!r}')
            seen['placing'] = unread.placing
        return seen

    seen = None
    for pos in range(index, len(_STEPS)):
        name, source, (x, y), destination = _STEPS[pos]
        if operation['phase'] == 'ready':
            before = seen if seen is not None else observe(source, f'{name}-before')
            check_guard()
            operation['steps'][name] = {'intent': {
                'before': before, 'destination': destination, 'tap': [x, y],
                'wait': 8, 'at': clock().isoformat(),
            }}
            operation['phase'] = 'intent'
            write_json_atomic(operation_path, operation)
            if nav.tap(x, y, wait=8) is False:
                raise LegendChainError(f'{name} 点击回执失败，保留原意图，重启仅核对 {destination}')
        seen = observe(destination, f'{name}-after')
        operation['steps'][name]['after'] = seen
        if pos + 1 < len(_STEPS):
            operation['phase'], operation['current_step'] = 'ready', _NAMES[pos + 1]
        else:
            operation['phase'], operation['current_step'] = 'verify_tickets', 'read_final_tickets'
        write_json_atomic(operation_path, operation)

    final = seen if seen is not None else observe('daily_hub', 'debit')
    check_guard()
    tickets = read_final_tickets(final['frame'])
    operation['debit_evidence'] = final
    if type(tickets) is not int or tickets != 0:
        write_json_atomic(operation_path, operation)
        raise LegendChainError(f'每日挑战传奇余票未核实为整数 0，实读 {tickets!r}，帧 {final["frame"]}')
    place = operation['steps']['place']['intent']['before']
    placing = (place['placing'] if 'placing' in place
               else read_legend_race_page(place['frame'], ocr_saved_frame=nav.ocr_saved_frame).placing)
    operation.update(phase='completed', current_step=None, tickets_after=tickets,
                     result='win' if placing == 1 else 'lose', placing=placing)
    write_json_atomic(operation_path, operation)
    return operation
