"""引擎的受信研究会话：商店预览通道、巡演独占观察、目录/每日研究任务准入与发放许可。"""

from __future__ import annotations

import collections
import json
import os
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from . import _shared
from feature_runtime import is_unverified_feature

_s = _shared.SRV


_SHOP_PREVIEW_ROUTE_TRIES = 20


class _ShopPreviewNav:
    """受信预览的引擎内通道：只用原 Worker 的控制器与锁，不新建控制器。

    与 ``TourRotationEngineNav`` 同一口径：一次取帧/OCR/点击都在 ``engine.lock`` 内做完；
    OCR 走 ``SavedCatalogOCR`` 的本地识别器（只读保存帧，不碰设备）。
    ``frames`` / ``inputs`` 只在这里按真实发生的取帧与派发累加，会话只把它们读出去——
    计数不写死，也不为了过断言补数。
    """

    def __init__(self, engine) -> None:
        import nav_lib

        self.lock = engine.lock
        self.controller = engine.ctrl
        self.stop_flag = engine.stop_flag
        self.frames = 0
        self.inputs = 0
        self._reader = None
        self.spend_guard = nav_lib.spend_guard
        self.gem_screen = nav_lib.gem_screen

    def shot(self, frame):
        from PIL import Image

        with self.lock:
            if not self.controller.post_screencap().wait().succeeded:
                return False
            image = self.controller.cached_image.copy()
        if image.shape != (1280, 720, 3):
            return False
        Image.fromarray(image[:, :, ::-1]).save(frame)
        self.frames += 1
        return True

    def ocr_saved_frame(self, frame, roi, *, scale=1, only_rec=False):
        """保存帧只读 OCR；``only_rec`` 与导航侧同语义（大号数字不做整框检测）。"""
        from PIL import Image

        if self._reader is None:
            from legend_saved_ocr import SavedCatalogOCR

            self._reader = SavedCatalogOCR(_s.ASSET)
        x, y, w, h = roi
        with Image.open(frame) as image:
            crop = image.convert("RGB").crop((x, y, x+w, y+h)).resize(
                (w*scale, h*scale), Image.Resampling.LANCZOS)
        blocks = []
        for row in self._reader.recognize_image(crop, only_rec=only_rec):
            bx, by, bw, bh = row["box"]
            blocks.append(dict(text=row["text"], score=row["score"],
                               box=[x+bx/scale, y+by/scale, bw/scale, bh/scale]))
        return blocks

    def tap(self, x, y, wait=1.2):
        with self.lock:
            job = self.controller.post_click(int(round(x)), int(round(y)))
        self.inputs += 1
        return job.wait().succeeded is True and not self.stop_flag.wait(wait)

    def tap_box(self, box, why="", wait=1.2):
        import nav_lib

        x, y = nav_lib.center(box)
        return self.tap(x, y, wait)

    def close(self):
        self._reader = None


class _ShopPreviewPrepareSession:
    """预览作业体：把原 Worker 的控制器接到 ``shop_prepare.prepare_shop_request`` 上一次。

    只做准备：弹窗被打开、份数被调到请求里明确的那一份，落盘由 ``prepare_shop_request``
    自己的 CAS 链（``ShopDriver.prepare_once`` → ``ShopLedger.prepare``）完成。这里不提交、
    不付款，所以 ``submit_calls`` 就是本会话真实发生的兑换派发次数 0；取消与付款留给后续入口。
    账本、控制器与租约全部来自本进程的父作业（``run_preview_job`` 已在 Worker 内）。
    """

    def __init__(self, engine, binding, owns, request) -> None:
        from shop_ledger import ShopLedger
        from shop_preview_worker import ledger_path_for

        self.engine, self.binding, self.owns, self.request = engine, binding, owns, request
        self.ledger = ShopLedger(ledger_path_for(_s.WEB_DIR / "state", binding["root_name"]))
        self.nav = _ShopPreviewNav(engine)
        self.directory = _s.WEB_DIR / "state" / "shop-preview" / uuid.uuid4().hex
        self.directory.mkdir(parents=True)
        self.selection = None
        self.recorded = None
        self.prepare_calls = 0
        self.submit_calls = 0

    @property
    def frames(self):
        return self.nav.frames

    @property
    def inputs(self):
        return self.nav.inputs

    def _read_settings(self):
        return _s.SCHED.settings

    def _permit(self):
        from shop_preview_worker import PreviewRefused

        if self.owns() is not True:
            raise PreviewRefused("预览期间原父 Worker 许可已撤销")

    def _record(self, selection):
        """``CatalogSelection`` 落原目标用的回调；点击前必须先记，会话自己再留一份。"""
        self.recorded = selection

    def _open_dialog(self):
        """主页/商店分类 → 店铺目录 → 已核商品行 → 明确份数的兑换弹窗。"""
        from monthly_shop_navigate import MonthlyShopNavigation
        from shop_product_selection import CatalogSelection
        from shop_quantity_selection import configure_selected_quantity
        from shop_submit import ShopSubmitError

        route = MonthlyShopNavigation(self.nav, self.directory, self.request.shop)
        for _ in range(_SHOP_PREVIEW_ROUTE_TRIES):
            self._permit()
            if route.advance_once() == "catalog_ready":
                break
            self._permit()
            self.nav.stop_flag.wait(1.0)
        else:
            raise ShopSubmitError("商店目录未在预算内就绪；预览须从主页或商店分类起步")
        # 先把份数调到请求的那一份，再让 prepare 读同一次现场：读到的就是将被计划的那份。
        self.selection = CatalogSelection(
            self.nav, shop=self.request.shop, route_verified=True,
            guard=self.owns).open_preview(
                self.directory / ("catalog-" + uuid.uuid4().hex + ".png"),
                product=self.request.product, record=self._record)
        configure_selected_quantity(self.nav, self.directory, selection=self.selection,
                                    quantity=self.request.quantity,
                                    read_settings=self._read_settings, guard=self.owns,
                                    journal=self.directory / "quantity.json")

    def read_offer(self, request, expected):
        """一格新帧读弹窗：身份、份数、单价、余额、限额全部来自同一次已核读取。"""
        from datetime import timezone
        from monthly_shop import ExchangeObservation
        from shop_entry_callbacks import ShopEntrySources
        from shop_quantity_preview import read_quantity_preview
        from shop_submit import ExchangeConfirmation, ShopSubmitError

        self._permit()
        frame = self.directory / (uuid.uuid4().hex + ".png")
        if self.nav.shot(str(frame)) is not True:
            raise ShopSubmitError("商品兑换弹窗新帧截图失败")
        preview = read_quantity_preview(frame, selection=self.selection,
                                        ocr_saved_frame=self.nav.ocr_saved_frame)
        if (preview.shop, preview.product, preview.quantity) != (
                request.shop, request.product, request.quantity):
            raise ShopSubmitError("弹窗商品或份数与原准备请求不符")
        # 周期只有训练员店有已记载的重置时刻；其余店在 verify_period 里点名报缺。
        sources = ShopEntrySources(shop=request.shop, product=request.product, request=request,
                                   read=self.nav.ocr_saved_frame,
                                   clock=lambda: datetime.now(timezone.utc), asset_root=_s.ASSET)
        observed_at = datetime.now(timezone.utc)
        month, current, expiry = sources.verify_period(
            str(frame), {"captured_at": observed_at, "month": request.month})
        if preview.limit_kind == "per_exchange_max":
            monthly_limit, remaining, exchange_limit = None, None, preview.limit_value
        else:
            # 弹窗的 limit 格与收据 remaining_before 是同一格（249,785,158,41）：预览在那里
            # 读到的就是扣减前的「本月還剩 N 次」，即计划的 remaining_before；remaining_after
            # 是扣减后那格（N−q），只能用来交叉核对。月总额度另有来源，读不到点名报缺。
            remaining = preview.limit_value
            monthly_limit = sources.verify_monthly_limit(frame, request)
            exchange_limit = None
        observation = ExchangeObservation(
            month, preview.shop, preview.product, self.selection.category, preview.currency,
            preview.unit_price, preview.balance_before, monthly_limit, remaining, True,
            str(frame), preview.limit_kind, exchange_limit)
        # 串行归属已由 `_permit()` 的 owns() 核过（同一租约、同一线程、未停止）；
        # 有效期取商店周期到期与「本帧后 30 秒」的较早者，不延长。
        valid_until = min(expiry, observed_at + timedelta(seconds=30))
        return ExchangeConfirmation(observation, request.quantity, preview.total_price,
                                    current is True, True, month, observed_at, valid_until)

    def run(self):
        from shop_prepare import prepare_shop_request

        self._permit()
        self._open_dialog()
        # 弹窗已开、份数已核：这里正好调一次，落盘由 prepare 自己的 CAS 链完成。
        self.prepare_calls += 1
        return prepare_shop_request(self.ledger, self.request, read_offer=self.read_offer,
                                    read_settings=self._read_settings)

    def close(self):
        self.nav.close()


class _EngineResearch:
    def _shop_preview_prepare_factory(self, binding, owns, request):
        """``shop_preview_worker`` 的取用口：一次预览一个会话，用完即弃。"""
        return _ShopPreviewPrepareSession(self, binding, owns, request)

    @contextmanager
    def tour_rotation_observer(self, *, directory, guard, clock, dispatch_lock):
        """正式巡演一次独占观察，规划核验完成后交回设备。"""
        from tour_rotation_engine import TourRotationEngineNav
        from tour_rotation import ROTATION_FRAME_WINDOW
        from tour_submit import TourSubmitError

        def permitted():
            return not is_unverified_feature("nationwide_tour") and guard() is True

        if not permitted():
            raise TourSubmitError("巡演正式门禁已关闭")
        owner = threading.get_ident()
        with _s.STATE_LOCK:
            if (self.ctrl is None or not self.worker.is_alive()
                    or _s.STATE["status"] not in ("idle", "error") or self.task_queue.unfinished_tasks
                    or self._script_running() or self._maa_job is not None
                    or self._loading_monitor is not None or getattr(self, "_device_lease", None) is not None):
                raise TourSubmitError("父 Engine 未空闲，巡演观察未准入")
            lease = _s.DeviceLease().acquire()
            self._device_lease = lease
            self._tour_rotation_owner = owner
            self.stop_flag.clear()
        try:
            if not permitted():
                raise TourSubmitError("巡演正式门禁已关闭")
            nav = TourRotationEngineNav(self, _s.ASSET, dispatch_lock=dispatch_lock, stop_lock=_s.STATE_LOCK)
            self._tour_rotation_nav = nav
            job_id = uuid.uuid4().hex
            self._start_loading(job_id, nav=nav, frame=Path(directory) / job_id / "loading.png")
            monitor, key = self._loading_monitor, self._loading_key

            def serial_owner():
                return (self._tour_rotation_owner == threading.get_ident() == owner
                        and self._device_lease is lease and lease._file is not None
                        and self._tour_rotation_nav is nav and self.ctrl is nav.controller
                        and monitor is not None and self._loading_monitor is monitor
                        and key is not None and self._loading_key == key and self._loading_owner == owner
                        and not self.stop_flag.is_set() and self.worker.is_alive()
                        and self.task_queue.unfinished_tasks == 0 and not self._script_running())

            def loading_state():
                if not serial_owner() or not permitted():
                    raise TourSubmitError("巡演父 Engine 许可已撤销")
                state = monitor.snapshot()
                if state["error"] is not None:
                    raise state["error"]
                if monitor._stop.is_set():
                    raise TourSubmitError("巡演加载监控已停止")
                return state

            def ready():
                state = loading_state()
                if not (state["scanned"] and state["game_ready"] and state["observation"] == "clear"):
                    raise TourSubmitError("巡演已失去前台或加载许可")
                return True

            started = clock()
            while loading_state()["observation"] != "clear":
                if not started <= clock() < started + ROTATION_FRAME_WINDOW:
                    raise TourSubmitError("巡演未在期限内核实游戏前台")
                self.stop_flag.wait(.1)
            ready()
            yield nav, ready, serial_owner, _s.STATE_LOCK
        finally:
            # The monitor must finish its last device read before the lease is released.
            self._close_loading()
            with _s.STATE_LOCK:
                lease.release()
                self._device_lease = None
                self._tour_rotation_nav = None
                self._tour_rotation_owner = None

    def run_daily_research_task(self, directory, task, guard, request):
        """独立当日免费三票研究请求；生产门禁不变，复用唯一租约与监控。"""
        from bounded_daily_session import validate_request
        validate_request(request)
        return self.run_catalog_task(directory, task, guard, daily_request=request)

    def run_catalog_task(self, directory, task, guard, *, daily_request=None,
                         original_legend_observation=False, shop_preview_request=None,
                         friend_purchase_request=None):
        """受租约的目录研究任务；不启生产worker/Agent或账本锚定。"""
        from bounded_catalog_session import CatalogSession
        if type(original_legend_observation) is not bool or (original_legend_observation and daily_request is not None):
            raise ValueError("原传奇目录观察不得混用每日报名许可")
        if sum((shop_preview_request is not None, friend_purchase_request is not None,
                daily_request is not None, original_legend_observation)) > 1:
            raise ValueError("同一 Engine 会话只能使用一种研究许可")
        guard()
        with _s.STATE_LOCK:
            if (self.ctrl is not None or self.worker.is_alive() or self._script_running()
                    or self.task_queue.unfinished_tasks or self._loading_monitor is not None
                    or getattr(self, "_device_lease", None) is not None
                    or getattr(self, "_catalog_session", None) is not None):
                raise RuntimeError("Engine仍有所有权，拒绝目录任务")
            lease = _s.DeviceLease().acquire()
            self._device_lease = lease
            self._catalog_owner = threading.get_ident()
        session = None
        try:
            guard()
            if original_legend_observation:
                from legend_original_observation import OriginalLegendObservationSession
                session = OriginalLegendObservationSession(self, directory, guard)
            elif friend_purchase_request is not None:
                from bounded_friend_purchase import FriendPurchaseSession
                session = FriendPurchaseSession(self, directory, guard, friend_purchase_request)
            elif shop_preview_request is not None:
                from bounded_shop_preview_session import ShopPreviewSession
                session = ShopPreviewSession(self, directory, guard, shop_preview_request)
            elif daily_request is None:
                session = CatalogSession(self, directory, guard)
            else:
                from bounded_daily_session import DailySession
                session = DailySession(self, directory, guard, daily_request)
            self._catalog_session = session
            session.event("lease_acquired")
            session.connect()
            self._start_loading(session.job_id, nav=session,
                                frame=session.directory / "loading.png",
                                address=session.address)
            self._wait_loading_ready()
            session.event("task_started")
            return task(session)
        except BaseException:
            self.stop_flag.set()
            if session is not None:
                session.event("task_error", error=str(sys.exc_info()[1]))
            raise
        finally:
            # 监控或native未确认停止时保留租约，不能让下一任务撞上在途控制器。
            self.stop_flag.set()
            self._close_loading()
            if session is not None:
                session.event("monitor_closed")
                session.close()
                session.event("device_closed")
            self.ctrl = self.tasker = self.res = None
            lease.release()
            self._device_lease = None
            self._catalog_session = None
            self._catalog_owner = None
            if session is not None:
                session.event("lease_released")

    def _catalog_input(self, session, action, *, before_input=None, wait=2):
        """真实父Engine核验同进程子任务、唯一监控和持有租约后发放一次许可。"""
        if (getattr(self, "_catalog_session", None) is not session
                or getattr(self, "_catalog_owner", None) != threading.get_ident()
                or getattr(self, "_device_lease", None) is None
                or self._loading_owner != threading.get_ident()
                or self._loading_key is None):
            raise RuntimeError("目录输入缺少合法父任务身份")
        owner = self._catalog_owner
        lease, monitor, key = self._device_lease, self._loading_monitor, self._loading_key
        controller, guard = self.ctrl, session.guard
        try:
            session.guard()
            self._wait_loading_ready()
            session.validate_action(action)
            session.event("input_intent", action=action)
            session.guard()
            self._wait_loading_ready()
            # 许可只在此调用中消费；任何错误后stop_flag阻止后续输入。
            checked = getattr(session, "final_dispatch_check", None)
            if before_input is not None and not callable(checked):
                raise RuntimeError("此session未注册最终验证合同")
            if callable(checked):
                def final_check():
                    def owned(*, check_monitor=True):
                        if (self.stop_flag.is_set() or self._catalog_session is not session
                                or self._catalog_owner != owner or self._loading_owner != owner
                                or self._device_lease is not lease or lease._file is None
                                or self._loading_monitor is not monitor or self._loading_key != key
                                or self.ctrl is not controller or session.ctrl is not controller
                                or session.guard is not guard):
                            raise RuntimeError("最终派发原任务所有权失效")
                        state = monitor.snapshot()
                        if state["error"] is not None or state["loading"] or not state["scanned"]:
                            raise RuntimeError("最终派发加载许可失效")
                    owned()
                    if checked(action, before_input) is not True:
                        raise RuntimeError("最终验证合同拒绝")
                    owned()
                    return True
                session.event("input_permit", action=action)
                result = session.dispatch(action, before_input=final_check, wait=wait)
            else:
                if hasattr(session, "revalidate_dispatch"):
                    session.revalidate_dispatch()
                session.event("input_permit", action=action)
                result = session.dispatch(action)
            session.event("input_returned", action=action)
            return result
        except BaseException:
            self.stop_flag.set()
            raise

