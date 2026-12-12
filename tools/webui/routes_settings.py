"""设置与资源路由：设置读写、TP/RP 读写与同步、补体请求、通知测试。"""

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


def settings_get(handler) -> None:
    try:
        handler._json({"ok": True, **_s.SCHED.settings_payload()})
    except Exception as exc:
        handler._json({"ok": False, "error": str(exc)})


def resources_get(handler) -> None:
    try:
        handler._json({"ok": True, **_s.ENGINE.ledger()})
    except Exception as exc:
        handler._json({"ok": False, "error": str(exc)})


def refill_get(handler) -> None:
    handler._json({"ok": True, "pending": _s.SCHED.pending_refill(),
                "requests": _s.SCHED.refill_requests(),
                "settings": {k: _s.SCHED.settings.get(k) for k in
                             ("refill_mode", "refill_points", "refill_allow_gem")}})


def resources_sync(handler) -> None:
    # 从游戏画面直接读 TP/RP 并校准（设置页的「从游戏读取」按钮）
    try:
        with _s.ENGINE.device_borrow():
            snap = _s.ENGINE.sync_resources_from_screen(attempts=4)
        handler._json({"ok": True, **snap})
    except Exception as exc:
        handler._json({"ok": False, "error": str(exc)})


def resources_post(handler, body) -> None:
    try:
        tp = body.get("tp")
        rp = body.get("rp")
        if tp is not None or rp is not None:
            snap = _s.ENGINE.ledger_calibrate(
                int(tp) if tp not in (None, "") else None,
                int(rp) if rp not in (None, "") else None,
            )
            handler._json({"ok": True, **snap})
        else:
            handler._json({"ok": True, **_s.ENGINE.ledger()})
    except (TypeError, ValueError) as exc:
        handler._json({"ok": False, "error": f"数值不合法：{exc}"})


def refill_approve(handler) -> None:
    handler._json(_s.SCHED.approve_refill())


def refill_clear(handler) -> None:
    handler._json({"ok": True, "cleared": _s.SCHED.clear_refill_requests()})


def refill_reject(handler) -> None:
    handler._json(_s.SCHED.reject_refill())


def settings_post(handler, body) -> None:
    try:
        settings = _s.SCHED.update_settings(body)
        handler._json({"ok": True, "settings": settings})
    except ValueError as exc:
        # 非法设置不能伪装成保存成功；写盘失败另报服务错误。
        handler._json({"ok": False, "error": str(exc)}, 400)
    except Exception as exc:
        handler._json({"ok": False, "error": str(exc)}, 500)


def notify_test(handler) -> None:
    try:
        res = _s.SCHED.notify_test()
        handler._json({
            "ok": bool(res.get("ok")),
            "detail": res.get("detail", ""),
            "channels": res.get("channels", []),
            "enabled": res.get("enabled"),
        })
    except Exception as exc:
        handler._json({"ok": False, "detail": f"通知测试异常：{exc}"})
