"""正式姓名请求：默认观察；显式选择只到原目标详情，不报名或接管未决。"""
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Callable

from daily_race_plan import NeedsReview, game_day
from daily_race_settings import normalize_daily_settings
from feature_runtime import is_unverified_feature
from legend_catalog_research import _permit_environment, _source, _claim
from legend_evidence_boundary import EvidenceBoundary, scope as evidence_scope
from legend_named_catalog import read_named_catalog

REQUEST_FIELDS = {"schema", "request_id", "mode", "name", "directory",
                  "catalog_directory", "catalog_request_sha256", "capture_sha256",
                  "source_identity", "game_day", "store_path", "store_identity"}


@dataclass(frozen=True)
class LegendNameParent:
    """同进程父任务持有的原请求与受限导航。许可由父任务实时复核。"""

    request_file: Path
    request_sha256: str
    owns_request: Callable[[], bool]
    wait_ready: Callable[[], None]
    read_current_source: Callable[[], dict]
    navigation: object
    check_saved_source: Callable[[dict], None] | None = None

    def matches(self, path, digest):
        return (self.request_file == path and self.request_sha256 == digest
                and all(callable(callback) for callback in
                        (self.owns_request, self.wait_ready, self.read_current_source,
                         getattr(self.navigation, "shot", None))))


def _load(path):
    raw = Path(path).read_bytes()
    return raw, json.loads(raw)


def _digest(raw):
    return sha256(raw).hexdigest()


def _pending(pending_directories):
    """旧研究局尚未迁入SQLite；不能用空生产账本掩盖其watch/place未决。"""
    evidence = {}
    for directory in pending_directories:
        root = Path(directory).resolve()
        for filename in ("race.json", "chain.json"):
            path = root / filename
            raw, state = _load(path)
            evidence[str(path)] = _digest(raw)
            if filename == "race.json":
                if (state.get("status") != "completed"
                        or type(state.get("tickets_after")) is not int
                        or state["tickets_after"] != 0):
                    raise NeedsReview("原传奇赛事未决；新姓名请求不能挤掉原局")
            elif state.get("status") != "completed":
                raise NeedsReview("原传奇点击链未决；不重发submit/watch")
    return evidence


def run_named_legend(request_file, *, expected_sha256, store, pending_directories,
                     guard, wait_ready, read_settings, read_current_source,
                     ocr_saved_frame, recognize_image=None, clock=None,
                     select=False, nav=None, monotonic=None, parent=None):
    """生产门禁适用于脚本与同进程父任务两条入口。"""
    if is_unverified_feature("daily_legend"):
        raise NeedsReview("每日传奇尚未完成自动实机验收，执行门禁未开放")
    clock = clock or (lambda: datetime.now(timezone.utc))
    path = Path(request_file).resolve(strict=True)
    if parent is not None:
        if (type(parent) is not LegendNameParent or select is not True or nav is not None
                or not parent.matches(path, expected_sha256)):
            raise NeedsReview("同进程父Engine原姓名请求或导航绑定不符")
        nav = parent.navigation
        if not callable(getattr(nav, "tap_checked", None)):
            raise NeedsReview("同进程父Engine导航缺少最终复核输入能力")
        wait_ready = parent.wait_ready
        read_current_source = parent.read_current_source
        env = None
    else:
        env = _permit_environment()
    if type(select) is not bool or (select and nav is None):
        raise NeedsReview("姓名选择须由父任务显式传入导航接口")
    raw, request = _load(path)
    if (type(expected_sha256) is not str or len(expected_sha256) != 64
            or _digest(raw) != expected_sha256
            or type(request) is not dict or set(request) != REQUEST_FIELDS
            or request["schema"] != "legend_name_request/1" or request["mode"] != "name"):
        raise NeedsReview("指定姓名原请求结构或父任务摘要不符")
    name = request["name"]
    if (type(name) is not str or not name or name != name.strip() or len(name) > 100
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in name)
            or type(request["request_id"]) is not str or not request["request_id"].strip()):
        raise NeedsReview("指定姓名与请求身份必须明确，不替换名字")
    pending = _pending(pending_directories)
    root = path.parent
    catalog = Path(request["catalog_directory"]).resolve(strict=True)
    if (path.name != "request.json" or request["directory"] != str(root)
            or root == catalog or root.is_relative_to(catalog) or catalog.is_relative_to(root)
            or request["store_path"] != str(store.path.resolve())
            or request["store_identity"] != store._identity()):
        raise NeedsReview("指定姓名目录或原账本身份不符")
    catalog_path, capture_path = catalog / "request.json", catalog / "capture/capture.json"
    catalog_raw, original = _load(catalog_path)
    capture_raw, capture = _load(capture_path)
    if (original.get("schema") != "legend_catalog_research/1"
            or original.get("directory") != str(catalog)
            or original.get("request_id") != request["request_id"]
            or original.get("source_identity") != request["source_identity"]
            or original.get("game_day") != request["game_day"]
            or _digest(catalog_raw) != request["catalog_request_sha256"]
            or _digest(capture_raw) != request["capture_sha256"]
            or capture.get("schema") != "legend_catalog_capture/1"
            or capture.get("request_id") != request["request_id"]
            or capture.get("source_identity") != request["source_identity"]
            or capture.get("directory") != str(catalog / "capture")
            or capture.get("game_day") != request["game_day"]
            or capture.get("max_steps") != original.get("max_steps")):
        raise NeedsReview("指定姓名请求未绑定原目录、来源、游戏日及摘要")
    source_claim = original.get("source")
    if parent is not None:
        from device import PKG
        if (type(source_claim) is not dict or source_claim.get("package") != PKG
                or type(source_claim.get("address")) is not str
                or not source_claim["address"].strip()):
            raise NeedsReview("原目录缺少明确的设备地址或目标游戏包")
        address = source_claim["address"]
    else:
        address = env["MAAUMA_LOADING_ADDRESS"]
    source = _source(source_claim, address)
    local_first = parent is not None and parent.check_saved_source is not None
    if _digest(json.dumps(source, sort_keys=True, ensure_ascii=False).encode()) != request["source_identity"]:
        raise NeedsReview("原目录来源摘要不符")
    # 未决检查必须先于OCR与交接落盘；新请求永远不修改原账本、游标或原点击日志。
    snapshot = store.snapshot()
    latest = snapshot.latest
    if latest is not None and latest.run.phase not in ("completed", "cancelled"):
        raise NeedsReview("原传奇账本未决；仅允许原局恢复")
    if latest is not None and latest.run.day >= request["game_day"]:
        raise NeedsReview("原传奇账本日期未早于新请求；不创建新的姓名任务")
    metadata = {str(path): expected_sha256,
                str(catalog_path): request["catalog_request_sha256"],
                str(capture_path): request["capture_sha256"], **pending}
    evidence = dict(metadata)
    for page in capture.get("pages", []) + capture.get("bottom", []):
        frame = Path(page["frame"]).resolve(strict=True)
        if not frame.is_relative_to(catalog / "capture") or str(frame) in evidence:
            raise NeedsReview("指定姓名原帧越界或重复")
        evidence[str(frame)] = page["sha256"]
    # 原请求、原采集日志等可改写凭据每次都重读；采集帧只在当前提交边界内核对一次。
    boundary = EvidenceBoundary(always=metadata)
    binding = dict(request_file=str(path), request_sha256=expected_sha256,
                   request_id=request["request_id"], mode="name", name=name,
                   source_identity=request["source_identity"], game_day=request["game_day"],
                   store_identity=request["store_identity"])
    output = root / "handoff.json"
    if not output.exists() and ((root / "selection-binding.json").exists() or (root / "selection").exists()):
        raise NeedsReview("姓名已有选择但原交接丢失，不重建")

    def permit():
        if is_unverified_feature("daily_legend") or guard() is not True:
            raise NeedsReview("指定姓名执行门禁关闭或调用方许可拒绝")
        allowed = parent.owns_request() is True if parent is not None else _permit_environment() == env
        if not allowed:
            raise NeedsReview("指定姓名父Engine许可拒绝或变化")

    def check_local(*, full):
        permit()
        settings = normalize_daily_settings(
            {"daily_legend": read_settings().get("daily_legend", {})})["daily_legend"]
        if (settings["enabled"] is not True or settings["mode"] != "name"
                or settings["name"] != name or settings["character_mode"] != "sequence"
                or game_day(clock()) != request["game_day"]):
            raise NeedsReview("指定姓名原设置或游戏日变化")
        if (store.snapshot() != snapshot or store._identity() != request["store_identity"]
                or _pending(pending_directories) != pending
                or not boundary.verify(evidence if full else metadata)):
            raise NeedsReview("指定姓名原请求、账本、来源凭据或父许可变化")
        if local_first:
            parent.check_saved_source(source)
        permit()

    def ready(*, full=False, wait=True):
        # 父加载许可可能触发首次设备查询。等之前先独立核原身份、设置与未决。
        # 同一提交边界内嵌套的守卫共享这一次原字节核对；加载许可每次照旧等待并复核。
        with evidence_scope(boundary):
            check_local(full=full)
            if wait:
                wait_ready()
                check_local(full=False)
            if _source(read_current_source(), address) != source:
                raise NeedsReview("指定姓名实时来源变化")
            check_local(full=full)
        return True

    def frame_unchanged(frame):
        try:
            frame = str(Path(frame).resolve(strict=True))
            if frame not in evidence or _digest(Path(frame).read_bytes()) != evidence[frame]:
                raise NeedsReview("指定姓名OCR原帧变化")
        except OSError as exc:
            raise NeedsReview("指定姓名OCR原帧缺失或不可读") from exc

    def check_observation(*, full=False):
        if local_first:
            check_local(full=full)
        else:
            ready(full=full)

    def read(frame, *args, **kwargs):
        check_observation()
        frame_unchanged(frame)
        value = ocr_saved_frame(frame, *args, **kwargs)
        frame_unchanged(frame)
        check_observation()
        return value

    class ObservationInterrupted(RuntimeError):
        pass

    def recognize(*args, **kwargs):
        # 姓名校正器把ValueError保守视为未知；父许可失败不能被吞成普通未知姓名。
        try:
            check_observation()
            value = recognize_image(*args, **kwargs)
            check_observation()
            return value
        except NeedsReview as exc:
            raise ObservationInterrupted(str(exc)) from exc

    check_observation(full=True)
    saved_raw = output.read_bytes() if output.exists() else None
    # 重启重新计算保存帧观察，而非信任一份可被改成ready/not_found的输出摘要。
    try:
        observation = read_named_catalog(
            capture_path, request_id=request["request_id"], source_identity=request["source_identity"],
            name=name, ocr_saved_frame=read,
            recognize_image=recognize if recognize_image is not None else None)
    except ObservationInterrupted as exc:
        raise NeedsReview(str(exc)) from exc
    except OSError as exc:
        raise NeedsReview("指定姓名原帧读取失败，不能返回缓存观察") from exc
    result = dict(schema="legend_name_handoff/1", binding=binding,
                  status=observation["status"], reason=observation["reason"],
                  observation=observation, evidence=evidence,
                  selected=False, submitted=False, can_select=False, can_submit=False,
                  runnable=False, next_step="current_target_recheck"
                  if observation["status"] == "ready" else None)
    # 原图几何证据含元组，JSON落盘统一成列表，重启比较须用同一种表示。
    result = json.loads(json.dumps(result, ensure_ascii=False))
    check_observation(full=True)
    if saved_raw is not None:
        if output.read_bytes() != saved_raw or json.loads(saved_raw) != result:
            raise NeedsReview("已有指定姓名交接与原观察不符，不覆盖")
    else:
        _claim(output, result)
    check_observation(full=True)
    if not select:
        return result
    if result["status"] != "ready":
        if (root / "selection-binding.json").exists() or (root / "selection").exists():
            raise NeedsReview("姓名原选择存在但目标不再ready，不重建或换卡")
        return result
    if local_first:
        ready(full=True)
    from legend_name_select import select_named_legend
    try:
        selected = select_named_legend(nav, output, expected_handoff=result,
            guard=lambda: ready(full=True), wait_ready=wait_ready,
            final_guard=lambda: ready(full=True, wait=False),
            ocr_saved_frame=ocr_saved_frame, recognize_image=recognize_image,
            clock=clock, monotonic=monotonic, boundary=boundary)
    except NeedsReview:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise NeedsReview("姓名选择原日志、帧或详情不可核实，不重建不重发") from exc
    ready(full=True)
    return dict(schema="legend_name_selected/1", status="selected", binding=binding,
                selection=selected, selected=True, submitted=False,
                can_select=False, can_submit=False, runnable=False)
