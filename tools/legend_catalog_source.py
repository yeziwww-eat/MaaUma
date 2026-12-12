"""L10 可信目录来源：正式启动只从服务端自有产物建立只读目录索引。

索引只由服务端能确定的三件事构成：

* 目录来源 ``<webui>/state/legend_catalog`` 下的原目录采集目录（不来自请求）；
* 原请求：该目录的 ``request.json``、``capture/capture.json`` 与独立派发回执；
* 账本身份：``<webui>/state/legend.sqlite3`` 与其 ``.initialized`` 标记（只读，不初始化）。

启动只核结构、归属与摘要字段：不哈希原帧、不跑 OCR、不写盘、不开写事务、不查设备。
这些重核仍由登记路径的 ``CatalogProvider.prepare`` 完成，索引只负责「哪些原目录可被
指向」。索引里的 ``catalog_id`` 就是原采集请求的 ``request_id``（正式模块早已产生的
身份），网页只会收到这个标识，收不到任何目录、文件或摘要。

``target.json``（``legend_catalog_handoff/1``）是父任务落盘的目标交接工件。它给出首个
NEW 的卡位与姓名，但没有任何选择/报名许可（``can_*`` 均为 False 且
``requires_current_frame`` 为 True）。没有它就没有「已完成的父任务交接」，本模块据此
拒绝该目录；有它也只把卡位投影成 ``first_new``，**不**把它当成指定姓名的 offer：
指定姓名的 offer 仍由登记时 ``read_named_catalog`` 对同一采集重算，凭据只在那次完整
核验后封存。因此本模块既不让网页决定来源，也不会把观察结果说成执行许可。
"""
import json
import re
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from catalog_provider import CatalogEntry, CatalogProvider
from daily_race_plan import NeedsReview, game_day
from legend_catalog_scroll import GESTURE, SCHEMA as SCROLL_SCHEMA
from legend_store import LegendStore, _object

SCHEMA = "legend_catalog_index/1"
RESEARCH = "legend_catalog_research/1"
CAPTURE = "legend_catalog_capture/1"
HANDOFF = "legend_catalog_handoff/1"
TARGET = "legend_catalog_target/1"
NO_NEW = "legend_catalog_no_new/1"
DIGEST = re.compile(r"[0-9a-f]{64}")
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")  # 先做形状筛选，再用 datetime 复核
REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
MAX_JSON = 16 << 20          # capture.json 含每页布局，仍远小于 16 MiB
MAX_REQUEST = 1 << 16
MAX_STEPS = 40


def _digest(raw):
    return sha256(raw).hexdigest()


def _canonical(value):
    """与 ``CatalogProvider._context`` 完全相同的设备来源规范化文本。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True).encode()


def _check(ok, reason):
    if not ok:
        raise NeedsReview(reason)


def _text(value, limit):
    if (type(value) is not str or not value or value != value.strip() or len(value) > limit
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)):
        raise NeedsReview("原目录文本字段非法")
    return value


def _digest_field(value):
    if type(value) is not str or DIGEST.fullmatch(value) is None:
        raise NeedsReview("原目录摘要字段非法")
    return value


def _day(value):
    if type(value) is not str or DAY.fullmatch(value) is None:
        raise NeedsReview("原目录游戏日非法")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise NeedsReview("原目录游戏日非法") from exc
    return value


def _read(path, limit):
    """读一个服务端原目录文件：绝对、非别名、有界、无重复键。"""
    path = Path(path)
    _check(path.is_absolute(), "原目录文件不是绝对路径")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise NeedsReview("原目录文件缺失") from exc
    _check(resolved == path and path.is_file(), "原目录文件越界、别名或不是文件")
    raw = path.read_bytes()
    _check(len(raw) <= limit, "原目录文件超过读取上限")
    try:
        value = json.loads(raw, object_pairs_hook=_object)
    except NeedsReview:
        raise
    except ValueError as exc:
        raise NeedsReview("原目录文件不是合法 JSON") from exc
    _check(type(value) is dict, "原目录文件顶层不是对象")
    return raw, value


def _page(value, *, parent, label):
    """一页原采集帧：归属目录、摘要字段、卡框布局，全部只读结构。"""
    _check(type(value) is dict, f"{label}页面不是对象")
    _check(all(key in value for key in ("frame", "sha256", "layout")), f"{label}页面字段缺失")
    frame = Path(value["frame"])
    _check(frame.is_absolute(), f"{label}原帧不是绝对路径")
    try:
        resolved = frame.resolve(strict=True)
    except OSError as exc:
        raise NeedsReview(f"{label}原帧缺失") from exc
    _check(resolved == frame and frame.is_file(), f"{label}原帧越界、别名或不是文件")
    _check(frame.parent == parent, f"{label}原帧与采集步骤位置不符")
    _digest_field(value["sha256"])
    layout = value["layout"]
    _check(type(layout) is dict and type(layout.get("cards")) is list and layout["cards"],
           f"{label}卡框布局非法")
    boxes = []
    for card in layout["cards"]:
        _check(type(card) is dict and type(card.get("box")) is list and len(card["box"]) == 4
               and all(type(v) is int for v in card["box"]), f"{label}卡框非法")
        boxes.append(tuple(card["box"]))
    _check(len(set(boxes)) == len(boxes), f"{label}卡框重复")
    return boxes


def _verify(directory, *, request_root, today):
    """核一个原目录采集目录，返回 (CatalogEntry, 公开投影)。"""
    root = Path(directory).resolve()
    _check(root.is_dir(), "原目录不是目录")
    _check(not root.is_symlink(), "原目录为别名")
    _check(root != request_root and not root.is_relative_to(request_root)
           and not request_root.is_relative_to(root), "原目录与姓名请求目录重叠")

    request_raw, request = _read(root / "request.json", MAX_REQUEST)
    _check(request.get("schema") == RESEARCH, "原目录研究请求版本不符")
    _check(request.get("directory") == str(root), "原目录研究请求归属不符")
    request_id = request.get("request_id")
    _check(type(request_id) is str and REQUEST_ID.fullmatch(request_id) is not None
           and DIGEST.fullmatch(request_id) is None, "原目录请求编号非法")
    day = _day(request.get("game_day"))
    source = request.get("source")
    _check(type(source) is dict and set(source) == {"instance", "package", "address"}
           and type(source.get("instance")) is int and source["instance"] == 1
           and type(source.get("package")) is str and bool(source["package"].strip())
           and type(source.get("address")) is str and bool(source["address"].strip()),
           "原目录设备来源非法")
    identity = _digest(_canonical(source))
    _check(request.get("source_identity") == identity, "原目录设备来源摘要不符")
    budget = request.get("max_steps")
    _check(type(budget) is int and 1 <= budget <= MAX_STEPS, "原目录步数预算非法")
    _check(type(request.get("protected")) is dict and bool(request["protected"]),
           "原目录保护基线缺失")
    _check(request.get("historical_account_verified") is False, "原目录自称历史账号已核")

    capture_dir = root / "capture"
    capture_raw, capture = _read(capture_dir / "capture.json", MAX_JSON)
    common = dict(request_id=request_id, game_day=day, source_identity=identity)
    _check(capture.get("schema") == CAPTURE and capture.get("status") == "captured",
           "原目录采集日志版本或状态不符")
    _check(capture.get("directory") == str(capture_dir), "原目录采集日志归属不符")
    _check(capture.get("max_steps") == budget, "原目录采集步数预算不符")
    _check(all(capture.get(key) == value for key, value in common.items()),
           "原目录采集日志与原请求不符")
    pages, steps, bottom = (capture.get(key) for key in ("pages", "steps", "bottom"))
    _check(all(type(items) is list for items in (pages, steps, bottom)), "原目录采集字段类型非法")
    _check(1 <= len(steps) <= budget and len(pages) == 1 + 2 * len(steps) and len(bottom) == 2,
           "原目录首尾、逐步日志或派发凭据不完整")

    for index, page in enumerate(pages):
        parent = capture_dir if index == 0 else capture_dir / f"step-{(index - 1) // 2:03d}"
        _page(page, parent=parent, label="原目录")
    for page in bottom:
        _page(page, parent=capture_dir, label="原目录底部")

    receipts = []
    dispatch_dir = root / "dispatch"
    _check(dispatch_dir.is_dir(), "原目录派发回执目录缺失")
    expected_receipts = sorted(dispatch_dir.iterdir(), key=lambda p: p.name)
    _check([p.name for p in expected_receipts] == [f"{index:03d}.json" for index in range(len(steps))],
           "原目录派发回执数量或命名不符")

    for index, step in enumerate(steps):
        child_dir = capture_dir / f"step-{index:03d}"
        child_path = child_dir / "scroll.json"
        _check(type(step) is dict and step.get("journal") == str(child_path),
               "原目录滚动日志归属不符")
        _digest_field(step.get("sha256"))
        _check(type(step.get("movement")) is str, "原目录滚动位移缺失")
        child_raw, child = _read(child_path, MAX_JSON)
        _check(_digest(child_raw) == step["sha256"], "原目录滚动日志摘要不符")
        _check(child.get("schema") == SCROLL_SCHEMA and child.get("status") == "observed"
               and child.get("request_id") == f"{request_id}:scroll:{index:03d}"
               and child.get("directory") == str(child_dir)
               and child.get("gesture") == GESTURE
               and child.get("source_identity") == identity
               and child.get("game_day") == day, "原目录滚动日志身份不符")
        _check(child.get("before") == pages[1 + 2 * index]
               and child.get("after") == pages[2 + 2 * index], "原目录滚动页面与采集日志不符")
        _check(child.get("predecessor") == {key: pages[2 * index][key]
                                            for key in ("frame", "sha256")},
               "原目录滚动前序页面不符")
        _check("dispatch_error_type" not in child, "原目录滚动含派发错误")
        receipt_raw, receipt = _read(dispatch_dir / f"{index:03d}.json", MAX_REQUEST)
        _check(receipt == dict(request_id=request_id, index=index, outcome="returned",
                               gesture=GESTURE), "原目录派发回执未核")
        receipts.append(_digest(receipt_raw))

    if not (root / "target.json").is_file():
        raise NeedsReview("父任务目标交接缺失，缺原目录采集或父任务未落盘")
    handoff_raw, handoff = _read(root / "target.json", MAX_REQUEST)
    _check(handoff.get("schema") == HANDOFF, "父任务目标交接版本不符")
    binding = handoff.get("binding")
    _check(type(binding) is dict
           and set(binding) == {"request_id", "source_identity",
                                "request_sha256", "capture_sha256"},
           "父任务目标交接绑定字段不符")
    _check(binding.get("request_id") == request_id
           and binding.get("source_identity") == identity
           and binding.get("request_sha256") == _digest(request_raw)
           and binding.get("capture_sha256") == _digest(capture_raw),
           "父任务目标交接不属于该原请求或采集")
    _check(handoff.get("historical_account_verified") is False
           and handoff.get("requires_current_frame") is True
           and handoff.get("scan_complete") is False, "父任务目标交接证据声明不符")
    for key in ("can_select", "can_skip", "can_submit"):
        _check(handoff.get(key) is False, f"父任务目标交接不得授予{key}")
    status = handoff.get("status")
    _check(status in ("observed_target", "observed_no_new"), "父任务目标交接状态不符")

    first_new = None
    if status == "observed_target":
        target = handoff.get("target")
        _check(type(target) is dict and target.get("schema") == TARGET
               and target.get("status") == "observed_target"
               and target.get("request_id") == request_id
               and target.get("source_identity") == identity
               and target.get("capture_sha256") == _digest(capture_raw),
               "父任务目标观察不属于该原请求或采集")
        _check(target.get("stable_identity_verified") is False
               and target.get("requires_current_frame") is True
               and target.get("can_select") is False and target.get("can_submit") is False,
               "父任务目标观察不得授予选择或报名")
        position = target.get("position")
        _check(type(position) is dict and set(position) == {"row", "column"}
               and all(type(position[key]) is int and position[key] >= 0
                       for key in ("row", "column")), "父任务目标卡位非法")
        name = _text(target.get("name"), 100)
        _check("/" not in name and chr(92) not in name, "父任务目标姓名非法")
        frame, digest_field, cards = _frame_of(target.get("frame"), pages, bottom)
        _check(digest_field == target.get("frame_sha256"), "父任务目标原帧摘要不符")
        box = target.get("box")
        _check(type(box) is list and len(box) == 4 and all(type(v) is int for v in box),
               "父任务目标卡框非法")
        card = next((item for item in cards if tuple(item["box"]) == tuple(box)), None)
        _check(card is not None, "父任务目标卡框不属于原帧")
        _check(card.get("row") == position["row"]
               and card.get("column") == position["column"], "父任务目标卡位与卡框不符")
        first_new = dict(position=dict(row=position["row"], column=position["column"]),
                         name=name)
    else:
        observed = handoff.get("no_new")
        _check(type(observed) is dict and observed.get("schema") == NO_NEW
               and observed.get("status") == "observed_no_new"
               and observed.get("request_id") == request_id
               and observed.get("source_identity") == identity
               and observed.get("capture_sha256") == _digest(capture_raw)
               and observed.get("can_skip") is False
               and observed.get("can_select") is False
               and observed.get("can_submit") is False,
               "父任务全阴性观察归属或权限不符")

    entry = CatalogEntry(root, request_id, day, identity, _digest(request_raw),
                         _digest(capture_raw), tuple(receipts))
    row = dict(catalog_id=request_id, game_day=day, status=status,
               first_new=first_new, current=day == today,
               basis="parent_target_handoff", can_select=False, can_submit=False)
    return entry, row


def _frame_of(value, pages, bottom):
    """目标帧必须是本次采集的某一页原帧（只按摘要字段比较，不哈希）。"""
    check = Path(value) if type(value) is str else None
    _check(check is not None and check.is_absolute(), "父任务目标原帧不是绝对路径")
    try:
        resolved = check.resolve(strict=True)
    except OSError as exc:
        raise NeedsReview("父任务目标原帧缺失") from exc
    _check(resolved == check and check.is_file(), "父任务目标原帧越界或不是文件")
    for page in pages + bottom:
        if Path(page["frame"]).resolve() == resolved:
            return check, page["sha256"], page["layout"]["cards"]
    raise NeedsReview("父任务目标原帧不属于本次采集")


def _label(directory):
    """拒绝项只报告可核的请求编号，不暴露服务端目录。"""
    try:
        _, request = _read(Path(directory) / "request.json", MAX_REQUEST)
        value = request.get("request_id")
        if type(value) is str and REQUEST_ID.fullmatch(value) is not None:
            return value
    except (OSError, ValueError):
        pass
    return "unknown"


def _lazy(factory):
    """OCR 只在真正登记时创建；启动不加载模型、不碰设备。"""
    holder = {}

    def reader():
        if "value" not in holder:
            holder["value"] = factory()
        return holder["value"]

    def read(frame, roi, *, scale):
        return reader().ocr_saved_frame(frame, roi, scale=scale)

    def recognize(image, *, only_rec):
        return reader().recognize_image(image, only_rec=only_rec)

    return read, recognize


def _candidates(catalog):
    """服务端自有目录下的候选：``<root>/<x>`` 与 ``<root>/<x>/<y>``。"""
    found, seen = [], set()

    def add(path):
        resolved = path.resolve()
        if resolved in seen or not (path / "request.json").is_file():
            return
        seen.add(resolved)
        found.append(path)

    for child in sorted(catalog.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or child.is_symlink():
            continue
        if (child / "request.json").is_file():
            add(child)
            continue
        for leaf in sorted(child.iterdir(), key=lambda p: p.name):
            if leaf.is_dir() and not leaf.is_symlink():
                add(leaf)
    return found


def install(state_root, *, read_source, saved_ocr, pending_directories=None,
            clock=None, catalog_root=None):
    """建立只读目录索引；返回 (provider, 状态)。任何缺失都返回 None，绝不新建。"""
    clock = clock or (lambda: datetime.now(timezone.utc))
    status = dict(schema=SCHEMA, installed=False, reason="可信目录来源未装载",
                  game_day=None, catalogs=[], rejected=[], entries=0)
    try:
        today = game_day(clock())
    except ValueError:
        status["reason"] = "游戏日时钟非法"
        return None, status
    status["game_day"] = today

    root = Path(state_root)
    try:
        resolved_root = root.resolve(strict=True)
    except OSError:
        status["reason"] = "服务端状态目录缺失"
        return None, status
    if not root.is_absolute() or resolved_root != root or not root.is_dir():
        status["reason"] = "服务端状态目录不可用"
        return None, status

    store = LegendStore(root / "legend.sqlite3")
    try:
        store._identity()
    except ValueError:
        # 只读，不初始化：账本身份缺失时登记必须落到待核，不能顺手造一个账本。
        status["reason"] = "传奇账本身份缺失（只读，不初始化）"
        return None, status

    if not callable(read_source):
        status["reason"] = "缺少服务端设备来源读取器"
        return None, status
    if not callable(saved_ocr):
        status["reason"] = "缺少保存帧 OCR 读取器"
        return None, status

    if pending_directories is None:
        try:
            from legend_run import PENDING_DIRECTORIES as pending_directories
        except ImportError:
            pending_directories = ()
    pending = tuple(Path(item) for item in pending_directories)
    if not pending:
        status["reason"] = "缺少原局未决检查入口"
        return None, status

    request_root = root / "legend_requests"
    catalog = Path(catalog_root) if catalog_root is not None else root / "legend_catalog"
    catalog = catalog if catalog.is_absolute() else root / catalog
    try:
        catalog = catalog.resolve(strict=True)
    except OSError:
        catalog = None

    verified = []
    if catalog is not None and catalog.is_dir():
        try:
            candidates = _candidates(catalog)
        except OSError:
            candidates = []
            status["rejected"].append(dict(catalog_id="unknown", reason="原目录根不可读"))
        for directory in candidates:
            try:
                verified.append(_verify(directory, request_root=request_root, today=today))
            except NeedsReview as exc:
                status["rejected"].append(dict(catalog_id=_label(directory), reason=str(exc)))
            except (OSError, ValueError, RecursionError):
                status["rejected"].append(dict(catalog_id=_label(directory),
                                               reason="原目录读取失败"))

    grouped = {}
    for entry, row in verified:
        grouped.setdefault(entry.request_id, []).append((entry, row))
    unique = []
    for request_id, items in grouped.items():
        if len(items) != 1:
            # 同一原请求编号来自多份来源时，不替用户挑其中一份。
            status["rejected"].append(dict(catalog_id=request_id,
                                           reason="原目录请求编号重复，来源不唯一"))
            continue
        unique.append(items[0])

    entries = {entry.request_id: entry for entry, _ in unique}
    read, recognize = _lazy(saved_ocr)
    try:
        provider = CatalogProvider(entries, source=read_source, request_root=request_root,
                                   store=store, pending_directories=pending,
                                   ocr_saved_frame=read, recognize_image=recognize,
                                   clock=clock, rows=(row for _, row in unique))
    except (OSError, ValueError, TypeError):
        status["reason"] = "可信目录索引构造失败"
        return None, status

    status["installed"] = True
    status["entries"] = len(entries)
    catalogs = sorted((row for _, row in unique if row["game_day"] == today),
                      key=lambda row: row["catalog_id"])
    status["catalogs"] = [dict(row) for row in catalogs]
    if not entries:
        status["reason"] = "没有已核原目录（缺原目录采集或父任务目标交接）"
    elif not catalogs:
        status["reason"] = "本游戏日没有已核原目录"
    else:
        status["reason"] = None
    return provider, status
