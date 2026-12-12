"""指定姓名任务的持久绑定与现有 Engine 受限导航。"""
import math
import re
import threading
from pathlib import Path
from types import SimpleNamespace

from bounded_catalog_session import CatalogSession
from daily_race_plan import NeedsReview
from device import PKG
from legend_name_run import LegendNameParent
from legend_run import run_name_request, name_request_rc

BINDING_KEY = "legend_name_binding"
STATUSES = ("pending", "dispatched", "needs_review", "not_found", "selected")


def name_binding(value):
    if (type(value) is not dict or set(value) != {"request_file", "request_sha256", "status"}
            or type(value["request_file"]) is not str
            or not Path(value["request_file"]).is_absolute()
            or Path(value["request_file"]).name != "request.json"
            or type(value["request_sha256"]) is not str
            or re.fullmatch(r"[0-9a-f]{64}", value["request_sha256"]) is None
            or value["status"] not in STATUSES):
        raise NeedsReview("缺少有效的指定姓名持久原绑定")
    return dict(value)


class NameNavigation(CatalogSession):
    """只借用原 Engine 控制器；只开放已绑定的单次选卡。"""

    def __init__(self, engine, directory, guard, *, job_id, address, reader, dispatch_lock, stop_lock):
        super().__init__(engine, directory, guard)
        self.job_id, self.address, self.reader = job_id, address, reader
        self.ctrl = engine.ctrl
        self.dispatch_lock, self.stop_lock = dispatch_lock, stop_lock

    def ocr_saved_frame(self, frame, roi, *, scale, only_rec=False):
        if only_rec:
            raise NeedsReview("加载监控只接受普通 OCR")
        with self._native_scope():
            return self.reader.ocr_saved_frame(frame, roi, scale=scale)

    def tap_checked(self, x, y, *, wait, before_input):
        if not callable(before_input) or wait != 4:
            raise NeedsReview("指定姓名缺少最终复核回调或动画间隔不符")
        return self.engine._catalog_input(
            self, {"key": "legend-name-card", "kind": "click", "args": [x, y]},
            before_input=before_input, wait=wait)

    def validate_action(self, action):
        x, y = action["args"]
        if (self.guard() is not True or self.issued or self.inputs
                or action["key"] != "legend-name-card" or action["kind"] != "click"
                or not all(type(v) in (int, float) and math.isfinite(v) for v in (x, y))
                or not (0 <= x < 720 and 0 <= y < 1280)):
            raise NeedsReview("指定姓名只许可原目标单次点击")
        self.issued.add(action["key"])

    def final_dispatch_check(self, action, before_input):
        return (action["key"] in self.issued and not self.inputs
                and self.guard() is True and before_input() is True and self.guard() is True)

    def final_dispatch_scope(self, stack):
        stack.enter_context(self.dispatch_lock)
        stack.enter_context(self.stop_lock)

    def close(self):
        # The worker owns the controller. Only wait for this session's native call.
        with self.engine.lock:
            if not self.calls.settle(15):
                raise RuntimeError("指定姓名 native 调用未退出，保留设备租约")


def run_name_job(engine, job, *, root, stop_lock, resolve_address, read_config, gate):
    """从同一个队列的 worker 运行，原目录出结果后才启动设备许可。"""
    binding = job["legend_name"]
    request_file = Path(binding["request_file"])
    digest = binding["request_sha256"]
    owner = threading.get_ident()
    lease, controller = engine._device_lease, engine.ctrl
    session = None
    source = None

    def owns():
        return (not gate("daily_legend") and not engine.stop_flag.is_set()
                and engine._device_lease is lease and lease._file is not None
                and getattr(engine, "_timeout_job_id", None) != job["id"]
                and not engine._script_running() and engine._maa_job is None
                and engine.ctrl is controller and job["scheduler_permit"]() is True
                and (threading.get_ident() == owner or
                     (session is not None and session._dispatch_thread == threading.get_ident())))

    def check_source(expected):
        nonlocal source
        cfg = read_config()
        if (cfg.instance_index != 1 or cfg.adb_address not in (None, expected["address"])
                or getattr(controller, "_maauma_bound_source", None) != (1, expected["address"])):
            raise NeedsReview("指定姓名原目录设备与父控制器或本地配置不符")
        if source is not None and source != expected:
            raise NeedsReview("指定姓名原目录来源变化")
        source = expected

    def read_source():
        if (not owns() or source is None or session is None
                or engine._loading_monitor is None or engine._loading_owner != owner
                or engine._loading_job_id != job["id"]
                or engine._loading_monitor._address != source["address"]):
            raise NeedsReview("指定姓名实时来源缺少原父许可")
        address = source["address"]
        if resolve_address() != address:
            raise NeedsReview("指定姓名实时设备地址变化")
        fg = session.foreground_state_for_home(session.home, address=address)
        component = fg.get("component")
        if (fg.get("kind") != "game" or type(component) is not str
                or "/" not in component or component.split("/", 1)[0] != PKG):
            raise NeedsReview("指定姓名设备前台与原游戏包不符")
        if resolve_address() != address:
            raise NeedsReview("指定姓名核验期间设备地址变化")
        return source

    def wait_ready():
        nonlocal session
        if not owns() or source is None:
            raise NeedsReview("指定姓名缺少原父许可")
        if session is None:
            address = source["address"]
            if resolve_address() != address:
                raise NeedsReview("指定姓名实时设备地址与原目录不符")
            session = NameNavigation(engine, request_file.parent, owns, job_id=job["id"], address=address,
                                     reader=saved_ocr, dispatch_lock=job["dispatch_lock"], stop_lock=stop_lock)
            engine._catalog_session = session
            engine._catalog_owner = owner
            session.home = session.resolve_home_component(address=address)
            fg = session.foreground_state_for_home(session.home, address=address)
            if fg.get("kind") != "game" or str(fg.get("component")).split("/", 1)[0] != PKG:
                raise NeedsReview("指定姓名设备前台与原游戏包不符")
            # Keep monitor frames separate from the selection journal and original frames.
            engine._start_loading(job["id"], nav=session, address=address,
                                  frame=request_file.parent / "engine" / (job["id"] + ".png"))
        engine._check_loading()
        engine._wait_loading_ready()
        engine._check_loading()
        if not owns():
            raise NeedsReview("指定姓名等待后原父许可已撤销")

    def shot(path):
        if not owns() or session is None:
            raise NeedsReview("指定姓名截图缺少父许可")
        return session.shot(path)

    def tap_checked(*args, **kwargs):
        if not owns() or session is None:
            raise NeedsReview("指定姓名点击缺少父许可")
        return session.tap_checked(*args, **kwargs)

    ocr_lock = threading.Lock()
    local = None

    def read_ocr(method, *args, **kwargs):
        nonlocal local
        with ocr_lock:
            if local is None:
                from legend_saved_ocr import SavedCatalogOCR
                local = SavedCatalogOCR(root / "MaaUma/assets/resource")
            return getattr(local, method)(*args, **kwargs)

    saved_ocr = SimpleNamespace(
        ocr_saved_frame=lambda *args, **kwargs: read_ocr("ocr_saved_frame", *args, **kwargs),
        recognize_image=lambda *args, **kwargs: read_ocr("recognize_image", *args, **kwargs))
    parent = LegendNameParent(request_file, digest, owns, wait_ready, read_source,
                             SimpleNamespace(shot=shot, tap_checked=tap_checked),
                             check_saved_source=check_source)
    receipt = dict(request_file=str(request_file), request_sha256=digest, status="needs_review",
                   selected=False, submitted=False, can_submit=False)
    try:
        result = run_name_request(request_file, digest, name_parent=parent, reader=lambda: saved_ocr)
        rc = name_request_rc(result)
        receipt.update(status=result["status"], reason=result.get("reason"))
        if result["status"] == "selected":
            selected = result["selection"]
            receipt.update(selected=True, detail_file=selected["selected_frame"],
                           detail_sha256=selected["selected_sha256"])
        return rc, receipt
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        return 2, dict(receipt, reason=str(exc))
