"""加载许可路由：/api/loading/permit 与 /api/loading/state 的 capability 校验。"""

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
from task_loading_monitor import (GameLoadingCancelled, GameForegroundLost)
from game_loading import GameLoadingTimeout

_s = _shared.SRV


def loading_permit_or_state(handler, p: str) -> None:
    engine = getattr(getattr(handler, "server", None), "daily_loading_engine", _s.ENGINE)
    key = handler.headers.get("X-MaaUma-Task")
    monitor = engine._loading_monitor
    loading_key = engine._loading_key
    if not key or loading_key is None or not secrets.compare_digest(key, loading_key):
        return handler._json({"ok": False, "error": "加载许可capability缺失或无效"}, 403)
    if monitor is None:
        return handler._json({"ok": False, "error": "没有激活任务"}, 409)
    scope = handler.headers.get("X-MaaUma-Recovery")
    if scope:
        from task_input_gate import recovery_scope

        def recovery_is_current():
            return (engine._loading_monitor is monitor and engine._loading_key == loading_key
                    and recovery_scope(engine._loading_job_id, monitor._address) == scope)

        if not recovery_is_current():
            return handler._json({"ok": False, "error": "原恢复任务或设备变化"}, 403)
    try:
        if p == "/api/loading/state":
            engine._check_loading()
            return handler._json({"ok": True, "paused_seconds": monitor.snapshot()["paused_seconds"]})
        monitor.wait_ready()
        if scope:
            engine._check_loading()
            if not recovery_is_current():
                return handler._json({"ok": False, "error": "原恢复任务或设备变化"}, 403)
    except GameForegroundLost:
        return handler._json({"ok": False, "error_phase": "game_exit", "error": "游戏已回到系统桌面"}, 409)
    except GameLoadingTimeout:
        return handler._json({"ok": False, "error_phase": "loading_timeout", "error": "加载等待超时"}, 409)
    except GameLoadingCancelled:
        return handler._json({"ok": False, "error_phase": "cancelled", "error": "任务已取消"}, 409)
    except Exception:
        return handler._json({"ok": False, "error_phase": "loading_monitor", "error": "加载监视器失败"}, 503)
    handler._json({"ok": True})
