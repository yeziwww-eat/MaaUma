"""720×1280 fixed-click segments with OCR checkpoints and loading pauses."""

import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from game_loading import GameLoadingTimeout
from task_input_gate import TaskLoadingCancelled, TaskLoadingTimeout


def write_json_atomic(path, data, *, exclusive=False):
    """把 data 以 JSON 原子落到 path：同目录临时文件 → flush → fsync → 发布。

    exclusive=True 用硬链接发布，path 已存在则 FileExistsError 且绝不改原文件（认领类日志
    靠它保证只有一个主人）；默认走替换。fsync 必须先于发布，否则崩在中间会留下半截文件。
    """
    file = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                              prefix=f".{path.name}.", delete=False)
    temp = Path(file.name)
    try:
        with file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        if exclusive:
            os.link(temp, path)
        else:
            temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


# 旧名保留：四十多个模块仍按 `from task_click_chain import _write_journal` 导入，签名与语义不变。
_write_journal = write_json_atomic


def run_click_chain(nav, *, task_id, start_check, segments, checkpoint, recover,
                    restart_home, journal, guard, wait_ready=None, after_relogin=None):
    """Run (name, taps, checkpoint_id) segments; recovery only navigates, never replays spending."""
    plan = hashlib.sha256(json.dumps(segments, allow_nan=False).encode()).hexdigest()
    had_journal = True
    try:
        state = json.loads(journal.read_text(encoding="utf-8"))
    except FileNotFoundError:
        had_journal = False
        state = {"task_id": task_id, "plan": plan, "status": "new", "attempts": 0}
    else:
        if state["task_id"] != task_id or state["plan"] != plan:
            raise ValueError(f"Click-chain journal {journal} belongs to another task or plan")
        status = state["status"]
        if status not in ("new", "intent", "verified", "completed", "error"):
            raise ValueError(f"Click-chain journal {journal}: unknown status {status!r}")
        if status in ("new", "intent", "verified"):
            attempts = state["attempts"]
            if type(attempts) is not int or not 0 <= attempts <= 3:
                raise ValueError(f"Click-chain journal {journal}: invalid attempts {attempts!r}")
        if status in ("intent", "verified"):
            index = state["segment_index"]
            if type(index) is not int or not 0 <= index < len(segments):
                raise ValueError(f"Click-chain journal {journal}: invalid segment index {index!r}")
            name, _, checkpoint_id = segments[index]
            if (state["segment"], state["checkpoint_id"]) != (name, checkpoint_id):
                raise ValueError(f"Click-chain journal {journal}: segment or checkpoint does not match plan")

    def save(status, **fields):
        state.update(status=status, **fields)
        _write_journal(journal, state)

    # 一次输入内 guard 只求值一次：空列表 = 尚未求值。
    # 原来「wait_loading→tap→verify」一条链上要连评 3 次，等于同一瞬间问 3 遍同一件事。
    guard_passed_cache = []

    def guard_passed():
        if not guard_passed_cache:
            if guard() is False:
                return False
            guard_passed_cache.append(True)
        return True

    def guarded_call(action, *args, **kwargs):
        if not guard_passed():
            raise RuntimeError(f"Click-chain guard rejected task {task_id!r}")
        return action(*args, **kwargs)

    def wait_loading():
        if wait_ready is not None:
            guarded_call(wait_ready)
            # 许可会阻塞等父任务，期间被关掉的任务必须在真正输入前重读一次 guard。
            guard_passed_cache.clear()

    def fail(reason, **fields):
        save("error", error=reason, **fields)
        guarded_call(restart_home)
        return {**state, "status": "failed"}

    def verify(checkpoint_id, observe, *, fresh=True):
        """fresh: 本次是否需要自己再等一次加载。

        段内最后一个 tap 刚刚等过（含 wait_ready 与点击后的画面轮询），紧邻着再等一次
        加载只是把同一个许可重问一遍，因此调用方用 fresh=False 跳过。
        """
        while state["attempts"] < 3:
            if fresh:
                wait_loading()
            fresh = True
            if guarded_call(observe):
                return True
            from connection_recovery import child_checkpoint, REVIEW_RC
            def still_owned():
                if not guard_passed():
                    return False
                try:
                    return json.loads(journal.read_text(encoding="utf8")) == state
                except FileNotFoundError:
                    return state["status"] == "new" and not had_journal

            if child_checkpoint(still_owned):
                # 仍在 verify 内，仅重读原后继；绝不回到本段 tap 循环。
                if not still_owned():
                    raise SystemExit(REVIEW_RC)
                if after_relogin is not None and checkpoint_id != "start":
                    guarded_call(after_relogin)
                wait_loading()
                if guarded_call(observe):
                    return True
                print(f"重登后原检查点 {checkpoint_id} 未获证实，保留原意图", flush=True)
                raise SystemExit(REVIEW_RC)
            attempt = state["attempts"] + 1
            save(state["status"], attempts=attempt, checkpoint_id=checkpoint_id)
            if attempt == 3:
                return False
            guarded_call(recover, checkpoint_id, attempt)
        return False

    def execute():
        status = state["status"]
        if status == "completed":
            return state
        if status == "error":
            return {**state, "status": "failed"}
        index = 0
        if status == "new":
            if not verify("start", start_check):
                return fail("start_check_mismatch")
        else:
            index = state["segment_index"]
            if status == "verified":
                index += 1
                if index < len(segments):
                    if not verify(state["checkpoint_id"],
                                  lambda: checkpoint(state["checkpoint_id"])):
                        return fail("checkpoint_mismatch")

        for pos in range(index, len(segments)):
            name, taps, checkpoint_id = segments[pos]
            dispatched = False
            if state["status"] != "intent":
                # 段首这一次 wait_loading 同时充当首个 tap 的门：同一段内不再重复问一遍。
                wait_loading()
                save("intent", segment_index=pos, segment=name,
                     checkpoint_id=checkpoint_id, attempts=0)
                for seq, (x, y, wait) in enumerate(taps):
                    if seq:
                        wait_loading()
                    if guarded_call(nav.tap, x, y, wait=wait) is False:
                        raise RuntimeError(f"Click-chain tap failed in {name!r} at ({x}, {y})")
                dispatched = bool(taps)
            # 刚刚点过（含点击后的画面轮询）就不必再等一次加载；
            # 续跑 intent 时本进程还没等过，由 verify 自己等。
            if not verify(checkpoint_id, lambda: checkpoint(checkpoint_id), fresh=not dispatched):
                return fail("checkpoint_mismatch")
            save("verified", attempts=0)

        save("completed")
        return state

    try:
        return execute()
    except (TaskLoadingTimeout, TaskLoadingCancelled) as exc:
        save("error", error=exc.error_phase, error_phase=exc.error_phase)
        raise
    except GameLoadingTimeout as exc:
        fields = dict(error_phase="loading_timeout", loading_evidence=exc.evidence,
                      loading_elapsed=exc.elapsed)
        if os.environ.get("MAAUMA_LOADING_PARENT_RECOVERY") == "1":
            save("error", error="loading_timeout", **fields)
            raise
        return fail("loading_timeout", **fields)
