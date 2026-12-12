"""只读核对已入账的同次育成。核验结果不送回调度器重复记账。"""
import argparse
import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEDULE = ROOT / "tools/webui/scheduler.json"
RUNS = ROOT / "_debug/runs.json"
REVIEW_RC = 79
ALREADY_RECORDED_RC = 80
INTENT_ACTIONS = frozenset({
    "go_training", "event_reward_continue", "reward_receipt_close", "reward1", "reward2",
    "factor_acquire_confirm", "factor_acquire_select",
})


def active_start():
    """正式启动写下的本地时间。接管旧局时 started_at 为空。"""
    if not os.environ.get("MAAUMA_CONNECTION_JOB") or not os.environ.get("MAAUMA_LOADING_ADDRESS"):
        return None
    try:
        tasks = json.loads(SCHEDULE.read_text(encoding="utf8"))["tasks"]
        train, = [t for t in tasks if t["id"] == "train"]
        if (train["phase"] == "settle" and train["inflight"] is True
                and train["tp_start_confirmed"] is True):
            return datetime.strptime(train["started_at"], "%Y-%m-%d %H:%M:%S").astimezone().isoformat()
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def panel_directory(directory, job, address):
    scope = hashlib.sha256(json.dumps([address, job]).encode()).hexdigest()
    return directory / "train-settle" / scope


def checkpoint_path(directory, job):
    # Key by job so even a changed device cannot restart the same job.
    scope = hashlib.sha256(job.encode()).hexdigest()
    return directory / "train-settle-checkpoints" / scope / "checkpoint.json"


def open_checkpoint(path, job, address, started_at):
    from task_click_chain import _write_journal

    path.parent.parent.mkdir(parents=True, exist_ok=True)
    path.parent.mkdir()  # Only the original execution can reserve this checkpoint.
    state = dict(owner=job, address=address, started_at=started_at,
                 opened_at=datetime.now().astimezone().isoformat(), intents=[])
    _write_journal(path, state)
    return state


def checkpoint_unchanged(path, state):
    return json.loads(path.read_text(encoding="utf8")) == state


def save_intent(path, state, action, point, data):
    from task_click_chain import _write_journal

    if not checkpoint_unchanged(path, state):
        raise ValueError("原育成检查点已变化")
    digest = hashlib.sha256(data).hexdigest()
    if any(item["action"] == action and item["frame_sha256"] == digest for item in state["intents"]):
        raise ValueError("本帧已有同一输入意图，结果待核")
    image = path.parent / (digest + ".png")
    if not image.exists():
        with image.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    if image.read_bytes() != data:
        raise OSError("输入意图原图摘要不一致")
    intent = dict(action=action, frame_sha256=digest, point=list(point),
                  intended_at=datetime.now().astimezone().isoformat())
    updated = dict(state, intents=[*state["intents"], intent])
    _write_journal(path, updated)
    return updated


def read_checkpoint(directory, job, address, started_at, *, checkpoint_sha256=None):
    path = checkpoint_path(directory, job)
    data = path.read_bytes()
    if checkpoint_sha256 is not None and hashlib.sha256(data).hexdigest() != checkpoint_sha256:
        raise ValueError("原育成检查点摘要已变化")
    state = json.loads(data)
    if (state["owner"], state["address"], state["started_at"]) != (job, address, started_at):
        raise ValueError("育成检查点与原任务、设备或启动时间不一致")
    intents = state["intents"]
    if not isinstance(intents, list):
        raise ValueError("育成输入意图结构异常")
    previous = instant(state["opened_at"])
    seen = set()
    for intent in intents:
        action, digest, point = intent["action"], intent["frame_sha256"], intent["point"]
        at = instant(intent["intended_at"])
        if (not isinstance(action, str) or action not in INTENT_ACTIONS
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or not isinstance(point, list) or len(point) != 2
                or not all(type(n) is int for n in point) or not (0 <= point[0] < 720 and 0 <= point[1] < 1280)
                or at < previous or (action, digest) in seen):
            raise ValueError("育成输入意图与原检查点不匹配")
        if hashlib.sha256((path.parent / (digest + ".png")).read_bytes()).hexdigest() != digest:
            raise ValueError("育成输入意图的原图摘要不匹配")
        seen.add((action, digest))
        previous = at
    return state


def save_panel(directory, data, started_at, timer, button):
    """在本次前往培育输入之前保存同帧识别值和原图。"""
    from task_click_chain import _write_journal

    job = os.environ["MAAUMA_CONNECTION_JOB"]
    address = os.environ["MAAUMA_LOADING_ADDRESS"]
    directory = panel_directory(directory, job, address)
    digest = hashlib.sha256(data).hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    image = directory / (digest + ".png")
    if not image.exists():
        with image.open("xb") as f:
            f.write(data)
    if hashlib.sha256(image.read_bytes()).hexdigest() != digest:
        raise OSError("面板原图摘要不一致")
    path = directory / (digest + ".json")
    _write_journal(path, dict(stage="zero_panel_before_go", owner=job, address=address,
                              started_at=started_at, observed_at=datetime.now().astimezone().isoformat(),
                              frame_sha256=digest, timer=timer, button=button))
    return path


def instant(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("留档时间缺少时区")
    return stamp


def completed(rows, start, observed):
    if start >= observed:
        raise ValueError("启动和观察时间顺序异常")
    matches = [row for row in rows if row.get("ok") is True and row.get("started_at")
               and instant(row["started_at"]) == start]
    if len(matches) != 1:
        raise ValueError(f"同一启动时间的成功记录有 {len(matches)} 条")
    row = matches[0]
    end = instant(row["settled_at"])
    if (not observed < end <= instant(row["ts"]) or row.get("tp_spent_evidence") != "confirmed_start"
            or type(row.get("score")) is not int or row["score"] <= 0 or row.get("fail_reason")):
        raise ValueError("成功记录缺少后继时间、正式启动凭据或评价分")
    return row


def parse_training_timer(text: str) -> int | None:
    """Return seconds only for one unambiguous valid OCR timer."""
    norm = text.replace("：", ":").replace(" ", "")
    timers = re.findall(r"(?<!\d)(\d{1,2}):(\d{2}):(\d{2})(?!\d)", norm)
    if len(timers) != 1:
        return None
    h, m, s = map(int, timers[0])
    return h * 3600 + m * 60 + s if m < 60 and s < 60 else None


def read_runs(path):
    rows = json.loads(path.read_text(encoding="utf8"))
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("育成留档结构异常")
    return rows


def read_panel(path):
    checkpoint = json.loads(path.read_text(encoding="utf8"))
    digest = hashlib.sha256(path.with_suffix(".png").read_bytes()).hexdigest()
    if (checkpoint["stage"] != "zero_panel_before_go" or not checkpoint["owner"]
            or not checkpoint["address"] or digest != checkpoint["frame_sha256"]
            or path.stem != digest):
        raise ValueError("面板凭据或原图摘要不匹配")

    def inside(block, x0, y0, x1, y1):
        x, y, w, h = block["box"]
        return (block["score"] >= .7 and w > 0 and h > 0
                and x0 <= x + w // 2 <= x1 and y0 <= y + h // 2 <= y1)

    timer = checkpoint["timer"]
    button = checkpoint["button"]
    if (not isinstance(timer, list) or not all(inside(b, 325, 680, 650, 770) for b in timer)
            or sum(b["text"] == "剩餘時間" and inside(b, 325, 680, 440, 770) for b in timer) != 1
            or parse_training_timer("".join(b["text"] for b in timer)) != 0
            or button["text"] != "前往培育" or not inside(button, 380, 750, 680, 900)):
        raise ValueError("零倒计时或前往培育按钮凭据不完整")
    return checkpoint


def reconnected_receipt(directory, job, address, started_at, *, since=None, until=None,
                        checkpoint_sha256=None, runs_path=None):
    """由原设备的重登回执和本 job 唯一面板定位正式留档。全程只读。"""
    from connection_recovery import intent_path

    if not all(isinstance(s, str) and s for s in (job, address, started_at)):
        raise ValueError("缺少原任务、设备或启动时间")
    journal = intent_path(address)
    with journal.open(encoding="utf8") as stream:
        state = json.load(stream)
        home_at = datetime.fromtimestamp(os.fstat(stream.fileno()).st_mtime).astimezone()
    if state["phase"] != "home" or state["owner"] != job:
        raise ValueError("原任务重登未确认")
    checkpoint = read_checkpoint(directory, job, address, started_at, checkpoint_sha256=checkpoint_sha256)
    start = instant(started_at)
    opened = instant(checkpoint["opened_at"])
    intents = checkpoint["intents"]
    if not intents:
        raise ValueError("重登前没有本次育成输入意图")
    last_intent_at = instant(intents[-1]["intended_at"])
    if not start <= opened <= last_intent_at <= home_at:
        raise ValueError("育成启动、输入意图和重登回执时间顺序异常")
    if (since is not None and opened < since) or (until is not None and home_at > until):
        raise ValueError("育成检查点与重登回执不在原任务执行窗口内")
    path, = panel_directory(directory, job, address).glob("*.json")
    panel = read_panel(path)
    observed = instant(panel["observed_at"])
    if ((panel["owner"], panel["address"], panel["started_at"]) != (job, address, started_at)
            or observed < opened):
        raise ValueError("面板与原任务交接不一致")
    go, = [item for item in intents if item["action"] == "go_training"]
    x, y, w, h = panel["button"]["box"]
    intended = instant(go["intended_at"])
    if (go["frame_sha256"] != panel["frame_sha256"]
            or go["point"] != [int(x + w // 2), int(y + h // 2)]
            or not start < observed <= intended <= home_at):
        raise ValueError("前往培育意图与原面板不匹配")
    rows = read_runs(runs_path if runs_path is not None else RUNS)
    row = completed(rows, start, last_intent_at)
    if checkpoint_sha256 is not None:
        if (row.get("owner"), row.get("address")) != (job, address):
            raise ValueError("正式回执缺少原任务或设备身份，或与原绑定冲突")
        if any(other is not row and other.get("ok") is True and other.get("owner") == job for other in rows):
            raise ValueError("原任务有多条成功回执")
    elif row.get("owner", job) != job or row.get("address", address) != address:
        raise ValueError("正式回执与原任务或设备冲突")
    if instant(row["ts"]) > (until or datetime.now().astimezone()):
        raise ValueError("回执晚于本次核验")
    return row


def _remember_pending_checkpoint(task, last, job, dispatched_at, directory):
    """Save the original checkpoint identity without treating it as a settlement receipt."""
    address = last.get("train_settle_address")
    if ("train_settle_binding" in task or not job or last.get("job_id") != job
            or not address or dispatched_at is None or task.get("tp_start_confirmed") is not True):
        return
    try:
        started_at = datetime.strptime(task["started_at"], "%Y-%m-%d %H:%M:%S").astimezone().isoformat()
        data = checkpoint_path(directory, job).read_bytes()
        checkpoint = json.loads(data)
        if ((checkpoint["owner"], checkpoint["address"], checkpoint["started_at"])
                != (job, address, started_at)
                or instant(checkpoint["opened_at"]) < dispatched_at.astimezone()):
            return
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        return
    task["train_settle_binding"] = dict(job_id=job, address=address, started_at=started_at,
                                       checkpoint_sha256=hashlib.sha256(data).hexdigest())


def _mark_already_recorded(task, job, row):
    task.pop("train_settle_binding", None)
    # 不带 user_armed：核销的是既有的那局结算，不该改写用户给的授权
    task.update(inflight=False, phase="start", next_run=None, settle_due=None, settle_only=True,
                consecutive_failures=0)
    task["last_result"] = dict(ok=True, status="already_recorded", job_id=job,
                               started_at=row["started_at"], settled_at=row["settled_at"], score=row["score"])


def finish_pending_train(task, directory, now, *, dispatched_at=None, receipt_at=None):
    """Consume a persisted binding using the same read-only proof as rc80."""
    binding = task["train_settle_binding"]
    pending = task["last_result"]
    job, address = binding["job_id"], binding["address"]
    started_at, digest = binding["started_at"], binding["checkpoint_sha256"]
    if (task.get("phase") != "settle" or task.get("tp_start_confirmed") is not True
            or pending["status"] != "connection_pending" or pending["ok"] is not False
            or pending["job_id"] != job or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("缺少可核实的原育成待核绑定")
    start = datetime.strptime(task["started_at"], "%Y-%m-%d %H:%M:%S").astimezone()
    if started_at != start.isoformat():
        raise ValueError("已保存的育成启动时间与原任务不一致")
    # 原检查点已随待核绑定持久化。冷启动只读核销，回执可以晚到。
    since = dispatched_at.astimezone() if dispatched_at is not None else None
    row = reconnected_receipt(directory, job, address, started_at, since=since, until=receipt_at or now,
                              checkpoint_sha256=digest, runs_path=directory / "runs.json")
    _mark_already_recorded(task, job, row)


def finish_reconnected_train(task, last, job, dispatched_at, directory):
    """调度锁内消费育成专属回执。返回 True 表示此结果已处理。"""
    phase = last.get("error_phase")
    rc = last.get("script_rc")
    bound = "train_settle_binding" in task
    if not bound and (last.get("stopped") or (
            phase != "connection_pending" and rc not in (REVIEW_RC, ALREADY_RECORDED_RC))):
        return False
    address = last.get("train_settle_address")
    try:
        parent_home = "已重登主页；原执行器已退出，保留原任务待核"
        detail = last.get("recovery_error")
        parent_recovered = (phase == "connection_pending" and rc == REVIEW_RC
                            and (detail if detail is not None else last.get("error")) == parent_home)
        child_recovered = rc == ALREADY_RECORDED_RC and phase is None
        if (not (parent_recovered or child_recovered) or last.get("ok") is not False
                or last.get("stopped") is not False or last.get("maintenance")
                or not job or last.get("job_id") != job or dispatched_at is None
                or task.get("phase") != "settle" or task.get("inflight") is not True
                or task.get("tp_start_confirmed") is not True):
            raise ValueError("缺少原结算任务已重登的执行回执")
        until = datetime.fromtimestamp(last["ts"]).astimezone()
        if bound:
            binding = task["train_settle_binding"]
            if (binding["job_id"], binding["address"]) != (job, address):
                raise ValueError("执行回执与原育成待核绑定冲突")
            now = datetime.now().astimezone()
            if until > now:
                raise ValueError("执行回执晚于当前时间")
            finish_pending_train(task, directory, now, dispatched_at=dispatched_at, receipt_at=until)
            return True
        start = datetime.strptime(task["started_at"], "%Y-%m-%d %H:%M:%S").astimezone()
        row = reconnected_receipt(directory, job, address, start.isoformat(),
                                  since=dispatched_at.astimezone(), until=until)
    except (OSError, KeyError, TypeError, ValueError, OverflowError) as exc:
        if not bound:
            _remember_pending_checkpoint(task, last, job, dispatched_at, directory)
            task["last_result"] = dict(ok=False, status="connection_pending", job_id=job, reason=str(exc))
        task["inflight"] = True
        task["next_run"] = None
        task["consecutive_failures"] = max(int(task.get("consecutive_failures") or 0),
                                           int(task.get("max_retries") or 0) + 1)
    else:
        _mark_already_recorded(task, job, row)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--failed-at", help="原失败记录的完整 ts（含时区）")
    group.add_argument("--checkpoint", type=Path, help="正式结算保存的零倒计时面板凭据")
    parser.add_argument("--runs", type=Path, default=RUNS, help="只读育成留档")
    args = parser.parse_args(argv)
    try:
        rows = read_runs(args.runs)
        if args.checkpoint:
            checkpoint = read_panel(args.checkpoint)
            start, observed = instant(checkpoint["started_at"]), instant(checkpoint["observed_at"])
        else:
            observed = instant(args.failed_at)
            original, = [r for r in rows if instant(r["ts"]) == observed]
            if original.get("ok") is not False or original["settled_at"] is not None:
                raise ValueError("指定时间没有唯一的未完成结算")
            start = instant(original["started_at"])
        row = completed(rows, start, observed)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(f"尚未证明同局已结算：{exc}")
        return REVIEW_RC
    print(f"同局已结算 started_at={row['started_at']} settled_at={row['settled_at']} score={row['score']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
