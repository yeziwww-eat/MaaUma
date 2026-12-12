from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

if __package__:
    from .tour_catalog_navigate import TourCatalogNavigation
    from .tour_catalog_ocr import exact
    from .tour_choice_plan import choice_batch
    from .tour_hub_ocr import BODY, read_hub_body
    from .tour_position_selection import _COLUMNS, _ROWS, _read_frame, read_position_selection
    from .tour_random_selection import random_button, read_random_selection
    from .tour_route import verify_tour_request
    from .tour_setup_navigate import TourSetupNavigation
    from .tour_setup_ocr import PREPARABLE_VENUES, read_roster
    from .tour_submit import TourSubmitError
    from .tour_verified_source import load_tour_source, save_tour_source, source_path
else:
    from tour_catalog_navigate import TourCatalogNavigation
    from tour_catalog_ocr import exact
    from tour_choice_plan import choice_batch
    from tour_hub_ocr import BODY, read_hub_body
    from tour_position_selection import _COLUMNS, _ROWS, _read_frame, read_position_selection
    from tour_random_selection import random_button, read_random_selection
    from tour_route import verify_tour_request
    from tour_setup_navigate import TourSetupNavigation
    from tour_setup_ocr import PREPARABLE_VENUES, read_roster
    from tour_submit import TourSubmitError
    from tour_verified_source import load_tour_source, save_tour_source, source_path

_FULL=(0,0,720,1280)
_HEADER=(5,5,125,50)
_RESET=(165,965,100,50)


class _PrepareNav:
    def __init__(self, nav, directory, wait_ready, guard, reserved):
        self.nav,self.directory,self.wait_ready,self.guard=nav,directory,wait_ready,guard
        self.reserved=reserved
        self.cache={}
        self.frame=self.target=None
        self.catalog=False
        self.heading=None

    def _read(self, frame, roi, scale=1):
        key=str(frame),tuple(roi),scale
        if key not in self.cache:
            self.cache[key]=self.nav.ocr_saved_frame(key[0],key[1],scale=scale)
        return self.cache[key]

    def ocr_saved_frame(self, frame, roi, scale=1):
        if tuple(roi)==BODY and scale==3:
            return read_hub_body(frame,ocr_saved_frame=self._read)
        return self._read(frame,roi,scale)

    def shot(self, frame):
        self.guard();self.wait_ready()
        if self.nav.shot(frame) is not True:raise TourSubmitError('巡演准备截图失败')
        blocks=self._read(frame,_FULL,2)
        if not blocks or self.nav.spend_guard(blocks)[0]!='ok' or self.nav.gem_screen(blocks):
            raise TourSubmitError('巡演准备新帧未通过消费闸')
        self.frame=frame
        if self.catalog:
            header=self._read(frame,_HEADER,3)
            if exact(header,'選擇賽場') or (self.heading and not exact(header,self.heading)):
                raise ValueError('未到预期目录页面')
        return True

    def fresh(self):
        self.shot(str(self.directory/(uuid4().hex+'.png')))
        return self.frame

    def tap_box(self, block, why, *, wait):
        x,y,w,h=block['box']
        if not (0<=x<x+w<=720 and 0<=y<y+h<=1280):raise TourSubmitError('导航框越界')
        self.target=(x+w/2,y+h/2,wait)

    def tap(self,x,y,*,wait):
        return self.nav.tap(x,y,wait=wait)


def _position_taps(frame,read):
    image=_read_frame(frame,0,ocr_saved_frame=read)
    taps=[]
    for top in _ROWS:
        for left in _COLUMNS:
            ribbon=image.crop((left+10,top+1,left+45,top+9))
            orange=sum(pixel==(255,80,49) for pixel in ribbon.getdata())
            if orange==0:taps.append((left+58,top+65,.7))
            elif orange<20:raise TourSubmitError('初帧重复标记不明确')
    if len(taps)<5:raise TourSubmitError('初帧可选位置不足五个')
    return tuple(taps[:5])


def prepare_tour_source(store,request,ordinal,nav,directory,*,source_file,source,guard,restart_home,
                        catalog_resume=None):
    from task_click_chain import _write_journal,run_click_chain
    from task_input_gate import wait_ready
    progress=verify_tour_request(store,request)
    source_file=Path(source_file).resolve()
    if source_file.exists():source=load_tour_source(source_file,store,request)
    entries=source['entries'];rules=source['rules'];venues=source['venues']
    if ordinal in entries:return source
    if progress.venues[ordinal].state!='planned':raise TourSubmitError('仅准备原planned场次')
    if any(i.state not in ('planned','completed') and i.ordinal not in entries for i in progress.venues):
        raise TourSubmitError('原未决场次缺少槽位来源')
    plan=progress.job.plan;venue=plan.venue_ids[ordinal];batch=choice_batch(plan)
    if venue not in PREPARABLE_VENUES or batch is None or plan.people_per_venue!=5:
        raise TourSubmitError('仅准备已取证的场地和原计划五个操作槽')
    setup = (TourSetupNavigation(None, directory, venue) if catalog_resume is None else
             catalog_resume.setup(None, directory, request, progress, ordinal))

    def checked_guard():
        if guard() is False:raise TourSubmitError('准备guard拒绝')
        if verify_tour_request(store,request)!=progress:raise TourSubmitError('准备期间原请求改变')
        return True

    checked_guard()
    source_file.parent.mkdir(parents=True,exist_ok=True)
    prefix=source_path('.',request).stem
    resumed = None
    marker = source_file.parent / f'{prefix}.prepare-{ordinal}'
    for item in progress.venues:
        existing = source_file.parent / f'{prefix}.prepare-{item.ordinal}'
        if item.ordinal not in entries and existing.exists():
            if item.ordinal != ordinal:
                raise TourSubmitError(f'其他原场次{item.ordinal}已有准备意图，不重放')
            if catalog_resume is not None:
                resumed = catalog_resume.pending_open(marker, request, progress, ordinal, source)
                if resumed is not None:
                    continue
            if __package__:
                from .tour_prepare_resume import resume_tour_selection
            else:
                from tour_prepare_resume import resume_tour_selection
            return resume_tour_selection(store,request,ordinal,nav,directory,
                source_file=source_file,source=source,guard=guard,restart_home=restart_home)
    if resumed is None:
        marker.mkdir()
    directory=Path(directory).resolve()/marker.name;directory.mkdir(parents=True,exist_ok=True)
    proxy=_PrepareNav(nav,directory,wait_ready,checked_guard,{e['slot'] for e in entries.values()})
    read=proxy.ocr_saved_frame;catalog=TourCatalogNavigation(proxy,directory,reserved=proxy.reserved)
    setup.nav=proxy;setup.directory=directory
    journal=marker/'prepare.json';state=dict(request=asdict(request),ordinal=ordinal,status='pending',receipts=[])
    context={}
    if resumed is None:
        _write_journal(journal,state)
    else:
        state = resumed
        context.update(hub_frame=state['hub_frame'], slot=state['slot'])

    def restart():
        state['status']='error';_write_journal(journal,state);restart_home()

    def run(name,taps,checkpoint_id,check,*,task_id=None,start=lambda:True):
        chain=marker/f'{name}.json';from_frame=proxy.frame
        state['segment']=name;_write_journal(journal,state)
        result=run_click_chain(proxy,task_id=task_id or 'tour-prepare-'+name,start_check=start,
            segments=((name,taps,checkpoint_id),) if taps else (),checkpoint=lambda _:check(),
            recover=lambda *_:None,restart_home=restart,journal=chain,guard=checked_guard,wait_ready=wait_ready)
        if result['status']!='completed':raise TourSubmitError(f'准备段{name}检查三次失败，原任务终止')
        state['receipts'].append(dict(segment=name,from_frame=from_frame,to_frame=proxy.frame,chain=str(chain)))
        _write_journal(journal,state);return chain

    def observe(route,phases,*,heading=None):
        proxy.target=None;proxy.catalog=route is catalog;proxy.heading=heading
        try:phase=route.advance_once()
        except TourSubmitError:raise
        except ValueError:return False
        finally:proxy.catalog=False
        if phase not in phases:return False
        if route is catalog and phase=='venues':
            context.update(hub_frame=proxy.frame,slot=catalog.slot)
            state.update(hub_frame=proxy.frame,slot=catalog.slot);_write_journal(journal,state)
            if catalog_resume is not None:
                setup.slot = catalog.slot
        if route is setup and phase=='roster' and setup.option.duration_seconds!=plan.duration_seconds:
            raise TourSubmitError('原选项实际时长与计划不符')
        context['phase']=phase;return True

    def navigation(name,checkpoint_id,route,phase,**kwargs):
        run(name,(proxy.target,),checkpoint_id,lambda:observe(route,(phase,),**kwargs))

    if resumed is None:
        run('origin',(),'origin',lambda:False,start=lambda:observe(catalog,('hub','venues')))
        if context['phase']=='hub':navigation('open_hub','hub',catalog,'venues',heading='全國巡演')
        navigation('open_empty','venues',setup,'detail')
    else:
        # The original click is already acknowledged. Only the current successor may advance.
        catalog_resume.check_successor(proxy, setup, request, progress, ordinal, state)
        if not observe(setup, ('detail',)):
            raise TourSubmitError('原空槽目录后继尚未核实')
        checked_guard()
        catalog_resume.record_successor(marker, setup, request, progress, ordinal, state)
    navigation('open_venue','detail',setup,'option')
    navigation('open_option','option',setup,'roster')
    navigation('open_roster','roster',setup,'roster_ready')
    before=setup.roster_frame;count=setup.roster.selected_count,setup.roster.displayed_capacity
    if count not in ((0,5),(5,5)):raise TourSubmitError(f'人员页为{count}，要求0/5或5/5')

    def roster_at(frame,count):
        try:roster=read_roster(frame,ocr_saved_frame=read)
        except ValueError:return False
        return (roster.selected_count,roster.displayed_capacity)==(count,5)

    if count==(5,5):
        buttons=exact(read(before,_RESET,scale=4),'重置')
        if len(buttons)!=1:raise TourSubmitError('重置按钮不唯一')
        x,y,w,h=buttons[0]['box'];left,top,width,height=_RESET
        if not(left<=x<x+w<=left+width and top<=y<y+h<=top+height):raise TourSubmitError('重置框越界')
        run('reset',((x+w/2,y+h/2,3),),'empty',lambda:roster_at(proxy.fresh(),0),start=lambda:roster_at(before,5))
        before=proxy.frame
    arguments={'batch_'+'key':batch,'ocr_saved_frame':read}
    if plan.character_mode=='game_random':
        x,y,w,h=random_button(before,ocr_saved_frame=read)['box']
        selection=run('game_random',((x+w/2,y+h/2,3),),'selected',lambda:roster_at(proxy.fresh(),5),task_id='tour-game-random',start=lambda:roster_at(before,0))
        selected=proxy.frame
        read_random_selection(before,selected,chain_journal=selection,**arguments)
    elif plan.character_mode=='lowest_affinity':
        taps=_position_taps(before,read)
        def selected_positions():
            frame=proxy.fresh()
            try:read_position_selection(before,frame,**arguments)
            except ValueError:return False
            return True
        selection=run('select_five',taps,'selected',selected_positions,start=lambda:roster_at(before,0))
        selected=proxy.frame
    else:raise TourSubmitError(f'未知选人方式{plan.character_mode!r}')
    setup.stop_at='confirmation';setup.observation=None
    run('locate_continue',(),'continue',lambda:False,start=lambda:observe(setup,('confirmation',)))
    navigation('continue_to_confirmation','confirmation',setup,'confirmation_ready')
    state.update(confirmation_frame=proxy.frame,status='verified');_write_journal(journal,state);checked_guard()
    retained=[{k:v for k,v in e.items() if k not in ('frame_evidence','selection_journal_sha256')} for e in entries.values()]
    retained.append(dict(ordinal=ordinal,venue_id=venue,slot=context['slot'],option_frame=setup.option_frame,
        hub_frame=context['hub_frame'],before_frame=before,selected_frame=selected,
        selection_kind=plan.character_mode,selection_journal=str(selection)))
    save_tour_source(source_file,store,request,rules=rules,venues=venues,entries=retained)
    state.update(status='completed',source_file=str(source_file));_write_journal(journal,state)
    return load_tour_source(source_file,store,request)
