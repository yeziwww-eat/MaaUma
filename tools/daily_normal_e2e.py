"""Run, recover, settle, continue or read back an isolated Moonlight NORMAL test."""
import argparse
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import threading
import time
import uuid

import daily_normal_scope as daily
from daily_batch_plan import DailyBatchJournal, MAX_JOURNAL_BYTES, STATE_FILENAME
from daily_difficulty_catalog import catalog_digest
from daily_race_plan import NeedsReview, game_day
from daily_device_source import read_device_source, require_catalog_source
from daily_normal_layout import read_normal_summary, verify_normal_single_result_transition
from daily_race_control_ocr import SETTLEMENT_CONTROLS
from story_catalog_ocr import line_text
from daily_race_entry_ocr import read_daily_hub_entry
from daily_race_probe import read_daily_hub_tickets
from daily_race_run import archive_normal_first, execute_isolated, navigation_request, run_daily_race
from daily_race_vision import identify
from daily_race_settle import DailyRaceSettlement
from daily_verified_import import present, sidecar
import device
from task_input_gate import TaskInputGateError, wait_ready
from task_loading_monitor import GameConnectionPending

# server.py supports direct script imports from the repository root.
if str(daily.ROOT) not in sys.path:
    sys.path.insert(0, str(daily.ROOT))
from webui import server, scheduler


RESUME_SCRIPT = Path(__file__).resolve()
SETTLEMENT_SOURCE = "隔离每日竞赛原首批只结算"
RESUME_SWITCH = "--engine-owned-resume"
SECOND_SWITCH = "--engine-owned-second"
PRESUBMIT_SWITCH = "--engine-owned-presubmit"
PRESUBMIT_SETTLE_SWITCH = "--engine-owned-presubmit-settle"
BROWSER_SETTINGS_BINDING = "browser-settings-binding.json"
# 报名之前恢复作业退出后，由 e2e 自己落的两份观察产物（本文件读写，server.py 不知道它们）。
POST_EXIT_OBSERVATION = "post-exit-observation.json"
POST_EXIT_LEASE = "post-exit-lease.json"
POST_EXIT_ARCHIVE_CHECK = "archive_verified"
# 报名之前恢复是同一会话唯一一次正式重投（require_unused_presubmit 独占 presubmit 目录）。
PRESUBMIT_FORMAL_RETRY_COUNT = 1
CHINA = timezone(timedelta(hours=8))


def require_production_paused():
    path = daily.ROOT / "tools" / "webui" / "scheduler.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    tasks = [task for task in saved["tasks"] if task["id"] == daily.TASK]
    if (saved.get("scheduler_enabled") is not False or len(tasks) != 1
            or tasks[0].get("inflight") is not False):
        raise NeedsReview("生产调度需明确暂停且每日任务无未决派发")


def require_production_idle():
    require_production_paused()
    journal = DailyBatchJournal(daily.ROOT / "tools" / "webui" / "state" / STATE_FILENAME)
    original = journal.load()
    if original is not None and original.phase not in ("completed", "cancelled"):
        raise NeedsReview("生产每日原批次尚未结清")


def create_scope(*, day, address, catalog, device_config, saved_browser_settings=None):
    if day != daily.current_day():
        raise NeedsReview("显式游戏日与此刻游戏日不符")
    require_production_idle()
    address = daily.validate_adb_address(address)
    config = device.load_runtime_config(config_path=device_config)
    if config.instance_index != 1 or config.adb_address not in (None, address):
        raise NeedsReview("设备配置须绑定实例 1 与原取证地址")
    path = Path(catalog).resolve(strict=True)
    catalog_sha = catalog_digest(daily.checked_catalog(path, day))
    saved = None
    if saved_browser_settings is not None:
        saved = read_saved_browser_settings(saved_browser_settings, day=day, catalog=path,
                                            catalog_sha=catalog_sha)
    config = replace(config, adb_address=address)
    data = json.dumps({"schema_version": 1, **asdict(config)}, default=str).encode("utf-8")
    scope = daily.DailyNormalScope(uuid.uuid4().hex, day, address, str(path), catalog_sha,
                                   hashlib.sha256(data).hexdigest())
    # Windows 上 0o700 建出的目录连创建它的受限工作进程都读不回（实测 WinError 5），
    # 那里省略 mode 沿用父目录的默认 Windows 继承 ACL；POSIX 仍排他建 0700。
    # 只作用于本次新建，既有目录的权限一律不重写。
    if os.name == "nt":
        scope.directory.mkdir(parents=True, exist_ok=False)
    else:
        scope.directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    with scope.device_file.open("xb") as out:
        out.write(data)
    if saved is not None:
        snapshot, binding = saved
        with scope.settings_path.open("xb") as out:
            out.write(snapshot)
        write_record(scope.directory / BROWSER_SETTINGS_BINDING, binding)
    return scope, config


def read_bytes(path):
    with daily.local_path(path).open("rb") as stream:
        raw = stream.read(MAX_JOURNAL_BYTES + 1)
    if len(raw) > MAX_JOURNAL_BYTES:
        raise NeedsReview("隔离记录超过读取上限")
    return raw


def read_record(path):
    return json.loads(read_bytes(path).decode("utf-8"), object_pairs_hook=DailyBatchJournal._object)


def write_record(path, record):
    output = json.dumps(record, ensure_ascii=False, indent=2)
    with daily.local_path(path).open("x", encoding="utf-8") as out:
        out.write(output)
        out.flush()
        os.fsync(out.fileno())
    return output


def read_saved_browser_settings(path, *, day, catalog, catalog_sha):
    path = daily.local_path(Path(os.path.abspath(path)))
    if path.suffix != ".json" or not path.is_relative_to(daily.ROOT):
        raise NeedsReview("浏览器设置须为本项目隔离 Scheduler 保存的 JSON 快照")
    production = daily.ROOT / "tools" / "webui" / "scheduler.json"
    if path.samefile(production):
        raise NeedsReview("不能使用生产调度配置作为浏览器快照")
    binding = read_record(path.with_suffix(".binding.json"))
    raw = read_bytes(path)
    checked_browser_snapshot(raw, binding, day=day, catalog=catalog, catalog_sha=catalog_sha)
    return raw, binding


def checked_browser_snapshot(raw, binding, *, day, catalog, catalog_sha):
    from daily_race_settings import normalize_daily_settings

    expected = {"schema": "daily-normal-browser-settings/1", "game_day": day,
                "catalog_file": str(catalog), "catalog_sha256": catalog_sha,
                "settings_sha256": hashlib.sha256(raw).hexdigest()}
    if binding != expected:
        raise NeedsReview("浏览器设置与保存时的目录、游戏日或快照摘要不符")
    saved = json.loads(raw.decode("utf-8"), object_pairs_hook=DailyBatchJournal._object)
    selected = daily.checked_settings(saved["settings"])
    normalized = normalize_daily_settings(selected)[daily.TASK]
    baseline, _ = scheduler._normalize_config({})
    if normalized["character_mode"] or normalized["character_name"]:
        raise NeedsReview("月光赏 NORMAL 试验须沿用默认参赛角色设置")
    baseline["settings"][daily.TASK] = normalized
    if json.dumps(saved, sort_keys=True) != json.dumps(baseline, sort_keys=True):
        raise NeedsReview("浏览器设置须来自全新隔离调度，且仅保存月光赏 NORMAL 设置")
    return normalized


class ResumeJournal(DailyBatchJournal):
    """Pin one native NORMAL operation and allow only settlement transitions."""

    def __init__(self, scope, resume, *, historical, check_binding=None, output=None, second=False):
        state_dir = scope.state_dir if output is None else output.state_dir
        super().__init__(daily.local_path(state_dir / STATE_FILENAME))
        self.evidence_dir = (scope.evidence_dir if output is None else
                             output.evidence_dir if second else output.settlement_dir)
        self.fresh_frames = {} if output is not None and not second else None
        self.scope = scope
        self.resume = resume
        self.historical = historical
        self.check_binding = check_binding
        self.instance = self._identity()

    @property
    def controls(self):
        return daily.local_path(self.evidence_dir /
                                f"settlement-controls-{self.resume.operation_id}" / "intent.json")

    def _identity(self):
        daily.local_path(self.marker)
        return super()._identity()

    def check_run(self, run):
        if (run is None or (run.operation_id, run.day, run.race, run.difficulty, run.batch) !=
                (self.resume.operation_id, self.scope.day, daily.RACE, daily.DIFFICULTY, True)
                or (run.tickets_before, run.target_count) not in ((3, 1), (2, 2))
                or run.phase not in ("submitting", "submitted", "result_saved", "completed")):
            raise NeedsReview("原 NORMAL 操作身份或可续结算阶段不符")
        if self.fresh_frames is not None and (not run.is_partial_normal() or run.phase == "submitted"):
            raise NeedsReview("原账本不是待核的 3 票首批单场")
        return run

    def load(self, *, allow_lock=False):
        self.scope.check(require_current=not self.historical)
        daily.local_path(self.path)
        daily.local_path(self.lock)
        if present(sidecar(self.path)) or self._identity() != self.instance:
            raise NeedsReview("原账本身份变化或存在导入旁路")
        if self.check_binding is not None:
            self.check_binding()
        return self.check_run(super().load(allow_lock=allow_lock))

    def save(self, run, *, expected, before_commit=None):
        if self.historical or expected is None or self.load() != expected:
            raise NeedsReview("原批次已变化或只允许读回")
        self.check_run(run)
        if not self.allows_transition(expected, run):
            raise NeedsReview("续核只允许保存原汇总或核对原扣票")
        def check_commit():
            wait_ready()
            self.scope.check()
            if present(sidecar(self.path)) or self._identity() != self.instance:
                raise NeedsReview("原账本身份在续核期间变化")
            if before_commit is not None:
                before_commit()
            if self.check_binding is not None:
                self.check_binding()
            if self.fresh_frames is not None:
                evidence = run.debit_evidence if run.phase == "completed" else run.summary_evidence
                digest = self.fresh_frames.get(evidence)
                if digest is None or frame_sha(evidence) != digest:
                    raise NeedsReview("首批结算只接受本次采集、内容未变的新帧")
                check_saved_evidence(self, run)
            self.scope.check()

        super().save(run, expected=expected, before_commit=check_commit)


    def allows_transition(self, expected, run):
        return (expected.phase, run.phase) in (
            ("submitting", "result_saved"), ("submitted", "completed"),
            ("result_saved", "completed"))


def check_saved_evidence(scope, run):
    if run.phase in ("result_saved", "completed"):
        summary = Path(run.summary_evidence or "")
        if (summary.parent != scope.evidence_dir
                or hashlib.sha256(daily.local_path(summary).read_bytes()).hexdigest() != run.summary_id):
            raise NeedsReview("原汇总帧缺失或摘要不符")
    if run.phase in ("submitted", "completed"):
        debit = Path(run.debit_evidence or "")
        if (run.tickets_after != run.tickets_before - run.target_count
                or debit.parent != scope.evidence_dir or not daily.local_path(debit).is_file()):
            raise NeedsReview("原扣票凭证不可复核")


NATIVE_RESULT_NAME = re.compile(r"settle_[0-9a-f]{32}\.png")
NATIVE_SUBMIT_SOURCE = "调度:每日竞赛"
# 12 月 9 日现场单票结果页与 12 月 8 日参考帧在「參賽報酬」和「名次報酬」区重绘，
# 布局钉必须先按当日原帧重打（由版式负责）。准入只复用重绘后仍必须成立的文字事实，
# 不加新 ROI、不改 daily_normal_layout 的判据；完整识别仍由 verify_normal_single_result_transition 负责。
NATIVE_RESULT_FACTS = (
    ((312, 523, 87, 37), 3, ("第1次",)),
    ((35, 854, 114, 41), 3, ("X2000", "2000")),
    ((23, 925, 104, 30), 3, ("名次報酬",)),
    (SETTLEMENT_CONTROLS["summary_close"][1], 4, ("結束",)),
)


def native_reader():
    from legend_saved_ocr import SavedCatalogOCR

    return SavedCatalogOCR(server.ASSET).ocr_saved_frame


def native_result_frame(scope, resume, *, exited):
    """Resolve the one result screen the original rc2 exit left after its only submission."""
    recorded = []
    for path in sorted(scope.directory.glob("resume-*-result.json")):
        saved = read_record(path)
        if (saved.get("original_job"), saved.get("operation_id")) != (
                resume.original_job, resume.operation_id):
            continue
        name, digest = saved.get("native_transition_frame"), saved.get("native_transition_sha256")
        if (not isinstance(name, str) or NATIVE_RESULT_NAME.fullmatch(name) is None
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise NeedsReview("原 rc2 续核回执缺少单票结果帧绑定")
        recorded.append((name, digest))
    if recorded:
        name, digest = recorded[0]
        if any(item != (name, digest) for item in recorded):
            raise NeedsReview("原 rc2 单票结果帧在多次续核中不一致")
        frame = daily.local_path(scope.evidence_dir / name)
        if not frame.is_file() or frame_sha(frame) != digest:
            raise NeedsReview("原 rc2 单票结果帧缺失或已变化")
        return frame
    # 尚无续核回执时，唯一允许的候选是原作业退出前那张；后续结算新帧必然晚于退出。
    candidates = [daily.local_path(path) for path in scope.evidence_dir.glob("settle_*.png")
                  if NATIVE_RESULT_NAME.fullmatch(path.name) is not None
                  and path.stat().st_mtime <= exited + 0.5]
    if len(candidates) != 1:
        raise NeedsReview("原 rc2 会话须留下唯一一张退出前的单票结果帧")
    return candidates[0]


def read_native_result_facts(frame, read):
    for roi, scale, expected in NATIVE_RESULT_FACTS:
        try:
            label = line_text(read(frame, roi, scale=scale), roi).upper().replace("×", "X")
        except (ValueError, TypeError, KeyError) as exc:
            raise NeedsReview("原 rc2 单票结果文字未核实") from exc
        if label not in expected:
            raise NeedsReview("原 rc2 单票结果文字未核实")


def native_ledger_run(journal):
    """Read the live native ledger by identity only; the caller decides the operation pin."""
    path = daily.local_path(journal.path)
    daily.local_path(journal.marker)
    daily.local_path(journal.lock)
    if present(sidecar(path)) or journal._identity() != journal.instance:
        raise NeedsReview("原账本身份变化或存在导入旁路")
    return journal._load_native()


def check_successor_request(scope, resume, path, first_operation):
    """Accept only the same-day successor request a completed first batch may leave behind."""
    record = read_record(path)
    operation, phase = record.get("operation_id"), record.get("phase")
    if (phase not in ("navigation", "prepared")
            or record.get("previous_operation_id") != first_operation
            or not isinstance(operation, str) or len(operation) != 32
            or any(char not in "0123456789abcdef" for char in operation)
            or operation == first_operation):
        raise NeedsReview("后继批次请求与原提交操作不符")
    check_request(scope, {key: value for key, value in record.items() if key != "continuation"},
                  operation, first_operation, phase=phase)
    continuation = record.get("continuation")
    if continuation is not None:
        archive = daily.local_path(scope.evidence_dir / f"completed-{first_operation}.json")
        if (type(continuation) is not dict or not archive.is_file()
                or continuation.get("archive_sha256")
                != hashlib.sha256(read_bytes(archive)).hexdigest()
                or (continuation.get("session"), continuation.get("original_job"),
                    continuation.get("tickets")) != (scope.session, resume.original_job, 2)):
            raise NeedsReview("后继批次请求缺少对应的首批归档绑定")
    return operation


def native_single_submission_records(scope, resume, *, historical=False, read=None):
    """Bind an original rc2 exit to the single native NORMAL submission it already made."""
    result, task = original_job_records(scope, resume, historical=historical)
    return _native_single_submission(scope, resume, result, task, historical=historical, read=read)


def _native_single_submission(scope, resume, result, task, *, historical, read=None):
    original, review = result["engine"], result["scheduler"]
    saved = result["daily_race"]
    if (original["script_rc"] != 2 or original["ok"] is not False
            or type(original["matched"]) is not int or original["matched"] != 0
            or original["source"] != NATIVE_SUBMIT_SOURCE
            or review["ok"] is not False or review["matched"] != 0
            or task["inflight"] is not True or task["last_result"] != review):
        raise NeedsReview("原作业不是单次原生提交后的 rc2 待核")
    progress = saved["progress"]
    calendar = saved["calendar"]
    if (saved["status"] != "observed"
            or saved["device_action"] is not False
            or calendar["relation"] not in ("current", "past")
            or calendar["recorded_game_day"] != scope.day
            or (progress["game_day"], progress["race"], progress["difficulty"]) !=
            (scope.day, daily.RACE, daily.DIFFICULTY)):
        raise NeedsReview("原作业回执未记录单票提交后的待核批次")

    journal = ResumeJournal(scope, resume, historical=historical)
    archive = daily.local_path(scope.evidence_dir / f"completed-{resume.operation_id}.json")
    live = native_ledger_run(journal)
    advanced = live is not None and live.operation_id != resume.operation_id
    if advanced:
        # A later operation already moved the ledger past the original batch. Read that batch
        # back from its archive only, then require the live record to be its stated successor.
        if not archive.is_file():
            raise NeedsReview("原 rc2 首批完成后缺少首批归档")
        run, _ = journal._decode_record(read_bytes(archive), journal.instance)
        if ((run.operation_id, run.day, run.race, run.difficulty, run.batch, run.tickets_before,
             run.target_count, run.phase) !=
            (resume.operation_id, scope.day, daily.RACE, daily.DIFFICULTY, True, 3, 1, "completed")
                or (run.tickets_after, run.summary_count, len(run.result_ids)) != (2, 1, 0)
                or (live.day, live.race, live.difficulty, live.batch) !=
                (scope.day, daily.RACE, daily.DIFFICULTY, True)
                or live.tickets_before != run.tickets_after
                or live.submission_count != 2
                or live.phase not in ("prepared", "submitting", "submitted", "result_saved", "completed")):
            raise NeedsReview("原 rc2 首批归档与后续账本不连续")
        ledger = run
    else:
        run = journal.load()
        if (run is None or run.operation_id != resume.operation_id
                or (run.day, run.race, run.difficulty, run.batch, run.tickets_before,
                    run.target_count, run.submission_count) !=
                (scope.day, daily.RACE, daily.DIFFICULTY, True, 3, 1, 1)
                or run.phase not in ("submitting", "submitted", "result_saved", "completed")
                or (run.phase == "submitting"
                    and (run.tickets_after is not None or run.debit_evidence is not None
                         or run.summary_evidence is not None or run.summary_count != 0
                         or run.result_ids))
                or (run.phase == "completed"
                    and (run.tickets_after, run.summary_count) != (2, 1))):
            raise NeedsReview("原生账本不是 rc2 前的唯一一次单票提交")
        ledger = run

    receipt_run = live if advanced else run
    if (saved["unresolved"] != int(receipt_run.phase != "completed")
            or saved["counts"] != {receipt_run.phase: 1}
            or progress["target_count"] != receipt_run.target_count):
        raise NeedsReview("原作业回执与本次待核批次不符")

    day_dir = daily.local_path(scope.evidence_dir / scope.day)
    request_path = day_dir / "request.json"
    route = daily.local_path(day_dir / resume.operation_id)
    nav_path, chain_path = route / "navigation.json", route / "selection-chain.json"
    request = read_record(request_path)
    check_request(scope, request, resume.operation_id, None)
    allowed = {request_path}
    entries = {route}
    # 后继请求只属于该原操作：账本已越过首批时它必在，首批自然完成时它可缺席。
    successor = day_dir / f"request-after-{resume.operation_id}.json"
    if advanced or (ledger.phase == "completed" and successor.exists()):
        if not successor.exists():
            raise NeedsReview("后续账本缺少对应批次请求")
        successor_operation = check_successor_request(scope, resume, successor, resume.operation_id)
        allowed.add(successor)
        successor_route = daily.local_path(day_dir / successor_operation)
        entries.add(successor_route)
        if successor_route.exists() and not successor_route.is_dir():
            raise NeedsReview("后继批次导航证据或原提交请求已被改写")
        if advanced and successor_operation != live.operation_id:
            raise NeedsReview("后续账本与后继批次请求不符")
    if (set(day_dir.glob("request*.json")) != allowed
            or set(day_dir.iterdir()) - allowed - entries
            or not route.is_dir()
            or any(entry.is_dir() and entry.name != "runner-filter" for entry in route.iterdir())
            or any(entry.is_file() and entry.name not in {nav_path.name, chain_path.name}
                   and not re.fullmatch(r"navigate_[0-9a-f]{32}\.png", entry.name)
                   for entry in route.iterdir())
            or not set(route.glob("navigate_*.png"))):
        raise NeedsReview("原提交请求不唯一或已被后继批次改写")
    task_id = "daily:" + resume.operation_id
    chain = read_record(chain_path)
    if (read_record(nav_path) != dict(schema="daily-navigation/1", identity=task_id,
                                     day=scope.day, difficulty=daily.DIFFICULTY,
                                     expected_page="normal_quantity_1", tickets=3,
                                     runner_verified=True, selection_intent=True)
            or (chain["task_id"], chain["status"], chain["attempts"], chain["segment_index"],
                chain["segment"], chain["checkpoint_id"]) !=
            (task_id, "completed", 0, 0, "first-runner-and-decide", "final-confirmation")):
        raise NeedsReview("原单次提交的导航或最终参赛确认未绑定")
    filter_path = route / "runner-filter" / "filter.json"
    if filter_path.exists():
        if (read_record(filter_path)["request_identity"] != task_id
                or any(entry.is_dir() for entry in (route / "runner-filter").iterdir())):
            raise NeedsReview("原参赛马娘筛选与原提交操作不符")
    if advanced:
        if not archive.is_file():
            raise NeedsReview("原 rc2 首批完成后缺少首批归档")
    elif (archive.exists() != (run.phase == "completed")
          or (archive.exists() and hashlib.sha256(read_bytes(archive)).hexdigest()
              != hashlib.sha256(read_bytes(journal.path)).hexdigest())):
        raise NeedsReview("原首批归档与原生账本不一致")

    frame = native_result_frame(scope, resume, exited=original["ts"])
    digest = frame_sha(frame)
    read_native_result_facts(str(frame), native_reader() if read is None else read)
    return dict(frame=frame.name, sha256=digest, ledger_phase=ledger.phase,
                tickets_after=ledger.tickets_after)


def original_job_records(scope, resume, *, historical=False):
    scope.check(require_current=not historical)
    session = read_record(scope.directory / "session.json")
    if (session != dict(scope=asdict(scope), job=resume.original_job, task=daily.TASK,
                        race=daily.RACE, difficulty=daily.DIFFICULTY,
                        tickets_before_count_after=[list(plan) for plan in daily.TICKET_PLAN])):
        raise NeedsReview("原隔离会话与指定原作业不符")
    scope.read_settings()
    settings = read_record(scope.settings_path)
    tasks = [task for task in settings["tasks"] if task["id"] == daily.TASK]
    result = read_record(scope.directory / "result.json")
    original = result["engine"]
    review = result["scheduler"]
    if (len(tasks) != 1 or settings["scheduler_enabled"] is not False
            or tasks[0]["enabled"] is not True or tasks[0]["next_run"] is not None
            or type(tasks[0]["max_retries"]) is not int or tasks[0]["max_retries"] != 0
            or tasks[0]["last_result"] != review
            or original["job_id"] != resume.original_job or type(original["script_rc"]) is not int
            or original["source"] != "调度:每日竞赛" or original["tasks"] != []
            or original["stopped"] is not False or type(original["ts"]) not in (float, int)
            or game_day(datetime.fromtimestamp(original["ts"], timezone.utc)) != scope.day):
        raise NeedsReview("持久作业与原会话调度结果不符")

    return result, tasks[0]


def original_native_archive_only(scope, resume):
    """The original rc2 exit is archive-only: no child of it may read a device or send input."""
    engine = read_record(scope.directory / "result.json").get("engine")
    if type(engine) is not dict or engine.get("script_rc") != 2:
        return False
    if engine.get("job_id") != resume.original_job:
        raise NeedsReview("原 rc2 回执作业号与续核作业身份不符")
    return True


def original_records(scope, resume, *, historical=False):
    result, task = original_job_records(scope, resume, historical=historical)
    original, review = result["engine"], result["scheduler"]
    pending = (original["script_rc"] == 79 and original["ok"] is False
               and original.get("error_phase") == review.get("status") == "connection_pending"
               and review["ok"] is False and task["inflight"] is True
               and review.get("recovery_error") is None and original.get("recovery_error") is None)
    finished = (original["script_rc"] == 0 and original["ok"] is True and review["ok"] is True
                and task["inflight"] is False)
    if pending or finished:
        return result["daily_race"], finished, None
    # rc2 只在本会话唯一一次原生提交的完整证据下入场；其余 rc2 一律拒绝。
    if original["script_rc"] == 2:
        return (result["daily_race"], False,
                _native_single_submission(scope, resume, result, task, historical=historical))
    raise NeedsReview("原会话没有可复核的 79 待核结果或完成结果")


def check_original_progress(saved, run):
    progress = saved["progress"]
    original_phases = {
        "prepared": {"prepared"},
        "submitting": {"submitting"},
        "submitted": {"submitted"},
        "result_saved": {"submitting", "submitted", "result_saved"},
        "completed": {"submitting", "submitted", "result_saved", "completed"},
    }
    scoped_progress = (progress["game_day"], progress["race"], progress["difficulty"], progress["target_count"])
    if (saved["status"] != "observed"
            or scoped_progress != (run.day, run.race, run.difficulty, run.target_count)
            or not any(saved["counts"] == {phase: 1} for phase in original_phases[run.phase])):
        raise NeedsReview("原作业结果未能复核为该批次账本的待核阶段")


def resume_records(scope, resume, *, historical=False):
    saved, finished, native = original_records(scope, resume, historical=historical)
    journal = ResumeJournal(scope, resume, historical=historical)
    if finished:
        run = journal.load()
        if run.phase != "completed" or run.is_partial_normal():
            raise NeedsReview("原完成结果与双票账本不符")
    else:
        candidate = daily.local_path(scope.evidence_dir / f"completed-{resume.operation_id}.json")
        successor = daily.local_path(scope.evidence_dir / scope.day / f"request-after-{resume.operation_id}.json")
        if candidate.exists() and successor.exists():
            if present(sidecar(journal.path)):
                raise NeedsReview("原账本存在导入旁路")
            first, _ = journal._decode_record(read_bytes(candidate), journal.instance)
            check_request(scope, read_record(successor.parent / "request.json"), resume.operation_id, None)
            check_first(scope, first, resume.operation_id)
            check_original_progress(saved, first)
            return journal, first, native
        run = journal.load()
    check_original_progress(saved, run)

    requests = daily.local_path(scope.evidence_dir / scope.day)
    first_path = requests / "request.json"
    first_request = read_record(first_path)
    predecessor = first_request["operation_id"]
    if (not isinstance(predecessor, str) or len(predecessor) != 32
            or any(char not in "0123456789abcdef" for char in predecessor)):
        raise NeedsReview("NORMAL 原单票请求身份无效")
    check_request(scope, first_request, predecessor, None)
    if run.is_partial_normal():
        if predecessor != run.operation_id or set(requests.glob("request*.json")) != {first_path}:
            raise NeedsReview("原单票操作不唯一或已有后继请求")
    else:
        successor = requests / f"request-after-{predecessor}.json"
        if (predecessor == run.operation_id
                or set(requests.glob("request*.json")) != {first_path, successor}):
            raise NeedsReview("同日隔离目录中的原双票请求不唯一")
        successor_request = read_record(successor)
        if "continuation" in successor_request:
            raise NeedsReview("独立第二批请用 --continue-second-batch 核对")
        check_request(scope, successor_request, run.operation_id, predecessor)
        raw = read_bytes(scope.evidence_dir / f"completed-{predecessor}.json")
        first, _ = journal._decode_record(raw, journal.instance)
        check_first(scope, first, predecessor)
    check_saved_evidence(scope, run)
    return journal, run, native


def check_request(scope, record, operation, previous, *, phase="prepared", continuation=None):
    expected = dict(schema="daily-navigation-request/1", day=scope.day, race=daily.RACE,
                      difficulty=daily.DIFFICULTY, operation_id=operation,
                      previous_operation_id=previous, phase=phase,
                      catalog_sha256=scope.catalog_sha256)
    if continuation is not None:
        expected["continuation"] = continuation
    if record != expected:
        raise NeedsReview("原导航请求与目录摘要、前批或原操作号不符")


def presubmit_request(scope, resume, *, historical=False):
    result, task = original_job_records(scope, resume, historical=historical)
    original, review = result["engine"], result["scheduler"]
    if (original["script_rc"] != 1 or original["ok"] is not False
            or original["matched"] != 0 or review["ok"] is not False
            or review["matched"] != 0 or task["inflight"] is not True
            or result["daily_race"] != {"status": "not_initialized",
                                       "reason": "尚无本地运行记录", "counts": {}}):
        raise NeedsReview("原作业未核实为账本初始化前的 rc1")
    if present(scope.state_dir):
        raise NeedsReview("原会话出现账本目录，不能从报名之前恢复")

    day_dir = daily.local_path(scope.evidence_dir / scope.day)
    operation_dir = daily.local_path(day_dir / resume.operation_id)
    request_file = day_dir / "request.json"
    navigation_file = operation_dir / "navigation.json"
    request = read_record(request_file)
    check_request(scope, request, resume.operation_id, None, phase="navigation")
    if read_record(navigation_file) != {
            "schema": "daily-navigation/1", "identity": "daily:" + resume.operation_id,
            "day": scope.day, "difficulty": daily.DIFFICULTY, "expected_page": "normal_scrolled",
            "tickets": 3, "runner_verified": False, "selection_intent": False}:
        raise NeedsReview("原导航未停在首次滚动的报名之前检查点")

    frames = set(operation_dir.glob("navigate_*.png"))
    root_items = {day_dir, scope.evidence_dir / "loading.png"}
    if (set(scope.evidence_dir.iterdir()) != root_items
            or set(day_dir.iterdir()) != {request_file, operation_dir}
            or not frames or set(operation_dir.iterdir()) != frames | {navigation_file}
            or any(not daily.local_path(frame).is_file() for frame in frames)
            or any(scope.directory.glob("resume-*.json"))
            or any(scope.directory.glob("second-*.json"))):
        raise NeedsReview("原会话存在额外的处理记录或原截图缺失")
    return request


@dataclass(frozen=True)
class PresubmitOutput:
    directory: Path

    @property
    def evidence_dir(self):
        return daily.local_path(self.directory / "evidence")

    @property
    def state_dir(self):
        return daily.local_path(self.directory / "state")

    @property
    def launch_file(self):
        return self.directory / "launch.json"

    @property
    def settlement_dir(self):
        return daily.local_path(self.directory / "settlement")


def presubmit_output(scope):
    return PresubmitOutput(daily.local_path(scope.directory / "presubmit"))


def require_unused_presubmit(scope):
    output = presubmit_output(scope)
    if present(output.directory):
        raise NeedsReview("原会话已登记报名之前恢复作业，保留现场")
    return output


def presubmit_launch(resume, job):
    return {**asdict(resume), "job": job}


def presubmit_settlement_records(scope, resume, *, historical=False, second=False):
    """Bind the failed parent and the submitted first batch to their native ledger."""
    original_request = presubmit_request(scope, resume, historical=historical)
    output = presubmit_output(scope)
    day_dir = daily.local_path(output.evidence_dir / scope.day)
    route = daily.local_path(day_dir / resume.operation_id)
    receipt_path = output.directory / "result.json"
    observation_path = output.directory / "post-exit-observation.json"
    lease_path = output.directory / "post-exit-lease.json"
    request_path = day_dir / "request.json"
    nav_path = route / "navigation.json"
    chain_path = route / "selection-chain.json"
    job = resume.presubmit_job
    original = daily.ResumeIdentity(resume.original_job, resume.operation_id)
    expected = {**asdict(original), "session": scope.session, "game_day": scope.day}

    receipt = read_record(receipt_path)
    engine = receipt["engine"]
    exited = datetime.fromtimestamp(engine["ts"], timezone.utc)
    original_engine = read_record(scope.directory / "result.json")["engine"]
    if (receipt != {**expected, "status": "needs_review", "rc": 2, "engine": engine}
            or type(receipt["rc"]) is not int or type(engine["script_rc"]) is not int
            or type(engine["ts"]) not in (int, float)
            or (engine["job_id"], engine["script_rc"], engine["tasks"]) != (job, 2, [])
            or engine["ok"] is not False or engine["stopped"] is not False
            or engine["source"] != "隔离每日竞赛同会话报名之前恢复"
            or game_day(exited) != scope.day or engine["ts"] <= original_engine["ts"]
            or read_record(output.launch_file) != presubmit_launch(original, job)):
        raise NeedsReview("首批提交父作业与原 rc2 派发回执不符")
    catalog = daily.checked_catalog(Path(scope.catalog_file), scope.day, now=exited)
    if catalog_digest(catalog) != scope.catalog_sha256:
        raise NeedsReview("首批提交时的原目录摘要变化")

    request = read_record(request_path)
    check_request(scope, request, resume.operation_id, None)
    successor = day_dir / f"request-after-{resume.operation_id}.json"
    archive = output.evidence_dir / f"completed-{resume.operation_id}.json"

    def requests_match():
        items = {request_path, route}
        archives = set(output.evidence_dir.glob("completed-*.json"))
        if second and present(successor):
            operation = read_record(successor)["operation_id"]
            daily.ResumeIdentity(resume.original_job, operation)
            if operation == resume.operation_id:
                return False
            items.add(successor)
            successor_route = daily.local_path(day_dir / operation)
            if successor_route.is_dir():
                items.add(successor_route)
        return (set(day_dir.iterdir()) == items
                and (not archives or (second and archives == {archive})))

    if (request != {**original_request, "phase": "prepared"} or not requests_match()
            or set(output.directory.glob("launch*.json")) != {output.launch_file}):
        raise NeedsReview("原提交请求不唯一或已有后继批次")
    task_id = "daily:" + resume.operation_id
    nav = read_record(nav_path)
    chain = read_record(chain_path)
    if (nav != dict(schema="daily-navigation/1", identity=task_id, day=scope.day,
                    difficulty=daily.DIFFICULTY, expected_page="normal_quantity_1", tickets=3,
                    runner_verified=True, selection_intent=True)
            or (chain["task_id"], chain["status"], chain["attempts"], chain["segment_index"],
                chain["segment"], chain["checkpoint_id"]) !=
               (task_id, "completed", 0, 0, "first-runner-and-decide", "final-confirmation")):
        raise NeedsReview("首批原导航与最终参赛确认未绑定")

    observed = read_record(observation_path)
    lease = read_record(lease_path)
    if (any(observed[key] != value for key, value in expected.items())
            or (observed["engine_job"], observed["formal_retry_count"], observed["archive_check"],
                observed["ledger"], observed["journal_phase"], observed["post_exit_lease"]) !=
               (job, 1, "archive_verified", "state/daily_race.json", "submitting", lease_path.name)
            or observed["tickets"] != dict(confirmed_before=3, capacity=3, confirmed_after=None,
                                           planned_after_batch_1=2, planned_after_batch_2=0)
            or (lease["job"], lease["process_exit"], lease["status"]) !=
               (job, 2, "acquired_and_released")):
        raise NeedsReview("首批单次提交、待核账本与退出记录不符")

    nodes = observed["nodes"]
    submitted, transition, stopped = nodes[-3:]
    name = transition["evidence"]
    if (submitted["observed"] != "首批 1 場，最終「參賽！」輸入發出一次"
            or not re.fullmatch(r"evidence/settle_[0-9a-f]{32}\.png", name)
            or stopped.get("evidence") != receipt_path.name or stopped.get("exit_code") != 2):
        raise NeedsReview("原首批提交事实或后继帧证据缺失")
    def observation_time(node):
        at = datetime.fromisoformat(f"{scope.day}T{node['at']}")
        if at.utcoffset() != timedelta(hours=8):
            raise NeedsReview("首批观察时间缺少原时区")
        return at + timedelta(days=1) if at.hour < 5 else at

    submit_at, frame_at, stop_at = map(observation_time, (submitted, transition, stopped))
    acquired, released = (datetime.fromisoformat(lease[key])
                          for key in ("acquired_at", "released_at"))
    if not (original_engine["ts"] < submit_at.timestamp()
            and submit_at < frame_at <= stop_at <= exited <= acquired <= released):
        raise NeedsReview("原首批提交、结果帧与父作业退出时序不符")

    frame = daily.local_path(output.directory / name)
    frame_digest = transition["sha256"]
    journal = ResumeJournal(scope, resume, historical=historical, output=output)
    paths = (scope.directory / "session.json", scope.directory / "result.json", scope.settings_path,
             output.launch_file, receipt_path, observation_path, lease_path, request_path,
             nav_path, chain_path, journal.marker)
    digests = {path: hashlib.sha256(read_bytes(path)).hexdigest() for path in paths}
    archive_sha = hashlib.sha256(json.dumps([*digests.values(), frame_digest]).encode()).hexdigest()

    def check_binding():
        if (resume.archive_sha256 not in (None, archive_sha)
                or any(hashlib.sha256(read_bytes(path)).hexdigest() != digest
                       for path, digest in digests.items())
                or frame_sha(frame) != frame_digest
                or not requests_match()):
            raise NeedsReview("首批原提交证据、账本身份或请求在续核期间变化")

    journal.check_binding = check_binding
    if second:
        journal._check_idle(allow_lock=False)
        if present(sidecar(journal.path)):
            raise NeedsReview("同会话第二批只接受原生账本")
        current = read_bytes(journal.path)
        run, _ = journal._decode_record(current, journal.instance)
        if run.operation_id != resume.operation_id:
            run, _ = journal._decode_record(read_bytes(archive), journal.instance)
        elif present(archive) and read_bytes(archive) != current:
            raise NeedsReview("首批归档与原生账本不符")
        journal.check_run(run)
        check_binding()
    else:
        run = journal.load()
    check_saved_evidence(journal, run)
    return journal, run, frame, archive_sha


def presubmit_second_identity(scope, presubmit_job, operation, original_job, settlement_job):
    daily.ResumeIdentity(settlement_job, operation)
    base = daily.PresubmitSettlementIdentity(original_job, operation, presubmit_job)
    result = read_record(scope.directory / f"presubmit-settle-{settlement_job}-result.json")
    return daily.PresubmitSecondIdentity(**{**asdict(base), "archive_sha256": result["archive_sha256"]},
                                        settlement_job=settlement_job)


def presubmit_first_completion(scope, resume, *, historical=False):
    journal, first, transition, source_sha = presubmit_settlement_records(
        scope, resume, historical=historical, second=True)
    check_first(scope, first, resume.operation_id, evidence=journal)
    job = resume.settlement_job
    marker = scope.directory / f"presubmit-settle-{job}.json"
    receipt = scope.directory / f"presubmit-settle-{job}-result.json"
    identity = daily.PresubmitSettlementIdentity(resume.original_job, resume.operation_id,
                                                 resume.presubmit_job, source_sha)
    marker_raw, receipt_raw = (read_bytes(path) for path in (marker, receipt))
    dispatch, result = (json.loads(raw, object_pairs_hook=DailyBatchJournal._object)
                        for raw in (marker_raw, receipt_raw))
    engine = result["resume_engine"]
    finished = datetime.fromtimestamp(engine["ts"], timezone.utc)
    output = presubmit_output(scope)
    source = read_record(output.directory / "result.json")["engine"]
    if (dispatch != {**asdict(identity), "job": job}
            or result != {**asdict(identity), "session": scope.session, "game_day": scope.day,
                          "phase": "completed", "target_count": 1, "status": "completed", "rc": 0,
                          "tickets_after": 2, "resume_engine": engine}
            or any(type(result[key]) is not int for key in ("rc", "target_count", "tickets_after"))
            or engine["job_id"] != job or type(engine["script_rc"]) is not int
            or engine["script_rc"] != 0 or engine["ok"] is not True or engine["stopped"] is not False
            or engine["source"] != SETTLEMENT_SOURCE or engine["tasks"] != []
            or type(engine["ts"]) not in (int, float)
            or game_day(finished) != scope.day or engine["ts"] <= source["ts"]):
        raise NeedsReview("首批缺少同会话实际结算成功的派发及回执")
    debit_sha = frame_sha(first.debit_evidence)

    def check_binding():
        journal.check_binding()
        if (read_bytes(marker) != marker_raw or read_bytes(receipt) != receipt_raw
                or frame_sha(first.debit_evidence) != debit_sha
                or frame_sha(first.summary_evidence) != first.summary_id):
            raise NeedsReview("首批结算回执、汇总或 2/3 原帧已变化")

    check_binding()
    return journal, first, transition, finished, check_binding


def verify_presubmit_settlement_frames(journal, run, frame, read):
    verify_normal_single_result_transition(str(frame), read)
    if run.phase in ("result_saved", "completed"):
        if run.summary_id == frame_sha(frame):
            raise NeedsReview("原过渡帧不能作为首批汇总")
        read_normal_summary(run.summary_evidence, read, 1)
    if run.phase == "completed" and hub_tickets(run.debit_evidence, read) != 2:
        raise NeedsReview("原首批扣票帧未核实 2/3")


def verify_presubmit_hub(nav, scope, output, guard):
    from daily_catalog_checkpoint import locate_difficulty_card
    from daily_race_control_ocr import SETTLEMENT_CONTROLS, read_control
    from daily_race_entry_ocr import read_moonlight_entry
    from story_catalog_ocr import line_text

    china = timezone(timedelta(hours=8))
    day_end = (datetime.fromisoformat(scope.day).replace(hour=5, tzinfo=china)
               + timedelta(days=1)).timestamp()
    directory = daily.local_path(output.evidence_dir / "preflight")
    directory.mkdir(parents=True, exist_ok=False)
    read = nav.ocr_saved_frame

    def capture(name):
        guard()
        frame = str(directory / (name + ".png"))
        observed = time.time()
        wait_ready()
        if nav.shot(frame) is not True:
            raise NeedsReview("报名之前恢复截图失败")
        return frame, observed, frame_sha(Path(frame))

    def back(frame, observed, digest, control, block):
        window = (observed, min(observed + 30, day_end))
        guard()
        if not window[0] <= time.time() < window[1] or frame_sha(Path(frame)) != digest:
            raise NeedsReview("返回帧已变化、过期或跨游戏日")
        write_record(directory / (control + "-intent.json"),
                     dict(frame=frame, sha256=digest, control=control, block=block))
        if nav.tap_box(block, why="每日报名之前恢复:" + control,
                       wait=2, input_window=window) is False:
            raise NeedsReview("报名之前返回输入回执未知")

    frame, observed, digest = capture("start")
    page = identify(frame)["sid"]
    if page not in ("daily_hub", "daily_events"):
        locate_difficulty_card(frame, "NORMAL", read)
        _, roi, label = SETTLEMENT_CONTROLS["difficulty_back"]
        blocks = read(frame, roi, scale=4)
        visible = [block for block in blocks if block["text"].strip()]
        if len(visible) != 1 or line_text(blocks, roi) != label:
            raise NeedsReview("月光难度页原返回框未核实")
        back(frame, observed, digest, "difficulty_back", visible[0])
        frame, observed, digest = capture("events")
        page = "daily_events"
    if page == "daily_events":
        read_moonlight_entry(frame, ocr_saved_frame=read)
        block = read_control(frame, "events_back", ocr_saved_frame=read)
        back(frame, observed, digest, "events_back", block)
        frame, _, digest = capture("hub")
    tickets = hub_tickets(frame, read)
    guard()
    if tickets != 3 or frame_sha(Path(frame)) != digest:
        raise NeedsReview("未核实每日挑战大厅同一帧的 3/3，停止恢复")
    write_record(directory / "verified-hub.json",
                 dict(frame=frame, sha256=digest, daily_tickets=tickets, daily_capacity=3))


def execute_presubmit():
    scope, resume = daily.read_child_scope(presubmit=True)
    job = os.environ["MAAUMA_CONNECTION_JOB"]
    output = presubmit_output(scope)

    def guard():
        require_production_idle()
        presubmit_request(scope, resume)
        if read_record(output.launch_file) != presubmit_launch(resume, job):
            raise NeedsReview("报名之前恢复许可与本次原会话作业不符")

    guard()
    catalog = scope.read_catalog(daily.RACE)
    import nav_lib

    request = presubmit_request(scope, resume)

    def verify_start(nav):
        actual = require_catalog_source(catalog, read_device_source)
        if actual["address"] != scope.address:
            raise NeedsReview("报名之前恢复来源与原实例地址不符")
        verify_presubmit_hub(nav, scope, output, guard)
        directory = daily.local_path(output.evidence_dir / scope.day)
        directory.mkdir()
        write_record(directory / "request.json", request)

    execute_isolated(nav_lib, scope, output=output, verify_start=verify_start)
    return 0


def check_first(scope, first, operation_id, *, evidence=None):
    if ((first.operation_id, first.day, first.race, first.difficulty, first.phase) !=
            (operation_id, scope.day, daily.RACE, daily.DIFFICULTY, "completed")
            or not first.is_partial_normal()
            or (first.tickets_before, first.summary_count, first.tickets_after) != daily.TICKET_PLAN[0]):
        raise NeedsReview("原单票归档未核实为 1 场、3→2 票")
    check_saved_evidence(scope if evidence is None else evidence, first)


def second_output(scope, resume):
    return presubmit_output(scope) if isinstance(resume, daily.PresubmitSecondIdentity) else scope


def second_request_path(scope, resume):
    return daily.local_path(second_output(scope, resume).evidence_dir / scope.day / f"request-after-{resume.operation_id}.json")


def first_archive_path(scope, resume):
    return daily.local_path(second_output(scope, resume).evidence_dir / f"completed-{resume.operation_id}.json")


def frame_sha(path):
    return hashlib.sha256(daily.local_path(Path(path)).read_bytes()).hexdigest()


def second_parent_binding(resume):
    if isinstance(resume, daily.PresubmitSecondIdentity):
        return {"presubmit": dict(job=resume.presubmit_job, settlement_job=resume.settlement_job,
                                  source_sha256=resume.archive_sha256)}
    return {}


def second_binding(scope, resume, first, hub_frame, start_job):
    return dict(session=scope.session, original_job=resume.original_job, start_job=start_job,
                archive_sha256=hashlib.sha256(read_bytes(first_archive_path(scope, resume))).hexdigest(),
                summary_sha256=frame_sha(first.summary_evidence), debit_sha256=frame_sha(first.debit_evidence),
                hub_frame=Path(hub_frame).name, hub_sha256=frame_sha(hub_frame), tickets=2,
                **second_parent_binding(resume))


def earlier_dispatch_unknown(scope, resume, *, current_job=None):
    directory = second_output(scope, resume).directory
    if isinstance(resume, daily.PresubmitSecondIdentity):
        return (present(first_archive_path(scope, resume))
                or any(candidate.name != f"second-{current_job}.json"
                       for candidate in directory.glob("second-*.json")))
    for candidate in directory.glob("second-????????????.json"):
        job = candidate.stem.removeprefix("second-")
        if job == current_job:
            continue
        try:
            daily.ResumeIdentity(job, resume.operation_id)
            attempt = read_record(candidate)
            result = read_record(directory / f"second-{job}-result.json")
            if (attempt != {**asdict(resume), "job": job}
                    or (result["session"], result["original_job"], result["first_operation_id"],
                        result["second_engine"]["job_id"], result["second_operation_id"]) !=
                    (scope.session, resume.original_job, resume.operation_id, job, None)
                    or result["second_engine"]["stopped"] is not False
                    or result["second_engine"]["script_rc"] != result["rc"]
                    or result["rc"] not in (2, 79)):
                return True
        except (OSError, ValueError, TypeError, KeyError):
            return True
    return False


def second_records(scope, resume, *, historical=False, dispatching=True):
    """Bind the second batch to its successor request, first archive and original dispatch.

    ``dispatching`` 为假表示只读读回：原作业已成功结束时仍可复用同一套归属校验。
    """
    output = second_output(scope, resume)
    if output is scope:
        saved, finished, _ = original_records(scope, resume, historical=historical)
        settled_first = None
    else:
        _, settled_first, _, _, _ = presubmit_first_completion(scope, resume, historical=historical)
        saved, finished = None, False
    path = daily.local_path(output.state_dir / STATE_FILENAME)
    journal = DailyBatchJournal(path)
    daily.local_path(journal.marker)
    daily.local_path(journal.lock)
    if present(sidecar(path)):
        raise NeedsReview("同会话第二批只接受原生账本")
    run = journal.load()
    if run is None:
        raise NeedsReview("缺少同会话原生账本")
    successor = second_request_path(scope, resume)
    initial = successor.parent / "request.json"
    check_request(scope, read_record(initial), resume.operation_id, None)
    requests = set(successor.parent.glob("request*.json"))
    archive = first_archive_path(scope, resume)
    if run.operation_id == resume.operation_id:
        first = run
        if archive.exists() and read_bytes(archive) != read_bytes(path):
            raise NeedsReview("首批归档与原生账本不符")
    else:
        first, _ = journal._decode_record(read_bytes(archive), journal._identity())
    if settled_first is None:
        check_first(scope, first, resume.operation_id)
    elif first != settled_first:
        raise NeedsReview("首批归档和原结算账本不符")
    if requests == {initial} and run == first and not finished:
        if any(path.is_dir() and path.name != first.operation_id for path in initial.parent.iterdir()):
            raise NeedsReview("缺少第二批请求但仍有后继导航证据，保留现场")
        if saved is not None:
            check_original_progress(saved, first)
        return journal, first, None, run
    if requests != {initial, successor} or not archive.is_file():
        raise NeedsReview("第二批请求或首批归档缺失、重复或归属不明")

    request = read_record(successor)
    operation = request["operation_id"]
    daily.ResumeIdentity(resume.original_job, operation)
    phase = request["phase"]
    if operation == first.operation_id or phase not in ("navigation", "prepared"):
        raise NeedsReview("独立第二批操作号或请求阶段不符")
    if run != first:
        if ((run.operation_id, run.day, run.race, run.difficulty, run.batch, run.tickets_before) !=
                (operation, scope.day, daily.RACE, daily.DIFFICULTY, True, 2)
                or run.phase not in ("prepared", "submitting", "submitted", "result_saved", "completed")
                or phase != "prepared" or run.submission_count != 2):
            raise NeedsReview("原生账本无法归属指定第二批")
        check_saved_evidence(output, run)
        if run.phase == "completed" and (run.summary_count, run.tickets_after) != (2, 0):
            raise NeedsReview("第二批未核实为两场、2→0 票")
    binding = request.get("continuation")
    if binding is not None:
        if type(binding) is not dict:
            raise NeedsReview("第二批请求绑定格式无效")
        name = binding["hub_frame"]
        if not isinstance(name, str) or not re.fullmatch(r"second-hub-[0-9a-f]{32}\.png", name):
            raise NeedsReview("第二批起点帧路径无效")
        start_job = binding["start_job"]
        daily.ResumeIdentity(start_job, operation)
        if (start_job in (resume.original_job, getattr(resume, "presubmit_job", None),
                          getattr(resume, "settlement_job", None))
                or read_record(output.directory / f"second-{start_job}.json") !=
                {**asdict(resume), "job": start_job}):
            raise NeedsReview("第二批请求缺少原派发作业绑定")
        binding = second_binding(scope, resume, first, output.evidence_dir / name, start_job)
        if finished and dispatching:
            raise NeedsReview("原作业已结束，与独立第二批归属不符")
        if saved is not None:
            check_original_progress(saved, first if saved["progress"]["target_count"] == 1 else run)
    elif settled_first is not None:
        raise NeedsReview("首批结清后的双票请求缺少原派发绑定")
    else:
        # An existing request from the original runner may only be inspected.
        check_original_progress(saved, first if saved["progress"]["target_count"] == 1 else run)
    check_request(scope, request, operation, first.operation_id, phase=phase, continuation=binding)
    return journal, first, request, run


def hub_tickets(frame, read):
    if identify(frame)["sid"] != "daily_hub":
        raise NeedsReview("第二批起点必须是每日挑战大厅")
    frame = str(frame)
    read_daily_hub_entry(frame, ocr_saved_frame=read)
    # 首批扣票回读、第二批新鲜大厅、续核帧统一走同一帧 1×/2×/3× 严格判据。
    return read_daily_hub_tickets(frame, read)


class ResumeNavigation:
    """Only the original settlement may read frames and send verified return controls."""

    def __init__(self, nav, journal):
        self.nav = nav
        self.journal = journal
        self.capture = daily.DailyNormalNavigation(nav)
        self.ocr_saved_frame = nav.ocr_saved_frame
        self.observed = None
        china = timezone(timedelta(hours=8))
        self.day_end = (datetime.fromisoformat(journal.scope.day).replace(hour=5, tzinfo=china)
                        + timedelta(days=1)).timestamp()

    def shot(self, path):
        self.journal.load()
        capture_path = daily.local_path(Path(path))
        fresh = self.journal.fresh_frames
        if fresh is not None and (capture_path.parent != self.journal.evidence_dir or present(capture_path)):
            raise NeedsReview("首批结算新帧路径不符或已存在")
        self.observed = time.time()
        captured = self.capture.shot(path)
        if captured is True and fresh is not None:
            fresh[path] = frame_sha(capture_path)
        return captured

    def tap_box(self, block, *, why, wait):
        from daily_race_control_ocr import SETTLEMENT_CONTROLS

        prefix = "每日赛后OCR控制:"
        name = why.removeprefix(prefix)
        wait_ready()
        run = self.journal.load()
        intent = read_record(self.journal.controls)
        if (self.observed is None or run.phase != "result_saved" or name not in SETTLEMENT_CONTROLS
                or why != prefix + name or intent["binding"]["operation_id"] != run.operation_id
                or intent["controls"][-1] != name or block["text"] != SETTLEMENT_CONTROLS[name][2]):
            raise NeedsReview("续核输入缺少原汇总与持久返回意图")
        # The OCR receiver checks the task permit and deadline again before posting input.
        window = (self.observed, min(self.observed + 30, self.day_end))
        self.observed = None
        return self.nav.tap_box(block, why=why, wait=wait, input_window=window)


def execute_resume(*, settle_presubmit=False):
    import nav_lib

    scope, resume = daily.read_child_scope(resume=True, settle_presubmit=settle_presubmit)
    if original_native_archive_only(scope, resume):
        raise NeedsReview("原 rc2 单次提交只做归档核对，续核子进程不进入设备或输入")
    config = device.load_runtime_config(config_path=scope.device_file)
    if (Path(os.environ.get("MAA_DEVICE_CONFIG", "")) != scope.device_file
            or (config.instance_index, config.adb_address) != (1, scope.address)):
        raise NeedsReview("续核子进程设备配置与原隔离会话不符")
    require_production_idle()
    scope.read_catalog(daily.RACE)
    if settle_presubmit:
        journal, run, frame, _ = presubmit_settlement_records(scope, resume)
        verify_presubmit_settlement_frames(journal, run, frame, nav_lib.ocr_saved_frame)
    else:
        journal, run, native = resume_records(scope, resume)
        if native is not None:
            # Defense in depth: a child that was launched anyway still never settles an rc2 audit.
            raise NeedsReview("原 rc2 单次提交只做归档核对，续核子进程不进入设备或输入")
    if run.phase == "completed":
        return 0
    if run.phase == "result_saved" and not journal.controls.is_file():
        raise NeedsReview("原汇总已保存但缺少原返回意图，保留现场以免重建")
    if device.resolve_mumu_address(config=config) != scope.address:
        raise NeedsReview("续核子进程的实例地址变化")
    # Disable the generic reconnect path. The loading permit stays active.
    recovery_job = os.environ.pop("MAAUMA_CONNECTION_JOB")
    try:
        nav = ResumeNavigation(nav_lib, journal)
        if run.is_partial_normal():
            # The regular runner would navigate to a new double-ticket batch after completion.
            settlement = DailyRaceSettlement(nav, journal, journal.evidence_dir, run)
            for _ in range(180):
                status = settlement.advance_once()
                if status == "completed":
                    break
                if status == "waiting":
                    time.sleep(1)
            else:
                raise NeedsReview("原单票赛后观察超时，保留原批次")
        else:
            run_daily_race(nav, journal, scope.evidence_dir, read_settings=scope.read_settings)
    except TaskInputGateError as exc:
        raise NeedsReview(str(exc)) from exc
    finally:
        os.environ["MAAUMA_CONNECTION_JOB"] = recovery_job
    final = journal.load()
    if final.phase != "completed":
        raise NeedsReview("原批次未完整结算")
    check_saved_evidence(journal, final)
    return 0


class SecondJournal(ResumeJournal):
    """Only the child that created this request may enter the submission phases."""

    def __init__(self, scope, resume, first, *, output=None, check_first_binding=None):
        super().__init__(scope, resume, historical=False, check_binding=self.check_request_binding,
                         output=output, second=True)
        self.first = first
        self.check_first_binding = check_first_binding
        self.request = None
        self.prepared = False
        self.request_path = second_request_path(scope, resume)

    def check_request_binding(self):
        if self.check_first_binding is not None:
            self.check_first_binding()
        if self.request is None:
            return
        record = read_record(self.request_path)
        if (record["phase"] not in ("navigation", "prepared")
                or record != {**self.request, "phase": record["phase"]}
                or hashlib.sha256(read_bytes(first_archive_path(self.scope, self.resume))).hexdigest()
                != self.request["continuation"]["archive_sha256"]
                or (self.prepared and record["phase"] != "prepared")):
            raise NeedsReview("同会话第二批请求或首批归档已变化")
        self.prepared = record["phase"] == "prepared"

    def check_run(self, run):
        if run == self.first:
            return run
        if (run is None or self.request is None
                or (run.operation_id, run.day, run.race, run.difficulty, run.batch,
                    run.tickets_before, run.submission_count) !=
                (self.request["operation_id"], self.scope.day, daily.RACE, daily.DIFFICULTY, True, 2, 2)
                or run.phase not in ("prepared", "submitting", "submitted", "result_saved", "completed")):
            raise NeedsReview("第二批账本与本次请求不符")
        return run

    def allows_transition(self, expected, run):
        if self.request is None or run == self.first or not self.prepared:
            return False
        if expected == self.first:
            return run.phase == "prepared"
        return ((expected.phase, run.phase) == ("prepared", "submitting")
                or super().allows_transition(expected, run))


def capture_second_frame(scope, nav, *, label, output=None):
    wait_ready()
    scope.check()
    evidence = (scope if output is None else output).evidence_dir
    frame = daily.local_path(evidence / f"second-{label}-{uuid.uuid4().hex}.png")
    if nav.shot(str(frame)) is not True:
        raise NeedsReview("第二批新截图失败，保留现场")
    return frame


def execute_second():
    import nav_lib

    scope, resume = daily.read_child_scope(second=True)
    if original_native_archive_only(scope, resume):
        raise NeedsReview("原 rc2 单次提交只做归档核对，第二批子进程不进入设备或输入")
    if Path(os.environ.get("MAA_DEVICE_CONFIG", "")) != scope.device_file:
        raise NeedsReview("第二批子进程设备配置与原会话不符")
    config = device.load_runtime_config(config_path=scope.device_file)
    if (config.instance_index, config.adb_address) != (1, scope.address):
        raise NeedsReview("第二批子进程实例或地址与原会话不符")
    require_production_idle()
    scope.read_catalog(daily.RACE)
    native, first, request, run = second_records(scope, resume)
    output = second_output(scope, resume)
    presubmit = output if output is not scope else None
    check_first_binding = None
    if presubmit is not None:
        first_journal, saved, transition, _, check_first_binding = presubmit_first_completion(scope, resume)
        if first != saved:
            raise NeedsReview("首批账本在第二批准入期间变化")
        verify_presubmit_settlement_frames(first_journal, first, transition, nav_lib.ocr_saved_frame)
    if request is not None and run != first and run.phase == "completed":
        return 0
    if device.resolve_mumu_address(config=config) != scope.address:
        raise NeedsReview("第二批子进程实例地址变化")

    recovery_job = os.environ.pop("MAAUMA_CONNECTION_JOB")
    try:
        nav = daily.DailyNormalNavigation(nav_lib)
        if request is None and not earlier_dispatch_unknown(scope, resume, current_job=recovery_job):
            journal = SecondJournal(scope, resume, first, output=presubmit,
                                    check_first_binding=check_first_binding)

            def start_successor(settings, previous, catalog):
                if previous != first:
                    raise NeedsReview("首批原账本已变化")
                read = nav.ocr_saved_frame
                summary_sha = frame_sha(first.summary_evidence)
                debit_sha = frame_sha(first.debit_evidence)
                if summary_sha != first.summary_id:
                    raise NeedsReview("首批汇总原帧摘要变化")
                read_normal_summary(first.summary_evidence, read, 1)
                if hub_tickets(first.debit_evidence, read) != 2:
                    raise NeedsReview("首批扣票原帧未能复核 2/3")
                observed = time.monotonic()
                hub = capture_second_frame(scope, nav, label="hub", output=output)
                hub_sha = frame_sha(hub)
                if hub_tickets(hub, read) != 2:
                    raise NeedsReview("第二批需现场实读每日免费票 2/3")
                operation = uuid.uuid4().hex
                route = daily.local_path(output.evidence_dir / scope.day / operation)
                if route.exists() or operation == first.operation_id:
                    raise NeedsReview("独立第二批操作号冲突")

                def create_request(path, record):
                    if path != journal.request_path:
                        raise NeedsReview("第二批请求路径与首批操作不符")
                    wait_ready()
                    require_production_idle()
                    scope.read_catalog(daily.RACE)
                    _, verified_first, existing, current = second_records(scope, resume)
                    if (existing is not None or current != first or verified_first != first
                            or earlier_dispatch_unknown(scope, resume, current_job=recovery_job)):
                        raise NeedsReview("已有第二批、派发未知或首批原账本变化")
                    if check_first_binding is not None:
                        check_first_binding()
                    archive_normal_first(output, native, first)
                    binding = second_binding(scope, resume, first, hub, recovery_job)
                    if (binding["summary_sha256"], binding["debit_sha256"], binding["hub_sha256"]) != (
                            summary_sha, debit_sha, hub_sha):
                        raise NeedsReview("第二批准入核验帧已变化")
                    if time.monotonic() - observed >= 30:
                        raise NeedsReview("第二批大厅新帧已过期")
                    payload = {**record, "continuation": binding}
                    write_record(path, payload)
                    if read_record(path) != payload:
                        raise NeedsReview("第二批请求落盘读回不符")
                    journal.request = payload

                outcome = navigation_request(output.evidence_dir, scope.day, settings, first,
                    operation_id=operation, difficulty_catalog=catalog, create_request=create_request)
                if journal.request is None:
                    raise NeedsReview("已有第二批请求，保留原意图")
                return outcome

            run_daily_race(nav, journal, output.evidence_dir, read_settings=scope.read_settings,
                          read_difficulty_catalog=scope.read_catalog, start_successor=start_successor)
        elif run == first or run.phase == "prepared":
            require_catalog_source(scope.read_catalog(daily.RACE), read_device_source)
            frame = capture_second_frame(scope, nav, label="pending", output=output)
            page = identify(frame)["sid"]
            if page == "daily_batch_summary":
                read_normal_summary(frame, nav.ocr_saved_frame, 2)
            raise NeedsReview(f"第二批有待核请求或派发，缺少可归属的提交意图；只读后继 {page}")
        else:
            operation = daily.ResumeIdentity(resume.original_job, run.operation_id)
            path = second_request_path(scope, resume)

            archive_sha = hashlib.sha256(read_bytes(first_archive_path(scope, resume))).hexdigest()

            def check_binding():
                if check_first_binding is not None:
                    check_first_binding()
                if (read_record(path) != request
                        or hashlib.sha256(read_bytes(first_archive_path(scope, resume))).hexdigest()
                        != archive_sha):
                    raise NeedsReview("待核第二批原请求或首批归档已变化")

            journal = ResumeJournal(scope, operation, historical=False, check_binding=check_binding,
                                    output=presubmit, second=True)
            if run.phase == "result_saved" and not journal.controls.is_file():
                raise NeedsReview("原第二批汇总已保存但缺少原返回意图，保留现场")
            run_daily_race(ResumeNavigation(nav_lib, journal), journal, output.evidence_dir,
                          read_settings=scope.read_settings)
    except TaskInputGateError as exc:
        raise NeedsReview(str(exc)) from exc
    finally:
        os.environ["MAAUMA_CONNECTION_JOB"] = recovery_job

    _, _, request, final = second_records(scope, resume)
    if request is None or final.operation_id != request["operation_id"] or final.phase != "completed":
        raise NeedsReview("同会话第二批尚未完整结算")
    return 0


class DailyNormalEngine(server.Engine):
    """The production job worker with admission restricted to one isolated daily job."""

    def __init__(self, scope, config, *, resume=None, second=False, presubmit=False):
        super().__init__()
        self.scope = scope
        self.config = config
        self.resume = resume
        self.second = second
        self.presubmit = presubmit
        self.settle_presubmit = not second and isinstance(resume, daily.PresubmitSettlementIdentity)
        self.mode = ("presubmit-settle" if self.settle_presubmit else "presubmit" if presubmit else
                     "second" if second else "resume")
        switch = {"presubmit-settle": PRESUBMIT_SETTLE_SWITCH, "presubmit": PRESUBMIT_SWITCH,
                  "second": SECOND_SWITCH, "resume": RESUME_SWITCH}[self.mode]
        self.script = ([str(daily.SCRIPT), "--engine-owned"] if resume is None
                       else [str(RESUME_SCRIPT), switch])
        self.job_id = None
        self._daily_proof = None
        self._daily_claimed = False
        self._daily_claim_lock = threading.Lock()

    def _admit_job(self, job):
        with self._daily_claim_lock:
            if self.job_id is not None or job.get("script") != self.script:
                return False
            self.scope.check()
            require_production_paused()
            self.job_id = job["id"]
            if self.resume is None:
                binding = {"scope": asdict(self.scope), "job": self.job_id, "task": daily.TASK,
                           "race": daily.RACE, "difficulty": daily.DIFFICULTY,
                           "tickets_before_count_after": daily.TICKET_PLAN}
                write_record(self.scope.directory / "session.json", binding)
            else:
                if self.job_id in (self.resume.original_job, getattr(self.resume, "presubmit_job", None),
                                   getattr(self.resume, "settlement_job", None)):
                    raise NeedsReview("续核作业号与原作业碰撞")
                if not self.presubmit:
                    write_record(second_output(self.scope, self.resume).directory /
                                 f"{self.mode}-{self.job_id}.json",
                                 {**asdict(self.resume), "job": self.job_id})
            return super()._admit_job(job)

    def _check_script_feature(self, argv):
        if (threading.current_thread() is not self.worker or self.job_id is None
                or argv != self.script):
            raise NeedsReview("原隔离任务或正式脚本身份不符")
        self.scope.check()
        self.scope.read_settings()
        self.scope.read_catalog(daily.RACE)
        require_production_paused()

    def _start_loading(self, job_id):
        require_production_paused()
        self.scope.check()
        if self.presubmit:
            require_production_idle()
            presubmit_request(self.scope, self.resume)
        elif self.resume is not None:
            require_production_idle()
            if self.settle_presubmit:
                _, run, _, _ = presubmit_settlement_records(self.scope, self.resume)
                completed = run.phase == "completed"
            elif self.second:
                _, first, _, run = second_records(self.scope, self.resume)
                completed = run != first and run.phase == "completed"
            else:
                _, run, _ = resume_records(self.scope, self.resume)
                completed = run.phase == "completed"
            if completed:
                raise NeedsReview("指定批次已完成，停止派发")
        if (job_id != self.job_id
                or device.load_runtime_config() != self.config
                or device.resolve_mumu_address(config=self.config) != self.scope.address):
            raise NeedsReview("实例地址或父任务与原隔离会话不符")
        if self.presubmit:
            if getattr(self, "_device_lease", None) is None:
                raise NeedsReview("报名之前恢复缺少父引擎设备锁")
            output = require_unused_presubmit(self.scope)
            output.directory.mkdir(exist_ok=False)
            write_record(output.launch_file, presubmit_launch(self.resume, job_id))
            frames = output.evidence_dir
            frames.mkdir()
        elif self.settle_presubmit:
            frames = presubmit_output(self.scope).settlement_dir
            frames.mkdir(exist_ok=True)
        else:
            frames = second_output(self.scope, self.resume).evidence_dir
        filename = "loading.png" if self.resume is None else f"loading-{self.mode}-{job_id}.png"
        frame = daily.local_path(frames / filename)
        super()._start_loading(job_id, frame=frame, address=self.scope.address)

    def ensure_game(self, wait=300.0, need_home=True, training_start=False):
        # This test requires the selected instance already in game. The normal preflight
        # may restart the title and synchronize the production resource ledger.
        if self.stop_flag.is_set() or training_start or (need_home and self.resume is None):
            return False
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            self._check_loading()
            snapshot = self.loading_snapshot()
            if snapshot["game_ready"] and not snapshot["loading"]:
                return True
            self.stop_flag.wait(0.2)
        return False

    def _recover_stalled_connection(self):
        # The isolated CLI classifies its own frames. Generic failures must not
        # invoke the production recovery path or perform another device query.
        return

    def _recover_loading_timeout(self, exc):
        self._stop_owned_process()
        if isinstance(exc, GameConnectionPending):
            return
        raise NeedsReview("隔离任务保留未决现场，未发起重登")


    def _run_script_process(self, argv, timeout=600.0):
        self._check_script_feature(argv)
        self._daily_proof = secrets.token_hex(32)
        binding = {"scope": asdict(self.scope), "job": self.job_id,
                   "url": self._loading_url, "proof": self._daily_proof}
        if self.resume is None:
            argv = [*argv, "--isolated-normal-test"]
        else:
            binding[self.mode] = asdict(self.resume)
        with tempfile.TemporaryFile(mode="w+b") as launch:
            launch.write(json.dumps(binding).encode("utf-8") + b"\n")
            launch.seek(0)
            try:
                return super()._run_script_process(argv, timeout, stdin=launch)
            except GameConnectionPending as exc:
                raise GameConnectionPending("隔离 CLI 已核实連線錯誤，保留原任务待核") from exc

    def daily_permit(self, key, requested_job):
        # Called after the original Handler validates the task key and monitor.
        if (not self._loading_key or not secrets.compare_digest(key or "", self._loading_key)
                or getattr(self, "_device_lease", None) is None or self._loading_monitor is None
                or self._loading_job_id != self.job_id
                or self._loading_monitor._address != self.scope.address or self.stop_flag.is_set()):
            raise NeedsReview("隔离许可与当前租约、监控地址或任务不符")
        self.scope.check()
        self.scope.read_settings()
        require_production_paused()
        with self._daily_claim_lock:
            if self.resume is not None and not self._daily_claimed:
                attempt = (presubmit_output(self.scope).launch_file if self.presubmit else
                           second_output(self.scope, self.resume).directory /
                           f"{self.mode}-{self.job_id}.json")
                if read_record(attempt) != {**asdict(self.resume), "job": self.job_id}:
                    raise NeedsReview("续核子作业记录与原绑定不符")
            if requested_job is None:
                if not self._daily_claimed:
                    raise NeedsReview("隔离子进程尚未领取本次许可")
                return {}
            if (requested_job != self.scope.launch_identity(
                    self.job_id, self.resume, second=self.second, presubmit=self.presubmit)
                    or self._daily_proof is None or self._daily_claimed):
                raise NeedsReview("隔离子进程任务不符或本次许可已领取")
            self._daily_claimed = True
            proof, self._daily_proof = self._daily_proof, None
            return {"daily_proof": proof}


class DailyPermitHandler(server.Handler):
    def do_GET(self):
        if self.path not in ("/api/loading/permit", "/api/loading/state"):
            return self.send_error(404)
        return super().do_GET()

    def do_POST(self):
        self.send_error(404)

    def _json(self, data, status=200):
        engine = self.server.daily_loading_engine
        if status == 200 and data.get("ok") is True:
            try:
                requested_job = self.headers.get("X-MaaUma-Daily-Job")
                if requested_job is not None and self.path != "/api/loading/permit":
                    raise NeedsReview("仅许可接口可领取隔离任务")
                data = {**data, **engine.daily_permit(self.headers.get("X-MaaUma-Task"), requested_job)}
            except (OSError, ValueError, TypeError, KeyError) as exc:
                return super()._json({"ok": False, "error": str(exc)}, 403)
        return super()._json(data, status)

    def log_message(self, *_):
        pass


def wait_for_job(engine, job):
    jobs = engine.task_queue
    with jobs.all_tasks_done:
        while jobs.unfinished_tasks:
            if not engine.worker.is_alive():
                raise NeedsReview("原引擎线程中途退出，保留隔离派发记录")
            try:
                jobs.all_tasks_done.wait(0.5)
            except KeyboardInterrupt:
                engine.request_stop()
    last = engine.last_result()
    if (not last or last.get("job_id") != job
            or getattr(engine, "_device_lease", None) is not None or engine._script_running()):
        raise NeedsReview("隔离每日作业结果、进程退出或租约释放尚未确认")
    return last


def dispatch_once(engine, scope, *, use_saved_browser_settings=False):
    if use_saved_browser_settings:
        binding = read_record(scope.directory / BROWSER_SETTINGS_BINDING)
        scope.read_catalog(daily.RACE)
        raw = read_bytes(scope.settings_path)
        selected = checked_browser_snapshot(raw, binding, day=scope.day, catalog=scope.catalog_file,
                                            catalog_sha=scope.catalog_sha256)
    plan = scheduler.Scheduler(engine, daily_test=scope)
    if use_saved_browser_settings:
        if plan.settings[daily.TASK] != selected or read_bytes(scope.settings_path) != raw:
            raise NeedsReview("隔离调度未能读回已保存的浏览器设置")
    else:
        plan.update_settings({daily.TASK: {"enabled": True, "race": daily.RACE,
                                          "difficulty": daily.DIFFICULTY}})
        plan = scheduler.Scheduler(engine, daily_test=scope)
    task = plan.task(daily.TASK)
    task.update(enabled=True, max_retries=0)
    plan._set_next_run(daily.TASK, scheduler._now())
    if not plan._save_config() or plan._pick() is not task:
        raise NeedsReview("隔离每日任务未能正式保存或未到可派发时间")

    plan.running = True
    try:
        plan._run_task(task)
        if not plan.current_job_id:
            raise NeedsReview("隔离每日任务未获引擎准入")
        last = wait_for_job(engine, plan.current_job_id)
        plan._finish(last)
        return last, task["last_result"]
    finally:
        plan.running = False


def run_engine(engine, dispatch):
    previous = os.environ.get("MAA_DEVICE_CONFIG")
    os.environ["MAA_DEVICE_CONFIG"] = str(engine.scope.device_file)
    try:
        with server.ThreadingHTTPServer(("127.0.0.1", 0), DailyPermitHandler) as httpd:
            httpd.daily_loading_engine = engine
            engine._loading_url = f"http://127.0.0.1:{httpd.server_port}/api/loading/permit"
            permit_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            permit_thread.start()
            try:
                server.set_state(status="idle")
                engine.worker.start()
                return dispatch()
            finally:
                httpd.shutdown()
                permit_thread.join()
    finally:
        if previous is None:
            os.environ.pop("MAA_DEVICE_CONFIG", None)
        else:
            os.environ["MAA_DEVICE_CONFIG"] = previous


def session_scope(args, session):
    if len(session) != 32 or any(c not in "0123456789abcdef" for c in session):
        raise NeedsReview("隔离每日会话 ID 无效")
    directory = daily.SESSIONS / session
    scope = daily.DailyNormalScope(**read_record(directory / "session.json")["scope"])
    if (scope.directory, scope.day, scope.address, scope.catalog_file) != (
            directory, args.game_day, daily.validate_adb_address(args.address),
            str(args.catalog.resolve())):
        raise NeedsReview("原隔离会话、游戏日、设备地址或目录路径不符")
    return scope


def resume_session(args, *, settle_presubmit=False):
    if settle_presubmit:
        resume = daily.PresubmitSettlementIdentity(args.original_job, args.operation_id, args.presubmit_job)
        scope = session_scope(args, args.settle_presubmit)
    else:
        resume = daily.ResumeIdentity(args.original_job, args.operation_id)
        scope = session_scope(args, args.resume_session)
    historical = scope.day != daily.current_day()
    native = None
    if settle_presubmit:
        journal, run, frame, archive_sha = presubmit_settlement_records(scope, resume, historical=historical)
        resume = replace(resume, archive_sha256=archive_sha)
        from legend_saved_ocr import SavedCatalogOCR

        ocr = SavedCatalogOCR(server.ASSET)
        verify_presubmit_settlement_frames(journal, run, frame, ocr.ocr_saved_frame)
    else:
        journal, run, native = resume_records(scope, resume, historical=historical)
    report = {"session": scope.session, "game_day": scope.day, **asdict(resume),
              "phase": run.phase, "target_count": run.target_count}
    if native is not None:
        report.update(native_transition_frame=native["frame"],
                      native_transition_sha256=native["sha256"])
    if settle_presubmit and args.check_only:
        report.update(status="archive_verified", transition_sha256=frame_sha(frame),
                      tickets_after=run.tickets_after, current_game_day=not historical)
        print(json.dumps(report, ensure_ascii=False), flush=True)
        return 0
    if args.check_only:
        if native is None:
            raise NeedsReview("--check-only 只用于 rc2 原生单次提交的原档")
        report.update(status="archive_verified", transition_sha256=native["sha256"],
                      tickets_after=run.tickets_after, current_game_day=not historical)
        print(json.dumps(report, ensure_ascii=False), flush=True)
        return 0
    if native is not None:
        # Zero device and zero mutation: the rc2 exit is verified read-only and never resumed.
        raise NeedsReview("原 rc2 单次提交只做归档核对，父进程不进入设备或输入")
    if historical:
        print(json.dumps({**report, "status": "cross_day"}, ensure_ascii=False), flush=True)
        return 2
    scope.read_catalog(daily.RACE)
    if run.phase == "completed":
        print(json.dumps({**report, "status": "completed", "tickets_after": run.tickets_after},
                         ensure_ascii=False), flush=True)
        return 0
    if run.phase == "result_saved" and not journal.controls.is_file():
        raise NeedsReview("原汇总已保存但缺少原返回意图，保留现场")

    require_production_idle()
    config = device.load_runtime_config(config_path=scope.device_file)
    if (config.instance_index, config.adb_address) != (1, scope.address):
        raise NeedsReview("续核设备配置与原实例地址不符")
    engine = DailyNormalEngine(scope, config, resume=resume)

    def dispatch():
        source = SETTLEMENT_SOURCE if settle_presubmit else "隔离每日竞赛原批次结算续核"
        job = engine.submit_script(engine.script, source=source)
        if not job:
            raise NeedsReview("原批次续核未获引擎准入")
        return wait_for_job(engine, job)

    last = run_engine(engine, dispatch)
    historical = scope.day != daily.current_day()
    if settle_presubmit:
        _, run, _, _ = presubmit_settlement_records(scope, resume, historical=historical)
    else:
        _, run, _ = resume_records(scope, resume, historical=historical)
    rc = last.get("script_rc")
    if historical:
        status, rc = "cross_day", 2
    elif run.phase == "completed" and rc == 0 and last["ok"] is True:
        status = "completed"
    else:
        status, rc = "needs_review", 79 if rc == 79 else 2
    report.update(phase=run.phase, status=status, rc=rc, tickets_after=run.tickets_after,
                  resume_engine=last)
    if not historical:
        write_record(scope.directory / f"{engine.mode}-{engine.job_id}-result.json", report)
    print(json.dumps(report, ensure_ascii=False), flush=True)
    return rc


def continue_second_batch(args):
    scope = session_scope(args, args.continue_second_batch)
    resume = (presubmit_second_identity(scope, args.presubmit_job, args.operation_id,
                                      args.original_job, args.presubmit_settlement_job)
              if args.presubmit_job is not None else daily.ResumeIdentity(args.original_job, args.operation_id))
    output = second_output(scope, resume)
    historical = scope.day != daily.current_day()
    _, first, request, run = second_records(scope, resume, historical=historical)
    if original_native_archive_only(scope, resume):
        # The first batch came from an rc2 audit: read it back, but never start or observe a
        # second batch (that would read a device, spend tickets or rewrite the ledger).
        raise NeedsReview("原 rc2 单次提交只做归档核对，不进入第二批派发")
    report = {"session": scope.session, "game_day": scope.day, "original_job": resume.original_job,
              "first_operation_id": first.operation_id, "catalog_sha256": scope.catalog_sha256,
              "archive": str(first_archive_path(scope, resume)),
              "request": str(second_request_path(scope, resume)),
              **second_parent_binding(resume)}

    def finish(rc, status, request, run, *, engine=None, last=None):
        report.update(status=status, rc=rc, first_tickets_after=first.tickets_after,
                      second_operation_id=request["operation_id"] if request else None,
                      second_phase=run.phase if run != first else request["phase"] if request else None,
                      second_tickets_after=run.tickets_after if run != first else None)
        if engine is not None:
            report["second_engine"] = last
            report["attempt"] = "observe" if observing else "start"
            if not historical:
                write_record(output.directory / f"second-{engine.job_id}-result.json", report)
        print(json.dumps(report, ensure_ascii=False), flush=True)
        return rc

    if isinstance(resume, daily.PresubmitSecondIdentity):
        from legend_saved_ocr import SavedCatalogOCR

        journal, completed, transition, _, check_binding = presubmit_first_completion(
            scope, resume, historical=historical)
        if first != completed:
            raise NeedsReview("首批账本在第二批预检期间变化")
        verify_presubmit_settlement_frames(journal, first, transition, SavedCatalogOCR(server.ASSET).ocr_saved_frame)
        check_binding()
        if args.check_only:
            if historical:
                next_action = "cross_day"
            elif run != first and run.phase == "completed":
                next_action = "completed"
            elif request is not None or earlier_dispatch_unknown(scope, resume):
                next_action = "observe"
            else:
                next_action = "start"
            report.update(current_game_day=not historical, next_action=next_action)
            return finish(0, "archive_verified", request, run)
    if historical:
        return finish(2, "cross_day", request, run)
    scope.read_catalog(daily.RACE)
    if run != first and run.phase == "completed":
        return finish(0, "completed", request, run)
    if run.phase == "result_saved":
        operation = daily.ResumeIdentity(resume.original_job, run.operation_id)
        if not ResumeJournal(scope, operation, historical=False, second=True,
                             output=output if output is not scope else None).controls.is_file():
            raise NeedsReview("原第二批汇总已保存但缺少原返回意图，保留现场")

    require_production_idle()
    config = device.load_runtime_config(config_path=scope.device_file)
    if (config.instance_index, config.adb_address) != (1, scope.address):
        raise NeedsReview("第二批设备配置与原实例地址不符")
    observing = request is not None or earlier_dispatch_unknown(scope, resume)
    engine = DailyNormalEngine(scope, config, resume=resume, second=True)

    def dispatch():
        job = engine.submit_script(engine.script, source="隔离每日竞赛同会话第二批")
        if not job:
            raise NeedsReview("同会话第二批未获引擎准入")
        return wait_for_job(engine, job)

    last = run_engine(engine, dispatch)
    historical = scope.day != daily.current_day()
    _, _, request, run = second_records(scope, resume, historical=historical)
    rc = last.get("script_rc")
    if historical:
        status, rc = "cross_day", 2
    elif run != first and run.phase == "completed" and rc == 0 and last["ok"] is True:
        status = "completed"
    else:
        status, rc = "needs_review", 79 if rc == 79 else 2
    return finish(rc, status, request, run, engine=engine, last=last)


BATCH_PHASES = ("prepared", "submitting", "submitted", "result_saved", "completed")


def session_readback(args):
    """D8 同会话只读读回：只用原请求、归档和原生账本，不碰设备也不写文件。

    批次归属由原请求链决定（request.json 是首批、request-after-<首批操作号>.json 是第二批）；
    两批齐备时直接复用第二批的原生归属校验（原作业回执、首批归档、扣票与起点帧绑定全部重核一遍），
    首批未结算时才按原请求、归档和账本自行归属。状态投影复用 WebUI 的只读汇总。

    CLI 的 ``--read-state`` 与副本自身的专用 GET 走这一个函数：前者只再多做一次 JSON
    打印与原退出码，后者直接用返回的回执投影，不必重定向 stdout。

    两处防伪：一是原目录按真内容重读并与登记摘要比对（见下），不凭会话文件自述；
    二是开头与结尾各取一次可写输入的元数据，读回期间被并发写入就只报待核，
    不把分段读取拼成一个假的 completed。
    """
    scope = session_scope(args, args.read_state)
    historical = scope.day != daily.current_day()
    scope.check(require_current=not historical)
    session = read_record(scope.directory / "session.json")

    # 目录身份不能只凭文件自述：session.json 的 scope 与每条请求里的 catalog_sha256
    # 都只是登记值，原目录即使被整体换掉也与它们自洽。这里复用原 reader
    # （checked_catalog）按原游戏日把真内容重新读一遍——原帧、设备来源、完整性与
    # observed_at 的游戏日都由它自己核，本函数只补"内容摘要与登记值一致"。
    # 历史日早已越过 next_game_day_boundary 的缓存截止，按目录自身的取证时刻定端点，
    # 不让过期政策误拒历史读回；当前日仍用真实时钟，过期就是过期。
    anchor = None
    if historical:
        original = read_record(Path(scope.catalog_file))
        observed = original["observed_at"]
        if type(observed) is not str:
            raise NeedsReview("原目录缺少取证时间")
        try:
            anchor = datetime.fromisoformat(observed)
        except ValueError:
            raise NeedsReview("原目录取证时间无效") from None
    if catalog_digest(daily.checked_catalog(Path(scope.catalog_file), scope.day,
                                            now=anchor)) != scope.catalog_sha256:
        raise NeedsReview("隔离每日目录内容与登记摘要不符")

    output = presubmit_output(scope) if present(scope.directory / "presubmit") else scope
    if output is not scope and present(scope.state_dir / STATE_FILENAME):
        raise NeedsReview("原会话同时候选两处账本，无法确定读回目标")
    day_dir = daily.local_path(output.evidence_dir / scope.day)
    journal = DailyBatchJournal(daily.local_path(output.state_dir / STATE_FILENAME))

    def touch_signature():
        """读回期间可能被并发写入的输入；只取元数据不读内容，供结尾比对。

        读回是多次独立读取（账本、请求、归档、目录清单、状态汇总），单看每一次都可能
        已经完成，合起来却不是一个快照。这里在开头与结尾各取一次同一组元数据。
        """

        def stat(path):
            try:
                info = path.stat()
            except FileNotFoundError:
                return None
            return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)

        return (stat(journal.path), stat(journal.marker), journal.lock.exists(),
                present(sidecar(journal.path)),
                tuple(sorted(item.name for item in day_dir.iterdir())) if present(day_dir) else None,
                tuple(sorted(item.name for item in output.evidence_dir.glob("completed-*.json"))),
                stat(output.state_dir / STATE_FILENAME))

    before = touch_signature()
    daily.local_path(journal.marker)
    if present(sidecar(journal.path)):
        raise NeedsReview("同会话只读读回只接受原生账本")
    head = journal.load()

    report = {"session": scope.session, "game_day": scope.day, "original_job": session["job"],
              "current_game_day": not historical, "device_action": False, "writes": 0}
    batches = []
    first_request_path = day_dir / "request.json"
    if present(first_request_path):
        request = read_record(first_request_path)
        first_operation = request["operation_id"]
        resume = daily.ResumeIdentity(session["job"], first_operation)
        check_request(scope, request, first_operation, None, phase=request["phase"])
        archive = daily.local_path(output.evidence_dir / f"completed-{first_operation}.json")

        # 同日证据目录只允许该请求链的原请求与对应路线，归档须与账本一一对应。
        def check_hygiene(requests, operations, archives):
            routes = {day_dir / operation for operation in operations}
            if (set(day_dir.iterdir()) - set(requests) - routes
                    or any(route.exists() and not route.is_dir() for route in routes)
                    or set(output.evidence_dir.glob("completed-*.json")) != archives):
                raise NeedsReview("同日证据目录混入不属于该请求链的记录或归档")

        successor = daily.local_path(day_dir / f"request-after-{first_operation}.json")
        if present(successor):
            successor_request = read_record(successor)
            second_operation = successor_request["operation_id"]
            if second_operation == first_operation:
                raise NeedsReview("第二批操作号与首批相同")
            if not present(archive):
                raise NeedsReview("第二批请求存在但缺少首批归档")
            if output is not scope:
                parent = successor_request["continuation"]["presubmit"]
                resume = presubmit_second_identity(scope, parent["job"], first_operation,
                                                  session["job"], parent["settlement_job"])
            _, first, successor_request, run = second_records(
                scope, resume, historical=historical, dispatching=False)
            check_hygiene((first_request_path, successor), (first_operation, second_operation),
                          {archive})
            batches.append({"batch": "first", "operation_id": first_operation, "recorded": True,
                            "phase": first.phase, "tickets_before": first.tickets_before,
                            "tickets_after": first.tickets_after, "target_count": first.target_count,
                            "summary_count": first.summary_count})
            if run == first:
                # 请求已落盘而账本仍停在首批：原派发结果未回写，只能按请求阶段报告。
                batches.append({"batch": "second", "operation_id": second_operation, "recorded": False,
                                "phase": successor_request["phase"],
                                "tickets_before": first.tickets_after, "tickets_after": None})
            else:
                batches.append({"batch": "second", "operation_id": second_operation, "recorded": True,
                                "phase": run.phase, "tickets_before": run.tickets_before,
                                "tickets_after": run.tickets_after, "target_count": run.target_count,
                                "summary_count": run.summary_count})
        else:
            if head is not None and head.operation_id != first_operation:
                raise NeedsReview("缺少第二批请求但原生账本已越过首批")
            check_hygiene((first_request_path,), (first_operation,),
                          {archive} if present(archive) else set())
            if head is None and not present(archive):
                # 请求已落盘而账本尚未初始化：只能按请求阶段报告，消耗仍未核实。
                batches.append({"batch": "first", "operation_id": first_operation, "recorded": False,
                                "phase": request["phase"], "tickets_before": daily.TICKET_PLAN[0][0],
                                "tickets_after": None})
            else:
                if present(archive):
                    if head is None:
                        # 账本与身份标记都已缺失：只按原归档自身的实例号把归档读通，再报缺账本。
                        raw = read_bytes(archive)
                        payload = json.loads(raw.decode("utf8"),
                                             object_pairs_hook=DailyBatchJournal._object)
                        first, _ = journal._decode_record(raw, payload["instance_id"])
                    else:
                        first, _ = journal._decode_record(read_bytes(archive), journal._identity())
                        if head.phase != "completed" or read_bytes(journal.path) != read_bytes(archive):
                            raise NeedsReview("原首批归档与原生账本不符")
                else:
                    if head.phase == "completed":
                        raise NeedsReview("原生账本已完成但缺少首批归档")
                    first = head
                if ((first.operation_id, first.day, first.race, first.difficulty, first.batch,
                        first.target_count) != (first_operation, scope.day, daily.RACE,
                                                daily.DIFFICULTY, True, 1)
                        or first.phase not in BATCH_PHASES):
                    raise NeedsReview("原生账本无法归属该首批单场")
                if head is None:
                    raise NeedsReview("首批归档缺少对应的原生账本与身份标记")
                if first.phase == "completed":
                    # 首批汇总、扣票在报名之前恢复的 settlement 目录，原生会话才落在会话证据目录。
                    evidence = scope if output is scope else ResumeJournal(
                        scope, resume, historical=historical, output=output)
                    check_first(scope, first, first_operation, evidence=evidence)
                batches.append({"batch": "first", "operation_id": first_operation, "recorded": True,
                                "phase": first.phase, "tickets_before": first.tickets_before,
                                "tickets_after": first.tickets_after, "target_count": first.target_count,
                                "summary_count": first.summary_count})
    else:
        # 没有原请求时证据目录只能是空壳：多余路线或归档无法归属。
        if ((set(day_dir.iterdir()) if present(day_dir) else set())
                or set(output.evidence_dir.glob("completed-*.json"))):
            raise NeedsReview("原请求缺失但证据目录仍有无法归属的记录")

    from feature_state import read_feature_state

    state = read_feature_state(output.state_dir, daily.TASK)
    # 结尾按开头同一组元数据复核：读取期间若又被并发写入（或清单中途变化），
    # 各段的「已完成」不再属于同一快照，只能报待核，不得报 completed。
    stable = touch_signature() == before
    if not batches:
        # 空批次只能投影账本状态；归档投影待核时不能对外报 observed。
        status = state["status"] if "archive_status" not in state else "needs_review"
    elif (stable and len(batches) == 2
            and all(batch["recorded"] and batch["phase"] == "completed" for batch in batches)
            and state["status"] == "observed" and state["unresolved"] == 0
            and "archive_status" not in state):
        status = "completed"
    else:
        status = "needs_review"
    report.update(status=status, calendar=state.get("calendar"), batches=batches,
                  first_operation_id=batches[0]["operation_id"] if batches else None,
                  second_operation_id=batches[1]["operation_id"] if len(batches) == 2 else None,
                  state=state)
    return report


def read_session_state(args):
    """CLI ``--read-state``：原 JSON 与原退出码（completed→0，其余→2）不变。

    本模式不读 ``--check-only``（读回自带状态与退出码），组合在 ``main`` 里按参数错拒绝。
    """
    report = session_readback(args)
    print(json.dumps(report, ensure_ascii=False), flush=True)
    return 0 if report["status"] == "completed" else 2


def observation_at(moment):
    """观察节点的当日时刻，固定写成 +08:00；跨 05:00 的日期由读者按游戏日还原。"""
    return moment.astimezone(CHINA).timetz().isoformat()


def write_presubmit_post_exit(scope, output, resume, last):
    """登记首批单次提交作业退出后的观察与退出后只读租约，供 --settle-presubmit 复核。

    两份产物全部取自退出现场已成物的证据：结果帧必须早于作业退出落盘，账本阶段与
    票数取原账本，时间取真实写盘/退出时刻。这里才重新取设备锁，用它夹住观察窗口，
    证明这段只读复核期间没有别的协作进程动过设备；全程不回设备、不输入、不重试。
    """
    from device_lease import DeviceLease

    job, exited = last["job_id"], last["ts"]
    ledger = daily.local_path(output.state_dir / STATE_FILENAME)
    run = DailyBatchJournal(ledger).load()
    if run is None:
        raise NeedsReview("首批提交后缺少原账本，无法登记退出观察")
    frames = [daily.local_path(frame) for frame in output.evidence_dir.glob("settle_*.png")
              if NATIVE_RESULT_NAME.fullmatch(frame.name) is not None
              and frame.stat().st_mtime <= exited + 0.5]
    if not frames:
        raise NeedsReview("首批提交后缺少退出前的唯一结果帧，无法登记退出观察")
    # 提交后结果页可能被重读多次，退出前最后落盘的那张才是退出时留在屏上的原帧。
    frame = max(frames, key=lambda path: path.stat().st_mtime)
    lease = DeviceLease().acquire()
    acquired = datetime.now(timezone.utc)
    try:
        observation = {
            **asdict(resume), "session": scope.session, "game_day": scope.day,
            "engine_job": job, "formal_retry_count": PRESUBMIT_FORMAL_RETRY_COUNT,
            "archive_check": POST_EXIT_ARCHIVE_CHECK,
            "ledger": ledger.relative_to(output.directory).as_posix(),
            "journal_phase": run.phase, "post_exit_lease": POST_EXIT_LEASE,
            "tickets": dict(confirmed_before=run.tickets_before, capacity=daily.TICKET_PLAN[0][0],
                            confirmed_after=run.tickets_after,
                            planned_after_batch_1=daily.TICKET_PLAN[0][2],
                            planned_after_batch_2=daily.TICKET_PLAN[1][2]),
            "nodes": [
                {"at": observation_at(datetime.fromtimestamp(ledger.stat().st_mtime, timezone.utc)),
                 "observed": "首批 1 場，最終「參賽！」輸入發出一次"},
                {"at": observation_at(datetime.fromtimestamp(frame.stat().st_mtime, timezone.utc)),
                 "evidence": frame.relative_to(output.directory).as_posix(),
                 "sha256": frame_sha(frame)},
                {"at": observation_at(datetime.fromtimestamp(exited, timezone.utc)),
                 "evidence": "result.json", "exit_code": last["script_rc"]}]}
        write_record(output.directory / POST_EXIT_OBSERVATION, observation)
    finally:
        lease.release()
        released = datetime.now(timezone.utc)
    write_record(output.directory / POST_EXIT_LEASE, dict(
        job=job, process_exit=last["script_rc"], status="acquired_and_released",
        acquired_at=acquired.isoformat(), released_at=released.isoformat()))


def retry_presubmit(args):
    resume = daily.ResumeIdentity(args.original_job, args.operation_id)
    scope = session_scope(args, args.retry_presubmit)
    presubmit_request(scope, resume)
    scope.read_catalog(daily.RACE)
    output = require_unused_presubmit(scope)
    report = dict(session=scope.session, game_day=scope.day, **asdict(resume))
    if args.check_only:
        print(json.dumps({**report, "status": "archive_verified"}, ensure_ascii=False), flush=True)
        return 0

    require_production_idle()
    config = device.load_runtime_config(config_path=scope.device_file)
    if (config.instance_index, config.adb_address) != (1, scope.address):
        raise NeedsReview("报名之前恢复设备配置与原实例地址不符")
    engine = DailyNormalEngine(scope, config, resume=resume, presubmit=True)

    def dispatch():
        job = engine.submit_script(engine.script, source="隔离每日竞赛同会话报名之前恢复")
        if not job:
            raise NeedsReview("报名之前恢复未获引擎准入")
        return wait_for_job(engine, job)

    last = run_engine(engine, dispatch)
    rc = last.get("script_rc")
    if not (rc == 0 and last["ok"] is True):
        rc = 79 if rc == 79 else 2
    report.update(status="completed" if rc == 0 else "needs_review", rc=rc, engine=last)
    if (output.launch_file.is_file()
            and read_record(output.launch_file) == presubmit_launch(resume, engine.job_id)):
        write_record(output.directory / "result.json", report)
        write_presubmit_post_exit(scope, output, resume, last)
    print(json.dumps(report, ensure_ascii=False), flush=True)
    return rc


def main():
    children = {RESUME_SWITCH: execute_resume, SECOND_SWITCH: execute_second,
                PRESUBMIT_SWITCH: execute_presubmit,
                PRESUBMIT_SETTLE_SWITCH: lambda: execute_resume(settle_presubmit=True)}
    if len(sys.argv) == 2 and sys.argv[1] in children:
        try:
            return children[sys.argv[1]]()
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            print(f"隔离每日待核：{exc}", flush=True)
            return 2

    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="网页上的同一条只读读回（GET /api/daily/normal/session）默认关闭，需先以 "
               "MAAUMA_DAILY_NORMAL_READBACK=1 启动 tools/webui/server.py 副本才会开启；"
               "本 CLI 的 --read-state 不受该开关影响，也不需要设备。")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run-once", action="store_true")
    mode.add_argument("--resume-session", metavar="SESSION", help="原隔离会话 ID，仅续核原已提交批次")
    mode.add_argument("--continue-second-batch", metavar="SESSION",
                      help="同一隔离会话的独立第二批；操作号须为原首批")
    mode.add_argument("--retry-presubmit", metavar="SESSION",
                      help="接续首次滚动失败且尚未初始化账本的同一会话")
    mode.add_argument("--settle-presubmit", metavar="SESSION",
                      help="只结算同一会话 presubmit 内已提交的首批单场")
    mode.add_argument("--read-state", metavar="SESSION",
                      help="只读读回同一会话两批的账本、票数与游戏日关系；不碰设备、不写文件"
                           "（网页入口需 MAAUMA_DAILY_NORMAL_READBACK=1 启动，本模式不需要）")
    parser.add_argument("--check-only", action="store_true",
                        help="仅离线核对原档案（入口不认 --read-state，组合按参数错拒绝）")
    parser.add_argument("--presubmit-job", help="已发送首批报名的原父作业号")
    parser.add_argument("--presubmit-settlement-job", help="实际结清首批的 --settle-presubmit 作业号")
    parser.add_argument("--game-day", required=True)
    parser.add_argument("--address", required=True)
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--device-config", type=Path)
    parser.add_argument("--saved-browser-settings", type=Path, metavar="PATH",
                        help="仅 --run-once：隔离浏览器保存的 scheduler 快照及同名 .binding.json")
    parser.add_argument("--original-job")
    parser.add_argument("--operation-id")
    args = parser.parse_args()
    presubmit_second = args.continue_second_batch is not None and args.presubmit_job is not None
    if args.check_only and not (args.retry_presubmit or args.settle_presubmit or presubmit_second
                                or args.resume_session):
        parser.error("--check-only requires a presubmit mode or --resume-session")
    if ((args.settle_presubmit is not None and args.presubmit_job is None)
            or (args.presubmit_job is not None and not (args.settle_presubmit or presubmit_second))):
        parser.error("--presubmit-job is required for --settle-presubmit or presubmit second batch")
    if (args.presubmit_settlement_job is not None) != presubmit_second:
        parser.error("presubmit second batch requires --presubmit-job and --presubmit-settlement-job")
    if args.saved_browser_settings is not None and not args.run_once:
        parser.error("--saved-browser-settings requires --run-once")
    if args.run_once:
        if args.device_config is None or args.original_job is not None or args.operation_id is not None:
            parser.error("--run-once requires --device-config and takes no original job or operation")
    elif args.read_state is not None:
        if args.device_config is not None or args.original_job is not None or args.operation_id is not None:
            parser.error("--read-state uses the original session and takes no device config, job or operation")
    elif args.device_config is not None or not args.original_job or not args.operation_id:
        parser.error("session modes require --original-job and --operation-id and use the original device config")

    try:
        if args.read_state is not None:
            return read_session_state(args)
        if args.settle_presubmit is not None:
            return resume_session(args, settle_presubmit=True)
        if args.retry_presubmit is not None:
            return retry_presubmit(args)
        if args.resume_session is not None:
            return resume_session(args)
        if args.continue_second_batch is not None:
            return continue_second_batch(args)
        scope, config = create_scope(day=args.game_day, address=args.address, catalog=args.catalog,
                                     device_config=args.device_config,
                                     saved_browser_settings=args.saved_browser_settings)
        print(json.dumps({"directory": str(scope.directory), **asdict(scope)}, ensure_ascii=False), flush=True)
        engine = DailyNormalEngine(scope, config)
        last, result = run_engine(engine, lambda: dispatch_once(
            engine, scope, use_saved_browser_settings=args.saved_browser_settings is not None))
        from feature_state import read_feature_state
        summary = {"engine": last, "scheduler": result,
                   "daily_race": read_feature_state(scope.state_dir, daily.TASK)}
        print(write_record(scope.directory / "result.json", summary), flush=True)
        rc = last.get("script_rc")
        if result.get("ok") is True and rc == 0:
            return 0
        return rc if type(rc) is int and 1 <= rc <= 125 else 2
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        print(f"隔离每日竞赛待核：{exc}", flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
