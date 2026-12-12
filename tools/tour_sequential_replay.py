"""Replay historical screenshots and acknowledged actions into disposable SQLite."""
from contextlib import ExitStack, chdir, contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
import os
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
from unittest.mock import patch

from tour_sequential_acceptance import (
    CORPUS, FIRST_RUN, ORIGINAL_VENUES, ROOT, IsolatedEngine, digest, inspect_archive, print_json,
    read_json, readonly_store, require, run_once, scoped, seed_archive, write_settings,
    original_request, ORIGIN,
)
from tools.device_lease import DeviceLease
from tools.nationwide_tour import TourStore
from tools.tour_route import TourRequest, select_tour_request, verify_tour_request
from tools.tour_submit import TourSubmitError
from tools.tour_setup_ocr import PREPARABLE_VENUES
from tools.tour_verified_source import load_tour_source, source_path

ARCHIVE = ROOT / "_research/feature-evidence/live395/request"
CATALOG = CORPUS / "catalog-evidence"


def as_time(value):
    return datetime.fromisoformat(value)


def mtime(path):
    return datetime.fromtimestamp(Path(path).stat().st_mtime, timezone.utc)


class ReplayClock:
    def __init__(self, stamp):
        self.stamp = stamp

    def __call__(self):
        return self.stamp

    def set(self, stamp):
        require(stamp >= self.stamp, f"历史帧时序倒退 {stamp} < {self.stamp}")
        self.stamp = stamp


class ReplayNav:
    def __init__(self, read, frames, actions, clock):
        from nav_lib import spend_guard, gem_screen
        self.read = read
        self.check_cost = spend_guard
        self.gem_screen = gem_screen
        self.frames = iter(frames)
        self.next_frame = next(self.frames, None)
        self.expected = iter(actions)
        self.clock = clock
        self.frame = None
        self.inputs = []

    def shot(self, target):
        evidence = self.next_frame
        require(evidence is not None, f"无下一张原证据帧 {target}")
        self.next_frame = next(self.frames, None)
        path, at, sha = evidence
        require(digest(path) == sha, f"历史帧摘要变化 {path}")
        self.clock.set(at)
        copyfile(path, target)
        stat = path.stat()
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        require(digest(target) == sha, "隔离截图副本不一致")
        self.frame = path
        return True

    def ocr_saved_frame(self, path, roi, *, scale):
        return self.read(str(path), tuple(roi), scale=scale)

    def spend_guard(self, blocks):
        from tools.tour_live_adapters import _fixed_hub_shorten_control
        return self.check_cost([row for row in blocks if not _fixed_hub_shorten_control(row)])

    def record(self, kind, points, tolerance=1):
        action = next(self.expected, None)
        require(action is not None, f"多出 {kind} 输入 {points}")
        expected_kind, expected_points = action
        require(kind == expected_kind and len(points) == len(expected_points)
                and all(abs(a-b) <= tolerance for a, b in zip(points, expected_points)),
                f"输入与原回执不符 {self.frame.name} {kind} {points} vs {action}")
        self.inputs.append((kind, points))
        if kind == "start":
            # Advance the fixture clock during the simulated post-click wait.
            self.clock.set(self.next_frame[1] - timedelta(milliseconds=1))
        return True

    def tap(self, x, y, *, wait):
        return self.record("click", (x, y))

    def tap_box(self, row, why, *, wait):
        x, y, w, h = row["box"]
        kind = "start" if why == "巡演单次start" else "click"
        return self.record(kind, (x+w/2, y+h/2))

    def tap_box_checked(self, row, why, *, wait, before_input):
        require(before_input() is True, "目录回放许可拒绝")
        return self.tap_box(row, why, wait=wait)

    def swipe_checked(self, gesture, *, before_input):
        require(before_input() is True, "目录回放许可拒绝")
        return self.record("swipe", gesture, tolerance=0)

    def check_complete(self):
        require(self.next_frame is None and next(self.expected, None) is None,
                "未读完原帧或未核完原动作")


def catalog_nav(read, clock, frames=None, *, slot=1):
    if frames is None:
        report = read_json(CATALOG / "result.json")
        rows = [dict(frame=Path(report["first_hub"]["evidence"]).name, **report["first_hub"]),
                *report["pages"],
                dict(frame=Path(report["final_hub"]["evidence"]).name, **report["final_hub"])]
        frames = [(CATALOG / row["frame"], as_time(row["observed_at"]), row["sha256"]) for row in rows]
    # The original settled pixels and timings are reused. Scrolls are compared to the
    # formal page reader's gestures, which differ from the earlier fixed research swipe.
    from tools.tour_catalog_page import read_page
    pages = [read_page(str(path), observed_at=at, ocr_saved_frame=read) for path, at, _ in frames[1:-1]]
    require(all(pages), "正式目录读取器无法重读六张历史目录帧")
    from tools.tour_catalog_ocr import SLOT_ROWS, exact
    from tools.tour_hub_ocr import read_hub_body
    from tools.tour_rotation_observer import CATALOG_BACK
    hub = read_hub_body(str(frames[0][0]), ocr_saved_frame=read)
    top, bottom = SLOT_ROWS[slot - 1]
    empty = exact([row for row in hub if top <= row["box"][1] < bottom], "請選擇巡演")
    back = exact(read(str(frames[-2][0]), CATALOG_BACK, scale=3), "返回")
    require(len(empty) == len(back) == 1, "目录原空槽或返回控件不唯一")

    def center(row):
        x, y, w, h = row["box"]
        return (x+w/2, y+h/2)

    actions = [("click", center(empty[0])),
               *(("swipe", page.scroll) for page in pages[:-1]),
               ("click", center(back[0]))]
    return CatalogReplayNav(read, frames, actions, clock)


class CatalogReplayNav(ReplayNav):
    def record(self, kind, points, tolerance=1):
        super().record(kind, points, tolerance)
        # The observer timestamps each capture before requesting the PNG.
        self.clock.set(self.next_frame[1])
        return True


def prepare_nav(read, clock):
    audit = read_json(ORIGIN.parent / "audit.json")
    request = original_request()
    with readonly_store(ORIGIN) as store:
        progress = verify_tour_request(store, request)
        source = load_tour_source(source_path(ORIGIN, request), store, request)
    with (ORIGIN.parent / "events.jsonl").open(encoding="utf8") as stream:
        rows = [json.loads(line) for line in stream]
    native = [row["action"] for row in rows if row["event"] == "input_intent"]
    receipts = [row["action"] for row in rows if row["event"] == "native_input_receipt"
                and row.get("succeeded") is True]
    captures = {Path(row["path"]): row for row in rows if row["event"] == "frame"}

    def capture(path):
        row = captures[Path(path)]
        return Path(path), as_time(row["captured_at"]), row["sha256"]
    expected_chain = ("origin", "open_empty", "open_venue", "open_option", "open_roster",
                      "reset", "select_five", "locate_continue", "continue_to_confirmation")
    frames, actions = [], []
    for ordinal, venue in enumerate(ORIGINAL_VENUES):
        entry = source["entries"][ordinal]
        prefix = source_path(ORIGIN, request).stem
        journal = read_json(ORIGIN / "tour_sources" / f"{prefix}.prepare-{ordinal}" / "prepare.json")
        require(journal["status"] == "completed" and journal["request"] == audit["request"]
                and journal["ordinal"] == ordinal and entry["venue_id"] == venue
                and tuple(row["segment"] for row in journal["receipts"]) == expected_chain,
                "历史 prepare 动作目录不符")
        start, = (action for action in native if action["key"] == f"start-{ordinal}")
        origin = mtime(journal["receipts"][0]["to_frame"])
        for row in journal["receipts"]:
            path = Path(row["to_frame"])
            frames.append(capture(path))
        prepared_actions = [action for action in native if action["key"].startswith("prepare-")
                            and origin - timedelta(seconds=1) <= as_time(action["time"]) < as_time(start["time"])]
        require(len(prepared_actions) == 11, f"{venue} 的原生 prepare 回执数量不符")
        require(all(action in receipts for action in (*prepared_actions, start)), "缺原生输入成功回执")
        for action in prepared_actions:
            require(digest(action["frame"]) == action["sha256"], "原输入帧摘要不符")
            actions.append(("click", action["args"]))
        actions.append(("start", start["args"]))
        first = Path(progress.venues[ordinal].intent_evidence)
        second = Path(start["frame"])
        running = Path(audit["rows"][ordinal]["started_frame"])
        frames.extend((capture(first), (second, as_time(start["time"]), start["sha256"]),
                       capture(running)))
    return ReplayNav(read, frames, actions, clock), progress


class ReplayEngine(IsolatedEngine):
    def __init__(self, root, clock, catalog, play):
        super().__init__(root, lambda: True, clock)
        self.catalog, self.play = catalog, play
        self.logs = []

    def emit_log(self, text):
        self.logs.append(text)
        super().emit_log(text)

    @contextmanager
    def tour_rotation_observer(self, *, directory, guard, clock, dispatch_lock):
        with DeviceLease(self.root / "offline-device.lock") as lease:
            ready = lambda: guard() is True and lease._file is not None
            yield self.catalog, ready, ready, threading.RLock()

    def _start_loading(self, job_id):
        self._loading_key = "temporary-replay"
        self._loading_owner = threading.get_ident()
        self._loading_monitor = SimpleNamespace(close=lambda: None,
                                                snapshot=lambda: dict(paused_seconds=0))

    def ensure_game(self, **kwargs):
        return True

    def runtime(self):
        require(self.play is not None, "本轮回放没有场地准备或开始帧")
        return dict(nav=self.play, wait_ready=self.guard,
                    serial_owner=lambda: self._loading_owner == threading.get_ident(),
                    restart_home=self.checkpoint_failed)


def rotation_receipt(root):
    paths = tuple((root / "_research/feature-evidence/tour_rotation").glob("*/*/rotation.json"))
    require(len(paths) == 1, "顺序验收必须有唯一完整目录观察记录")
    return paths[0]


def verify_no_successor(root, request, archive):
    state = root / "tools/webui/state"
    with readonly_store(state) as store:
        progress = verify_tour_request(store, request)
        load_tour_source(source_path(state, request), store, request)
        require(progress == archive and store.snapshot() == (archive.job,)
                and select_tour_request(store) is None and store.rotation_cursor() is None,
                "应只保留原指定批归档、三个原场次和空顺序游标")
    require(set((state / "tour_sources").iterdir()) == {source_path(state, request)}
            and not (state / "tour_routes").exists()
            and not (root / "native-inputs.jsonl").exists(),
            "出现后继来源、准备日志或正式子入口输入记录")
    originals = (ORIGIN / "tour.sqlite3", ORIGIN / "tour.sqlite3.initialized", source_path(ORIGIN, request))
    require(all(digest(state / path.relative_to(ORIGIN)) == digest(path) for path in originals),
            "停止后的账本、初始化标记或来源与归档原件不同")
    config = read_json(state.parent / "scheduler.json")
    task, = (row for row in config["tasks"] if row["id"] == "nationwide_tour")
    require(config["scheduler_enabled"] is False and task["enabled"] is True
            and task["last_result"]["status"] == "needs_review"
            and task["next_run"] is None and task["inflight"] is False
            and "tour_binding" not in task, "顺序验收未在派发前结束")
    return task["last_result"]["at"]


def current_frames(receipt_path, report):
    rows = [(report["first_hub"]["evidence"], report["first_hub"]["observed_at"])]
    rows.extend((row["page"]["frame"], row["observed_at"]) for row in report["pages"])
    rows.append((report["final_hub"]["evidence"], report["final_hub"]["observed_at"]))
    paths = tuple(Path(frame) for frame, _ in rows)
    require(len(paths) == len(set(paths)) == 8 and all(
        path.resolve(strict=True) == path and path.parent == receipt_path.parent for path in paths),
        "首轮须有六页原目录及两张独立大厅帧")
    return [(path, as_time(at), digest(path)) for path, (_, at) in zip(paths, rows)]


def compare_rotation_receipts(old, new):
    require(new["predecessor"] == old["predecessor"] and new["slot"] == old["slot"],
            "回放轮换原请求或空槽入口不同")
    for key in ("first_hub", "final_hub"):
        for hub in (old[key], new[key]):
            require(hub["rotation_slots"] == ["empty"] * 3
                    and [(row["slot"], row["status"], row["blocked"]) for row in hub["slots"]]
                    == [(slot, "empty", False) for slot in (1, 2, 3)], "未能独立核实三个空槽")
        for field in ("observed_at", "slots"):
            require(new[key][field] == old[key][field], "重读大厅的槽位或时间与原观察不符")
    require(len(new["pages"]) == len(old["pages"]), "重读目录未复现完整页数")
    for before, after in zip(old["pages"], new["pages"]):
        old_page = {key: value for key, value in before["page"].items() if key != "frame"}
        new_page = {key: value for key, value in after["page"].items() if key != "frame"}
        require(dict(before, page=old_page) == dict(after, page=new_page), "重读目录的场地状态、重叠、边界或时间与原观察不符")


def replay_current_rotation():
    from legend_saved_ocr import SavedCatalogOCR
    from tools import tour_rotation

    request = original_request()
    archive = inspect_archive(ORIGIN, request, exact=True)
    receipt_path = rotation_receipt(FIRST_RUN)
    recorded = read_json(receipt_path)
    require(recorded["predecessor"] == asdict(request) and recorded["slot"] in (1, 2, 3),
            "首轮目录未绑定原归档请求及其空槽")
    frames = current_frames(receipt_path, recorded)
    archive_files = (ORIGIN / "tour.sqlite3", ORIGIN / "tour.sqlite3.initialized",
                     source_path(ORIGIN, request), ORIGIN.parent / "audit.json",
                     ORIGIN.parent / "acceptance.json")
    frozen = {path: digest(path) for path in (*archive_files, *(
        path for path in FIRST_RUN.rglob("*") if path.is_file()))}

    old_at = verify_no_successor(FIRST_RUN, request, archive)
    log = (FIRST_RUN / "maa-log/maafw.log").read_text(encoding="utf8", errors="replace")
    require(old_at == "2026-12-08 13:06:12" and f"[{old_at}." in log and "Close log" in log
            and frames[0][1] >= archive.job.updated_at,
            "首轮须为原批归档后的实际运行记录")

    plans = []
    planner = tour_rotation.plan_choice_tour

    def record_plan(*args, **kwargs):
        plan = planner(*args, **kwargs)
        plans.append((plan, args[2]))
        return plan

    clock = ReplayClock(frames[0][1])
    with TemporaryDirectory(prefix="tour-current-rotation-") as temp, chdir(temp):
        root = Path(temp)
        state = seed_archive(root, ORIGIN, request, archive)
        write_settings(state.parent / "scheduler.json")
        reader = SavedCatalogOCR(ROOT / "MaaUma/assets/resource")

        def recognize(frame, roi, *, scale):
            return reader.ocr_saved_frame(frame, roi, scale=scale)

        catalog = catalog_nav(recognize, clock, frames, slot=recorded["slot"])
        engine = ReplayEngine(root, clock, catalog, None)
        # 首轮原帧的福島仍属未取证：回放时收窄准备门禁，才能核到它停在证据门禁。
        preparable = PREPARABLE_VENUES - {"fukushima"}
        with scoped(root, lambda: True, clock, offline=True), patch.object(
                tour_rotation, "plan_choice_tour", side_effect=record_plan), patch.object(
                tour_rotation, "PREPARABLE_VENUES", preparable):
            rc, result = run_once(engine, existing=False)
        catalog.check_complete()
        require(rc == 2 and result["status"] == "needs_review" and engine.admitted is None
                and any("尚未取证的正式场地准备流程" in log for log in engine.logs),
                "正式 Scheduler 应在准备证据门禁处停止，零子入口派发")
        (plan, observation), = plans
        grey = tuple(venue.venue_id for venue in observation.venues if not venue.available)
        missing = tuple(venue for venue in plan.venue_ids if venue not in preparable)
        require(len(observation.venues) == 14 and grey == ("hakodate", "niigata")
                and plan.venue_ids == ("sapporo", "morioka", "fukushima")
                and plan.cursor_before is None and plan.cursor_after.next_index == 5
                and missing == ("fukushima",), "正式顺序计划与本轮原帧不符")
        require(len(catalog.inputs) == 7, "目录导航回放动作数不符")
        verify_no_successor(root, request, archive)
        compare_rotation_receipts(recorded, read_json(rotation_receipt(root)))

    require(all(digest(path) == value for path, value in frozen.items()),
            "原指定档或首轮实机审计摘要发生变化")
    print_json(dict(kind="offline_current_rotation_replay", archived_job=request.job_id,
                    old_run_at=old_at, old_run_status="needs_review", offline_dispatch_rc=rc,
                    pages=6, empty_slots=3, grey=grey, plan=plan.venue_ids,
                    planned_next_index=plan.cursor_after.next_index, missing_setup=missing,
                    catalog_inputs=len(catalog.inputs), real_inputs=0, child_dispatches=0,
                    new_batch_created=False, persisted_cursor=None, original_audits_unchanged=True))
    return 0


def replay():
    from legend_saved_ocr import SavedCatalogOCR

    predecessor, = ARCHIVE.glob("tour_sources/*.json")
    request = TourRequest(**read_json(predecessor)["request"])
    archive = inspect_archive(ARCHIVE, request, exact=False)
    first_time = as_time(read_json(CATALOG / "result.json")["first_hub"]["observed_at"])
    clock = ReplayClock(first_time)
    with TemporaryDirectory(prefix="tour-sequential-replay-") as temp, chdir(temp):
        root = Path(temp)
        state = seed_archive(root, ARCHIVE, request, archive)
        write_settings(state.parent / "scheduler.json")
        reader = SavedCatalogOCR(ROOT / "MaaUma/assets/resource")

        @lru_cache(maxsize=None)
        def recognize(frame, roi, *, scale):
            return reader.ocr_saved_frame(frame, roi, scale=scale)

        with scoped(root, lambda: True, clock, offline=True):
            catalog = catalog_nav(recognize, clock)
            play, captured_batch = prepare_nav(recognize, clock)
            engine = ReplayEngine(root, clock, catalog, play)
            rc, result = run_once(engine, existing=False)
            reread = ReplayEngine(root, clock, catalog, play)
            resume_rc, _ = run_once(reread, existing=True)
            require(resume_rc == 10 and reread.admitted is None,
                    "未到时续查必须保留原等待且不提交设备任务")

        store = TourStore(state / "tour.sqlite3")
        next_request = select_tour_request(store)
        rows = store.snapshot()
        require(rows[0] == archive.job and store.rotation_cursor() is None, "归档历史或空游标发生变化")
        if next_request is not None:
            progress = verify_tour_request(store, next_request)
            source = load_tour_source(source_path(state, next_request), store, next_request)
            result.update(plan=progress.job.plan.venue_ids, states=[v.state for v in progress.venues],
                          prepared=list(source["entries"]), cursor_before=progress.job.plan.cursor_before,
                          planned_cursor_after=progress.job.plan.cursor_after)
        result.update(history_rc=rc, resume_rc=resume_rc, catalog_inputs=len(catalog.inputs), prepare_inputs=sum(
            kind == "click" for kind, _ in play.inputs), simulated_starts=sum(
            kind == "start" for kind, _ in play.inputs), real_inputs=0,
            archive_seed=request.job_id, cursor=None)
        print_json(dict(kind="offline_original_frame_replay", **result))
        require(rc == 10 and next_request is not None and len(rows) == 2
                and progress.job.plan.venue_mode == "sequential"
                and progress.job.plan.venue_ids == ORIGINAL_VENUES and progress.job.plan.cursor_before is None
                and tuple(source["entries"]) == (0, 1, 2)
                and all(v.state == "running" for v in progress.venues)
                and all(abs((new.actual_end_at - old.actual_end_at).total_seconds()) <= 2
                        for new, old in zip(progress.venues, captured_batch.venues)),
                "离线回放未同时到达三场正式准备、一次模拟开始和原帧倒计时")
        catalog.check_complete()
        play.check_complete()
    return 0


def replay_latest():
    from legend_saved_ocr import SavedCatalogOCR
    from tour_sequential_setup import FUKUSHIMA_TITLE, preparation_scope, verify_preparation_files
    from tools import tour_rotation
    from tools.tour_catalog_navigate import observe_catalog_frame
    from tools.tour_hub_ocr import read_hub_body
    from tools.tour_position_selection import read_position_selection
    from tools.tour_prepare import prepare_tour_source
    from tools.tour_setup_ocr import read_confirmation_listing, read_option, read_roster

    report, latest, actions, captures = verify_preparation_files()
    request = original_request()
    archive = inspect_archive(ORIGIN, request, exact=True)

    def capture(value):
        path = Path(value)
        row = captures[path]
        return path, as_time(row["captured_at"]), row["sha256"]

    recorded = dict(predecessor=asdict(request), slot=latest["slot"], first_hub=latest["first_hub"],
                    pages=[{k: v for k, v in row.items() if k != "sha256"} for row in latest["pages"]],
                    final_hub=report["catalog_return_hub"])
    def observed_frame(value, observed_at):
        path, captured_at, sha = capture(value)
        observed = as_time(observed_at)
        require(0 <= (captured_at - observed).total_seconds() < 3,
                f"父观察与原生截图时间不吻合：{path.name}")
        return path, observed, sha

    frames = [observed_frame(recorded["first_hub"]["evidence"], recorded["first_hub"]["observed_at"]),
              *(observed_frame(row["page"]["frame"], row["observed_at"]) for row in recorded["pages"]),
              observed_frame(recorded["final_hub"]["evidence"], recorded["final_hub"]["observed_at"])]
    protected = {ORIGIN / "tour.sqlite3", ORIGIN / "tour.sqlite3.initialized", source_path(ORIGIN, request)}
    frozen = {path: digest(path) for path in protected}

    with TemporaryDirectory(prefix="tour-sequential-latest-") as temp, chdir(temp):
        temp = Path(temp)
        reader = SavedCatalogOCR(ROOT / "MaaUma/assets/resource")

        @lru_cache(maxsize=256)
        def read(frame, roi, *, scale):
            return reader.ocr_saved_frame(frame, roi, scale=scale)

        def hub_reader(frame, roi, *, scale):
            from tools.tour_hub_ocr import BODY
            if roi == BODY and scale == 3:
                return read_hub_body(frame, ocr_saved_frame=read)
            return read(frame, roi, scale=scale)

        saved = report["fukushima_evidence"]

        def frame(name):
            return saved[name]["frame"]

        for name in ("reentry-hub", "return-03"):
            _, hub = observe_catalog_frame(frame(name), observed_at=as_time(saved[name]["observed_at"]),
                                           ocr_saved_frame=hub_reader)
            require(hub is not None and hub["rotation_slots"] == ("empty",) * 3,
                    f"福島{name}原帧未重读到三个空槽")
        require(report["final_hub"]["evidence"] == frame("return-03"), "旧末帧不符")

        planned = []
        planner = tour_rotation.plan_choice_tour

        def record_plan(*args, **kwargs):
            result = planner(*args, **kwargs)
            planned.append(result)
            return result

        class AdmissionEngine(ReplayEngine):
            def runtime(self):
                def stop_before_input():
                    raise TourSubmitError("离线正式子入口已核对隔离批次，等待准备回放")
                return dict(nav=self.catalog, wait_ready=stop_before_input,
                            serial_owner=lambda: True, restart_home=self.checkpoint_failed)

        for enabled in (False, True):
            root = temp / ("verified" if enabled else "original-rule")
            state = seed_archive(root, ORIGIN, request, archive)
            write_settings(state.parent / "scheduler.json")
            clock = ReplayClock(frames[0][1])
            catalog = catalog_nav(read, clock, frames, slot=recorded["slot"])
            engine = AdmissionEngine(root, clock, catalog, None)
            with ExitStack() as stack:
                stack.enter_context(scoped(root, lambda: True, clock, offline=True))
                stack.enter_context(patch.object(tour_rotation, "plan_choice_tour", side_effect=record_plan))
                if enabled:
                    stack.enter_context(preparation_scope(clock, lambda: recorded["pages"]))
                rc, response = run_once(engine, existing=False)
            catalog.check_complete()
            compare_rotation_receipts(recorded, read_json(rotation_receipt(root)))
            require(rc == 2 and planned[-1].venue_ids == ("sapporo", "morioka", "fukushima")
                    and planned[-1].venue_mode == "sequential", "同一现轮目录的顺序计划不符")
            if not enabled:
                require(engine.admitted is None and response["status"] == "needs_review",
                        "原规则不可派发正式子入口")
                verify_no_successor(root, request, archive)
                continue
            require(engine.admitted is not None and any("等待准备回放" in line for line in engine.output),
                    "补证后未通过正式 Scheduler、Engine 至 tour_run")
            store = TourStore(state / "tour.sqlite3")
            successor = select_tour_request(store)
            progress = verify_tour_request(store, successor)
            require(store.snapshot() == (archive.job, progress.job) and store.rotation_cursor() is None
                    and all(row.state == "planned" for row in progress.venues),
                    "隔离顺序批次或游标失配")
            src = source_path(state, successor)
            before = frame("roster-reset")
            selected = frame("roster-selected-5")
            roster = read_roster(frame("roster-initial"), ocr_saved_frame=read)
            require((roster.selected_count, roster.displayed_capacity) == (5, 5), "原人员初帧不符")
            for count in range(6):
                name = f"roster-selected-{count}" if count else "roster-reset"
                roster = read_roster(frame(name), ocr_saved_frame=read)
                require((roster.selected_count, roster.displayed_capacity) == (count, 5)
                        and roster.ascending_verified and roster.affinity_sort_label,
                        f"亲密度升序原帧计数不符：{name}")
            receipt = read_position_selection(before, selected, batch_key=report["catalog_sha256"],
                                              ocr_saved_frame=read)
            require(list(receipt["character_ids"]) == report["selection"]["character_ids"],
                    "五个最低亲密度卡位与原证据不符")
            names = ("reentry-hub", "reentry-catalog-01", "reentry-catalog-02", "venue-detail",
                     "activity-option", "roster-initial", "roster-reset", "roster-selected-5",
                     "roster-selected-5", "start-confirmation")
            keys = ("catalog-enter", "reentry-scroll-1", "venue-open", "detail-continue",
                    "open-roster", "roster-reset", *(f"select-{index}" for index in range(1, 6)),
                    "roster-continue")
            moves = [(action["kind"], action["args"][:4]) for action in
                     (actions["fukushima-" + key] for key in keys)]
            play = ReplayNav(read, [capture(frame(name)) for name in names], moves, clock)
            with scoped(root, lambda: True, clock, offline=True), preparation_scope(clock, lambda: recorded["pages"]):
                patch_wait = patch("task_input_gate.wait_ready", return_value=True)
                with patch_wait:
                    source = prepare_tour_source(store, successor, 2, play, root / "prep",
                                                 source_file=src, source=load_tour_source(src, store, successor),
                                                 guard=lambda: True, restart_home=engine.checkpoint_failed)
                option = read_option(frame("activity-option"), ocr_saved_frame=read)
                confirmation = read_confirmation_listing(frame("start-confirmation"), ocr_saved_frame=read)
            play.check_complete()
            require(tuple(source["entries"]) == (2,) and source["entries"][2]["venue_id"] == "fukushima"
                    and option.title == confirmation.title == FUKUSHIMA_TITLE
                    and option.duration_seconds == 36000 and store.rotation_cursor() is None,
                    "正式福島准备来源、完整活动或时长不符")
    require(all(digest(path) == sha for path, sha in frozen.items()), "离线回放后原指定档变化")
    print_json(dict(kind="offline_latest_sequential", status="verified", pages=6, venues=14,
                    plan=planned[-1].venue_ids, original_rule_batches=0, isolated_batches=1,
                    formal_cli_reached=True, native_receipt_chains=len(actions),
                    fukushima_activity=option.title, duration_seconds=36000, people=5,
                    final_empty_slots=3, real_inputs=0))
    return 0
