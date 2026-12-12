"""原单场到期领取导航：已核每日页面→主页→巡演原槽；不领取/选场/开始。"""
from dataclasses import asdict
from datetime import datetime,timezone,timedelta
from hashlib import sha256
import json
from uuid import uuid4
try:
    from .tour_route import verify_tour_request
    from .tour_verified_source import source_path,load_tour_source
    from .tour_live_binding import _SavedFrameNav
    from .tour_live_adapters import FULL,inspect_tour_hub_frame
    from .tour_due_binding import read_due_binding
    from .tour_submit import TourSubmitError
    from .daily_race_vision import identify
    from .daily_home_start import verify_home_start
    from .tour_due_controls import read_navigation_control
    from .tour_date_notice import confirm_tour_date_notice
    from .tour_login_reward import skip_tour_login_reward
    from .tour_announcement import close_tour_announcement
    from .task_click_chain import _write_journal
    from .nav_lib import TapResultUnknown
except ImportError:
    from tour_route import verify_tour_request
    from tour_verified_source import source_path,load_tour_source
    from tour_live_binding import _SavedFrameNav
    from tour_live_adapters import FULL,inspect_tour_hub_frame
    from tour_due_binding import read_due_binding
    from tour_submit import TourSubmitError
    from daily_race_vision import identify
    from daily_home_start import verify_home_start
    from tour_due_controls import read_navigation_control
    from tour_date_notice import confirm_tour_date_notice
    from tour_login_reward import skip_tour_login_reward
    from tour_announcement import close_tour_announcement
    from task_click_chain import _write_journal
    from nav_lib import TapResultUnknown

DAILY_PAGES=("daily_selection","daily_difficulties","daily_events","daily_hub","race_hub")

def navigate_original_tour(store,request,nav,*,guard,clock=None):
    clock=clock or (lambda:datetime.now(timezone.utc))
    original=verify_tour_request(store,request)
    if len(original.venues)!=1:raise TourSubmitError("原领取导航仅支持唯一已开始场次")
    item=original.venues[0]
    if item.state in ("claim_uncertain","completed"):
        return {"status":"result_recovery","device_inputs":0}
    if item.state not in ("running","due_unclaimed") or item.actual_end_at is None:
        raise TourSubmitError("原领取导航不准备或开始场次")
    if clock()<item.actual_end_at:return {"status":"waiting","device_inputs":0}
    sf=source_path(store.path.parent,request);digest=sha256(sf.read_bytes()).hexdigest()
    source=load_tour_source(sf,store,request)
    entry=source["entries"][0];slot=entry["slot"]
    directory=store.path.resolve().parent/"tour-recovery-navigation"/sf.stem
    journal=directory/"navigation.json"
    identity=dict(schema="tour-due-navigation/1",request=asdict(request),slot=slot,
                  actual_end_at=item.actual_end_at.isoformat(),source_sha256=digest)
    def ready():
        if guard() is not True:raise TourSubmitError("原领取导航父门禁拒绝")
        if verify_tour_request(store,request)!=original or sha256(sf.read_bytes()).hexdigest()!=digest:
            raise TourSubmitError("导航期间原请求或来源已变化")
        return True
    ready()
    if journal.exists():
        state=json.loads(journal.read_bytes())
        if (set(state)!={"identity","actions","status","hub_frame"} or state["identity"]!=identity
                or state["status"] not in ("active","completed") or type(state["actions"]) is not list):
            raise TourSubmitError("原领取导航日志身份或结构不符")
        stages=[a.get("stage") for a in state["actions"]]
        if stages not in ([],["to_home"],["to_tour"],["to_home","to_tour"]):
            raise TourSubmitError("原导航动作顺序不符")
        for i,a in enumerate(state["actions"]):
            if (a.get("expected")!=("home" if a["stage"]=="to_home" else "tour_hub")
                    or (i<len(state["actions"])-1 and not a.get("observed_after"))):
                raise TourSubmitError("原导航后继未核实")
    else:
        if directory.exists() and any(directory.iterdir()):
            raise TourSubmitError("原导航证据存在但日志缺失，不重建")
        state=dict(identity=identity,actions=[],status="active",hub_frame=None)
        directory.mkdir(parents=True,exist_ok=True)
        _write_journal(journal,state)
    saved=_SavedFrameNav(nav)
    for _ in range(4):
        ready();observed=clock()
        frame=str(directory/("frame-"+uuid4().hex+".png"))
        if saved.shot(frame) is not True:raise TourSubmitError("原导航截图失败")
        blocks=saved.ocr_saved_frame(frame,FULL,scale=2)
        # 大厅允许固定缩时入口的存在，但不对该控件输入。
        try:
            slots=inspect_tour_hub_frame(frame,ocr_saved_frame=saved.ocr_saved_frame,observed_at=observed)
            hub_error=None
        except TourSubmitError as exc:
            slots,hub_error=None,exc
        if slots is not None:
            if any(not s.confirmed or s.blocked for s in slots):
                raise TourSubmitError("原巡演大厅存在未核实槽位")
            read_due_binding(frame,original,0,slot=slot,observed_at=observed,
                             ocr_saved_frame=saved.ocr_saved_frame)
            page="tour_hub"
        else:
            if skip_tour_login_reward(frame,blocks,nav=saved,state=state,journal=journal,
                    guard=ready,clock=clock,observed=observed):continue
            if saved.spend_guard(blocks)[0]!="ok" or saved.gem_screen(blocks):
                raise TourSubmitError("原导航遇到消费/恢复提示")
            if close_tour_announcement(frame,blocks,nav=saved,state=state,journal=journal,
                    guard=ready,clock=clock,observed=observed):continue
            if verify_home_start(frame,saved.ocr_saved_frame):page="home"
            else:
                page=identify(frame)["sid"]
                if page=="date_changed":
                    confirm_tour_date_notice(frame,nav=saved,state=state,journal=journal,
                        guard=ready,clock=clock,observed=observed)
                    continue
                if page not in DAILY_PAGES:
                    # 走到这里说明大厅判据已失败；原因不能只留在上一行 try 里。
                    raise TourSubmitError(
                        f"当前页面不在原领取已核导航路径（大厅判据：{hub_error}）") from hub_error
        last=state["actions"][-1] if state["actions"] else None
        if last and not last.get("observed_after"):
            if page!=last["expected"]:raise TourSubmitError("原导航输入后继未核实，禁止重放")
            last["observed_after"]=frame
            _write_journal(journal,state)
        if page=="tour_hub":
            state.update(status="completed",hub_frame=frame);_write_journal(journal,state)
            return dict(status="hub_verified",evidence=frame,slot=slot,venue_id=item.venue_id,
                        navigation_intents=len(state["actions"]))
        if state["status"]=="completed":raise TourSubmitError("已完成原导航离开大厅，不重新导航")
        stage="to_tour" if page=="home" else "to_home"
        if any(a["stage"]==stage for a in state["actions"]):
            raise TourSubmitError("原导航动作已经记录，不重发")
        box=read_navigation_control(frame,stage)
        expected="home" if stage=="to_home" else "tour_hub"
        ready()
        if not observed<=clock()<observed+timedelta(seconds=20):
            raise TourSubmitError("原导航帧已过期")
        state["actions"].append(dict(stage=stage,expected=expected,frame=frame,target=box))
        _write_journal(journal,state)
        ready()
        if not observed<=clock()<observed+timedelta(seconds=20):
            raise TourSubmitError("原导航落盘后帧已过期")
        try:
            saved.tap_box(box,"巡演原任务导航："+stage,wait=3)
        except TapResultUnknown as exc:
            # tap_box 恒返回 None，回执不明只以异常表达；意图已落盘，保留不重发。
            raise TourSubmitError("原导航输入响应未知，不重放") from exc
    raise TourSubmitError("原领取导航阶段预算耗尽")
