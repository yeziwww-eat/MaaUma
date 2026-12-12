"""受信研究候选交接；只读D6证据，不运行筛选，不授予报名许可。"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re

from daily_race_content import _inside
from daily_race_plan import NeedsReview, game_day
from daily_race_vision import identify
from race_character_filter import read_race_requirements, verify_first_candidate
from story_catalog_ocr import line_text
import daily_filter_correction as correction

CORRECTION_SHA = "a193007730d035466992c4568114556c474b2d3465ace2912baf496326577884"
STOP_SHA = "856cf5e4584edbce725536fc2d3c2adae722da79e3d13b5030c7e298caba8e6d"
OCR_SHA = "2de3c3136e8bae75af9c9cc75d0d18ad4bbc2fb4cdfd9e61c600de64d172ce9f"


def _require_extreme_title(blocks):
    # The race and difficulty are on the same line, to the right of the EX badge.
    roi = (100, 65, 265, 42)
    x, y, w, h = roi
    try:
        title = [block for block in blocks if isinstance(block, dict)
                 and _inside(block, (x, y, x + w, y + h), minimum=0)]
        if line_text(title, roi) == "月光賞EXTREME":
            return
    except (TypeError, ValueError):
        pass
    raise NeedsReview("候选赛事标题未核实为月光賞 EXTREME")


def pinned(path, digest):
    path=Path(path)
    if path.is_symlink() or not path.is_file():
        raise NeedsReview("交接证据不是普通文件")
    raw=path.read_bytes()
    if sha256(raw).hexdigest()!=digest:
        raise NeedsReview("交接来源摘要变化")
    return raw


def read_completed_selection():
    """固定已审原D6纠正，不接纳请求自报completed。"""
    original,old=correction.read_failure()
    binding=dict(request_identity=correction.IDENTITY,corrects=dict(correction.PINS),
        original_inputs=7,requirements=old["requirements"],
        original_binding=original["binding"],protected=original["protected"])
    state=json.loads(pinned(correction.OUTPUT/"correction.json",CORRECTION_SHA))
    correction.validate_state(state,binding)
    if (state["phase"]!="completed" or state["step"]!=4
        or state.get("runner_clicked") is not False or state.get("can_submit") is not False
        or any(type(state.get(k)) is not int or state[k]!=v for k,v in
               (("payment_dispatches",0),("original_inputs",7),("correction_inputs",4),("total_inputs",11)))):
        raise NeedsReview("D6纠正尚未无报名完成")
    frames={}
    for item in state["frames"]:
        p=Path(item["frame"])
        if p.resolve().parent!=correction.OUTPUT.resolve() or str(p) in frames:
            raise NeedsReview("交接帧归属或唯一性不符")
        pinned(p,item["sha256"])
        if game_day(datetime.fromisoformat(item["at"]))!=original["binding"]["day"]:
            raise NeedsReview("交接帧游戏日不符")
        frames[str(p)]=item["sha256"]
    for action in state["actions"]:
        if (action["outcome"]!="returned" or action.get("before_frame") not in frames
            or action.get("verified_frame") not in frames):
            raise NeedsReview("D6纠正输入后继证据不完整")
    stop=state["stop_frame"]
    if (frames.get(stop)!=STOP_SHA or stop==state["actions"][-1]["verified_frame"]):
        raise NeedsReview("交接缺独立候选终帧")
    blocks=json.loads(pinned(Path(stop).with_suffix(".json"),OCR_SHA))
    if (identify(stop)["sid"]!="daily_selection"
        or read_race_requirements(blocks)!=old["requirements"]
        or not verify_first_candidate(stop,blocks)):
        raise NeedsReview("交接终帧赛事或候选不符")
    _require_extreme_title(blocks)
    return dict(source_identity=correction.IDENTITY,correction_sha256=CORRECTION_SHA,
        stop_sha256=STOP_SHA,ocr_sha256=OCR_SHA,requirements=old["requirements"],
        original_binding=original["binding"],protected=original["protected"])


@dataclass(frozen=True)
class SelectionHandoff:
    """仅受信Python研究入口构造；生产CLI没有此参数。"""
    operation_id: str
    evidence: dict
    authorization: dict
    ready: object

    def binding(self):
        if (type(self.operation_id) is not str or not re.fullmatch("[0-9a-f]{32}",self.operation_id)
            or type(self.authorization) is not dict
            or set(self.authorization)!={"tickets","approval_id"}
            or type(self.authorization["tickets"]) is not int or self.authorization["tickets"]!=3
            or type(self.authorization["approval_id"]) is not str or not self.authorization["approval_id"].strip()
            or not callable(self.ready)):
            raise NeedsReview("候选交接缺明确新请求和三票授权")
        return dict(schema="daily-selection-handoff/1",operation_id=self.operation_id,
            evidence=self.evidence,authorization=self.authorization)

    def require_ready(self):
        result=self.ready()
        if result is not None and result is not True:
            raise NeedsReview("候选交接父准入拒绝")

    def check(self, *, day, catalog, device):
        self.binding()
        self.require_ready()
        if read_completed_selection()!=self.evidence:
            raise NeedsReview("交接源已变化")
        origin=self.evidence["original_binding"]
        digest=sha256(json.dumps(catalog,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        if (origin["day"]!=day or origin["race"]!="moonlight" or origin["difficulty"]!="extreme"
            or origin["expected_tickets"]!=3 or origin["device"]!=device
            or origin["catalog_sha256"]!=digest):
            raise NeedsReview("交接与当前源/日/目录不符")

    def verify_candidate(self, frame, blocks, observed, now):
        self.require_ready()
        if (not observed<=now<observed+timedelta(seconds=30)
            or game_day(now)!=self.evidence["original_binding"]["day"]
            or identify(frame)["sid"]!="daily_selection"
            or read_race_requirements(blocks)!=self.evidence["requirements"]
            or not verify_first_candidate(frame,blocks)):
            raise NeedsReview("当前新帧不再是交接赛事候选")
        _require_extreme_title(blocks)
        return True
