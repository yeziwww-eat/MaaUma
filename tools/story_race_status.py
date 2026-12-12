"""主线交接的只读投影；仅描述存档，不调用选人、设备或完成核销。"""
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
try:
    from .story_race_evidence import (frame_digest, selection_frame_digests,
                                      verify_roster_evidence, verify_selection_logs)
except ImportError:
    from story_race_evidence import (frame_digest, selection_frame_digests,
                                     verify_roster_evidence, verify_selection_logs)


RESULT_FRAME = r"race-result-[0-9a-f]{32}\.png"
RETURN_FRAME = r"return-[0-9a-f]{32}\.png"
RESULT_PAGE = "race_result"
# 原首个未决动作的 intent 结果只能由消费侧同一页身份读回：menu_skip_button 的
# read_result 只接受 story_reward_receipt（StoryLiveAdapter.read_result）。若允许
# story_playing，投影会先声称 completed，正式入口随后必然拒绝，等于把不可消费的
# 记录当成已完成。没有映射的控点一律拒绝，不回退到页身份白名单。
RETURN_PAGE_BY_CONTROL = {"menu_skip_button": "story_reward_receipt"}
SUCCESSOR_FILE = "story-race-result.json"


def _plain_path(path):
    path=Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("invalid evidence path")
    if any(p.is_symlink() or (hasattr(p,"is_junction") and p.is_junction())
           for p in (path,*path.parents)):
        raise ValueError("linked evidence path")
    return path


def _read(path):
    path=_plain_path(path)
    with path.open("rb") as f:
        raw=f.read(262145)
    if len(raw)>262144:
        raise ValueError("oversized evidence")
    value=json.loads(raw)
    if type(value) is not dict:
        raise ValueError("invalid evidence")
    return value,raw


def verify_race_successor(directory,record,state,request_identity,job,action):
    """同一原请求赛果帧与同章同话返回帧的组合读回；缺任一项都不算完成。"""
    if type(record) is not dict or set(record)!={"schema","request_identity","job",
            "origin_action_token","requirements","race","return"}:
        raise ValueError("主线赛果记录结构不符")
    if (record["schema"]!="story_race_result/1" or record["request_identity"]!=request_identity
            or record["job"]!=asdict(job) or record["origin_action_token"]!=action.token):
        raise ValueError("主线赛果不属于原请求或原动作")
    if record["requirements"]!=state.get("requirements"):
        raise ValueError("主线赛果赛事与原选人不一致")
    race=record["race"]
    if (type(race) is not dict or set(race)!={"frame","sha256","page"}
            or race["page"]!=RESULT_PAGE):
        raise ValueError("主线赛果帧不符")
    returned=record["return"]
    required_page=RETURN_PAGE_BY_CONTROL.get(action.control)
    if (type(returned) is not dict
            or set(returned)!={"frame","sha256","page","chapter","episode","after_race_sha256"}
            or required_page is None or returned["page"]!=required_page
            or returned["chapter"]!=job.target or returned["episode"]!=job.revision):
        raise ValueError("主线返回帧非原章同话或不可被原动作消费")
    before=selection_frame_digests(state)
    result_sha=frame_digest(directory,race["frame"],RESULT_FRAME,"赛果帧")
    if result_sha!=race["sha256"] or result_sha in before:
        raise ValueError("主线赛果帧已变化或复用原选人帧")
    return_sha=frame_digest(directory,returned["frame"],RETURN_FRAME,"返回帧")
    if (return_sha!=returned["sha256"] or return_sha in before or return_sha==result_sha
            or returned["after_race_sha256"]!=result_sha):
        raise ValueError("主线返回帧未接同章同话赛果")
    return result_sha,return_sha


def read_main_race_status(root,queue_id,jobs,actions):
    """使用调用方同一SQLite快照；不扫描其他任务或输出路径/令牌。"""
    job=next((j for j in jobs if j.state in ("active","needs_review")),None)
    if job is None or job.kind!="main" or job.state!="active":
        return None
    action=next((a for a in actions if a.job_id==job.id and a.state!="verified"),None)
    if action is None or action.state!="intent" or action.kind!="skip":
        return None
    request=dict(queue_id=queue_id,job_id=job.id,content_sha256=sha256(
        json.dumps([job.kind,job.target,job.revision],ensure_ascii=False).encode("utf8")).hexdigest())
    request_id=sha256(json.dumps(request,sort_keys=True).encode()+action.token.encode()).hexdigest()
    anchor=Path(root).absolute()/"story-race-requests"/(queue_id+"-"+request_id)
    failed=dict(phase="needs_review",device_action=False)
    try:
        _plain_path(anchor)
        try:
            anchor.lstat()
        except FileNotFoundError:
            return None
        evidence={}
        def read(path):
            value,raw=_read(path);evidence[path]=raw
            return value
        binding=read(anchor/"request.json")
        directory=binding.get("directory")
        if type(directory) is not str:
            raise ValueError("missing directory")
        directory=_plain_path(directory)
        expected=dict(schema="story_race_request/1",request=request,job=asdict(job),
                      origin_action=asdict(action),directory=str(directory))
        if binding!=expected or read(anchor/"started.json")!=expected:
            raise ValueError("binding mismatch")
        state=read(directory/"story-race-selection.json")
        if state.get("identity")!=dict(schema="story_race_selection/1",request_identity="main:"+request_id):
            raise ValueError("selection identity mismatch")
        phase=state.get("status")
        if phase not in ("filtering","selecting","completed"):
            raise ValueError("unknown selection phase")
        if phase in ("selecting","completed"):
            verify_selection_logs(directory,state,"main:"+request_id)
        if phase=="completed":
            if (state.get("page")!="race_roster" or state.get("selection_verified") is not True
                    or state.get("submitted") is not False or state.get("story_completed") is not False):
                raise ValueError("completion boundary mismatch")
            proof=state.get("filter")
            if (type(proof) is not dict or proof.get("schema")!="race_character_filter/2"
                    or proof.get("phase")!="completed" or proof.get("candidates_verified") is not True
                    or proof.get("request_identity")!="story:main:"+request_id
                    or not state.get("requirements") or proof.get("requirements")!=state["requirements"]):
                raise ValueError("filter mismatch")
            chain=read(directory/"selection-chain.json")
            segments=[("select-character",[(90,700,.75),(360,1080,1.0)],"roster")]
            if (chain.get("task_id")!="story-filtered-selection-"+sha256(("main:"+request_id).encode()).hexdigest()
                    or chain.get("plan")!=sha256(json.dumps(segments,allow_nan=False).encode()).hexdigest()
                    or chain.get("status")!="completed" or chain.get("segment_index")!=0
                    or chain.get("segment")!="select-character" or chain.get("checkpoint_id")!="roster"):
                raise ValueError("selection chain mismatch")
            verify_roster_evidence(directory,state)
            phase="awaiting_race"
            # 同一原请求赛果与同章同话返回帧齐备才读回完成；缺赛果仍待比赛执行。
            successor_file=directory/SUCCESSOR_FILE
            successor=read(successor_file) if successor_file.exists() else None
            if successor is not None:
                verify_race_successor(directory,successor,state,"main:"+request_id,job,action)
                phase="completed"
        # 页面轮询不能把更新到一半的多文件记录报告为完成。
        for path,raw in evidence.items():
            if _read(path)[1]!=raw:
                raise ValueError("evidence changed")
        if phase=="awaiting_race":verify_roster_evidence(directory,state)
        if phase=="completed":
            verify_race_successor(directory,successor,state,"main:"+request_id,job,action)
        return dict(phase=phase,device_action=False)
    except (OSError,ValueError,TypeError,KeyError,UnicodeError):
        return failed
