"""巡演到时本地检查：账本是预约唯一来源，无设备/服务/领取动作。"""
from datetime import datetime

try:
    from .feature_state import read_feature_state
    from .nationwide_tour import TourStore, TourError
    from .tour_due_preflight import due_preflight
except ImportError:
    from feature_state import read_feature_state
    from nationwide_tour import TourStore, TourError
    from tour_due_preflight import due_preflight

CHECK_ID = 'tour_check'
CHECK_LABEL = '巡演到时检查（本地）'


def _aware(now):
    if type(now) is not datetime or now.tzinfo is None or now.utcoffset() is None:
        raise TourError('本地检查时间必须带明确时区')
    return now


def reservation(root, *, now):
    """只读投影已核实实际结束时间；未初始化/未决不创建预约。"""
    now = _aware(now)
    state = read_feature_state(root, 'nationwide_tour')
    counts = state.get('counts', {})
    due = None
    progress = state.get('progress') or {}
    per_venue = progress.get('phase') == 'per_venue_tracking'
    if (state['status'] == 'observed' and state.get('next_check_at') is not None
            and (counts.get('running') == 1 or per_venue)):
        due = datetime.fromisoformat(state['next_check_at'])
        _aware(due)
    return {
        'id': CHECK_ID, 'label': CHECK_LABEL,
        'help': '只更新本地到时状态，等待现场核验；不开始巡演、不领取、不唤醒设备',
        'kind': 'internal', 'entries': [], 'calls': [],
        'enabled': due is not None, 'runnable': due is not None,
        'next_check_at': due.isoformat() if due is not None else None,
        'state': state['status'],
        'due_for_review': (counts.get('due_unclaimed', 0) == 1
                           or progress.get('venue_counts', {}).get('due_unclaimed', 0) > 0
                           or progress.get('venue_counts', {}).get('claim_uncertain', 0) > 0),
        'device_action': False,
    }


def advance_due(root, *, now):
    """串行调度调用；只将原running版本CAS标到时，不根据到点判可领取。"""
    now = _aware(now)
    state = read_feature_state(root, 'nationwide_tour')
    if state['status'] != 'observed':
        raise TourError('本地巡演账本无法核验，不更新或重建')
    from pathlib import Path
    store = TourStore(Path(root) / 'tour.sqlite3')
    jobs = [job for job in store.snapshot() if job.state != 'completed']
    if len(jobs) != 1:
        raise TourError('只有单个未决批次可做本地到时迁移')
    job = jobs[0]
    if job.execution_mode == 'per_venue':
        try:
            from .tour_venue_start import TourVenueStartStore
        except ImportError:
            from tour_venue_start import TourVenueStartStore
        venues = TourVenueStartStore(store)
        expected = venues.snapshot(job.id)
        # 到点迁移前先按原快照给出单场到期判定：别处有未决开始意图时，
        # 到点场次仍会被记成 due_unclaimed，但可领 ordinal 必须为空（与 begin_claim 同一条件）。
        decision = due_preflight(expected, now=now)
        result = venues.mark_due(expected, now=now)
        if venues.snapshot(job.id) != result:
            raise TourError('逐场到时状态无法读回')
        changed = [v.ordinal for before, v in zip(expected.venues, result.venues)
                   if before.state == 'running' and v.state == 'due_unclaimed']
        return {'state': 'per_venue_due', 'updated_ordinals': changed,
                'device_action': False, 'reason': '仅逐场计时到点，未领取或开始',
                'due_preflight': decision,
                # 本地 CAS 判定，不是设备领取许可；列表使用原计划零基 ordinal。
                'claim_ordinals': list(decision['claim_ordinals'])}
    if job.state != 'running':
        raise TourError('只有已核实运行中的整批可做本地到时迁移')
    if now < job.actual_end_at:
        raise TourError('尚未到实际整批结束时间')
    result = store.mark_due(job, now=now)
    if result not in store.snapshot():
        raise TourError('到时状态无法读回，禁止继续')
    return {'state': result.state, 'device_action': False,
            'reason': '仅计时到点，等待现场核实可领取；未执行设备动作'}
