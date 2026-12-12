"""HTTP 层通用件：JSON/文件响应、请求体解析、查询参数收敛、环回校验、截图占位图。"""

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


def _query_int(qs: str, name: str, default: int, lo: int, hi: int) -> int:
    """取一个整数查询参数：缺失/非数字用默认值，越界夹到 [lo, hi]（绝不报错）。

    页面每 2 秒轮询一次，参数是手工改 URL 才可能出错的输入，
    为一个错字回 400 只会让卡片变红，不如按默认值继续给数据。
    """
    try:
        raw = (urllib.parse.parse_qs(qs or "", keep_blank_values=True).get(name) or [""])[0].strip()
    except Exception:
        return default
    if not raw:
        return default
    try:
        val = int(float(raw))          # 允许 "5" 和 "5.0"，其它一律当非法
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


# -- 工具 --
def _json(handler, obj, code: int = 200) -> None:
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def _file(handler, path: Path, ctype: str) -> None:
    data = path.read_bytes()
    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(data)


def _body(handler) -> dict:
    n = int(handler.headers.get("Content-Length") or 0)
    if not n:
        return {}
    raw = handler.rfile.read(n)
    # 浏览器用 UTF-8；Windows 控制台的 curl 可能发 GBK，做一次兜底
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("gbk", errors="replace")
    return json.loads(text)


# -- 首次启动向导（/api/setup/*）：安装根探测 / 试连 / 体检 / 保存配置 --
def _setup_loopback(handler) -> bool:
    """向导会把本机绝对路径写进 device.local.json，只接受环回对端与环回 Host。"""
    host = handler.headers.get("Host")
    if host is None:
        return False
    try:
        hostname = urllib.parse.urlsplit("//" + host).hostname
    except ValueError:
        return False
    return handler.client_address[0] in _s.LOOPBACK_HOSTS and hostname in _s.LOOPBACK_HOSTS


def _placeholder_jpeg(text: str) -> bytes:
    """截图失败时的占位图（黑底提示文字）。"""
    import io

    from PIL import Image, ImageDraw

    img = Image.new("RGB", (360, 640), (18, 20, 26))
    d = ImageDraw.Draw(img)
    d.text((20, 300), text, fill=(180, 90, 90))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=70)
    return buf.getvalue()
