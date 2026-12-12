"""静态资源路由：旧页、骨架页、favicon、vendor 白名单文件。"""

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


def index_page(handler) -> None:
    # 旧页：`/` 已切新页，这里只留作对照入口。
    handler._file(_s.WEB_DIR / "index.html", "text/html; charset=utf-8")


def skeleton_page(handler) -> None:
    # 新页：`/` 与 /skeleton.html 同一份文件（页内 vendor/ 是相对路径）。
    # 文件缺失是部署问题，别让它落进 do_GET 的兜底变成 200 JSON。
    if not _s.SKELETON_FILE.is_file():
        return handler._json({"ok": False, "field": "骨架页",
                           "actual": str(_s.SKELETON_FILE),
                           "expected": "tools/webui/skeleton.html 存在",
                           "error": "骨架页未部署"}, 404)
    handler._file(_s.SKELETON_FILE, "text/html; charset=utf-8")


def favicon(handler) -> None:
    # 新页用 data: URI 图标，但浏览器仍会照旧来取 /favicon.ico（旧页没有
    # <link rel=icon>，一直在这一条上挨骂）：给它一个空 ico，免掉无关的 404。
    handler._file(_s.FAVICON_FILE, "image/x-icon")


def vendor_route(handler, p: str) -> None:
    handler._vendor(p)


def _vendor(handler, p: str) -> None:
    """GET /vendor/<文件名> → 目录内 UMD 产物；只认单层文件名 + 白名单后缀。

    路径（URL 段）是外部输入：非法就回带字段名/实际值/期望值的 404，不进文件系统
    猜。反斜杠也算分隔符，``..`` 由"必须解析回 VENDOR_DIR 的直属子项"兜住。
    """
    rel = p[len(_s.VENDOR_PREFIX):]
    if not rel:
        return handler._json({"ok": False, "field": "vendor 路径",
                           "actual": repr(p), "expected": "/vendor/<文件名>.js|.css",
                           "error": "vendor 后面没给文件名"}, 404)
    if "/" in rel or "\\" in rel:
        return handler._json({"ok": False, "field": "vendor 路径",
                           "actual": repr(rel), "expected": "单层文件名，不含目录分隔符",
                           "error": "vendor 只支持顶层文件"}, 404)
    ctype = _s.VENDOR_TYPES.get(Path(rel).suffix.lower())
    if ctype is None:
        return handler._json({"ok": False, "field": "vendor 后缀",
                           "actual": repr(Path(rel).suffix),
                           "expected": sorted(_s.VENDOR_TYPES),
                           "error": "不在白名单后缀内"}, 404)
    target = _s.VENDOR_DIR / rel
    try:
        resolved = target.resolve(strict=True)
    except OSError:
        return handler._json({"ok": False, "field": "vendor 文件",
                           "actual": repr(rel), "expected": "vendor 目录内已存在",
                           "error": "vendor 文件不存在"}, 404)
    # strict=True 之后仍校验落点：解析结果必须是 vendor 目录的直属子项。
    if resolved.parent != _s.VENDOR_DIR.resolve() or not resolved.is_file():
        return handler._json({"ok": False, "field": "vendor 落点",
                           "actual": str(resolved), "expected": str(_s.VENDOR_DIR),
                           "error": "vendor 文件解析出目录"}, 404)
    try:
        handler._file(resolved, ctype)
    except OSError as exc:
        # 白名单与存在性都过了还读不了：磁盘问题，不是"没这个文件"。
        handler._json({"ok": False, "field": "vendor 读取", "actual": repr(rel),
                    "expected": "可读的普通文件", "error": f"读取失败：{exc}"}, 503)
