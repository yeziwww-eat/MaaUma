"""进程级控制：关停顺序的唯一实现、设备配置文件钉入。"""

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

_s = _shared.SRV


def _shutdown_scope(engine, httpd, session_lease, release=None) -> tuple[bool, bool]:
    """关停顺序的唯一实现（main() 与离线替身共用）。

    1) ``await_quiescent`` 先拒绝新设备调用，并等在途借用/Worker/锚定/子进程；
    2) 再关监听器，不再接新请求；
    3) 最后归还标准锁，并核对 ``release_session()`` 的布尔返回。
    返回 (drained, released)；任一项失败都必须由调用方记成非零退出。
    """
    drained = True
    try:
        drained = engine.await_quiescent(30.0)
    except Exception as exc:
        drained = False
        print(f"⚠️ 关停等待异常：{exc}", flush=True)
    # Agent 子进程必须在设备活动收尾之后才终止，而且要等它真的退出。
    # 旧顺序是在 drain 之前 terminate 且不 wait，退出码可能早于子进程。
    stopper = getattr(engine, "stop_agent", None)
    if callable(stopper):
        try:
            if stopper(10.0) is not True:
                drained = False
                print("⚠️ Agent 子进程未在时限内退出", flush=True)
        except Exception as exc:
            drained = False
            print(f"⚠️ Agent 终止异常：{exc}", flush=True)
    httpd.server_close()
    if session_lease is None:
        return drained, True
    if not drained:
        # 设备活动没收尾就绝不显式放锁：旧实现在 drained=False 时照样
        # release_session()，可能把设备交回给下一个持有者。这里保留锁，
        # 由进程退出释放，归还结果按失败记账。
        print("⚠️ 在途设备使用未在时限内收尾，标准锁不显式归还（交由进程退出释放）",
              flush=True)
        return drained, False
    if release is None:
        from device_lease import release_session as release
    try:
        released = release() is True
    except Exception as exc:
        released = False
        print(f"⚠️ 标准锁归还异常：{exc}", flush=True)
    print("🔓 会话租约已归还" if released else "❌ 会话租约未归还：仍有借用未释放", flush=True)
    return drained, released


def _apply_device_config(explicit: str | None) -> str | None:
    """把要用的设备配置钉进 ``MAA_DEVICE_CONFIG``，返回实际采用的文件（可能不存在）。

    为什么钉环境变量而不是改 device.py：``load_runtime_config()`` 早就按
    「显式参数 → 本环境文件」取值，这里只补上「启动参数」这一层来源，device.py 的优先级
    语义一个字都不动，其余调用方（引擎、power、restart_game）也不必各改一处。

    顺序：``--device-config`` > 本树 ``device.local.json`` > 操作者原有的环境变量。
    首次启动向导写的就是 device.local.json，所以它一旦存在就该盖过环境里的旧文件；
    两者都没有时保留原环境变量（没有就让它保持没有，由加载器明确报缺字段）。
    """
    path = explicit or (str(_s.ROOT / "device.local.json")
                        if (_s.ROOT / "device.local.json").is_file() else None)
    if path is None:
        return os.environ.get("MAA_DEVICE_CONFIG") or None
    os.environ["MAA_DEVICE_CONFIG"] = path
    return path
