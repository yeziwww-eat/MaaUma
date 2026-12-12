"""Device binding and single-use native input for isolated sequential acceptance."""
from contextlib import contextmanager
from datetime import timedelta
from functools import lru_cache
import json
import os
from pathlib import Path
import threading
from time import monotonic
from uuid import uuid4

from PIL import Image

from tour_sequential_acceptance import IsolatedEngine, digest, require
import device
import nav_lib
from connection_recovery import recover, return_button, is_title
from daily_home_start import verify_home_start
from game_loading import GameLoadingUnverified, LOADING_ROI, read_loading
from task_loading_monitor import GameConnectionPending
from tour_rotation_engine import TourRotationEngineNav
from tools.tour_catalog_ocr import exact
from tools.tour_catalog_page import CATALOG_SCROLL_MS
from tools.tour_live_adapters import FULL, HEADER, _fixed_hub_shorten_control
from webui import server


class ControllerSlot:
    """The formal observer requires a controller slot before it takes the lease."""
    controller = None

    @property
    def cached_image(self):
        return self.controller.cached_image

    def post_screencap(self):
        return self.controller.post_screencap()

    def post_click(self, x, y):
        return self.controller.post_click(x, y)

    def post_swipe(self, *args):
        return self.controller.post_swipe(*args)


class WorkerNavigation(TourRotationEngineNav):
    """Capture and dispatch through the parent's controlled ADB channel."""

    def __init__(self, engine, asset=server.ASSET, *, dispatch_lock=None, stop_lock=server.STATE_LOCK):
        super().__init__(engine, asset, dispatch_lock=dispatch_lock or threading.RLock(),
                         stop_lock=stop_lock)
        self.engine = engine
        self.frame = self.start_identity = self.last_start = None
        # 缓存键是 (path, roi, scale)。其余帧名一次一换（precheck-<uuid>/证据帧名）本来就不会复用；
        # 兜底墨迹图则靠 game_loading 每次写出 loading-ink-<uuid>.png 换名失效——不能指望 ROI/scale，
        # 那两个值是恒定的 LOADING_ROI/4，固定文件名会让第二次兜底命中上一次的 nowloading。
        self.read_saved = lru_cache(maxsize=128)(super().ocr_saved_frame)

    def _capture(self, path):
        with self.lock:
            if not self.controller.post_screencap().wait().succeeded:
                return False
            pixels = self.controller.cached_image.copy()
        if pixels.shape != (1280, 720, 3):
            return False
        Image.fromarray(pixels[:, :, ::-1]).save(path)
        return True

    def record_frame(self, path):
        require(self.engine.owns_io() and not path.exists(), "截图缺父串行许可或证据已存在")
        at = self.engine.clock()
        require(self._capture(path), "原实例截图失败")
        self.frame = path, at, digest(path)
        self.engine.event("frame", dict(frame=str(path), captured_at=at.isoformat(), sha256=self.frame[2]))
        return True

    def shot(self, value):
        path = self.engine.frame_path(value)
        if not self.engine.owns_io():
            require(path == self.engine.loading_frame, "唯一监控以外线程不得截图")
            return self._capture(path)
        return self.capture_ready(path)

    def capture_ready(self, path, *, entry=False):
        deadline = monotonic() + 600
        while monotonic() < deadline:
            fresh = path.with_name("precheck-" + uuid4().hex + ".png")
            self.record_frame(fresh)
            button = return_button(fresh, self.ocr_saved_frame)
            if button is not None:
                self.engine.recover_once(self)
                if not entry:
                    raise GameConnectionPending("已回到主页，保留原准备或同槽开始意图")
                continue
            try:
                blocks = self.ocr_saved_frame(fresh, LOADING_ROI, scale=3)
                loading = read_loading(self, fresh, blocks)
            except GameLoadingUnverified:
                loading = True
            if not loading:
                self.engine.ready()
                require(not path.exists(), "拒绝覆盖巡演执行证据")
                # Preserve the exact prechecked pixels under the formal capture name.
                os.link(fresh, path)
                self.frame = path, self.frame[1], self.frame[2]
                self.engine.event("frame", dict(frame=str(path), captured_at=self.frame[1].isoformat(),
                                               sha256=self.frame[2], precheck_frame=str(fresh)))
                return True
            self.engine._check_loading()
            require(not self.stop_flag.wait(1), "巡演加载等待已取消")
        require(False, "普通加载等待新帧超时，保留原停点")

    def ocr_saved_frame(self, frame, roi, *, scale):
        path = self.engine.frame_path(frame)
        if path == self.engine.loading_frame:
            return super().ocr_saved_frame(str(path), roi, scale=scale)
        return self.read_saved(str(path), tuple(roi), scale=scale)

    @staticmethod
    def spend_guard(blocks):
        return nav_lib.spend_guard([b for b in blocks if not _fixed_hub_shorten_control(b)])

    def _action(self, kind, points, *, wait, reason, before_input=None, recovery=False):
        self.engine.ready()
        require(self.frame is not None and all(0 < coordinate < bound for coordinate, bound in
                zip(points, (720, 1280, 720, 1280))), "缺原帧或派发控件越界")
        path, at, sha = self.frame
        start = reason == "巡演单次start"
        require(reason != "巡演单次claim" and (not start or self.start_identity is not None),
                "开始须绑定原批身份和意图，验收期间禁止领取")
        if not recovery:
            blocks = self.ocr_saved_frame(path, FULL, scale=2)
            if exact(self.ocr_saved_frame(path, HEADER, scale=3), "全國巡演"):
                blocks = [row for row in blocks if not _fixed_hub_shorten_control(row)]
            require(blocks and nav_lib.spend_guard(blocks)[0] == "ok" and not self.gem_screen(blocks),
                    "派发原帧未通过消费闸")
        event = dict(frame=str(path), sha256=sha, captured_at=at.isoformat(),
                     reason=reason, kind=kind, point=list(points))
        if start:
            event["identity"] = self.start_identity
            require(self.start_identity["confirmation_frame"] == str(path),
                    "开始派发与双帧原确认不同")
        with self.lock, self.dispatch_lock, self.stop_lock:
            self.engine.guard()
            status = self.engine._loading_monitor.snapshot()
            require(self.engine.owns_io() and status["observation"] == "clear"
                    and status["game_ready"] and status["error"] is None,
                    "最终派发未核实父任务或唯一加载监控")
            require(before_input is None or before_input() is True, "现场原生输入许可未通过")
            require(digest(path) == sha and at <= self.engine.clock() < at + timedelta(seconds=20),
                    "最终派发原帧变动或过期")
            self.engine.event("input_intent", event)
            self.engine.event("input_permit", event)
            require(at <= self.engine.clock() < at + timedelta(seconds=20),
                    "原帧在落盘后过期")
            try:
                if kind == "swipe":
                    job = self.controller.post_swipe(*points, CATALOG_SCROLL_MS)
                else:
                    job = self.controller.post_click(*points)
            except Exception as exc:
                if not start:
                    raise
                self.engine.event("input_uncertain", dict(**event, error=str(exc)))
                require(not self.stop_flag.wait(wait), "父任务停止，保留原意图")
                return True
        try:
            success = job.wait().succeeded is True
        except Exception:
            if not start:
                raise
            success = False
        self.engine.event("input_receipt" if success else "input_uncertain", event)
        require(success or start, "原生点击回执未知，保留原意图")
        require(not self.stop_flag.wait(wait), "父任务停止，保留原意图")
        return True

    def tap_box(self, box, why, *, wait):
        x, y = nav_lib.center(box)
        return self.tap(x, y, wait=wait, reason=why)

    def tap(self, x, y, *, wait, reason="正式 prepare"):
        return self._action("click", (round(x), round(y)), wait=wait, reason=reason)

    def tap_box_checked(self, box, why, *, wait, before_input):
        x, y = nav_lib.center(box)
        return self._action("click", (round(x), round(y)), wait=wait, reason=why,
                            before_input=before_input)

    def swipe_checked(self, gesture, *, before_input):
        return self._action("swipe", gesture, wait=1.35, reason="同帧目录翻页",
                            before_input=before_input)

    @contextmanager
    def bind_start(self, identity):
        require(self.start_identity is None, "重复占用开始许可")
        self.start_identity = self.last_start = identity
        try:
            yield
        finally:
            self.start_identity = None


class RecoveryCapture:
    """Provide immutable frames to the existing title and login flow."""

    def __init__(self, nav, directory):
        self.nav, self.directory = nav, directory

    def shot(self, alias):
        self.nav.record_frame(self.directory / (uuid4().hex + ".png"))
        alias = Path(alias)
        alias.write_bytes(self.nav.frame[0].read_bytes())
        return True

    def ocr_saved_frame(self, _, roi, *, scale):
        return self.nav.ocr_saved_frame(self.nav.frame[0], roi, scale=scale)


class NativeEngine(IsolatedEngine):
    catalog_checkpoint = None

    def __init__(self, root, guard, clock):
        super().__init__(root, guard, clock)
        self.ctrl = ControllerSlot()
        self.loading_frame = self.address = None
        self.config = device.load_runtime_config()
        self.recovery_used = False
        self.init_maa_logging()

    def init_maa_logging(self):
        from maa.tasker import Tasker

        Tasker._set_api_properties()
        directory = self.root / "maa-log"
        directory.mkdir(exist_ok=True)
        require(Tasker.set_log_dir(directory) and Tasker.set_save_draw(False)
                and Tasker.set_save_on_error(False), "无法隔离 Maa 日志")

    def frame_path(self, value):
        path = Path(value)
        require(path.is_absolute() and path.resolve() == path and path.is_relative_to(self.root),
                "现场证据必须位于本次隔离目录")
        return path

    def event(self, kind, fields):
        with (self.root / "native-inputs.jsonl").open("a", encoding="utf8") as stream:
            stream.write(json.dumps(dict(event=kind, at=self.clock().isoformat(), **fields),
                                    ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def _start_loading(self, job_id, *, nav=None, frame=None, address=None):
        from maa.controller import AdbController
        from maa.define import MaaAdbInputMethodEnum

        lease = getattr(self, "_device_lease", None)
        require(lease is not None and lease._file is not None and self.ctrl.controller is None,
                "控制器绑定要求正式 Engine 唯一租约")
        self.guard()
        resolved = device.resolve_mumu_address(config=self.config)
        require(self.address in (None, resolved) and address in (None, resolved),
                "原实例地址发生变化")
        self.address = resolved
        home = nav_lib.resolve_home_component(address=self.address)
        require(nav_lib.foreground_state_for_home(home, address=self.address)["kind"] == "game",
                "原实例未在游戏前台")
        controller = AdbController(adb_path=str(self.config.adb_executable), address=self.address,
                                   screencap_methods=device.screencap_methods(),
                                   input_methods=int(MaaAdbInputMethodEnum.Default), config={})
        require(controller.post_connection().wait().succeeded is True, "原实例控制器连接失败")
        self.ctrl.controller = controller
        observing = nav is not None
        if not observing:
            require(threading.current_thread() is self.worker, "正式 CLI 必须在父工作线程运行")
            self._tour_rotation_nav = nav = WorkerNavigation(self)
            frame = self.root / "loading" / (job_id + ".png")
        require(isinstance(nav, WorkerNavigation), "正式轮换观察未绑定隔离原生许可")
        self.loading_frame = self.frame_path(frame)
        super()._start_loading(job_id, nav=nav, frame=self.loading_frame, address=self.address)
        self.event("monitor_started", dict(job_id=job_id, role="catalog" if observing else "tour_run"))
        nav.capture_ready(self.loading_frame.with_name(job_id + "-entry.png"), entry=observing)
        if observing and self.catalog_checkpoint is not None:
            self.return_from_catalog_checkpoint(nav)

    def return_from_catalog_checkpoint(self, nav):
        from tour_sequential_setup import read_catalog_page
        from tour_sequential_acceptance import read_json
        from tools.tour_rotation_observer import CATALOG_BACK

        previous = [json.loads(line) for line in
                    (self.catalog_checkpoint / "native-inputs.jsonl").read_text(encoding="utf8").splitlines()]
        last_frame = next(row for row in reversed(previous) if row["event"] == "frame")
        path, at, sha = nav.frame
        if not exact(nav.ocr_saved_frame(path, HEADER, scale=3), "選擇賽場"):
            require(verify_home_start(path, nav.ocr_saved_frame)
                    or len(exact(nav.ocr_saved_frame(path, HEADER, scale=3), "全國巡演")) == 1,
                    "回到原目录检查点时页面身份未核实")
            return
        prior = Path(last_frame["frame"])
        require(prior.is_relative_to(self.catalog_checkpoint) and digest(prior) == last_frame["sha256"],
                "原目录停点截图摘要变化")
        prior_page = read_catalog_page(str(prior), observed_at=at, ocr_saved_frame=nav.reader.ocr_saved_frame)
        page = read_catalog_page(str(path), observed_at=at, ocr_saved_frame=nav.ocr_saved_frame)
        require(prior_page is not None and page is not None
                and (prior_page.venues, prior_page.at_top, prior_page.at_bottom)
                    == (page.venues, page.at_top, page.at_bottom), "当前页面不是原停止目录页")
        hit = exact(nav.ocr_saved_frame(path, CATALOG_BACK, scale=3), "返回")
        require(len(hit) == 1, "原目录检查点返回控件未唯一核实")
        nav.tap_box_checked(hit[0], "原目录停点返回大厅", wait=3,
                            before_input=lambda: nav.frame == (path, at, sha) and digest(path) == sha)

    def _close_loading(self):
        had_monitor = self._loading_monitor is not None
        super()._close_loading()
        self.ctrl.controller = None
        self.loading_frame = None
        if had_monitor:
            self.event("monitor_closed", {})

    def owns_io(self):
        lease = getattr(self, "_device_lease", None)
        owner = threading.get_ident()
        return (owner == self._loading_owner
                and (threading.current_thread() is self.worker
                     or owner == getattr(self, "_tour_rotation_owner", None))
                and lease is not None and lease._file is not None
                and self.ctrl.controller is not None and self._loading_key is not None
                and self._loading_monitor is not None and not self.stop_flag.is_set())

    def owns_worker(self):
        return threading.current_thread() is self.worker and self.owns_io()

    def ready(self):
        require(self.owns_io() and self.guard() is True, "正式巡演父任务许可撤销")
        self._check_loading()
        self._wait_loading_ready()
        self._check_loading()
        require(self.owns_io() and self.loading_snapshot()["observation"] == "clear",
                "加载后父任务许可未核实")
        return True

    def recover_once(self, nav):
        require(not self.recovery_used, "精确连线错误再次出现，保留原停点")
        self.recovery_used = True
        directory = self.root / "connection"
        directory.mkdir()
        proxy = RecoveryCapture(nav, directory)

        def tap_once(x, y):
            path = nav.frame[0]
            if (x, y) == nav_lib.LOGIN_TAP_TO_START:
                require(is_title(path, nav.ocr_saved_frame), "未核实原登录标题页")
                reason = "精确连线恢复登录"
            else:
                button = return_button(path, nav.ocr_saved_frame)
                require(button is not None and (x, y) == tuple(map(round, nav_lib.center(button))),
                        "连线恢复须命中唯一返回标题按钮")
                reason = "精确连线恢复返回标题"
            nav._action("click", (x, y), wait=0, reason=reason, recovery=True)

        require(recover(proxy, directory, owner=self._loading_job_id, guard=self.ready, tap_once=tap_once)
                and verify_home_start(nav.frame[0], nav.ocr_saved_frame), "未核实原流程重登主页")
        self.event("connection_recovered", dict(frame=str(nav.frame[0])))

    def ensure_game(self, **kwargs):
        return self.ready()

    def runtime(self):
        require(self.ready() and isinstance(self._tour_rotation_nav, WorkerNavigation),
                "正式 CLI 未绑定本次隔离导航")
        return dict(nav=self._tour_rotation_nav, wait_ready=self.ready,
                    serial_owner=self.owns_worker, restart_home=self.checkpoint_failed)
@contextmanager
def native_execution_scope(root, *, catalog_checkpoint=None):
    """Keep formal ledger confirmation and bind it to exclusive native start."""
    from contextlib import ExitStack
    from unittest.mock import patch
    import tour_rotation_engine
    from tools import tour_due_recovery, tour_live_binding, tour_prepare_resume, tour_rotation_observer
    from tour_sequential_setup import read_catalog_page
    from tools.nationwide_tour import TourStore
    from tools.tour_venue_start import TourVenueStartStore

    class NativePreparedAdapter(tour_live_binding._PreparedTourAdapter):
        def _click(self, expected, ordinal, proof, kind):
            require(kind == "start", "隔离验收只执行免费开始")
            item = expected.venues[ordinal]
            slot = self.entries[ordinal]["slot"]
            nav = self.nav._nav
            store = TourVenueStartStore(TourStore(root / "tools/webui/state/tour.sqlite3"))
            require(store.snapshot(expected.job.id) == expected and item.state == "start_intent",
                    "开始前未独立读回原开始意图")
            identity = dict(job_id=expected.job.id, ordinal=ordinal, venue_id=item.venue_id,
                            slot=slot, character_ids=item.character_ids,
                            intent_frame=item.intent_evidence, intent_at=item.intent_at.isoformat(),
                            intent_sha256=digest(item.intent_evidence), confirmation_frame=proof.evidence,
                            confirmation_sha256=digest(proof.evidence))
            directory = root / "start-permits"
            directory.mkdir(exist_ok=True)
            with (directory / f"slot-{slot}.json").open("x", encoding="utf8") as stream:
                json.dump(identity, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            with nav.bind_start(identity):
                super()._click(expected, ordinal, proof, kind)

        def _shot(self, *, hub_read=False):
            import time

            deadline = monotonic() + 19
            while True:
                frame, observed = super()._shot(hub_read=hub_read)
                if not hub_read or exact(self.nav.ocr_saved_frame(frame, HEADER, scale=3), "全國巡演"):
                    return frame, observed
                pending_start = self.nav._nav.last_start
                require(pending_start is not None and monotonic() < deadline,
                        "原槽开始后尚未出现大厅运行证据")
                from tools.tour_setup_ocr import read_confirmation_listing
                listing = read_confirmation_listing(frame, ocr_saved_frame=self.nav.ocr_saved_frame)
                require(listing.venue_id == pending_start["venue_id"], "原槽开始后页面身份变化")
                time.sleep(.6)

        def _read_source_binding(self, frame, expected, ordinal, stage):
            binding = super()._read_source_binding(frame, expected, ordinal, stage)
            if stage == "status" and binding.status == "running":
                self.nav._nav.engine.event("same_slot_running", dict(job_id=expected.job.id,
                    ordinal=ordinal, venue_id=binding.venue_id, slot=binding.slot, frame=frame,
                    sha256=digest(frame), observed_at=binding.observed_at.isoformat(),
                    actual_end_at=binding.actual_end_at.isoformat()))
            return binding

    def reject(*args, **kwargs):
        require(False, "保留原停点，隔离验收禁止领取或重进未核实的准备")

    observe = tour_rotation_observer.observe_tour_rotation
    with ExitStack() as stack:
        stack.enter_context(patch.object(tour_rotation_observer, "observe_tour_rotation",
            lambda *args, **kwargs: observe(*args, read_page=read_catalog_page, **kwargs)))
        stack.enter_context(patch.object(NativeEngine, "catalog_checkpoint", catalog_checkpoint, create=True))
        stack.enter_context(patch.object(tour_rotation_engine, "TourRotationEngineNav", WorkerNavigation))
        stack.enter_context(patch.object(tour_live_binding, "_PreparedTourAdapter", NativePreparedAdapter))
        stack.enter_context(patch.object(tour_due_recovery, "run_tour_due_recovery", reject))
        stack.enter_context(patch.object(tour_prepare_resume, "resume_tour_selection", reject))
        yield


def execution_summary(root, state):
    from tools.nationwide_tour import TourStore
    from tools.tour_route import select_tour_request, verify_tour_request
    from tools.tour_verified_source import load_tour_source, source_path

    store = TourStore(state / "tour.sqlite3")
    request = select_tour_request(store)
    if request is None:
        return dict(started=0, batches=0)
    progress = verify_tour_request(store, request)
    source = load_tour_source(source_path(state, request), store, request)
    rows = [dict(ordinal=item.ordinal, venue_id=item.venue_id, state=item.state,
                 slot=source["entries"].get(item.ordinal, {}).get("slot"),
                 intent_frame=item.intent_evidence, start_frame=item.start_evidence,
                 actual_end_at=item.actual_end_at.isoformat() if item.actual_end_at else None)
            for item in progress.venues]
    return dict(started=sum(row["state"] == "running" for row in rows), batches=1,
                job_id=request.job_id, plan=list(progress.job.plan.venue_ids), venues=rows)
