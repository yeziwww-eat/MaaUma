"""L10 指定姓名登记凭据：只读状态投影的最小证据核查。

登记路径在完成原目录、原帧、OCR、原局与本机账本核验后，用同一次原子
配置写把这枚凭据与原绑定一起落盘。凭据只包含登记当时已经确认的简洁身份，
不含 OCR 结果、设备地址或任何执行许可。

状态读取时只重核：当前游戏日、原请求字节与摘要、当前设置姓名、Scheduler
原绑定、登记时已确认的原局证据和正式只读账本投影。它不重跑 OCR、不打开
写事务、不初始化账本，也不授权派发——派发准入仍由原 Engine 完整核验。
"""
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

try:
    from .daily_race_plan import NeedsReview
    from .feature_state import read_feature_state
    from .legend_name_run import REQUEST_FIELDS, _pending
    from .legend_store import _object
except ImportError:
    from daily_race_plan import NeedsReview
    from feature_state import read_feature_state
    from legend_name_run import REQUEST_FIELDS, _pending
    from legend_store import _object

SCHEMA = "legend_name_credential/1"
DIGEST = re.compile(r"[0-9a-f]{64}")
IDENTITY = re.compile(r"[0-9a-f]{32}")
REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
NAME_MAX = 100
REQUEST_MAX = 65536
PENDING_FILES = ("race.json", "chain.json")
FIELDS = frozenset({
    "schema", "name", "request_id", "game_day", "request_root", "request_file",
    "request_sha256", "catalog_directory", "catalog_request_sha256", "capture_sha256",
    "source_identity", "store_path", "store_identity", "pending_evidence",
    "credential_sha256",
})


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _text(value, limit):
    if (type(value) is not str or not value or value != value.strip() or len(value) > limit
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)):
        raise NeedsReview("登记凭据文本字段非法")
    return value


def _path(value):
    if type(value) is not str or not Path(value).is_absolute():
        raise NeedsReview("登记凭据路径非法")
    return Path(value)


def _day(value):
    if type(value) is not str or DAY.fullmatch(value) is None:
        raise NeedsReview("登记凭据游戏日非法")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise NeedsReview("登记凭据游戏日非法") from exc
    return value


def _digest_field(value):
    if type(value) is not str or DIGEST.fullmatch(value) is None:
        raise NeedsReview("登记凭据摘要非法")
    return value


def _pending_evidence(value):
    if type(value) is not dict or not value or len(value) > 8:
        raise NeedsReview("登记凭据原局证据非法")
    for path, digest in value.items():
        if (type(path) is not str or not Path(path).is_absolute()
                or Path(path).name not in PENDING_FILES):
            raise NeedsReview("登记凭据原局证据路径非法")
        _digest_field(digest)
    return dict(value)


def read(value):
    """只校验已落盘凭据的结构与自摘要，不访问文件系统。"""
    if type(value) is not dict or set(value) != FIELDS:
        raise NeedsReview("登记凭据缺失或字段变化")
    if value["schema"] != SCHEMA:
        raise NeedsReview("登记凭据版本不符")
    name = _text(value["name"], NAME_MAX)
    if "/" in name or chr(92) in name:
        raise NeedsReview("登记凭据姓名非法")
    if (type(value["request_id"]) is not str
            or REQUEST_ID.fullmatch(value["request_id"]) is None
            or DIGEST.fullmatch(value["request_id"]) is not None):
        raise NeedsReview("登记凭据请求编号非法")
    day = _day(value["game_day"])
    root, request_file = _path(value["request_root"]), _path(value["request_file"])
    if request_file != root / day / "request.json":
        raise NeedsReview("登记凭据请求路径与游戏日不符")
    _digest_field(value["request_sha256"])
    _path(value["catalog_directory"])
    _digest_field(value["catalog_request_sha256"])
    _digest_field(value["capture_sha256"])
    _digest_field(value["source_identity"])
    store = _path(value["store_path"])
    if store.name != "legend.sqlite3" or type(value["store_identity"]) is not str \
            or IDENTITY.fullmatch(value["store_identity"]) is None:
        raise NeedsReview("登记凭据账本身份非法")
    pending = _pending_evidence(value["pending_evidence"])
    seal = {key: value[key] for key in FIELDS - {"credential_sha256"}}
    if (type(value["credential_sha256"]) is not str
            or value["credential_sha256"] != _digest(_canonical(seal))):
        raise NeedsReview("登记凭据自摘要不符")
    return dict(value, pending_evidence=pending)


def make(request, binding, pending):
    """在登记已经完成全部原图/账本核验后封存凭据。

    ``request`` 是准备阶段生成的正式原请求，``binding`` 是 Scheduler 将要
    落盘的精确原绑定，``pending`` 是登记复核过的原局证据摘要。
    """
    from legend_name_engine import name_binding

    binding = name_binding(binding)
    if binding["status"] != "pending":
        raise NeedsReview("登记凭据只能绑定待派发原请求")
    if type(request) is not dict or set(request) != REQUEST_FIELDS:
        raise NeedsReview("正式姓名请求结构变化")
    if request["schema"] != "legend_name_request/1" or request["mode"] != "name":
        raise NeedsReview("正式姓名请求模式不符")
    directory = _path(request["directory"])
    if directory.name != request["game_day"]:
        raise NeedsReview("原请求目录与游戏日不符")
    if binding["request_file"] != str(directory / "request.json"):
        raise NeedsReview("原绑定不是该日正式原请求")
    evidence = _pending_evidence(pending)
    value = {
        "schema": SCHEMA, "name": request["name"], "request_id": request["request_id"],
        "game_day": request["game_day"], "request_root": str(directory.parent),
        "request_file": binding["request_file"], "request_sha256": binding["request_sha256"],
        "catalog_directory": request["catalog_directory"],
        "catalog_request_sha256": request["catalog_request_sha256"],
        "capture_sha256": request["capture_sha256"],
        "source_identity": request["source_identity"],
        "store_path": request["store_path"], "store_identity": request["store_identity"],
        "pending_evidence": evidence,
    }
    value["credential_sha256"] = _digest(_canonical(value))
    return read(value)


def _ledger(credential):
    store = _path(credential["store_path"])
    marker = store.with_name(store.name + ".initialized")
    before = marker.read_bytes()
    if len(before) != 33 or before[32:] != b"\n":
        raise NeedsReview("传奇账本身份标记非法")
    identity = before[:32].decode("ascii")
    if IDENTITY.fullmatch(identity) is None or identity != credential["store_identity"]:
        raise NeedsReview("传奇账本身份与登记凭据不符")
    state = read_feature_state(store.parent, "daily_legend")
    if marker.read_bytes() != before:
        raise NeedsReview("读取期间传奇账本身份变化")
    if state.get("status") != "observed" or state.get("unresolved") not in (0, None):
        raise NeedsReview("传奇账本缺失、锁定、损坏或存在未决原局")


def verify(value, *, today, name, binding):
    """按当前游戏日、设置姓名与 Scheduler 绑定复核登记凭据。"""
    credential = read(value)
    if credential["name"] != name:
        raise NeedsReview("登记姓名与当前设置不符")
    if credential["game_day"] != today:
        raise NeedsReview("登记游戏日与当前游戏日不符")
    if (credential["request_file"] != binding["request_file"]
            or credential["request_sha256"] != binding["request_sha256"]):
        raise NeedsReview("Scheduler 原绑定与登记凭据不符")
    path = _path(credential["request_file"])
    if not path.is_file() or path.resolve(strict=True) != path:
        raise NeedsReview("登记原请求文件缺失或别名")
    raw = path.read_bytes()
    if len(raw) > REQUEST_MAX or _digest(raw) != credential["request_sha256"]:
        raise NeedsReview("登记原请求摘要不符")
    request = json.loads(raw, object_pairs_hook=_object)
    expected = {
        "schema": "legend_name_request/1", "mode": "name",
        "request_id": credential["request_id"], "name": credential["name"],
        "directory": str(path.parent), "game_day": credential["game_day"],
        "catalog_directory": credential["catalog_directory"],
        "catalog_request_sha256": credential["catalog_request_sha256"],
        "capture_sha256": credential["capture_sha256"],
        "source_identity": credential["source_identity"],
        "store_path": credential["store_path"],
        "store_identity": credential["store_identity"],
    }
    if (type(request) is not dict or set(request) != REQUEST_FIELDS
            or any(request.get(key) != want for key, want in expected.items())):
        raise NeedsReview("登记原请求内容与凭据不符")
    directories = tuple(sorted({str(Path(item).parent)
                                for item in credential["pending_evidence"]}))
    if _pending(directories) != credential["pending_evidence"]:
        raise NeedsReview("原局证据已变化或未决")
    _ledger(credential)
    return credential
