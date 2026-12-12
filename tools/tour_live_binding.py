from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from .tour_catalog_ocr import normalized
    from .tour_choice_plan import choice_batch, choice_observation
    from .tour_hub_ocr import TITLE_ROWS, read_hub_body
    from .tour_live_adapters import BODY, FULL, SLOT_ROWS, TourLiveAdapter, TourLiveBinding, _checked, _utc
    from .tour_position_selection import read_position_selection
    from .tour_random_selection import read_random_selection
    from .tour_route import run_tour_request_script, verify_tour_request
    from .tour_setup_ocr import read_confirmation_listing, read_option
    from .tour_submit import TourSubmitError
else:
    from tour_catalog_ocr import normalized
    from tour_choice_plan import choice_batch, choice_observation
    from tour_hub_ocr import TITLE_ROWS, read_hub_body
    from tour_live_adapters import BODY, FULL, SLOT_ROWS, TourLiveAdapter, TourLiveBinding, _checked, _utc
    from tour_position_selection import read_position_selection
    from tour_random_selection import read_random_selection
    from tour_route import run_tour_request_script, verify_tour_request
    from tour_setup_ocr import read_confirmation_listing, read_option
    from tour_submit import TourSubmitError

_START = (300, 1050, 100, 60)
_CLAIM = ('巡演完成', '領取', '領取獎勵')


class _Prepared(dict):
    def __missing__(self, ordinal):
        raise TourSubmitError(f'原巡演场次 ordinal={ordinal} 缺少已准备来源')


class _SavedFrameNav:
    def __init__(self, nav):
        self._nav = nav
        self._cache = {}

    def shot(self, path):
        return self._nav.shot(path)

    def tap_box(self, *args, **kwargs):
        return self._nav.tap_box(*args, **kwargs)

    def spend_guard(self, blocks):
        return self._nav.spend_guard(blocks)

    def gem_screen(self, blocks):
        return self._nav.gem_screen(blocks)

    def _raw(self, frame, roi, scale=1):
        identity = str(Path(frame)), tuple(roi), scale
        if identity not in self._cache:
            self._cache[identity] = self._nav.ocr_saved_frame(identity[0], identity[1], scale=scale)
        return self._cache[identity]

    def ocr_saved_frame(self, frame, roi, scale=1):
        if tuple(roi) == BODY:
            return read_hub_body(frame, ocr_saved_frame=self._raw)
        return self._raw(frame, roi, scale=scale)


def _one_target(blocks, labels, *, strip_suffix=False):
    hits = []
    for block in blocks:
        text = normalized(block['text'])
        if strip_suffix:
            text = text.rstrip('/!')
        if text in labels:
            hits.append(block)
    if len(hits) != 1:
        raise TourSubmitError(f'当前帧控件{labels!r}须唯一，实际{len(hits)}个')
    return _checked(hits)[0]


class _PreparedTourAdapter(TourLiveAdapter):
    def __init__(self, nav, directory, *, entries, venues, guard, serial_owner, clock,
                 current_catalog=None):
        super().__init__(nav, directory, guard=guard, serial_owner=serial_owner,
                         clock=clock, read_binding=self._read_source_binding)
        self.entries, self.venues = entries, venues
        self.current_catalog = current_catalog
        self._start_context = {}

    def _shot(self, *, hub_read=False):
        frame, observed = super()._shot(hub_read=hub_read)
        self._capture = frame, observed
        return frame, observed

    def _option(self, entry):
        option = read_option(entry['option_frame'], ocr_saved_frame=self.nav.ocr_saved_frame)
        if option.venue_id != entry['venue_id']:
            raise TourSubmitError(f"场次{entry['ordinal']}原选项场地与来源不符")
        return option

    def _read_start_context(self, plan, entry):
        batch = choice_batch(plan)
        if batch is None or plan.people_per_venue != 5 or entry['selection_kind'] != plan.character_mode:
            raise TourSubmitError('原计划须为本批五个操作槽且选人方式一致')
        read = self.nav.ocr_saved_frame
        option = self._option(entry)
        if option.duration_seconds != plan.duration_seconds:
            raise TourSubmitError(f'原选项时长{option.duration_seconds}与计划{plan.duration_seconds}不符')
        before, selected = entry['before_frame'], entry['selected_frame']
        arguments = {'batch_' + 'key': batch, 'ocr_saved_frame': read}
        if plan.character_mode == 'game_random':
            receipt = read_random_selection(before, selected,
                chain_journal=entry['selection_journal'], **arguments)
        elif plan.character_mode == 'lowest_affinity':
            receipt = read_position_selection(before, selected, **arguments)
        else:
            raise TourSubmitError(f'选人方式未经核实：{plan.character_mode!r}')
        hub = entry['hub_frame']
        self._safe(hub, hub_read=True)
        self._safe(selected)
        captured = datetime.fromtimestamp(Path(hub).stat().st_mtime, timezone.utc)
        slots = self._slots(hub, captured)
        if slots[entry['slot']-1].status != 'empty':
            raise TourSubmitError(f"原大厅目标槽位{entry['slot']}非空")
        return option, receipt, sum(slot.status != 'empty' for slot in slots)

    def _read_source_binding(self, frame, expected, ordinal, stage):
        entry = self.entries[ordinal]
        captured_frame, observed = self._capture
        if captured_frame != frame:
            raise TourSubmitError('绑定必须使用当前截图及真实采集时间')
        read = self.nav.ocr_saved_frame
        whole = read(frame, FULL, scale=2)
        if self.nav.spend_guard(whole)[0] != 'ok' or self.nav.gem_screen(whole):
            raise TourSubmitError('当前巡演帧消费闸拒绝')
        item, slot = expected.venues[ordinal], entry['slot']
        common = dict(job_id=expected.job.id, venue_id=entry['venue_id'], slot=slot,
                      observed_at=observed, ordinal=ordinal, confirmed=True,
                      single_action_confirmed=True, no_spend_confirmed=True)
        if stage == 'start':
            option, receipt, active = self._start_context[ordinal]
            listing = read_confirmation_listing(frame, ocr_saved_frame=read)
            if (listing.venue_id, listing.title) != (option.venue_id, option.title):
                raise TourSubmitError('当前确认场地或完整活动标题与原选项不符')
            venues = (self.venues if self.current_catalog is None else
                      self.current_catalog.venues_for_start(expected, ordinal, slot))
            obs = choice_observation(expected.job.plan, ordinal, receipt,
                venues=venues, active_count=active, evidence=frame)
            return TourLiveBinding(**common, character_ids=tuple(c.character_id for c in obs.characters),
                observation=obs, hub_frame=entry['hub_frame'], roster_frame=entry['selected_frame'],
                status='start_confirmation', target_box=_one_target(read(frame, _START, scale=3), ('開始', '開始!')))
        if stage != 'status':
            raise TourSubmitError(f'绑定阶段未经核实：{stage!r}')
        live_slot = self._slots(frame, observed)[slot-1]
        if live_slot.status not in ('running', 'completion_shown'):
            raise TourSubmitError(f'原槽位{slot}没有运行或完成证据：{live_slot.status}')
        option = self._option(entry)
        top, bottom = SLOT_ROWS[slot-1]
        row = [b for b in read(frame, BODY, scale=3) if top <= b['box'][1] < bottom]
        title_top, title_bottom = TITLE_ROWS[slot-1]
        titles = [b for b in read(frame, BODY, scale=3)
                  if title_top <= b['box'][1] < title_bottom
                  and normalized(b['text']).startswith('【')]
        if (len(titles) != 1 or normalized(_checked(titles)[0]['text']) != option.title
                or titles[0]['box'][1]+titles[0]['box'][3] > title_bottom):
            raise TourSubmitError(f'原槽位{slot}缺少同槽唯一高分完整标题{option.title!r}')
        if live_slot.status == 'running':
            end = live_slot.actual_end_at if item.actual_end_at is None else item.actual_end_at
            return TourLiveBinding(**common, character_ids=(), status='running', actual_end_at=end)
        if item.actual_end_at is None or _utc(item.actual_end_at) > observed:
            raise TourSubmitError('缺少原实际结束时间或截图时尚未到期')
        target = _one_target(row, _CLAIM, strip_suffix=True)
        if target['box'][1]+target['box'][3] > bottom:
            raise TourSubmitError('领取控件未完整落在本槽')
        return TourLiveBinding(**common, character_ids=(), status='claimable',
                               actual_end_at=item.actual_end_at, target_box=target)


def run_tour_live(store, request, nav, directory, *, source, read_configuration, guard,
                  prepare_source, serial_owner=True, clock=None, emit=print, current_catalog=None):
    from dataclasses import replace
    progress = verify_tour_request(store, request)
    entries = _Prepared(source['entries'])
    slots = _Prepared({i:entry['slot'] for i,entry in entries.items()})
    live_clock = clock if clock is not None else lambda: datetime.now(timezone.utc)
    adapter = _PreparedTourAdapter(_SavedFrameNav(nav), directory, entries=entries,
        venues=source['venues'], guard=guard, serial_owner=serial_owner, clock=live_clock,
        current_catalog=current_catalog)
    adapter._ready()
    for ordinal, entry in entries.items():
        adapter._option(entry)
        if progress.venues[ordinal].state == 'planned':
            adapter._start_context[ordinal] = adapter._read_start_context(progress.job.plan, entry)

    def prepare(expected, ordinal):
        nonlocal source
        settings, rules = read_configuration(source['rules'])
        if settings.enabled is not True:
            raise TourSubmitError('当前巡演配置未启用，不自动准备场次')
        if ordinal not in entries:
            source = prepare_source(expected, ordinal, source)
            entries.update(source['entries'])
            slots.update({i:e['slot'] for i,e in entries.items()})
            adapter.venues = source['venues']
        if ordinal not in adapter._start_context:
            adapter._start_context[ordinal] = adapter._read_start_context(expected.job.plan, entries[ordinal])

    adapters = replace(adapter.result_adapters(slot_by_ordinal=slots), prepare_start=prepare)
    return run_tour_request_script(store, request, adapters=adapters,
        read_configuration=lambda:read_configuration(source['rules']), clock=live_clock, emit=emit)
