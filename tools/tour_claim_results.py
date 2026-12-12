import json
import re
import time
from pathlib import Path
from datetime import timedelta
from uuid import uuid4

if __package__:
    from .tour_result_ocr import (TourResultNotReady, read_tour_result, read_tour_reward_received,
        read_tour_event_result, read_tour_event_reward, read_tour_return_home)
    from .tour_live_adapters import (FULL, HEADER, BODY, connection_checkpoint, ensure_tour_hub,
        hub_observation, inspect_tour_hub_frame)
    from .tour_catalog_ocr import normalized
    from .tour_venue_submit import TourVenueEvidence
    from .tour_submit import TourSubmitError
    from .task_click_chain import _write_journal
    from .daily_home_start import verify_home_start
    from .nav_lib import TapResultUnknown, settlement_guard
else:
    from tour_result_ocr import (TourResultNotReady, read_tour_result, read_tour_reward_received,
        read_tour_event_result, read_tour_event_reward, read_tour_return_home)
    from tour_live_adapters import (FULL, HEADER, BODY, connection_checkpoint, ensure_tour_hub,
        hub_observation, inspect_tour_hub_frame)
    from tour_catalog_ocr import normalized
    from tour_venue_submit import TourVenueEvidence
    from tour_submit import TourSubmitError
    from task_click_chain import _write_journal
    from daily_home_start import verify_home_start
    from nav_lib import TapResultUnknown, settlement_guard


def _result_stage(blocks):
    labels = {normalized(b['text']) for b in blocks if b['score'] >= .9}
    for label, stage in (
        ('領取完畢', 'received'),
        ('活動報酬', 'reward'),
        ('全國巡演首頁', 'home'),
        ('獲得道具', 'venue'),
        ('獲得活動Pt', 'event'),
    ):
        if label in labels:
            return stage
    if any(normalized(b['text']) == '全國巡演' and b['box'][1] < 60
           for b in blocks if b['score'] >= .9):
        return 'hub'
    if any(b['score'] >= .9 and b['box'][1] < 120 and
           re.fullmatch(r'完成[1-9][0-9]*次全國巡演吧', normalized(b['text'])) for b in blocks):
        return 'achievement'
    return None


def finish_tour_claim(expected, ordinal, *, slot, nav, journal, guard, clock):
    if (type(ordinal) is not int or not 0 <= ordinal < len(expected.venues)
            or type(slot) is not int or slot not in (1, 2, 3)
            or not callable(guard) or not callable(clock)):
        raise TourSubmitError('结果链要求原场次序号、明确槽位和父门禁')
    item = expected.venues[ordinal]
    if item.state != 'claim_uncertain':
        raise TourSubmitError('结果链要求原领取未决场次与明确槽位')
    def ready():
        permitted=guard()
        if permitted is not None and permitted is not True:
            raise TourSubmitError('巡演结果设备门禁拒绝')
    ready()
    journal = Path(journal)
    journal.parent.mkdir(parents=True, exist_ok=True)
    identity = dict(job_id=expected.job.id, ordinal=ordinal, venue_id=item.venue_id,
        # 人工指定的既有完成场次没有原计时，保留未知；不补造开始/结束时间。
        slot=slot, actual_end_at=item.actual_end_at.isoformat() if item.actual_end_at else None,
        claim_evidence=item.claim_evidence, claim_at=item.claim_at.isoformat())
    state = json.loads(journal.read_text(encoding='utf8')) if journal.exists() else {
        'identity': identity, 'actions': [], 'verified_venue_frame': None,
        'received_frame': None, 'completed': False}
    if state['identity'] != identity:
        raise TourSubmitError('结果日志不属于原场次、槽位或领取意图')

    if state['actions'] or state['verified_venue_frame']:
        first = state['actions'][0] if state['actions'] else {}
        if (first.get('stage') != 'venue' or not state['verified_venue_frame']
                or first.get('frame') != state['verified_venue_frame']):
            raise TourSubmitError('场地结果证据与原结果动作日志不一致')

    def save():
        _write_journal(journal, state)

    def hub_attributable():
        # 空槽只认已存收据：必须先有本场场地结果页，再由原按钮链末尾重演一次 successors 关系，
        # 使 hub 在导航/核槽之前即被证成最近一次动作的合法后继；completed 本身不算证据
        # （完成态不落 hub 动作，旧日志可能停在别的阶段），故不能单独绕过动作顺序。
        return (bool(state['verified_venue_frame']) and bool(state['actions'])
            and 'hub' in successors[state['actions'][-1]['stage']])

    successors = {'venue': ('received', 'event'), 'received': ('event',),
        'event': ('reward',), 'reward': ('home',), 'home': ('hub',)}
    transition_reads = 0

    def shot():
        captured = clock()  # 采集起始时间，与原内联截图的取时一致
        path = str(journal.parent / ('result-' + uuid4().hex + '.png'))
        if nav.shot(path) is not True:
            raise TourSubmitError('巡演结果截图失败')
        return path, captured

    for _ in range(8):
        ready()
        frame, observed = shot()
        blocks = nav.ocr_saved_frame(frame, FULL, scale=2)
        if connection_checkpoint(frame, nav.ocr_saved_frame, ready):
            # 恢复已核主页：原结果页已丢失，只能按原大厅槽复核，不重发任何结果按钮。
            frame, observed = shot()
            blocks = nav.ocr_saved_frame(frame, FULL, scale=2)
        stage = _result_stage(blocks)
        if stage == 'achievement':
            transition_reads += 1
            state.setdefault('readiness_waits', []).append(dict(
                stage='achievement', frame=frame, attempt=transition_reads, inputs=0))
            save()
            if transition_reads >= 3:
                raise TourSubmitError('巡演成就过渡三次未结束，保留原领取')
            ready()
            time.sleep(3)
            continue
        if stage is None and verify_home_start(frame, nav.ocr_saved_frame):
            # 恢复主页未必能被原按钮证成后继：先按同一收据判据核实，再走唯一大厅入口，
            # 免得为无归属主页白导航一次，之后才被下面的后继门禁拒绝。
            if not hub_attributable():
                raise TourSubmitError('恢复主页无原结果收据归属，不导航大厅，保留未决待人工核')
            frame, observed = ensure_tour_hub(nav, frame, observed,
                shot=shot, clock=clock, guard=ready)
            blocks = nav.ocr_saved_frame(frame, FULL, scale=2)
            stage = _result_stage(blocks)
        if stage is None:
            raise TourSubmitError('未识别的巡演结果页，保留未决且不补领')

        previous = state['actions'][-1] if state['actions'] else None
        if previous is not None:
            # 等待日志可能已记录首张后继帧，仍须校验最近一次动作。
            if stage not in successors[previous['stage']]:
                raise TourSubmitError('未核实原结果按钮后继页面，禁止重放该按钮')
            previous.setdefault('observed_after', frame)
        if state['completed'] and stage != 'hub':
            raise TourSubmitError('已完成结果日志与当前页面冲突')

        crops = {}

        def cached(path, roi, scale=1):
            if tuple(roi) == tuple(FULL):
                return blocks
            key = (tuple(roi), scale)
            if key not in crops:
                crops[key] = nav.ocr_saved_frame(path, roi, scale=scale)
            return crops[key]

        if stage == 'hub':
            if not hub_attributable():
                raise TourSubmitError('空槽缺少归属明确的原结果收据和首页返回链')
            slots = inspect_tour_hub_frame(frame, ocr_saved_frame=cached, observed_at=observed)
            current = slots[slot-1]
            if current.status != 'empty' or not current.confirmed or current.blocked:
                raise TourSubmitError('原领取槽位尚未独立核实为空')
            if not observed <= clock() < observed+timedelta(seconds=20):
                raise TourSubmitError('领取完成新帧已过期')
            state['completed'] = True
            state['completion_frame'] = frame
            state['hub_observation'] = hub_observation(frame, observed, slots)
            save()
            return TourVenueEvidence(expected.job.id, ordinal, item.venue_id,
                item.character_ids, 'completed', frame, True, True, True, True,
                observed, observed+timedelta(seconds=20), item.actual_end_at, None)

        if not state['verified_venue_frame'] and stage != 'venue':
            raise TourSubmitError('缺少本场准确场地结果页，不接管无归属结果')
        readers = {
            'venue': (read_tour_result, 'continue_box', {'venue_id': item.venue_id}),
            'received': (read_tour_reward_received, 'close_box', {}),
            'event': (read_tour_event_result, 'continue_box', {}),
            'reward': (read_tour_event_reward, 'continue_box', {}),
            'home': (read_tour_return_home, 'home_box', {})}
        for attempt in range(3):
            reader, target_key, arguments = readers[stage]
            try:
                proof = reader(frame, ocr_saved_frame=cached, **arguments)
                break
            except TourResultNotReady:
                # 等待帧不套 spend_guard：它无条件命中「寶石」，而等待帧是还在播的
                # 结算画面、宝石只会以奖励出现，套上去会把可重试的动画帧升级成硬失败。
                # 真会花宝石/结晶的屏仍由结算页判据拦住。
                if settlement_guard(blocks):
                    raise TourSubmitError('巡演动画等待帧消费闸拒绝')
                state.setdefault('readiness_waits', []).append(dict(
                    stage=stage, frame=frame, attempt=attempt+1, inputs=0))
                save()
                if attempt == 2:
                    raise
                ready()
                time.sleep(3)
                ready()
                observed = clock()
                frame = str(journal.parent / ('result-' + uuid4().hex + '.png'))
                if nav.shot(frame) is not True:
                    raise TourSubmitError('巡演动画等待截图失败')
                blocks = nav.ocr_saved_frame(frame, FULL, scale=2)
                crops.clear()
                new_stage = _result_stage(blocks)
                if new_stage != stage:
                    # 活动Pt按钮尚未出现时，领取回执可能覆盖汇总页。
                    if (stage != 'event' or new_stage != 'received' or
                            previous is None or previous['stage'] != 'venue'):
                        raise TourSubmitError('巡演动画等待帧未核实为原动作的后继')
                    stage = new_stage
        target = proof[target_key]
        if stage == 'venue':
            state['verified_venue_frame'] = frame
        elif stage == 'received':
            state['received_frame'] = frame
        # 结算/领取页换成结算页判据，不再用会误命中的 spend_guard：各页 reader 的
        # _FORBIDDEN 已经拦过消耗/購買/有償，这里是点下去前的第二道，只认真花钱的屏。
        if settlement_guard(blocks):
            raise TourSubmitError('巡演结果页消费闸拒绝输入')
        ready()
        if not observed <= clock() < observed+timedelta(seconds=20):
            raise TourSubmitError('巡演结果按钮新帧已过期')
        state['actions'].append(dict(stage=stage, frame=frame, target=target))
        save()
        ready()
        if not observed <= clock() < observed+timedelta(seconds=20):
            raise TourSubmitError('巡演结果意图落盘后新帧已过期，保留原动作')
        try:
            nav.tap_box(target, '巡演结果：'+stage, wait=3)
        except TapResultUnknown as exc:
            # tap_box 恒返回 None，回执不明只以异常表达；意图已落盘，保留不重发。
            raise TourSubmitError('巡演结果点击响应未知，保留原意图且不重发') from exc
    raise TourSubmitError('结果页阶段预算耗尽，保留原领取未决且不重放')
