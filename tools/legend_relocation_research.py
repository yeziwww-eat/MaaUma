"""原目录目标的单帧研究入口；借用父Engine许可，只截图和读取保存帧。"""
import json
import os
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from daily_device_source import read_device_source
from daily_race_plan import NeedsReview, game_day
from task_input_gate import wait_ready as parent_wait_ready
from task_click_chain import _write_journal
from legend_catalog_research import _permit_environment, _paused, _source
from legend_catalog_handoff import prepare_catalog_target
from legend_target_relocation import read_relocated_target


def observe_target_frame(nav, research_directory, directory, *, request_id, observation_id,
                         expected_protected, read_protected, read_settings, guard,
                         ocr_saved_frame, recognize_image=None,
                         read_current_source=read_device_source,
                         wait_ready=parent_wait_ready, clock=None):
    """已完成复调返回历史观察；不生成当前点击许可，不自动滚动寻找目标。"""
    if (any(type(v) is not str or not v.strip() for v in (request_id,observation_id))
            or type(expected_protected) is not dict or not expected_protected
            or not all(callable(f) for f in (guard,read_protected,read_settings,
                        ocr_saved_frame,read_current_source,wait_ready))
            or recognize_image is not None and not callable(recognize_image)):
        raise NeedsReview("重新定位缺少原请求或父接口")
    root=Path(research_directory).resolve()
    directory=Path(directory).resolve()
    if directory==root or root.is_relative_to(directory) or directory.is_relative_to(root):
        raise NeedsReview("重新定位证据目录须与原目录采集分离")
    paths=[root/"request.json",root/"capture/capture.json",root/"target.json"]
    originals={str(p):p.read_bytes() for p in paths}
    request=json.loads(originals[str(paths[0])])
    if (request.get("schema")!="legend_catalog_research/1" or request.get("request_id")!=request_id
            or request.get("directory")!=str(root) or request.get("protected")!=expected_protected
            or sha256(json.dumps(request.get("source"),sort_keys=True,ensure_ascii=False).encode()).hexdigest()
                !=request.get("source_identity")):
        raise NeedsReview("重新定位原采集请求或来源不符")
    def handoff_guard():
        if guard() is not True:
            raise NeedsReview("重新定位父许可拒绝")
        if any(Path(p).read_bytes()!=raw for p,raw in originals.items()):
            raise NeedsReview("重新定位原证据变化")
        return True

    capture=json.loads(originals[str(paths[1])])
    source_frames=[(Path(page["frame"]),page["sha256"]) for page in capture["pages"]+capture["bottom"]]
    binding=dict(schema="legend_relocation_research/1",request_id=request_id,observation_id=observation_id,
        source_identity=request["source_identity"],game_day=request["game_day"],directory=str(directory),
        originals={p:sha256(raw).hexdigest() for p,raw in originals.items()})
    journal=directory/"observation.json"
    frame=directory/"frame.png"
    if journal.exists():
        receipt=journal.read_bytes()
        state=json.loads(receipt)
        if state.get("binding")!=binding:raise NeedsReview("重新定位只允许原观察身份恢复")
        if state.get("phase") not in ("captured","observed"):
            raise NeedsReview("原截图回执未核实，不重拍或覆盖")
        if state.get("frame")!=str(frame) or sha256(frame.read_bytes()).hexdigest()!=state.get("frame_sha256"):
            raise NeedsReview("重新定位截图变化")
        if state["phase"]=="observed":
            result=state.get("result",{})
            if (result.get("request_id")!=request_id or result.get("source_identity")!=request["source_identity"]
                    or result.get("frame_sha256")!=state["frame_sha256"] or result.get("frame")!=str(frame)
                    or any(result.get(k) is not False for k in ("can_select","can_skip","can_submit","current_frame_verified"))):
                raise NeedsReview("重新定位回执归属或权限不符")
    else:
        if directory.exists() and any(directory.iterdir()):
            raise NeedsReview("重新定位日志缺失但已有证据，不重建")
        state=dict(binding=binding,phase="new")
    clock=clock or (lambda:datetime.now(timezone.utc))
    if state["phase"]!="observed":
        env=_permit_environment()
    def parent_ready():
        if guard() is not True or _permit_environment()!=env:
            raise NeedsReview("重新定位父许可拒绝或变化")
    def local_ready():
        parent_ready()
        _paused(read_settings())
        if read_protected()!=expected_protected or game_day(clock())!=request["game_day"]:
            raise NeedsReview("重新定位保护基线或游戏日变化")
        parent_ready()
    def ready():
        local_ready()
        wait_ready()
        local_ready()
        actual=_source(read_current_source(),env["MAAUMA_LOADING_ADDRESS"])
        local_ready()
        if actual!=request["source"]:raise NeedsReview("重新定位设备来源变化")
        handoff_guard()
        try:
            if any(sha256(path.read_bytes()).hexdigest()!=digest for path,digest in source_frames):
                raise NeedsReview("重新定位原采集帧变化")
        except OSError as exc:
            raise NeedsReview("重新定位原采集帧缺失") from exc
        if state["phase"] in ("captured","observed") and sha256(frame.read_bytes()).hexdigest()!=state["frame_sha256"]:
            raise NeedsReview("重新定位保存帧变化")
        return True
    def save():_write_journal(journal,state)
    # 旧交接即使命中缓存也须沿原采集帧重算，完成回执同样经过此检查。
    handoff=prepare_catalog_target(
        root, request_id=request_id, source_identity=request["source_identity"],
        guard=handoff_guard if state["phase"]=="observed" else ready,
        ocr_saved_frame=ocr_saved_frame, recognize_image=recognize_image)
    if handoff["status"]!="observed_target":
        raise NeedsReview("全阴性观察没有可重新定位目标")
    target=handoff["target"]
    if state["phase"]=="observed":
        if journal.read_bytes()!=receipt or sha256(frame.read_bytes()).hexdigest()!=state["frame_sha256"]:
            raise NeedsReview("重新定位历史回执或截图在复核期间变化")
        return state
    ready()
    if state["phase"]=="new":
        directory.mkdir(parents=True,exist_ok=True)
        # 独占初始化，先保存截图请求；不覆盖并发/未决观察。
        with journal.open("x",encoding="utf8") as f:
            state.update(phase="capture_intent",frame=str(frame),capture_started_at=clock().isoformat())
            json.dump(state,f,ensure_ascii=False);f.flush();os.fsync(f.fileno())
        ready()
        if frame.exists():raise NeedsReview("重新定位截图路径已有证据")
        if nav.shot(str(frame)) is not True:raise NeedsReview("重新定位截图失败")
        ready()
        state.update(phase="captured",frame_sha256=sha256(frame.read_bytes()).hexdigest(),
                     capture_finished_at=clock().isoformat())
        save()
    result=read_relocated_target(target,frame,request_id=request_id,source_identity=request["source_identity"],
        guard=ready,ocr_saved_frame=ocr_saved_frame,recognize_image=recognize_image)
    ready()
    state.update(phase="observed",result=result,observed_at=clock().isoformat(),
                 historical_account_verified=False,can_select=False,can_skip=False,can_submit=False)
    save()
    return state
