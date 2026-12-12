"""只读核验主线原筛选、决定日志及名单保存帧；不授予比赛或剧情完成许可。"""
from hashlib import sha256
from pathlib import Path
import re
import json


SELECTION_SEGMENTS = [("select-character", [(90,700,.75),(360,1080,1.0)], "roster")]


def _read_log(path):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("主线日志路径不明确")
    if any(p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction())
           for p in (path, *path.parents)):
        raise ValueError("主线日志不允许链接")
    with path.open("rb") as f:
        raw = f.read(262145)
    if len(raw) > 262144:
        raise ValueError("主线日志超出大小限制")
    value = json.loads(raw)
    if type(value) is not dict:
        raise ValueError("主线日志结构不符")
    return value, raw


def verify_selection_logs(directory, state, request_identity):
    """复用实际原日志，不调用页面回调；缺日志不能重建决定或冒充完成。"""
    root = Path(directory).absolute()
    if state.get("identity") != dict(schema="story_race_selection/1",
                                     request_identity=request_identity):
        raise ValueError("主线选人原请求不符")
    phase = state.get("status")
    if phase not in ("selecting", "completed"):
        raise ValueError("主线选人阶段未核实")
    requirements = state.get("requirements")
    if (type(requirements) is not dict or set(requirements) != {"ground", "distance", "text"}
            or requirements.get("ground") not in ("草地", "沙地")
            or requirements.get("distance") not in ("短距離", "一哩", "中距離", "長距離")
            or type(requirements.get("text")) is not str or not requirements["text"].strip()
            or type(state.get("before")) is not dict
            or state["before"].get("requirements") != requirements):
        raise ValueError("主线选人原赛事不一致")
    reads = {}
    def read(path):
        value, raw = _read_log(path)
        reads[path] = raw
        return value
    proof = read(root / "runner-filter/filter.json")
    if (proof != state.get("filter") or proof.get("schema") != "race_character_filter/2"
            or proof.get("phase") != "completed" or proof.get("candidates_verified") is not True
            or proof.get("request_identity") != "story:" + request_identity
            or proof.get("requirements") != requirements):
        raise ValueError("主线原筛选日志赛事、来源或请求不符")
    chain_path = root / "selection-chain.json"
    started = (state.get("selection_chain_started") is True
               or any(k in state for k in ("candidate", "before_decide", "roster_frame")))
    if chain_path.exists() or started or phase == "completed":
        chain = read(chain_path)
        status = chain.get("status")
        if (chain.get("task_id") != "story-filtered-selection-" + sha256(request_identity.encode()).hexdigest()
                or chain.get("plan") != sha256(json.dumps(SELECTION_SEGMENTS, allow_nan=False).encode()).hexdigest()
                or status not in ("new", "intent", "verified", "completed", "error")):
            raise ValueError("主线决定日志原请求或计划不符")
        if status == "new" and any(k in state for k in ("candidate", "before_decide", "roster_frame")):
            raise ValueError("主线已有决定链观察，不能退回首次执行")
        if status != "new":
            if (type(chain.get("segment_index")) is not int or chain["segment_index"] != 0
                    or chain.get("segment") != "select-character" or chain.get("checkpoint_id") != "roster"):
                raise ValueError("主线决定日志步骤不符")
        if phase == "completed" and status != "completed":
            raise ValueError("主线决定仍未决，不能作为完成回执")
        if status == "completed":
            verify_roster_evidence(root, state)
    if phase == "completed":
        if (state.get("page") != "race_roster" or state.get("selection_verified") is not True
                or state.get("submitted") is not False or state.get("story_completed") is not False):
            raise ValueError("主线完成回执越过选人边界")
        verify_roster_evidence(root, state)
    # 多文件读到一半发生变化时拒绝；不补造日志，不把只读观察变成输入许可。
    for path, raw in reads.items():
        if _read_log(path)[1] != raw:
            raise ValueError("主线原执行日志读取期间变化")
    return state

def frame_digest(directory,frame,pattern,label):
    """已保存执行帧的目录、链接、大小与摘要核验；缺失帧不当作未变化。"""
    root=Path(directory).resolve()
    if type(frame) is not str:
        raise ValueError(label+"路径缺失")
    path=Path(frame)
    if (not path.is_absolute() or ".." in path.parts or path.parent!=root
            or re.fullmatch(pattern,path.name) is None):
        raise ValueError(label+"不属于原执行目录")
    if any(p.is_symlink() or (hasattr(p,"is_junction") and p.is_junction())
           for p in (path,*path.parents)):
        raise ValueError(label+"不允许链接")
    with path.open("rb") as f:
        raw=f.read(16777217)
    if not raw or len(raw)>16777216:
        raise ValueError(label+"为空或超出大小限制")
    return sha256(raw).hexdigest()

def roster_digest(directory,frame):
    return frame_digest(directory,frame,r"roster-[0-9a-f]{32}\.png","名单帧")

def _frame_sha(value):
    if type(value) is not str or re.fullmatch("[0-9a-f]{64}",value) is None:
        raise ValueError("原选人帧摘要缺失")
    return value

def selection_frame_digests(state):
    """原选人完成前已落盘的帧摘要；赛果帧与返回帧都不得复用其中之一。"""
    digests=[_frame_sha(state.get("roster_sha256"))]
    for key in ("before","candidate","before_decide"):
        value=state.get(key)
        if type(value) is not dict:
            raise ValueError("原选人观察帧缺失")
        digests.append(_frame_sha(value.get("sha256")))
    return digests

def verify_roster_evidence(directory,state):
    digest=state.get("roster_sha256")
    if type(digest) is not str or re.fullmatch("[0-9a-f]{64}",digest) is None:
        raise ValueError("名单帧摘要缺失")
    if roster_digest(directory,state.get("roster_frame"))!=digest:
        raise ValueError("原名单帧已变化")
    return digest
