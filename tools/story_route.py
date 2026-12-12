"""原剧情队列到串行脚本的请求绑定；不发现、入队或重置内容。"""
from dataclasses import dataclass
import hashlib
import json
import re

try:
    from .story_queue import StoryQueue, _text
    from .story_submit import StorySubmitError
    from .story_run import run_story, MAX_STEPS
    from .route_spec import (RouteSpec, select_state_request as _select_state_request,
                             verify_state_request as _verify_state_request)
except ImportError:
    from story_queue import StoryQueue, _text
    from story_submit import StorySubmitError
    from story_run import run_story, MAX_STEPS
    from route_spec import (RouteSpec, select_state_request as _select_state_request,
                            verify_state_request as _verify_state_request)


@dataclass(frozen=True)
class StoryRequest:
    queue_id: str
    job_id: str
    content_sha256: str

    def validate(self):
        _text(self.job_id)
        for value,length in ((self.queue_id,32),(self.content_sha256,64)):
            if type(value) is not str or re.fullmatch(r"[a-f0-9]{%d}" % length,value) is None:
                raise StorySubmitError("剧情原请求身份或内容摘要非法")
        return self

    def argv(self):
        self.validate()
        return ["--engine-owned","--queue-id",self.queue_id,"--job-id",self.job_id,
                "--content-sha256",self.content_sha256]


def _identity(queue):
    # Uses the existing validated transaction: checks marker/schema/full history, no create.
    with queue._transaction() as db:
        return db.execute("SELECT value FROM identity").fetchone()[0]


def _digest(job):
    return hashlib.sha256(json.dumps([job.kind,job.target,job.revision],
                                     ensure_ascii=False).encode("utf8")).hexdigest()


def select_story_request(queue):
    identity=_identity(queue)
    jobs=queue.snapshot()
    if _identity(queue)!=identity:
        raise StorySubmitError("剧情读取期间队列身份变化")
    unresolved=[j for j in jobs if j.state in ("active","needs_review")]
    if unresolved:
        if len(unresolved)!=1 or unresolved[0].state!="active":
            raise StorySubmitError("原剧情待人工核对，不开播其他内容")
        job=unresolved[0]
    else:
        job=next((j for j in jobs if j.state=="pending"),None)
    if job is None:
        return None
    return StoryRequest(identity,job.id,_digest(job)).validate()


def verify_story_request(queue,request):
    if type(request) is not StoryRequest:
        raise StorySubmitError("缺少原剧情请求")
    request.validate()
    if _identity(queue)!=request.queue_id:
        raise StorySubmitError("剧情请求所属队列变化")
    jobs=queue.snapshot()
    job=next((j for j in jobs if j.id==request.job_id),None)
    if (job is None or _digest(job)!=request.content_sha256 or job.state=="needs_review"
            or any(j.id!=request.job_id and j.state in ("active","needs_review") for j in jobs)
            or (job.state=="pending" and job!=next((j for j in jobs if j.state=="pending"),None))):
        raise StorySubmitError("原剧情缺失、内容变化、非队首或其他剧情未决")
    actions=queue.actions(job)
    if queue.snapshot()!=jobs or _identity(queue)!=request.queue_id:
        raise StorySubmitError("剧情请求核对期间队列变化")
    return job,actions


def run_story_request(queue,request,*,adapters,read_settings,clock=None,max_steps=MAX_STEPS):
    verify_story_request(queue,request)
    result=run_story(queue,job_id=request.job_id,adapters=adapters,read_settings=read_settings,
                     clock=clock,max_steps=max_steps)
    job,actions=verify_story_request(queue,request)
    if (result!={"status":"completed","job_id":request.job_id} or job.state!="completed"
            or not actions or any(a.state!="verified" for a in actions)):
        raise StorySubmitError("原剧情完整动作链与完成结果未核实")
    return result


def run_story_request_script(queue,request,*,emit=print,**kwargs):
    result=run_story_request(queue,request,**kwargs)
    emit(json.dumps(result,ensure_ascii=False))
    return 0


STATE_SPEC = RouteSpec("story.sqlite3", StoryQueue, select_story_request, verify_story_request)


def select_story_state_request(root):
    return _select_state_request(STATE_SPEC, root)


def verify_story_state_request(root,request):
    return _verify_state_request(STATE_SPEC, root, request)
