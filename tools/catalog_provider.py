"""L10 隔离候选。父采集方交付可信索引；HTTP 和 Engine 无自动接线。"""
import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from types import MappingProxyType

from daily_race_plan import NeedsReview, game_day
from daily_race_settings import normalize_daily_settings
from device import PKG
from legend_catalog_research import _source
from legend_catalog_scroll import GESTURE, SCHEMA, verify_legend_scroll_pair
from legend_name_engine import name_binding
from legend_name_state import make as make_binding_credential
from legend_name_run import REQUEST_FIELDS, _pending
from legend_named_catalog import read_named_catalog
from legend_store import LegendStore, _object

DIGEST = re.compile(r"[0-9a-f]{64}")
REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# 目录标识复用原采集请求的 request_id：网页只拿到正式模块已产生的身份，
# 拿不到目录路径、文件或摘要。
CATALOG_ID = REQUEST_ID


@dataclass(frozen=True)
class CatalogEntry:
    directory: Path
    request_id: str
    game_day: str
    source_identity: str
    catalog_request_sha256: str
    capture_sha256: str
    dispatch_sha256: tuple[str, ...]


@dataclass(frozen=True)
class PreparedRequest:
    path: Path
    request: dict
    evidence: dict
    pending: dict
    snapshot: object


def _digest(raw):
    return sha256(raw).hexdigest()


def _check(ok, reason):
    if not ok:
        raise NeedsReview(reason)


def _file(path, digest, evidence):
    path = Path(path)
    _check(path.is_absolute() and path.resolve(strict=True) == path and path.is_file()
           and path not in evidence, "原证据路径越界、别名或重复")
    raw = path.read_bytes()
    _check(type(digest) is str and DIGEST.fullmatch(digest) and _digest(raw) == digest,
           "原证据摘要不符")
    evidence[path] = digest
    return raw


def _json(path, digest, evidence):
    data = json.loads(_file(path, digest, evidence), object_pairs_hook=_object)
    _check(type(data) is dict, "原证据结构非法")
    return data


def _browser_fields(payload):
    if type(payload) is not dict or set(payload) != {"name", "catalog_id"}:
        raise ValueError("登记仅接受 name 与 catalog_id")
    catalog_id = payload["catalog_id"]
    if (type(catalog_id) is not str or CATALOG_ID.fullmatch(catalog_id) is None
            or DIGEST.fullmatch(catalog_id) is not None):
        raise ValueError("目录标识格式非法")
    value = payload["name"]
    name = normalize_daily_settings({"daily_legend": {"name": value}})["daily_legend"]["name"]
    if not name or "/" in name or chr(92) in name:
        raise ValueError("姓名格式非法")
    return name, catalog_id


def _saved_name(scheduler, name):
    fields = scheduler.settings["daily_legend"]
    _check(fields["mode"] == "name" and fields["name"] == name, "姓名与已保存设置不符")


def _ledger(snapshot, day):
    latest = snapshot.latest
    _check(latest is None or (latest.run.phase in ("completed", "cancelled") and latest.run.day < day),
           "传奇账本未决或原局日期未早于请求")


class CatalogProvider:
    """entries 由可信父采集方交付。source 回调只读服务端已确认的设备绑定。"""

    def __init__(self, entries, *, source, request_root, store, pending_directories,
                 ocr_saved_frame, recognize_image, clock=None, rows=()):
        self.entries = MappingProxyType(dict(entries))
        # 每个已核原目录的公开投影（覆盖全部游戏日，只含标识与观察标签）。
        # 服务端同进程跨过 05:00 后按 ``clock`` 重新投影，而不是继续发布启动日。
        self.rows = tuple(dict(row) for row in rows)
        self.registration_lock = Lock()
        self.source = source
        self.request_root = Path(request_root).resolve()
        self.store = store
        self.pending_directories = tuple(pending_directories)
        self.ocr_saved_frame = ocr_saved_frame
        self.recognize_image = recognize_image
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _context(self, entry):
        _check(entry.game_day == game_day(self.clock()), "原目录与当前游戏日不符")
        source = self.source()
        _check(type(source) is dict and type(source.get("address")) is str
               and bool(source["address"].strip()) and source.get("package") == PKG,
               "缺少已核设备地址或游戏包")
        source = _source(source, source["address"])
        identity = _digest(json.dumps(source, sort_keys=True, ensure_ascii=False).encode())
        _check(identity == entry.source_identity, "原目录与服务端设备来源不符")
        _check(bool(self.pending_directories), "缺少原局未决检查入口")
        return source, _pending(self.pending_directories)

    def _catalog(self, entry, source, evidence):
        catalog = entry.directory
        _check(type(entry.request_id) is str and REQUEST_ID.fullmatch(entry.request_id)
               and not DIGEST.fullmatch(entry.request_id)
               and catalog.is_absolute() and catalog.resolve(strict=True) == catalog
               and not catalog.is_relative_to(self.request_root)
               and not self.request_root.is_relative_to(catalog), "原目录或请求归属非法")
        request = _json(catalog / "request.json", entry.catalog_request_sha256, evidence)
        capture_dir = catalog / "capture"
        capture_path = capture_dir / "capture.json"
        capture = _json(capture_path, entry.capture_sha256, evidence)
        common = dict(request_id=entry.request_id, game_day=entry.game_day,
                      source_identity=entry.source_identity)
        _check(all(record.get(key) == value for record in (request, capture)
                   for key, value in common.items())
               and request.get("schema") == "legend_catalog_research/1"
               and request.get("directory") == str(catalog)
               and request.get("source") == source and type(request.get("protected")) is dict
               and bool(request["protected"])
               and capture.get("schema") == "legend_catalog_capture/1"
               and capture.get("directory") == str(capture_dir), "原目录请求及采集绑定不符")
        pages, bottom, steps = (capture.get(key) for key in ("pages", "bottom", "steps"))
        budget = request.get("max_steps")
        _check(capture.get("status") == "captured" and type(budget) is int
               and 1 <= budget <= 40 and capture.get("max_steps") == budget
               and all(type(items) is list for items in (pages, bottom, steps))
               and 1 <= len(steps) <= budget and len(pages) == 1 + 2 * len(steps)
               and len(bottom) == 2 and len(entry.dispatch_sha256) == len(steps),
               "目录首尾、逐步日志或派发凭据不完整")
        for index, page in enumerate(pages):
            parent = capture_dir if index == 0 else capture_dir / f"step-{(index - 1) // 2:03d}"
            _check(Path(page["frame"]).parent == parent, "原目录页与采集步骤位置不符")
            _file(page["frame"], page["sha256"], evidence)
        for page in bottom:
            _check(Path(page["frame"]).parent == capture_dir, "独立底部帧路径不符")
            _file(page["frame"], page["sha256"], evidence)
        for index, step in enumerate(steps):
            self._step(entry, capture_dir, pages, steps, index, step, evidence)
        return capture_path

    @staticmethod
    def _step(entry, capture_dir, pages, steps, index, step, evidence):
        child_dir = capture_dir / f"step-{index:03d}"
        child_path = child_dir / "scroll.json"
        _check(step["journal"] == str(child_path), "滚动日志归属不符")
        child = _json(child_path, step["sha256"], evidence)
        receipt = _json(entry.directory / "dispatch" / f"{index:03d}.json",
                        entry.dispatch_sha256[index], evidence)
        previous, before, after = pages[2 * index:2 * index + 3]
        expected = dict(schema=SCHEMA, status="observed",
                        request_id=f"{entry.request_id}:scroll:{index:03d}",
                        directory=str(child_dir), source_identity=entry.source_identity,
                        game_day=entry.game_day, gesture=GESTURE, before=before, after=after,
                        predecessor={key: previous[key] for key in ("frame", "sha256")})
        _check(all(child.get(key) == value for key, value in expected.items())
               and receipt == dict(request_id=entry.request_id, index=index,
                                   outcome="returned", gesture=GESTURE)
               and "dispatch_error_type" not in child, "原滚动身份或派发回执未核")
        continuity = verify_legend_scroll_pair(previous, before)
        rows = {card["row"] for card in previous["layout"]["cards"]}
        matches = [(item["first_row"], item["second_row"])
                   for item in continuity["link"]["candidates"] if item["worst_mae"] <= 10]
        _check(continuity["movement"] == "stationary" and previous["layout"] == before["layout"]
               and set(matches) == {(row, row) for row in rows}, "逐步起点重叠未核")
        measured = verify_legend_scroll_pair(before, after)
        movement = "stationary" if index == len(steps) - 1 else "forward"
        _check(measured["movement"] == step["movement"] == movement
               and json.loads(json.dumps(measured)) == child.get("proof"), "原滚动后继重叠未核")

    def prepare(self, name, catalog_id):
        entry = self.entries.get(catalog_id)
        _check(entry is not None, "无已核同日原目录")
        source, pending = self._context(entry)
        snapshot = self.store.snapshot()
        _ledger(snapshot, entry.game_day)
        identity = self.store._identity()
        evidence = {}
        capture = self._catalog(entry, source, evidence)
        observed = read_named_catalog(capture, request_id=entry.request_id,
                                      source_identity=entry.source_identity, name=name,
                                      ocr_saved_frame=self.ocr_saved_frame,
                                      recognize_image=self.recognize_image)
        _check(observed["status"] == "ready" and observed["target"]["name"] == name,
               "精确姓名原图观察待核")
        directory = self.request_root / entry.game_day
        path = directory / "request.json"
        request = dict(schema="legend_name_request/1", request_id=entry.request_id, mode="name",
                       name=name, directory=str(directory), catalog_directory=str(entry.directory),
                       catalog_request_sha256=entry.catalog_request_sha256,
                       capture_sha256=entry.capture_sha256, source_identity=entry.source_identity,
                       game_day=entry.game_day, store_path=str(self.store.path.resolve(strict=True)),
                       store_identity=identity)
        _check(set(request) == REQUEST_FIELDS, "正式姓名请求结构变化")
        return PreparedRequest(path, request, evidence, pending, snapshot)

    def lookup(self, request_file, request_sha256):
        """L10 状态候选的可信回调。每次重查索引、原证据和账本。"""
        day = game_day(self.clock())
        path = self.request_root / day / "request.json"
        _check(request_file == str(path), "姓名请求路径不属于本日服务端目录")
        saved = _json(path, request_sha256, {})
        name, _ = _browser_fields({"name": saved["name"], "catalog_id": "0" * 32})
        candidates = [key for key, entry in self.entries.items()
                      if entry.game_day == day and entry.request_id == saved.get("request_id")
                      and str(entry.directory) == saved.get("catalog_directory")
                      and entry.catalog_request_sha256 == saved.get("catalog_request_sha256")
                      and entry.capture_sha256 == saved.get("capture_sha256")
                      and entry.source_identity == saved.get("source_identity")]
        _check(len(candidates) == 1, "原目录索引缺失或冲突")
        catalog_id = candidates[0]
        prepared = self.prepare(name, catalog_id)
        with self.commit_scope(catalog_id, prepared):
            _check(saved == prepared.request and _digest(_request_bytes(prepared)) == request_sha256
                   and path.resolve(strict=True) == path and _digest(path.read_bytes()) == request_sha256,
                   "姓名请求与原清单不符")
        return name, saved["request_id"], day

    @contextmanager
    def commit_scope(self, catalog_id, prepared):
        # 原账本使用既有 SQLite 事务；持锁期间才登记 Scheduler 原绑定。
        with self.store._transaction() as db:
            entry = self.entries[catalog_id]
            _, pending = self._context(entry)
            _check(pending == prepared.pending
                   and self.store._identity() == prepared.request["store_identity"]
                   and LegendStore._read(db) == prepared.snapshot
                   and all(path.resolve(strict=True) == path and _digest(path.read_bytes()) == digest
                           for path, digest in prepared.evidence.items()), "准备后原目录或原账本变化")
            # 这批原证据的真实读取完成之后、交出写入控制之前，用同一个时钟再核游戏日。
            # 若 04:59:59→05:00:00 恰好落在这批复核期间，旧日目录必须转为待核：
            # 不能带着「准备时还合法」的结论去写原请求、原绑定或登记凭据。
            _check(entry.game_day == game_day(self.clock()), "原目录与当前游戏日不符")
            yield


def _request_bytes(prepared):
    return (json.dumps(prepared.request, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def _claim_request(prepared, raw):
    path = prepared.path
    _check(path.resolve() == path, "姓名请求目录别名")
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
        stream.close()
        try:
            os.link(stream.name, path)
        except FileExistsError:
            _check(path.resolve(strict=True) == path and path.read_bytes() == raw,
                   "同日已有不同原姓名请求")


def register(scheduler, provider, payload):
    """供独立登记端点调用。证据错误统一投影为待核。"""
    name, catalog_id = _browser_fields(payload)
    review = dict(name=None, request_id=None, phase="needs_review")
    if provider is None:
        return review
    try:
        with provider.registration_lock:
            return _register_locked(scheduler, provider, name, catalog_id)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        return review


def _register_locked(scheduler, provider, name, catalog_id):
    with scheduler.lock:
        _saved_name(scheduler, name)
    prepared = provider.prepare(name, catalog_id)
    raw = _request_bytes(prepared)
    binding = name_binding(dict(request_file=str(prepared.path),
                                request_sha256=_digest(raw), status="pending"))
    with scheduler.lock:
        _saved_name(scheduler, name)
        task = scheduler.task("daily_legend")
        _check(task is not None and scheduler.current is not task
               and not task.get("inflight"), "原传奇任务在途")
        existing = task.get("legend_name_binding")
        _check("legend_name_binding" not in task or existing == binding, "已有其他原绑定")
        with provider.commit_scope(catalog_id, prepared):
            credential = make_binding_credential(prepared.request, binding, prepared.pending)
            if existing == binding:
                _check(prepared.path.resolve(strict=True) == prepared.path
                       and prepared.path.read_bytes() == raw, "原绑定文件缺失或改变")
            else:
                _claim_request(prepared, raw)
                task["legend_name_binding"] = binding
            if task.get("legend_name_credential") != credential:
                task["legend_name_credential"] = credential
                try:
                    if scheduler._save_config() is not True:
                        raise OSError("原绑定落盘失败")
                except Exception:
                    task.pop("legend_name_credential", None)
                    if existing != binding:
                        task.pop("legend_name_binding", None)
                    raise
    return dict(name=name, request_id=prepared.request["request_id"], phase="pending")
