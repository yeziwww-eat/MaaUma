"""在独占设备租约内导航至每日竞赛赛事列表，然后退出。"""
import argparse
from contextlib import chdir
from dataclasses import asdict, replace
from datetime import datetime
import json
import os
from pathlib import Path
import sys
from time import monotonic

from bounded_catalog_session import sha, utc
from connection_recovery import REVIEW_RC, idle_words, return_button
from daily_catalog_collect import FULL, OLD_MODAL, one
from daily_home_start import verify_home_start
from daily_normal_scope import PACKAGE, ROOT, current_day, local_path
from daily_race_entry_ocr import (
    _modal_guard, read_daily_hub_entry, read_moonlight_entry, read_race_hub_entry,
)
from daily_race_plan import NeedsReview, game_day
from daily_race_probe import read_daily_hub_tickets
from daily_race_vision import MAX_MAE, THRESHOLD, identify, load_image
from game_loading import LOADING_ROI, GameLoadingUnverified, _is_loading
from nav.imgmatch import match_in_roi
from nav_lib import gem_screen
from story_catalog_ocr import normalized
from task_loading_monitor import GameConnectionPending

PAGES = ("home", "race_hub", "daily_hub", "daily_events")
KEYS = ("daily-list-home-race", "daily-list-race-hub", "daily-list-daily-hub")
HOME_RACE = (541, 1227)
HOME_NAV_TEMPLATE = ROOT / "MaaUma/assets/templates/nav/home_nav_active.png"
HOME_RACE_BOX = (495, 1203, 56, 63)
FRAME_TTL = 30
SETTLE_SECONDS = 2.0
SUCCESSOR_RECHECK_SECONDS = 1.9
CLEANUP = ("monitor_closed", "MaaTaskerDestroy_returned", "MaaResourceDestroy_returned",
           "MaaControllerDestroy_returned", "device_closed", "lease_released")


def save_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def home_race_target(path):
    # 从现有导航模板取竞赛页签区域，排除右邻转蛋及动效区域。
    template = load_image(HOME_NAV_TEMPLATE)
    x, y, w, h = HOME_RACE_BOX
    left, top = x - 492, y - 1182  # home_nav_active.png 原始裁剪起点
    tab = template[top:top + h, left:left + w]
    if tab.shape != (h, w, 3):
        raise NeedsReview("现有竞赛页签模板尺寸不符")
    image = load_image(path)
    score, left, top = match_in_roi(image, tab, (x - 4, y - 4, w + 8, h + 8))
    if left < 0 or top < 0 or score < THRESHOLD:
        raise NeedsReview("主页未核实竞赛页签模板")
    difference = float(abs(image[top:top + h, left:left + w].astype(float) - tab).mean())
    px, py = HOME_RACE
    if difference > MAX_MAE or not (left < px < left + w and top < py < top + h):
        raise NeedsReview("主页竞赛页签外观或原审核点不符")
    return {"point": list(HOME_RACE), "template_box": [left, top, w, h],
            "template_score": float(score), "template_mae": difference}


def inspect_frame(path, read):
    """只对本帧出具页面身份和导航文字框。"""
    if return_button(path, read) is not None:
        raise GameConnectionPending("已核实連線錯誤，保留原帧和已落盘意图")
    full = read(path, FULL, scale=1)
    words = "".join(normalized(block["text"]) for block in full)
    if idle_words(words):
        raise NeedsReview("疑似连线错误，未取得严格模板与全文证据")
    if gem_screen(full) or any(word in words for word in OLD_MODAL):
        raise NeedsReview("当前有旧局、日切或宝石提示")
    if any(word in words.casefold() for word in ("nowloading", "connecting", "連線中", "连线中")):
        return {"page": "unknown", "reason": "加载或连接中"}
    try:
        if _is_loading(read(path, LOADING_ROI, scale=3), path):
            return {"page": "unknown", "reason": "已核实加载"}
    except GameLoadingUnverified:
        return {"page": "unknown", "reason": "疑似加载，图文证据不足"}
    visual = identify(path)
    page = visual["sid"]
    if page == "unknown":
        if any(candidate["passed"] for candidate in visual.get("candidates", [])):
            raise NeedsReview("同帧有多个页面模板命中")
        if verify_home_start(path, read):
            _modal_guard(path, read)
            return {"page": "home", **home_race_target(path)}
        return {"page": "unknown"}
    if page == "race_hub":
        block = read_race_hub_entry(path, ocr_saved_frame=read)
    elif page == "daily_hub":
        block = read_daily_hub_entry(path, ocr_saved_frame=read)
        # 同一帧 1×/2×/3× 全取后交既有严格判据；单尺度 3× 不再作为 3/3 的依据。
        tickets = read_daily_hub_tickets(path, read)
        if tickets != 3:
            raise NeedsReview(f"每日挑战实读 {tickets}/3，须同帧核实 3/3")
        return {"page": page, "entry": block, "tickets": tickets, "capacity": 3}
    elif page == "daily_events":
        read_moonlight_entry(path, ocr_saved_frame=read)
        return {"page": page, "labels": ["每日競賽", "月光賞", "木星盃"]}
    else:
        return {"page": page}
    return {"page": page, "entry": block}


def click_point(evidence):
    if evidence["page"] == "home":
        return evidence["point"]
    x, y, w, h = evidence["entry"]["box"]
    return [round(x + w / 2), round(y + h / 2)]


def still_targets(point, evidence):
    if evidence["page"] == "home":
        return point == evidence["point"]
    x, y, w, h = evidence["entry"]["box"]
    return x < point[0] < x + w and y < point[1] < y + h


def production_guard(web):
    from daily_batch_plan import DailyBatchJournal, STATE_FILENAME

    saved = json.loads((web / "scheduler.json").read_bytes())
    task = one((t for t in saved["tasks"] if t["id"] == "daily_race"), "生产每日任务")
    if (saved["scheduler_enabled"] is not False or task["enabled"] is not False
            or task["inflight"] is not False):
        raise NeedsReview("生产调度及每日任务须暂停，且每日任务无未决派发")
    run = DailyBatchJournal(web / "state" / STATE_FILENAME).load()
    if run is not None and run.phase not in ("completed", "cancelled"):
        raise NeedsReview("生产每日原批次尚未结清")


def navigate(nav, *, intent_dir, day, address, config):
    import device

    engine = nav.engine

    def ready():
        state = engine.loading_snapshot()
        if (engine.stop_flag.is_set() or state["error"] is not None
                or state["loading"] or state["scanned"] is not True
                or state.get("observation") != "clear" or state.get("game_ready") is not True):
            raise NeedsReview("原任务的加载许可失效")

    def foreground():
        value = nav.foreground_state_for_home(nav.home, address=address)
        component = value.get("component") or ""
        package, sep, activity = component.partition("/")
        if value["kind"] != "game" or package != PACKAGE or not (sep and activity):
            raise NeedsReview("实例 1 的游戏前台未核实")
        return component

    def device_identity():
        if (nav.address != address or device.load_runtime_config() != config
                or device.resolve_mumu_address(config=config) != address):
            raise NeedsReview("父 Engine 控制器与实例 1 的实际地址不符")
        return {"instance": 1, "address": address, "package": PACKAGE, "component": foreground()}

    nav.guard()
    ready()
    source = device_identity()
    nav.event("daily_list_source_verified", day=day, source=source, job=nav.job_id)

    def observe(label):
        nav.guard()
        ready()
        path = nav.directory / (label + ".png")
        started = monotonic()
        if path.exists() or nav.shot(path) is not True:
            raise NeedsReview("无法独占保存导航原帧")
        at, digest = utc(), sha(path)
        evidence = inspect_frame(path, nav.ocr_saved_frame)
        if foreground() != source["component"]:
            raise NeedsReview("保存帧的前台组件已变化")
        nav.guard()
        ready()
        if (game_day(datetime.fromisoformat(at)) != day or sha(path) != digest
                or not 0 <= monotonic() - started <= FRAME_TTL):
            raise NeedsReview("导航原帧已跨游戏日、过期或变化")
        frame = dict(frame=str(path), sha256=digest, observed_at=at, day=day, source=source,
                     **evidence)
        nav.event("daily_list_frame", role=label, **frame)
        return path, started, frame

    origin = observe("start")
    start_page = origin[2]["page"]
    if start_page not in PAGES:
        raise NeedsReview(f"新帧未核实合法起点，当前识别为 {start_page}")
    start_index = PAGES.index(start_page)
    nav.event("daily_list_start", page=start_page, inputs_remaining=len(KEYS) - start_index)

    # 同一游戏日共用独占创建的意图。新运行只可从所有既有尝试的后继开始。
    for key in KEYS[start_index:]:
        if os.path.lexists(intent_dir / (key + ".json")):
            raise NeedsReview(f"同游戏日已有 {key} 意图，当前页未越过该尝试")

    for index in range(start_index, len(KEYS)):
        key, expected = KEYS[index], PAGES[index + 1]
        path, started, frame = origin
        point = click_point(frame)
        action = {"key": key, "kind": "click", "args": point}
        nav.bind_checkpoint(frame["page"], path)

        def check_origin():
            nav.guard()
            ready()
            if (nav.stage != frame["page"] or nav.source_frame != path
                    or nav.source_sha != frame["sha256"] or sha(path) != frame["sha256"]
                    or not 0 <= monotonic() - started <= FRAME_TTL):
                raise NeedsReview("导航发起帧已过期或变化")

        check_origin()
        intent = intent_dir / (key + ".json")
        save_json(intent, dict(action=action, origin=frame, expected=expected, job=nav.job_id,
                               created_at=utc()))
        intent_sha = sha(intent)
        nav.event("daily_list_intent_persisted", action=action, intent=str(intent), sha256=intent_sha)

        def final_check(received, callback):
            if received != action or callback is not None or key not in nav.issued:
                raise NeedsReview("接收端收到的导航许可与派发意图不符")
            check_origin()
            if device_identity() != source:
                raise NeedsReview("接收端的实例、地址或前台身份变化")
            fresh_path, fresh_started, fresh = observe("dispatch-" + key)
            if fresh["page"] != frame["page"] or not still_targets(point, fresh):
                raise NeedsReview("接收端新帧没有核实原页面和点击点")
            nav.event("daily_list_dispatch_verified", action=action, intent_sha256=intent_sha,
                      evidence=fresh)
            check_origin()
            if (sha(intent) != intent_sha or sha(fresh_path) != fresh["sha256"]
                    or not 0 <= monotonic() - fresh_started <= FRAME_TTL):
                raise NeedsReview("接收端新帧或持久派发意图已过期或变化")
            return True

        nav._dispatch_consumed = False
        nav.final_dispatch_check = final_check
        try:
            if engine._catalog_input(nav, action, wait=SETTLE_SECONDS) is not True:
                raise NeedsReview("目录导航缺少成功回执")
        finally:
            del nav.final_dispatch_check

        for attempt in (1, 2):
            engine._wait_loading_ready()
            origin = observe(f"after-{key}-{attempt}")
            page = origin[2]["page"]
            if page == expected:
                nav.event("daily_list_successor", action=action, evidence=origin[2])
                break
            if page not in ("unknown", frame["page"]) or attempt == 2:
                raise NeedsReview(f"输入后未核实 {expected}，当前识别为 {page}")
            if engine.stop_flag.wait(SUCCESSOR_RECHECK_SECONDS):
                raise NeedsReview("等待导航后继时任务已取消")

    nav.guard()
    ready()
    if device_identity() != source or sha(origin[0]) != origin[2]["sha256"]:
        raise NeedsReview("结束时设备来源或赛事列表原帧已变化")
    return {"job": nav.job_id, "start": start_page, "source": source, "destination": origin[2]}


def run(directory, intent_dir, *, day, address, config_path):
    import device
    from webui import server

    config = device.load_runtime_config(config_path=config_path)
    if config.instance_index != 1 or config.adb_address not in (None, address):
        raise NeedsReview("设备配置须匹配实例 1 和指定地址")
    config = replace(config, adb_address=address)
    device_file = directory / "device.json"
    save_json(device_file, {"schema_version": 1, **{
        key: str(value) if isinstance(value, Path) else value
        for key, value in asdict(config).items()
    }})
    device_sha = sha(device_file)

    def guard():
        if current_day() != day or sha(device_file) != device_sha:
            raise NeedsReview("当前游戏日或隔离设备配置身份变化")
        production_guard(ROOT / "tools/webui")

    def task(nav):
        nav.daily_events_only = True
        return navigate(nav, intent_dir=intent_dir, day=day, address=address, config=config)

    previous = os.environ.get("MAA_DEVICE_CONFIG")
    os.environ["MAA_DEVICE_CONFIG"] = str(device_file)
    try:
        live = directory / "live"
        with chdir(live):
            result = server.ENGINE.run_catalog_task(live, task, guard)
        guard()
        return result
    finally:
        if previous is None:
            os.environ.pop("MAA_DEVICE_CONFIG", None)
        else:
            os.environ["MAA_DEVICE_CONFIG"] = previous


def run_directory(output, day):
    scope = local_path(ROOT / "_debug" / "daily-events-navigation" / day)
    path = local_path(output.absolute())
    if path.parent != scope or path.name == "intents":
        raise NeedsReview(f"输出须为 {scope} 下全新的运行目录")
    scope.mkdir(parents=True, exist_ok=True)
    intents = local_path(scope / "intents")
    intents.mkdir(exist_ok=True)
    path.mkdir(exist_ok=False)
    (path / "live").mkdir()
    return path, intents


def cleanup_audit(directory):
    journal = directory / "live/events.jsonl"
    if not journal.is_file():
        return {"lease_acquired": False, "lease_released": False, "cleanup": [],
                "native_inputs_recorded": 0}
    digest = sha(journal)
    events = [json.loads(line)["event"] for line in journal.read_text(encoding="utf-8").splitlines()]
    if sha(journal) != digest:
        raise NeedsReview("清理日志在审核期间变化")
    cleanup = [event for event in events if event in CLEANUP]
    acquired = events.count("lease_acquired") == 1
    released = acquired and cleanup == list(CLEANUP) and events[-1] == "lease_released"
    return {"lease_acquired": acquired, "lease_released": released, "cleanup": cleanup,
            "events_sha256": digest, "native_inputs_recorded": events.count("native_input_started")}


def main(argv=None):
    from device_config import validate_adb_address

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--game-day", required=True, help="当前游戏日 YYYY-MM-DD，北京时间 05:00 切换")
    parser.add_argument("--address", required=True, help="经设备方核实的 MuMu 实例 1 ADB 地址")
    parser.add_argument("--device-config", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path,
                        help="须为 _debug/daily-events-navigation/<游戏日>/ 下全新目录")
    args = parser.parse_args(argv)
    directory = None
    result = {"game_day": args.game_day}
    try:
        if args.game_day != current_day():
            raise NeedsReview("显式游戏日与当前游戏日不符")
        address = validate_adb_address(args.address)
        config_path = args.device_config.absolute()
        directory, intents = run_directory(args.output, args.game_day)
        result.update(directory=str(directory), intent_directory=str(intents))
        result.update(run(directory, intents, day=args.game_day, address=address, config_path=config_path))
        status, rc = "daily_events_verified", 0
    except GameConnectionPending as exc:
        status, rc = "connection_pending", REVIEW_RC
        result["error"] = str(exc)
    except (Exception, KeyboardInterrupt) as exc:
        status, rc = "needs_review", 2
        result["error"] = str(exc) or type(exc).__name__

    if directory is not None:
        try:
            result.update(cleanup_audit(directory))
            if rc == 0 and not result["lease_released"]:
                status, rc = "needs_review", 2
                result["error"] = "缺少监控、原生控制器和租约的完整清理回执"
            result.update(status=status, rc=rc)
            save_json(directory / "result.json", result)
        except (OSError, ValueError, KeyError) as exc:
            if rc != REVIEW_RC:
                status, rc = "needs_review", 2
            result["audit_error"] = str(exc)
    result.update(status=status, rc=rc)
    print(json.dumps(result, ensure_ascii=False), file=sys.stdout if rc == 0 else sys.stderr)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
