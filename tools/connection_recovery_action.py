"""Durable, at-most-once native input for the original connection recovery."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time

from task_click_chain import _write_journal
from task_input_gate import require_input_window, wait_ready

PHASES = ("return_intent", "start_intent")
SIZE = [720, 1280]
TOKEN = re.compile(r"[0-9a-f]{32}")
DIGEST = re.compile(r"[0-9a-f]{64}")


def journal_path(root, address):
    device = hashlib.sha256(address.encode()).hexdigest()[:16]
    return Path(root) / "_debug/loading/connection" / device / "intent.json"


def paths(journal, owner, phase):
    request = hashlib.sha256(owner.encode()).hexdigest()
    directory = journal.parent / "dispatch"
    return (directory / f"{request}-{phase}.claim.json",
            directory / f"{request}-{phase}.receipt.json")


def read(path):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return None


def positive_pid(value):
    return type(value) is int and value > 0


def ordered_times(*values):
    return (all(type(t) in (float, int) and 0 < t <= 1e12 and math.isfinite(t) for t in values)
            and all(left <= right for left, right in zip(values, values[1:])))


def matches(action, owner, address, phase, action_id, point):
    return (isinstance(action, dict)
            and (action.get("owner"), action.get("address"), action.get("phase"),
                 action.get("action_id"), action.get("point"), action.get("frame_size"))
            == (owner, address, phase, action_id, point, SIZE)
            and isinstance(action.get("frame"), str) and bool(action["frame"])
            and isinstance(action.get("frame_sha256"), str) and DIGEST.fullmatch(action["frame_sha256"])
            and isinstance(action.get("session"), str) and TOKEN.fullmatch(action["session"])
            and positive_pid(action.get("native_pid"))
            and ordered_times(action.get("captured_at"), action.get("intent_at"))
            and 0 <= point[0] < SIZE[0] and 0 <= point[1] < SIZE[1])


def valid_receipt(receipt, action):
    if not isinstance(receipt, dict) or receipt.get("binding") != action:
        return False
    state = receipt.get("succeeded")
    pid = receipt.get("native_pid")
    job = receipt.get("job_id")
    return (receipt.get("action_id") == action["action_id"] and receipt.get("point") == action["point"]
            and positive_pid(pid) and pid == action["native_pid"]
            and type(job) is int and job > 0 and (type(state) is bool or state is None)
            and ordered_times(action["intent_at"], receipt.get("before_post_at"),
                              receipt.get("post_returned_at"), receipt.get("finished_at"))
            and receipt["before_post_at"] < action["captured_at"] + 30)


def saved_receipt(journal, action):
    claim, result = paths(journal, action["owner"], action["phase"])
    if read(claim) != action:
        return None
    receipt = read(result)
    return receipt if valid_receipt(receipt, action) else None


def intent_matches(journal, action):
    state = read(journal)
    return (isinstance(state, dict)
            and state.get("action") == action
            and (state.get("owner"), state.get("phase"), state.get("frame_sha256"))
            == (action["owner"], action["phase"], action["frame_sha256"])
            and state.get("acknowledged") is False)


def frame_matches(journal, action, ctrl):
    from io import BytesIO
    from PIL import Image

    frame = Path(action["frame"]).resolve()
    image = getattr(ctrl, "cached_image", None)
    if (frame.name != "frame.png" or frame.parent.parent != journal.parent.resolve()
            or getattr(image, "shape", ())[:2] != (SIZE[1], SIZE[0])):
        return False
    data = frame.read_bytes()
    if hashlib.sha256(data).hexdigest() != action["frame_sha256"]:
        return False
    with Image.open(BytesIO(data)) as screenshot:
        return list(screenshot.size) == SIZE


def receive(root, ctrl, point, action_id):
    owner = os.environ.get("MAAUMA_RECOVERY_OWNER")
    address = os.environ.get("MAAUMA_RECOVERY_ADDRESS")
    session = os.environ.get("MAAUMA_RECOVERY_SESSION")
    source = getattr(ctrl, "_maauma_bound_source", None)
    if (not owner or not address or not session or not TOKEN.fullmatch(action_id)
            or not isinstance(source, tuple) or len(source) != 2 or source[1] != address
            or not os.environ.get("MAAUMA_LOADING_URL") or not os.environ.get("MAAUMA_LOADING_KEY")):
        raise ValueError("缺少原任务恢复许可或设备绑定")

    journal = journal_path(root, address)

    def readback():
        for phase in PHASES:
            claim, _ = paths(journal, owner, phase)
            action = read(claim)
            if matches(action, owner, address, phase, action_id, point):
                return dict(ok=True, native=saved_receipt(journal, action))
        return None

    if not wait_ready(recovery=(owner, address)):
        raise RuntimeError("恢复输入许可未获确认")
    prior = readback()
    if prior is not None:
        return prior

    state = read(journal)
    action = state.get("action") if isinstance(state, dict) else None
    phase = state.get("phase") if isinstance(state, dict) else None
    if (phase not in PHASES or not matches(action, owner, address, phase, action_id, point)
            or action["session"] != session or action["native_pid"] != os.getpid()
            or not intent_matches(journal, action) or not frame_matches(journal, action, ctrl)):
        raise ValueError("恢复输入缺少匹配的持久原意图或坐标帧")

    claim, result = paths(journal, owner, phase)
    claim.parent.mkdir(exist_ok=True)
    require_input_window(action["intent_at"], action["captured_at"] + 30)
    try:
        _write_journal(claim, action, exclusive=True)
    except FileExistsError:
        prior = readback()
        if prior is None:
            raise ValueError("原请求恢复阶段已被占用")
        return prior

    if (not wait_ready(recovery=(owner, address)) or not intent_matches(journal, action)
            or not frame_matches(journal, action, ctrl)):
        raise RuntimeError("占用后恢复输入许可、原意图或坐标帧变化")
    require_input_window(action["intent_at"], action["captured_at"] + 30)
    before = time.time()
    if not action["intent_at"] <= before < action["captured_at"] + 30:
        raise ValueError("断线恢复证据已过期")
    job = ctrl.post_click(*point)
    posted = time.time()
    job.wait()
    status = job.status
    receipt = dict(binding=action, action_id=action_id, point=point, job_id=job.job_id,
                   native_pid=os.getpid(), before_post_at=before, post_returned_at=posted,
                   finished_at=time.time(), succeeded=status.succeeded if status.done else None)
    if not valid_receipt(receipt, action):
        raise ValueError("原生恢复回执身份或时间不符")
    _write_journal(result, receipt)
    return dict(ok=True, native=receipt)
