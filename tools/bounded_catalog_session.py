"""原Engine的目录任务适配器；同进程子任务不另建OCR服务或ADB控制器。"""
import hashlib
import json
import os
import threading
import time
import uuid
from contextlib import ExitStack, nullcontext
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def utc():
    return datetime.now(timezone.utc).isoformat()


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def deny(*args, **kwargs):
    raise RuntimeError("目录任务禁止该输入/业务动作")


class CatalogSession:
    def __init__(self, engine, directory, guard):
        from readonly_device import NativeCalls
        self.engine, self.directory, self.guard = engine, Path(directory).resolve(), guard
        self.job_id = "catalog-" + uuid.uuid4().hex
        self.calls = NativeCalls(timeout=40)
        self.events_lock = threading.Lock()
        self.ctrl = self.res = self.tasker = None
        self.address = None
        self.inputs = 0
        self.issued = set()
        self.allow_dispatch = False
        self.stage = "new"
        self._normal_detail_permit = None
        self.source_frame = None
        self.source_at = None
        self._dispatch_thread = None
        self._dispatch_consumed = False
        self.directory.mkdir(parents=True, exist_ok=True)

    def event(self, event, **fields):
        row = dict(event=event, at=utc(), pid=os.getpid(), thread=threading.get_ident(), **fields)
        with self.events_lock:
            with (self.directory / "events.jsonl").open("a", encoding="utf8") as f:
                f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
                f.flush()
                os.fsync(f.fileno())

    def connect(self):
        import device
        from maa.controller import AdbController
        from maa.define import MaaAdbInputMethodEnum
        from maa.library import Library
        from maa.resource import Resource
        from maa.tasker import Tasker
        self.Library = Library
        self.address = device.resolve_mumu_address()
        self.home = self.resolve_home_component(address=self.address)
        if self.foreground_state_for_home(self.home, address=self.address)["kind"] != "game":
            raise RuntimeError("前台不是指定游戏")
        Tasker._set_api_properties()
        if not (Tasker.set_log_dir(self.directory / "maa-log") and
                Tasker.set_save_draw(False) and Tasker.set_save_on_error(False)):
            raise RuntimeError("日志隔离失败")
        session = self
        def guarded(name):
            def call(ctrl, *args, **kwargs):
                if not session.allow_dispatch:
                    deny()
                return getattr(AdbController, name)(ctrl, *args, **kwargs)
            return call
        methods = {name: deny for name in dir(AdbController)
                   if name.startswith("post_") and name not in ("post_connection", "post_screencap")}
        methods.update(post_click=guarded("post_click"), post_swipe=guarded("post_swipe"),
                       set_mouse_lock_follow=deny, set_background_managed_keys=deny,
                       __del__=lambda self: None)
        cls = type("CatalogOwnedController", (AdbController,), methods)
        def create():
            self.ctrl = cls(adb_path=device.ADB, address=self.address,
                            screencap_methods=device.screencap_methods(),
                            input_methods=int(MaaAdbInputMethodEnum.Default), config={})
            self.engine.ctrl = self.ctrl
            self.event("controller_created", address=self.address)
            if not self.ctrl.post_connection().wait().succeeded:
                raise RuntimeError("控制器连接失败，不创建第二套控制器")
            self.res = type("CatalogResource", (Resource,), {"__del__": lambda self: None})()
            self.engine.res = self.res
            if not self.res.post_ocr_model(ROOT / "MaaUma/assets/resource/model/ocr").wait().succeeded:
                raise RuntimeError("OCR模型加载失败")
            self.tasker = type("CatalogTasker", (Tasker,), {
                "__del__": lambda self: None, "post_task": deny, "post_action": deny})()
            self.engine.tasker = self.tasker
            if not self.tasker.bind(self.res, self.ctrl):
                raise RuntimeError("同控制器OCR绑定失败")
            self.event("ocr_bound_same_controller")
        with self.engine.lock:
            self.calls.call(create)

    def path(self, value):
        path = Path(value).resolve()
        if not path.is_relative_to(self.directory) or path.is_symlink():
            raise RuntimeError("证据必须在独立目录")
        return path

    def _native_scope(self):
        # The task owner holds engine.lock while waiting for NativeCalls. Only
        # that call's final verifier may use its own native thread inline.
        if threading.current_thread() is self.calls.thread:
            if self._dispatch_thread != threading.get_ident():
                raise RuntimeError("非派发复核的native重入禁止")
            return nullcontext()
        return self.engine.lock

    def _native_call(self, fn):
        if threading.current_thread() is self.calls.thread:
            if self._dispatch_thread != threading.get_ident():
                raise RuntimeError("native不能join自身")
            return fn()
        return self.calls.call(fn)

    def shot(self, value):
        from PIL import Image
        path = self.path(value)
        with self._native_scope():
            def capture():
                if not self.ctrl.post_screencap().wait().succeeded:
                    raise RuntimeError("截图失败")
                image = self.ctrl.cached_image.copy()
                if image.shape != (1280, 720, 3):
                    raise RuntimeError("非720x1280原帧")
                return image
            image = self._native_call(capture)
            at = utc()
            Image.fromarray(image[:, :, ::-1]).save(path)
            self.event("frame", path=str(path), sha256=sha(path), captured_at=at,
                       bgr_sha256=hashlib.sha256(image.tobytes()).hexdigest())
        return True

    def ocr_saved_frame(self, value, roi, *, scale=1, only_rec=False):
        import numpy as np
        from PIL import Image
        from maa.pipeline import JOCR, JRecognitionType
        path = self.path(value)
        x, y, w, h = roi
        if not (0 <= x < x+w <= 720 and 0 <= y < y+h <= 1280 and 1 <= scale <= 4):
            raise ValueError("OCR范围错误")
        with self._native_scope():
            digest = sha(path)
            with Image.open(path) as image:
                if image.size != (720, 1280):
                    raise RuntimeError("OCR图尺寸错误")
                target = np.asarray(image.convert("RGB").crop((x,y,x+w,y+h)).resize(
                    (w*scale,h*scale), Image.Resampling.LANCZOS))[:, :, ::-1].copy()
            def recognize():
                job = self.tasker.post_recognition(JRecognitionType.OCR,
                    JOCR(roi=(0,0,0,0), only_rec=only_rec), target)
                job.wait()
                if not job.succeeded:
                    raise RuntimeError("同帧OCR失败")
                detail = job.get()
                if detail is None:
                    raise RuntimeError("OCR detail缺失")
                rows = []
                for node in detail.nodes or []:
                    rows.extend((node.recognition.raw_detail or {}).get("all", []) or [])
                result = []
                for row in rows:
                    bx, by, bw, bh = row["box"]
                    result.append(dict(text=row["text"], score=row["score"],
                        box=[x+bx/scale,y+by/scale,bw/scale,bh/scale]))
                return result
            result = self._native_call(recognize)
            if sha(path) != digest:
                raise RuntimeError("OCR期间保存帧改变")
            self.event("ocr", path=str(path), sha256=digest, roi=roi, scale=scale, blocks=result)
            return result

    def resolve_home_component(self, *, address=None):
        # 只复用nav_lib的只读前台查询；不调用其server/shot/OCR/input。
        import nav_lib
        return nav_lib.resolve_home_component(address=address)

    def foreground_state_for_home(self, home_component, *, address=None):
        import nav_lib
        result = nav_lib.foreground_state_for_home(home_component, address=address)
        self.event("foreground", address=address, **result)
        return result

    def bind_checkpoint(self, stage, frame):
        self.stage = stage
        self.source_frame = self.path(frame)
        self.source_at = time.monotonic()
        self.source_sha = sha(self.source_frame)
        self.event("checkpoint", stage=stage, frame=str(frame), sha256=self.source_sha)

    def validate_action(self, action):
        if self.engine.stop_flag.is_set():
            raise RuntimeError("错误/取消后禁止输入")
        if action["key"] in self.issued or self.inputs >= 6:
            raise RuntimeError("输入已尝试或超出6次目录预算")
        if self.source_frame is None or time.monotonic()-self.source_at > 120 or sha(self.source_frame) != self.source_sha:
            raise RuntimeError("缺少本段新帧身份")
        key, args = action["key"], action["args"]
        daily_list_actions = {
            "daily-list-home-race": ("home", 541, 1227, 541, 1227),
            "daily-list-race-hub": ("race_hub", 110, 1055, 295, 1110),
            "daily-list-daily-hub": ("daily_hub", 140, 975, 285, 1030),
        }
        daily_list_only = getattr(self, "daily_events_only", False) is True
        if daily_list_only or key in daily_list_actions:
            if not daily_list_only or key not in daily_list_actions:
                raise RuntimeError("每日赛事列表动作须使用专属会话")
            stage, left, top, right, bottom = daily_list_actions[key]
            valid = (self.stage == stage and self.inputs < 3
                     and callable(getattr(self, "final_dispatch_check", None))
                     and len(args) == 2 and all(type(v) is int for v in args)
                     and left <= args[0] <= right and top <= args[1] <= bottom)
        elif key == "home-race":
            valid = self.stage == "home" and args == [541,1227]
        elif key == "race-daily":
            valid = self.stage == "home" and "home-race" in self.issued and args == [201,1082]
        elif key == "daily-events":
            valid = self.stage == "daily_hub" and len(args)==2 and 140<=args[0]<=285 and 975<=args[1]<=1030
        elif key == "events-moonlight":
            valid = self.stage == "daily_events" and len(args)==2 and 250<=args[0]<=410 and 630<=args[1]<=690
        elif key == "events-jupiter":
            # 同一赛事目录里的下一张卡；原框是 JUPITER_LABEL (250,770,170,60)。
            valid = self.stage == "daily_events" and len(args)==2 and 250<=args[0]<=420 and 770<=args[1]<=830
        elif key in ("catalog-return-1", "catalog-return-2"):
            # 已核月光目录底部后复用赛后双返回段；未知派发不能重发第一或第二次返回。
            valid = (self.stage == "catalog-bottom" and args == [80,1080]
                     and (key == "catalog-return-1" or "catalog-return-1" in self.issued))
        elif key in ("scroll-1","scroll-2"):
            valid = self.stage == ("difficulties" if key=="scroll-1" else "scroll-1") and args == [650,970,650,650,600]
        else:
            valid = False
        if not valid or action["kind"] != ("swipe" if key.startswith("scroll") else "click"):
            raise RuntimeError("动作不在已审核目录范围")
        self.issued.add(key)

    def dispatch(self, action, *, before_input=None, wait=2):
        if before_input is not None and not callable(before_input):
            raise RuntimeError("最终复核必须是同进程受信函数")
        native_args = [int(v) for v in action["args"]]
        with self.engine.lock:
            def send():
                if self.engine.stop_flag.is_set():
                    raise RuntimeError("排队期间任务停止")
                try:
                    with ExitStack() as scope:
                        if before_input is not None:
                            if self._dispatch_consumed:
                                raise RuntimeError("最终派发已尝试，禁止重发")
                            self._dispatch_consumed = True
                            self._dispatch_thread = threading.get_ident()
                            try:
                                final_scope = getattr(self, "final_dispatch_scope", None)
                                if final_scope is not None:
                                    final_scope(scope)
                                if before_input() is not True:
                                    raise RuntimeError("最终复核没有返回字面True")
                            finally:
                                self._dispatch_thread = None
                        # No wait or queue between final validation and native post.
                        self.allow_dispatch = True
                        self.inputs += 1
                        job = (self.ctrl.post_click(*native_args) if action["kind"] == "click"
                               else self.ctrl.post_swipe(*native_args))
                    self.event("native_input_started", action=action)
                    if job.wait().succeeded is not True:
                        raise RuntimeError("输入回执未知，保留意图不重发")
                    self.event("native_input_receipt", action=action, succeeded=True)
                    return True
                finally:
                    self.allow_dispatch = False
            result = self.calls.call(send)
        # Animation waits only after the native receipt, never after recheck.
        if self.engine.stop_flag.wait(wait):
            raise RuntimeError("任务已取消")
        return result

    def input(self, key, *args):
        return self.engine._catalog_input(self, dict(key=key,
            kind="swipe" if key.startswith("scroll") else "click", args=list(args)))

    def close(self):
        with self.engine.lock:
            if not self.calls.settle(15):
                raise RuntimeError("native未退出，保留租约")
            def destroy():
                if self.tasker is not None and not self.tasker.post_stop().wait().succeeded:
                    raise RuntimeError("Tasker停止失败")
                for attr, api in (("tasker","MaaTaskerDestroy"),("res","MaaResourceDestroy"),("ctrl","MaaControllerDestroy")):
                    obj = getattr(self, attr)
                    if obj is not None and obj._handle:
                        getattr(self.Library.framework(), api)(obj._handle)
                        obj._handle = None
                        obj._own = False
                    setattr(self, attr, None)
                    self.event(api+"_returned")
            self.calls.call(destroy, timeout=15)
