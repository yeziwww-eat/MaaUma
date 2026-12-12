"""本次跨日链第二笔金币奖励；绑定第一笔奖励与独立后继证据。"""
from pathlib import Path
from hashlib import sha256
import json
try:
    from .nav_lib import login_reward_skip_from_frame
    from .tour_daily_login_control import ROOT,REFERENCE,DIGEST
    from .tour_submit import TourSubmitError
except ImportError:
    from nav_lib import login_reward_skip_from_frame
    from tour_daily_login_control import ROOT,REFERENCE,DIGEST
    from tour_submit import TourSubmitError
FIRST_SHA="94b2c328907bf45a6b6545f33418120c499365ca6eae1ba2feaef4951b23eec9"
def verify_coin_predecessor(journal,identity):
    prior=journal.with_name("login-reward.json")
    if not prior.exists():raise TourSubmitError("金币奖励缺少第一笔原意图")
    data=json.loads(prior.read_bytes())
    if data.get("identity")!=identity:raise TourSubmitError("金币奖励原请求不符")
    frame=Path(data["frame"]);transition=ROOT/REFERENCE
    if (frame.resolve().parent!=journal.resolve().parent or transition.resolve().parent!=journal.resolve().parent
            or sha256(frame.read_bytes()).hexdigest()!=FIRST_SHA
            or sha256(transition.read_bytes()).hexdigest()!=DIGEST):
        raise TourSubmitError("金币奖励前后证据不符")
    return dict(prior_sha256=sha256(prior.read_bytes()).hexdigest(),first_frame_sha256=FIRST_SHA,
                transition_frame=str(transition),transition_sha256=DIGEST,reward="coin",quantity=1000)
def read_coin_receipt(frame,ocr):
    proof=ocr(frame,(245,845,240,95),scale=3)
    labels={b.get("text","").replace(" ","") for b in proof if b.get("score",0)>=.9}
    if labels!={"金幣","已獲得以上內容"}:return None
    amount=ocr(frame,(285,755,150,60),scale=3)
    valid=[b for b in amount if b.get("score",0)>=.9]
    if len(valid)!=1 or valid[0].get("text","").replace(" ","").lower()!="x1000":return None
    return login_reward_skip_from_frame(frame,proof)
