"""仅live401原D6灰绿语义纠正；追加独立记录，原7输入与pending永不改写。无CLI。"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import time
from uuid import uuid4

from daily_race_plan import NeedsReview, game_day
from daily_difficulty_catalog import load_catalog, validate_catalog
from daily_device_source import require_catalog_source
from daily_race_vision import identify
from race_character_filter import read_filter_options, read_race_requirements, verify_first_candidate
from task_click_chain import _write_journal

ROOT=Path(__file__).resolve().parents[1]
SOURCE=ROOT/"_research/feature-evidence/live401/d6-filter"
OUTPUT=SOURCE/"correction-gray-green-1"
IDENTITY="research:d6:d6-extreme-20261207-0116"
PINS={
 "run/probe.json":"a639cd20180fe51c0691cdc99e307ee6fc5dc0a7b5104263b973a6ad28bd69d8",
 "run/runner-filter/filter.json":"dc6d39c2457f2fe4e1a74bc139b66a12cba2fb3463c7259705d101ad722bbfb5",
 "engine.json":"5db08dfd2a13219cbb66903f6fc8f9db9156946bd6fcb316b31161f997ee81bb",
 "inputs.json":"4de7cd887373ec9790892c6f5f1ec24f6ae6ea497ea2ae9df154f02f42cd7470",
 "run/runner-filter/race-dd4e304c47eb4ea98b2ce3c5021ba9d7.png":"7e467e9aefcd45d0812bfa1d9fc1b6af52f6cfe74b4ca3c35ce2ab3dbdc5e2e8",
 "run/runner-filter/race-dd4e304c47eb4ea98b2ce3c5021ba9d7.json":"09279d2c8efb1d465f27b9ad46b1c06232c4e62d6f03f08e0646c54a9fab8e8f",
 "run/runner-filter/options-374c3b8cf23c4efbadd9a5ce8fe4f538.png":"3c0f10579b4e9edfe4854f8c556fcfa80a3b7d3bdcc4be09947d81f1536ad5ec",
 "run/runner-filter/options-b7af6c65769f41708e269f22dc619ad0.png":"c704d866cefabf27331de1f78acc6222791c71916ee624f2f8603cdde9d15095",
}
LABELS=("草地","沙地","短距離","一哩","中距離","長距離")
POINTS=((295,276),(71,276),(295,416),(518,1180))
SELECTED=({"沙地"},set(),{"草地"},{"草地","一哩"})

def read_failure():
    """固定实测失败证据；目录或SHA不匹配不能借此创建另一纠正请求。"""
    loaded={}
    for name,digest in PINS.items():
        raw=(SOURCE/name).read_bytes()
        if sha256(raw).hexdigest()!=digest:raise NeedsReview("D6原失败证据SHA变化")
        if name.endswith(".json"):loaded[name]=json.loads(raw)
    probe=loaded["run/probe.json"];old=loaded["run/runner-filter/filter.json"]
    engine=loaded["engine.json"];inputs=loaded["inputs.json"]
    if (probe["binding"]["identity"]!=IDENTITY or old["request_identity"]!=IDENTITY
            or old["phase"]!="toggle_intent" or old["pending"]!={"label":"沙地","checked":False}
            or len(probe["dispatches"])!=7 or len(inputs)!=7 or engine["input_attempts"]!=7
            or engine["rc"]!=1 or len(probe["actions"])!=4 or len(probe["protected"])!=9):
        raise NeedsReview("D6原失败身份/意图/7输入不符")
    for a,b in zip(probe["dispatches"],inputs):
        if any(a[k]!=b[k] for k in ("key","point","wait","outcome")):
            raise NeedsReview("D6父输入与原意图记录不一致")
    race=loaded["run/runner-filter/race-dd4e304c47eb4ea98b2ce3c5021ba9d7.json"]
    if read_race_requirements(race)!=old["requirements"]:
        raise NeedsReview("D6原赛事帧与requirements不符")
    return probe,old

def validate_state(state,binding):
    """恢复只认本纠正入口已持久化的动作前缀；未知状态不收养。"""
    if (not isinstance(state,dict) or state.get("schema")!="daily-filter-correction/1"
            or state.get("binding")!=binding or state.get("can_submit") is not False
            or state.get("phase") not in ("ready","pending","verify_final","completed")
            or type(state.get("step")) is not int or not 0<=state["step"]<=4
            or type(state.get("checks")) is not int or not 0<=state["checks"]<=3
            or type(state.get("waits")) is not int
            or not max(0,state["checks"]-1)<=state["waits"]<=min(state["checks"],2)
            or type(state.get("wait_pending")) is not bool
            or state["wait_pending"] and not (0<state["checks"]<3 and state["waits"]<state["checks"])
            or not isinstance(state.get("actions"),list)):
        raise NeedsReview("D6纠正原状态不可核实")
    count=len(state["actions"]);step=state["step"];phase=state["phase"]
    expected=step+1 if phase=="pending" else step
    if (count!=expected or count>4 or 7+count>13
            or phase in ("ready","pending") and step>=4
            or phase in ("verify_final","completed") and step!=4):
        raise NeedsReview("D6纠正动作预算/阶段不符")
    for i,action in enumerate(state["actions"]):
        if (action.get("key")!="correction:"+str(i+1) or action.get("point")!=list(POINTS[i])
                or action.get("wait")!=1 or action.get("outcome") not in ("unknown","returned","unconfirmed")):
            raise NeedsReview("D6纠正动作前缀不符")

def run_correction(nav,*,guard,wait_ready,read_current_device_source,read_protected,
                   clock=None,pause=time.sleep):
    """仅获Lead具体单元授权的唯一父runner调用；本函数不获取租约/启动监控/恢复A。
    筛选弹窗内赛事不可读：使用原SHA绑定赛事链，应用后两张新帧严格复核。
    """
    if not all(callable(f) for f in (guard,wait_ready,read_current_device_source,read_protected,pause)):
        raise NeedsReview("D6纠正缺父保护")
    clock=clock or (lambda:datetime.now(timezone.utc))
    probe,old=read_failure()
    catalog=load_catalog("moonlight")
    if sha256(json.dumps(catalog,sort_keys=True,ensure_ascii=False).encode()).hexdigest()!=probe["binding"]["catalog_sha256"]:
        raise NeedsReview("D6纠正目录与原研究不符")
    binding=dict(request_identity=IDENTITY,corrects=dict(PINS),original_inputs=7,
        requirements=old["requirements"],original_binding=probe["binding"],protected=probe["protected"])
    def ready():
        result=guard()
        if result is not None and result is not True:raise NeedsReview("D6纠正父门禁拒绝")
        wait_ready()
        now=clock()
        if now.tzinfo is None or now.utcoffset() is None or game_day(now)!=probe["binding"]["day"]:
            raise NeedsReview("D6纠正时间/游戏日不符")
        validate_catalog(catalog,race="moonlight",now=now)
        read_failure()
        if read_protected()!=probe["protected"]:
            raise NeedsReview("D6纠正完整9保护变化")
        if require_catalog_source(catalog,read_current_device_source)!=probe["binding"]["device"]:
            raise NeedsReview("D6纠正父绑定设备变化")
    ready()
    journal=OUTPUT/"correction.json"
    try:
        state=json.loads(journal.read_text(encoding="utf8"))
    except FileNotFoundError:
        if OUTPUT.exists() and any(OUTPUT.iterdir()):raise NeedsReview("D6纠正目录已有证据，缺身份不重建")
        OUTPUT.mkdir(parents=True,exist_ok=True)
        state=dict(schema="daily-filter-correction/1",binding=binding,phase="ready",step=0,
            actions=[],frames=[],checks=0,waits=0,wait_pending=False,can_submit=False)
        _write_journal(journal,state)
    except (OSError,ValueError) as exc:
        raise NeedsReview("D6纠正日志不可读，不重建") from exc
    validate_state(state,binding)
    def save():_write_journal(journal,state)
    if state["phase"]=="completed":return state
    def capture(label):
        ready();at=clock();frame=OUTPUT/(label+"-"+uuid4().hex+".png")
        if nav.shot(str(frame)) is not True:raise NeedsReview("D6纠正截图失败")
        digest=sha256(frame.read_bytes()).hexdigest()
        blocks=nav.ocr_saved_frame(str(frame),(0,0,720,1280),scale=1)
        _write_journal(frame.with_suffix(".json"),blocks)
        state["frames"].append(dict(frame=str(frame),sha256=digest,at=at.isoformat(),label=label))
        save()
        return str(frame),blocks,at
    def selection(frame,blocks):
        return (identify(frame)["sid"]=="daily_selection" and
            read_race_requirements(blocks)==old["requirements"] and verify_first_candidate(frame,blocks) is True)
    def observe(target):
        # target 0..3是完整六项状态，4是应用后的选人页；未知只观察，绝不重发。
        while state["checks"]<3:
            if state["waits"]<state["checks"]:
                state["wait_pending"]=True;save()
                ready();pause(1.0);ready()
                state["waits"]+=1;state["wait_pending"]=False;save()
            state["checks"]+=1;save()
            frame,blocks,at=capture("verify-"+str(target))
            try:
                if target==4:
                    matched=selection(frame,blocks)
                else:
                    options=read_filter_options(frame,blocks,ocr_saved_frame=nav.ocr_saved_frame)
                    matched=(set(options)==set(LABELS) and all(
                        type(options[k]["checked"]) is bool and options[k]["checked"]==(k in SELECTED[target])
                        for k in LABELS))
            except NeedsReview:
                matched=False
            if matched:
                state.update(checks=0,waits=0,wait_pending=False)
                save();return frame,at
        raise NeedsReview("D6纠正后继三次未核实，不重发")
    while state["phase"] in ("ready","pending"):
        step=state["step"]
        if state["phase"]=="pending":
            frame,_=observe(step+1)
            state["actions"][-1]["verified_frame"]=frame
            state["step"]+=1
            state["phase"]="verify_final" if state["step"]==4 else "ready"
            save();continue
        frame,at=observe(step)
        ready()
        if not at<=clock()<at+timedelta(seconds=30):raise NeedsReview("D6纠正输入证据过期")
        if len(state["actions"])>=4 or 7+len(state["actions"])+1>13:
            raise NeedsReview("D6纠正预算耗尽")
        event=dict(key="correction:"+str(step+1),point=list(POINTS[step]),wait=1,
            before_frame=frame,outcome="unknown")
        state["actions"].append(event);state["phase"]="pending";save()
        ready()
        if not at<=clock()<at+timedelta(seconds=30):raise NeedsReview("D6纠正派发前证据过期")
        result=nav.tap(*POINTS[step],wait=1)
        event["outcome"]="unconfirmed" if result is False else "returned";save()
        if result is False:raise NeedsReview("D6纠正输入未确认，仅可核后继")
    frame,blocks,_=capture("final-independent-selection")
    if not selection(frame,blocks):raise NeedsReview("D6纠正最终赛事/候选未核实")
    ready()
    state.update(phase="completed",stop_frame=frame,runner_clicked=False,payment_dispatches=0,
                 original_inputs=7,correction_inputs=len(state["actions"]),total_inputs=7+len(state["actions"]))
    save()
    return state
