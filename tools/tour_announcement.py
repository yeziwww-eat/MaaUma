"""原巡演跨日链公告列表单次关闭。"""
import json
from datetime import timedelta
try:
    from .story_catalog_ocr import line_text
    from .task_click_chain import _write_journal
    from .tour_submit import TourSubmitError
    from .nav_lib import TapResultUnknown
except ImportError:
    from story_catalog_ocr import line_text
    from task_click_chain import _write_journal
    from tour_submit import TourSubmitError
    from nav_lib import TapResultUnknown
REGIONS={"title":((300,30,120,65),"公告"),"update":((50,100,180,60),"更新公告"),
         "event":((270,100,180,60),"活動公告"),"error":((480,100,200,60),"遊戲異常公告"),
         "close":((290,1130,140,75),"關閉")}
def read_announcement(frame,ocr):
    target=None
    for key,(roi,label) in REGIONS.items():
        blocks=ocr(frame,roi,scale=3)
        if line_text(blocks,roi)!=label:raise TourSubmitError("公告列表身份或关闭按钮不符")
        if key=="close":
            if len(blocks)!=1:raise TourSubmitError("公告关闭不唯一")
            target=blocks[0]
    return target
def close_tour_announcement(frame,blocks,*,nav,state,journal,guard,clock,observed):
    if not any(b.get("text","").replace(" ","")=="公告" and b.get("score",0)>=.9 for b in blocks):
        return False
    actions=state["actions"]
    if (state["status"]!="active" or len(actions)!=1 or actions[0].get("stage")!="to_home"
            or actions[0].get("expected")!="home" or actions[0].get("observed_after")):
        raise TourSubmitError("公告关闭仅限原返回主页未决动作")
    identity=dict(navigation=state["identity"],origin_action=actions[0])
    prior=journal.with_name("coin-login-reward.json")
    if not prior.exists() or json.loads(prior.read_bytes()).get("identity")!=identity:
        raise TourSubmitError("公告缺少原奖励后继身份")
    path=journal.with_name("announcement.json")
    if path.exists():raise TourSubmitError("公告关闭已记录，禁止重放")
    def ready():
        if guard() is not True:raise TourSubmitError("公告门禁拒绝")
        if not observed<=clock()<observed+timedelta(seconds=20):raise TourSubmitError("公告新帧过期")
    ready()
    target=read_announcement(frame,nav.ocr_saved_frame)
    ready()
    _write_journal(path,dict(identity=identity,frame=frame,target=target,status="intent"))
    ready()
    try:
        nav.tap_box(target,"巡演原任务导航：announcement",wait=3)
    except TapResultUnknown as exc:
        # tap_box 恒返回 None，回执不明只以异常表达；意图已落盘，保留不重发。
        raise TourSubmitError("公告关闭响应未知，不重发") from exc
    return True
