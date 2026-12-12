"""One explicitly authorized Moonlight NORMAL free-ticket experiment via the parent Engine."""
import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import time
import uuid

from bounded_catalog_session import ROOT, sha, utc
from bounded_daily_session import NormalExperimentContract
from daily_catalog_checkpoint import _layout_identity, verify_bottom
from daily_final_confirmation import inspect_confirmation
from daily_normal_preview import center, text_at
from daily_post_submit_observation import CONNECTING, TITLE, RACE, COURSE
from daily_race_content import read_hub_tickets
from daily_race_control_ocr import SETTLEMENT_CONTROLS, read_control
from daily_race_entry_ocr import read_daily_hub_entry
from daily_race_plan import NeedsReview, game_day
from daily_race_probe import CONTENT_REGIONS, scaled_roi_reader
from daily_race_vision import identify
from task_click_chain import _write_journal

STATE = ROOT / "tools/webui/state"
SCHEDULER = STATE.parent / "scheduler.json"
PRODUCTION = (STATE / "daily_race.json", STATE / "daily_race.json.initialized",
              STATE / "daily_race.json.verified-result.json")
OLD_BATCH = ROOT / "_debug/catalog-navigation/daily-current-20261207-05/live/daily.json"
PREVIEWS = ROOT / "_debug/daily-normal-partial"
EXPERIMENTS = ROOT / "_debug/daily-normal-experiment"
NATIVE_SEQUENCE = ["input_intent", "input_permit", "native_input_started",
                   "native_input_receipt", "input_returned"]
CONFIRMATION = dict(selected=1, selected_max=3, before=3, before_max=3,
                    after=2, after_max=3, cost=1)
# Blurred race/title and course are static in the modal. The clear portrait, tactic,
# button outline, and core popup are independently compared to the bound receipt.
CONTINUITY_REGIONS = ((39,62,311,86), (180,452,109,121), (312,472,229,96),
                      (376,795,284,43), (238,738,236,50))
SUCCESSORS = {
    "submit": ("daily_batch_summary",),
    "summary_close": ("daily_sale_offer", "daily_difficulties", "moonlight_bottom"),
    "sale_cancel": ("daily_difficulties", "moonlight_bottom"),
    "difficulty_back": ("daily_events",),
    "events_back": ("daily_hub",),
}


def today():
    return game_day(datetime.now(timezone.utc))


def read_json(path):
    return json.loads(path.read_bytes())


def events(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def create_record(path, record):
    with path.open("x", encoding="utf8") as stream:
        json.dump(record, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    if read_json(path) != record:
        raise NeedsReview("实验意图读回不符")


def preview_source(path, day):
    path = path.resolve()
    route = path.parent.parent
    original = route.parent / "request.json"
    event_path = path.parent / "events.jsonl"
    detail = path.parent / "selected-detail.png"
    selection = path.parent / "selected-1.png"
    chain = path.parent / "selection-chain.json"
    confirmation = path.parent / "confirmation-1-races-1.png"
    if path.name != "result.json" or not path.is_relative_to(PREVIEWS):
        raise NeedsReview("实验只从原减号预览接续")
    result, request, rows = read_json(path), read_json(original), events(event_path)
    op = request["operation_id"]
    if ((request["schema"], request["phase"], request["day"], request["race"], request["difficulty"])
            != ("daily-navigation-request/1", "navigation", day, "moonlight", "normal")
            or route.name != op or route.parent.name != day
            or (result["request_id"], result["status"], result["race"], result["difficulty"],
                result["can_submit"], result["hub_tickets"])
            != (op, "observed", "moonlight", "normal", False, 3)
            or result["confirmation"] != dict(ticket_type="每日竞赛免费票", **CONFIRMATION)
            or (result["detail"]["race"], result["detail"]["difficulty"]) != ("moonlight", "normal")
            or result["detail"]["status"] != "observed" or Path(result["detail"]["frame"]) != detail
            or Path(result["selected"]["frame"]) != selection or Path(result["frame"]) != confirmation
            or read_json(chain)["status"] != "completed"
            or read_json(chain)["task_id"] != "daily:" + op):
        raise NeedsReview("原请求、赛事、候选或单票预览身份不符")
    inputs = [row for row in rows if "action" in row]
    keys = result["inputs"]
    if (not rows or rows[-1]["event"] != "lease_released"
            or keys[-4:] != ["selection:first", "selection:decide", "quantity-3-to-2", "quantity-2-to-1"]
            or any(key.startswith(("submit", "experiment:")) for key in keys)
            or not {"daily-events", "moonlight", "normal-detail", "normal-entry"}.issubset(keys)
            or [row["event"] for row in inputs] != NATIVE_SEQUENCE * len(keys)):
        raise NeedsReview("原预览没有干净的导航回执与租约释放")
    for index, key in enumerate(keys):
        segment = inputs[index*5:index*5+5]
        action = segment[0]["action"]
        if (action["key"] != key or action["request_id"] != op
                or any(row["action"] != action for row in segment)
                or segment[3].get("succeeded") is not True):
            raise NeedsReview("原预览输入回执不完整")
    for frame, expected in ((detail, result["detail"]["frame_sha256"]),
                            (selection, result["selected"]["sha256"]),
                            (confirmation, result["frame_sha256"])):
        captures = [row for row in rows if row["event"] == "frame" and row["path"] == str(frame)]
        if (len(captures) != 1 or captures[0]["sha256"] != expected or sha(frame) != expected
                or game_day(datetime.fromisoformat(captures[0]["captured_at"])) != day):
            raise NeedsReview("原证据帧或其游戏日不符")
    last_capture = next(i for i, row in enumerate(rows) if row.get("path") == str(confirmation)
                        and row["event"] == "frame")
    if (any("action" in row for row in rows[last_capture+1:])
            or inputs[-1]["at"] >= rows[last_capture]["captured_at"]):
        raise NeedsReview("单票确认帧必须在最后一次减号之后")
    return confirmation, {str(file): sha(file) for file in
                          (path, original, event_path, detail, selection, chain, confirmation)}


def check_production():
    settings = read_json(SCHEDULER)
    features = [task for task in settings["tasks"] if task.get("runner_kind") == "feature"]
    if (settings.get("scheduler_enabled") is not False or not features
            or any(task.get("enabled") or task.get("inflight") for task in features)):
        raise NeedsReview("生产调度或功能任务仍可运行")
    for path in (PRODUCTION[0], OLD_BATCH):
        if read_json(path)["run"]["phase"] != "completed":
            raise NeedsReview("存在未完成的每日扣票记录：" + str(path))


def verify_confirmation(frame, read, reference, reference_sha):
    values = inspect_confirmation(frame, ocr_saved_frame=read, allow_partial=True)
    if asdict(values) != CONFIRMATION:
        raise NeedsReview("单票确认必须实读每日免费票 3/3 → 2/3")
    match = _layout_identity(frame, reference, reference_sha, CONTINUITY_REGIONS, "original_normal")
    if match["page"] != "original_normal":
        raise NeedsReview("新确认帧与原月光賞 NORMAL 背景、候选或按钮不一致")
    return values


class NormalExperimentRequest(NormalExperimentContract):
    preview_enabled = False
    tickets_after = 2

    def __init__(self, directory, reference, *, request_path=None):
        self.path = request_path or directory / "request.json"
        self.directory = directory
        self.reference = reference
        self.nav = None
        self.pending = None
        self.latest_page = None
        self.expected = ("daily_batch_confirm",)
        self.request_sha = sha(self.path)

    def read(self):
        request = read_json(self.path)
        if (request["schema"] != "daily-normal-experiment/1" or request["day"] != today()
                or (request["race"], request["difficulty"], request["confirmation"]) !=
                ("moonlight", "normal", CONFIRMATION)
                or sha(self.path) != self.request_sha
                or any(sha(path) != digest for path, digest in request["sources"].items())):
            raise NeedsReview("实验请求、游戏日或原预览证据发生变化")
        return request

    def read_live_confirmation(self, nav):
        return verify_confirmation(nav.latest, nav.ocr_saved_frame, self.reference,
                                   nav.request["sources"][str(self.reference)])

    def point(self, nav, control):
        read, frame = nav.ocr_saved_frame, nav.latest
        if control == "submit":
            self.read_live_confirmation(nav)
        if control == "difficulty_back" and self.latest_page == "moonlight_bottom":
            verify_bottom(frame, read)
            _, roi, label = SETTLEMENT_CONTROLS[control]
            blocks = read(frame, roi, scale=4)
            if len(blocks) != 1 or text_at(read, frame, roi) != label:
                raise NeedsReview("NORMAL 目录返回文字框未核实")
            return center(blocks[0])
        return center(read_control(frame, control, ocr_saved_frame=read))

    def validate_action(self, nav, action):
        nav.revalidate_dispatch()
        control = action["key"].removeprefix("experiment:")
        if (action["key"] != "experiment:" + control or control not in SUCCESSORS
                or action != dict(key=action["key"], kind="click", args=action["args"],
                                  frame_sha=nav.latest_sha, request_id=nav.request["operation_id"])
                or self.pending is not None or control in nav.issued
                or (control == "submit" and not self.preview_enabled and nav.inputs != 0)
                or sum(key in SUCCESSORS for key in nav.issued) >= 5
                or self.latest_page not in self.expected
                or (control == "submit" and self.latest_page != "daily_batch_confirm")
                or (control != "submit" and "submit" not in nav.issued)):
            raise NeedsReview("实验输入身份、预算或原后继未核实")
        if action["args"] != self.point(nav, control):
            raise NeedsReview("实验点击不属于当前核实控件")
        nav.revalidate_dispatch()
        intent = dict(action=action, frame=str(nav.latest), page=self.latest_page, at=utc())
        path = self.directory / f"{control}-intent.json"
        create_record(path, intent)
        self.pending = path, intent
        self.nav = nav
        nav.issued.add(control)
        nav._dispatch_consumed = False

    def final_check(self, action, before_input):
        nav = self.nav
        if before_input is not None or self.pending is None or nav is None:
            raise NeedsReview("实验最终派发缺少原意图")
        path, intent = self.pending
        if (read_json(path) != intent or action != intent["action"]
                or Path(intent["frame"]) != nav.latest or action["frame_sha"] != nav.latest_sha):
            raise NeedsReview("现场帧或落盘实验意图发生变化")
        nav.revalidate_dispatch()
        self.pending = None
        return True

    def move(self, nav, control):
        args = self.point(nav, control)
        if nav.engine._catalog_input(nav, dict(key="experiment:" + control, kind="click",
            args=args, frame_sha=nav.latest_sha, request_id=nav.request["operation_id"]),
            wait=0 if control == "submit" else 1) is not True:
            raise NeedsReview("实验原生输入回执未知")
        self.expected = SUCCESSORS[control]


def connecting(nav, frame):
    read = nav.ocr_saved_frame
    try:
        return (text_at(read, frame, CONNECTING) == "Connecting"
                and text_at(read, frame, TITLE) == "選擇參賽賽馬娘"
                and text_at(read, frame, RACE) == "月光賞NORMAL"
                and text_at(read, frame, COURSE) in
                ("京都草地1600m(一哩)順·外", "京都草地1600m(一哩)順-外"))
    except ValueError:
        return False


def run_experiment(nav, request, report):
    directory = nav.directory

    def capture(label):
        frame = directory / (label + ".png")
        report["latest_frame"] = str(frame)
        if nav.shot(frame) is not True:
            raise NeedsReview("未取得实验新帧")
        page = identify(frame)["sid"]
        report.update(latest_page=page, latest_sha256=sha(frame))
        return frame, page

    def move(control):
        request.move(nav, control)

    def save():
        _write_journal(directory / "progress.json", report)

    frame, page = capture("pre-submit")
    request.latest_page = page
    report["confirmation"] = asdict(verify_confirmation(
        frame, nav.ocr_saved_frame, request.reference, nav.request["sources"][str(request.reference)]))
    save()
    move("submit")
    report["submit_native_receipt"] = True
    save()
    started = time.monotonic()
    first = None
    for n in range(1, 61):
        frame, page = capture(f"post-submit-{n:03d}")
        if first is None:
            first = frame
            report["first_post_submit_frame"] = str(frame)
            save()
        if page == "daily_batch_summary":
            report["summary_frame"] = str(frame)
            report["summary_sha256"] = sha(frame)
            save()
            break
        if page == "daily_batch_confirm" and n <= 3:
            # A verified modal can linger after the receipt. Keep observing and never resubmit.
            try:
                verify_confirmation(frame, nav.ocr_saved_frame, request.reference,
                                    nav.request["sources"][str(request.reference)])
            except NeedsReview:
                report["first_unclassified_successor"] = str(frame)
                save()
                raise
        elif page not in ("unknown", "daily_selection") or not connecting(nav, frame):
            report["first_unclassified_successor"] = str(frame)
            save()
            raise NeedsReview("报名后首个未核实页面已保存")
        if time.monotonic() - started >= 90:
            raise NeedsReview("未在报名后观察预算内识别结算")
        nav.engine.stop_flag.wait(1)
    else:
        raise NeedsReview("报名后观察次数耗尽")

    return_to_hub(nav, request, report, frame, page, capture, save)


def return_to_hub(nav, request, report, frame, page, capture, save):
    controls = {"daily_batch_summary": "summary_close", "daily_sale_offer": "sale_cancel",
                "daily_difficulties": "difficulty_back", "moonlight_bottom": "difficulty_back",
                "daily_difficulties_empty": "difficulty_back", "daily_events": "events_back"}
    for _ in range(5):
        if page == "unknown" and "moonlight_bottom" in request.expected:
            verify_bottom(frame, nav.ocr_saved_frame)
            page = "moonlight_bottom"
        if page not in request.expected:
            raise NeedsReview("赛后后继未获页面许可，已保存原图")
        request.latest_page = page
        if page == "daily_hub":
            read_daily_hub_entry(frame, ocr_saved_frame=nav.ocr_saved_frame)
            tickets = read_hub_tickets(scaled_roi_reader(nav.ocr_saved_frame)(
                frame, CONTENT_REGIONS["daily_hub"][0]), "daily")
            report.update(return_frame=str(frame), return_sha256=sha(frame), hub_tickets=tickets)
            save()
            if tickets != request.tickets_after:
                raise NeedsReview("返回每日挑战实读票数与实验确认不符")
            report["status"] = "debit_verified"
            return
        request.move(nav, controls[page])
        frame, page = capture("after-" + controls[page])
    raise NeedsReview("赛后返回超过输入预算")


def run(preview):
    from device import PKG, load_runtime_config
    from readonly_device import lock_metadata
    from device_lease import DEFAULT_LOCK
    from webui.server import ENGINE

    day = today()
    reference, sources = preview_source(preview, day)
    check_production()
    config = load_runtime_config()
    if config != load_runtime_config(config_path=ROOT / "device.local.json"):
        raise NeedsReview("父 Engine 必须使用指定 device.local.json")
    production = {str(path): sha(path) for path in (*PRODUCTION, OLD_BATCH)}
    settings = sha(SCHEDULER)
    directory = EXPERIMENTS / day / "normal-one-ticket"
    with socket.socket() as sock:
        sock.settimeout(1)
        if sock.connect_ex(("127.0.0.1", 8765)) == 0:
            raise NeedsReview("检测到生产控制台监听，不创建第二个设备父任务")
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.mkdir(exist_ok=False)
    request = dict(schema="daily-normal-experiment/1", operation_id=uuid.uuid4().hex, day=day,
                   race="moonlight", difficulty="normal", confirmation=CONFIRMATION,
                   instance=config.instance_index, package=PKG,
                   authorization="D2/D3 用户授权，先验证 NORMAL 一张每日免费票",
                   sources=sources, protected=production, scheduler_sha256=settings)
    create_record(directory / "request.json", request)
    experiment = NormalExperimentRequest(directory, reference)

    def guard():
        if (today() != day or sha(SCHEDULER) != settings or load_runtime_config() != config
                or any(sha(path) != digest for path, digest in production.items())):
            raise NeedsReview("游戏日、调度、设备配置或受保护账本发生变化")

    report = dict(status="needs_review", operation_id=request["operation_id"], day=day,
                  request=str(experiment.path), submit_native_receipt=False,
                  lock_before=lock_metadata(DEFAULT_LOCK))
    try:
        ENGINE.run_catalog_task(directory, lambda nav: run_experiment(nav, experiment, report),
                                guard, daily_request=experiment)
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        report.update(status="needs_review", reason=str(exc))
    finally:
        path = directory / "events.jsonl"
        rows = events(path) if path.is_file() else []
        report["cleanup"] = [row["event"] for row in rows
                             if row["event"] in ("monitor_closed", "device_closed", "lease_released")]
        report["native_submits"] = sum(row["event"] == "native_input_started"
            and row["action"]["key"] == "experiment:submit" for row in rows)
        report["protected_after"] = {path: sha(path) for path in production}
        report["production_unchanged"] = report["protected_after"] == production
        report["lock_after"] = lock_metadata(DEFAULT_LOCK)
        _write_journal(directory / "result.json", report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("preview", type=Path)
    args = parser.parse_args()
    report = run(args.preview)
    print(json.dumps(report, ensure_ascii=False))
    raise SystemExit(0 if report["status"] == "debit_verified" else 3)
