"""原巡演日切确认后的已获得奖励动画，单次跳过。"""
import json
from datetime import timedelta
try:
    from .nav_lib import TapResultUnknown, login_reward_skip_from_frame
    from .tour_daily_login_control import read_daily_login_control,ANCHOR
    from .tour_coin_receipt import verify_coin_predecessor,read_coin_receipt
    from .task_click_chain import _write_journal
    from .tour_submit import TourSubmitError
except ImportError:
    from nav_lib import login_reward_skip_from_frame, TapResultUnknown
    from tour_daily_login_control import read_daily_login_control,ANCHOR
    from tour_coin_receipt import verify_coin_predecessor,read_coin_receipt
    from task_click_chain import _write_journal
    from tour_submit import TourSubmitError

def skip_tour_login_reward(frame,blocks,*,nav,state,journal,guard,clock,observed):
    labels={b.get("text","").replace(" ","") for b in blocks if b.get("score",0)>=.9}
    daily=ANCHOR in labels
    if not daily and "已獲得以上內容" not in labels:return False
    actions=state["actions"]
    if (state["status"]!="active" or len(actions)!=1 or actions[0].get("stage")!="to_home"
            or actions[0].get("expected")!="home" or actions[0].get("observed_after")):
        raise TourSubmitError("登录奖励仅限原返回主页未决动作")
    identity=dict(navigation=state["identity"],origin_action=actions[0])
    prior=journal.with_name("date-notice.json")
    if not prior.exists() or json.loads(prior.read_bytes()).get("identity")!=identity:
        raise TourSubmitError("登录奖励缺少原日切确认意图")
    text="".join(b.get("text","") for b in blocks)
    if any(w in text for w in ("消耗","花費","是否使用","不足","回復","回复","購買","购买","取消")):
        raise TourSubmitError("登录奖励存在消费提示")
    if daily:
        receipt=journal.with_name("login-reward.json")
        if not receipt.exists() or json.loads(receipt.read_bytes()).get("identity")!=identity:
            raise TourSubmitError("每日登录奖励缺少原已获得动画意图")
    coin=not daily and "金幣" in labels
    predecessor=verify_coin_predecessor(journal,identity) if coin else None
    path=journal.with_name("coin-login-reward.json" if coin else ("daily-login-reward.json" if daily else "login-reward.json"))
    if path.exists():raise TourSubmitError("登录奖励跳过已记录，禁止重放")
    def ready():
        if guard() is not True:raise TourSubmitError("登录奖励门禁拒绝")
        if not observed<=clock()<observed+timedelta(seconds=20):
            raise TourSubmitError("登录奖励新帧过期")
    ready()
    if coin:
        point=read_coin_receipt(frame,nav.ocr_saved_frame)
    elif daily:
        point=read_daily_login_control(frame,nav.ocr_saved_frame)
    else:
        proof=nav.ocr_saved_frame(frame,(240,650,240,110),scale=3)
        if not any(b.get("text","").replace(" ","")=="已獲得以上內容" and b.get("score",0)>=.9 for b in proof):
            raise TourSubmitError("登录奖励同帧文字不足")
        point=login_reward_skip_from_frame(frame,proof)
    if point is None:raise TourSubmitError("登录奖励跳过图标未核实")
    target=dict(text="已获得奖励动画跳过",box=[point[0]-1,point[1]-1,2,2],evidence_kind="same_frame_reward_skip")
    ready()
    _write_journal(path,dict(identity=identity,frame=frame,target=target,status="intent",predecessor=predecessor))
    ready()
    try:
        nav.tap_box(target,"巡演原任务导航："+("coin_login_reward" if coin else ("daily_login_reward" if daily else "login_reward")),wait=3)
    except TapResultUnknown as exc:
        # tap_box 恒返回 None，回执不明只以异常表达；意图已落盘，保留不重发。
        raise TourSubmitError("登录奖励响应未知，不重发") from exc
    return True
