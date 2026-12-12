"""稳定意图根：锚只由原账本本身决定，根名只由那份持久原准备请求决定。

为什么不用「调用方给的锚」（上一份隔离增量的做法）：
`VerifiedIntentRoot(anchor, request, ...)` 把锚交给调用方，于是「同一请求在另一个显式锚
下再预览一次」在代码上仍然成立——上一份报告 §9 把这条列为合入前必须补的对照。本模块
把锚钉在**原账本所在目录**上：

    锚   = realpath(账本文件所在目录)         （不是会话目录、不是浏览器路径、不是设备地址）
    根   = 锚 / ("clover-ledger-" + sha256(canonical(原准备请求))[:32])

于是两条正式预览入口（派发 + 后继观察）只要读同一份账本，就必然算出同一个根；调用方
改不了它，也就不存在「换锚重开一份原意图」。归属不靠路径猜：根里的 `intent-root.json`
逐字钉住 canonical 请求、请求摘要、账本标识、账本文件名与锚摘要，任何一处不同都拒绝。

全程只创建/读取一个目录与一个 JSON：不连设备、不发输入、不付款、不写调度/设置。
"""
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
from uuid import uuid4

SCHEMA = "clover-ledger-intent-root/1"
PREFIX = "clover-ledger-"
MANIFEST = "intent-root.json"
FIELD_SESSION = "field-session.json"
PREVIEW_INTENT = "preview-intent.json"
FIELDS = ("ledger_id", "operation_id", "history_sha256", "month", "shop", "product", "quantity")
SCHEMES = ("://", "file:", "http:", "https:", "\\\\?\\", "\\\\?/", "adb:")


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def request_record(request):
    """原准备请求的 canonical 记录；只取身份+目标字段，键集合固定。"""
    try:
        from shop_prepare import ShopPrepareRequest
    except ImportError:                                   # pragma: no cover - 随包树
        from .shop_prepare import ShopPrepareRequest

    require(type(request) is ShopPrepareRequest, "缺已保存的原商店准备请求")
    request.validate()
    return {field: getattr(request, field) for field in FIELDS}


def request_sha256(request):
    return sha256(canonical(request_record(request)).encode("utf8")).hexdigest()


def root_name(request):
    return PREFIX + request_sha256(request)[:32]


@dataclass(frozen=True)
class LedgerAnchor:
    path: Path
    identity: str
    token: str
    ledger_name: str


def _no_scheme(raw, detail):
    require(not any(scheme in raw.casefold() for scheme in SCHEMES), detail)


def anchor_of(ledger, *, session_directory=None):
    """稳定锚：原账本所在目录；账本身份取自账本自己的标记文件。"""
    require(ledger is not None and callable(getattr(ledger, "_identity", None))
            and getattr(ledger, "path", None) is not None, "缺原商店账本")
    identity = ledger._identity()
    raw = os.fspath(ledger.path)
    require(type(raw) is str and raw.strip() == raw and raw, "原账本路径须为明确路径")
    _no_scheme(raw, "原账本路径不接受 URL/浏览器路径或设备地址")
    path = Path(raw)
    require(path.is_absolute(), "原账本路径必须是绝对路径")
    require(path.is_file() and not path.is_symlink(), "原账本文件缺失或是链接")
    anchor = path.parent
    require(anchor.is_dir() and not anchor.is_symlink() and not anchor.is_junction(),
            "原账本目录不能是链接")
    resolved = anchor.resolve(strict=True)
    require(resolved == anchor, "原账本目录含链接或未规范化")
    if session_directory is not None:
        session = Path(os.fspath(session_directory)).resolve()
        require(resolved != session and not resolved.is_relative_to(session),
                "意图锚不能落在本次父会话目录里")
    token = sha256(os.path.normcase(str(resolved)).encode("utf8")).hexdigest()
    return LedgerAnchor(resolved, identity, token, path.name)


def match_anchor(value, anchor):
    """显式锚只作交叉核对：必须正是原账本目录，否则拒绝。"""
    require(type(value) is str or isinstance(value, Path), "显式意图锚须为目录路径")
    raw = os.fspath(value)
    require(type(raw) is str and raw.strip() == raw and raw, "显式意图锚须为目录路径")
    _no_scheme(raw, "显式意图锚不接受 URL/浏览器路径或设备地址")
    path = Path(raw)
    require(path.is_absolute(), "显式意图锚必须是绝对路径")
    require(path.exists() and path.is_dir() and not path.is_symlink() and not path.is_junction(),
            "显式意图锚目录不存在或是链接")
    resolved = path.resolve(strict=True)
    require(resolved == path, "显式意图锚路径含链接或未规范化")
    require(os.path.normcase(str(resolved)) == os.path.normcase(str(anchor.path)),
            "显式意图锚与原账本不符")
    return anchor


class VerifiedLedgerRoot:
    """由「原账本 + 那份持久原准备请求」算出的根：稳定、可核、跨会话同名。"""

    def __init__(self, ledger, request, *, session_directory=None):
        self.request = request
        self.record = request_record(request)
        self.key = request_sha256(request)
        self.name = root_name(request)
        self.anchor = anchor_of(ledger, session_directory=session_directory)
        self.path = self.anchor.path / self.name
        self.manifest_path = self.path / MANIFEST
        self.field_session_path = self.path / FIELD_SESSION
        self.preview_intent_path = self.path / PREVIEW_INTENT

    # -- 状态档 --
    def _manifest(self):
        return dict(schema=SCHEMA, root=self.name, request=self.record,
                    request_sha256=self.key, ledger_id=self.request.ledger_id,
                    operation_id=self.request.operation_id,
                    anchor=os.path.normcase(str(self.anchor.path)),
                    anchor_sha256=self.anchor.token, ledger=self.anchor.ledger_name)

    def _expected_bytes(self):
        return (canonical(self._manifest()) + "\n").encode("utf8")

    def _real(self):
        declared = os.path.abspath(self.path)
        return Path(declared) == Path(os.path.realpath(declared))

    def verify(self):
        """不动盘：锚、根、状态档、账本身份四处都必须与那一刻的账本对上。"""
        require(self.anchor.path.is_dir() and not self.anchor.path.is_symlink(), "意图锚已失效")
        require(self.path.is_dir(), "意图根尚未建立")
        require(not self.path.is_symlink() and not self.path.is_junction(), "意图根不能是链接")
        require(self._real(), "意图根路径含链接")
        require(self.manifest_path.is_file() and not self.manifest_path.is_symlink(),
                "意图根状态档缺失")
        raw = self.manifest_path.read_bytes()
        require(raw == self._expected_bytes(), "意图根归属的原准备请求或原账本不符")
        require(self.path.name == root_name(self.request), "意图根名与原准备请求不符")
        return dict(schema=SCHEMA, root=str(self.path), name=self.name,
                    request=self.record, request_sha256=self.key,
                    ledger_id=self.request.ledger_id, operation_id=self.request.operation_id,
                    anchor=str(self.anchor.path), anchor_sha256=self.anchor.token,
                    ledger=str(self.anchor.ledger_name),
                    manifest_sha256=sha256(raw).hexdigest(),
                    field_session=str(self.field_session_path),
                    preview_intent=str(self.preview_intent_path))

    def materialize(self):
        """首次用独占写建立状态档；已存在则按同一判据核回原样（幂等）。"""
        require(self.path.parent == self.anchor.path, "意图根必须直接落在原账本目录下")
        require(self._real(), "意图根路径含链接")
        if self.path.exists():
            require(self.path.is_dir() and not self.path.is_symlink(), "意图根不是独立目录")
            return dict(self.verify(), created=False)
        self.path.mkdir(parents=False, exist_ok=False)
        temporary = self.path / (MANIFEST + "." + uuid4().hex)
        try:
            with temporary.open("xb") as stream:
                stream.write(self._expected_bytes())
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temporary, self.manifest_path)
        finally:
            temporary.unlink(missing_ok=True)
        return dict(self.verify(), created=True)


def open_root(ledger, request, *, session_directory=None):
    """一步到位：原账本 + 持久请求 → 已建立并核过的根。"""
    root = VerifiedLedgerRoot(ledger, request, session_directory=session_directory)
    return root, root.materialize()


def read_intent(root):
    """读一次根上的原预览意图，返回 (原始字节, 解析结果)；不在本模块判语义。"""
    path = Path(root.preview_intent_path)
    require(path.is_file() and not path.is_symlink(), "缺同现场、设备和游戏日的原预览意图")
    raw = path.read_bytes()
    return raw, json.loads(raw)
