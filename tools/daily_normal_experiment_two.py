"""One bounded NORMAL two-ticket follow-up, after the same day's verified single debit."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
import time
import uuid

from daily_normal_experiment import (
    EXPERIMENTS, NATIVE_SEQUENCE, ROOT, SCHEDULER, NeedsReview, NormalExperimentRequest,
    _layout_identity, _write_journal, check_production, connecting, create_record, events, identify, read_json,
    return_to_hub, sha, today,
)
from daily_final_confirmation import inspect_confirmation
from daily_normal_preview import first_card_selected, list_scroll_top, run_preview, selected_aptitude
from task_click_chain import run_click_chain
from daily_race_plan import game_day
from daily_race_settle import REWARD_REGION, REWARD_CELLS
from daily_race_content import _inside, _text
from datetime import datetime

CONFIRMATION = dict(selected=2, selected_max=2, before=2, before_max=2,
                    after=0, after_max=2, cost=2)
RETURN_CONTROLS = ["summary_close", "difficulty_back", "events_back"]


def bind_one(base):
    # The initial and return receipts are distinct. The latter is the measured balance.
    request_path = base / "request.json"
    original_path = base / "result.json"
    submit_intent = base / "submit-intent.json"
    directory = base / "verified-return"
    result_path = directory / "result.json"
    event_path = directory / "events.jsonl"
    result, request, original, rows = (read_json(result_path), read_json(request_path),
                                       read_json(original_path), events(event_path))
    frame = directory / "after-events_back.png"
    actions = [row for row in rows if "action" in row]
    if (request["day"] != today() or request["operation_id"] != result["operation_id"]
            or original["operation_id"] != result["operation_id"] or original["native_submits"] != 1
            or not original["submit_native_receipt"] or original["cleanup"][-1] != "lease_released"
            or result["status"] != "debit_verified" or result["hub_tickets"] != 2
            or result["return_frame"] != str(frame) or sha(frame) != result["return_sha256"]
            or rows[-1]["event"] != "lease_released" or result["production_unchanged"] is not True
            or [row["event"] for row in actions] != NATIVE_SEQUENCE * len(RETURN_CONTROLS)
            or any(row["action"]["key"] != "experiment:" + key
                   or row["action"]["request_id"] != request["operation_id"]
                   or (row["event"] == "native_input_receipt" and row.get("succeeded") is not True)
                   for index, key in enumerate(RETURN_CONTROLS)
                   for row in actions[index*5:index*5+5])
            or not any(row["event"] == "frame" and row["path"] == str(frame)
                       and row["sha256"] == result["return_sha256"]
                       and game_day(datetime.fromisoformat(row["captured_at"])) == request["day"]
                       and row["at"] > actions[-1]["at"] for row in rows)):
        raise NeedsReview("同游戏日的单票原回执和实读 2/3 未核实")
    sources = (request_path, original_path, submit_intent, base / "events.jsonl",
               result_path, event_path, frame)
    return request, {str(path): sha(path) for path in sources}


class TwoTicketRequest(NormalExperimentRequest):
    preview_enabled = True
    previous = None
    hub_report = {"hub_tickets": 2}
    tickets_after = 0

    def read(self):
        request = read_json(self.path)
        if (request["schema"] != "daily-normal-experiment-two/1" or request["day"] != today()
                or (request["race"], request["difficulty"], request["confirmation"])
                != ("moonlight", "normal", CONFIRMATION) or sha(self.path) != self.request_sha
                or any(sha(path) != digest for path, digest in request["sources"].items())):
            raise NeedsReview("双票请求、游戏日或单票原回执发生变化")
        return request

    def read_live_confirmation(self, nav):
        if not {"daily-events", "moonlight", "normal-detail", "normal-entry", "selection:first",
                "selection:decide"}.issubset(nav.issued):
            raise NeedsReview("双票确认缺少本次 NORMAL 赛前动作链")
        values = inspect_confirmation(nav.latest, ocr_saved_frame=nav.ocr_saved_frame, holdings_max=2)
        if self.reference is not None:
            regions = ((39,62,311,86), (180,452,109,121), (312,472,229,96), (376,795,284,43))
            match = _layout_identity(nav.latest, self.reference,
                                     nav.request["sources"][str(self.reference)], regions, "two_normal")
            if match["page"] != "two_normal":
                raise NeedsReview("双票新确认帧与原 NORMAL 候选及控件不符")
        if asdict(values) != CONFIRMATION:
            raise NeedsReview("双票确认必须实读每日免费票 2/3 → 0/3")
        return values


def verify_two_rewards(frame, ocr_saved_frame):
    if identify(frame)["sid"] != "daily_batch_summary":
        raise NeedsReview("双票赛后未核实参赛结果模板")
    blocks = ocr_saved_frame(frame, REWARD_REGION, scale=2)
    values = [[_text(block) for block in blocks if _inside(block, cell, minimum=.9)]
              for cell in REWARD_CELLS]
    amounts = {"X2000", "×2000", "2000"}
    if sum(bool(cell) for cell in values) != 2 or any(
            cell and (len(cell) != 1 or cell[0] not in amounts) for cell in values):
        raise NeedsReview("双票结算的参赛报酬布局未核实，已保留原图")
    return [cell[0] for cell in values if cell]


def bind_partial_preview(base, previous_sources):
    paths = [base / name for name in ("request.json", "result.json", "events.jsonl",
                                      "preview.json", "selection-chain.json", "selected-1.png",
                                      "runner-filter/filter.json")]
    request_path, result_path, event_path, preview_path, chain_path, frame, filter_path = paths
    request, result, preview, chain, filters = map(read_json, (
        request_path, result_path, preview_path, chain_path, filter_path))
    rows = events(event_path)
    actions = [row for row in rows if "action" in row]
    issued = []
    for index in range(0, len(actions), len(NATIVE_SEQUENCE)):
        segment = actions[index:index+len(NATIVE_SEQUENCE)]
        action = segment[0]["action"]
        if ([row["event"] for row in segment] != NATIVE_SEQUENCE
                or any(row["action"] != action for row in segment)
                or action["request_id"] != request["operation_id"]
                or segment[3].get("succeeded") is not True):
            raise NeedsReview("原双票预览有不完整原生回执")
        issued.append(action["key"])
    expected = ["daily-events", "moonlight", "scroll-1", "normal-detail", "normal-entry",
                "filter:settings_intent", "filter:filter_intent", "filter:apply_intent",
                "selection:first"]
    captures = [row for row in rows if row["event"] == "frame" and row["path"] == str(frame)]
    task_id = "daily:" + request["operation_id"]
    if (request["day"] != today() or request["sources"] != previous_sources
            or result["operation_id"] != request["operation_id"]
            or result["native_submits"] != 0 or (base / "submit-intent.json").exists()
            or rows[-1]["event"] != "lease_released" or issued != expected
            or preview["request_id"] != request["operation_id"] or preview["hub_tickets"] != 2
            or preview["frame"] != str(frame) or preview["frame_sha256"] != sha(frame)
            or chain["task_id"] != task_id or chain["status"] != "intent"
            or chain["segment"] != "first-runner-and-decide" or filters["phase"] != "completed"
            or filters["request_identity"] != task_id or len(captures) != 1
            or captures[0]["sha256"] != sha(frame) or captures[0]["at"] <= actions[-1]["at"]
            or game_day(datetime.fromisoformat(captures[0]["captured_at"])) != request["day"]):
        raise NeedsReview("原双票进度、选人回执或当前游戏日不符")
    return request, frame, issued, {str(path): sha(path) for path in paths}


def continue_selection(nav, reference, issued, capture):
    nav.issued.update(issued)
    frame, _ = capture("selected-current")
    nav.read_preview_selection(require_candidate=True)
    regions = ((35,70,285,32), (36,116,318,29), (17,650,137,142), (470,190,111,93))
    if (_layout_identity(frame, reference, nav.request["sources"][str(reference)], regions,
                         "selected_normal")["page"] != "selected_normal"
            or not first_card_selected(frame) or not list_scroll_top(frame)):
        raise NeedsReview("新帧未复核原 NORMAL 首卡及其选中标记")
    aptitude = selected_aptitude(nav.ocr_saved_frame, frame)
    if aptitude != {"草地": "S", "一哩": "S"}:
        raise NeedsReview("原选中角色资质未复核")

    class Decide:
        def tap(self, x, y, wait):
            return nav.normal_input("selection:decide", x, y)

    def checkpoint(_):
        frame, page = capture("confirmation")
        if page != "daily_batch_confirm":
            raise NeedsReview("决定后未核实同一批量确认弹窗")
        nav.normal_experiment.read_live_confirmation(nav)
        return True

    return run_click_chain(Decide(), task_id="daily:" + nav.request["operation_id"],
        start_check=lambda: True, segments=[("first-runner-and-decide", [(360, 1080, 2)], "final-confirmation")],
        checkpoint=checkpoint, recover=lambda *_: None, restart_home=lambda: None,
        journal=nav.directory / "selection-chain.json", guard=nav.guard,
        wait_ready=nav.engine._wait_loading_ready)


def bind_two_confirmation(base, request, selected_sources):
    directory = base / "continue-selected"
    paths = [directory / name for name in
             ("request.json", "result.json", "events.jsonl", "selection-chain.json", "confirmation.png")]
    request_path, result_path, event_path, chain_path, frame = paths
    previous, result, chain = map(read_json, (request_path, result_path, chain_path))
    rows = events(event_path)
    actions = [row for row in rows if "action" in row]
    captures = [row for row in rows if row["event"] == "frame" and row["path"] == str(frame)]
    if (request["day"] != today()
            or previous != dict(request, sources=request["sources"] | selected_sources)
            or result["operation_id"] != request["operation_id"]
            or result["native_submits"] != 0 or (directory / "submit-intent.json").exists()
            or result["latest_frame"] != str(frame) or sha(frame) != result["latest_sha256"]
            or identify(frame)["sid"] != "daily_batch_confirm"
            or rows[-1]["event"] != "lease_released"
            or [row["event"] for row in actions] != NATIVE_SEQUENCE
            or any(row["action"] != actions[0]["action"] for row in actions)
            or actions[0]["action"]["request_id"] != request["operation_id"]
            or actions[0]["action"]["key"] != "selection:decide"
            or actions[3].get("succeeded") is not True
            or chain["task_id"] != "daily:" + request["operation_id"]
            or chain["status"] != "intent" or chain["segment"] != "first-runner-and-decide"
            or len(captures) != 1 or captures[0]["sha256"] != sha(frame)
            or captures[0]["at"] <= actions[-1]["at"]
            or game_day(datetime.fromisoformat(captures[0]["captured_at"])) != request["day"]):
        raise NeedsReview("原决定回执、双票确认帧或游戏日无法核实")
    return frame, {str(path): sha(path) for path in paths}


def run_two(*, resume=False, resume_confirmation=False):
    from device import PKG, load_runtime_config
    from webui.server import ENGINE

    base = EXPERIMENTS / today()
    one, sources = bind_one(base / "normal-one-ticket")
    check_production()
    config = load_runtime_config()
    if (config != load_runtime_config(config_path=ROOT / "device.local.json")
            or config.instance_index != one["instance"] or PKG != one["package"]):
        raise NeedsReview("设备配置与单票实验不同")
    initial = base / "normal-two-tickets"
    confirmation_reference = None
    if resume or resume_confirmation:
        original, reference, issued, evidence = bind_partial_preview(initial, sources)
        request = dict(original, sources=sources | evidence)
        directory = initial / "continue-selected"
        if resume_confirmation:
            confirmation_reference, confirmation_sources = bind_two_confirmation(initial, original, evidence)
            request["sources"].update(confirmation_sources)
            request["confirmation"] = CONFIRMATION
            directory = initial / "continue-confirmation"
    else:
        request = dict(schema="daily-normal-experiment-two/1", operation_id=uuid.uuid4().hex,
                       day=one["day"], authorization="D2/D3 用户授权，单票实读后验证余下两张",
                       race="moonlight", difficulty="normal", confirmation=CONFIRMATION,
                       instance=config.instance_index, package=PKG, sources=sources,
                       protected=one["protected"], scheduler_sha256=one["scheduler_sha256"])
        directory = initial
    directory.mkdir()
    create_record(directory / "request.json", request)
    experiment = TwoTicketRequest(directory, confirmation_reference)
    report = dict(status="needs_review", operation_id=request["operation_id"], day=request["day"])

    def guard():
        if (today() != request["day"] or load_runtime_config() != config
                or sha(SCHEDULER) != request["scheduler_sha256"]
                or any(sha(path) != digest for path, digest in request["protected"].items())):
            raise NeedsReview("日切、设备、调度或生产账本变化")

    def save():
        _write_journal(directory / "progress.json", report)

    def task(nav):
        def capture(label):
            frame = directory / (label + ".png")
            report["latest_frame"] = str(frame)
            if nav.shot(frame) is not True:
                raise NeedsReview("双票无法获得赛后新帧")
            page = identify(frame)["sid"]
            report.update(latest_sha256=sha(frame), latest_page=page)
            return frame, page

        if resume_confirmation:
            nav.issued.update((*issued, "selection:decide"))
        elif resume:
            selection = continue_selection(nav, reference, issued, capture)
            if selection["status"] != "completed":
                raise NeedsReview("候选决定续接未核实")
        else:
            preview = run_preview(nav, adjust_to_one=False, holdings_max=2)
            create_record(directory / "preview.json", preview)
            if preview["status"] != "observed":
                raise NeedsReview(preview.get("reason", "双票预览未核实"))
        frame, page = capture("pre-submit")
        experiment.latest_page = page
        report.update(confirmation=asdict(experiment.read_live_confirmation(nav)))
        save()
        experiment.move(nav, "submit")
        report["submit_native_receipt"] = True
        save()
        started = time.monotonic()
        nav.engine.stop_flag.wait(1.1)
        for attempt in range(1, 31):
            frame, page = capture(f"post-submit-{attempt:03d}")
            if attempt == 1:
                report["first_post_submit_frame"] = str(frame)
                save()
            if page == "daily_batch_summary":
                report.update(summary_frame=str(frame), summary_sha256=sha(frame))
                save()
                report["participation_rewards"] = verify_two_rewards(frame, nav.ocr_saved_frame)
                save()
                return_to_hub(nav, experiment, report, frame, page, capture, save)
                return
            if page == "daily_batch_confirm" and attempt <= 3:
                experiment.read_live_confirmation(nav)
            elif page not in ("unknown", "daily_selection") or not connecting(nav, frame):
                raise NeedsReview("双票报名后遇到未知页面，原图已保存")
            if time.monotonic() - started >= 90:
                break
            nav.engine.stop_flag.wait(1)
        raise NeedsReview("在观察预算内未核实双票赛后页面")

    try:
        ENGINE.run_catalog_task(directory, task, guard, daily_request=experiment)
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        report.update(status="needs_review", reason=str(exc))
    finally:
        path = directory / "events.jsonl"
        rows = events(path) if path.is_file() else []
        report["cleanup"] = [row["event"] for row in rows
                             if row["event"] in ("monitor_closed", "device_closed", "lease_released")]
        report["native_submits"] = sum(row["event"] == "native_input_started"
            and row["action"]["key"] == "experiment:submit" for row in rows)
        report["production_unchanged"] = all(sha(path) == digest
                                              for path, digest in request["protected"].items())
        _write_journal(directory / "result.json", report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--resume-selected", action="store_true")
    modes.add_argument("--resume-confirmation", action="store_true")
    args = parser.parse_args()
    result = run_two(resume=args.resume_selected, resume_confirmation=args.resume_confirmation)
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["status"] == "debit_verified" else 3)
