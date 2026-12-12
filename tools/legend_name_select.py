"""指定姓名的显式选择阶段；只由已复核原请求入口调用，ready不生成许可。"""
import json
import time
from pathlib import Path

from daily_race_plan import NeedsReview
from legend_catalog_scroll import _digest
from legend_evidence_boundary import EvidenceBoundary, scope as evidence_scope, strict as strict_verify
from legend_catalog_return import _claim
from legend_checked_input import checked_tap, recheck_candidate
from legend_return_select import _select_target_once, MAX_CAPTURE_AGE_SECONDS


def select_named_legend(nav, handoff_file, *, expected_handoff, guard, wait_ready, final_guard,
                        ocr_saved_frame, recognize_image=None, clock=None, monotonic=None,
                        boundary=None):
    """guard必须来自原父Engine/原请求复核；不接受观察状态作为输入许可。"""
    if not all(callable(f) for f in (guard, wait_ready, final_guard, ocr_saved_frame)):
        raise NeedsReview("姓名选择缺少父任务接口")
    # 未显式给出边界时用本阶段自己的边界：仍按原字节复核，只是同一提交边界内不重复。
    boundary = boundary if boundary is not None else EvidenceBoundary()
    path = Path(handoff_file).resolve(strict=True)
    raw = path.read_bytes()
    handoff = json.loads(raw)
    bound = handoff.get("binding", {})
    observation = handoff.get("observation", {})
    cell = observation.get("target") or {}
    proof = cell.get("evidence") or {}
    if (handoff != expected_handoff or handoff.get("schema") != "legend_name_handoff/1"
            or handoff.get("status") != "ready" or bound.get("mode") != "name"
            or observation.get("requested_name") != bound.get("name")
            or observation.get("request_id") != bound.get("request_id")
            or observation.get("source_identity") != bound.get("source_identity")
            or cell.get("name") != bound.get("name") or cell.get("verified") is not True
            or proof.get("name") != bound.get("name") or proof.get("verified") is not True
            or any(handoff.get(k) is not False for k in
                   ("selected", "submitted", "can_select", "can_submit", "runnable"))
            or handoff["evidence"].get(proof.get("frame")) != proof.get("frame_sha256")):
        raise NeedsReview("姓名选择缺少原精确姓名观察绑定；ready不是许可")
    root = path.parent / "selection"
    binding = dict(schema="legend_name_select/1", mode="name", directory=str(root),
                   request_id=bound["request_id"], name=bound["name"],
                   request_file=bound["request_file"], request_sha256=bound["request_sha256"],
                   source_identity=bound["source_identity"], game_day=bound["game_day"],
                   handoff_file=str(path), handoff_sha256=_digest(path),
                   max_capture_age_seconds=MAX_CAPTURE_AGE_SECONDS)
    target = dict(schema="legend_name_target/1", mode="name", status="observed_target",
                  name_request_sha256=bound["request_sha256"], request_id=bound["request_id"],
                  source_identity=bound["source_identity"], name=bound["name"],
                  position=dict(row=cell["row"], column=cell["column"]),
                  frame=proof["frame"], frame_sha256=proof["frame_sha256"], box=proof["box"],
                  can_select=False, can_submit=False)
    # 独立锚点留在原姓名目录；删除选择子目录也不能重新开始一次点击。
    anchor = path.parent / "selection-binding.json"
    journal = root / "selection.json"
    anchor_raw = anchor.read_bytes() if anchor.exists() else None
    if anchor_raw is not None:
        if json.loads(anchor_raw) != binding or not journal.is_file():
            raise NeedsReview("姓名原选择日志缺失或绑定变化，不重建")
        needs_input = json.loads(journal.read_bytes()).get("status") == "observing"
    else:
        if root.exists():
            raise NeedsReview("姓名选择已有目录但父绑定缺失，不重建")
        needs_input = True
    if needs_input and not callable(getattr(nav, "tap_checked", None)):
        raise NeedsReview("姓名新选择缺少父Engine最终复核输入能力，保留原请求")

    def unchanged():
        if (path.read_bytes() != raw
                or not boundary.verify(handoff["evidence"])
                or (anchor_raw is not None and anchor.read_bytes() != anchor_raw)):
            raise NeedsReview("姓名原交接、请求或帧变化，不覆盖")

    def unchanged_strict():
        """提交点用：不参与边界去重，恒按当前原字节整份核对。"""
        if (path.read_bytes() != raw
                or not strict_verify(handoff["evidence"])
                or (anchor_raw is not None and anchor.read_bytes() != anchor_raw)):
            raise NeedsReview("姓名原交接、请求或帧变化，不覆盖")

    def ready():
        # 提交边界：等待前后各复核一次父许可，原字节证据在本边界内只核对一次。
        with evidence_scope(boundary):
            if guard() is not True:
                raise NeedsReview("姓名选择父Engine拒绝")
            wait_ready()
            if guard() is not True:
                raise NeedsReview("姓名选择等待后父Engine拒绝")
            unchanged()
        return True

    ready()
    if not anchor.exists():
        _claim(anchor, binding)
    anchor_raw = anchor.read_bytes()
    monotonic = monotonic or time.monotonic
    fresh = None
    dispatch_raw = (root / "dispatch.json").read_bytes() if (root / "dispatch.json").exists() else None

    class Navigation:
        def shot(self, destination):
            nonlocal fresh
            ready()
            dest = Path(destination).resolve()
            if dest.parent != root or dest.exists():
                raise NeedsReview("姓名截图不能越界或覆盖旧帧")
            started = monotonic()
            result = nav.shot(str(dest))
            if result is True and dest.name.startswith("candidate-"):
                fresh = dict(frame=str(dest), sha256=_digest(dest), started=started)
            return result

        def tap(self, x, y, wait):
            intent_raw = journal.read_bytes()
            def before_input():
                if journal.read_bytes() != intent_raw:
                    raise NeedsReview("姓名等待期间原选择意图变化")
                return self.check_input(x, y, wait, intent_raw)
            return checked_tap(nav, x, y, wait=wait, recheck=before_input)

        def check_input(self, x, y, wait, intent_raw):
            nonlocal dispatch_raw
            def final_ready(strict=False):
                # 最终父许可之后、原生输入之前：这里按当前原字节再全量核对一次。
                # strict=True 时不参与边界去重，使「原生输入前整份重读」不依赖调用深度。
                with evidence_scope(boundary):
                    if final_guard() is not True:
                        raise NeedsReview("姓名最终父Engine复核拒绝")
                    (unchanged_strict if strict else unchanged)()
                    if journal.read_bytes() != intent_raw:
                        raise NeedsReview("姓名最终复核期间意图变化")
                return True
            final_ready(strict=True)
            state = json.loads(journal.read_bytes())
            candidate = state.get("candidate", {})
            box = candidate.get("box", [])
            dispatch = root / "dispatch.json"
            if (state.get("binding") != binding or state.get("status") != "intent"
                    or state.get("target") != bound["name"] or candidate.get("name") != bound["name"]
                    or candidate.get("schema") != "legend_name_relocation/1"
                    or candidate.get("request_id") != bound["request_id"]
                    or candidate.get("source_identity") != bound["source_identity"]
                    or state.get("point") != [x, y] or wait != 4
                    or len(box) != 4 or [x, y] != [box[0]+box[2]/2, box[1]+box[3]/2]
                    or fresh is None or candidate.get("frame") != fresh["frame"]
                    or candidate.get("frame_sha256") != fresh["sha256"]
                    or _digest(fresh["frame"]) != fresh["sha256"]
                    or not dispatch.is_file()
                    or json.loads(dispatch.read_bytes()) != dict(binding=binding,point=[x,y],
                            outcome="unknown",candidate_sha256=fresh["sha256"])):
                raise NeedsReview("姓名派发必须绑定本次新帧、原姓名与已核卡框意图")
            if dispatch_raw is not None:
                raise NeedsReview("姓名已有派发，不重发")
            dispatch_raw = dispatch.read_bytes()
            # 纯OCR重算：同一提交边界内不再逐次整份哈希，边界末尾与点击前仍全量核对。
            with evidence_scope(boundary):
                recheck_candidate(target, candidate, mode="name", guard=final_ready,
                    ocr_saved_frame=ocr_saved_frame, recognize_image=recognize_image)
            final_ready(strict=True)
            if (dispatch.read_bytes() != dispatch_raw
                    or _digest(fresh["frame"]) != fresh["sha256"]):
                raise NeedsReview("姓名最终复核期间派发或新帧变化")
            if not 0 <= monotonic()-fresh["started"] <= MAX_CAPTURE_AGE_SECONDS:
                raise NeedsReview("父门禁等待后姓名候选帧过期")
            return True

    def guarded():
        ready()
        if dispatch_raw is not None and (root / "dispatch.json").read_bytes() != dispatch_raw:
            raise NeedsReview("姓名派发日志读中变化，不重建")
        return True

    selected = _select_target_once(Navigation(), root, binding=binding, target=target,
        original_unchanged=unchanged, original_unchanged_strict=unchanged_strict,
        guard=guarded, wait_ready=wait_ready,
        ocr_saved_frame=ocr_saved_frame, recognize_image=recognize_image,
        clock=clock, monotonic=monotonic, mode="name", boundary=boundary)
    guarded()
    return selected
