"""原巡演返回主页途中单次日切确认；不改变日常授权或原导航意图。"""
from datetime import timedelta
import json
try:
    from .daily_date_notice import read_date_notice
    from .task_click_chain import _write_journal
    from .tour_submit import TourSubmitError
    from .nav_lib import TapResultUnknown
except ImportError:
    from daily_date_notice import read_date_notice
    from task_click_chain import _write_journal
    from tour_submit import TourSubmitError
    from nav_lib import TapResultUnknown

def confirm_tour_date_notice(frame,*,nav,state,journal,guard,clock,observed):
    actions=state["actions"]
    if (state["status"]!="active" or len(actions)!=1 or actions[0].get("stage")!="to_home"
            or actions[0].get("expected")!="home" or actions[0].get("observed_after")):
        raise TourSubmitError("日切确认仅限原返回主页未决动作")
    path=journal.with_name("date-notice.json")
    identity=dict(navigation=state["identity"],origin_action=actions[0])
    if path.exists():
        old=json.loads(path.read_bytes())
        if old.get("identity")!=identity:raise TourSubmitError("日切确认身份不符")
        raise TourSubmitError("日切确认已记录，禁止重放")
    def ready():
        if guard() is not True:raise TourSubmitError("日切确认门禁拒绝")
        if not observed<=clock()<observed+timedelta(seconds=20):
            raise TourSubmitError("日切确认新帧过期")
    ready()
    target=read_date_notice(frame,ocr_saved_frame=nav.ocr_saved_frame)
    ready()
    _write_journal(path,dict(identity=identity,frame=frame,target=target,status="intent"))
    ready()
    try:
        nav.tap_box(target,"巡演原任务导航：date_notice",wait=3)
    except TapResultUnknown as exc:
        # tap_box 恒返回 None，回执不明只以异常表达；意图已落盘，保留不重发。
        raise TourSubmitError("日切确认响应未知，保留意图不重发") from exc
