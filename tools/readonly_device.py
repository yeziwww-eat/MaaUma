"""独立的一帧只读生命周期；不导入生产 Engine，不产生任务输入许可。

默认工厂复用 device 的实例解析和截图配置。make_controller/Engine.boot 会多取帧、
启输入/业务线程/账本，不能用于本入口。原生对象显式销毁后才释放自己的 DeviceLease。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import socket
import stat
import sys
import threading
import time
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))
from device_lease import DeviceLease, DEFAULT_LOCK

# 清理未确认时强引用保留本进程自己的租约，绝不由GC提前放锁。
RETAINED = []


def utc():
    return datetime.now(timezone.utc).isoformat()


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def save_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


class ReadOnlyViolation(PermissionError):
    pass


def deny(*args, **kwargs):
    raise ReadOnlyViolation("只读观察永久拒绝输入、业务任务、许可和生产写入")


def deny_controller_type(base):
    # 白名单只开放连接和取帧；新增post方法默认拒绝，防库升级带入输入通道。
    denied = {name: deny for name in dir(base)
              if name.startswith("post_") and name not in ("post_connection", "post_screencap")}
    denied.update(set_mouse_lock_follow=deny, set_background_managed_keys=deny)
    # 库的__del__不清空handle，不能手动调用后再让GC二次销毁。
    denied["__del__"] = lambda self: None
    return type("ReadOnly" + base.__name__, (base,), denied)


class NativeCalls:
    """一个在途原生调用；超时不并行销毁同一handle。"""
    def __init__(self, timeout=40):
        self.timeout = timeout
        self.thread = None
        self.result = None
        self.error = None

    def settle(self, timeout):
        if self.thread is not None:
            self.thread.join(max(0, timeout))
            if self.thread.is_alive():
                return False
            self.thread = None
        return True

    def call(self, fn, timeout=None):
        if not self.settle(0):
            raise RuntimeError("仍有未完成原生调用，拒绝并发访问")
        self.result = self.error = None

        def work():
            try:
                self.result = fn()
            except BaseException as exc:
                self.error = exc

        self.thread = threading.Thread(target=work, name="readonly-native-call", daemon=True)
        self.thread.start()
        if not self.settle(self.timeout if timeout is None else timeout):
            raise TimeoutError("原生调用超时；禁止释放仍在使用的设备")
        if self.error is not None:
            raise self.error
        return self.result


class MaaBackend:
    """只用同一个原始Controller；native内部线程仅处理连接/取帧/识别。"""
    def __init__(self, record, out, *, offline_image=None):
        self.record, self.out = record, Path(out)
        self.ctrl = self.res = self.tasker = None
        self.offline_image = offline_image

    def connect(self, address):
        # 构造器只存字段；本方法必须在已持有租约的生命周期内调用。
        from maa.controller import AdbController, CustomController
        from maa.define import MaaAdbInputMethodEnum
        from maa.library import Library
        from maa.resource import Resource
        from maa.tasker import Tasker
        import device

        self.Library = Library
        # 仅进程内日志选项，不写生产配置，也不生成识别标注预览图。
        Tasker._set_api_properties()
        if not (Tasker.set_log_dir(self.out / "maa-log") and
                Tasker.set_save_draw(False) and Tasker.set_save_on_error(False)):
            raise RuntimeError("无法隔离只读库日志")
        self.record["library"] = {
            "controller_python": sha(ROOT / "py_libs/maa/controller.py"),
            "framework_path": str(Library.framework_libpath),
            "framework_sha256": sha(Library.framework_libpath),
            "input_methods": int(MaaAdbInputMethodEnum.Null),
        }
        # 不加载生产pipeline和自定义动作；日志随调用者工作目录写独立证据目录。
        if self.offline_image is None:
            cls = deny_controller_type(AdbController)
            self.ctrl = cls(adb_path=device.ADB, address=address,
                            screencap_methods=device.screencap_methods(),
                            input_methods=int(MaaAdbInputMethodEnum.Null), config={})
        else:
            # 此分支只用于明确标记的离线原生库验证，读取已有历史帧，不连ADB。
            import numpy as np
            from PIL import Image
            with Image.open(self.offline_image) as image:
                offline_frame = np.asarray(image.convert("RGB"))[:, :, ::-1].copy()
            methods = {name: (lambda *args: False) for name in (
                "start_app", "stop_app", "click", "swipe", "touch_down", "touch_move",
                "touch_up", "click_key", "input_text", "key_down", "key_up",
                "scroll", "relative_move", "inactive")}
            methods.update(connect=lambda self: True, request_uuid=lambda self: "offline-history",
                           screencap=lambda self: offline_frame.copy(), shell=lambda *args: None)
            cls = type("HistoryFrameController", (deny_controller_type(CustomController),), methods)
            self.ctrl = cls()
        self.record["controller_created"] += 1
        self.record["events"].append({"event": "controller_created", "at": utc()})
        if not self.ctrl.post_connection().wait().succeeded:
            raise RuntimeError("只读控制器连接失败，不切换输入方法或另建控制器")
        self.record["controller_connected"] += 1

    def capture(self):
        self.record["capture_requests"] += 1
        if not self.ctrl.post_screencap().wait().succeeded:
            raise RuntimeError("取帧失败；不重试或导航")
        frame = self.ctrl.cached_image
        if frame is None or len(frame.shape) != 3 or frame.shape[2] != 3:
            raise RuntimeError("未得到三通道原始帧")
        frame = frame.copy()
        frame.setflags(write=False)
        self.record["frame_at"] = utc()
        return frame

    def save_frame(self, frame):
        from PIL import Image
        # Maa返回BGR；PNG保留相同像素，非JPEG及非重画。
        path = self.out / "frame.png"
        Image.fromarray(frame[:, :, ::-1]).save(path)
        self.record["frame"] = {
            "path": str(path), "sha256": sha(path), "shape": list(frame.shape),
            "bgr_pixel_sha256": hashlib.sha256(frame.tobytes()).hexdigest(),
        }

    def ocr(self, frame):
        from maa.pipeline import JOCR, JRecognitionType
        from maa.resource import Resource
        from maa.tasker import Tasker
        # 与Controller一样显式管理native生命周期，失败时保留对象供收尾。
        self.res = type("OwnedResource", (Resource,), {"__del__": lambda self: None})()
        if not self.res.post_ocr_model(ROOT / "MaaUma/assets/resource/model/ocr").wait().succeeded:
            raise RuntimeError("OCR模型加载失败")
        self.tasker = type("ReadOnlyTasker", (Tasker,), {
            "__del__": lambda self: None, "post_task": deny, "post_action": deny})()
        if not self.tasker.bind(self.res, self.ctrl):
            raise RuntimeError("OCR Tasker绑定失败")
        self.record["ocr_requests"] += 1
        self.record["ocr_frame_pixel_sha256"] = hashlib.sha256(frame.tobytes()).hexdigest()
        job = self.tasker.post_recognition(JRecognitionType.OCR, JOCR(roi=(0, 0, 0, 0)), frame)
        job.wait()
        if not job.succeeded:
            raise RuntimeError("同帧OCR失败")
        detail = job.get()
        if detail is None:
            raise RuntimeError("OCR没有返回detail")
        blocks = []
        for node in detail.nodes or []:
            reco = node.recognition
            raw = getattr(reco, "raw_detail", None) or {}
            blocks.extend(raw.get("all", []) or [])
        return blocks

    def close(self):
        # 本函数整体在有界原生调用内；任何步骤失败不再销毁其依赖对象。
        if self.tasker is not None:
            if not self.tasker.post_stop().wait().succeeded:
                raise RuntimeError("Tasker停止未确认")
            self._destroy("tasker", "MaaTaskerDestroy")
        self._destroy("res", "MaaResourceDestroy")
        self._destroy("ctrl", "MaaControllerDestroy")
        return True

    def _destroy(self, attr, api):
        obj = getattr(self, attr)
        if obj is None:
            return
        handle = getattr(obj, "_handle", None)
        if handle:
            getattr(self.Library.framework(), api)(handle)
            obj._handle = None
            obj._own = False
        self.record["events"].append({"event": api + "_returned", "at": utc()})
        setattr(self, attr, None)

    click = tap = swipe = back = input_text = shell = start_app = stop_app = deny
    submit = submit_script = permit = anchor_ledger = deny


class OneFrameMonitor:
    """同步单次监控；零业务线程，截图和OCR串行复用同一设备及同一帧。"""
    def __init__(self, backend, calls, record):
        self.backend, self.calls, self.record = backend, calls, record
        self.closed = False
        self.scanned = False

    def observe(self):
        if self.closed or self.scanned:
            raise ReadOnlyViolation("单次监控禁止第二帧")
        self.scanned = True
        frame = self.calls.call(self.backend.capture)
        self.calls.call(lambda: self.backend.save_frame(frame))
        try:
            blocks = self.calls.call(lambda: self.backend.ocr(frame))
            self.record["ocr"] = {"ok": True, "blocks": blocks, "at": utc()}
        except BaseException as exc:
            self.record["ocr"] = {"ok": False, "blocks": None, "error": repr(exc), "at": utc()}
            raise
        finally:
            # 即使OCR失败仍保留先写好的原帧，不伪造识别结果。
            save_json(Path(self.backend.out) / "ocr.json", self.record.get("ocr"))

    def close(self):
        self.closed = True
        return True

    wait_ready = permit = deny


class Observation:
    def __init__(self, out, *, lease=None, backend_factory=MaaBackend,
                 preflight=lambda: None, target=None, timeout=40, cleanup_timeout=15):
        self.out = Path(out)
        self.lease = lease if lease is not None else DeviceLease()
        self.backend_factory = backend_factory
        self.preflight, self.target = preflight, target
        self.calls = NativeCalls(timeout)
        self.cleanup_timeout = cleanup_timeout
        self.backend = self.monitor = None
        self.owned = False
        self.started = False
        self.record = {
            "started_at": utc(), "pid": os.getpid(), "events": [], "device_inputs": 0,
            "input_permits": 0, "business_workers": 0, "production_writes": 0,
            "controller_created": 0, "controller_connected": 0, "capture_requests": 0,
            "ocr_requests": 0, "lease_acquired": False, "lease_released": False,
            "monitor_closed": None, "device_closed": None, "ocr": None, "frame": None,
        }

    def event(self, name):
        self.record["events"].append({"event": name, "at": utc()})

    def run(self):
        if self.started:
            raise ReadOnlyViolation("生命周期禁止再次启动")
        self.started = True
        code = 1
        try:
            self.preflight()
            self.event("preflight_passed")
            self.lease.acquire()
            self.owned = True
            self.record["lease_acquired"] = True
            self.event("lease_acquired")
            address = self.calls.call(self.target)
            self.record["target"] = address
            self.backend = self.backend_factory(self.record, self.out)
            self.calls.call(lambda: self.backend.connect(address))
            self.monitor = OneFrameMonitor(self.backend, self.calls, self.record)
            self.event("monitor_started")
            self.monitor.observe()
            code = 0
        except BaseException as exc:
            self.record["error"] = repr(exc)
            if exc.__cause__:
                self.record["error_cause"] = repr(exc.__cause__)
        finally:
            if not self.cleanup():
                code = 74
            self.record["finished_at"] = utc()
            self.record["exit_code"] = code
        return code

    def cleanup(self):
        if not self.owned:
            return True
        deadline = time.monotonic() + self.cleanup_timeout
        try:
            if self.monitor:
                self.record["monitor_closed"] = self.monitor.close() is True
                self.event("monitor_closed")
                if not self.record["monitor_closed"]:
                    raise RuntimeError("监控未关闭")
            if not self.calls.settle(deadline - time.monotonic()):
                raise TimeoutError("在途原生调用未结束，保留自身租约")
            if self.backend:
                self.record["device_closed"] = self.calls.call(
                    self.backend.close, timeout=max(0, deadline - time.monotonic())) is True
                if not self.record["device_closed"]:
                    raise RuntimeError("设备关闭未确认")
                self.event("device_closed")
            self.lease.release()
            self.owned = False
            self.record["lease_released"] = True
            self.event("lease_released")
            return True
        except BaseException as exc:
            self.record["cleanup_error"] = repr(exc)
            self.record["release_policy"] = "retained_until_process_exit; NOT confirmed normal release"
            if self not in RETAINED:
                RETAINED.append(self)
            return False

    boot = submit = submit_script = run_script = permit = anchor_ledger = deny


def lock_metadata(path):
    path = Path(path)
    s = path.lstat()
    if not stat.S_ISREG(s.st_mode) or path.is_symlink() or s.st_size != 1:
        raise RuntimeError("只允许既存常规非链接1字节锁；不创建、不初始化、不换锁")
    return {"size": s.st_size, "file_id": s.st_ino, "mtime_ns": s.st_mtime_ns}


def validate_review(review):
    if review.get("mode") != "single_frame_readonly" or review.get("instance") != 1:
        raise RuntimeError("缺少实例1只读源码审阅")
    required = {
        "tools/webui/scheduler.json", "tools/webui/scheduler.json.bak",
        "_debug/resource_ledger.json", "_debug/runs.json",
        "_research/feature-evidence/live394/daily.json",
        "_research/feature-evidence/live398/automatic-race-after-modal/chain.json",
        "_research/feature-evidence/live391/character-chain.json",
        "_research/feature-evidence/live393/batch/character-002/story.json",
        "_research/feature-evidence/live395/request/tour.sqlite3",
    }
    if len(review["protection"]) != 9 or {r["path"] for r in review["protection"]} != required:
        raise RuntimeError("必须提供准确九保护对象，不能用其他文件替代")
    if not {"tools/readonly_device.py", "tools/device_lease.py", "tools/device.py"}.issubset(
            {r["path"] for r in review["sources"]}):
        raise RuntimeError("必须提供入口与依赖源码摘要")
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(review["reviewed_at"])).total_seconds()
    if not 0 <= age <= 600:
        raise RuntimeError("执行前目标审阅已过期，需重新只读核验")
    for row in review["protection"] + review["sources"]:
        if sha(ROOT / row["path"]) != row["sha256"]:
            raise RuntimeError("前置摘要不匹配: " + row["path"])
    lock_metadata(DEFAULT_LOCK)
    with socket.socket() as probe:
        probe.settimeout(0.3)
        if probe.connect_ex(("127.0.0.1", 8765)) == 0:
            raise RuntimeError("生产服务端口在监听；不能未经现存Engine审阅再建控制器")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    review_path = args.review.resolve()
    review = json.loads(review_path.read_text(encoding="utf-8-sig"))
    out = args.out.resolve()
    evidence_root = (ROOT / "_debug/readonly-observations").resolve()
    if not out.is_relative_to(evidence_root) or out == evidence_root or out.exists():
        parser.error("--out必须为_debug/readonly-observations下全新目录")
    validate_review(review)
    out.mkdir(parents=True, exist_ok=False)
    sys.path.insert(0, str(ROOT / "py_libs"))
    # 原生库默认日志使用cwd；隔离到本次证据目录，不调用生产Toolkit配置。
    os.chdir(out)
    before = lock_metadata(DEFAULT_LOCK)

    def target():
        from device import resolve_mumu_address, ADB
        import subprocess
        address = resolve_mumu_address()
        if address != review["address"]:
            raise RuntimeError("当前实例1地址与刚审阅目标不符")
        # 只查前台，不start-server/connect/启动游戏；已有传输不可用即失败。
        obs.record["foreground_query_at"] = utc()
        query = subprocess.run([ADB, "-s", address, "shell", "dumpsys", "window", "windows"],
                               capture_output=True, text=True, timeout=10,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        obs.record["foreground_query_rc"] = query.returncode
        obs.record["foreground"] = [line.strip() for line in query.stdout.splitlines()
                                    if "mCurrentFocus" in line or "mFocusedApp" in line]
        if query.returncode:
            raise RuntimeError("只读前台查询失败")
        return address

    obs = Observation(out, preflight=lambda: validate_review(review), target=target)
    code = obs.run()
    obs.record["review_path"] = str(review_path)
    obs.record["review"] = review
    obs.record["lock_before"] = before
    obs.record["lock_after"] = lock_metadata(DEFAULT_LOCK)
    obs.record["prohibited_imports"] = [name for name in sys.modules if name in (
        "server", "webui.server", "scheduler", "nav_lib", "ocr_server", "task_input_gate", "power")]
    obs.record["live_native_call_threads"] = [t.name for t in threading.enumerate()
                                             if t.name == "readonly-native-call"]
    obs.record["protection_after"] = [
        {"path": row["path"], "sha256": sha(ROOT / row["path"]),
         "unchanged": sha(ROOT / row["path"]) == row["sha256"]}
        for row in review["protection"]]
    if not all(row["unchanged"] for row in obs.record["protection_after"]):
        code = 75
        obs.record["exit_code"] = code
    save_json(out / "evidence.json", obs.record)
    print(json.dumps({"exit_code": code, "evidence": str(out / "evidence.json"),
                      "lease_released": obs.record["lease_released"],
                      "device_inputs": 0}, ensure_ascii=False), flush=True)
    # 未确认清理时不主动解锁；CLI正常退出后OS回收本进程句柄，不杀任何进程清锁。
    return code


if __name__ == "__main__":
    raise SystemExit(main())
