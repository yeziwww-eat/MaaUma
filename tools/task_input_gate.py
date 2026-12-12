"""Input permission from the Engine's per-task loading monitor."""

import hashlib
import json
import math
import os
import time
from http.client import HTTPException
from urllib import request
from urllib.parse import urlsplit


class TaskInputGateError(RuntimeError):
    pass


class TaskLoadingTimeout(TaskInputGateError):
    error_phase = "loading_timeout"


class TaskGameExited(TaskInputGateError):
    error_phase = "game_exit"


class TaskLoadingCancelled(TaskInputGateError):
    error_phase = "cancelled"


class _PermitResponse(request.HTTPErrorProcessor):
    def http_response(self, req, response):
        # Do not forward the task capability to a redirect destination.
        return response

    https_response = http_response


# 每次点击都要拿一次许可，opener 却每次 build 一遍（装载一串 handler）。
# 复用是安全的：`_PermitResponse` 只是挂在链上的一个无状态 handler，任务凭据是
# per-request 的 header（挂在 Request 上），不随 opener 复用而串。
# 键是 `request.build_opener` 本身：测试会 patch 它，换了实现就必须重建。
_OPENER = None
_OPENER_BUILD = None


def _opener():
    global _OPENER, _OPENER_BUILD
    if _OPENER is None or _OPENER_BUILD is not request.build_opener:
        _OPENER = request.build_opener(request.ProxyHandler({}), _PermitResponse())
        _OPENER_BUILD = request.build_opener
    return _OPENER


def recovery_scope(owner, address):
    return hashlib.sha256(json.dumps([owner, address], ensure_ascii=False).encode()).hexdigest()


def wait_ready(*, daily_job=None, recovery=None):
    url = os.environ.get("MAAUMA_LOADING_URL")
    if not url:
        return
    key = os.environ.get("MAAUMA_LOADING_KEY")
    if not key:
        raise TaskInputGateError("加载许可缺少 MAAUMA_LOADING_KEY")

    try:
        headers = {"X-MaaUma-Task": key}
        if daily_job is not None:
            headers["X-MaaUma-Daily-Job"] = daily_job
        if recovery is not None:
            headers["X-MaaUma-Recovery"] = recovery_scope(*recovery)
        req = request.Request(url, headers=headers, method="GET")
        # 605s 是给「整段加载」留的；真正的长等由父任务的 monitor 承担，
        # 许可只该在一次点击的时标内回来，超时就该当失败而不是把脚本挂在 HTTP 上。
        with _opener().open(req, timeout=60) as response:
            status = response.status
            if status == 403:
                raise TaskInputGateError("加载许可被拒绝（HTTP 403）")
            if not (200 <= status < 300 or status == 409):
                raise TaskInputGateError(f"加载许可返回意外 HTTP 状态 {status}")
            raw = response.read()
    except (OSError, HTTPException, ValueError) as exc:
        raise TaskInputGateError("加载许可请求失败") from exc

    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise TaskInputGateError(f"加载许可响应不是有效 JSON（HTTP {status}）") from exc
    if not isinstance(payload, dict):
        raise TaskInputGateError(f"加载许可响应应为 JSON 对象（HTTP {status}）")

    if status == 409:
        phase = payload.get("error_phase")
        if phase == "loading_timeout":
            raise TaskLoadingTimeout("父任务加载监控超时（loading_timeout）")
        if phase == "game_exit":
            raise TaskGameExited("父任务检测到游戏退出（game_exit）")
        if phase == "cancelled":
            raise TaskLoadingCancelled("父任务已取消（cancelled）")
        raise TaskInputGateError(f"加载许可 HTTP 409 的 error_phase 无效：{phase!r}")
    if payload.get("ok") is not True:
        raise TaskInputGateError(f"加载许可字段 ok 应为 true，实际为 {payload.get('ok')!r}")
    return payload


def require_input_window(not_before, expires_at):
    """Reject stale evidence after waiting for the parent's input permit."""
    if (not math.isfinite(not_before) or not math.isfinite(expires_at)
            or not not_before <= time.time() < expires_at):
        raise TaskInputGateError("派发前原输入证据已超时、跨日或时钟倒退")


def active_time():
    url = os.environ.get("MAAUMA_LOADING_URL")
    if not url:
        return time.monotonic()
    key = os.environ.get("MAAUMA_LOADING_KEY")
    if not key:
        raise TaskInputGateError("加载状态缺少 MAAUMA_LOADING_KEY")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.path != "/api/loading/permit":
        raise TaskInputGateError(f"MAAUMA_LOADING_URL应为HTTP(S)加载许可地址，实际为{url!r}")
    state_url = parts._replace(path="/api/loading/state").geturl()
    try:
        req = request.Request(state_url, headers={"X-MaaUma-Task": key}, method="GET")
        with _opener().open(req, timeout=10) as response:
            status = response.status
            if status == 403:
                raise TaskInputGateError("加载状态请求被拒绝（HTTP 403）")
            if not (200 <= status < 300 or status == 409):
                raise TaskInputGateError(f"加载状态返回意外HTTP状态{status}")
            raw = response.read()
    except (OSError, HTTPException, ValueError) as exc:
        raise TaskInputGateError(f"加载状态请求失败：{exc}") from exc
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise TaskInputGateError(f"加载状态响应不是JSON：HTTP={status},body={raw!r}") from exc
    if not isinstance(payload, dict):
        raise TaskInputGateError(f"加载状态响应应为JSON对象，实际为{payload!r}")
    if status == 409:
        phase = payload.get("error_phase")
        if phase == "loading_timeout":
            raise TaskLoadingTimeout("父任务加载监控超时（loading_timeout）")
        if phase == "game_exit":
            raise TaskGameExited("父任务检测到游戏退出（game_exit）")
        if phase == "cancelled":
            raise TaskLoadingCancelled("父任务已取消（cancelled）")
        raise TaskInputGateError(f"加载状态HTTP409的error_phase无效：{phase!r}")
    if payload.get("ok") is not True:
        raise TaskInputGateError(f"加载状态ok应为true，实际响应为{payload!r}")
    if "paused_seconds" not in payload:
        raise TaskInputGateError("加载状态缺少paused_seconds")
    paused = payload["paused_seconds"]
    invalid = f"加载状态paused_seconds应为非负有限数，实际为{paused!r}"
    if type(paused) not in (int, float) or paused < 0:
        raise TaskInputGateError(invalid)
    try:
        paused = float(paused)
    except OverflowError as exc:
        raise TaskInputGateError(invalid) from exc
    if not math.isfinite(paused):
        raise TaskInputGateError(invalid)
    return time.monotonic() - paused



def request_checkpoint_recovery():
    """只供已保存失败日志的Engine子脚本退出，恢复由父Engine串行执行。"""
    if os.environ.get("MAAUMA_LOADING_PARENT_RECOVERY") != "1":
        raise TaskInputGateError("缺少父Engine，不能请求检查点恢复")
    from task_loading_monitor import CHECKPOINT_FAILED_RC
    raise SystemExit(CHECKPOINT_FAILED_RC)
