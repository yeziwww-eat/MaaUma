"""每日竞赛实际脚本编排；当前执行门禁保持关闭，设备由引擎或独立入口持锁。

复用导航、原批次账本和赛后适配。观察循环不重放输入；旧消费意图只做收尾。
"""
import argparse
from dataclasses import replace
import uuid
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time

try:
    from .daily_batch_plan import DailyBatchJournal, DailyBatchRun, STATE_FILENAME
    from .daily_batch_driver import DailyBatchDriver, DailyBatchAdapters
    from .daily_race_navigate import DailyRaceNavigation
    from .daily_normal_layout import normal_cost
    from .daily_race_settle import DailyRaceSettlement, require_supported_layout
    from .daily_race_settings import normalize_daily_settings
    from .daily_race_plan import NeedsReview, game_day
    from .feature_runtime import is_unverified_feature
except ImportError:
    from daily_batch_plan import DailyBatchJournal, DailyBatchRun, STATE_FILENAME
    from daily_batch_driver import DailyBatchDriver, DailyBatchAdapters
    from daily_race_navigate import DailyRaceNavigation
    from daily_normal_layout import normal_cost
    from daily_race_settle import DailyRaceSettlement, require_supported_layout
    from daily_race_settings import normalize_daily_settings
    from daily_race_plan import NeedsReview, game_day
    from feature_runtime import is_unverified_feature

try:
    from .daily_difficulty_catalog import load_catalog, validate_catalog, require_available, catalog_digest
except ImportError:
    from daily_difficulty_catalog import load_catalog, validate_catalog, require_available, catalog_digest

try:
    from .task_loading_monitor import GameCheckpointFailed
except ImportError:
    from task_loading_monitor import GameCheckpointFailed

try:
    from .daily_device_source import DailyDeviceNavigation, read_device_source, require_catalog_source
except ImportError:
    from daily_device_source import DailyDeviceNavigation, read_device_source, require_catalog_source

ROOT = Path(__file__).resolve().parents[1]


def navigation_request(directory, today, config, run, *, operation_id=None, difficulty_catalog=None, create_request=None):
    """导航与原批次共享持久身份；同日换账本不能借用旧筛选完成记录。"""
    try:
        from .task_click_chain import _write_journal
    except ImportError:
        from task_click_chain import _write_journal
    directory = Path(directory) / today
    existing = run is not None and run.phase == "prepared"
    previous_id = run.operation_id if run is not None and not existing else None
    # One observed NORMAL partial batch can have a distinct, same-day successor.
    path = directory / "request.json"
    if config["difficulty"] == "normal":
        if previous_id is not None and run.day == today and run.phase == "completed" and run.is_partial_normal():
            path = directory / ("request-after-" + previous_id + ".json")
        elif existing and run.tickets_before == 2 and path.exists():
            try:
                original = json.loads(path.read_text(encoding="utf8"))
                predecessor = original["operation_id"]
                if (type(predecessor) is not str or len(predecessor) != 32
                        or any(c not in "0123456789abcdef" for c in predecessor)):
                    raise ValueError("predecessor")
                if predecessor != run.operation_id:
                    path = directory / ("request-after-" + predecessor + ".json")
                    successor = json.loads(path.read_text(encoding="utf8"))
                    if successor["previous_operation_id"] != predecessor:
                        raise ValueError("predecessor mismatch")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise NeedsReview("原 NORMAL 续批请求归属不可核") from exc
    digest = catalog_digest(difficulty_catalog) if difficulty_catalog is not None else None
    try:
        state = json.loads(path.read_text(encoding="utf8"))
    except FileNotFoundError:
        state = dict(schema="daily-navigation-request/1", day=today,
            race=config["race"], difficulty=config["difficulty"],
            operation_id=run.operation_id if existing else (operation_id or uuid.uuid4().hex),
            previous_operation_id=previous_id, phase="prepared" if existing else "navigation")
        if digest is not None:
            state["catalog_sha256"] = digest
        directory.mkdir(parents=True, exist_ok=True)
        if create_request is None:
            _write_journal(path, state)
        else:
            create_request(path, state)
    except (ValueError, OSError) as exc:
        raise NeedsReview("原每日导航请求不可读，不重建") from exc
    try:
        operation = state["operation_id"]
        if (state["schema"],state["day"],state["race"],state["difficulty"]) != (
                "daily-navigation-request/1",today,config["race"],config["difficulty"]):
            raise ValueError("request mismatch")
        if type(operation) is not str or len(operation)!=32 or any(c not in "0123456789abcdef" for c in operation):
            raise ValueError("operation identity")
        if digest is not None and "catalog_sha256" in state and state["catalog_sha256"] != digest:
            raise ValueError("catalog identity mismatch")
        if operation_id is not None and operation != operation_id:
            raise ValueError("handoff operation mismatch")
        if state["phase"] not in ("navigation", "prepared") or (not existing and state["phase"] == "prepared"):
            raise ValueError("bound batch missing")
        if existing and run.operation_id != operation:
            raise ValueError("prepared identity mismatch")
        if not existing and state["previous_operation_id"] != previous_id:
            raise ValueError("previous identity mismatch")
    except (ValueError,KeyError,TypeError) as exc:
        raise NeedsReview("原每日导航请求归属不符，不重建或复用") from exc
    return directory / operation, "daily:" + operation, operation


def _read_request(path, *required):
    """读一份原导航请求；坏 JSON、非对象或缺必选字段都折成待核，不重建也不覆盖。"""
    try:
        state = json.loads(path.read_text(encoding="utf8"))
        if type(state) is not dict:
            raise ValueError(f"顶层是 {type(state).__name__} 而不是对象")
        for field in required:
            if field not in state:
                raise KeyError(field)
    except KeyError as exc:
        raise NeedsReview(f"原导航请求 {path.name} 缺少必选字段 {exc.args[0]}") from exc
    except (OSError, ValueError) as exc:
        raise NeedsReview(f"原导航请求 {path.name} 不可读或不是 JSON 对象：{exc}") from exc
    return state


def bind_navigation_batch(route_dir, operation_id):
    """先记绑定意图；账本保存失败时宁可待核，也不恢复为可新建导航。"""
    try:
        from .task_click_chain import _write_journal
    except ImportError:
        from task_click_chain import _write_journal
    parent = Path(route_dir).parent
    path = parent / "request.json"
    state = _read_request(path, "operation_id", "difficulty", "phase")
    if state["operation_id"] != operation_id and state["difficulty"] == "normal":
        predecessor = state["operation_id"]
        if (type(predecessor) is not str or len(predecessor) != 32
                or any(c not in "0123456789abcdef" for c in predecessor)):
            raise NeedsReview("原 NORMAL 前批身份无效")
        path = parent / ("request-after-" + predecessor + ".json")
        state = _read_request(path, "operation_id", "previous_operation_id", "phase")
        if state["previous_operation_id"] != predecessor:
            raise NeedsReview("NORMAL 续批请求与原批次不符")
    if state["operation_id"] != operation_id or state["phase"] not in ("navigation", "prepared"):
        raise NeedsReview("原导航绑定已变化，不保存新批次")
    state["phase"] = "prepared"
    try:
        _write_journal(path, state)
    except OSError as exc:
        raise NeedsReview(f"原导航请求 {path.name} 保存失败，不继续导航") from exc


def run_daily_race(nav, journal, directory, *, read_settings, clock=None,
                   sleep=time.sleep, max_observations=180, read_difficulty_catalog=None,
                   read_current_device_source=None, selection_handoff=None,
                   initial_tickets=None, archive_partial=None, start_successor=None):
    """调用方持设备锁；无新线程、排期写入或票券恢复。"""
    clock = clock or (lambda: datetime.now(timezone.utc))
    driver = DailyBatchDriver(journal, read_settings=read_settings, clock=clock)
    run = driver.snapshot()
    today = game_day(clock())
    if run is not None and run.phase == "completed" and run.day == today and not run.is_partial_normal():
        return {"status": "completed", "game_day": today}
    if run is None or run.phase in ("prepared", "completed", "cancelled"):
        config = normalize_daily_settings({"daily_race": read_settings()["daily_race"]})["daily_race"]
        if (not config["enabled"] or config["race"] != "moonlight"
                or config["difficulty"] not in ("extreme", "normal")):
            raise NeedsReview("当前只支持已启用的月光赏 EXTREME 或 NORMAL 路线")
        same_day_partial = run is not None and run.day == today and run.phase == "completed"
        if same_day_partial and config["difficulty"] != run.difficulty:
            raise NeedsReview("同日 NORMAL 后继须使用原难度")
        expected_tickets = run.tickets_after if same_day_partial else initial_tickets
        if run is not None and run.phase == "prepared" and (
                run.day != today or run.race != config["race"] or run.difficulty != config["difficulty"]):
            raise NeedsReview("原准备批次与当前选择不符，不重建或改写")
        if run is not None and run.phase == "prepared":
            expected_tickets = run.tickets_before
            require_supported_layout(run.race, run.difficulty, expected_tickets,
                                     target_count=run.submission_count)
        try:
            catalog = validate_catalog((read_difficulty_catalog or load_catalog)(config["race"]), race=config["race"])
            require_available(catalog, config["difficulty"])
        except ValueError as exc:
            raise NeedsReview("当前难度目录或明确选择未核实") from exc
        # reader由受信父任务/代码注入，不接受配置自报verified布尔。
        # 仅新/prepared分支读取；历史未决收尾不被新目录策略改写。
        device = require_catalog_source(catalog, read_current_device_source or read_device_source)
        if selection_handoff is not None:
            try:
                from .daily_selection_handoff import SelectionHandoff
            except ImportError:
                from daily_selection_handoff import SelectionHandoff
            if config["difficulty"] != "extreme" or type(selection_handoff) is not SelectionHandoff:
                raise NeedsReview("候选交接仅接受受信研究对象")
            selection_handoff.check(day=today,catalog=catalog,device=device)
            if run is not None and (run.phase != "prepared" or run.operation_id != selection_handoff.operation_id):
                raise NeedsReview("不能把候选交接接到另一原批次")
        if start_successor is not None:
            if not same_day_partial or expected_tickets != 2:
                raise NeedsReview("同会话第二批仅能接续核实完成的 NORMAL 首批")
            route_dir, identity, operation_id = start_successor(config, run, catalog)
        else:
            route_dir, identity, operation_id = navigation_request(directory, today, config, run,
                difficulty_catalog=catalog,
                operation_id=selection_handoff.operation_id if selection_handoff is not None else None)
        original_batch = run
        def recovery_guard():
            return (journal.load() == original_batch and game_day(clock()) == today
                    and normalize_daily_settings({"daily_race": read_settings()["daily_race"]})["daily_race"] == config)

        route = DailyRaceNavigation(nav, route_dir, clock=clock, recovery_guard=recovery_guard,
            difficulty=config["difficulty"], difficulty_catalog=catalog, request_identity=identity,
            selection_handoff=selection_handoff, expected_tickets=expected_tickets)
        if start_successor is not None:
            if route.expected_page is not None:
                raise NeedsReview("已有第二批导航意图，保留现场")
            route.expected_page = "daily_hub"
        for _ in range(max_observations):
            status = route.advance_once()
            if status == "exhausted":
                if run is not None and run.phase == "prepared":
                    raise NeedsReview("准备账本与当前零票不符，保留现场")
                return {"status": "exhausted", "game_day": today}
            if status == "ready":
                break
            if status == "waiting":
                sleep(1)
        else:
            raise NeedsReview("每日竞赛导航观察超时")
        cost = normal_cost(route.tickets) if config["difficulty"] == "normal" else route.tickets
        require_supported_layout(config["race"], config["difficulty"], route.tickets, target_count=cost)
        partial_count = cost if cost != route.tickets else 0
        if run is not None and run.phase == "prepared" and run.target_count != partial_count:
            raise NeedsReview("原准备批次与本次场次不符")
        if run is None or run.phase != "prepared":
            run = DailyBatchRun.prepare(today, config["race"], config["difficulty"], route.tickets,
                                        batch=True, previous=run, target_count=partial_count)
            run = replace(run, operation_id=operation_id)
            bind_navigation_batch(route_dir, operation_id)
            driver.prepare_once(run, verify_entry=route.verify_entry)
        run = driver.advance_once(run, adapters=DailyBatchAdapters(
            read_confirmation=route.read_confirmation, click_once=route.click_final_once)).run
    if run.phase not in ("submitting", "submitted", "result_saved"):
        raise NeedsReview("原批次阶段不支持自动收尾")
    settlement = DailyRaceSettlement(nav, journal, directory, run, clock=clock)
    for _ in range(max_observations):
        status = settlement.advance_once()
        if status == "completed":
            completed = journal.load()
            if completed.is_partial_normal():
                if start_successor is not None:
                    raise NeedsReview("同会话第二批结果不能再开批")
                if game_day(clock()) != completed.day:
                    raise NeedsReview("NORMAL 单票结算后已跨日，停止同日续批")
                if archive_partial is not None:
                    archive_partial(completed)
                return run_daily_race(nav, journal, directory, read_settings=read_settings,
                    clock=clock, sleep=sleep, max_observations=max_observations,
                    read_difficulty_catalog=read_difficulty_catalog,
                    read_current_device_source=read_current_device_source,
                    initial_tickets=initial_tickets, archive_partial=archive_partial)
            return {"status": status, "game_day": run.day}
        if status == "waiting":
            sleep(1)
    raise NeedsReview("每日竞赛赛后观察超时，保留原批次")


def archive_normal_first(scope, journal, completed):
    try:
        from .daily_normal_scope import TICKET_PLAN, local_path
    except ImportError:
        from daily_normal_scope import TICKET_PLAN, local_path

    if (completed.tickets_before, completed.summary_count, completed.tickets_after) != TICKET_PLAN[0]:
        raise NeedsReview("隔离 NORMAL 首批票数或场次不符")
    raw = local_path(journal.path).read_bytes()
    record, _ = journal._decode_record(raw, journal._identity())
    if record != completed or journal.load() != completed:
        raise NeedsReview("首批归档与原生账本读回不符")
    path = local_path(scope.evidence_dir / f"completed-{completed.operation_id}.json")
    try:
        with path.open("xb") as out:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
    except FileExistsError:
        if path.read_bytes() != raw:
            raise NeedsReview("已有首批归档与原生账本不符")
    return path


def execute_isolated(nav, scope, *, output=None, verify_start=None):
    try:
        from .daily_normal_scope import DailyNormalNavigation, TICKET_PLAN, local_path
        from .device import load_runtime_config
        from .task_input_gate import TaskInputGateError
    except ImportError:
        from daily_normal_scope import DailyNormalNavigation, TICKET_PLAN, local_path
        from device import load_runtime_config
        from task_input_gate import TaskInputGateError

    if Path(os.environ.get("MAA_DEVICE_CONFIG", "")) != scope.device_file:
        raise NeedsReview("子进程设备配置文件与隔离会话不符")
    config = load_runtime_config(config_path=scope.device_file)
    if (config.instance_index, config.adb_address) != (1, scope.address):
        raise NeedsReview("子进程设备实例或地址与隔离会话不符")

    output = scope if output is None else output
    journal = DailyBatchJournal(local_path(output.state_dir / STATE_FILENAME))
    navigation = DailyNormalNavigation(nav)

    # The production reconnect helper uses a fixed, device-wide intent directory.
    # The launch job was already authenticated. Keep the loading permit active.
    recovery_job = os.environ.pop("MAAUMA_CONNECTION_JOB")
    try:
        if verify_start is not None:
            verify_start(navigation)
        result = run_daily_race(navigation, journal, output.evidence_dir,
            read_settings=scope.read_settings,
            read_difficulty_catalog=scope.read_catalog, initial_tickets=TICKET_PLAN[0][0],
            archive_partial=lambda run: archive_normal_first(output, journal, run))
    except TaskInputGateError as exc:
        raise NeedsReview(str(exc)) from exc
    finally:
        os.environ["MAAUMA_CONNECTION_JOB"] = recovery_job
    final = journal.load()
    if (result["status"] != "completed" or final is None or final.phase != "completed"
            or (final.day, final.race, final.difficulty) != (scope.day, "moonlight", "normal")
            or (final.tickets_before, final.summary_count, final.tickets_after) != TICKET_PLAN[1]):
        raise NeedsReview("隔离正式场次未完整结算")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine-owned", action="store_true",
                        help="仅引擎子进程使用，父引擎持有设备锁")
    parser.add_argument("--isolated-normal-test", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    scope = None
    if args.isolated_normal_test:
        if not args.engine_owned:
            raise NeedsReview("隔离每日竞赛只接受正式父引擎")
        try:
            from .daily_normal_scope import read_child_scope
        except ImportError:
            from daily_normal_scope import read_child_scope
        scope = read_child_scope()
    elif is_unverified_feature("daily_race"):
        raise NeedsReview("每日竞赛尚未完成自动实机验收，执行门禁未开放")
    try:
        from . import nav_lib
        from .device_lease import DeviceLease
        from .daily_race_probe import require_paused_idle
        from .webui.run_via_api import call
    except ImportError:
        import nav_lib
        from device_lease import DeviceLease
        from daily_race_probe import require_paused_idle
        from webui.run_via_api import call
    def settings():
        return json.loads((ROOT / "tools/webui/scheduler.json").read_text(encoding="utf8"))["settings"]
    def execute():
        return run_daily_race(DailyDeviceNavigation(nav_lib),
            DailyBatchJournal(ROOT / "tools/webui/state" / STATE_FILENAME),
            ROOT / "_research/feature-evidence/daily_execution", read_settings=settings)
    if scope is not None:
        result = execute_isolated(nav_lib, scope)
    elif args.engine_owned:
        result = execute()
    else:
        with DeviceLease():
            require_paused_idle(call("/api/state"))
            result = execute()
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except GameCheckpointFailed as exc:
        print(str(exc), flush=True)
        raise SystemExit(78)
    except NeedsReview as exc:
        print(str(exc), flush=True)
        raise SystemExit(2)
