"""进程级小工具：Agent 子进程启停、PYTHONPATH、隐藏窗口参数、adb 目标缓存、设备配置错误记账。"""

from __future__ import annotations

import collections
import json
import os
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from . import _shared
from device import load_runtime_config, resolve_mumu_address

_s = _shared.SRV


def _spawn_agent(ident):
    """启动 Agent 子进程；返回的句柄必须由调用方持有到「确认退出」为止。"""
    env = dict(os.environ)
    env["PYTHONPATH"] = agent_pythonpath()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.Popen(
        [sys.executable, "-u", str(_s.ROOT / "MaaUma" / "assets" / "agent" / "main.py"), ident],
        env=env, **_hidden(),
    )


def _reap_agent_proc(proc):
    """把已 spawn 的 Agent 子进程收到「确认退出」为止，返回 ``(exited, detail)``。

    bind / connect 失败时调用：先 ``terminate``，再 ``wait`` 确认退出；``terminate``
    抛错或 wait 超时就用 ``kill`` 兜底并再次 ``wait``。清理失败只记账，不顶掉原始异常。
    """
    detail = "terminate"
    try:
        proc.terminate()
    except Exception as exc:
        detail = f"terminate-raised:{exc.__class__.__name__}"
    try:
        proc.wait(timeout=_s._AGENT_EXIT_TIMEOUT)
        return True, detail + "/reaped"
    except Exception as exc:
        detail += f"/wait-timeout:{exc.__class__.__name__}"
    try:
        proc.kill()
        detail += "/kill"
    except Exception as exc:
        return False, detail + f"/kill-raised:{exc.__class__.__name__}"
    try:
        proc.wait(timeout=_s._AGENT_EXIT_TIMEOUT)
        return True, detail + "/reaped"
    except Exception as exc:
        return False, detail + f"/reaped-failed:{exc.__class__.__name__}"


def _record_agent_failure(engine, proc, pid, phase, exited, detail):
    """记账 Agent 启动失败；清理未确认退出时把同一个句柄留作进程归属。

    ``exited=False`` 表示 ``terminate``/``kill`` 都没能确认这个 pid 已经退出。
    此时句柄必须继续被持有（放进 ``engine._agent_orphans``），由 ``stop_agent()``
    在本进程关停路径上再收一次——丢句柄只会留下无法追踪的孤儿进程。
    """
    engine._agent_cleanup = {
        "phase": phase, "pid": pid, "exit_confirmed": exited, "detail": detail,
    }
    if proc is not None and not exited:
        orphans = getattr(engine, "_agent_orphans", None)
        if orphans is None:
            orphans = {}
            engine._agent_orphans = orphans
        orphans[pid] = proc
        _s.emit("log", text=f"⚠️ Agent 子进程 pid={pid} 清理未确认，句柄保留至关停再收")
    return engine._agent_cleanup


def agent_pythonpath(root=None):
    """Agent 子进程的 PYTHONPATH：依赖目录 + 本树 agent 目录。

    依赖目录按「显式 MAA_PYLIBS → 本树 py_libs」解析：
    * 正式树自带 ``py_libs``，未设环境变量时结果与旧写法逐字节相同；
    * 本地候选树**不带** ``py_libs``（外部依赖只读复用），旧写法会把一个不存在的
      目录写进 Agent 的 PYTHONPATH，Agent 子进程 import 不到 ``maa`` 就起不来，
      自定义识别/动作整条链路在设备版里静默失效。启动器解析出依赖目录后会显式
      导出 ``MAA_PYLIBS``，这里必须认它。
    显式给了却不是目录会直接失败，不静默退回另一份依赖。
    """
    base = Path(root or _s.ROOT)
    explicit = os.environ.get("MAA_PYLIBS", "").strip()
    if explicit:
        libs = Path(explicit).expanduser()
        if not libs.is_dir():
            raise RuntimeError(f"MAA_PYLIBS 不是目录：{explicit}")
    else:
        candidate = base / "py_libs"
        libs = candidate if candidate.is_dir() else None
    parts = [str(libs)] if libs is not None else []
    parts.append(str(base / "MaaUma" / "assets" / "agent"))
    return ";".join(parts)


# adb 目标（可执行文件 + 实例地址）：load_runtime_config 要读配置文件，
# resolve_mumu_address 每次都起一个 mumu 子进程——而 _adb_command 是每条体检/超时
# 命令的必经之路，原来一次命令就白起两个进程。进程内缓存 60 秒；解析失败不写缓存，
# 保证坏掉的那一刻立刻暴露，设备/实例换了用 clear_device_cache() 手动丢。
_DEVICE_TARGET_TTL = 60.0
_device_target: "tuple[object, str] | None" = None
_device_target_at = 0.0
_device_target_lock = threading.Lock()


def clear_device_cache() -> None:
    """丢掉进程内的 adb 目标缓存（设备重连/换实例后由调用方显式触发）。"""
    global _device_target, _device_target_at
    with _device_target_lock:
        _device_target = None
        _device_target_at = 0.0


def _adb_target() -> "tuple[object, str]":
    """``(运行时配置, 实例地址)``，缓存 60 秒。"""
    global _device_target, _device_target_at
    with _device_target_lock:
        if _device_target is not None and time.monotonic() - _device_target_at < _DEVICE_TARGET_TTL:
            return _device_target
        config = load_runtime_config()
        target = (config, resolve_mumu_address(config=config))
        _device_target = target
        _device_target_at = time.monotonic()
        return target


def _adb_command(*args: str) -> list[str]:
    config, address = _adb_target()
    return [str(config.adb_executable), "-s", address, *args]


def _note_config_error(exc: Exception) -> None:
    """体检读不出设备配置：写成「设备配置」字样并压 status。

    ``device.local.json`` 被删/写坏时 ``load_runtime_config()`` 抛 ``DeviceConfigError``，
    折成 False 的话页面只说「游戏没开」，``last_error`` 还是空的，看不出是配置没了。
    同一条文案只记一次：这一路是前端 2 秒一次的轮询喂进来的，每次 ``set_state`` 都会推
    一条 SSE state，同一句话反复推只是噪声。
    """
    message = f"设备配置不可用：{exc}"
    with _s.STATE_LOCK:
        if _s.STATE["config_error"] == message:
            return
    _s.emit("log", text=f"❌ {message}")
    _s.set_state(status="error", last_error=message, config_error=message)


def _clear_config_error() -> None:
    """配置又能读出来了（或失败已不是配置类）：把那条临时错误收回去。

    只回收自己写的：``last_error`` 若已被任务的失败理由覆盖就留着别人的；``status``
    只在仍是自己压成的 ``error`` 时才复位成 ``idle``，不踩掉真正的任务错误。
    """
    with _s.STATE_LOCK:
        note = _s.STATE["config_error"]
        if note is None:
            return
        mine = _s.STATE["last_error"] == note
        kw = {"config_error": None}
        if mine:
            kw["last_error"] = None
            if _s.STATE["status"] == "error":
                kw["status"] = "idle"
    _s.set_state(**kw)
    if mine:
        _s.emit("log", text="✅ 设备配置已恢复")


def _hidden() -> dict:
    """子进程静默参数：确保不弹可见控制台窗口。

    规则：
      * 当前进程**有**控制台（正常情况：launcher 用 CREATE_NEW_CONSOLE + SW_HIDE
        给了服务一个隐藏控制台）→ 子进程直接继承，不新建任何控制台，零弹窗零进程垃圾；
      * 当前进程**没有**控制台（例如直接 pythonw 起服务）→ 必须给 CREATE_NO_WINDOW，
        否则 Windows 会给每个子进程新建一个可见的 Windows Terminal 窗口。
    """
    if os.name != "nt":
        return {}
    try:
        import ctypes

        has_console = bool(ctypes.windll.kernel32.GetConsoleWindow())
    except Exception:
        has_console = True
    if has_console:
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return {"startupinfo": si, "creationflags": 0x08000000}  # CREATE_NO_WINDOW
