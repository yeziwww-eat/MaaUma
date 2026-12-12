"""研究类路由：传奇可信目录装载与索引投影、传奇报名、商店目录与兑换请求、开播通知。"""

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


LEGEND_NAME_PROVIDER = None  # server-owned trusted catalog index; installed by main()
# The console-side live device source for the registration route. It is built by
# ``install_legend_name_source`` and is deliberately *not* the Engine child reader:
# the browser POST runs in this process, which never receives the
# ``MAAUMA_LOADING_*`` parent permit. ``None`` means a harness injected the reader,
# so the route does not add its own live check.
LEGEND_HTTP_SOURCE = None
# The public projection of that index: identifiers and observation labels only.
# It never carries a catalog directory, a request path, a ledger path or a digest,
# and the page cannot widen what the server itself loaded from ``state``.
LEGEND_NAME_INDEX = {"schema": "legend_catalog_index/1", "installed": False,
                     "reason": "启动尚未装载可信目录来源", "game_day": None,
                     "catalogs": [], "rejected": [], "entries": 0}


def install_legend_name_source(*, read_source=None, saved_ocr=None, state_root=None,
                               clock=None) -> bool:
    """Load the L10 catalog index from server-owned state, after the socket is bound.

    Only the live device reader, the saved-frame OCR factory and the game-day clock
    can be injected. The catalog root, the original request root and the ledger
    identity always come from ``state_root``. A missing or unverifiable source
    installs nothing: no ledger is created, no catalog is generated, no device is
    opened, and the registration route keeps answering needs_review.
    """
    global LEGEND_NAME_PROVIDER, LEGEND_NAME_INDEX, LEGEND_HTTP_SOURCE
    LEGEND_NAME_PROVIDER = None
    LEGEND_HTTP_SOURCE = None
    try:
        from legend_catalog_source import install as install_catalog_source
    except ImportError:
        LEGEND_NAME_INDEX = dict(LEGEND_NAME_INDEX, installed=False,
                                 reason="可信目录来源模块未安装")
        return False
    if read_source is None:
        try:
            from legend_http_source import install as install_http_source
        except ImportError:
            # Missing add-on module: keep the historical Engine child reader. The
            # console still starts; registration stays closed as before.
            from daily_device_source import read_device_source as read_source
        else:
            # The browser route runs in this console process, which never receives
            # the parent permit. Build the console-side live source (explicit config
            # + verified controller binding) instead of the Engine child reader.
            LEGEND_HTTP_SOURCE = install_http_source(_s.ENGINE)
            read_source = LEGEND_HTTP_SOURCE
    if saved_ocr is None:
        from legend_saved_ocr import SavedCatalogOCR
        saved_ocr = lambda: SavedCatalogOCR(_s.ASSET)
    try:
        provider, index = install_catalog_source(
            state_root or _s.STATE_ROOT, read_source=read_source, saved_ocr=saved_ocr,
            clock=clock)
    except Exception as exc:  # the console must still start; the L10 entry stays closed
        print(f"[webui] L10 可信目录来源装载失败：{exc}", flush=True)
        LEGEND_NAME_INDEX = dict(LEGEND_NAME_INDEX, installed=False,
                                 reason="可信目录来源装载失败")
        return False
    LEGEND_NAME_PROVIDER, LEGEND_NAME_INDEX = provider, index
    if index.get("installed") is not True:
        print(f"[webui] L10 可信目录来源未装载：{index.get('reason')}", flush=True)
    elif index.get("reason"):
        print(f"[webui] L10 可信目录索引为空：{index.get('reason')}", flush=True)
    else:
        print(f"[webui] L10 可信目录索引已装载：{len(index['catalogs'])} 个本游戏日原目录",
              flush=True)
    return index.get("installed") is True


def _legend_name_rows():
    """已核原目录的公开投影行（全部游戏日，只含标识与观察标签）。"""
    provider = LEGEND_NAME_PROVIDER
    rows = getattr(provider, "rows", ()) if provider is not None else ()
    return tuple(row for row in rows if type(row) is dict)


def _legend_name_today():
    """登记用的同一个时钟：公开索引与拒绝原因都按它投影游戏日。"""
    provider = LEGEND_NAME_PROVIDER
    if provider is None:
        return LEGEND_NAME_INDEX.get("game_day")
    try:
        from daily_race_plan import game_day

        return game_day(provider.clock())
    except (TypeError, ValueError):
        return None


def legend_name_index_payload():
    """把已装载索引投影到提供者**当前**的游戏日。

    启动快照只发布一个游戏日。控制台跨过北京时间 05:00 后若继续返回启动缓存，
    旧条目仍会显示 ``current=true``，登记拒绝原因也会读同一个旧日子。这里用登记
    所用的同一时钟重新投影：旧日条目消失，启动时已核的新日条目出现。投影仍只含
    标识与观察标签，没有目录、请求路径、账本路径或摘要。
    """
    index = dict(LEGEND_NAME_INDEX)
    if LEGEND_NAME_PROVIDER is None or index.get("installed") is not True:
        return index
    day = _legend_name_today()
    if day is None:
        # 时钟不可用时不发布任何一天：不能把旧日当成当前日。
        return dict(index, game_day=None, catalogs=[], reason="游戏日时钟非法")
    rows = sorted((dict(row, current=row.get("game_day") == day)
                   for row in _legend_name_rows() if row.get("game_day") == day),
                  key=lambda row: str(row.get("catalog_id")))
    if rows:
        reason = None
    elif index.get("entries"):
        reason = "本游戏日没有已核原目录"
    else:
        reason = "没有已核原目录（缺原目录采集或父任务目标交接）"
    return dict(index, game_day=day, catalogs=rows, reason=reason)


def _legend_name_registrable(catalog_id):
    """本游戏日已核原目录标识：与提供者 ``prepare``/``_context`` 同一判定。

    用提供者自己的条目表与时钟，而不是网页公开投影：投影只列本日目录，
    而拒绝原因与前置闸门必须和 ``prepare`` 先看到的那两件事完全一致——条目存在、
    且条目游戏日等于提供者时钟的当前游戏日（跨 05:00 也按同一时钟）。
    """
    provider = LEGEND_NAME_PROVIDER
    if provider is None:
        return False
    entry = provider.entries.get(catalog_id)
    return entry is not None and entry.game_day == _legend_name_today()


def _legend_name_review_reason(body):
    """Explain a closed L10 entry without echoing caller paths or server digests."""
    if LEGEND_NAME_PROVIDER is None:
        return LEGEND_NAME_INDEX.get("reason") or "可信目录来源未装载"
    catalog_id = body.get("catalog_id") if type(body) is dict else None
    if type(catalog_id) is not str or not _legend_name_registrable(catalog_id):
        return "目录标识不属于本游戏日已核原目录"
    return "原目录、原请求或原账本复核未通过"


def shop_catalog(handler) -> None:
    from shop_catalog import get_shop_catalog
    from shop_quantity_preview import VERIFIED_PREVIEW_PRODUCTS
    shops = get_shop_catalog()
    # previewable 只做界面展示，不参与保存/预览闸门：判定源仍是
    # shop_quantity_preview 的 (店铺, 商品) 组合（各店铺分别取证，不按
    # 商品 id 单判），预览照旧由 shop_preview_run 自己判。
    for shop, catalog in shops.items():
        for item in catalog["items"]:
            item["previewable"] = (shop, item["id"]) in VERIFIED_PREVIEW_PRODUCTS
    handler._json({"ok": True, "shops": shops})


def legend_catalog(handler) -> None:
    # Read-only server index. It lists the identifiers the server itself
    # verified from ``state/legend_catalog``; no directory, file or digest
    # is ever handed to the page, and listing grants nothing. The game day
    # is re-projected with the provider clock, so a console that keeps
    # running past 05:00 stops offering the previous day's catalogs.
    handler._json({"ok": True, **legend_name_index_payload()})


def legend_name_request(handler, body) -> None:
    # Registration accepts exactly {"name", "catalog_id"}. The trusted
    # catalog index, digests and paths stay server-side; this route
    # never opens a caller-supplied file or trusts a caller digest.
    try:
        from catalog_provider import _browser_fields as legend_name_fields
        from catalog_provider import register as register_legend_name
    except ImportError:
        return handler._json({"ok": False, "error": "可信目录索引提供者未安装"}, 503)
    # Cheap refusals first. Body shape and catalog identity are exactly what
    # the provider checks before it reads the device, so a request that can
    # never register must not take a lease or query the device at all.
    try:
        _, catalog_id = legend_name_fields(body)
    except ValueError as exc:
        return handler._json({"ok": False, "error": str(exc)}, 400)
    if not _legend_name_registrable(catalog_id):
        return handler._json({
            "ok": True, "name": None, "request_id": None,
            "phase": "needs_review",
            "reason": _legend_name_review_reason(body)})
    # One bounded live check per registration, outside every provider lock
    # and ledger transaction. The provider's own ``source()`` stays the
    # cheap identity re-read, so its commit path repeats no device I/O and
    # never inverts the Engine's lease -> scheduler-lock order.
    if LEGEND_HTTP_SOURCE is not None:
        try:
            LEGEND_HTTP_SOURCE.verify()
        except ValueError:
            return handler._json({
                "ok": True, "name": None, "request_id": None,
                "phase": "needs_review",
                "reason": _legend_name_review_reason(body)})
    try:
        result = register_legend_name(_s.SCHED, LEGEND_NAME_PROVIDER, body)
    except ValueError as exc:
        handler._json({"ok": False, "error": str(exc)}, 400)
    except Exception as exc:
        # 与 /api/shop/request、/api/story/notify 一致：未预期的内部/设备
        # 异常必须给明确的非 200；落进最外层通用处理器会变成 200+ok=false，
        # 页面只能看到一句话，也没有状态码可以区分「请求不合法」和「服务坏了」。
        handler._json({"ok": False, "error": str(exc)}, 503)
    else:
        # A needs_review reason is derived from the server index only; the
        # provider keeps its own evidence. No caller path or digest is echoed.
        if result.get("phase") == "needs_review" and result.get("name") is None:
            result = dict(result, reason=_legend_name_review_reason(body))
        handler._json({"ok": True, **result})


def shop_request(handler, body) -> None:
    try:
        handler._json({'ok':True, **_s.SCHED.notify_shop(body)})
    except ValueError as exc:
        handler._json({'ok':False,'error':str(exc)},400)
    except Exception as exc:
        handler._json({'ok':False,'error':str(exc)},503)


def story_notify(handler, body) -> None:
    try:
        handler._json({'ok':True, **_s.SCHED.notify_story(body)})
    except ValueError as exc:
        handler._json({'ok':False,'error':str(exc)},400)
    except Exception as exc:
        handler._json({'ok':False,'error':str(exc)},503)
