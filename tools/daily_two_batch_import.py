"""经独立审阅、按会话归档的双批 NORMAL 历史。"""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import re
from types import MappingProxyType
import uuid

try:
    from . import daily_verified_import as verified
except ImportError:
    import daily_verified_import as verified

SOURCE_ID = "9f1295a166dc4410bb60e9415429f448"
INSTANCE = "912ecdc79e4646da9cc647d7ccf7c47b"
DAY = "2026-12-08"
FIRST = "f6fe87587890458a9f26293338b81029"
SECOND = "d4fc09f6a7454c379cb1786430fa7c6a"
FIRST_JOB = "0b832bfaf7f5"
SECOND_JOB = "6023488872c8"
SESSION = "_debug/daily-normal-e2e/" + SOURCE_ID + "/"
PRE = SESSION + "presubmit/"
NAV = "_debug/d7-d8-navigation-20261208-133817-77e33116/"
ARCHIVE = PRE + f"evidence/completed-{FIRST}.json"
HEAD = PRE + "state/daily_race.json"
MARKER = HEAD + ".initialized"
REQUEST = PRE + f"evidence/{DAY}/request-after-{FIRST}.json"
RECEIPT1 = SESSION + f"presubmit-settle-{FIRST_JOB}-result.json"
RECEIPT2 = PRE + f"second-{SECOND_JOB}-result.json"
HUB = PRE + "evidence/second-hub-577b3af8cc7f46e3b7b73e50b68cf264.png"
FRAMES = (
    (PRE + "settlement/settle_e48822707c78403faa0c4e4e71ee0845.png",
     PRE + "settlement/settle_ba63e5e6b1be4e17a9fee2c0bde1e0df.png"),
    (PRE + "evidence/settle_d72c5052ecda4a6893d00fd59cb3b72c.png",
     PRE + "evidence/settle_8b8aa778af13470e87686dd013a4c241.png"),
)
# 副本以固定摘要核对，任何 JSON 中引用的路径只用于比较。
SOURCE_HASHES = {
    SESSION + "session.json": "b0ae014c2a23d2ba92b263e535d54777936e10ec83576813336f8ce90cfa56ec",
    ARCHIVE: "96abe7fbdf8398263cb688c25b1b4a6882a039bbbcc40e12c0c495ae0bdce528",
    HEAD: "998ccab9d58dd9b42513fd5c44818e2f570fbc97f144eaa27ed1827128377b7a",
    MARKER: "3cbe6c0ebcff49a420f7b3f11e0542a774c59002c44819ec1bb589514c731c23",
    REQUEST: "2724e4d2aa1a6d84620ebdbc1af804f07914544cc4dfaa6fe39f8b67027cdab3",
    RECEIPT1: "80219e9f79cd8e910438e8df009af039a2f71f3e94c20ce50c3f0ec4665aaa38",
    RECEIPT2: "5c357b484e0186c42c81358e754df7f9bf95be3a26dacd748dc61d4091541352",
    HUB: "ee3bc36e039b49299c85a77d9e775a8115e7bfa4133eb617c6eaed3847c698bf",
    FRAMES[0][0]: "293b9f0094a1eba638cf33878cdd49f95fde10b49e0385f3e77260fd39c5c872",
    FRAMES[0][1]: "ed2f5513b8437d60ec5c17136d4d201edf4d875582d8f66303d7dd7fe0d17965",
    FRAMES[1][0]: "560244287836202fb31b5bdbc8edbedb93fb189d533c14f56d581987523f9f57",
    FRAMES[1][1]: "db700b3774f3f9cabe4221c45c105dee8810badbb7bfc3a7f3ab4b707f136a87",
    NAV + "offline-chrome.log": "18245ff7c22dc386470134a8f421aa3aeb7f211fa30a6ab5436c5d890df91d55",
    NAV + "offline-chrome-exit.json": "775d0b51b927d115da557bb65c2ec9025138260e8a2159ecd33e26df8c7a9635",
}
SUFFIX = ".verified-session.json"
INVALID = (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError)
TARGET_FIELDS = ("target_sha256", "target_marker_sha256", "target_legacy_sha256")
PREVIOUS_FIELD = "previous_session_sha256"
APPEND_PREFIX = ".verified-session."


@dataclass(frozen=True)
class NormalSource:
    source_id: str
    instance: str
    day: str
    first: str
    second: str
    first_job: str
    second_job: str
    scope: str
    archive: str
    head: str
    marker: str
    request: str
    receipt1: str
    receipt2: str | None
    hub: str | None
    frames: tuple
    chrome: str
    chrome_exit: str
    hashes: dict
    first_request: str | None = None

    @property
    def run_once(self):
        return self.first_request is not None

    @property
    def scheduler(self):
        return str(PurePosixPath(self.scope).with_name("scheduler.json"))

    @property
    def operations(self):
        return self.first, self.second


# 只登记独立审阅后固定的真实原件和摘要；CLI 不接受路径、清单或自报摘要。
C1_SOURCE = NormalSource(
    SOURCE_ID, INSTANCE, DAY, FIRST, SECOND, FIRST_JOB, SECOND_JOB, SESSION + "session.json",
    ARCHIVE, HEAD, MARKER, REQUEST, RECEIPT1, RECEIPT2, HUB, FRAMES,
    NAV + "offline-chrome.log", NAV + "offline-chrome-exit.json", SOURCE_HASHES,
)
NORMAL_SOURCES = MappingProxyType({C1_SOURCE.source_id: C1_SOURCE})


def admit_source(source):
    """Future entries must refer to one original, reviewed session under the evidence root."""
    if source is C1_SOURCE:
        return
    require(all(re.fullmatch(r"[0-9a-f]{32}", item) for item in
                (source.source_id, source.instance, *source.operations))
            and all(re.fullmatch(r"[0-9a-f]{12}", item) for item in
                    (source.first_job, source.second_job))
            and (source.first_job == source.second_job) == source.run_once
            and datetime.fromisoformat(source.day).date().isoformat() == source.day,
            "新会话来源身份或游戏日格式不符")
    prefix = PurePosixPath("_debug/daily-normal-e2e") / source.source_id
    head = PurePosixPath(source.head)
    scope_dir = head.parent.parent
    require(scope_dir in (prefix, prefix / "presubmit") and head == scope_dir / "state" / verified.STATE_FILENAME
            and source.scope == str(prefix / "session.json") and source.marker == source.head + ".initialized"
            and source.archive == str(scope_dir / "evidence" / f"completed-{source.first}.json")
            and source.request == str(scope_dir / "evidence" / source.day / f"request-after-{source.first}.json"),
            "原账本、归档或续批请求不在同一原会话")
    images = source_images(source)
    if source.run_once:
        require(scope_dir == prefix and source.receipt1 == str(prefix / "result.json")
                and source.first_request == str(prefix / "evidence" / source.day / "request.json")
                and source.receipt2 is None and source.hub is None
                and all(PurePosixPath(path).parent == prefix / "evidence" for path in images),
                "连续双批须使用同一父作业的原回执、请求和原帧")
        extra = (source.first_request, source.scheduler)
    else:
        expected = ("presubmit-settle-" if scope_dir != prefix else "resume-") + source.first_job + "-result.json"
        require(source.receipt1 == str(prefix / expected)
                and source.receipt2 == str(scope_dir / f"second-{source.second_job}-result.json")
                and source.hub is not None, "结算回执或起点帧不属于原会话")
        extra = (source.receipt2,)
    files = (source.scope, source.archive, source.head, source.marker, source.request,
             source.receipt1, source.chrome, source.chrome_exit, *extra, *images)
    require(len(files) == len(set(files)) and set(files) == source.hashes.keys()
            and all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in source.hashes.values())
            and all(PurePosixPath(path).is_relative_to(prefix) and str(PurePosixPath(path)) == path
                    and not any(part in ("..", ".") or re.search(r"[:\\\\]", part)
                                or "test_fixture" in part.casefold() for part in PurePosixPath(path).parts)
                    for path in files)
            and all(PurePosixPath(path).suffix == ".png" for path in images)
            and len({source.hashes[path] for path in images}) == len(images),
            "须固定同一原会话的独立真实凭据和原帧摘要")


def registered_sources():
    for source_id, source in NORMAL_SOURCES.items():
        require(source_id == source.source_id, "登记键与会话不符")
        admit_source(source)
    return NORMAL_SOURCES


def require(condition, reason):
    if not condition:
        raise verified.NeedsReview(reason)


def source_images(source):
    frames = (*source.frames[0], *source.frames[1])
    return frames if source.run_once else (source.hub, *frames)


def checked_frames(source):
    raw = verified.checked_source_files(source.hashes)
    require(all(raw[path].startswith(bytes.fromhex("89504e470d0a1a0a"))
                for path in source_images(source)), "原帧不是 PNG")
    return raw


def source_record(raw, name, encoding):
    value = json.loads(raw[name].decode(encoding), object_pairs_hook=verified.DailyBatchJournal._object)
    require(type(value) is dict and not any("test_fixture" in key.casefold() for key in value),
            "拒绝测试凭据或无效来源记录")
    return value


def run_once_evidence(source, record, scope, chrome, root):
    result = record(source.receipt1)
    engine, outcome, runtime = (result[key] for key in ("engine", "scheduler", "daily_race"))
    config = record(source.scheduler)
    settings = config["settings"]["daily_race"]
    task, = (task for task in config["tasks"] if task["id"] == "daily_race")
    day, race, difficulty = source.day, "moonlight", "normal"
    require((scope["scope"]["session"], scope["scope"]["day"], scope["job"],
             scope["task"], scope["race"], scope["difficulty"], scope["tickets_before_count_after"])
            == (source.source_id, day, source.first_job, "daily_race", race, difficulty, [[3, 1, 2], [2, 2, 0]])
            and (engine["job_id"], engine["source"], engine["tasks"]) == (source.first_job, "调度:每日竞赛", [])
            and engine["ok"] is True and engine["stopped"] is False
            and type(engine["script_rc"]) is int and engine["script_rc"] == 0
            and outcome["ok"] is True and task["last_result"] == outcome
            and task["inflight"] is False and task["next_run"] is None and config["scheduler_enabled"] is False
            and (settings["race"], settings["difficulty"]) == (race, difficulty) and settings["enabled"] is True,
            "同一父作业的会话、Engine 或 Scheduler 未确认成功")
    require(type(engine["ts"]) in (int, float), "父作业结束时间无效")
    finished = datetime.fromtimestamp(engine["ts"], timezone.utc)
    progress, calendar = runtime["progress"], runtime["calendar"]
    require(verified.game_day(finished) == day
            and runtime["status"] == "observed" and runtime["counts"] == {"completed": 1}
            and runtime["unresolved"] == 0 and runtime["device_action"] is False
            and (progress["game_day"], progress["race"], progress["difficulty"], progress["target_count"],
                 progress["result_mode"], progress["summary_count"]) == (day, race, difficulty, 2, "batch_summary", 2)
            and (calendar["current_game_day"], calendar["recorded_game_day"], calendar["relation"],
                 calendar["refresh_timezone"], calendar["refresh_hour"]) == (day, day, "current", "Asia/Shanghai", 5),
            "父作业结束时已跨游戏日或 D8 原生读回不符")
    folder = PurePosixPath(source.scope).parent
    catalog = scope["scope"]["catalog_sha256"]
    require(re.fullmatch(r"[0-9a-f]{64}", catalog), "会话未绑定目录摘要")
    for path, operation, previous in ((source.first_request, source.first, None),
                                      (source.request, source.second, source.first)):
        require(record(path) == {
            "schema": "daily-navigation-request/1", "day": day, "race": race, "difficulty": difficulty,
            "phase": "prepared", "operation_id": operation, "previous_operation_id": previous,
            "catalog_sha256": catalog,
        }, "同一父作业的原请求、前驱或目录摘要不符")
    require(set((root / folder / "evidence" / day).glob("request*.json"))
            == {root / source.first_request, root / source.request}
            and set((root / folder / "evidence").glob("completed-*.json")) == {root / source.archive},
            "原会话须有既定两份请求和唯一首批归档")
    require(chrome["mode"] == "isolated_session_offline_browser"
            and (chrome["evidence_mode"], chrome["session_id"], chrome["game_day"], chrome["job_id"],
             chrome["as_of"], chrome["first_archive_sha256"], chrome["native_journal_sha256"],
             chrome["native_marker_sha256"], chrome["settlement_ticket_readback"])
            == ("run_once", source.source_id, day, source.first_job, finished.isoformat(),
                source.hashes[source.archive], source.hashes[source.head], source.hashes[source.marker], "0/3")
            and type(chrome["engine_script_rc"]) is int and chrome["engine_script_rc"] == 0
            and chrome["scheduler_ok"] is True
            and not {"first_resume_job_id", "second_job_id", "resume_job_id", "presubmit_job_id",
                     "original_job_id", "second_start_job_id", "second_hub_frame_sha256"}.intersection(chrome)
            and chrome["run_once_sha256"] == {
                PurePosixPath(path).relative_to(folder).as_posix(): source.hashes[path]
                for path in (source.scope, source.receipt1, source.scheduler, source.first_request, source.request)
            }, "独立 Chrome 的父作业或原件摘要不符")
    # The parent provides one timestamp. The request chain supplies the batch order.
    return ({"job_completed_at": finished.isoformat()},) * 2


def separate_job_evidence(source, record, scope, chrome, first, second, root):
    request = record(source.request)
    receipt1, receipt2 = record(source.receipt1), record(source.receipt2)
    require((scope["scope"]["session"], scope["scope"]["day"]) == (source.source_id, source.day)
            and (receipt1["session"], receipt1["game_day"], receipt1["original_job"])
            == (receipt2["session"], receipt2["game_day"], receipt2["original_job"])
            == (source.source_id, source.day, scope["job"])
            and receipt1["operation_id"] == receipt2["first_operation_id"] == request["previous_operation_id"] == source.first
            and receipt2["second_operation_id"] == request["operation_id"] == source.second
            and receipt2["catalog_sha256"] == request["catalog_sha256"] == scope["scope"]["catalog_sha256"]
            and (request["schema"], request["day"], request["race"], request["difficulty"], request["phase"])
            == ("daily-navigation-request/1", source.day, "moonlight", "normal", "prepared")
            and receipt1["phase"] == receipt2["second_phase"] == "completed"
            and type(receipt1["target_count"]) is int and receipt1["target_count"] == 1
            and (Path(receipt2["archive"]), Path(receipt2["request"])) == (root / source.archive, root / source.request),
            "会话、操作号、原作业或续批请求链不符")
    require((chrome["mode"], chrome["session_id"], chrome["game_day"], chrome["first_resume_job_id"],
                 chrome["second_job_id"], chrome["first_archive_sha256"], chrome["native_journal_sha256"])
            == ("isolated_session_offline_browser", source.source_id, source.day, source.first_job, source.second_job,
                source.hashes[source.archive], source.hashes[source.head]), "独立 Chrome 双批来源身份不符")
    times = []
    for receipt, engine_key, job in zip((receipt1, receipt2), ("resume_engine", "second_engine"),
                                        (source.first_job, source.second_job), strict=True):
        engine = receipt[engine_key]
        require(receipt["status"] == "completed" and type(receipt["rc"]) is int and receipt["rc"] == 0
                and engine["job_id"] == job and type(engine["script_rc"]) is int and engine["script_rc"] == 0
                and engine["ok"] is True and engine["stopped"] is False, "双批成功回执与 Engine 不符")
        require(type(engine["ts"]) in (int, float), "Engine 完成时间无效")
        finished = datetime.fromtimestamp(engine["ts"], timezone.utc)
        times.append(finished)
        require(verified.game_day(finished) == source.day, "结算作业完成时已跨游戏日")
    presubmit = {}
    if PurePosixPath(source.head).parent.parent.name == "presubmit":
        presubmit = {"presubmit": {"job": receipt1["presubmit_job"], "settlement_job": source.first_job,
                                  "source_sha256": receipt1["archive_sha256"]}}
    require(times[0] < times[1]
            and receipt1["tickets_after"] == receipt2["first_tickets_after"] == first.tickets_after
            and receipt2["second_tickets_after"] == second.tickets_after
            and request["continuation"] == {
                "session": source.source_id, "original_job": scope["job"], "start_job": chrome["second_start_job_id"],
                "archive_sha256": source.hashes[source.archive], "summary_sha256": source.hashes[source.frames[0][0]],
                "debit_sha256": source.hashes[source.frames[0][1]], "hub_frame": Path(source.hub).name,
                "hub_sha256": source.hashes[source.hub], "tickets": first.tickets_after,
                **presubmit}
            and chrome["second_hub_frame_sha256"] == source.hashes[source.hub]
            and receipt2.get("presubmit") == presubmit.get("presubmit"),
            "批次前驱、票数或起点帧不连续")
    return tuple({"completed_at": finished.isoformat()} for finished in times)


def source_snapshot(source=C1_SOURCE):
    root = verified.ROOT
    journal = verified.DailyBatchJournal(root / source.head)
    journal._check_idle(False)
    require(not verified.present(verified.sidecar(journal.path)) and (not source.run_once or not exists(journal.path)),
            "须使用原生来源账本")
    raw = checked_frames(source)

    def record(name, encoding="utf-8-sig"):
        return source_record(raw, name, encoding)

    require(raw[source.marker] == (source.instance + "\n").encode("ascii"), "双批原生账本身份不符")
    first, first_linked = journal._decode_record(raw[source.archive], source.instance)
    second, second_linked = journal._decode_record(raw[source.head], source.instance)
    require(not first_linked and not second_linked and source.first != source.second
            and source.hashes[source.frames[0][0]] != source.hashes[source.frames[1][0]],
            "两批必须有独立操作和不同原生汇总")
    scope = record(source.scope)
    chrome_encoding = "utf-16" if raw[source.chrome].startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    chrome = record(source.chrome, chrome_encoding)
    browser_exit = record(source.chrome_exit)
    require(type(browser_exit["rc"]) is int and type(chrome["browser"]["chrome_rc"]) is int
            and browser_exit["rc"] == chrome["browser"]["chrome_rc"] == 0,
            "独立 Chrome 验收未成功")
    require((first.operation_id, second.operation_id) == source.operations
            and first.tickets_after == second.tickets_before, "两批操作或票数不连续")
    if source.run_once:
        timings = run_once_evidence(source, record, scope, chrome, root)
    else:
        timings = separate_job_evidence(source, record, scope, chrome, first, second, root)
    batches = []
    for run, job, timing, expected, frames, seen in zip(
            (first, second), (source.first_job, source.second_job), timings,
            ((3, 1, 2), (2, 2, 0)), source.frames, chrome["batches"], strict=True):
        before, count, after = expected
        summary, debit = frames
        require(run.day == source.day and run.batch
                and (run.race, run.difficulty, run.phase, run.target_count) == ("moonlight", "normal", "completed", count)
                and (run.tickets_before, run.summary_count, run.tickets_after) == expected
                and (Path(run.summary_evidence), Path(run.debit_evidence)) == (root / summary, root / debit)
                and run.summary_id == source.hashes[summary]
                and seen == {"operation_id": run.operation_id, "phase": "completed", "tickets_before": before,
                             "summary_count": count, "tickets_after": after, "hub_readback": f"{after}/3",
                             "summary_frame_sha256": source.hashes[summary], "debit_frame_sha256": source.hashes[debit]},
                "回执、原账本和独立汇总/扣票帧核验不一致")
        batches.append({"operation_id": run.operation_id, "job_id": job, "game_day": source.day,
                        **timing, "summary_count": count,
                        "historical_rewards": {"tickets_before": before, "tickets_after": after}})
    require(verified.checked_source_files(source.hashes) == raw, "来源在核对期间变化")
    journal._check_idle(False)
    return second, batches


def sidecar(path):
    return path.with_name(path.name + SUFFIX)


def exists(path):
    return (verified.present(sidecar(path)) or
            any(path.parent.glob(path.name + APPEND_PREFIX + "*.json")))


def target_hashes(journal):
    legacy = verified.sidecar(journal.path)
    legacy_digest = (verified.sha(verified.checked_bytes(legacy, verified.MAX_SIDECAR_BYTES))
                     if verified.present(legacy) else "absent")
    return (verified.sha(verified.checked_bytes(journal.path, verified.MAX_JOURNAL_BYTES)),
            verified.sha(verified.checked_bytes(journal.marker, 64)), legacy_digest)


def _target_snapshot(journal, *, allow_lock=False):
    hashes = target_hashes(journal)
    legacy = None
    if hashes[2] == "absent":
        current = journal.load(allow_lock=allow_lock)
    else:
        current, legacy, envelope, _ = verified.connection_snapshot(journal, allow_lock=allow_lock)
        require(current == legacy, "原生账本已推进，须先确认旧归档如何完整保留")
        legacy = envelope["history"]["operation_id"]
    require(target_hashes(journal) == hashes, "目标账本或旧侧车在核对期间变化")
    require(current is not None and current.phase in ("completed", "cancelled"),
            "旧账本存在未决，禁止替换展示或核销")
    require(current.phase != "completed" or current.debit_evidence is not None,
            "旧完成缺扣票证据，不能掩盖")
    return hashes, current, legacy


def check_target(hashes, current, source, legacy_operation):
    native_source = hashes == (source.hashes[source.head], source.hashes[source.marker], "absent")
    require((native_source or (current.day < source.day and current.operation_id not in source.operations))
            and legacy_operation not in source.operations,
            "目标游戏日或原生账本与已验会话冲突")
    require(native_source or current.phase != "completed" or
            (current.batch and current.summary_id is not None),
            "旧完成记录无法随双批归档显示，拒绝发布")


def target_snapshot(journal, *, allow_lock=False):
    hashes, current, legacy_operation = _target_snapshot(journal, allow_lock=allow_lock)
    check_target(hashes, current, C1_SOURCE, legacy_operation)
    return hashes


def sidecar_bytes(hashes, source=C1_SOURCE, previous="absent"):
    value = {"schema_version": 1, "mode": "verified_session_read_only",
             "source_id": source.source_id, "source_instance_id": source.instance,
             "source_operations": list(source.operations), "source_sha256": source.hashes,
             "target": dict(zip(TARGET_FIELDS, hashes, strict=True)), "device_action": False}
    if previous != "absent":
        value[PREVIOUS_FIELD] = previous
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2).encode("utf8")


def append_sidecar(journal, source):
    return journal.path.with_name(journal.path.name + APPEND_PREFIX + source.source_id + ".json")


def archive_paths(journal):
    return set(journal.path.parent.glob(journal.path.name + APPEND_PREFIX + "*.json"))


def history_matches(journal, fingerprints):
    paths = archive_paths(journal)
    base = sidecar(journal.path)
    if verified.present(base):
        paths.add(base)
    return paths == fingerprints.keys() and all(
        verified.sha(verified.checked_bytes(path, verified.MAX_SIDECAR_BYTES)) == digest
        for path, digest in fingerprints.items())


def history_snapshot(journal, hashes, current, legacy_operation, *, allow_lock=False):
    sources = registered_sources()
    base = sidecar(journal.path)
    registered = {append_sidecar(journal, source): source for source in sources.values()}
    paths = archive_paths(journal)
    require(paths <= registered.keys(), "发现未登记的双批侧车")
    archives = []
    if verified.present(base):
        raw = verified.checked_bytes(base, verified.MAX_SIDECAR_BYTES)
        try:
            payload = json.loads(raw.decode("utf8"), object_pairs_hook=journal._object)
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise verified.NeedsReview("双批基础侧车无法解析") from exc
        source_id = payload.get("source_id") if type(payload) is dict else None
        base_source = sources.get(source_id) if type(source_id) is str else None
        require(base_source is C1_SOURCE and append_sidecar(journal, base_source) not in paths,
                "双批基础侧车来源未登记或重复")
        archives.append((base, base_source))
    archives.extend(sorted(((path, registered[path]) for path in paths), key=lambda item: item[1].day))
    previous, last_day, operations = "absent", current.day, set()
    history = []
    fingerprints = {}
    instances = set()
    for path, source in archives:
        check_target(hashes, current, source, legacy_operation)
        require(source.instance not in instances, "双批历史账本身份重复")
        instances.add(source.instance)
        require((not history or source.day > last_day) and not operations.intersection(source.operations),
                "双批历史日期或操作重复")
        current_raw = verified.checked_bytes(path, verified.MAX_SIDECAR_BYTES)
        require(current_raw == sidecar_bytes(hashes, source, previous),
                "双批侧车、前驱摘要或原目标摘要不符")
        run, batches = source_snapshot(source)
        history.append((source, run, batches, previous))
        previous, last_day = verified.sha(current_raw), source.day
        fingerprints[path] = previous
        operations.update(source.operations)
    require(not history or history[0][0] is C1_SOURCE, "缺少既有双批归档，拒绝跳过旧历史")
    require(history_matches(journal, fingerprints), "双批前驱侧车在核对期间变化")
    require(target_hashes(journal) == hashes, "目标账本或旧侧车变化，保留原账本")
    journal._check_idle(allow_lock)
    return history, previous, fingerprints


def projection(journal):
    hashes, current, legacy_operation = _target_snapshot(journal)
    history, _, _ = history_snapshot(journal, hashes, current, legacy_operation)
    require(history, "缺少双批历史")
    batches = []
    if current.phase == "completed" and current.day < history[0][0].day:
        batches.append({
            "operation_id": current.operation_id, "game_day": current.day,
            "race": current.race, "difficulty": current.difficulty,
            "summary_count": current.summary_count, "target_count": current.target_count,
            "historical_rewards": {"tickets_before": current.tickets_before, "tickets_after": current.tickets_after},
        })
    for _, run, session_batches, _ in history:
        batches.extend(dict(batch, race=run.race, difficulty=run.difficulty,
                            target_count=batch["summary_count"]) for batch in session_batches)
    return history[-1][1], batches


def sample_day(now, source=C1_SOURCE):
    sampled = now if now is not None else datetime.now(timezone.utc)
    require(sampled.tzinfo is not None and sampled.utcoffset() is not None, "接入时间必须有时区")
    day = verified.game_day(sampled)
    require(source.day <= day, "来源游戏日在未来，保留原记录")
    return day


def prepare(journal, source, *, allow_lock=False):
    require(all(journal.path.resolve() != (verified.ROOT / item.head).resolve()
                for item in registered_sources().values()), "原生来源账本禁止接入写入")
    hashes, current, legacy_operation = _target_snapshot(journal, allow_lock=allow_lock)
    history, previous, fingerprints = history_snapshot(journal, hashes, current, legacy_operation,
                                                        allow_lock=allow_lock)
    for archived, _, _, predecessor in history:
        if archived == source:
            return hashes, predecessor, True, fingerprints

    check_target(hashes, current, source, legacy_operation)
    require(source is C1_SOURCE or history, "缺少既有双批归档，拒绝跳过旧历史")
    require(not history or (source.day > history[-1][0].day and
                            all(source.instance != archived.instance and
                                not set(source.operations).intersection(archived.operations)
                                for archived, _, _, _ in history)),
            "新会话必须在已归档历史之后且账本身份和操作号不同")
    source_snapshot(source)
    require(history_matches(journal, fingerprints) and target_hashes(journal) == hashes,
            "目标或前驱链在计划期间变化")
    journal._check_idle(allow_lock)
    return hashes, previous, False, fingerprints


def plan(state_root, *, source_id=SOURCE_ID, now=None):
    source = registered_sources().get(source_id)
    require(source is not None, "来源不在已审阅 NORMAL 会话白名单")
    day = sample_day(now, source)
    journal = verified.DailyBatchJournal(Path(state_root) / verified.STATE_FILENAME)
    hashes, previous, connected, _ = prepare(journal, source)
    return {"status": "already_connected" if connected else "ready", "source_id": source.source_id,
            "source_instance_id": source.instance, "source_operation_id": source.second,
            "source_operation_ids": list(source.operations), "game_day": source.day,
            "relation": "current" if day == source.day else "past",
            "target": str(journal.path), **dict(zip(TARGET_FIELDS, hashes, strict=True)),
            PREVIOUS_FIELD: previous, "source_sha256": dict(source.hashes), "device_action": False, "writes": 0}


def connect(state_root, *, expected_target_sha256, expected_marker_sha256, expected_legacy_sha256,
            expected_previous_sha256="absent", source_id=SOURCE_ID, now=None):
    report = plan(state_root, source_id=source_id, now=now)
    source = registered_sources()[source_id]
    expected = (expected_target_sha256, expected_marker_sha256, expected_legacy_sha256)
    require(tuple(report[field] for field in TARGET_FIELDS) == expected, "目标摘要与已审阅计划不符")
    require(report[PREVIOUS_FIELD] == expected_previous_sha256, "既有双批历史摘要与已审阅计划不符")
    if report["status"] == "already_connected":
        return report

    journal = verified.DailyBatchJournal(Path(state_root) / verified.STATE_FILENAME)
    destination = sidecar(journal.path) if source is C1_SOURCE else append_sidecar(journal, source)
    temp = journal.path.with_name(journal.path.name + "." + uuid.uuid4().hex + ".tmp")
    fd = os.open(journal.lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    lock_stat = os.fstat(fd)
    try:
        prepared = prepare(journal, source, allow_lock=True)
        require(prepared[:3] == (expected, expected_previous_sha256, False),
                "加锁后目标或已有历史变化，拒绝发布")
        fingerprints = prepared[3]
        require(not verified.present(destination), "双批侧车并发冲突，重新只读核验")
        payload = sidecar_bytes(expected, source, expected_previous_sha256)
        require(len(payload) <= verified.MAX_SIDECAR_BYTES, "双批侧车超过上限")
        with temp.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        source_snapshot(source)
        sample_day(now, source)
        require(history_matches(journal, fingerprints) and target_hashes(journal) == expected,
                "发布前目标或前驱侧车变化，拒绝发布")
        lock = journal.lock.stat()
        require((lock.st_dev, lock.st_ino) == (lock_stat.st_dev, lock_stat.st_ino), "发布前账本锁变化")
        os.link(temp, destination)
        temp.unlink()
        require(prepare(journal, source, allow_lock=True)[:3] == (expected, expected_previous_sha256, True)
                and verified.checked_bytes(destination, verified.MAX_SIDECAR_BYTES) == payload,
                "发布后目标或侧车变化，保留现场")
        return dict(report, status="connected", writes=1)
    finally:
        if verified.present(temp):
            temp.unlink(missing_ok=True)
        os.close(fd)
        try:
            lock = journal.lock.stat()
        except FileNotFoundError:
            pass
        else:
            if (lock.st_dev, lock.st_ino) == (lock_stat.st_dev, lock_stat.st_ino):
                journal.lock.unlink()
