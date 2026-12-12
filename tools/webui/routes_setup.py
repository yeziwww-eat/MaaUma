"""首次启动向导路由：/api/setup/* 的环回边界、静态拒绝与保存后立即生效。"""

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
from .process_control import (_apply_device_config)

_s = _shared.SRV


def _setup_get(handler, p: str) -> None:
    """GET /api/setup/state、/api/setup/probe。

    探针失败是**正常结果**（没装模拟器也要能进向导），所以仍旧 200，原因写在
    ``reason`` 里；只有环回边界不满足才 403。``ok`` 跟着 reason 走，界面按它判色。
    """
    if not handler._setup_loopback():
        return handler._json({"ok": False, "error": "只接受环回访问，实际对端 "
                           f"{handler.client_address[0]}、Host {handler.headers.get('Host')}"}, 403)
    import setup_wizard as setup

    if p == "/api/setup/state":
        return handler._json({"ok": True, **setup.state()})
    if p == "/api/setup/probe":
        data = setup.probe()
        data["ok"] = data["reason"] is None
        return handler._json(data)
    handler._json({"ok": False, "error": "not found"}, 404)


def _setup_post(handler, p: str, body) -> None:
    """POST /api/setup/verify、/check、/save、/resolution：边界与静态拒绝回 400。"""
    if not handler._setup_loopback():
        return handler._json({"ok": False, "error": "只接受环回访问，实际对端 "
                           f"{handler.client_address[0]}、Host {handler.headers.get('Host')}"}, 403)
    import setup_wizard as setup

    try:
        if p == "/api/setup/verify":
            result = setup.verify(body)
        elif p == "/api/setup/check":
            result = setup.check(body)
        elif p == "/api/setup/resolution":
            result = setup.resolution(body)
        elif p == "/api/setup/save":
            result = setup.save(body)
            # 文件已经落盘，任何后续失败都不回滚：只把失败如实报出去。
            result.update(handler._apply_saved_setup(result["config_path"]))
        else:
            return handler._json({"ok": False, "error": "not found"}, 404)
    except setup.SetupRefused as exc:
        # 只接边界/静态拒绝这一种；其余异常照旧上抛给 do_POST 的兜底（不吞）。
        return handler._json(exc.payload(), exc.status)
    handler._json(result)


def _apply_saved_setup(handler, config_path: str) -> dict:
    """保存成功后立刻在进程内生效：钉配置 → 重读 → 丢缓存 → 重连引擎。

    顺序固定（先存盘成功才进来，调用方保证）：重读一次证明这份文件自己就能被加载。
    任一步失败都不回滚已写的文件，失败原文进 ``apply_error`` 与 ``STATE["last_error"]``，
    并把状态压回 ``error`` 让界面看得见。
    """
    from device_config import DeviceConfigError, load_device_config

    _s.emit("log", text=f"💾 设备配置已保存：{config_path}，进程内立即生效")
    try:
        pinned = _apply_device_config(config_path or None)
        if pinned is None:
            raise DeviceConfigError("config_path: 保存后没有可用的设备配置文件")
        load_device_config(pinned)
    except (DeviceConfigError, OSError) as exc:
        message = f"设备配置重读失败：{exc}"
        _s.emit("log", text=f"❌ {message}")
        _s.set_state(status="error", last_error=message)
        return {"applied": False, "reconnect": "skipped", "apply_error": message}
    _s.emit("log", text=f"🔌 按新设备配置重连（{pinned}）…")
    try:
        _s.ENGINE.reconnect()
    except Exception as exc:
        message = f"设备重连失败：{exc}"
        _s.emit("log", text=f"❌ {message}")
        _s.set_state(status="error", last_error=message)
        return {"applied": True, "reconnect": "failed", "apply_error": message}
    _s.emit("log", text="✅ 已按新设备配置连上")
    return {"applied": True, "reconnect": "ok", "apply_error": None}


def setup_get(handler, p: str) -> None:
    handler._setup_get(p)


def setup_post(handler, body) -> None:
    return handler._setup_post(p, body)
