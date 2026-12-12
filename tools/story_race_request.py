"""原主线未决跳过动作到赛事选人的有界交接；不核销故事动作、不报名。"""
import json
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from daily_race_plan import NeedsReview
from legend_catalog_return import _claim
try:
    from .story_route import verify_story_request
    from .story_queue import StoryAction
    from .story_submit import StorySubmitError
    from .story_race_selection import run_story_race_selection
    from .story_race_evidence import verify_selection_logs
except ImportError:
    from story_route import verify_story_request
    from story_queue import StoryAction
    from story_submit import StorySubmitError
    from story_race_selection import run_story_race_selection
    from story_race_evidence import verify_selection_logs


def run_main_race_selection(queue,request,origin_action,nav,directory,*,
                             selection_check,roster_check,guard,wait_ready,restart_home):
    if (type(origin_action) is not StoryAction or origin_action.kind!="skip"
            or origin_action.state!="intent" or not origin_action.token
            or not all(callable(f) for f in (selection_check,roster_check,guard,wait_ready,restart_home))):
        raise StorySubmitError("主线赛事缺少原未决动作或明确页面适配器")
    job,actions=verify_story_request(queue,request)
    if (job.kind!="main" or job.state!="active" or origin_action.job_token!=job.token
            or next((a for a in actions if a.state!="verified"),None)!=origin_action):
        raise StorySubmitError("主线赛事不属于原执行的首个未决动作")
    snapshot=queue.snapshot()
    root=Path(directory).resolve()
    identity=dict(schema="story_race_request/1",request=asdict(request),job=asdict(job),
                  origin_action=asdict(origin_action),directory=str(root))
    request_id=sha256(json.dumps(identity["request"],sort_keys=True).encode()+origin_action.token.encode()).hexdigest()
    # 唯一锚点与原队列同根，不能以另一个执行目录绕过原选人意图。
    anchor=queue.path.resolve().parent/"story-race-requests"/(request.queue_id+"-"+request_id)
    binding_file=anchor/"request.json"
    if root==anchor or root.is_relative_to(anchor) or anchor.is_relative_to(root):
        raise StorySubmitError("主线选人证据目录不能覆盖请求锚点")
    if binding_file.exists():
        if json.loads(binding_file.read_bytes())!=identity:
            raise StorySubmitError("原主线动作已绑定其他赛事选人目录")
    elif anchor.exists() and any(anchor.iterdir()):
        raise StorySubmitError("主线赛事锚点有证据但缺请求")
    elif root.exists() and any(root.iterdir()):
        raise StorySubmitError("主线赛事目录有旧证据，禁止接管")
    bound=binding_file.exists()
    def original():
        current,current_actions=verify_story_request(queue,request)
        if current!=job or current_actions!=actions or queue.snapshot()!=snapshot:
            raise StorySubmitError("主线选人期间原任务或动作链变化")
        if bound and (not binding_file.is_file() or json.loads(binding_file.read_bytes())!=identity):
            raise StorySubmitError("主线选人原交接变化")
        return True
    def ready():
        original()
        if guard() is not True:raise NeedsReview("主线选人父许可拒绝")
        wait_ready();original()
        if guard() is not True:raise NeedsReview("主线选人等待后父许可撤销")
        original()
        return True
    original()
    state_file=root/"story-race-selection.json"
    started_file=anchor/"started.json"
    if started_file.exists() and not state_file.is_file():
        raise StorySubmitError("主线选人已开始但执行日志缺失，禁止重建")
    saved=json.loads(state_file.read_bytes()) if state_file.exists() else {}
    if saved.get("status") in ("selecting","completed"):
        try:
            verify_selection_logs(root,saved,"main:"+request_id)
        except (OSError,ValueError,TypeError,KeyError) as exc:
            raise NeedsReview("原主线筛选或决定日志未核实，禁止重建或复用") from exc
    completed=saved.get("status")=="completed"
    if not completed:ready()
    if not binding_file.exists():
        anchor.mkdir(parents=True,exist_ok=True);_claim(binding_file,identity)
    bound=True
    if not started_file.exists():_claim(started_file,identity)
    def selection(frame,blocks):
        ready()
        value=selection_check(job,origin_action,frame,blocks)
        ready()
        return value is True
    def roster(navigation,frame):
        ready()
        value=roster_check(job,origin_action,navigation,frame)
        ready()
        return value is True
    class BoundNavigation:
        def shot(self,path):
            ready()
            return nav.shot(path)
        def ocr_saved_frame(self,*args,**kwargs):
            ready()
            result=nav.ocr_saved_frame(*args,**kwargs)
            ready()
            return result
        def tap(self,x,y,wait):
            ready()
            return nav.tap(x,y,wait=wait)
    result=run_story_race_selection(BoundNavigation(),root,request_identity="main:"+request_id,
        selection_check=selection,roster_check=roster,guard=ready,wait_ready=lambda:None,
        restart_home=restart_home)
    original()
    if (result.get("status")!="completed" or result.get("page")!="race_roster"
            or result.get("submitted") is not False or result.get("story_completed") is not False):
        raise StorySubmitError("主线选人后继或不报名边界未核实")
    return result
