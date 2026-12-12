"""SSE 路由：/api/events 的事件流与历史补推。"""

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


def _sse(handler) -> None:
    try:
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "keep-alive")
        handler.end_headers()
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        return
    last_ping = time.time()
    my_q: "queue.Queue[dict]" = queue.Queue(maxsize=500)
    try:
        # 连上先推一帧当前状态，前端不用等下一个事件才有内容
        with _s.STATE_LOCK:
            snap = {"type": "state", "ts": time.strftime("%H:%M:%S"),
                    "status": _s.STATE["status"], "current": _s.STATE["current"],
                    "last_error": _s.STATE["last_error"]}
        handler.wfile.write(f"data: {json.dumps(snap, ensure_ascii=False)}\n\n".encode("utf-8"))
        # 再把历史日志补推一遍——刷新/新开窗口后能看到之前发生了什么
        with _s.SUB_LOCK:
            _s.SUBSCRIBERS.append(my_q)
            hist = list(_s.HISTORY)
        if hist:
            payload = "".join(
                f"data: {json.dumps(ev, ensure_ascii=False)}\n\n" for ev in hist
            )
            handler.wfile.write(payload.encode("utf-8"))
        handler.wfile.flush()
        while True:
            try:
                ev = my_q.get(timeout=1.0)
                data = json.dumps(ev, ensure_ascii=False)
                handler.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                handler.wfile.flush()
            except queue.Empty:
                if time.time() - last_ping > 12:
                    handler.wfile.write(b": ping\n\n")
                    handler.wfile.flush()
                    last_ping = time.time()
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
        return
    finally:
        with _s.SUB_LOCK:
            if my_q in _s.SUBSCRIBERS:
                _s.SUBSCRIBERS.remove(my_q)


def events_route(handler) -> None:
    handler._sse()
