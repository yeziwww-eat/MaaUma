"""Read a finished isolated Moonlight NORMAL session and render its official WebUI offline."""

import argparse
from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid

from daily_batch_plan import DailyBatchJournal, MAX_JOURNAL_BYTES, STATE_FILENAME
from daily_normal_scope import DIFFICULTY, RACE, ROOT, SESSIONS, TASK, TICKET_PLAN, local_path
from daily_race_plan import NeedsReview, game_day
from feature_runtime import feature_status
from feature_state import read_feature_state
from legend_saved_ocr import SavedCatalogOCR

# `/` 现在是骨架新页；旧页留在 /index.html 供对照，这里跟正式入口走同一个文件。
PAGE = ROOT / "tools/webui/skeleton.html"


def require(condition, message):
    if not condition:
        raise NeedsReview(message)


def read_bytes(path, limit=MAX_JOURNAL_BYTES):
    with local_path(path).open("rb") as stream:
        data = stream.read(limit + 1)
    require(len(data) <= limit, f"验收工件超过读取上限：{path.name}")
    return data


def engine_finished(engine, day):
    require(type(engine["ts"]) in (int, float), "Engine 结束时间无效")
    finished = datetime.fromtimestamp(engine["ts"], tz=timezone.utc)
    require(game_day(finished) == day, "Engine 结束时已跨游戏日")
    return finished


def verify_resume(directory, day, engine, outcome, task, resume_result, plan, record):
    require(engine["ok"] is False and engine["script_rc"] == 79
            and engine["source"] == "调度:每日竞赛" and engine["tasks"] == []
            and engine.get("error_phase") == outcome.get("status") == "connection_pending"
            and outcome["ok"] is False and engine.get("recovery_error") is None
            and outcome.get("recovery_error") is None and task["inflight"] is True
            and task["enabled"] is True and type(task["max_retries"]) is int
            and task["max_retries"] == 0, "原 Engine 79 或 Scheduler 执行标记不符")
    match = re.fullmatch(r"resume-([0-9a-f]{12})-result\.json", resume_result.name)
    require(resume_result.parent == directory and match is not None,
            "续核回执必须是同一原隔离目录的 resume-<job>-result.json")
    job = match.group(1)
    saved = record(resume_result)
    operation = saved["operation_id"]
    require(job != engine["job_id"] and re.fullmatch(r"[0-9a-f]{32}", operation)
            and (saved["session"], saved["game_day"], saved["original_job"])
            == (directory.name, day, engine["job_id"]), "续核回执的会话、原作业或操作号不符")
    require(record(directory / f"resume-{job}.json") ==
            {"original_job": engine["job_id"], "operation_id": operation, "job": job},
            "续核派发标记与原作业、后继作业或操作号不符")
    resumed = saved["resume_engine"]
    _, count, after = plan
    require(saved["status"] == saved["phase"] == "completed"
            and all(type(saved[key]) is int for key in ("rc", "target_count", "tickets_after"))
            and (saved["rc"], saved["target_count"], saved["tickets_after"]) == (0, count, after)
            and resumed["job_id"] == job and resumed["ok"] is True and resumed["stopped"] is False
            and type(resumed["script_rc"]) is int and resumed["script_rc"] == 0
            and resumed["source"] == "隔离每日竞赛原批次结算续核" and resumed["tasks"] == [],
            "后继 Engine 未确认原单票首批完整结算" if count == 1 else "后继 Engine 未确认原双票批次完整结算")
    finished = engine_finished(resumed, day)
    require(finished > engine_finished(engine, day), "后继 Engine 结束时间须晚于原作业")
    return finished, job, operation


def verify_presubmit(directory, day, engine, outcome, task, runtime, scope, receipt, record, frame_sha):
    output = directory / "presubmit"
    require(receipt == output / "result.json", "报名之前恢复回执须为同一原隔离目录的 presubmit/result.json")
    require(receipt.is_file(), "缺少 presubmit/result.json，报名之前恢复可能尚在运行")
    saved = record(receipt)
    resumed = saved["engine"]
    job = resumed["job_id"]
    original_job, operation = saved["original_job"], saved["operation_id"]
    require((saved["session"], saved["game_day"], original_job) == (directory.name, day, engine["job_id"])
            and re.fullmatch(r"[0-9a-f]{12}", job) and job != original_job
            and re.fullmatch(r"[0-9a-f]{32}", operation), "报名之前恢复回执的会话、作业或操作号不符")
    require(saved["status"] == "completed" and type(saved["rc"]) is int and saved["rc"] == 0
            and resumed["ok"] is True and resumed["stopped"] is False
            and type(resumed["script_rc"]) is int and resumed["script_rc"] == 0
            and resumed["source"] == "隔离每日竞赛同会话报名之前恢复" and resumed["tasks"] == [],
            "报名之前恢复 Engine 未确认完整完成")
    require(engine["script_rc"] == 1 and engine["ok"] is False
            and engine["source"] == "调度:每日竞赛" and engine["tasks"] == []
            and type(engine["matched"]) is int and engine["matched"] == 0
            and outcome["ok"] is False and type(outcome["matched"]) is int and outcome["matched"] == 0
            and task["inflight"] is True and task["enabled"] is True
            and type(task["max_retries"]) is int and task["max_retries"] == 0
            and runtime == {"status": "not_initialized", "reason": "尚无本地运行记录", "counts": {}},
            "原作业未核实为账本初始化前的 rc1")
    finished = engine_finished(resumed, day)
    require(finished > engine_finished(engine, day), "报名之前恢复 Engine 完成时间须晚于原作业")
    require(record(output / "launch.json") == {"original_job": original_job, "operation_id": operation, "job": job},
            "报名之前恢复派发许可与原作业、操作号或恢复作业不符")

    evidence = local_path(directory / "evidence")
    day_dir = local_path(evidence / day)
    route = local_path(day_dir / operation)
    request = record(day_dir / "request.json")
    require(re.fullmatch(r"[0-9a-f]{64}", scope["catalog_sha256"]) and request == {
        "schema": "daily-navigation-request/1", "day": day, "race": RACE, "difficulty": DIFFICULTY,
        "operation_id": operation, "previous_operation_id": None, "phase": "navigation",
        "catalog_sha256": scope["catalog_sha256"],
    }, "报名之前恢复的原导航请求不符")
    checkpoint = route / "navigation.json"
    nav = record(checkpoint)
    require(nav == {"schema": "daily-navigation/1", "identity": "daily:" + operation, "day": day,
                    "difficulty": DIFFICULTY, "expected_page": "normal_scrolled", "tickets": 3,
                    "runner_verified": False, "selection_intent": False}
            and nav["runner_verified"] is False and nav["selection_intent"] is False,
            "原导航未停在首次滚动的报名之前检查点")
    loading = evidence / "loading.png"
    shots = set(route.glob("navigate_*.png"))
    original_items = {evidence: {day_dir, loading}, day_dir: {day_dir / "request.json", route},
                      route: shots | {checkpoint}}
    require(shots and all(set(path.iterdir()) == items for path, items in original_items.items())
            and presubmit_isolated(directory, output), "原会话存在额外派发、账本目录或原截图缺失")
    for shot in shots | {loading}:
        frame_sha(shot)
    return finished, job, request, original_items


def presubmit_isolated(directory, output):
    return (not os.path.lexists(directory / "state")
            and not any(directory.glob("resume-*.json"))
            and not any(directory.glob("second-*.json"))
            and set(output.glob("launch*.json")) == {output / "launch.json"})


def verify_presubmit_hub(evidence, record, ocr, frame_sha):
    preflight = evidence / "preflight"
    saved = record(preflight / "verified-hub.json")
    frame = Path(saved["frame"])
    require(frame.parent == preflight and frame.name in ("start.png", "hub.png"),
            "报名之前恢复起点帧不属于原预检目录")
    digest = frame_sha(frame)
    require(saved == {"frame": str(frame), "sha256": digest, "daily_tickets": 3, "daily_capacity": 3}
            and read_hub_frame(frame, ocr) == 3, "报名之前恢复起点原帧未核实为 3/3")
    return digest


def read_hub_frame(frame, ocr):
    from daily_race_entry_ocr import read_daily_hub_entry
    from daily_race_probe import read_daily_hub_tickets
    from daily_race_vision import identify

    require(identify(frame)["sid"] == "daily_hub", "原扣票凭证不是每日挑战大厅")
    read_daily_hub_entry(frame, ocr_saved_frame=ocr)
    # 起点帧、第二批大厅、赛后回读都按同一帧 1×/2×/3× 一致判据，单尺度 3× 不再采信。
    return read_daily_hub_tickets(frame, ocr)


def verify_second_result(directory, day, second_result, start_job, binding, record, *, completed,
                         dispatch_identity):
    match = re.fullmatch(r"second-([0-9a-f]{12})-result\.json", second_result.name)
    require(second_result.parent == directory and match is not None,
            "第二批回执必须是同一原隔离目录的 second-<job>-result.json")
    job = match.group(1)
    saved = record(second_result)
    engine = saved["second_engine"]
    require(all(saved[key] == value for key, value in binding.items())
            and type(saved["first_tickets_after"]) is int
            and saved["attempt"] == ("start" if job == start_job else "observe")
            and engine["job_id"] == job and engine["stopped"] is False
            and engine["source"] == "隔离每日竞赛同会话第二批" and engine["tasks"] == [],
            "第二批回执的会话、作业、归档、请求或操作号不符")
    require(record(directory / f"second-{job}.json") ==
            {**dispatch_identity, "job": job},
            "第二批派发标记与原作业、首批操作或第二批作业不符")
    rc = saved["rc"]
    require(type(rc) is int and type(engine["script_rc"]) is int and engine["script_rc"] == rc,
            "第二批回执和 Engine 退出码不符")
    if completed:
        require(rc == 0 and engine["ok"] is True and saved["status"] == saved["second_phase"] == "completed"
                and type(saved["second_tickets_after"]) is int and saved["second_tickets_after"] == 0,
                "第二批 Engine 未确认双票批次完整结算")
    else:
        phase = saved["second_phase"]
        after = saved["second_tickets_after"]
        require(rc in (2, 79) and engine["ok"] is False and saved["status"] == "needs_review"
                and ((phase in ("submitting", "result_saved") and after is None)
                     or (phase == "submitted" and type(after) is int and after == 0))
                and (rc != 79 or (engine.get("error_phase") == "connection_pending"
                                  and engine.get("recovery_error") is None)),
                "第二批原派发未记录可续核的提交阶段")
    return engine_finished(engine, day), job, rc


def verify_continuation(directory, day, resume_job, resume_finished, second_result, start_job, binding, record,
                        *, dispatch_identity, excluded=()):
    excluded = (*excluded, binding["original_job"], resume_job)
    require(re.fullmatch(r"[0-9a-f]{12}", start_job) and start_job not in excluded,
            "第二批起点作业身份不符")
    finished, job, rc = verify_second_result(directory, day, second_result, start_job, binding, record,
                                            completed=True, dispatch_identity=dispatch_identity)
    require(job not in excluded and finished > resume_finished,
            "第二批 Engine 作业身份或完成时序不符")
    start_rc = rc
    if job != start_job:
        start_finished, _, start_rc = verify_second_result(
            directory, day, directory / f"second-{start_job}-result.json", start_job, binding, record,
            completed=False, dispatch_identity=dispatch_identity)
        require(resume_finished < start_finished < finished, "第二批原派发与续核完成时序不符")
    return finished, job, {
        "session_id": binding["session"], "first_resume_job_id": resume_job, "first_resume_engine_script_rc": 0,
        "first_operation_id": binding["first_operation_id"], "second_start_job_id": start_job,
        "second_start_engine_script_rc": start_rc, "second_job_id": job, "second_engine_script_rc": rc,
        "second_operation_id": binding["second_operation_id"], "second_attempt": "start" if job == start_job else "observe",
    }


def verify_continuation_frames(continuation, report, original_job, first_batch, evidence, ocr, frame_sha,
                               *, parent_binding):
    name = continuation["hub_frame"]
    require(re.fullmatch(r"second-hub-[0-9a-f]{32}\.png", name), "第二批起点帧名不符")
    hub = evidence / name
    hub_sha = frame_sha(hub)
    require(continuation == {
        "session": report["session_id"], "original_job": original_job, "start_job": report["second_start_job_id"],
        "archive_sha256": report["first_archive_sha256"],
        "summary_sha256": first_batch["summary_frame_sha256"], "debit_sha256": first_batch["debit_frame_sha256"],
        "hub_frame": name, "hub_sha256": hub_sha, "tickets": 2, **parent_binding,
    } and type(continuation["tickets"]) is int, "第二批起点与首批归档、原帧或会话绑定不符")
    require(read_hub_frame(hub, ocr) == 2, "第二批起点大厅原帧未读到 2/3")
    return hub_sha


def verify_batch(run, plan, day, evidence, ocr, frame_sha):
    from daily_normal_layout import read_normal_summary

    before, count, after = plan
    require((run.day, run.race, run.difficulty, run.phase, run.batch, run.tickets_before,
             run.target_count, run.summary_count, run.tickets_after)
            == (day, RACE, DIFFICULTY, "completed", True, before, count, count, after),
            "原账本的游戏日、赛事、难度、票数或汇总阶段不符")
    summary, debit = (local_path(Path(ref)) for ref in (run.summary_evidence, run.debit_evidence))
    require(all(path.is_relative_to(evidence) and path.suffix.lower() == ".png"
                for path in (summary, debit)) and summary != debit, "原帧不属于同一隔离证据目录")
    summary_sha, debit_sha = frame_sha(summary), frame_sha(debit)
    require(summary_sha == run.summary_id, "原汇总帧摘要与账本不符")
    require(read_normal_summary(summary, ocr, count) == count, "原汇总帧场次不符")
    remaining = read_hub_frame(debit, ocr)
    require(remaining == after, "原大厅帧实读余票与账本不符")
    return {"operation_id": run.operation_id, "phase": run.phase, "tickets_before": before,
            "summary_count": count, "tickets_after": after, "hub_readback": f"{remaining}/3",
            "summary_frame_sha256": summary_sha, "debit_frame_sha256": debit_sha}


def verify_session(directory, day, resume_result=None, *, second_result=None, presubmit_result=None,
                   presubmit_settlement_result=None):
    """Reconcile the original result, optional continuation, and saved evidence."""
    presubmit_second = presubmit_settlement_result is not None
    require(second_result is None or resume_result is not None or presubmit_second,
            "第二批回执须同时指定首批 --resume-result 或 --presubmit-settlement-result")
    require(presubmit_result is None or resume_result is None, "报名之前恢复回执不能与续核回执一起使用")
    require(not presubmit_second or (presubmit_result is not None and second_result is not None
                                     and resume_result is None),
            "首批只结算回执须与 presubmit/result.json 和双票成功回执一起使用")
    records = {}
    frames = {}

    def record(path):
        raw = read_bytes(path)
        require(records.setdefault(path, raw) == raw, "验收期间原记录发生变化")
        return json.loads(raw, object_pairs_hook=DailyBatchJournal._object)

    def frame_sha(path):
        digest = hashlib.sha256(read_bytes(path, 8 * 1024 * 1024)).hexdigest()
        require(frames.setdefault(path, digest) == digest, "验收期间原帧发生变化")
        return digest

    result = record(directory / "result.json")
    session = record(directory / "session.json")
    engine, outcome = result["engine"], result["scheduler"]
    scope = session["scope"]
    require((scope["session"], scope["day"], session["task"], session["race"], session["difficulty"],
             session["tickets_before_count_after"]) ==
            (directory.name, day, TASK, RACE, DIFFICULTY, [list(plan) for plan in TICKET_PLAN]),
            "隔离会话身份、游戏日或原计划不符")
    require(re.fullmatch(r"[0-9a-f]{12}", session["job"])
            and engine["job_id"] == session["job"] and engine["stopped"] is False
            and type(engine["script_rc"]) is int, "原 Engine 作业身份或退出状态不符")
    if resume_result is None and presubmit_result is None:
        require(engine["ok"] is True and engine["script_rc"] == 0 and outcome["ok"] is True,
                "原 Engine 或 Scheduler 未确认结束")
        finished = engine_finished(engine, day)
        job = engine["job_id"]

    config = record(directory / "scheduler.json")
    settings = {TASK: config["settings"][TASK]}
    daily = settings[TASK]
    task, = (task for task in config["tasks"] if task["id"] == TASK)
    require(config["scheduler_enabled"] is False
            and task["next_run"] is None and task["last_result"] == outcome
            and daily["enabled"] is True and (daily["race"], daily["difficulty"]) == (RACE, DIFFICULTY),
            "隔离调度持久结果与会话回执不符")
    original_runtime = result["daily_race"]
    output = directory
    parent_binding = {}
    if presubmit_second:
        from dataclasses import asdict
        from daily_normal_e2e import presubmit_first_completion, presubmit_second_identity, second_parent_binding
        from daily_normal_scope import DailyNormalScope

        output = directory / "presubmit"
        require(presubmit_result == output / "result.json", "须传入同一会话的 presubmit/result.json")
        receipt_name = re.fullmatch(r"presubmit-settle-([0-9a-f]{12})-result\.json", presubmit_settlement_result.name)
        require(presubmit_settlement_result.parent == directory and receipt_name is not None,
                "首批只结算回执须为同一会话的 presubmit-settle-<job>-result.json")
        resume_job = receipt_name.group(1)
        source = record(presubmit_result)
        source_job = source["engine"]["job_id"]
        bound_scope = DailyNormalScope(**scope)
        require(bound_scope.directory == directory, "首批结算使用了其他会话目录")
        first_identity = presubmit_second_identity(bound_scope, source_job, source["operation_id"], engine["job_id"],
                                             resume_job)
        first_journal, saved_first, transition, finished, check_first_binding = presubmit_first_completion(
            bound_scope, first_identity, historical=True)
        parent_binding = second_parent_binding(first_identity)
        dispatch_identity = asdict(first_identity)
    elif presubmit_result is not None:
        finished, job, original_request, original_items = verify_presubmit(
            directory, day, engine, outcome, task, original_runtime, scope, presubmit_result, record, frame_sha)
        output = presubmit_result.parent
    elif resume_result is None:
        require(task["inflight"] is False, "原 Scheduler 执行标记尚未结束")
    else:
        resume_plan = TICKET_PLAN[0 if second_result is not None else 1]
        finished, resume_job, operation = verify_resume(
            directory, day, engine, outcome, task, resume_result, resume_plan, record)
        job = resume_job

    state = local_path(output / "state")
    evidence = local_path(output / "evidence")
    journal = DailyBatchJournal(local_path(state / STATE_FILENAME))
    local_path(journal.marker)
    local_path(journal.lock)
    journal._check_idle(allow_lock=False)
    require(not os.path.lexists(journal.path.with_name(journal.path.name + ".verified-result.json")),
            "隔离验收只接受原生账本")
    original = read_bytes(journal.path)
    marker = read_bytes(journal.marker, 64)
    identity = journal._identity()
    second, _ = journal._decode_record(original, identity)
    archives = list(evidence.glob("completed-*.json"))
    require(len(archives) == 1, "隔离证据中须有且只有一份首批原账本")
    first_record = read_bytes(archives[0])
    first, _ = journal._decode_record(first_record, identity)
    require(archives[0].name == f"completed-{first.operation_id}.json"
            and first.operation_id != second.operation_id, "原账本批次身份重复或不符")
    requests = local_path(evidence / day)
    first_request = requests / "request.json"
    second_request = requests / f"request-after-{first.operation_id}.json"
    for run, path, previous in ((first, first_request, None),
                                (second, second_request, first.operation_id)):
        request = record(path)
        expected = {"schema": "daily-navigation-request/1", "day": day, "race": RACE,
                    "difficulty": DIFFICULTY, "phase": "prepared", "operation_id": run.operation_id,
                    "previous_operation_id": previous, "catalog_sha256": scope["catalog_sha256"]}
        if path == second_request and second_result is not None:
            require(type(request.get("continuation")) is dict, "第二批请求缺少同会话续跑绑定")
            expected["continuation"] = request["continuation"]
        require(all(request[key] == value for key, value in expected.items())
                and ("continuation" in request) == ("continuation" in expected),
                "原续批请求链或目录绑定不符")

    if resume_result is None and presubmit_result is None:
        require(set(requests.glob("request*.json")) == {first_request, second_request},
                "连续双批须有原首批和次批两份请求")
    if presubmit_second:
        require(first == saved_first and set(requests.glob("request*.json")) == {first_request, second_request},
                "首批结算账本和第二批原请求不一致")
    elif presubmit_result is not None:
        require(record(first_request) == {**original_request, "phase": "prepared"}
                and set(requests.glob("request*.json")) == {first_request, second_request},
                "恢复后的双批请求与原导航请求不符")
    if resume_result is not None:
        progress = original_runtime["progress"]
        interrupted = first if second_result is not None else second
        require(operation == interrupted.operation_id
                and set(requests.glob("request*.json")) == {first_request, second_request}
                and re.fullmatch(r"[0-9a-f]{64}", scope["catalog_sha256"]),
                "续核操作号或原目录内双批请求链不符")
        require(original_runtime["status"] == "observed"
                and original_runtime["unresolved"] == 1
                and original_runtime["calendar"]["relation"] == "current"
                and any(original_runtime["counts"] == {phase: 1}
                        for phase in ("submitting", "submitted", "result_saved"))
                and (progress["game_day"], progress["race"], progress["difficulty"], progress["target_count"])
                == (day, RACE, DIFFICULTY, resume_plan[1]), "原作业回执未记录待核的相应批次")

    continuation = {}
    if second_result is not None:
        binding = {
            "session": directory.name, "game_day": day, "original_job": engine["job_id"],
            "first_operation_id": first.operation_id, "catalog_sha256": scope["catalog_sha256"],
            "archive": str(archives[0]), "request": str(second_request), "first_tickets_after": TICKET_PLAN[0][2],
            "second_operation_id": second.operation_id, **parent_binding,
        }
        if not presubmit_second:
            dispatch_identity = {"original_job": engine["job_id"], "operation_id": first.operation_id}
        finished, job, continuation = verify_continuation(
            output, day, resume_job, finished, second_result, request["continuation"]["start_job"], binding, record,
            dispatch_identity=dispatch_identity, excluded=(source_job,) if presubmit_second else ())
        continuation.update(first_archive_sha256=hashlib.sha256(first_record).hexdigest(),
                            native_journal_sha256=hashlib.sha256(original).hexdigest())

    runtime = read_feature_state(state, TASK, now=finished)
    require(runtime.get("status") == "observed" and runtime.get("counts") == {"completed": 1}
            and runtime.get("calendar", {}).get("relation") == "current"
            and journal.load() == second, "D8 完成读回与原账本投影不一致")
    if resume_result is None and presubmit_result is None:
        require(json.dumps(runtime, sort_keys=True) == json.dumps(original_runtime, sort_keys=True),
                "result.json 的 D8 读回与原账本投影不一致")
    ocr = SavedCatalogOCR(ROOT / "MaaUma/assets/resource").ocr_saved_frame
    first_frames = first_journal.evidence_dir if presubmit_second else evidence
    batches = [verify_batch(run, plan, day, frames_dir, ocr, frame_sha)
               for run, plan, frames_dir in zip((first, second), TICKET_PLAN, (first_frames, evidence), strict=True)]
    require(len({batch[key] for batch in batches for key in
                 ("summary_frame_sha256", "debit_frame_sha256")}) == 4, "两批证据帧摘要重复")
    if second_result is not None:
        continuation["second_hub_frame_sha256"] = verify_continuation_frames(
            request["continuation"], continuation, engine["job_id"], batches[0], evidence, ocr, frame_sha,
            parent_binding=parent_binding)
    presubmit = {}
    if presubmit_second:
        from daily_normal_layout import verify_normal_single_result_transition

        transition_sha = frame_sha(transition)
        require(transition_sha not in {batch[key] for batch in batches for key in
                                      ("summary_frame_sha256", "debit_frame_sha256")},
                "原首批过渡帧不能作为任一批汇总或扣票凭证")
        verify_normal_single_result_transition(str(transition), ocr)
        presubmit = {
            "presubmit_job_id": source_job, "presubmit_engine_script_rc": 2,
            "presubmit_settlement_job_id": resume_job, "presubmit_settlement_engine_script_rc": 0,
            "presubmit_operation_id": first.operation_id, "presubmit_source_sha256": first_identity.archive_sha256,
            "presubmit_transition_sha256": transition_sha,
            "presubmit_hub_frame_sha256": verify_presubmit_hub(evidence, record, ocr, frame_sha),
        }
        check_first_binding()
        require(presubmit_isolated(directory, output), "验收期间原会话或恢复派发工件发生变化")
    elif presubmit_result is not None:
        presubmit = {
            "session_id": directory.name, "presubmit_job_id": job, "presubmit_engine_script_rc": 0,
            "presubmit_operation_id": first.operation_id,
            "presubmit_hub_frame_sha256": verify_presubmit_hub(evidence, record, ocr, frame_sha),
            "first_archive_sha256": hashlib.sha256(first_record).hexdigest(),
            "native_journal_sha256": hashlib.sha256(original).hexdigest(),
        }
        require(presubmit_isolated(directory, output)
                and all(set(path.iterdir()) == items for path, items in original_items.items()),
                "验收期间原会话或恢复派发工件发生变化")
    for path in frames:
        frame_sha(path)
    require(read_bytes(journal.path) == original and read_bytes(journal.marker, 64) == marker
            and read_bytes(archives[0]) == first_record and journal.load() == second
            and all(read_bytes(path) == raw for path, raw in records.items())
            and set(evidence.glob("completed-*.json")) == set(archives)
            and ((resume_result is None and presubmit_result is None)
                 or set(requests.glob("request*.json")) == {first_request, second_request}),
            "验收期间原工件发生变化")

    feature, = (row for row in feature_status(settings) if row["id"] == TASK)
    feature["runtime"] = runtime
    payload = {"status": "idle", "sched": {"running": False, "settings": settings, "features": [feature]}}
    report = {"game_day": day, "job_id": job, "engine_script_rc": 0,
              "scheduler_ok": outcome["ok"], "as_of": finished.isoformat(), "batches": batches,
              "settlement_ticket_readback": batches[-1]["hub_readback"]}
    if resume_result is None and presubmit_result is None:
        report.update(session_id=directory.name, evidence_mode="run_once",
                      first_archive_sha256=hashlib.sha256(first_record).hexdigest(),
                      native_journal_sha256=hashlib.sha256(original).hexdigest(),
                      native_marker_sha256=hashlib.sha256(marker).hexdigest(),
                      run_once_sha256={path.relative_to(directory).as_posix(): hashlib.sha256(records[path]).hexdigest()
                                       for path in (directory / "session.json", directory / "result.json",
                                                    directory / "scheduler.json", first_request, second_request)})
    if resume_result is not None or presubmit_result is not None:
        report.update(original_job_id=engine["job_id"], original_engine_script_rc=engine["script_rc"],
                      original_scheduler_inflight=task["inflight"])
    if presubmit_result is not None:
        report.update(presubmit)
    if second_result is not None:
        report.update(continuation)
    elif resume_result is not None:
        report.update(resume_job_id=resume_job, resume_operation_id=operation)
    return payload, report


class RecordDOM(HTMLParser):
    """收下 reveal 留下的那条记录：可见性判定 + 锚点当时的文字。

    reveal 把两者写进 body 末尾一个带 ``data-offline-visible`` 的自包含节点；不带这个属性的
    元素一律不看，所以这里不绑死新页的 id/类名，换锚点只改 reveal 一处。
    """

    def __init__(self):
        super().__init__()
        self.reading = False
        self.records = []
        self.visible = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if "data-offline-visible" in values:
            self.visible = values["data-offline-visible"] == "true"
            self.reading = True

    def handle_endtag(self, tag):
        if self.reading:
            self.reading = False

    def handle_data(self, data):
        if self.reading:
            self.records.append(data)


def offline_state(payload):
    """把只喂正文的 payload 补成新页契约要求的形状。

    payload 原先只供旧页那张卡片用（features/settings 两样就够）。现在的入口页是骨架新页，
    它的 ``checkState`` 还要 ``pending/waiting/tasks/metrics/current``，``checkSettings`` 还要
    ``settings.notify`` —— 缺一样就整页停在「契约不符」，比旧页更早挡住。这里只**补缺**：
    取值的仍然只有原 payload，任务行由已有的 features 投影而来（label 都是真实 feature_status 的）。
    """
    state = json.loads(json.dumps(payload, allow_nan=False))
    sched = state.setdefault("sched", {})
    for key in ("pending", "waiting"):
        sched.setdefault(key, [])
    sched.setdefault("current", None)
    state.setdefault("current", None)
    state.setdefault("metrics", {})
    settings = sched.setdefault("settings", {})
    settings.setdefault("notify", {"enabled": False})
    tasks = sched.setdefault("tasks", [])
    if not tasks:
        for feature in sched.get("features", []):
            tasks.append({"id": feature["id"], "label": feature.get("label", feature["id"]),
                          "enabled": bool(feature.get("configured_enabled")),
                          "runnable": bool(feature.get("runnable")),
                          "next_run": None, "blocked_reason": None,
                          "settings": settings.get(feature["id"], {})})
    return state


def verify_browser(payload, browser):
    """Load the original document and boot script using a disconnected Chrome profile."""
    page = PAGE.read_text(encoding="utf-8")
    require(page.count("<head>") == page.count("</body>") == 1, "正式页面入口结构已变化")
    state = json.dumps(offline_state(payload), ensure_ascii=True,
                       allow_nan=False).replace("<", "\\u003c")
    # 页内 vendor/ 是相对路径：script-src/style-src 必须留 file:，否则内联 CSP 会把 UMD 全挡掉；
    # 'unsafe-eval' 是 Vue 运行时编译模板要的（new Function），缺了页面连挂载都到不了。
    offline = f"""<meta http-equiv="Content-Security-Policy"
      content="default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval' file:; style-src 'unsafe-inline' file:; img-src data: file:; connect-src 'none'; form-action 'none'; base-uri 'none'">
    <script>
      (() => {{
        const state = {state};
        window.fetch = async (path, options = {{}}) => {{
          if ((options.method ?? 'GET') === 'GET') {{
            if (path === '/api/state') return Response.json(state);
            if (path === '/api/settings') return Response.json({{ok: true, settings: state.sched.settings}});
          }}
          return Response.json({{error: '离线只读'}}, {{status: 403}});
        }};
      }})();
    </script>"""
    # 新页没有全局 switchTab、也没有 #featureReadiness：点窄轨上的「设置」换视图，锚点取稳定的
    # main.cols（aside.right 里的页会整体换掉，挂在它上面会被 Vue 重渲染带走）。
    # 设置页要等 /api/settings 回来才有内容，所以轮询到它独有的说明句出现再落记录，上限 800ms
    # （总览页也有 .savebar，光看那个会抄到旧视图）。
    # 记录节点是自包含的：锚点有嵌套子元素，按起止标签截取会在第一个 </nav> 就断，所以把锚点
    # 当时的 innerText 和可见性抄进 body 末尾一个空了才写、写完就带走的新节点，解析侧只认它。
    reveal = """<script>
      document.addEventListener('DOMContentLoaded', () => {
        const nav = [...document.querySelectorAll('.rail .nav')]
          .find((b) => b.textContent.trim() === '设置');
        if (nav) nav.click();
        const started = Date.now();
        const settle = () => {
          const anchor = document.querySelector('main.cols');
          // 总览页也有 .savebar，光看它会拿旧视图；认设置页独有的说明句。
          const lead = document.querySelector('.right .page .page-lead');
          const ready = lead && lead.textContent.includes('改动只记在草稿里');
          if ((!anchor || !ready) && Date.now() - started < 800) return setTimeout(settle, 20);
          if (!anchor) return;
          const record = document.createElement('div');
          record.id = 'offline-record';
          record.setAttribute('data-offline-visible',
                              String(anchor.checkVisibility({visibilityProperty: true})));
          record.textContent = anchor.innerText;
          document.body.appendChild(record);
          anchor.scrollIntoView();
        };
        settle();
      });
    </script>"""
    page = page.replace("<head>", "<head>\n" + offline).replace("</body>", reveal + "\n</body>")
    # 必须用目录（页面、独立 Chrome profile、stdout/stderr 都在里面，还要当 cwd）。
    # TemporaryDirectory 建的目录在沙箱里恒 0o700、不可写不可删；改成工作区 _debug 下
    # uuid 唯一目录 + 普通 mkdir（不传 mode），finally 只 rmtree（忽略错误，不吞业务异常）。
    root = ROOT / "_debug" / f"daily-normal-browser-{uuid.uuid4().hex}"
    root.mkdir(parents=True)
    try:
        document = root / PAGE.name
        document.write_text(page, encoding="utf-8")
        # 相对引用的 vendor/ 得跟着页面一起落地，否则 file: 下脚本样式全 404。
        shutil.copytree(PAGE.parent / "vendor", root / "vendor")
        command = [str(Path(browser).resolve(strict=True)), "--headless", "--dump-dom",
                   "--virtual-time-budget=1000", "--disable-background-networking",
                   "--disable-component-update", "--disable-sync", "--no-first-run",
                   "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND",
                   "--window-size=1440,1000", f"--user-data-dir={root / 'profile'}", document.as_uri()]
        stdout, stderr = root / "dom.html", root / "chrome.log"
        with stdout.open("wb") as output, stderr.open("wb") as errors:
            proc = subprocess.run(command, cwd=root, stdout=output, stderr=errors, timeout=40)
        if proc.returncode:
            raise NeedsReview(f"Chrome 离线渲染退出码 {proc.returncode}。"
                              + stderr.read_text(encoding="utf-8", errors="replace")[-600:])
        dom = RecordDOM()
        dom.feed(stdout.read_text(encoding="utf-8"))
    finally:
        shutil.rmtree(root, True)
    text = "".join(dom.records).strip()
    # 新页不再拼「每日竞赛：…」那种长句，断言改成页面真会输出的三样：任务（由 payload
    # 的 features 投影而来，证明状态真进了渲染）、设置视图的说明（证明按设置渲染）、保存键
    # （证明 /api/settings 的草稿装载成功，而不是停在读取失败）。
    feature = payload["sched"]["features"][0]
    require(dom.visible and all(fragment in text for fragment in (
        feature.get("label", feature["id"]), "改动只记在草稿里，保存时只提交动过的字段",
        "保存改动", "每日刷新小时")), "Chrome 未在正式页面渲染预期的每日竞赛记录与设置视图")
    return {"chrome_rc": proc.returncode, "selector": "main.cols", "text": text}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--result", type=Path, required=True, help="原隔离会话的 result.json")
    parser.add_argument("--resume-result", type=Path, metavar="PATH",
                        help="同目录内成功的 resume-<job>-result.json，配合 --second-result 时传首批回执")
    parser.add_argument("--second-result", type=Path, metavar="PATH",
                        help="首批续核后的同会话 second-<job>-result.json，须完整结清第二批")
    parser.add_argument("--presubmit-result", type=Path, metavar="PATH",
                        help="同目录内 --retry-presubmit 生成的 presubmit/result.json")
    parser.add_argument("--presubmit-settlement-result", type=Path, metavar="PATH",
                        help="--settle-presubmit 实际结清首批的成功回执，须同时传第二批成功回执")
    parser.add_argument("--game-day", required=True)
    parser.add_argument("--browser", type=Path, required=True, help="本机离线 Chrome 可执行文件")
    args = parser.parse_args()
    try:
        path = local_path(Path(os.path.abspath(args.result)))
        require(path.name == "result.json" and path.parent.parent == SESSIONS
                and re.fullmatch(r"[0-9a-f]{32}", path.parent.name),
                "必须指定同一原隔离目录的 result.json")
        resume_result = Path(os.path.abspath(args.resume_result)) if args.resume_result is not None else None
        second_result = Path(os.path.abspath(args.second_result)) if args.second_result is not None else None
        presubmit_result = Path(os.path.abspath(args.presubmit_result)) if args.presubmit_result is not None else None
        presubmit_settlement_result = (Path(os.path.abspath(args.presubmit_settlement_result))
                                       if args.presubmit_settlement_result is not None else None)
        payload, report = verify_session(path.parent, args.game_day, resume_result, second_result=second_result,
                                         presubmit_result=presubmit_result,
                                         presubmit_settlement_result=presubmit_settlement_result)
        report["browser"] = verify_browser(payload, args.browser)
        print(json.dumps({"mode": "isolated_session_offline_browser", **report}, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError, OverflowError, subprocess.TimeoutExpired) as exc:
        print(f"每日竞赛浏览器验收待核：{exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
