"""主线赛事选人：复用共用筛选，仅到名单页，不报名或开播剧情。"""
import json
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
from daily_race_plan import NeedsReview
from race_character_filter import filter_race_characters, read_race_requirements, verify_first_candidate
from task_click_chain import run_click_chain, _write_journal
try:
    from .story_race_evidence import roster_digest, verify_roster_evidence, verify_selection_logs, SELECTION_SEGMENTS
except ImportError:
    from story_race_evidence import roster_digest, verify_roster_evidence, verify_selection_logs, SELECTION_SEGMENTS

def _verify_roster(directory,state):
    try:
        return verify_roster_evidence(directory,state)
    except (OSError,ValueError) as exc:
        raise NeedsReview("原主线名单证据未核实，禁止重建或报名") from exc


def run_story_race_selection(nav,directory,*,request_identity,selection_check,roster_check,
                             guard,wait_ready,restart_home):
    if (type(request_identity) is not str or not request_identity.strip()
            or request_identity!=request_identity.strip() or len(request_identity)>900
            or not all(callable(f) for f in (selection_check,roster_check,guard,wait_ready,restart_home))):
        raise NeedsReview("主线选人缺少原请求身份或赛事页面核验")
    directory=Path(directory).resolve()
    path=directory/"story-race-selection.json"
    identity=dict(schema="story_race_selection/1",request_identity=request_identity)
    if path.exists():
        state=json.loads(path.read_text(encoding="utf8"))
        if state.get("identity")!=identity:
            raise NeedsReview("主线选人不属于原请求")
    else:
        if directory.exists() and any(directory.iterdir()):
            raise NeedsReview("主线选人已有旧证据，不创建新请求或迁移旧点击")
        state=dict(identity=identity,status="filtering")
    if state.get("status") in ("selecting","completed"):
        try:
            verify_selection_logs(directory,state,request_identity)
        except (OSError,ValueError,TypeError,KeyError) as exc:
            raise NeedsReview("原主线筛选或决定日志未核实，禁止重建或复用") from exc
    if state.get("status")=="completed":
        return state
    if state.get("status") not in ("filtering","selecting"):
        raise NeedsReview("原主线选人状态未决")
    directory.mkdir(parents=True,exist_ok=True)
    def save():_write_journal(path,state)
    def ready():
        if guard() is False:raise NeedsReview("主线选人父门禁拒绝")
        wait_ready()
        if guard() is False:raise NeedsReview("等待后主线选人父门禁撤销")
    def observe(label,*,candidate):
        ready()
        frame=directory/(label+"-"+uuid4().hex+".png")
        if nav.shot(str(frame)) is not True:raise NeedsReview("主线选人截图失败")
        blocks=nav.ocr_saved_frame(str(frame),(0,0,720,1280),scale=1)
        if selection_check(str(frame),blocks) is not True:
            raise NeedsReview("原主线赛事选人页未核实")
        requirements=read_race_requirements(blocks)
        if state.get("requirements") is not None and requirements!=state["requirements"]:
            raise NeedsReview("主线筛选前后赛事条件变化")
        if candidate and verify_first_candidate(str(frame),blocks) is not True:
            raise NeedsReview("主线首个候选未核实")
        return dict(frame=str(frame),sha256=sha256(frame.read_bytes()).hexdigest(),
                    requirements=requirements)
    filter_identity="story:"+request_identity
    def candidates(frame,blocks):
        return (selection_check(frame,blocks) is True and verify_first_candidate(frame,blocks) is True
                and read_race_requirements(blocks)==state["requirements"])
    save()
    if state["status"]=="filtering":
        if "requirements" not in state:
            state["before"]=observe("before-filter",candidate=False)
            state["requirements"]=state["before"]["requirements"]
            save()
        proof=filter_race_characters(nav,directory/"runner-filter",guard=ready,wait_ready=lambda:None,
                                    request_identity=filter_identity,verify_candidates=candidates,
                                    expected_requirements=state["requirements"],verify_start=selection_check)
        if (proof.get("schema")!="race_character_filter/2" or proof.get("phase")!="completed"
                or proof.get("request_identity")!=filter_identity or proof.get("candidates_verified") is not True
                or proof.get("requirements")!=state["requirements"]):
            raise NeedsReview("主线筛选凭证身份或赛事条件不符")
        state.update(filter=proof,status="selecting");save()
    proof=state.get("filter",{})
    if (proof.get("phase")!="completed" or proof.get("request_identity")!=filter_identity
            or proof.get("candidates_verified") is not True or proof.get("requirements")!=state["requirements"]):
        raise NeedsReview("原主线选人缺少同请求筛选")
    class SelectionInput:
        def tap(self,x,y,wait):
            if (x,y)==(90,700):
                state["candidate"]=observe("before-first-candidate",candidate=True);save()
            elif (x,y)==(360,1080):
                state["before_decide"]=observe("before-decide",candidate=False);save()
            else:
                raise NeedsReview("主线选人不允许其他点击")
            ready()
            return nav.tap(x,y,wait=wait)
    def start():
        observe("selection-start",candidate=True)
        return True
    def checkpoint(_):
        ready()
        frame=directory/("roster-"+uuid4().hex+".png")
        if roster_check(nav,frame) is not True:return False
        ready()
        try:
            digest=roster_digest(directory,str(frame))
        except (OSError,ValueError) as exc:
            raise NeedsReview("主线名单回调未留下可核验保存帧") from exc
        state.update(roster_frame=str(frame),roster_sha256=digest);save()
        return True
    # 必须先留下进入决定链的标记；进程中断后丢日志不能重新点首卡或决定。
    state["selection_chain_started"]=True;save()
    result=run_click_chain(SelectionInput(),task_id="story-filtered-selection-"+sha256(
        request_identity.encode()).hexdigest(),start_check=start,
        segments=SELECTION_SEGMENTS,
        checkpoint=checkpoint,recover=lambda *_:None,restart_home=restart_home,
        journal=directory/"selection-chain.json",guard=ready,wait_ready=lambda:None)
    if result.get("status")!="completed":raise NeedsReview("主线选人名单后继未核实")
    _verify_roster(directory,state)
    state.update(status="completed",page="race_roster",selection_verified=True,
                 submitted=False,story_completed=False)
    try:
        verify_selection_logs(directory,state,request_identity)
    except (OSError,ValueError,TypeError,KeyError) as exc:
        raise NeedsReview("主线选人返回前原日志未核实") from exc
    save()
    return state
