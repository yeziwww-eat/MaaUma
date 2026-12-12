"""One isolated dispatch through the formal tour Scheduler, Engine and CLI."""
import argparse
from contextlib import ExitStack, chdir, closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "py_libs")]
sys.path.insert(0, str(ROOT / "tools"))

from device_lease import DeviceLease
from tools import tour_run
from tools.nationwide_tour import TOUR_SCHEMA, TourStore
from tools.tour_route import TourRequest, request_outcome, select_tour_request, verify_tour_request
from tools.tour_rotation import successor_key
from tools.tour_submit import TourSubmitError
from tools.tour_verified_source import load_tour_source, source_path
from webui import scheduler, server

CORPUS = ROOT / "_debug/tour-observe-20261208"
ORIGIN = CORPUS / "acceptance-20261208/request"
FIRST_RUN = CORPUS / "sequential-runs/first"
LIVE_DIRECTORY = ROOT / "_debug/tour-sequential-live-20261208"
RUN_DIRECTORY = LIVE_DIRECTORY / "dispatch"
CONFIG = ROOT / "tools/webui/scheduler.json"
DEVICE = ROOT / "device.local.json"
TASK = "nationwide_tour"
ORIGINAL_VENUES = ("sapporo", "hakodate", "niigata")
CHECK_AT = datetime.fromisoformat("2026-12-08T12:05:00+08:00")
PRODUCTION_GATE = scheduler.is_unverified_feature


def utc_now():
    return datetime.now(timezone.utc)


def require(condition, message):
    if not condition:
        raise TourSubmitError(message)


def digest(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def read_json(path):
    return json.loads(Path(path).read_bytes())


def print_json(value):
    print(json.dumps(value, ensure_ascii=False, default=str), flush=True)


def original_request():
    return TourRequest(
        "da67a8b5952a4b4c8330907f871c25d0",
        "8a75143656984bdaadc7954a7eef9e56",
        "78f6fc08dbd7b9943f4425b1d6ce04bfe88aa0c29fdcc095b51f027caa1a40f0",
    )


@contextmanager
def readonly_store(directory):
    store = TourStore(directory / "tour.sqlite3")
    with store.path.open("rb") as stream:
        stream.seek(18)
        require(stream.read(2) == b"\1\1", "原数据库必须为 rollback journal 格式")
    with closing(sqlite3.connect(store.path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        identity = db.execute("SELECT value FROM meta WHERE name='instance_id'").fetchone()
        require(identity is not None and identity[0] == store._identity()
                and db.execute("PRAGMA user_version").fetchone()[0] == TOUR_SCHEMA
                and db.execute("PRAGMA quick_check").fetchone()[0] == "ok", "原账本完整性核验失败")

        @contextmanager
        def transaction():
            yield db

        store._transaction = transaction
        yield store


def inspect_archive(directory, request, *, exact):
    with readonly_store(directory) as store:
        progress = verify_tour_request(store, request)
        source = load_tour_source(source_path(directory, request), store, request)
        require(store.snapshot() == (progress.job,) and store.rotation_cursor() is None
                and progress.job.plan.venue_mode == "specified", "原指定批或自然游标与预期不符")
        if exact:
            slots = tuple((entry["venue_id"], entry["slot"]) for _, entry in sorted(source["entries"].items()))
            require(progress.job.plan.venue_ids == ORIGINAL_VENUES
                    and slots == tuple(zip(ORIGINAL_VENUES, (1, 2, 3))),
                    "原三槽或场地不符")
            if progress.job.state == "completed":
                check_claim_evidence(directory.parent / "live", progress)
        return progress


def check_claim_evidence(live, progress):
    completions = set()
    last_completed = max(progress.venues, key=lambda venue: venue.completion_at)
    for venue in progress.venues:
        journal = read_json(live / f"claim-{progress.job.id}-{venue.ordinal}.json")
        identity = dict(job_id=progress.job.id, ordinal=venue.ordinal, venue_id=venue.venue_id,
                        slot=venue.ordinal + 1, actual_end_at=venue.actual_end_at.isoformat(),
                        claim_evidence=venue.claim_evidence, claim_at=venue.claim_at.isoformat())
        final = Path(journal["completion_frame"])
        require(journal["identity"] == identity and journal["completed"] is True
                and journal["hub_observation"]["evidence"] == str(final) == venue.completion_evidence
                and journal["actions"][-1]["stage"] == "home", "原领取回执或返回大厅证据不符")
        for value in (venue.claim_evidence, venue.completion_evidence, journal["verified_venue_frame"], final):
            frame = Path(value)
            require(frame.parent == live and frame.resolve(strict=True) == frame
                    and frame.is_file(), "原三槽领取帧缺失或移出原证据目录")
        if venue == last_completed:
            hub = journal["hub_observation"]
            require(hub["rotation_slots"] == ["empty"] * 3
                    and [(row["slot"], row["status"], row["blocked"]) for row in hub["slots"]]
                    == [(slot, "empty", False) for slot in (1, 2, 3)], "原批最终大厅缺三个已核空槽")
        completions.add(venue.completion_evidence)
    require(len(completions) == 3, "原三槽缺独立完成帧")


def seed_archive(root, directory, request, expected):
    """Copy real archive bytes under a read transaction into the isolated state."""
    state = root / "tools/webui/state"
    state.mkdir(parents=True)
    with readonly_store(directory) as store:
        require(verify_tour_request(store, request) == expected
                and expected.job.state == "completed"
                and all(row.state == "completed" for row in expected.venues)
                and store.rotation_cursor() is None, "只接受已归档指定批和空游标")
        source = source_path(directory, request)
        load_tour_source(source, store, request)
        for path in (store.path, store.marker, source):
            target = state / path.relative_to(directory)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(path.read_bytes())
    require(verify_tour_request(TourStore(state / "tour.sqlite3"), request) == expected,
            "隔离复制未保留原档案身份")
    return state


def production_guard():
    protected = [CONFIG, CONFIG.with_suffix(".json.bak"), DEVICE, ROOT / "_debug/resource_ledger.json",
                 ROOT / "_debug/resource_ledger.json.bak", ORIGIN / "tour.sqlite3",
                 ORIGIN / "tour.sqlite3.initialized", source_path(ORIGIN, original_request())]
    frozen = {path: digest(path) if path.is_file() else None for path in protected}

    def check():
        cfg = read_json(CONFIG)
        prod = CONFIG.parent / "state/tour.sqlite3"
        require(cfg["scheduler_enabled"] is False
                and cfg["settings"][TASK]["enabled"] is False
                and not any(task.get("inflight") for task in cfg["tasks"])
                and PRODUCTION_GATE(TASK)
                and not prod.exists() and not prod.with_suffix(".sqlite3.initialized").exists()
                and all((digest(path) if path.is_file() else None) == value
                        for path, value in frozen.items()), "生产配置、资源或原证据发生变化")
        return True

    check()
    return check


@contextmanager
def scoped(root, guard, clock, *, offline):
    """The private process points the unchanged code at its isolated paths."""
    import connection_recovery
    import task_input_gate
    from tools import tour_rotation_observer

    observe = tour_rotation_observer.observe_tour_rotation

    def observe_empty_slots(*args, **kwargs):
        proof = observe(*args, **kwargs)
        if proof is not None:
            require(proof.catalog_complete is True and proof.slots == ("empty",) * 3
                    and proof.observation.active_count == 0,
                    "本次顺序验收须有完整目录和三个已核空槽")
        return proof

    web = root / "tools/webui"
    engines = (scheduler, server, tour_run)

    def gate(task):
        if task != TASK:
            return PRODUCTION_GATE(task)
        return guard() is not True

    def attach(stack, obj, name, value):
        old = getattr(obj, name)
        stack.callback(setattr, obj, name, old)
        setattr(obj, name, value)

    def no_http():
        raise TourSubmitError("隔离巡演禁止外部 HTTP 许可")

    with ExitStack() as stack:
        for module in engines:
            attach(stack, module, "is_unverified_feature", gate)
        attach(stack, scheduler, "ROOT", root)
        attach(stack, scheduler, "WEB_DIR", web)
        attach(stack, scheduler, "CFG_FILE", web / "scheduler.json")
        attach(stack, scheduler, "_tour_rotation_clock", clock)
        attach(stack, tour_rotation_observer, "observe_tour_rotation", observe_empty_slots)
        if offline:
            attach(stack, scheduler, "_now", lambda: clock().astimezone().replace(tzinfo=None))
            attach(stack, server, "DeviceLease", lambda: DeviceLease(root / "offline-device.lock"))
        attach(stack, task_input_gate, "wait_ready", no_http)
        attach(stack, connection_recovery, "child_checkpoint", lambda guard: False)
        yield


class IsolatedEngine(server.Engine):
    """Use the formal queue/worker and run the official argparse entry in its owner thread."""

    def __init__(self, root, guard, clock):
        super().__init__()
        self.root, self.guard, self.clock = root, guard, clock
        self.admitted = None
        self.output = []

    def _check_script_feature(self, argv):
        super()._check_script_feature(argv)
        require(threading.current_thread() is self.worker and argv == self.admitted,
                "正式巡演子入口与独占派发不符")
        self.guard()

    def _admit_job(self, job):
        argv = job.get("script")
        if self.admitted is not None or not argv or Path(argv[0]) != self.root / "tools/tour_run.py":
            return False
        self.guard()
        self.admitted = argv
        return super()._admit_job(job)

    def _recover_stalled_connection(self):
        return

    def _recover_loading_timeout(self, exc):
        from task_loading_monitor import GameConnectionPending
        if not isinstance(exc, GameConnectionPending):
            raise TourSubmitError("隔离任务保留原检查点，未发起重登") from exc

    def run_script(self, argv, timeout=600.0):
        import task_input_gate
        self._check_script_feature(argv)
        runtime = self.runtime()
        old = task_input_gate.wait_ready
        old_url = os.environ.get("MAAUMA_LOADING_URL")
        old_key = os.environ.get("MAAUMA_LOADING_KEY")
        # tour_run's parent marker is process-local here. I/O requires the real worker guard.
        os.environ.update(MAAUMA_LOADING_URL="in-process", MAAUMA_LOADING_KEY=self._loading_key)
        task_input_gate.wait_ready = runtime["wait_ready"]
        try:
            return tour_run.main(argv[1:], root=self.root, runtime=runtime,
                                 clock=self.clock, emit=self.output.append)
        except TourSubmitError as exc:
            errors = []
            while exc is not None:
                errors.append(str(exc))
                exc = exc.__cause__
            self.output.append(json.dumps(dict(status="stopped", errors=errors), ensure_ascii=False))
            return 2
        finally:
            task_input_gate.wait_ready = old
            for name, value in (("MAAUMA_LOADING_URL", old_url), ("MAAUMA_LOADING_KEY", old_key)):
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    @staticmethod
    def checkpoint_failed():
        from task_loading_monitor import GameCheckpointFailed
        raise GameCheckpointFailed("巡演准备检查点未通过")


class IsolatedScheduler(scheduler.Scheduler):
    def _ensure_awake(self):
        # The caller already supplied a foreground game or a local replay.
        return self.engine.guard()

    def _record_run(self, *args, **kwargs):
        return


def write_settings(path):
    cfg = dict(scheduler_enabled=False,
               settings={TASK: dict(enabled=True, venue_mode="sequential",
                                    character_mode="lowest_affinity", concurrency=3)},
               tasks=[dict(id=tid, enabled=tid == TASK) for tid in scheduler.KNOWN_TASK_IDS])
    with path.open("x", encoding="utf8") as stream:
        json.dump(cfg, stream, ensure_ascii=False, indent=2)


def dispatch_once(engine, *, existing):
    dispatch = IsolatedScheduler(engine)
    task = dispatch.task(TASK)
    dispatch.running = True
    if existing:
        if task.get("inflight"):
            # Formal restore validates that only started venues with real times may resume.
            continuation = getattr(engine, "checked_continuation", None)
            if continuation is None:
                dispatch._restore_tour_task(task)
            else:
                require(task.get("tour_binding") == continuation, "隔离续查原请求绑定变化")
                task["inflight"] = False
            require(not task.get("inflight"), "原派发尚待核实，禁止重发开始或领取")
        due = scheduler._parse(task.get("next_run"))
        if due is not None and due > scheduler._now():
            return 10, dict(status="waiting", next_run=task["next_run"])
    dispatch._set_next_run(TASK, scheduler._now())
    if dispatch._pick() is not task:
        return 2, dict(status="not_dispatchable", next_run=task["next_run"])
    dispatch._run_task(task)
    if not dispatch.current_job_id:
        result = task.get("last_result") or {"status": "not_dispatched"}
        return (10 if result["status"] == "waiting" else 2), result

    try:
        engine.task_queue.join()
    except KeyboardInterrupt:
        engine.request_stop()
        engine.task_queue.join()
        raise
    last = engine.last_result()
    require(last and last["job_id"] == dispatch.current_job_id
            and engine.is_idle() and engine._loading_monitor is None
            and getattr(engine, "_device_lease", None) is None, "父 Engine 结果或租约释放未核实")
    dispatch._finish(last)
    result = dict(engine=last, scheduler=task["last_result"],
                  next_run=task["next_run"], output=[json.loads(line) for line in engine.output])
    code = last.get("script_rc")
    if task["last_result"]["status"] not in ("waiting", "completed") and code in (None, 0, 10):
        code = 2
    return code, result


def run_once(engine, *, existing):
    server.set_state(status="idle", last=None, current=None, queue=[])
    engine.worker.start()
    return dispatch_once(engine, existing=existing)


def preflight():
    request = original_request()
    progress = inspect_archive(ORIGIN, request, exact=True)
    with readonly_store(ORIGIN) as store:
        outcome = request_outcome(store, request, now=utc_now())
    status = "archive_ready" if progress.job.state == "completed" else (
        "waiting" if outcome["status"] == "waiting" else "await_original_archive")
    print_json(dict(status=status, request=request.job_id, cursor=None,
                    slots=[dict(slot=i+1, venue=v.venue_id, state=v.state, end=v.actual_end_at)
                           for i, v in enumerate(progress.venues)]))
    return {"archive_ready": 0, "waiting": 10, "await_original_archive": 2}[status]


def execute(*, existing, recovery_root=None):
    request = original_request()
    original = inspect_archive(ORIGIN, request, exact=True)
    require(utc_now() >= CHECK_AT and original.job.state == "completed",
            "须等北京时间 12:05 原三槽实际领取并归档")
    guard = production_guard()
    from device import load_runtime_config
    require(Path(os.environ.get("MAA_DEVICE_CONFIG", "")).resolve() == DEVICE
            and load_runtime_config().instance_index == 1, "须使用原 device.local.json 实例 1")

    root = recovery_root or (LIVE_DIRECTORY / "catalog-retry" if existing else RUN_DIRECTORY)
    continuation = None
    require(root.resolve() == root, "隔离目录不可重定向")
    if existing:
        require(root.is_dir(), "没有可续查的隔离首批")
    else:
        root.mkdir(parents=True, exist_ok=False)
    with DeviceLease(root / "run.lock"), chdir(root):
        if existing:
            state = root / "tools/webui/state"
            with readonly_store(state) as store:
                rows = store.snapshot()
                require(store._identity() == request.ledger_id and len(rows) == 2
                        and rows[0] == original.job and rows[1].request_key == successor_key(request)
                        and rows[1].plan.venue_mode == "sequential", "隔离目录缺少唯一顺序首批")
                progress = verify_tour_request(store, select_tour_request(store))
                require(any(item.state == "start_intent" for item in progress.venues)
                        and all(item.state in ("planned", "running", "start_intent")
                                and (item.actual_end_at is None or item.actual_end_at > utc_now())
                                for item in progress.venues), "仅续查未核实的同槽开始后继")
                from dataclasses import asdict
                (pending,) = (item for item in progress.venues if item.state == "start_intent")
                proof_dir = LIVE_DIRECTORY / "pending-slot-check"
                proof = read_json(proof_dir / "result.json")
                frame = Path(proof["frame"])
                permit = read_json(root / "start-permits" / f"slot-{proof['slot']}.json")
                require(proof["status"] == "same_slot_running"
                        and proof["job_id"] == permit["job_id"] == pending.job_id
                        and proof["venue_id"] == permit["venue_id"] == pending.venue_id
                        and permit["ordinal"] == pending.ordinal and permit["intent_frame"] == pending.intent_evidence
                        and frame.parent == proof_dir and digest(frame) == proof["sha256"]
                        and utc_now() < datetime.fromisoformat(proof["actual_end_at"]),
                        "同槽独立读取未核实原开始后继")
                continuation = asdict(select_tour_request(store))
        else:
            state = seed_archive(root, ORIGIN, request, original)
            write_settings(state.parent / "scheduler.json")

        from tour_sequential_native import NativeEngine, execution_summary, native_execution_scope
        from tour_sequential_replay import rotation_receipt
        from tour_sequential_setup import preparation_scope, verify_preparation_files

        verify_preparation_files()

        def current_pages():
            receipt = read_json(rotation_receipt(root))
            require(receipt["first_hub"]["rotation_slots"] == receipt["final_hub"]["rotation_slots"]
                    == ["empty"] * 3, "隔离轮换来源缺少当次三个空槽")
            return receipt["pages"]

        with (scoped(root, guard, utc_now, offline=False), preparation_scope(utc_now, current_pages),
              native_execution_scope(root, catalog_checkpoint=RUN_DIRECTORY if recovery_root else None)):
            engine = NativeEngine(root, guard, utc_now)
            engine.checked_continuation = continuation
            rc, result = run_once(engine, existing=existing)
        guard()
        summary = execution_summary(root, state)
        print_json(dict(kind="isolated_native", root=str(root), pid=os.getpid(), rc=rc,
                        result=result, **summary))
        return rc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preflight", action="store_true")
    mode.add_argument("--replay", action="store_true", help="回放历史三场准备和开始")
    mode.add_argument("--replay-current", action="store_true", help="回放首轮实机目录并核验未建批")
    mode.add_argument("--replay-latest", action="store_true", help="重放当前目录、原规则及福島来源")
    mode.add_argument("--execute", action="store_true")
    mode.add_argument("--retry-catalog", action="store_true")
    mode.add_argument("--continue", dest="resume", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.retry_catalog:
            original = inspect_archive(ORIGIN, original_request(), exact=True)
            with readonly_store(RUN_DIRECTORY / "tools/webui/state") as store:
                require(store.snapshot() == (original.job,) and store.rotation_cursor() is None,
                        "原目录停点已有后继批次，不能重新派发")
            return execute(existing=False, recovery_root=LIVE_DIRECTORY / "catalog-retry")
        if args.execute or args.resume:
            return execute(existing=args.resume)
        if args.replay:
            from tour_sequential_replay import replay
            return replay()
        if args.replay_current:
            from tour_sequential_replay import replay_current_rotation
            return replay_current_rotation()
        if args.replay_latest:
            from tour_sequential_replay import replay_latest
            return replay_latest()
        return preflight()
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print_json(dict(status="stopped", error=str(exc), rc=2))
        return 2


if __name__ == "__main__":
    # The companions import the same entry rather than creating a second set of classes.
    sys.modules["tour_sequential_acceptance"] = sys.modules[__name__]
    raise SystemExit(main())
