"""One-shot field capture, callable only from the existing parent catalog task."""
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import inspect
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from uuid import uuid4

from bounded_catalog_session import CatalogSession, ROOT
import stationary_proof
from catalog_proof import (Frame, SHOP, CURRENCY, SKU, TITLE, category_point, catalog_rows,
                           digest, home_point, inspect_page, lowest_shoe, overlap, pixels,
                           preview_point, require)
from daily_race_plan import game_day

HERE = ROOT / "_fixtures/s3-clover-formal-staging-20261208"
PARENT_FILE = ROOT / "tools/webui/server.py"
DOWN = (445, 900, 445, 700, 650)
UP = (445, 700, 445, 900, 650)
MAX_SCROLL = 36
FRAME_AGE = 30
FIELD_WINDOW = 15 * 60
PERMIT_MARGIN = 8


def utc():
    return datetime.now(timezone.utc)


def record(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def reserve(path, value):
    try:
        record(path, value)
    except FileExistsError as error:
        raise RuntimeError("本现场已有原意图；只允许观察后继，禁止再次派发") from error


def child_directory(path, root):
    path = Path(path)
    resolved = path.resolve(strict=True)
    require(resolved.is_relative_to(root) and resolved != root, "父任务必须使用本次新隔离目录")
    while path != root:
        require(path.exists() and not path.is_symlink() and not path.is_junction(),
                "隔离输出路径不得经过链接")
        if path.parent == path:
            raise ValueError("父任务必须使用本次新隔离目录的绝对路径")
        path = path.parent
    return resolved


class _VerifiedRun:
    def __init__(self, nav, field_id, expected_address, expected_game_day, root):
        self.nav = nav
        self.engine = nav.engine
        self.parent_input = self.engine._catalog_input
        self.parent_code = self.parent_input.__func__.__code__
        self.parent_final_code = next(code for code in self.parent_code.co_consts
                                      if inspect.iscode(code) and code.co_name == "final_check")
        self.owner = threading.get_ident()
        self.lease = getattr(self.engine, "_device_lease", None)
        self.monitor = self.engine._loading_monitor
        self.loading_key = self.engine._loading_key
        self.controller = self.engine.ctrl
        self.guard = nav.guard
        self.root = root
        self.session_directory = child_directory(nav.directory, root)
        self.directory = self.session_directory / ("verified-" + uuid4().hex)
        self.binding = dict(schema="clover-verified-preview/1", field_session=field_id,
                            parent_session=nav.job_id, address=expected_address,
                            game_day=expected_game_day, shop=SHOP, currency=CURRENCY,
                            sku=SKU, quantity_requested=1)
        self.home = nav.home
        self.started = time.monotonic()
        self.opened_at = utc()
        self.quote_request = self.quote_history = None
        self.quote_origin = self.quote_frame = None
        self.quote_started = False
        self.phase = "initial"
        self.pending = None
        self.ticket = None
        self.native_ticket = None
        self.active = False
        self.preview_post_attempted = False
        self.preview_receipt = False
        self.sequence = 0
        self.route = []
        self.snapshot = None
        self.top_pair = self.tail_pair = self.renew_pair = None
        self.page = None
        self.enter_receipt = None
        self.offset = 0

    def parent_ok(self, *, posting=False):
        me = threading.get_ident()
        nav, engine = self.nav, self.engine
        require((me == self.owner or me == nav._dispatch_thread
                 or posting and threading.current_thread() is nav.calls.thread)
                and self.lease is not None and self.lease._file is not None
                and self.monitor is not None and self.loading_key is not None
                and engine._catalog_session is nav and engine._catalog_owner == self.owner
                and engine._device_lease is self.lease
                and engine._loading_monitor is self.monitor and engine._loading_key == self.loading_key
                and engine._loading_owner == self.owner and engine._loading_job_id == nav.job_id
                and self.monitor._nav is nav and self.monitor._address == nav.address
                and engine.ctrl is self.controller is nav.ctrl and self.controller is not None
                and nav.guard is self.guard and nav.job_id == self.binding["parent_session"]
                and nav.home == self.home and nav.address == self.binding["address"]
                and nav.directory == self.session_directory and not engine.stop_flag.is_set()
                and 0 <= time.monotonic() - self.started < FIELD_WINDOW
                and game_day(utc()) == self.binding["game_day"],
                "原父会话、设备、游戏日或一次性时限失效")
        state = self.monitor.snapshot()
        require(not self.monitor._stop.is_set() and state["error"] is None
                and state["scanned"] is True and state["loading"] is False
                and state["game_ready"] is True and state["observation"] == "clear",
                "父 Engine 加载/前台许可失效")
        require(self.guard() is True, "原父任务许可失效")
        return True

    def capture(self, label, *, native=False):
        self.parent_ok()
        if not native:
            self.engine._wait_loading_ready()
            self.parent_ok()
        require(self.nav.foreground_state_for_home(self.home, address=self.nav.address)["kind"] == "game",
                "原设备游戏已离开前台")
        self.sequence += 1
        path = self.directory / f"{self.sequence:03}-{label}.png"
        require(not path.exists(), "证据原图不可覆盖")
        started = time.monotonic()
        require(self.nav.shot(path) is True, "父 Engine 截图失败")
        captured_at = utc().isoformat()
        self.parent_ok()
        pixels(path)
        return Frame(path, digest(path), captured_at, started)

    def page_from(self, frame):
        return inspect_page(frame, self.nav.ocr_saved_frame)

    def target(self, key, frame):
        frame.require_unchanged()
        if key == "home-shop" and self.phase == "initial":
            return home_point(frame.path, self.nav.ocr_saved_frame)
        if key == "enter-clover" and self.phase in ("initial", "category"):
            return category_point(frame.path, self.nav.ocr_saved_frame)
        require(self.enter_receipt is not None and self.page is not None and
                self.phase in ("top", "collecting", "returning", "target"), "缺本会话四叶草入口回执")
        page = self.page_from(frame)
        require(page.balance == self.page.balance and page.stationary(self.page),
                "最新帧与本次目录检查点不一致")
        if key == "prove-top" and self.phase == "top" and page.top:
            return UP
        if self.phase == "collecting" and key == f"scan-{self.scan_index}":
            return DOWN
        if self.phase == "returning" and key == f"return-{self.return_index}":
            return UP
        if key == "preview-clover" and self.phase == "target":
            self.verify_snapshot()
            return preview_point(page, self.nav.ocr_saved_frame, self.snapshot["target"], self.offset)
        raise ValueError("动作不在本次隔离预览范围")

    def verify_snapshot(self):
        require(self.snapshot is not None and self.snapshot["binding"] == self.binding
                and self.snapshot["entry"] == self.enter_receipt
                and self.snapshot["target"]["sku"] == SKU and self.snapshot["target"]["title"] == TITLE
                and self.snapshot["target"]["currency"] == CURRENCY
                and self.snapshot["target"]["shop"] == SHOP
                and self.snapshot["target"]["quantity_requested"] == 1
                and self.snapshot["target"] == lowest_shoe(self.snapshot["rows"], self.page.balance)
                and digest(self.snapshot_path) == self.snapshot_sha
                and json.loads(self.snapshot_path.read_bytes()) == self.snapshot_serialized,
                "当次完整目录、入口、最低价并列选择或鞋 SKU 绑定失效")
        for item in (*self.snapshot["pages"], self.snapshot["entry"],
                     self.snapshot["top_before"], self.snapshot["tail_after"]):
            require(digest(item["path"]) == item["sha256"], "已绑定当次目录原图变化")

    def validate_action(self, action):
        require(sys._getframe(1).f_code is self.parent_code
                and self.active and self.pending is not None and action is self.pending[0]
                and self.ticket is None and action["key"] not in self.nav.issued
                and self.nav.inputs < 2 * MAX_SCROLL + 4,
                "缺少父会话原动作或一次性许可")
        self.parent_ok()
        frame = self.pending[1]
        require(0 <= time.monotonic() - frame.started < FRAME_AGE
                and action["source_sha256"] == frame.sha256
                and self.target(action["key"], frame) == tuple(action["args"]),
                "父许可阶段的原帧已过期或目标变化")
        frame.require_unchanged()
        if action["key"] == "preview-clover":
            reserve(self.root / "preview-intent.json",
                    dict(binding=self.binding, action=action, frame=frame.record(), outcome="unknown",
                         claimed_at=utc().isoformat()))
        record(self.directory / (action["key"] + "-intent.json"),
               dict(binding=self.binding, action=action, frame=frame.record(), outcome="unknown"))
        self.nav.issued.add(action["key"])
        self.ticket = action

    def final_dispatch_check(self, action, original_guard):
        require(sys._getframe(1).f_code is self.parent_final_code
                and self.active and self.pending is not None and action is self.pending[0]
                and original_guard is self.guard and self.ticket is action
                and self.nav._dispatch_thread == threading.get_ident(),
                "缺少父 Engine 签发的最终输入许可")
        self.parent_ok()
        original = self.pending[1]
        original.require_unchanged()
        latest = self.capture("dispatch-" + action["key"], native=True)
        point = self.target(action["key"], latest)
        original.require_unchanged()
        latest.require_unchanged()
        require(point == tuple(action["args"]) and
                0 <= time.monotonic() - original.started < FRAME_AGE and
                0 <= time.monotonic() - latest.started < FRAME_AGE,
                "父派发前最新原帧或目标变化")
        self.parent_ok()
        self.native_ticket = (threading.get_ident(), action, point, latest)
        return True

    def seal(self):
        """Install the narrow contract on the active, previously input-free session."""
        nav, ctrl = self.nav, self.controller
        raw_click, raw_swipe = ctrl.post_click, ctrl.post_swipe

        def native(kind, raw, args):
            token = self.native_ticket
            require(self.active and token is not None and token[0] == threading.get_ident()
                    and token[1] is self.ticket and token[1]["kind"] == kind
                    and token[2] == args and 0 <= time.monotonic() - token[3].started < FRAME_AGE
                    and not self.engine.stop_flag.is_set(), "底层输入缺少最新帧的一次性父许可")
            self.native_ticket = None
            self.parent_ok(posting=True)
            latest = token[3]
            self.pending[1].require_unchanged()
            latest.require_unchanged()
            require(0 <= time.monotonic() - latest.started < FRAME_AGE
                    and game_day(utc()) == self.binding["game_day"]
                    and not self.engine.stop_flag.is_set(), "原生输入前最新帧、游戏日或许可失效")
            if token[1]["key"] == "preview-clover":
                require(digest(self.snapshot_path) == self.snapshot_sha,
                        "原生输入前目录快照变化")
                self.preview_post_attempted = True
            return raw(*args)

        def dispatch(action, *, before_input=None, wait=2):
            require(self.active and self.pending is not None and action is self.pending[0]
                    and self.ticket is action and inspect.isfunction(before_input)
                    and before_input.__code__ is self.parent_final_code
                    and sys._getframe(1).f_code is self.parent_code
                    and threading.get_ident() == self.owner and self.native_ticket is None,
                    "底层派发只接受父 Engine 当前一次性许可")
            nav._dispatch_consumed = False
            try:
                return CatalogSession.dispatch(nav, action, before_input=before_input, wait=wait)
            finally:
                self.ticket = self.native_ticket = None

        ctrl.post_click = lambda *args: native("click", raw_click, args)
        ctrl.post_swipe = lambda *args: native("swipe", raw_swipe, args)
        nav.validate_action = self.validate_action
        nav.final_dispatch_check = self.final_dispatch_check
        nav.dispatch = dispatch
        self.active = True

    def move(self, key, frame):
        require(self.pending is None and self.active and not self.preview_post_attempted,
                "本现场已停止派发")
        point = self.target(key, frame)
        action = dict(key=key, kind="click" if len(point) == 2 else "swipe", args=list(point),
                      source_sha256=frame.sha256, binding=self.binding)
        if key == "preview-clover":
            action["catalog_sha256"] = self.snapshot_sha
        self.pending = action, frame
        require(self.parent_input(self.nav, action, before_input=self.guard, wait=2) is True,
                "父 Engine 未返回已核原生回执")
        self.route.append(dict(key=key, source=frame.record(), args=list(point)))
        self.pending = None

    def collect(self, initial):
        self.phase = "top"
        self.page = first = self.page_from(initial)
        require(first.top, "分类后首帧并非目录顶端")
        self.move("prove-top", first.frame)
        self.page = self.page_from(self.capture("catalog-top"))
        require(self.page.top and self.page.stationary(first) and self.page.balance == first.balance,
                "目录顶部停滚或余额未核实")
        # 两张顶部原帧各自带自己的摘要，"同一位置"的跨帧主张另记成可复算的测量。
        self.top_pair = stationary_proof.proof(first, self.page)
        pages, links = [self.page], []
        self.phase = "collecting"
        for self.scan_index in range(1, MAX_SCROLL + 1):
            previous = self.page
            self.move(f"scan-{self.scan_index}", previous.frame)
            self.page = self.page_from(self.capture("catalog-page"))
            if previous.bottom and self.page.bottom and self.page.stationary(previous):
                require(self.page.balance == previous.balance, "尾帧四叶草余额变化")
                self.tail_pair = stationary_proof.proof(previous, self.page)
                break
            links.append(overlap(previous, self.page, "bottom"))
            pages.append(self.page)
        else:
            raise ValueError("未在滚动上限内核实目录尾部停滚")
        rows = catalog_rows(pages, links, self.nav.ocr_saved_frame)
        target = lowest_shoe(rows, first.balance)
        self.offset = sum(link["shift"] for link in links)
        self.snapshot = dict(binding=self.binding, entry=self.enter_receipt,
                             route=list(self.route), top_before=first.record(),
                             pages=[page.record() for page in pages], tail_after=self.page.record(),
                             top_pair=self.top_pair, tail_pair=self.tail_pair,
                             overlaps=links, rows=rows, target=target)
        self.snapshot_path = self.directory / "catalog-proof.json"
        record(self.snapshot_path, self.snapshot)
        self.snapshot_sha = digest(self.snapshot_path)
        self.snapshot_serialized = json.loads(self.snapshot_path.read_bytes())
        self.renew_tail()

    def renew_tail(self):
        """取证收尾后重取一张同页原帧，作为接下来的即时许可帧。

        完整目录证据（首尾停滚、相邻重叠、每行价格）此时已在 snapshot 里逐帧带摘要定格；
        取证本身的耗时会把尾帧用到寿命边缘，这里既不延长寿命、也不拿旧帧派发：
        重拍必须仍是同一页（同一余额、同一滚动条、同一视口、仍在底部），否则立即停止。
        """
        older = self.page
        if FRAME_AGE - (time.monotonic() - older.frame.started) > PERMIT_MARGIN:
            return older
        fresh = self.capture("permit-tail")
        page = self.page_from(fresh)
        tail = self.snapshot["tail_after"]
        require(page.bottom and page.stationary(older)
                and page.balance == self.snapshot["target"]["balance"]
                and page.balance == tail["balance"] and page.thumb == tuple(tail["thumb"]),
                "取证后即时许可帧与本次目录尾帧不一致")
        self.renew_pair = stationary_proof.proof(older, page)
        record(self.directory / "renew-pair.json",
               dict(binding=self.binding, renew_pair=self.renew_pair,
                    gate=stationary_proof.GATE, thresholds=stationary_proof.THRESHOLDS))
        self.verify_snapshot()
        self.page = page
        return page

    def return_to_target(self):
        self.phase = "returning"
        for self.return_index in range(1, MAX_SCROLL + 1):
            # Reverse navigation traces source frames and joins them to the same catalog coordinates.
            if 515 <= self.snapshot["target"]["position"] - self.offset <= 965:
                preview_point(self.page, self.nav.ocr_saved_frame, self.snapshot["target"], self.offset)
                self.phase = "target"
                return
            require(not self.page.top, "回查到顶端时仍未核实鞋行")
            previous = self.page
            self.move(f"return-{self.return_index}", previous.frame)
            self.page = self.page_from(self.capture("return-page"))
            link = overlap(previous, self.page, "top")
            self.offset -= link["shift"]
            record(self.directory / f"return-{self.return_index}-overlap.json", link)
        raise ValueError("未在回查上限内核实鞋行")

    def bind_quote_request(self, request, history):
        if __package__:
            from .shop_prepare import ShopPrepareRequest, snapshot_digest
        else:
            from shop_prepare import ShopPrepareRequest, snapshot_digest

        require(type(request) is ShopPrepareRequest and type(history) is tuple,
                "缺已保存的原鞋准备请求或完整历史")
        request.validate()
        require((request.shop, request.product, request.quantity, request.month) ==
                (SHOP, SKU, 1, self.binding["game_day"][:7]),
                "只接当前游戏月的原单份四叶草鞋请求")
        require(snapshot_digest(history) == request.history_sha256
                and all(op.state == "completed" and op.operation_id != request.operation_id
                        for op in history), "原鞋报价历史或操作标识不符")
        self.quote_request, self.quote_history = request, history
        self.binding["prepare_request"] = asdict(request)

    def pair_recheck(self, name, before, after):
        """从两张原 PNG 独立复算一对待证「同一位置」，并与当次快照的记录对上。

        `viewport_sha256` 是单帧指纹，跨帧相等只说明像素级完全相同；所以这里既不
        要求它相等，也不允许把「相等」读成结论：两帧各记各的哈希，结论只由原图上
        重新跑出来的位移测量给出。两张必须是**不同的**原帧（同一文件重复引用不算）。
        """
        stored = self.renew_pair if name == "renew_pair" else self.snapshot.get(name)
        require(type(stored) is dict and type(before) is dict and type(after) is dict
                and stored["before"] == before and stored["after"] == after
                and before["sha256"] != after["sha256"]
                and Path(before["path"]).name != Path(after["path"]).name,
                f"同一位置主张缺两张不同的原帧：{name}")
        return stationary_proof.recheck(
            stored, pixels(Path(before["path"])), pixels(Path(after["path"])))

    def require_quote_source(self, request, history, *, reviewing=False):
        if __package__:
            from .shop_catalog import get_clover_shoe_planning_item
        else:
            from shop_catalog import get_clover_shoe_planning_item
        from shop_product_selection import ProductSelection

        require(threading.get_ident() == self.owner and self.active
                and self.phase == "observation_only" and self.pending is None
                and self.preview_receipt and self.preview_post_attempted
                and self.quote_started is reviewing and self.quote_frame is not None
                and self.quote_request == request and self.quote_history == history
                and self.binding.get("prepare_request") == asdict(request),
                "同一父会话原单份请求、已核预览回执或后继帧缺失")
        self.parent_ok()
        require(self.quote_origin == (self.snapshot_path, self.snapshot_sha, self.page.frame, self.offset)
                and json.loads(json.dumps(self.snapshot)) == self.snapshot_serialized,
                "原预览绑定的完整目录已变化")
        frame = self.quote_frame
        origin = self.page.frame
        route = self.route[-1]
        steps = {step["key"]: step["source"] for step in self.snapshot["route"]}
        top, pages, tail, links = (self.snapshot[key] for key in
                                   ("top_before", "pages", "tail_after", "overlaps"))
        require(route["key"] == "preview-clover" and route["source"] == origin.record()
                and steps.get("enter-clover") == self.snapshot["entry"]
                and steps.get("prove-top") == {field: top[field] for field in
                                              ("path", "sha256", "captured_at")},
                "分类、顶部停滚或鞋预览的原入口回执不符")
        # 首尾停滚改为「滚动条/余额按帧精确相等 + 两张原帧位移测量复算」。
        view_fields = ("thumb", "balance")
        require(len(pages) >= 3 and len(links) == len(pages) - 1
                and pages[0]["thumb"][0] == 486 and pages[-1]["thumb"][1] == 1011
                and all(top[key] == pages[0][key] and tail[key] == pages[-1][key]
                        for key in view_fields)
                and all((link["before"], link["after"], link["direction"]) ==
                        (first["sha256"], second["sha256"], "bottom")
                        for first, second, link in zip(pages, pages[1:], links)),
                "当次目录首尾停滚或连续相邻帧不完整")
        require(self.pair_recheck("top_pair", top, pages[0])
                and self.pair_recheck("tail_pair", pages[-1], tail),
                "首尾两张原帧的同一位置主张无法从原 PNG 复算")
        records = (self.snapshot["entry"], top, *pages, tail, origin.record(), frame.record())
        require(all(Path(item["path"]).parent == self.directory
                    and child_directory(item["path"], self.directory).parent == self.directory
                    for item in records) and self.snapshot_path.parent == self.directory
                and child_directory(self.snapshot_path, self.directory) == self.snapshot_path,
                "目录或预览原图来自其他会话")
        stamps = [datetime.fromisoformat(item["captured_at"]) for item in records]
        observed = stamps[-1]
        expires = min(observed + timedelta(seconds=FRAME_AGE),
                      self.opened_at + timedelta(seconds=FIELD_WINDOW))
        require(all(stamp.utcoffset() is not None for stamp in stamps)
                and self.opened_at <= stamps[0] and stamps == sorted(stamps)
                and stamps[-2] < observed and origin.path != frame.path,
                "分类、完整目录与原预览的采集顺序不符")
        self.verify_snapshot()
        origin.require_unchanged()
        frame.require_unchanged()
        require(observed <= utc() < expires and 0 <= time.monotonic() - frame.started < FRAME_AGE,
                "原鞋预览帧或父会话报价窗口已过期")
        target = self.snapshot["target"]
        item = get_clover_shoe_planning_item(request.shop, request.product)
        point = tuple(route["args"])
        require(item["title"] == target["title"], "原鞋目录身份变化")
        selection = ProductSelection(SHOP, SKU, item["title"], item["category"], target["price"],
                                     target["balance"], target["limit_kind"], target["limit"],
                                     point[1], point, str(origin.path))
        return frame, selection, observed, expires

    def run(self, *, prepare_ledger=None, read_settings=None):
        self.parent_ok()
        require(self.nav.inputs == 0 and not self.nav.issued and not self.nav.allow_dispatch,
                "须在父会话尚无任何输入时作为独占回调调用")
        reserve(self.root / "field-session.json",
                dict(binding=self.binding, output=str(self.directory), opened_at=utc().isoformat()))
        self.directory.mkdir()
        result = dict(binding=self.binding, payments=0, can_submit=False, status="stopped_before_preview")
        try:
            self.seal()
            start = self.capture("start")
            try:
                category_point(start.path, self.nav.ocr_saved_frame)
            except ValueError:
                self.move("home-shop", start)
                self.phase = "category"
                start = self.capture("category")
            self.move("enter-clover", start)
            self.enter_receipt = start.record()
            self.collect(self.capture("catalog-entrance"))
            self.return_to_target()
            self.quote_origin = (self.snapshot_path, self.snapshot_sha, self.page.frame, self.offset)
            self.move("preview-clover", self.page.frame)
            self.preview_receipt = True
            self.phase = "observation_only"
            self.quote_frame = self.capture("preview-successor")
            result["successor"] = self.quote_frame.record()
            result["status"] = "successor_saved_manual_review_required"
            result.update(current_quote=None, quantity_per_unit=None)
            if self.quote_request is not None:
                try:
                    if __package__:
                        from .shop_live_adapters import ShopLiveAdapter
                    else:
                        from shop_live_adapters import ShopLiveAdapter

                    adapter = ShopLiveAdapter(self.nav, self.directory, clover_parent=self)
                    if prepare_ledger is None:
                        quote = adapter.read_offer(self.quote_request, self.quote_history)
                    else:
                        if __package__:
                            from .shop_prepare_store import prepare_stored_request
                        else:
                            from shop_prepare_store import prepare_stored_request

                        routed = prepare_stored_request(prepare_ledger, read_offer=adapter.read_offer,
                                                        read_settings=read_settings)
                        if routed is None:
                            result["status"] = "successor_quoted_not_planned"
                        else:
                            result.update(status="successor_plan_prepared", plan_request=asdict(routed))
                        if not hasattr(self, "_issued_preview_offer"):
                            return result
                        quote = self._issued_preview_offer[0]
                    current = asdict(quote)
                    for key in ("observed_at", "valid_until"):
                        current[key] = current[key].isoformat()
                    if prepare_ledger is None:
                        result["status"] = "successor_quoted_preview_only"
                    result.update(current_quote=current, quantity_per_unit=quote.quantity_per_unit)
                except Exception as error:
                    result["quote_detail"] = f"{type(error).__name__}: {error}"
        except Exception as error:
            result["detail"] = f"{type(error).__name__}: {error}"
            if self.preview_receipt:
                result["status"] = "preview_successor_not_saved"
            elif self.preview_post_attempted:
                result["status"] = "preview_receipt_unknown"
        finally:
            self.active = False
            self.ticket = self.native_ticket = None
            self.engine.stop_flag.set()
            result["preview_native_post_attempted"] = self.preview_post_attempted
            result["route"] = self.route
            if self.snapshot is not None:
                result["catalog_proof"] = str(self.snapshot_path)
            result["stationary_proof"] = dict(gate=stationary_proof.GATE,
                                              thresholds=stationary_proof.THRESHOLDS,
                                              tail_pair=self.tail_pair,
                                              renew_pair=self.renew_pair)
            record(self.directory / "result.json", result)
        return result


def _bound_run(session, field_id, expected_address, expected_game_day):
    parent_method = getattr(session.engine._catalog_input, "__func__", None)
    require(type(session) is CatalogSession and parent_method is not None
            and Path(inspect.getfile(parent_method)).resolve() == PARENT_FILE
            and parent_method.__qualname__ == "Engine._catalog_input",
            "只接受正式父 Engine 的现有普通目录会话")
    require(isinstance(field_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{8,80}", field_id)
            and isinstance(expected_address, str) and expected_address == session.address,
            "须提供已授权现场身份与原设备地址")
    require(expected_game_day == game_day(utc()), "授权游戏日与当前游戏日不符")
    return _VerifiedRun(session, field_id, expected_address, expected_game_day, HERE)


def run_with_parent(session, *, field_id, expected_address, expected_game_day,
                    quote_request=None, quote_history=None, prepare_ledger=None, read_settings=None):
    """Use the original request in a trusted callback, with optional in-session planning."""
    run = _bound_run(session, field_id, expected_address, expected_game_day)
    if prepare_ledger is not None:
        if __package__:
            from .shop_prepare import snapshot_digest
        else:
            from shop_prepare import snapshot_digest
        if __package__:
            from .shop_route import select_shop_request
        else:
            from shop_route import select_shop_request

        require(callable(read_settings) and quote_request is None and quote_history is None,
                "准备模式只接原账本及实际设置读取器")
        quote_request = prepare_ledger.load_prepare_request()
        require(quote_request is not None and (quote_request.shop, quote_request.product,
                quote_request.quantity, quote_request.month) == (SHOP, SKU, 1, expected_game_day[:7]),
                "缺当游戏月原单份四叶草鞋请求")
        existing = select_shop_request(prepare_ledger)
        if existing is not None:
            require((existing.ledger_id, existing.operation_id) ==
                    (quote_request.ledger_id, quote_request.operation_id),
                    "账本存在其他未决计划")
            if __package__:
                from .shop_prepare_store import prepare_stored_request
            else:
                from shop_prepare_store import prepare_stored_request

            routed = prepare_stored_request(prepare_ledger, read_offer=None, read_settings=None)
            require(routed == existing, "原四叶草鞋计划身份变化")
            return dict(status="original_plan_reused", plan_request=asdict(routed),
                        payments=0, can_submit=False)
        quote_history = prepare_ledger.snapshot()
        require(snapshot_digest(quote_history) == quote_request.history_sha256,
                "原准备请求历史已变化")
    else:
        require(read_settings is None, "实际设置读取器须绑定原账本")
    if quote_request is not None or quote_history is not None:
        run.bind_quote_request(quote_request, quote_history)
    return run.run(prepare_ledger=prepare_ledger, read_settings=read_settings)


def observe_successor_with_parent(session, *, field_id, expected_address, expected_game_day):
    """Save one fresh raw successor under existing ownership, with no input permit."""
    run = _bound_run(session, field_id, expected_address, expected_game_day)
    run.parent_ok()
    intent_path = HERE / "preview-intent.json"
    raw = intent_path.read_bytes()
    intent = json.loads(raw)
    original = intent["binding"]
    require(all(original[key] == value for key, value in run.binding.items()
                if key != "parent_session") and intent["action"]["key"] == "preview-clover"
            and intent["outcome"] == "unknown" and run.nav.inputs == 0 and not run.nav.issued,
            "缺同现场、设备和游戏日的原预览意图")
    run.directory.mkdir()
    try:
        run.seal()
        require(intent_path.read_bytes() == raw, "原预览意图变化")
        frame = run.capture("successor-readonly")
        require(intent_path.read_bytes() == raw, "取证期间原预览意图变化")
        result = dict(status="successor_saved_manual_review_required", successor=frame.record(),
                      original_binding=original, observation_binding=run.binding,
                      preview_intent_sha256=digest(intent_path), payments=0, can_submit=False)
        record(run.directory / "result.json", result)
        return result
    finally:
        run.active = False
        run.engine.stop_flag.set()


if __name__ == "__main__":
    raise SystemExit("须在现有父 Engine 的受信任务回调内调用 run_with_parent。保存原图请用 inspect_saved_frame.py。")
