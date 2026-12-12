"""D6研究验收：每日大厅→真实筛选→选人页停；无CLI、报名或生产账本接口。"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import time
from uuid import uuid4

from daily_race_plan import NeedsReview, game_day
from daily_difficulty_catalog import load_catalog, validate_catalog, require_available
from daily_device_source import require_catalog_source
from daily_race_vision import identify
from daily_race_entry_ocr import read_daily_hub_entry, read_moonlight_entry, DAILY_LABEL, MOON_LABEL
from daily_race_control_ocr import read_control, CONTROLS
from daily_race_content import read_hub_tickets, read_batch_mode
from daily_race_probe import scaled_roi_reader, CONTENT_REGIONS
from race_character_filter import (filter_race_characters, verify_first_candidate,
                                   read_race_requirements, FILTER_CELLS,
                                   SETTINGS_INTENT_POINT, FILTER_INTENT_POINT, APPLY_INTENT_POINT)
from task_click_chain import _write_journal

ROOT = Path(__file__).resolve().parents[1]
RESEARCH = ROOT / "_research/feature-evidence"
PAGES = ("daily_hub", "daily_events", "daily_difficulties", "daily_entry", "daily_selection")
FILTER_POINTS = {
    "settings_intent": {SETTINGS_INTENT_POINT}, "filter_intent": {FILTER_INTENT_POINT},
    "toggle_intent": set(FILTER_CELLS.values()), "apply_intent": {APPLY_INTENT_POINT},
}

NAVIGATION = {
    "daily_hub": (DAILY_LABEL, "每日競賽"),
    "daily_events": (MOON_LABEL, "月光賞"),
    "daily_difficulties": (CONTROLS["extreme"][1], "EXTREME"),
    "daily_entry": (CONTROLS["entry"][1], "參賽!"),
}
MAX_INPUTS = 13  # 4导航+2开筛选+最多6切换+1应用；不是首卡/决定预算。

def navigation_point(page, block, expected_page):
    if page not in NAVIGATION or expected_page != PAGES[PAGES.index(page)+1]:
        raise NeedsReview("D6导航动作阶段不符")
    roi,label = NAVIGATION[page]
    x,y,w,h = block["box"]
    rx,ry,rw,rh = roi
    from race_character_filter import normalized
    if (block.get("score",0) < .9 or normalized(block.get("text","")) != normalized(label)
            or not (w > 0 and h > 0 and rx <= x < x+w <= rx+rw and ry <= y < y+h <= ry+rh)):
        raise NeedsReview("D6导航实际坐标/标签超出已取证入口")
    return round(x+w/2),round(y+h/2)

class FilterOnlyNav:
    """仅接受真实filter/2落盘意图中的输入，不暴露tap_box、首卡或决定。"""
    def __init__(self, nav, journal, identity, ready, dispatch, record_frame=None):
        self.nav, self.journal, self.identity, self.ready = nav, Path(journal), identity, ready
        self.dispatch = dispatch
        self.record_frame = record_frame
    def shot(self, path):
        self.ready()
        result = self.nav.shot(path)
        if result is True and self.record_frame is not None:
            self.record_frame(path)
        return result
    def ocr_saved_frame(self, *args, **kwargs):
        return self.nav.ocr_saved_frame(*args, **kwargs)
    def tap(self, x, y, wait):
        self.ready()
        state = json.loads(self.journal.read_text(encoding="utf8"))
        point = (x,y)
        if (state.get("schema") != "race_character_filter/2"
                or state.get("request_identity") != self.identity
                or wait != 1 or point not in FILTER_POINTS.get(state.get("phase"), set())
                or not state.get("actions")
                or state["actions"][-1] != {"phase":state["phase"],"point":list(point)}):
            raise NeedsReview("D6探针拒绝筛选意图以外的输入")
        if state["phase"] == "toggle_intent":
            pending = state.get("pending",{})
            if FILTER_CELLS.get(pending.get("label")) != point:
                raise NeedsReview("D6切换坐标不属于原待核选项")
        return self.dispatch("filter:" + str(len(state["actions"])), point, wait)

def run_filter_acceptance(nav, directory, *, research_id, guard, wait_ready,
                          read_current_device_source, read_protected,
                          read_catalog=None, clock=None, pause=time.sleep):
    """父Engine/唯一device持独占；read_protected只读返回受保护文件完整SHA映射。
    第四个OCR入口点击后绝不调用DailyRaceNavigation.advance_once。
    原研究日志可续核；原completed只读返回，不重新筛选或消费。
    """
    if (not isinstance(research_id,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}",research_id)
            or not all(callable(x) for x in (guard,wait_ready,read_current_device_source,read_protected,pause))):
        raise NeedsReview("D6缺明确研究身份或父任务保护")
    directory = Path(directory).resolve()
    if not directory.is_relative_to(RESEARCH.resolve()) or directory == RESEARCH.resolve():
        raise NeedsReview("D6日志必须在独立研究子目录")
    clock = clock or (lambda:datetime.now(timezone.utc))
    now = clock()
    if now.tzinfo is None or now.utcoffset() is None:
        raise NeedsReview("研究时间必须含时区")
    catalog = (read_catalog or (lambda:load_catalog("moonlight")))()
    catalog = validate_catalog(catalog,race="moonlight",now=now)
    require_available(catalog,"extreme")
    actual = require_catalog_source(catalog,read_current_device_source)
    identity = "research:d6:" + research_id
    binding = dict(identity=identity,day=game_day(now),race="moonlight",difficulty="extreme",
        expected_tickets=3,device=actual,catalog_sha256=sha256(
            json.dumps(catalog,sort_keys=True,ensure_ascii=False).encode()).hexdigest())
    path = directory / "probe.json"
    protected = read_protected()
    if (not isinstance(protected,dict) or not protected or any(
            not isinstance(k,str) or not isinstance(v,str) or not re.fullmatch("[0-9a-f]{64}",v)
            for k,v in protected.items())):
        raise NeedsReview("D6受保护文件SHA映射缺失")
    try:
        state = json.loads(path.read_text(encoding="utf8"))
    except FileNotFoundError:
        if directory.exists() and any(directory.iterdir()):
            raise NeedsReview("D6研究目录非空且缺原probe身份，不收养旧日志")
        state = dict(schema="daily-filter-acceptance/1",binding=binding,phase="navigation",
            expected_page="daily_hub",protected=protected,actions=[],frames=[],dispatches=[],checks=0,waits=0,wait_pending=False,can_submit=False)
        directory.mkdir(parents=True,exist_ok=True)
        _write_journal(path,state)
    if (state.get("schema") != "daily-filter-acceptance/1" or state.get("binding") != binding
            or state.get("protected") != protected or state.get("can_submit") is not False
            or state.get("phase") not in ("navigation","filtering","completed")
            or state.get("expected_page") not in PAGES
            or not isinstance(state.get("dispatches"),list) or len(state["dispatches"]) > MAX_INPUTS
            or type(state.get("checks")) is not int or not 0 <= state["checks"] <= 3
            or type(state.get("waits")) is not int or not 0 <= state["waits"] <= min(state["checks"],2)
            or type(state.get("wait_pending")) is not bool
            or state["waits"] < max(0,state["checks"]-1)
            or (state["wait_pending"] and not (0 < state["checks"] < 3 and state["waits"] < state["checks"]))):
        raise NeedsReview("D6原研究身份/保护/阶段不符，不重建")
    def save():
        _write_journal(path,state)
    def ready():
        permitted=guard()
        if permitted is not None and permitted is not True:
            raise NeedsReview("D6父门禁拒绝")
        wait_ready()
        validate_catalog(catalog,race="moonlight",now=clock())
        if game_day(clock()) != binding["day"] or read_protected() != protected:
            raise NeedsReview("D6日切或受保护文件变化")
    def dispatch(key, point, wait, observed=None):
        ready()
        if len(state["dispatches"]) >= MAX_INPUTS or any(d["key"] == key for d in state["dispatches"]):
            raise NeedsReview("D6输入预算耗尽或同意图已尝试，禁止重放")
        if require_catalog_source(catalog,read_current_device_source) != actual:
            raise NeedsReview("D6设备来源变化")
        event = dict(key=key,point=list(point),wait=wait,outcome="unknown")
        state["dispatches"].append(event)
        save() # 计数在真实派发前持久化；异常仍计入预算。
        ready()
        if observed is not None and not observed <= clock() < observed+timedelta(seconds=30):
            raise NeedsReview("D6派发前导航帧过期，保留原意图")
        result = nav.tap(*point,wait=wait)
        event["outcome"] = "unconfirmed" if result is False else "returned"
        save()
        return result
    ready()
    if state["phase"]=="completed":
        return state
    def record_frame(frame, at=None, label="shared-filter"):
        state["frames"].append(dict(frame=str(frame),at=(at or clock()).isoformat(),
            label=label,sha256=sha256(Path(frame).read_bytes()).hexdigest()))
        save()
    def capture(label):
        ready()
        frame=directory/(label+"-"+uuid4().hex+".png")
        at=clock()
        if nav.shot(str(frame)) is not True:
            raise NeedsReview("D6截图失败")
        record_frame(frame,at,label)
        return str(frame),at
    def observe_expected():
        # 三检查、间隔两次只等待。中断等待可续等，绝不复发输入。
        while state["checks"] < 3:
            if state["waits"] < state["checks"]:
                state["wait_pending"]=True
                save()
                ready()
                pause(1.0)
                ready()
                state["waits"]+=1
                state["wait_pending"]=False
                save()
            state["checks"]+=1
            save()
            frame,at=capture(state["expected_page"])
            if identify(frame)["sid"]==state["expected_page"]:
                state.update(checks=0,waits=0,wait_pending=False)
                save()
                return frame,at
        raise NeedsReview("D6后继三次未核实，保留原意图交父任务")
    read_roi=scaled_roi_reader(nav.ocr_saved_frame)
    while state["phase"]=="navigation":
        frame,at=observe_expected()
        page=state["expected_page"]
        if page=="daily_selection":
            state["phase"]="filtering"
            save()
            break
        if page=="daily_hub":
            block=read_daily_hub_entry(frame,ocr_saved_frame=nav.ocr_saved_frame)
            if read_hub_tickets(read_roi(frame,CONTENT_REGIONS["daily_hub"][0]),"daily") != 3:
                raise NeedsReview("D6必须新帧核3票；不购买或补票")
        elif page=="daily_events":
            block=read_moonlight_entry(frame,ocr_saved_frame=nav.ocr_saved_frame)
        elif page=="daily_difficulties":
            block=read_control(frame,"extreme",ocr_saved_frame=nav.ocr_saved_frame)
        else:
            if read_batch_mode(read_roi(frame,CONTENT_REGIONS["daily_entry"])) is not True:
                raise NeedsReview("D6一并参赛未开启，不切换或推断")
            block=read_control(frame,"entry",ocr_saved_frame=nav.ocr_saved_frame)
        ready()
        if not at <= clock() < at+timedelta(seconds=30):
            raise NeedsReview("D6导航帧过期")
        next_page=PAGES[PAGES.index(page)+1]
        point=navigation_point(page,block,next_page)
        state["expected_page"]=next_page
        state["actions"].append(dict(from_page=page,to_page=state["expected_page"],frame=frame,block=block))
        save() # 后继意图先落盘。响应不明只检查后继，绝不重发。
        ready()
        if not at <= clock() < at+timedelta(seconds=30):
            raise NeedsReview("D6意图后帧过期，保留后继")
        if dispatch("navigation:"+page,point,2,observed=at) is False:
            raise NeedsReview("D6导航输入未确认，保留后继")
    def candidates(frame,blocks):
        return identify(frame)["sid"]=="daily_selection" and verify_first_candidate(frame,blocks)
    filter_dir=directory/"runner-filter"
    limited=FilterOnlyNav(nav,filter_dir/"filter.json",identity,ready,dispatch,record_frame)
    receipt=filter_race_characters(limited,filter_dir,guard=ready,wait_ready=wait_ready,
                                   request_identity=identity,verify_candidates=candidates)
    frame,_=capture("stop-filtered-selection")
    blocks=nav.ocr_saved_frame(frame,(0,0,720,1280),scale=1)
    Path(frame).with_suffix(".json").write_text(json.dumps(blocks,ensure_ascii=False),encoding="utf8")
    if (receipt.get("phase")!="completed" or receipt.get("candidates_verified") is not True
            or receipt.get("request_identity")!=identity or not candidates(frame,blocks)
            or read_race_requirements(blocks)!=receipt["requirements"]):
        raise NeedsReview("D6最终选人页/赛事/候选未核实")
    ready()
    if require_catalog_source(catalog,read_current_device_source) != actual:
        raise NeedsReview("D6终点设备来源变化")
    state.update(phase="completed",filter=receipt,stop_frame=frame,can_submit=False,
                 stop_page="daily_selection",runner_clicked=False,payment_dispatches=0)
    save()
    return state
