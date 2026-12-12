"""单场到期安全前置判定：只读原父子快照，不导航、不开始、不领取、不连设备。

事故背景（12 月 8 日原顺序批 `290476a51cf642f6b64f1a3e2761eb07`）：计划顺序第 1 场
札幌已核实运行并到实测结束时间，第 2 场盛岡只有开始意图（原生 START 回执之后命中
连线错误，重登回查该场为空，结局未知），第 3 场福島从未派发。到点那一刻若直接进
实机，驱动会先读到第 2 场的未决开始意图而停住；账本又规定存在未决开始意图时不得
领取（begin_claim 同一条件），于是唯一到点的第 1 场也领不到，现场只剩"未知"。

本模块把这条判定提到设备之前，只给一个结论：只有到点场次能进可领 ordinal，未决开始
意图只保留、绝不重发，未派发场次不新建开局。判定条件与账本自身的 CAS 完全一致（
`TourVenueStartStore.begin_claim` / `begin_start`），所以它不能绕过护栏，只能提前
说明护栏会怎么回答——正因如此，替身测试才要求两边结论逐项相同。

所有列表都使用原计划零基 `ordinal`，不是大厅物理槽。物理槽由
`tour_verified_source` 的 entries 独立绑定（轮换完全可能用 2/3 号槽），本模块不读
来源，也不把本地判定说成设备可领取或开始；`device_action` 恒为 False。
"""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
import argparse
import json
from pathlib import Path
import sqlite3

try:
    from .nationwide_tour import TOUR_SCHEMA, TourError, TourStore
    from .tour_route import select_tour_request, verify_tour_request
    from .tour_submit import TourSubmitError
    from .tour_venue_start import TourVenueProgress
except ImportError:
    from nationwide_tour import TOUR_SCHEMA, TourError, TourStore
    from tour_route import select_tour_request, verify_tour_request
    from tour_submit import TourSubmitError
    from tour_venue_start import TourVenueProgress

# 与 TourVenueStartStore.begin_start 的"前序已开始"口径一致；不是新的状态定义。
STARTED_STATES = ("running", "due_unclaimed", "completed")

# 退出码沿用巡演既有口径：10 与"可继续"的等待码同值，20 专指被未决动作拦住。
EXIT_NOTHING_DUE = 0
EXIT_DUE = 10
EXIT_HELD = 20
EXIT_REFUSED = 2


def _aware(now):
    if type(now) is not datetime or now.tzinfo is None or now.utcoffset() is None:
        raise TourSubmitError("巡演到期判定时间必须含明确时区")
    return now


def startable_ordinals(venues):
    """本场仍 planned 且前序全部已开始的零基 ordinal；begin_start 的同一条件。"""
    return [v.ordinal for v in venues
            if v.state == "planned"
            and all(p.state in STARTED_STATES for p in venues[:v.ordinal])]


def due_preflight(progress, *, now):
    """在原逐场父子快照上给出单场到期判定；不写账本、不产生任何设备动作。"""
    if type(progress) is not TourVenueProgress:
        raise TourSubmitError("缺少原逐场父子快照，不能判定到期")
    now = _aware(now)
    venues = progress.venues
    unknown = [v for v in venues if v.state == "start_intent"]
    pending = [v for v in venues if v.state == "claim_uncertain"]
    running = [v for v in venues if v.state == "running"]
    # due_unclaimed 是本地到点已落账、等实机领取的场次；running 且实测结束时间已过是同一件事
    # 的未落账形态。两者都算到点候选，领取本身仍要账本先做本地到时迁移。
    due = [v for v in venues
           if v.state == "due_unclaimed"
           or (v.state == "running" and v.actual_end_at is not None
               and v.actual_end_at <= now)]
    blocked = bool(unknown or pending)
    # 原 drive 在无到期、无未决时仍会按 begin_start 的条件开始下一 planned 场；
    # 这里必须给出同一 ordinal，否则报告会说"等待"而实机却会开始。
    starts = [] if (due or blocked) else startable_ordinals(venues)
    if progress.job.state == "completed":
        status, claim_ordinals, start_ordinals = "completed", [], []
    elif due:
        # 到点但别处有未决设备动作：只报到点 ordinal，可领 ordinal 必须为空。
        status = "due_held" if blocked else "due"
        claim_ordinals = [] if blocked else [v.ordinal for v in due]
        start_ordinals = []
    elif blocked:
        status, claim_ordinals, start_ordinals = "held", [], []
    elif starts:
        # 本地 CAS 只允许开始一个；这是账本条件，不是设备开始许可。
        status, claim_ordinals, start_ordinals = "start_eligible", [], starts[:1]
    elif running:
        status, claim_ordinals, start_ordinals = "waiting", [], []
    else:
        status, claim_ordinals, start_ordinals = "nothing_due", [], []
    # holds 是尚未开始/未决清单；planned 恒列出，start_ordinals 单独给出本地可开始的 ordinal。
    holds = (
        [{"ordinal": v.ordinal, "venue": v.venue_id, "state": v.state,
          "code": "unknown_start_outstanding"} for v in unknown]
        + [{"ordinal": v.ordinal, "venue": v.venue_id, "state": v.state,
            "code": "claim_uncertain_outstanding"} for v in pending]
        + [{"ordinal": v.ordinal, "venue": v.venue_id, "state": v.state,
            "code": "planned_not_dispatched"}
           for v in venues if v.state == "planned"]
    )
    ends = [v.actual_end_at for v in running]
    return {
        "status": status,
        "basis": "local_ledger_cas_only",
        "ordinal_basis": "plan_order_zero_based",
        "job": {"id": progress.job.id, "state": progress.job.state,
                "version": progress.job.version},
        # 所有 ordinal 都是原计划零基顺序；物理槽由来源 entries 独立绑定，本判定不读来源。
        "due_ordinals": [v.ordinal for v in due],
        "claim_ordinals": claim_ordinals,
        "start_ordinals": start_ordinals,
        # 已落开始意图的场次永不重发；未派发场次不会因到点被顺手开局。
        "reissue_start_ordinals": [],
        "holds": holds,
        "next_check_at": min(ends).isoformat() if ends else None,
        "counts": {state: sum(v.state == state for v in venues)
                   for state in ("planned", "start_intent", "running",
                                 "due_unclaimed", "claim_uncertain", "completed")},
        "device_action": False,
    }


def exit_code(decision):
    if decision["status"] == "due" and decision["claim_ordinals"]:
        return EXIT_DUE
    if decision["status"] in ("due_held", "held"):
        return EXIT_HELD
    return EXIT_NOTHING_DUE


@contextmanager
def readonly_progress(state_root):
    """不可变只读快照；拒绝伴随文件，读到结尾再核原文件未变。"""
    path = Path(state_root) / "tour.sqlite3"
    sidecars = [path.with_name(path.name + suffix) for suffix in ("-wal", "-shm", "-journal")]
    if any(sidecar.exists() for sidecar in sidecars):
        raise TourSubmitError("原账本存在 SQLite 伴随文件，无法读取不可变快照")
    before = path.stat()
    digest_before = sha256(path.read_bytes()).hexdigest()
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

    @contextmanager
    def read_transaction():
        yield db

    # 普通事务会以 mode=rw 打开并取写锁；这里只许读，禁止任何写入路径复用。
    store._transaction = read_transaction
    try:
        request = select_tour_request(store)
        if request is None:
            raise TourSubmitError("原巡演没有未决批次可判定")
        progress = verify_tour_request(store, request)
        yield request, progress, {"path": str(path), "sha256": digest_before,
                                  "size": before.st_size, "mtime_ns": before.st_mtime_ns}
    finally:
        db.close()
    after = path.stat()
    if ((before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
            or sha256(path.read_bytes()).hexdigest() != digest_before
            or any(sidecar.exists() for sidecar in sidecars)):
        raise TourSubmitError("判定期间原账本发生变化")


def main(argv=None):
    parser = argparse.ArgumentParser(description="单场到期安全前置判定（只读、零设备）",
                                     allow_abbrev=False)
    parser.add_argument("--state", required=True, help="含 tour.sqlite3 的原状态目录")
    parser.add_argument("--now", help="判定时刻（含时区 ISO8601）；缺省为本机当前时刻")
    args = parser.parse_args(argv)
    now = datetime.fromisoformat(args.now) if args.now else datetime.now().astimezone()
    try:
        with readonly_progress(args.state) as (request, progress, ledger):
            decision = due_preflight(progress, now=now)
    except (TourSubmitError, TourError, OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({"status": "refused", "reason": str(exc), "now": now.isoformat(),
                          "device_action": False, "device_inputs": 0}, ensure_ascii=False,
                         indent=2, default=datetime.isoformat))
        return EXIT_REFUSED
    report = {"now": now.isoformat(), "ordinal_basis": "plan_order_zero_based",
              "ledger": ledger, "request": asdict(request),
              "venues": [{"ordinal": v.ordinal, "venue": v.venue_id, "state": v.state,
                          "actual_end_at": v.actual_end_at.isoformat() if v.actual_end_at else None,
                          "intent_at": v.intent_at.isoformat() if v.intent_at else None}
                         for v in progress.venues],
              "decision": decision, "exit_code": exit_code(decision),
              "device_action": False, "device_inputs": 0, "device_connections": 0}
    print(json.dumps(report, ensure_ascii=False, indent=2, default=datetime.isoformat))
    return exit_code(decision)


if __name__ == "__main__":
    raise SystemExit(main())
