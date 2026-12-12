"""父 Engine 租约内的闲置断线恢复。业务调用方始终持有原任务与游标。"""
from contextlib import ExitStack
from datetime import datetime, timezone
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import shutil
import time
from uuid import uuid4

import connection_recovery_action as native_action
from daily_home_start import verify_home_start
from story_catalog_ocr import REGIONS, MODAL_ROI, line_text
from story_dialogs import identify_dialog
from task_input_gate import wait_ready


class UnresolvedConnection(RuntimeError):
    pass


REVIEW_RC = 79
TITLE_PROMPT = (174, 1092, 375, 65)
TITLE_ACCOUNT = (13, 33, 295, 39)


def return_button(frame, read):
    # 先用既有三个独立模板过滤普通加载、背景和其他确认窗，再核全句与唯一按钮。
    if identify_dialog(frame) != "connection_error":
        return None
    for roi, expected in ((MODAL_ROI, "連線錯誤"),
                          (REGIONS["connection_message"], "由於一段時間沒有操作,"),
                          ((215, 626, 290, 32), "或網路連線出現錯誤,"),
                          ((215, 657, 290, 34), "將返回遊戲標題畫面。"),
                          (REGIONS["return_title"], "返回標題")):
        blocks = read(frame, roi, scale=4)
        if line_text(blocks, roi) != expected:
            raise UnresolvedConnection("疑似連線錯誤，完整原文未核实")
    if len(blocks) != 1:
        raise UnresolvedConnection("返回標題按钮框不唯一")
    return blocks[0]


def is_title(frame, read):
    try:
        return (line_text(read(frame, TITLE_PROMPT, scale=3), TITLE_PROMPT) == "TAPTOSTART"
                and line_text(read(frame, TITLE_ACCOUNT, scale=3), TITLE_ACCOUNT)
                == "訓練員ID:點擊此處顯示")
    except ValueError:
        return False


def record_diagnostic(root, event, **data):
    from task_click_chain import _write_journal

    directory = root / "_debug/loading/connection-observability"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        _write_journal(directory / f"{event}-{uuid4().hex}.json", dict(event=event, **data))
    except OSError:
        # This output is independent of the recovery intent and original loading logs.
        pass


def diagnostic_frame_sha256(frame):
    if frame is None:
        return None
    try:
        return hashlib.sha256(Path(frame).read_bytes()).hexdigest()
    except OSError:
        return None


def _saved_login(journal, state, owner, address, point):
    action = state.get("action")
    if (state["owner"] != owner or state["phase"] != "start_intent"
            or state.get("acknowledged") is not True or not isinstance(action, dict)
            or action.get("frame_sha256") != state.get("frame_sha256")):
        return None
    action_id = action.get("action_id")
    if (not isinstance(action_id, str) or not native_action.TOKEN.fullmatch(action_id)
            or not native_action.matches(action, owner, address, "start_intent", action_id, list(point))
            or any(type(value) is not int for value in action["point"])):
        return None
    receipt = native_action.saved_receipt(journal, action)
    return receipt if receipt is not None and receipt["succeeded"] is True else None


def recover(nav, directory, *, owner, guard, tap_once, timeout=90, sleep=time.sleep,
            on_event=None, observation_shot=None, receiver=None):
    """仅返回已核实主页或未命中。派发结果未知时保留意图，绝不回退重发。"""
    from nav_lib import LOGIN_TAP_TO_START, wait_title_home
    from task_click_chain import _write_journal

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    journal = directory / "intent.json"
    try:
        state = json.loads(journal.read_text(encoding="utf8"))
        if state["phase"] not in ("return_intent", "start_intent", "home"):
            raise UnresolvedConnection("恢复日志阶段未知")
    except FileNotFoundError:
        state = None

    def require_permission():
        if guard() is False:
            raise UnresolvedConnection("原任务输入许可已撤销")

    # frame_matches 要求 frame 是 journal 同目录的下一层子目录里的 frame.png，必须是目录；
    # TemporaryDirectory 的子目录恒 0o700，沙箱里写不进也删不掉。改用普通 mkdir 的 uuid 目录，
    # 退出只 rmtree（忽略错误，不吞业务异常）。
    with ExitStack() as frames:
        frame_dir = directory / f"frame-{uuid4().hex}"
        frame_dir.mkdir()
        frames.callback(shutil.rmtree, frame_dir, True)
        frame = frame_dir / "frame.png"

        capture_frame = nav.shot if observation_shot is None else observation_shot
        captured_at = None
        captured_digest = None
        passive_title_seen = False
        action_confirmed = receiver is None
        login_receipt = None

        def capture():
            nonlocal captured_at, captured_digest
            require_permission()
            observed = time.monotonic()
            captured_at = time.time()
            if capture_frame(str(frame)) is not True:
                raise OSError("断线检查截图失败")
            if receiver is not None:
                captured_digest = hashlib.sha256(frame.read_bytes()).hexdigest()
            return observed

        def dispatch(point, phase, observed):
            nonlocal state, action_confirmed, login_receipt
            require_permission()
            frame_sha256 = hashlib.sha256(frame.read_bytes()).hexdigest()
            state = dict(owner=owner, phase=phase, frame_sha256=frame_sha256)
            if receiver is not None:
                if frame_sha256 != captured_digest:
                    raise UnresolvedConnection("识别期间原坐标帧变化")
                claim, _ = native_action.paths(journal, owner, phase)
                if claim.exists():
                    raise UnresolvedConnection("原请求的恢复阶段已有一次性占用")
                action = dict(receiver, owner=owner, phase=phase, action_id=uuid4().hex,
                              point=list(point), frame_size=native_action.SIZE, frame_sha256=frame_sha256,
                              frame=str(frame.resolve()), captured_at=captured_at, intent_at=time.time())
                state.update(action=action, acknowledged=False)
            _write_journal(journal, state)
            require_permission()
            if time.monotonic() - observed >= 30:
                raise UnresolvedConnection("断线恢复证据已过期")
            if receiver is None:
                tap_once(*point)
                return

            action_confirmed = False
            reply = tap_once(*point, action_id=action["action_id"])
            response = reply if isinstance(reply, dict) else {}
            receipt = response.get("native")
            if (response.get("ok") is not True or not native_action.valid_receipt(receipt, action)
                    or native_action.saved_receipt(journal, action) != receipt):
                receipt = None
            action_confirmed = receipt is not None and receipt["succeeded"] is True
            if action_confirmed:
                state = dict(state, acknowledged=True)
                _write_journal(journal, state)
                if phase == "start_intent":
                    login_receipt = receipt
            if on_event is not None:
                transport_ok = response.get("ok")
                on_event("action", owner=owner, parent_pid=os.getpid(), phase=phase,
                         action_id=action["action_id"], point=list(point), captured_at=captured_at,
                         intent_at=action["intent_at"], frame_sha256=frame_sha256,
                         transport_ok=transport_ok if type(transport_ok) is bool else None,
                         native=receipt)

        observed = capture()
        pending = state is not None and state["phase"] != "home"
        if not pending:
            if receiver is not None and state is not None and state["owner"] == owner:
                if verify_home_start(frame, nav.ocr_saved_frame):
                    return False
                raise UnresolvedConnection("原请求已完成断线恢复，保留当前现场")
            button = return_button(frame, nav.ocr_saved_frame)
            if button is None:
                return False
            x, y, w, h = button["box"]
            dispatch((round(x + w/2), round(y + h/2)), "return_intent", observed)
        elif state["owner"] != owner:
            if not verify_home_start(frame, nav.ocr_saved_frame):
                raise UnresolvedConnection("上一任务的返回标题回执未核实")
            require_permission()
            return False
        elif receiver is not None:
            login_receipt = _saved_login(journal, state, owner, receiver["address"], LOGIN_TAP_TO_START)

        use_initial_frame = login_receipt is not None

        def observe(started):
            nonlocal observed, passive_title_seen, use_initial_frame
            if use_initial_frame:
                use_initial_frame = False
            else:
                observed = capture()
            if verify_home_start(frame, nav.ocr_saved_frame):
                return "home"
            if not started and is_title(frame, nav.ocr_saved_frame):
                if action_confirmed:
                    return "title"
                if on_event is not None and not passive_title_seen:
                    passive_title_seen = True
                    on_event("passive_title", owner=owner, captured_at=captured_at,
                             frame_sha256=diagnostic_frame_sha256(frame))
            return "wait"

        def start():
            dispatch(LOGIN_TAP_TO_START, "start_intent", observed)

        if not wait_title_home(observe, start, timeout, started=state["phase"] == "start_intent",
                               sleep=sleep):
            raise UnresolvedConnection("未核实重登主页，保留原任务和点击意图")
        require_permission()
        home_digest = None
        if login_receipt is not None or on_event is not None:
            home_digest = diagnostic_frame_sha256(frame)
        home_confirmed = receiver is None
        if login_receipt is not None:
            from daily_race_plan import game_day

            action = state["action"]
            evidence_matches = (
                home_digest == captured_digest
                and captured_digest != action["frame_sha256"]
                and native_action.read(journal) == state
                and native_action.saved_receipt(journal, action) == login_receipt
            )
            verified_at = time.time()
            times = (action["captured_at"], login_receipt["finished_at"], captured_at, verified_at)
            home_confirmed = (
                evidence_matches
                and native_action.ordered_times(*times)
                and len({game_day(datetime.fromtimestamp(value, timezone.utc)) for value in times}) == 1
                and time.monotonic() - observed < 30
            )
        else:
            verified_at = time.time()
        if home_confirmed:
            _write_journal(journal, dict(state, phase="home"))
        if on_event is not None:
            on_event("home", owner=owner, prior_phase=state["phase"], captured_at=captured_at,
                     frame_sha256=home_digest, verified_at=verified_at, acknowledged=home_confirmed)
        if not home_confirmed:
            raise UnresolvedConnection("仅被动核实主页，保留原动作证明状态")
        return True


def recover_owned(owner, address, guard, *, diagnostics=False, permit=None):
    import nav_lib as nav
    # 地址取自本任务加载监控。截图、前台包和输入使用同一份设备配置。
    from dataclasses import replace
    from device import load_runtime_config, resolve_mumu_address
    config = load_runtime_config(config=nav._navigation.get().config)
    if not address or resolve_mumu_address(config=config) != address:
        raise UnresolvedConnection("断线恢复设备与原任务不一致")
    directory = intent_path(address).parent
    config = replace(config, adb_address=address)
    with nav.configured_navigation(config), ExitStack() as observation:
        def permitted():
            guard()
            if nav.foreground_state()["kind"] != "game":
                raise UnresolvedConnection("断线恢复期间游戏离开前台")
            guard()

        guard()
        if permit is None:
            permit = (os.environ.get("MAAUMA_LOADING_URL"), os.environ.get("MAAUMA_LOADING_KEY"))
        if not all(permit):
            raise UnresolvedConnection("断线恢复缺少原任务加载许可")
        session = uuid4().hex
        recovery_env = dict(MAAUMA_RECOVERY_OWNER=owner, MAAUMA_RECOVERY_ADDRESS=address,
                            MAAUMA_RECOVERY_SESSION=session, MAAUMA_LOADING_URL=permit[0],
                            MAAUMA_LOADING_KEY=permit[1])
        token = nav._recovery_env.set(recovery_env)
        try:
            transport = nav.server()
        finally:
            nav._recovery_env.reset(token)
        if transport is None:
            raise UnresolvedConnection("断线恢复输入通道不可用")

        def tap_once(x, y, *, action_id=None):
            # 通道在取证前就绪。回执未知时只沿用原输入通道。
            command = f"tap {x} {y}"
            if action_id is not None:
                command += f" recovery:{action_id}"
            return transport.call(command)

        observation_open = False

        def shot(path):
            nonlocal observation_open
            if transport.dead and not observation_open:
                # 原通道已失效。相同配置的新会话仅用于截图和识别。
                observation.enter_context(nav.configured_navigation(config))
                observation_open = True
            return nav.shot(path)

        return recover(nav, directory, owner=owner, guard=permitted, tap_once=tap_once,
                       on_event=partial(record_diagnostic, nav.ROOT) if diagnostics else None,
                       observation_shot=shot,
                       receiver=dict(address=address, native_pid=transport.proc.pid, session=session))


def idle_words(text):
    return any(word in text for word in ("連線錯誤", "由於一段時間沒有操作", "網路連線出現錯誤"))


def child_has_pending():
    address = os.environ.get("MAAUMA_LOADING_ADDRESS")
    if not address or not os.environ.get("MAAUMA_CONNECTION_JOB"):
        return False
    try:
        return json.loads(intent_path(address).read_text(encoding="utf8"))["phase"] != "home"
    except FileNotFoundError:
        return False


def intent_path(address):
    from nav_lib import ROOT
    return native_action.journal_path(ROOT, address)


def child_frame_checkpoint(frame, guard):
    if not os.environ.get("MAAUMA_CONNECTION_JOB") or identify_dialog(frame) != "connection_error":
        return False
    if not child_checkpoint(guard):
        raise SystemExit(REVIEW_RC)
    return True


def child_checkpoint(guard=lambda: True):
    """普通 Engine 子进程同步暂停在原检查点。独立或受限研究会话没有此能力。"""
    owner = os.environ.get("MAAUMA_CONNECTION_JOB")
    if not owner:
        return False

    def permitted():
        if (not os.environ.get("MAAUMA_LOADING_URL") or not os.environ.get("MAAUMA_LOADING_KEY")
                or guard() is False):
            raise UnresolvedConnection("原检查点许可已撤销")
        wait_ready()
        if guard() is False:
            raise UnresolvedConnection("原检查点已变化")
    try:
        permitted()
        return recover_owned(owner, os.environ.get("MAAUMA_LOADING_ADDRESS"), permitted)
    except Exception as exc:
        print(f"断线检查停止：{exc}", flush=True)
        raise SystemExit(REVIEW_RC) from exc
