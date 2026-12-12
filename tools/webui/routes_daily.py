"""每日类路由：隔离会话只读读回、今日难度取证的准入与后台采集、难度载荷。"""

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


# Re-取证今日难度是独占设备的长任务：状态只在本进程内存里，不新建状态文件或库。
# HTTP 线程只负责前置自检与状态切换，采集本身在后台线程跑，端点立即返回。
DIFFICULTY_REFRESH_DIR = _s.ROOT / "_debug" / "catalog-navigation"
DIFFICULTY_REFRESH = {"state": "idle", "error": None, "stamp": None, "race": None}
DIFFICULTY_REFRESH_LOCK = threading.Lock()


def difficulty_refresh_blockers():
    """采集前置自检：读 daily_catalog_collect.collect_today 的 guard 用的同一个
    scheduler.json、同一批判据（调度停 / 每日任务停用 / 无未决派发），不另造判定。

    三个字段的归一口径抄 scheduler.py 自己的加载器：``inflight`` 是
    ``raw.get("inflight") is True``（:499，缺字段不等于未决）、``enabled`` 仅认
    bool（:456）、``scheduler_enabled`` 是 ``raw.get(...) is True``（:613）；
    所以缺字段按 false 读，与调度进程内存里的视图一致。
    返回未满足项的可读清单；文件/结构本身坏了才抛 RuntimeError。
    """
    try:
        saved = json.loads((_s.WEB_DIR / "scheduler.json").read_bytes())
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"scheduler.json 读取失败（{type(exc).__name__}）：{exc}") from exc
    if type(saved) is not dict or type(saved.get("tasks")) is not list:
        raise RuntimeError("scheduler.json 缺 tasks 数组")
    rows = [t for t in saved["tasks"] if type(t) is dict and t.get("id") == "daily_race"]
    if len(rows) != 1:
        raise RuntimeError(f"scheduler.json 的 daily_race 任务应恰好 1 条，实际 {len(rows)} 条")
    task = rows[0]
    unmet = []
    if saved.get("scheduler_enabled") is True:
        unmet.append(f"scheduler_enabled 实际 {saved.get('scheduler_enabled')!r}，"
                     "期望 false（先停调度）")
    if task.get("enabled") is True:
        unmet.append(f"daily_race.enabled 实际 {task.get('enabled')!r}，期望 false（先停用每日竞赛）")
    if task.get("inflight") is True:
        unmet.append(f"daily_race.inflight 实际 {task.get('inflight')!r}，"
                     "期望 false（先处理未决派发）")
    return unmet


def run_difficulty_refresh(stamp, day, race):
    """后台线程：按 collect_today 的同一批步骤采集，产物落隔离目录后 publish。

    race 一路传到底（采集 → assemble → publish → 读回），发布到 CATALOG_DIR/<race>.json。
    采集只走本进程 ENGINE 的目录任务通道（collect_today 内部就是
    ``ENGINE.run_catalog_task``），设备租约/加载监控/四道闸与 CLI 完全一致。
    任何异常都落到 failed 状态并把 traceback 打进服务日志，不静默。
    """
    try:
        # launcher 用 `python tools/webui/server.py` 起服务，本模块的身份是 __main__，
        # 而 collect_today 内部固定 `from webui import server`。不先把这个别名补上，
        # 那一句会导入本文件的**第二份副本**：它自带另一个 ENGINE（未 boot、租约与
        # ctrl 都不共享），采集就会跑到另一个引擎上。已在 webui.server 身份下运行
        # （测试/嵌入）时本句是空操作。
        own = sys.modules.get("__main__")
        if (getattr(own, "__file__", None) == __file__
                and sys.modules.get("webui.server") is not own):
            sys.modules["webui.server"] = own
        from daily_catalog_collect import ARCHIVE, assemble, collect_today, new_directory
        from daily_difficulty_catalog import catalog_payload, publish
        # 走 _shared.srv() 而不是 `import server`：两种入口下都取本进程那一份，
        # 不会再因为入口名字不同而拿到副本。
        engine_owner = _shared.srv()
        if engine_owner.ENGINE is not _s.ENGINE:
            raise RuntimeError("难度取证拿到的不是本进程 ENGINE")

        config_path = os.environ.get("MAA_DEVICE_CONFIG")
        if not config_path:
            raise RuntimeError("MAA_DEVICE_CONFIG 未设置，无法确定本次隔离设备配置")
        # device_config 只收绝对路径；这里先定死，后面 chdir 和线程位置都不再影响它。
        config_path = Path(config_path).absolute()
        address = resolve_mumu_address(config=load_runtime_config(config_path=str(config_path)))
        DIFFICULTY_REFRESH_DIR.mkdir(parents=True, exist_ok=True)
        directory = new_directory(DIFFICULTY_REFRESH_DIR / f"difficulty-{race}-{stamp}", ARCHIVE)
        collection = collect_today(directory / "live", day=day, address=address,
                                   config_path=config_path, race=race, return_to_daily_hub=True)
        assemble(directory, collection, replay=False, race=race, return_to_daily_hub=True)
        publish(race, directory, stamp=stamp)
        payload = catalog_payload(race)
        if payload["status"] != "observed":
            # 发布成功但目录仍不可读：如实把原因交回前端，不吞成成功。
            raise RuntimeError(f"发布后目录仍 {payload['status']}：{payload['reason']}")
    except BaseException as exc:
        traceback.print_exc()
        with DIFFICULTY_REFRESH_LOCK:
            DIFFICULTY_REFRESH.update(state="failed", error=f"{type(exc).__name__}: {exc}")
        _s.emit("log", text=f"❌ 难度重新取证失败（{race}）：{exc}")
        return
    with DIFFICULTY_REFRESH_LOCK:
        DIFFICULTY_REFRESH.update(state="done", error=None)
    _s.emit("log", text=f"✅ 难度目录已重新取证（{race} difficulty-{stamp}）")


# ------------------------------------------------- D8 隔离会话只读读回投影
def daily_normal_session_payload(session: str) -> dict:
    """把本副本一份隔离会话压成只读投影：核实状态、游戏日、两批前后票数与场次。

    只接会话 ID：``--read-state`` 要的游戏日、设备地址、目录全部由本副本
    ``_debug/daily-normal-e2e/<会话>/session.json`` 的权威 scope 字段就地构造，
    再交给原 ``session_scope``（逐项比对会话、游戏日、地址与 resolve 后的目录）和原
    账本/归档归属校验。这里不重写任何一条校验，也不碰设备、不写状态。

    三条自举值里只有会话目录由本副本拼出，游戏日、地址与原目录都来自会话文件本身，
    所以 ``session_scope`` 对它们只是自比较；会话文件因此按原 ``read_record`` 唯一
    严格解析（``local_path`` 先拒链接再读、限长、拒重复键），原目录再按 CLI 建会话时
    的同一条契约（存的是 ``resolve`` 后的绝对路径）复验，且必须落在可信根 ``ROOT``
    内——否则退回 CLI 就换了目录语义，与不校验等价。

    投影只给核实所需：不出现文件路径、摘要、帧、作业号与原始报错。
    """
    from types import SimpleNamespace

    from daily_normal_e2e import NeedsReview, read_record, session_readback
    from daily_normal_scope import ROOT, SESSIONS, local_path

    saved = read_record(SESSIONS / session / "session.json")
    scope = saved["scope"]
    catalog = local_path(Path(scope["catalog_file"]))
    if not catalog.is_relative_to(_s.ROOT):
        raise NeedsReview("原目录不在本副本可信根内（跨树）")
    report = session_readback(SimpleNamespace(
        read_state=session, game_day=scope["day"], address=scope["address"], catalog=catalog))
    batches = []
    for batch in report["batches"]:
        row = {"batch": batch["batch"], "recorded": batch["recorded"], "phase": batch["phase"],
               "tickets_before": batch["tickets_before"], "tickets_after": batch["tickets_after"]}
        if batch["recorded"]:
            # 只有落到账本的批次才有场次；仅落请求的批次只能报票面。
            row.update(target_count=batch["target_count"], summary_count=batch["summary_count"])
        batches.append(row)
    return {"session": session, "game_day": report["game_day"],
            "current_game_day": report["current_game_day"], "status": report["status"],
            "device_action": report["device_action"], "writes": report["writes"], "batches": batches}


# -- 路由 --
def _daily_normal_session(self) -> None:
    """GET /api/daily/normal/session?session=<32 位小写十六进制>（D8，默认关闭）。

    三道边界都在这里：显式启用 → 环回对端与环回 Host → 只认会话 ID。
    参数非法按字段名回 400（缺 Host、Host 无法解析也是外部参数错误，不落到
    ``do_GET`` 的宽 catch 上去回 200）；本副本没有该会话回 404；原校验判待核回 409。

    可预期的外部失败一律自己收敛成明确 4xx/503，正文只报类型或固定话术：会话文件、
    原目录、账本都是本机路径，原文带主机路径时只进日志（见 ``do_GET`` 的兜底）。
    """
    if not _s.DAILY_NORMAL_READBACK:
        return handler._json({"ok": False, "error": _s.READBACK_DISABLED}, 409)
    host = handler.headers.get("Host")
    if host is None:
        return handler._json({"ok": False, "error": "缺少 Host 请求头"}, 400)
    try:
        hostname = urllib.parse.urlsplit("//" + host).hostname
    except ValueError:
        # ``.hostname`` 会对含非法字符的 netloc、未闭合的 [ ] 抛 ValueError。
        hostname = None
    if hostname is None:
        return handler._json({"ok": False, "error": f"Host 请求头无法解析：{host!r}"}, 400)
    if handler.client_address[0] not in _s.LOOPBACK_HOSTS or hostname not in _s.LOOPBACK_HOSTS:
        return handler._json({"ok": False, "error": "只接受环回访问，实际对端 "
                           f"{handler.client_address[0]}、Host {host}"}, 403)
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
    extra = set(query) - {"session"}
    if extra:
        return handler._json({"ok": False, "error": f"只接受 session 一个参数，实际多给 {sorted(extra)}"}, 400)
    if "session" not in query:
        return handler._json({"ok": False, "error": "缺少 session 参数（期望 32 位小写十六进制，实际没有）"}, 400)
    if len(query["session"]) != 1:
        return handler._json({"ok": False, "error": f"session 只能给一次，实际 {len(query['session'])} 次"}, 400)
    session = query["session"][0]
    if not re.fullmatch(r"[0-9a-f]{32}", session):
        return handler._json({"ok": False, "error": f"session 必须是 32 位小写十六进制，实际 {session!r}"}, 400)

    try:
        # 模块导入也放进 try：读回模块缺失是部署问题，不能外溢成兜底的 500。
        from daily_normal_e2e import NeedsReview
        from daily_normal_scope import SESSIONS, local_path

        # 裸 is_dir() 会顺着链接/重解析点成功，再进 payload 才判待核；先按同一
        # local_path 解析，让 404 与后面的读取看同一个已拒链接的目录。
        directory = local_path(SESSIONS / session)
        if not directory.is_dir():
            return handler._json({"ok": False, "error": f"本副本没有该隔离会话目录：{session}"}, 404)
        if not (directory / "session.json").is_file():
            # 目录在而会话记录没落地：同样是「本副本没有」，不是内容无效。
            return handler._json({"ok": False, "error": f"该隔离会话缺少会话记录：{session}"}, 404)
        payload = daily_normal_session_payload(session)
    except ImportError:
        return handler._json({"ok": False, "error": "隔离会话读回模块不可用"}, 503)
    except NeedsReview as exc:
        # NeedsReview 是 ValueError 子类，必须先于下面的 ValueError 接走。
        return handler._json({"ok": False, "error": f"隔离会话读回待核：{exc}"}, 409)
    except FileNotFoundError:
        # 目录在、读取途中记录或被引用的原目录消失：仍是「没有」，回 404。
        return handler._json({"ok": False, "error": f"该隔离会话的记录已不在：{session}"}, 404)
    except PermissionError:
        return handler._json({"ok": False, "error": "隔离会话读回失败（PermissionError）：文件不可读"}, 409)
    except OSError:
        # 会话文件与账本都是磁盘外部输入：OSError 的原文带主机路径，不外泄。
        return handler._json({"ok": False, "error": "隔离会话读回失败（OSError）：文件不可读"}, 409)
    except (ValueError, TypeError, KeyError, RuntimeError) as exc:
        # 坏 JSON、污染字段：与 CLI 同一批异常，只报类型（ValueError 含原文会带
        # 污染记录值）。
        return handler._json({"ok": False,
                           "error": f"隔离会话读回失败（{type(exc).__name__}）：记录内容无效"}, 409)
    handler._json({"ok": True, **payload})


def _daily_difficulties_refresh(handler, body) -> None:
    """POST /api/daily/difficulties：重新取证今日难度（moonlight 或 jupiter）。

    body 可省；给了就只认 race（moonlight | jupiter，可省＝moonlight）。前置自检
    （调度停 / 每日任务停 / 无未决派发 / 请求日仍是当前游戏日）不满足回 409 并逐条
    写清哪一条不满足；满足就切到 running 并起后台线程，立即回 202，本请求不等设备。
    """
    from daily_normal_scope import RACE, RACES, current_day
    if type(body) is not dict:
        return handler._json({"ok": False, "error":
                           f"body 必须是 JSON 对象，实际 {type(body).__name__}"}, 400)
    extra = set(body) - {"race"}
    if extra:
        return handler._json({"ok": False, "error":
                           f"只接受 race 一个字段，实际多给 {sorted(extra)}"}, 400)
    race = body.get("race", RACE)  # 无 body 时按对外约定的默认值，不是兜底
    if race not in RACES:
        return handler._json({"ok": False, "error":
                           f"race 只支持 {'/'.join(RACES)}，实际 {race!r}"}, 400)
    day = current_day()
    try:
        unmet = difficulty_refresh_blockers()
    except RuntimeError as exc:
        return handler._json({"ok": False, "error": f"前置自检失败：{exc}"}, 503)
    if day != current_day():
        return handler._json({"ok": False, "error":
                           f"请求日 {day} 已不是当前游戏日 {current_day()}，请重试"}, 409)
    if unmet:
        return handler._json({"ok": False, "unmet": unmet,
                           "error": "前置自检不满足：" + "；".join(unmet)}, 409)
    stamp = f"{day}-{uuid.uuid4().hex[:16]}"
    with DIFFICULTY_REFRESH_LOCK:
        if DIFFICULTY_REFRESH["state"] == "running":
            return handler._json({"ok": False, "status": "running",
                               "stamp": DIFFICULTY_REFRESH["stamp"],
                               "race": DIFFICULTY_REFRESH["race"],
                               "error": "已有取证在跑（"
                                        f"{DIFFICULTY_REFRESH['race']} difficulty-"
                                        f"{DIFFICULTY_REFRESH['stamp']}），不要重复发起"}, 409)
        DIFFICULTY_REFRESH.update(state="running", error=None, stamp=stamp, race=race)
    _s.emit("log", text=f"🔍 开始重新取证今日难度（{race} difficulty-{stamp}）")
    threading.Thread(target=run_difficulty_refresh, args=(stamp, day, race),
                     name="difficulty-refresh", daemon=True).start()
    handler._json({"ok": True, "status": "running", "race": race, "stamp": stamp}, 202)


def _daily_difficulties_refresh_state(handler) -> None:
    """GET /api/daily/difficulties/refresh：进程内单例状态的只读投影。"""
    with DIFFICULTY_REFRESH_LOCK:
        snapshot = dict(DIFFICULTY_REFRESH)
    handler._json({"ok": True, **snapshot})


def difficulties_refresh_state(handler) -> None:
    handler._daily_difficulties_refresh_state()


def difficulties_payload(handler) -> None:
    from daily_difficulty_catalog import catalog_payload
    handler._json({"ok": True, "catalogs": {race: catalog_payload(race)
                for race in ("moonlight", "jupiter")}})


def normal_session(handler) -> None:
    handler._daily_normal_session()


def difficulties_refresh(handler, body) -> None:
    handler._daily_difficulties_refresh(body)
