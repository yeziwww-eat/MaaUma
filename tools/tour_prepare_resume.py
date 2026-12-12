from dataclasses import asdict
import json
from pathlib import Path

if __package__:
    from .tour_catalog_ocr import exact,read_hub_slots
    from .tour_choice_plan import choice_batch
    from .tour_hub_ocr import read_hub_body
    from .tour_position_selection import read_position_selection
    from .tour_prepare import _PrepareNav,_position_taps
    from .tour_route import verify_tour_request
    from .tour_setup_ocr import read_confirmation_listing,read_option
    from .tour_submit import TourSubmitError
    from .tour_verified_source import _rules,_venues,load_tour_source,save_tour_source,source_path
else:
    from tour_catalog_ocr import exact,read_hub_slots
    from tour_choice_plan import choice_batch
    from tour_hub_ocr import read_hub_body
    from tour_position_selection import read_position_selection
    from tour_prepare import _PrepareNav,_position_taps
    from tour_route import verify_tour_request
    from tour_setup_ocr import read_confirmation_listing,read_option
    from tour_submit import TourSubmitError
    from tour_verified_source import _rules,_venues,load_tour_source,save_tour_source,source_path

_HISTORY=('origin','open_empty','open_venue','open_option','open_roster','reset')
_CONTINUE=(275,1035,180,90)


def _absent(path):
    if path.exists():raise TourSubmitError(f'原段已有派发日志，不重放：{path}')


def _history(marker,receipts):
    if tuple(r['segment'] for r in receipts)!=_HISTORY:
        raise TourSubmitError('仅续大厅起点且原重置已完成的未派发选五人段')
    frames={};previous=None
    for name,receipt in zip(_HISTORY,receipts):
        chain=marker/(name+'.json')
        if Path(receipt['chain'])!=chain or receipt['from_frame']!=previous:
            raise TourSubmitError(f'原{name}日志或帧连续性不符')
        saved=json.loads(chain.read_text(encoding='utf8'))
        if (saved['status'],saved['task_id'])!=('completed','tour-prepare-'+name):
            raise TourSubmitError(f'原{name}段尚未完成')
        previous=receipt['to_frame'];p=Path(previous)
        if not p.is_absolute() or not p.is_file():raise TourSubmitError(f'原{name}历史帧缺失：{previous!r}')
        frames[name]=previous
    return frames


def resume_tour_selection(store,request,ordinal,nav,directory,*,source_file,source,guard,restart_home):
    from task_click_chain import _write_journal,run_click_chain
    from task_input_gate import wait_ready
    progress=verify_tour_request(store,request);source_file=Path(source_file).resolve()
    if source_file.exists():
        source=load_tour_source(source_file,store,request)
        if ordinal in source['entries']:return source
    elif source['request']!=request or source['entries']:
        raise TourSubmitError('未落盘来源与原请求不符或含未保存条目')
    item=progress.venues[ordinal];plan=progress.job.plan;batch=choice_batch(plan)
    if item.state!='planned' or item.intent_at is not None or any(v.state in ('start_intent','claim_uncertain') for v in progress.venues):
        raise TourSubmitError('仅续原无意图planned，不碰任何未决动作')
    if plan.character_mode!='lowest_affinity' or plan.people_per_venue!=5 or batch is None:
        raise TourSubmitError('仅续亲密度升序五操作槽的未派发段')
    entries,rules,venues=source['entries'],source['rules'],source['venues']
    _rules(asdict(rules),plan);_venues([asdict(v) for v in venues],rules,plan)
    marker=source_file.parent/f'{source_path(".",request).stem}.prepare-{ordinal}'
    journal=marker/'prepare.json';selection=marker/'select_five.json';continuation=marker/'continue_to_confirmation.json'
    for path in (selection,marker/'locate_continue.json',continuation):_absent(path)
    state=json.loads(journal.read_text(encoding='utf8'))
    if state['request']!=asdict(request) or state['ordinal']!=ordinal or (state['status'],state['segment'])!=('pending','select_five'):
        raise TourSubmitError('原准备记录不是当前请求的pending/select_five')
    frames=_history(marker,state['receipts']);hub_frame,slot=state['hub_frame'],state['slot']
    if hub_frame!=frames['origin']:raise TourSubmitError('原大厅帧与回执不符')
    before,option_frame=frames['reset'],frames['open_option']

    def checked_guard():
        if guard() is False:raise TourSubmitError('原准备guard拒绝')
        if verify_tour_request(store,request)!=progress:raise TourSubmitError('续段期间原请求变化')
        return True

    checked_guard();directory=Path(directory).resolve()/marker.name;directory.mkdir(parents=True,exist_ok=True)
    reserved={e['slot'] for e in entries.values()};proxy=_PrepareNav(nav,directory,wait_ready,checked_guard,reserved);read=proxy.ocr_saved_frame
    old_slots=read_hub_slots(proxy._read(hub_frame,(5,5,125,50),3),read_hub_body(hub_frame,ocr_saved_frame=proxy._read))
    if slot in reserved or not any(s.slot==slot and s.label=='empty' for s in old_slots):
        raise TourSubmitError('原槽不为空或已绑定其他原场次')
    option=read_option(option_frame,ocr_saved_frame=read)
    if (option.venue_id,option.duration_seconds)!=(item.venue_id,plan.duration_seconds):raise TourSubmitError('原选项与原计划不符')
    taps=_position_taps(before,read);current_before=proxy.fresh()
    if _position_taps(current_before,read)!=taps:raise TourSubmitError('当前0/5顶部升序可选位置与原帧不符')

    def restart():
        state['status']='error';_write_journal(journal,state);restart_home()

    def run(segment,path,segment_taps,checkpoint_id,check):
        _absent(path);from_frame=proxy.frame;state['segment']=segment;_write_journal(journal,state)
        result=run_click_chain(proxy,task_id='tour-prepare-'+segment,start_check=lambda:True,
            segments=((segment,segment_taps,checkpoint_id),),checkpoint=lambda _:check(),recover=lambda *_:None,
            restart_home=restart,journal=path,guard=checked_guard,wait_ready=wait_ready)
        if result['status']!='completed':raise TourSubmitError(f'原段{segment}三次检查失败')
        state['receipts'].append(dict(segment=segment,from_frame=from_frame,to_frame=proxy.frame,chain=str(path)));_write_journal(journal,state)

    arguments={'batch_'+'key':batch,'ocr_saved_frame':read}
    def selected_positions():
        frame=proxy.fresh()
        try:read_position_selection(before,frame,**arguments)
        except ValueError:return False
        return True
    run('select_five',selection,taps,'selected',selected_positions);selected=proxy.frame
    hits=exact(read(selected,_CONTINUE,scale=3),'繼續')
    if len(hits)!=1:raise TourSubmitError('当前5/5繼續按钮不唯一')
    x,y,w,h=hits[0]['box'];left,top,width,height=_CONTINUE
    if not(left<=x<x+w<=left+width and top<=y<y+h<=top+height):raise TourSubmitError('繼續框越界')
    proxy.tap_box(hits[0],'查看确认不开始',wait=3)
    def at_confirmation():
        frame=proxy.fresh()
        try:listing=read_confirmation_listing(frame,ocr_saved_frame=read)
        except ValueError:return False
        return (listing.venue_id,listing.title)==(option.venue_id,option.title)
    run('continue_to_confirmation',continuation,(proxy.target,),'confirmation',at_confirmation)
    state.update(confirmation_frame=proxy.frame,status='verified');_write_journal(journal,state);checked_guard()
    retained=[{k:v for k,v in e.items() if k not in ('frame_evidence','selection_journal_sha256')} for e in entries.values()]
    retained.append(dict(ordinal=ordinal,venue_id=item.venue_id,slot=slot,option_frame=option_frame,hub_frame=hub_frame,
        before_frame=before,selected_frame=selected,selection_kind=plan.character_mode,selection_journal=str(selection)))
    save_tour_source(source_file,store,request,rules=rules,venues=venues,entries=retained)
    source=load_tour_source(source_file,store,request);state.update(status='completed',source_file=str(source_file));_write_journal(journal,state)
    return source
