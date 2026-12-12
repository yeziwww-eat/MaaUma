"""盛岡 2 号槽未决 `start_intent` 的**单次只读观察**入口（T7–T9 隔离增量，未并入 `tools/`）。

事故背景：原顺序批 `290476a5…` 的第 2 场盛岡只有开始意图（原生 START 回执之后命中
「連線錯誤」，重登回查该槽为空），账本停在 `start_intent` v4。既有 T7–T9 审计已证明：
能合法解开这条意图的唯一分支是"同槽原完整标题 + 严格 `還有H:MM:SS`"的运行态证据。
本模块把这**一次现场观察**做成显式入口，而不是用默认执行入口顺手推进。

硬边界（本模块结构上只允许做这些）：
  1. 核原请求（`select_tour_request` / `verify_tour_request`，只读连接）；
  2. 核原来源（正式 `verify_tour_execution_source`，前置条件保证它不会发布轮换来源）；
  3. 核原路线模式（只读判定，**不写** `tour_routes/*/request.json`）；
  4. 核当前租约/许可（`serial_owner` + `guard`，任何设备读取之前）；
  5. 恰一次新帧截图（写到调用方给定的隔离 `capture_dir`）；
  6. `TourLiveAdapter.read_status` 的同槽绑定（原完整标题 + 严格倒计时）；
  7. 原快照/原来源/原状态根**前后复核**。

绝不发生：准备（`prepare_tour_source`）、导航、开始、领取、任何设备输入、
账本/来源/路线/配置写入。`nav` 被 `_NoInputNav` 包住，`tap_box` 一律抛错——
"零输入"不是计数器为 0，而是**不存在**可用的输入路径。

**观察 ≠ 对账**：`accepted_observation` 只说明"这一次现场读取被正式读取器接受"。
账本仍然是 `start_intent`；把它写进账本要走另一条 CAS（`TourVenueSubmitter.confirm_running`
→ `TourVenueStartStore.confirm_running`），本入口不做、也不留任何待派发凭证
（`read_status` 的 running 分支不产生按钮凭证，这里会显式断言 `_issued`/`_spent` 为空）。

退出码：0 accepted / 20 unresolved（读了设备但证据不足）/ 2 refused（前置或许可拒绝，零设备读取）。
"""
import argparse
from contextlib import nullcontext
import hashlib
import json
import os
import re
import sqlite3
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

try:  # 正式接线时以包方式导入
    from .nationwide_tour import TOUR_SCHEMA, TourStore
    from .tour_catalog_ocr import normalized
    from .tour_configuration import read_tour_configuration
    from .tour_hub_ocr import TIMERS, TITLE_ROWS, read_hub_body
    from .tour_live_adapters import parse_tour_countdown
    from .tour_live_binding import _PreparedTourAdapter, _SavedFrameNav
    from .tour_route import select_tour_request, verify_tour_execution_source, verify_tour_request
    from .tour_submit import TourSubmitError
    from .tour_venue_start import TourVenueStartStore
    from .tour_venue_submit import TourVenueSubmitter
    from .tour_verified_source import source_path
except ImportError:  # 隔离入口：调用方把 tools/ 放进 sys.path
    from nationwide_tour import TOUR_SCHEMA, TourStore
    from tour_catalog_ocr import normalized
    from tour_configuration import read_tour_configuration
    from tour_hub_ocr import TIMERS, TITLE_ROWS, read_hub_body
    from tour_live_adapters import parse_tour_countdown
    from tour_live_binding import _PreparedTourAdapter, _SavedFrameNav
    from tour_route import select_tour_request, verify_tour_execution_source, verify_tour_request
    from tour_submit import TourSubmitError
    from tour_venue_start import TourVenueStartStore
    from tour_venue_submit import TourVenueSubmitter
    from tour_verified_source import source_path

# 退出码沿用巡演既有口径：20 已经是"被拦住/需人工"的既有值（见 tour_due_preflight）。
EXIT_ACCEPTED = 0
EXIT_UNRESOLVED = 20
EXIT_REFUSED = 2

STATUS_ACCEPTED = "accepted_observation"
STATUS_UNRESOLVED = "unresolved"
STATUS_REFUSED = "refused"

# 未决证据的分类；只有 accepted 才是"观察通过"，其余一律仍为未决。
_CLASSES = (
    ("same_slot_empty", ("没有运行或完成证据：empty",)),
    ("same_slot_completion_without_end", ("缺少原实际结束时间或截图时尚未到期",)),
    ("same_slot_unverified",
     ("大厅存在未核实槽位或危险控件", "没有运行或完成证据：unknown",
      "没有运行或完成证据：completion_shown")),
    ("same_slot_title_mismatch", ("缺少同槽唯一高分完整标题",)),
    ("frame_unverified",
     ("巡演大厅新帧未核实", "全帧未核实或发现缩时", "计时窗文字低于0.9或越界",
      "当前巡演帧消费闸拒绝", "巡演截图失败")),
    ("countdown_inactive",
     ("零倒计时不能证明运行或已领取", "运行倒计时与原场次冲突")),
    ("evidence_expired", ("现场证据已过期或来自未来", "逐场现场读取超时")),
    ("countdown_before_intent",
     ("实际结束时间早于原开始意图", "结束时间早于本场开始意图")),
    ("state_not_readable", ("原场次不允许现场状态读取",)),
)


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _aware(value):
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        raise TourSubmitError("观察时间必须带明确时区")
    return value.astimezone(timezone.utc)


def _sidecars(path):
    path = Path(path)
    return [str(path.with_name(path.name + suffix))
            for suffix in ("-wal", "-shm", "-journal") if path.with_name(path.name + suffix).exists()]


def _canonical(path):
    """绝对化 + 解析联结/符号链接（Windows 上同时带回磁盘上的真实大小写）。"""
    return Path(os.path.realpath(os.path.abspath(os.fspath(path))))


def _capture_alias_form(given, capture_real):
    """说明"同根别名"是哪一种：相对路径 / 联结 / 大小写 / 字面。"""
    if not os.path.isabs(given):
        return "相对路径"
    if os.path.normcase(os.path.abspath(given)) != os.path.normcase(str(capture_real)):
        return "联结或符号链接"
    if os.path.abspath(given) != str(capture_real):
        return "大小写"
    return "字面路径"


def _capture_isolation(state_root, capture_dir):
    """截图输出隔离：字面路径之外，还要拒绝相对路径、大小写与联结同根别名。

    判定只用**规范化后**的包含关系，不做字符串前缀猜测；返回值就是后续写盘用的
    路径，保证"检查的那个"和"写的那个"是同一路径。
    """
    root_real = _canonical(state_root)
    given = os.fspath(capture_dir)
    capture_real = _canonical(given)
    root_key = os.path.normcase(str(root_real))
    capture_key = os.path.normcase(str(capture_real))
    if capture_key == root_key or capture_key.startswith(root_key + os.sep):
        form = _capture_alias_form(given, capture_real)
        raise TourSubmitError(
            f"隔离截图目录不能位于原状态根内（{form}同根别名）：{given} → {capture_real}")
    return capture_real, {"input": str(given), "absolute_input": os.path.isabs(given),
                          "resolved": str(capture_real), "state_root": str(root_real),
                          "inside_state_root": False}


def _same_root(state_root, request):
    """原账本/初始化标记/原来源/原路线必须同根，且不能靠联结解析到根外。"""
    root = Path(state_root)
    root_key = os.path.normcase(str(_canonical(root)))
    stem = source_path(root, request).stem
    evidence = {}
    for name, path in (("ledger", root / "tour.sqlite3"),
                       ("initialized", root / "tour.sqlite3.initialized"),
                       ("source", source_path(root, request)),
                       ("route_marker", root / "tour_routes" / stem / "request.json")):
        real = _canonical(path)
        key = os.path.normcase(str(real))
        if key != root_key and not key.startswith(root_key + os.sep):
            raise TourSubmitError(f"原状态根不同根：{name} 解析到根外 {real}")
        evidence[name] = {"path": str(path), "resolved": str(real), "present": path.exists()}
    return evidence


def _refuse_unpublished_rotation(progress):
    """v1 轮换批次的正式来源核验**会落盘发布**；观察入口不代发布，必须先拒。"""
    if progress.job.version == 1 and progress.job.request_key.startswith("rotation-"):
        raise TourSubmitError("原批次尚未发布初始来源，正式核验会落盘；观察入口不代发布")


def _manifest(root):
    """状态根全量清单：观察前后必须逐字节相同（只读证明，不靠信任）。"""
    root = Path(root)
    out = {}
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        stat = path.stat()
        out[str(path.relative_to(root))] = (stat.st_size, _sha256(path))
    return out


def _ledger_fingerprint(state_root):
    path = Path(state_root) / "tour.sqlite3"
    if not path.is_file() or not path.with_name("tour.sqlite3.initialized").is_file():
        raise TourSubmitError(f"原巡演账本或初始化标记缺失，禁止观察：{path}")
    stat = path.stat()
    return {"path": str(path), "sha256": _sha256(path), "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns, "sidecars": _sidecars(path)}


def _readonly_snapshot(state_root):
    """不可变只读快照：与 `tools/tour_due_preflight.readonly_progress` 同一技术，短开短关。

    `mode=ro&immutable=1` + `query_only` 下 `store._transaction` 被替换成只读事务，
    所以 `select_tour_request` / `verify_tour_request` 的正式校验连写锁都拿不到。
    """
    state_root = Path(state_root)
    path = state_root / "tour.sqlite3"
    if _sidecars(path):
        raise TourSubmitError("原账本存在 SQLite 伴随文件，无法读取不可变快照")
    before = path.stat()
    digest = _sha256(path)
    store = TourStore(path)
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA temp_store=MEMORY")
    db.execute("BEGIN")
    if (db.execute("PRAGMA user_version").fetchone()[0] != TOUR_SCHEMA
            or db.execute("PRAGMA quick_check").fetchone()[0] != "ok"):
        db.close()
        raise TourSubmitError("原账本版本或完整性不符")

    def read_transaction():
        return nullcontext(db)

    store._transaction = read_transaction  # 实例级替换：本快照不可能走任何写入路径。
    try:
        request = select_tour_request(store)
        if request is None:
            raise TourSubmitError("原巡演没有未决批次可观察")
        progress = verify_tour_request(store, request)
    finally:
        db.close()
    after = path.stat()
    if ((before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
            or _sha256(path) != digest or _sidecars(path)):
        raise TourSubmitError("读取原快照期间账本发生变化")
    return request, progress


def route_mode_readonly(state_root, request, progress, *, live_directory=None):
    """与 `tour_route.bind_execution_route` 同一判定，但缺标记时**不落盘**。

    缺标记的分支必须与正式入口同条件：只要四个原执行证据目录里任一个有内容，
    就拒绝重建；观察入口也不许自行算出 `live` 然后接着读设备。因此缺标记时
    必须拿到原 live 证据目录（正式入口那份），否则无从核对第四个目录。
    """
    root = Path(state_root)
    stem = source_path(root, request).stem
    directory = root / "tour_routes" / stem
    marker = directory / "request.json"
    expected = {"version": 1, "request": asdict(request)}
    if marker.exists():
        value = json.loads(marker.read_bytes())
        if (type(value) is not dict or set(value) != {"version", "request", "mode"}
                or type(value["version"]) is not int or value["version"] != 1
                or value["request"] != expected["request"]
                or value["mode"] not in ("live", "due")):
            raise TourSubmitError("原执行路线绑定不符")
        return value["mode"], "bound_marker", str(marker), {"live_directory": None,
                                                            "candidates": [], "non_empty": []}
    if live_directory is None:
        raise TourSubmitError("原路线标记缺失时必须提供原 live 证据目录，"
                             "才能按正式条件核四个原执行证据目录")
    candidates = [Path(live_directory), root / "tour-recovery" / stem,
                  root / "tour-recovery-navigation" / stem, directory]
    non_empty = [str(path) for path in candidates if path.exists() and any(path.iterdir())]
    if non_empty:
        raise TourSubmitError(f"原执行证据存在但路线绑定缺失，禁止重建：{non_empty}")
    mode = "due" if all(v.state in ("running", "due_unclaimed", "claim_uncertain", "completed")
                        and v.actual_end_at is not None for v in progress.venues) else "live"
    return (mode, "computed_without_write", str(marker),
            {"live_directory": str(live_directory), "candidates": [str(p) for p in candidates],
             "non_empty": []})


def unresolved_target(progress):
    """唯一未决开始意图场次；不是恰好一个就拒绝（不猜、不挑、不顺带推进别的场次）。"""
    if progress.job.state != "start_intent":
        raise TourSubmitError(f"原批次不在开始意图阶段，禁止观察：{progress.job.state}")
    intents = [v for v in progress.venues if v.state == "start_intent"]
    if len(intents) != 1:
        raise TourSubmitError(f"未决开始意图必须恰好一个，实际{len(intents)}个")
    item = intents[0]
    if item.actual_end_at is not None or item.start_evidence is not None:
        raise TourSubmitError("未决开始意图不应携带实际结束时间或开始证据")
    return item


class _NoInputNav:
    """只放行截图/OCR/消费闸；任何点击立即失败——观察入口不存在设备输入路径。"""

    def __init__(self, nav):
        self._nav = nav
        self.shots = 0
        self.tap_attempts = 0

    def shot(self, path):
        self.shots += 1
        return self._nav.shot(path)

    def ocr_saved_frame(self, frame, roi, scale=1):
        return self._nav.ocr_saved_frame(frame, roi, scale=scale)

    def spend_guard(self, blocks):
        return self._nav.spend_guard(blocks)

    def gem_screen(self, blocks):
        return self._nav.gem_screen(blocks)

    def tap_box(self, *args, **kwargs):
        self.tap_attempts += 1
        raise TourSubmitError("观察入口禁止任何设备输入（tap_box 不可用）")


def _chain(exc):
    out, seen, current = [], set(), exc
    while current is not None and id(current) not in seen and len(out) < 8:
        seen.add(id(current))
        out.append(f"{type(current).__name__}: {current}")
        current = current.__cause__ or current.__context__
    return out


def classify(causes):
    """把正式拒绝链映射成未决类别；识别不了也仍是未决，绝不升级为已接受。"""
    for message in reversed(causes):  # 最内层优先
        for code, needles in _CLASSES:
            if any(needle in message for needle in needles):
                return code
    return "unclassified_refusal"


def observed_slot_texts(saved_nav, frame, slot):
    """从同一新帧取出本槽的完整标题块与严格倒计时块（与正式绑定同帧同带）。"""
    blocks = read_hub_body(frame, ocr_saved_frame=saved_nav._raw)
    top, bottom = TITLE_ROWS[slot - 1]
    titles = [b for b in blocks
              if top <= b["box"][1] < bottom
              and normalized(b["text"]).startswith("【")]
    left, timer_top, width, height = TIMERS[slot - 1]
    timers = []
    for block in blocks:
        x, y, w, h = block["box"]
        if not (left <= x + w / 2 < left + width and timer_top <= y + h / 2 < timer_top + height):
            continue
        if re.fullmatch(r"還有[0-9]{1,6}:[0-5][0-9]:[0-5][0-9]", normalized(block["text"])):
            timers.append(block)
    if len(titles) != 1 or len(timers) != 1:
        raise TourSubmitError("同槽完整标题或严格倒计时块不唯一")
    return normalized(titles[0]["text"]), normalized(timers[0]["text"])


def _scope_record(*, capture_dir):
    return {
        "entry": "tour_observe_start_intent",
        "isolated": True,
        "capture_dir": str(capture_dir),
        "performed": [
            "截图输出隔离（相对/大小写/联结同根别名一律拒绝）",
            "verify_tour_request（只读不可变快照）+ 原请求版本前置拒绝",
            "same_root（账本/标记/来源/路线同根，禁止联结逃逸）",
            "serial_owner（设备串行归属，先于任何可能落盘的来源核验）",
            "route_mode_readonly（不落盘；缺标记时按正式条件核四个原证据目录）",
            "verify_tour_execution_source（正式来源核验；仅在前四项只读校验之后）",
            "guard + serial_owner（设备读取前的租约与许可）",
            "一次新帧截图（若已获许可）",
            "TourLiveAdapter.read_status（同槽原完整标题 + 严格倒计时）",
            "原快照/原来源/原状态根前后复核",
        ],
        "not_performed": [
            "prepare_tour_source", "navigation", "start", "claim", "device input",
            "ledger write", "source write", "route marker write", "config write",
        ],
        "requires": {
            "current_lease": "serial_owner() 必须为 True（父 Engine 持设备锁）",
            "current_permission": "guard() 必须为 True（门禁/配置/许可），在任何设备读取之前",
        },
        "reconciliation": {
            "performed": False,
            "ledger_state_after_observation": "start_intent（本入口不迁移状态）",
            "required_next_step": "TourVenueSubmitter.confirm_running → TourVenueStartStore.confirm_running",
            "note": "accepted_observation 只是本次现场读取被正式读取器接受，不是账本对账结果。",
        },
    }


def observe_unresolved_start_intent(state_root, *, capture_dir, nav, guard, serial_owner,
                                    clock, read_configuration, live_directory=None, emit=None,
                                    source_verifier=None):
    """对唯一未决 `start_intent` 场次做一次只读观察；返回记录（不抛业务拒绝）。

    阶段顺序本身就是边界：`source` 阶段的正式来源核验**可能落盘发布**，所以它必须
    排在"原请求版本 / 同根 / 占用 / 截图输出隔离"这四项严格只读校验之后。
    """
    state_root = Path(state_root)
    if not state_root.is_dir():
        raise TourSubmitError(f"原状态根不存在：{state_root}")
    capture_dir, capture_evidence = _capture_isolation(state_root, capture_dir)
    for name, value in (("guard", guard), ("serial_owner", serial_owner),
                        ("read_configuration", read_configuration), ("clock", clock)):
        if not callable(value):
            raise TourSubmitError(f"观察入口缺少可调用的{name}")
    for name in ("shot", "ocr_saved_frame", "spend_guard", "gem_screen", "tap_box"):
        if not callable(getattr(nav, name, None)):
            raise TourSubmitError(f"截图来源缺少{name}")

    record = _scope_record(capture_dir=capture_dir)
    record["capture_isolation"] = capture_evidence
    record.update(stage="request", status=None, reason_code=None, reason=None,
                  cause_chain=[], device_inputs=0, tap_attempts=0, capture_png=[],
                  ledger_before=None, ledger_after=None, snapshot_unchanged=None,
                  source=None, route_mode=None, permission=None)
    # 输入栅栏先于任何调用存在：即使后面构造失败，计数器也一定可读。
    tap_nav = _NoInputNav(nav)
    saved_nav = _SavedFrameNav(tap_nav)

    # 1. 原请求 + 原快照（只读）
    ledger_before = _ledger_fingerprint(state_root)
    manifest_before = _manifest(state_root)
    record["ledger_before"] = ledger_before
    entry_ordinal, slot = None, None

    try:
        record["stage"] = "request"
        request, progress = _readonly_snapshot(state_root)
        item = unresolved_target(progress)
        entry_ordinal = item.ordinal
        record.update(request=asdict(request), ordinal=entry_ordinal, venue_id=item.venue_id,
                      ledger_before=ledger_before,
                      original_snapshot_before={
                          "job": {"id": progress.job.id, "state": progress.job.state,
                                  "version": progress.job.version},
                          "venues": [{"ordinal": v.ordinal, "venue_id": v.venue_id,
                                      "state": v.state, "version": v.version,
                                      "actual_end_at":
                                      v.actual_end_at.isoformat() if v.actual_end_at else None,
                                      "intent_at":
                                      v.intent_at.isoformat() if v.intent_at else None}
                                     for v in progress.venues]})

        # 2. 同根：账本/标记/来源/路线必须同根，且不能靠联结解析到根外
        record["stage"] = "root"
        record["same_root"] = _same_root(state_root, request)

        # 3. 占用：设备串行归属必须在任何可能落盘的来源核验之前核实
        record["stage"] = "owner"
        if serial_owner() is not True:
            raise TourSubmitError("设备串行归属未核实")
        record["ownership"] = {"serial_owner": True}

        # 4. 原路线模式（只读；缺标记时按正式条件核四个原执行证据目录）
        record["stage"] = "route"
        mode, basis, marker, route_evidence = route_mode_readonly(
            state_root, request, progress, live_directory=live_directory)
        record["route_mode"] = {"mode": mode, "basis": basis, "marker": marker,
                                "marker_present": Path(marker).is_file(), "writes": 0,
                                "live_directory": route_evidence["live_directory"],
                                "evidence_candidates": route_evidence["candidates"],
                                "evidence_non_empty": route_evidence["non_empty"]}
        if mode != "live":
            raise TourSubmitError(f"原批次处于取回/到期路线（{mode}），不属于本次只读观察")

        # 5. 原来源（正式入口；这一步可能落盘发布 → 只在上面四项严格只读校验之后）
        record["stage"] = "source"
        _refuse_unpublished_rotation(progress)
        source = (source_verifier or verify_tour_execution_source)(state_root, request)
        if entry_ordinal not in source["entries"]:
            raise TourSubmitError(f"原来源缺少场次{entry_ordinal}的槽位绑定")
        entry = source["entries"][entry_ordinal]
        slot = entry["slot"]
        record.update(source={"path": str(source_path(state_root, request)),
                              "sha256": _sha256(source_path(state_root, request)),
                              "entries": [{"ordinal": o, "venue_id": e["venue_id"],
                                           "slot": e["slot"]} for o, e in sorted(source["entries"].items())]},
                      slot=slot)

        # 6. 租约/许可 + 适配器（与 `run_tour_live` 同一组合，只换掉截图来源）
        record["stage"] = "permission"
        adapter = _PreparedTourAdapter(saved_nav, capture_dir, entries=source["entries"],
                                       venues=source["venues"], guard=guard,
                                       serial_owner=serial_owner, clock=clock)
        adapter._ready()  # 任何设备读取之前先核租约与父 Engine 许可
        record["permission"] = {"lease": True, "gate": True}

        # 7. 原选项帧（保留的原完整标题来源）——只读
        record["stage"] = "option"
        option = adapter._option(entry)
        record["title_expected"] = option.title
        record["duration_seconds"] = option.duration_seconds

        # 8. 一次观察：正式读取器 + 正式读取校验（不含任何 CAS 写入）
        record["stage"] = "observe"
        submitter = TourVenueSubmitter(TourVenueStartStore(TourStore(state_root / "tour.sqlite3")),
                                       read_configuration=read_configuration, clock=clock)
        proof, started = submitter._read(progress, entry_ordinal, adapter.read_status, ("running",))
        observed = _aware(proof.observed_at)
        end = _aware(proof.actual_end_at)
        title, countdown_text = observed_slot_texts(saved_nav, proof.evidence, slot)
        if title != option.title:
            raise TourSubmitError("观察到的同槽标题与原完整标题不一致（内部一致性失败）")
        if parse_tour_countdown(countdown_text, observed_at=observed) != end:
            raise TourSubmitError("观察到的严格倒计时与正式绑定结束时间不一致")
        if not (end > observed and end > _aware(started)):
            raise TourSubmitError("倒计时未处于活动状态")
        if adapter._issued or adapter._spent:
            raise TourSubmitError("只读观察不得留下任何按钮凭证")
        record.update(stage="observed", status=STATUS_ACCEPTED,
                      title_observed=title, countdown={"text": countdown_text,
                                                       "actual_end_at": end.isoformat()},
                      observed_at=observed.isoformat(), valid_until=proof.valid_until.isoformat(),
                      evidence=proof.evidence, evidence_sha256=_sha256(proof.evidence),
                      binding={"status": proof.status, "slot": slot,
                               "job_id": proof.job_id, "venue_id": proof.venue_id,
                               "ordinal": proof.ordinal,
                               "confirmed": proof.confirmed,
                               "serial_owner_confirmed": proof.serial_owner_confirmed,
                               "single_action_confirmed": proof.single_action_confirmed,
                               "no_spend_confirmed": proof.no_spend_confirmed,
                               "target_box": None},
                      issued_credentials=0)
    except Exception as exc:  # 正式拒绝链：一律仍未决或拒绝，绝不升级
        causes = _chain(exc)
        code = classify(causes)
        refused = record["stage"] in ("request", "root", "owner", "route", "source",
                                      "permission", "option")
        record.update(status=STATUS_REFUSED if refused else STATUS_UNRESOLVED,
                      reason_code=code if not refused else "precondition_refused",
                      reason=str(exc), cause_chain=causes,
                      unresolved_code=code)
        record["stage"] = "refused" if refused else "observed"

    # 7. 前后复核（原快照 / 原来源 / 原状态根）
    ledger_after = _ledger_fingerprint(state_root)
    manifest_after = _manifest(state_root)
    changed = sorted(key for key in set(manifest_before) | set(manifest_after)
                     if manifest_before.get(key) != manifest_after.get(key))
    record["ledger_after"] = ledger_after
    record["snapshot_unchanged"] = (ledger_before == ledger_after
                                    and manifest_before == manifest_after)
    record["state_root_changed_files"] = changed
    if record.get("source"):
        record["source"]["sha256_after"] = _sha256(record["source"]["path"])
    record["capture_png"] = sorted(
        p.relative_to(capture_dir).as_posix() for p in capture_dir.rglob("*")
        if p.is_file()) if capture_dir.is_dir() else []
    record["capture_non_png"] = [name for name in record["capture_png"]
                                 if not name.lower().endswith(".png")]
    record["writes"] = {"capture_png": len(record["capture_png"]),
                        "capture_non_png": len(record["capture_non_png"]),
                        "state_root_files_changed": len(changed),
                        "ledger_bytes_changed": ledger_before != ledger_after,
                        "source_bytes_changed": bool(record.get("source")
                                                     and record["source"]["sha256"]
                                                     != record["source"]["sha256_after"])}
    record["tap_attempts"] = tap_nav.tap_attempts
    record["shots"] = tap_nav.shots
    record["device_connections"] = 0
    record["exit_code"] = (EXIT_ACCEPTED if record["status"] == STATUS_ACCEPTED
                           else EXIT_UNRESOLVED if record["status"] == STATUS_UNRESOLVED
                           else EXIT_REFUSED)
    if emit is not None:
        emit(json.dumps(record, ensure_ascii=False, indent=2, default=str))
    return record


def _live_runtime(state_root, *, scheduler, rules_holder):
    """实机运行时：必须由父 Engine 持设备锁与唯一加载监督；门禁与正式执行同一口径。"""
    try:
        from task_input_gate import wait_ready
        import nav_lib
        from feature_runtime import is_unverified_feature
        from tour_configuration import read_tour_configuration
    except ImportError:
        from task_input_gate import wait_ready
        import nav_lib
        from feature_runtime import is_unverified_feature
        from tour_configuration import read_tour_configuration

    if not (os.environ.get("MAAUMA_LOADING_URL") and os.environ.get("MAAUMA_LOADING_KEY")):
        raise TourSubmitError("观察必须由父 Engine 持设备锁与唯一加载监督")

    def serial_owner():
        return bool(os.environ.get("MAAUMA_LOADING_URL")
                    and os.environ.get("MAAUMA_LOADING_KEY"))

    def guard():
        if is_unverified_feature("nationwide_tour"):
            raise TourSubmitError("全国巡演尚未完成自动实机验收，执行门禁未开放")
        if read_tour_configuration(scheduler, rules_holder["rules"])[0].enabled is not True:
            raise TourSubmitError("巡演实时门禁或配置已关闭")
        _readonly_snapshot(state_root)  # 复核原请求/原快照未变（只读）
        result = wait_ready()
        if result is not None and result is not True:
            raise TourSubmitError("父 Engine 巡演许可拒绝")
        return True

    return {"nav": nav_lib, "guard": guard, "serial_owner": serial_owner}


def _permission_precheck(scheduler):
    """设备读取前的许可只读预检：执行门禁 + 配置启用。

    这里**不**调用 `wait_ready`：那是父 Engine 的一次性许可，只在观察期由 `guard()`
    取一次，避免同一许可被本入口重复消耗。本预检的目的只是把"许可不合格"挡在
    `verify_tour_execution_source`（可能落盘发布）之前。
    """
    try:
        from feature_runtime import is_unverified_feature
    except ImportError:
        from feature_runtime import is_unverified_feature
    if is_unverified_feature("nationwide_tour"):
        raise TourSubmitError("全国巡演尚未完成自动实机验收，执行门禁未开放")
    settings, _rules = read_tour_configuration(scheduler, None)
    if settings.enabled is not True:
        raise TourSubmitError("巡演实时门禁或配置已关闭")
    return {"execution_gate_open": True, "configuration_enabled": True}


def _ownership(runtime):
    """设备串行归属（占用）：父 Engine 必须真的持设备锁。"""
    if runtime["serial_owner"]() is not True:
        raise TourSubmitError("设备串行归属未核实")
    return {"serial_owner": True}


def main(argv=None):
    parser = argparse.ArgumentParser(description="未决 start_intent 单次只读观察（零输入、零账本写入）",
                                     allow_abbrev=False)
    parser.add_argument("--state", required=True, help="含 tour.sqlite3 的原状态目录")
    parser.add_argument("--capture", required=True, help="隔离截图目录（不得位于状态根内）")
    parser.add_argument("--live-directory", default=None,
                        help="原 live 证据目录；缺路线标记时必填（按正式条件核四个原执行证据目录）")
    parser.add_argument("--engine-owned", action="store_true")
    args = parser.parse_args(argv)
    state_root = Path(args.state)
    scheduler = state_root.parent / "scheduler.json"
    rules_holder = {"rules": None}
    try:
        # 1. 调用形态
        if not args.engine_owned:
            raise TourSubmitError("观察入口只允许由父 Engine 以 --engine-owned 调用")
        # 2. 严格只读：截图输出隔离（相对/大小写/联结同根别名）
        capture_dir, capture_evidence = _capture_isolation(state_root, args.capture)
        # 3. 严格只读：原请求与原请求版本（v1 轮换批次的来源核验会落盘发布）
        request, progress = _readonly_snapshot(state_root)
        _refuse_unpublished_rotation(progress)
        # 4. 严格只读：同根
        same_root = _same_root(state_root, request)
        # 5. 许可与占用（先于可能落盘的来源核验）
        runtime = _live_runtime(state_root, scheduler=scheduler, rules_holder=rules_holder)
        permission_precheck = _permission_precheck(scheduler)
        ownership = _ownership(runtime)
        # 6. 可能落盘的正式来源核验：只在前五项都通过之后
        source = verify_tour_execution_source(state_root, request)
        rules_holder["rules"] = source["rules"]
        # 7. 一次只读观察
        record = observe_unresolved_start_intent(
            state_root, capture_dir=capture_dir, nav=runtime["nav"],
            guard=runtime["guard"], serial_owner=runtime["serial_owner"],
            live_directory=Path(args.live_directory) if args.live_directory else None,
            clock=lambda: datetime.now(timezone.utc),
            read_configuration=lambda rules: read_tour_configuration(scheduler, rules))
        record["cli"] = {
            "engine_owned": True,
            "order": ["engine_owned", "capture_isolation", "request_version", "same_root",
                      "permission+ownership", "execution_source", "observe"],
            "capture_isolation": capture_evidence,
            "same_root": same_root,
            "permission_precheck": permission_precheck,
            "ownership": ownership,
            "live_directory": args.live_directory,
        }
    except Exception as exc:
        print(json.dumps({"status": STATUS_REFUSED, "reason_type": type(exc).__name__,
                          "reason": str(exc), "device_inputs": 0, "device_connections": 0,
                          "exit_code": EXIT_REFUSED}, ensure_ascii=False, indent=2))
        return EXIT_REFUSED
    print(json.dumps(record, ensure_ascii=False, indent=2, default=str))
    return record["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
