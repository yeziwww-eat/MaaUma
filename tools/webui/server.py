"""MaaUma 可视化界面服务端（零依赖：只用标准库 + 已有的 maa/PIL/numpy）。

启动:
    python tools/webui/server.py --port 8765
然后浏览器打开 http://127.0.0.1:8765

设计要点:
  * 常驻一个 AdbController + Resource + Tasker，截图/OCR 都是毫秒级，不像脚本那样每步重连
  * 后台单线程任务队列：一次跑一批任务，跑之前可先执行「回到主页面」
  * 前端通过 SSE(/api/events) 收节点级日志，通过 /api/shot.png 轮询实时画面
  * 任何任务失败不会拖垮服务，错误写进日志与 state
"""

from __future__ import annotations

import argparse
import json
import os
import collections
import queue
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# 本文件三种起法都要能用：`python tools/webui/server.py`（身份 __main__，没有包）、
# `import webui.server`、`import tools.webui.server`。包内模块一律用相对 import（这样
# 两种入口各自只有一份模块、不会出现两套 STATE/ENGINE），而脚本身份下相对 import
# 需要先有 __package__：把 tools/ 补进 sys.path 后自称 `webui` 包即可。
if not __package__:                     # 直接跑脚本 / runpy：没有父包
    _TOOLS_PARENT = str(Path(__file__).resolve().parents[1])
    if _TOOLS_PARENT not in sys.path:
        sys.path.insert(0, _TOOLS_PARENT)
    __package__ = "webui"

ROOT = Path(__file__).resolve().parents[2]
ASSET = ROOT / "MaaUma" / "assets" / "resource"
INTERFACE = ROOT / "MaaUma" / "assets" / "interface.json"
# 任务载荷是静态表，但 /api/tasks 每个请求都重新 read + json.loads 一遍；
# 按 mtime 缓存：文件一改（改表/重新部署）下一次请求就失效，不用重启服务。
_INTERFACE_PAYLOAD: "tuple[int, dict] | None" = None
ADDR = "127.0.0.1:16416"
PKG = "com.komoe.umamusumeofficial"
WEB_DIR = Path(__file__).resolve().parent
CFG_FILE = WEB_DIR / "scheduler.json"

# ---- 骨架新页的静态资源（`/` 与 /skeleton.html 与本层离线 UMD）----
# 骨架页现在是正式入口：`/` 直接发它；旧页保留在 /index.html，一行不动，随时能回去对照。
# 同一份文件两个路由（`/` 与 /skeleton.html）指向它，别只留其一。
# vendor 只放 Element Plus / Vue 的 UMD 产物，白名单靠后缀收敛（不放 .map/.woff2，
# 也不做目录列举——列不出来就不会误把别人的文件发出去）。
SKELETON_FILE = WEB_DIR / "skeleton.html"
FAVICON_FILE = WEB_DIR / "favicon.ico"
VENDOR_DIR = WEB_DIR / "vendor"
VENDOR_PREFIX = "/vendor/"
# 后缀 → Content-Type。键就是白名单本身：不在表里一律 404，不按"能读到就发"。
VENDOR_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
}

# ---- D8 隔离每日会话只读读回（GET /api/daily/normal/session）----
# 默认关闭：只有要查这份运行副本自己产出的双批隔离会话时才显式开启，正式 /api/sched
# 一行不改，启动脚本也不改。开启方式是**起进程时带上这个环境变量**（只对本进程有效）：
#   PowerShell : $env:MAAUMA_DAILY_NORMAL_READBACK = "1"; python tools\webui\server.py
#   cmd.exe    : set MAAUMA_DAILY_NORMAL_READBACK=1 && python tools\webui\server.py
#   一次性调用 : $env:MAAUMA_DAILY_NORMAL_READBACK = "1"; .\启动控制台.bat
# 未设置或不是 "1" 时该接口按 409 关闭并回显这段启动方法（网页「隔离每日会话读回」
# 一栏也是同一句），其余路由与生产轮询完全不变。
DAILY_NORMAL_READBACK = os.environ.get("MAAUMA_DAILY_NORMAL_READBACK", "").strip() == "1"
READBACK_DISABLED = ("隔离每日会话读回未启用（默认关闭）：先以 "
                     "$env:MAAUMA_DAILY_NORMAL_READBACK = \"1\" 启动本副本"
                     "（cmd 用 set MAAUMA_DAILY_NORMAL_READBACK=1）后再刷新")
# 只读读回只认环回对端与环回 Host：远端页面借浏览器看本机副本时不会串到别的身份。
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")

# ---- 育成留档（tools/runs.py）：只读旁路数据，坏了也不能把服务搞挂 ----
# launcher 用 `python tools/webui/server.py` 起服务，此时 sys.path[0] 是 tools/webui，
# 看不到 tools/runs.py（scheduler.py 里那句 `import runs` 也是同一个原因才一直失败）。
# 所以先把 tools/ 补进 sys.path 再 import，和 tools/replay.py 的做法一致；
# 任何异常都收敛成「模块不可用」，接口退化成空列表，不影响其它路由。
_TOOLS_DIR = str(ROOT / "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)
from device import load_runtime_config, resolve_mumu_address
from device_config import DeviceConfigError
from game_maintenance import GameMaintenance, MAINTENANCE_RC
from device_lease import DeviceLease
from feature_runtime import is_unverified_feature
from task_loading_monitor import (GameLoadingMonitor, GameLoadingCancelled, GameForegroundLost,
                                  GameCheckpointFailed, CHECKPOINT_FAILED_RC)
from game_loading import GameLoadingTimeout

LOADING_TIMEOUT_RC = 76
GAME_EXIT_RC = 77
_FEATURE_SCRIPTS = {"daily_race_run.py": "daily_race", "legend_run.py": "daily_legend",
                    "shop_run.py": "monthly_shop", "tour_run.py": "nationwide_tour",
                    "story_run.py": "story"}

try:
    import runs as _RUNS
except Exception as _runs_exc:      # noqa: BLE001 —— 留档是旁路，任何错都只能降级
    _RUNS = None
    try:
        print(f"[webui] 留档模块不可用（{_runs_exc}），/api/runs 将返回空数据", flush=True)
    except Exception:
        pass

# 一次接口要读两遍文件（runs.load + runs.stats），用锁把这两个读动作串起来，
# 免得同一进程里多个窗口同时请求时读到「一半旧一半新」的两份数据。
# 写侧由 runs.py 自己的 _WRITE_LOCK + 原子替换保证，不归这把锁管。
RUNS_LOCK = threading.Lock()

# 资源栏 ROI（720x1280 实测）
# TP 只框「当前/上限」再放大，避免倒计时粘连
ROI_TP_UP = (268, 22, 100, 58)
# RP 整行，放大 2 倍后 OCR 会把「還剩1:51:09」和「4/5」分成两块
ROI_RP_ROW = (420, 18, 210, 64)
ROI_CURRENCY = (190, 75, 480, 45)
_TIMER = re.compile(r"\d+(?:[:：]\d+){1,2}")
_RATIO = re.compile(r"(\d+)\s*/\s*(\d+)")
_RP_LAST = re.compile(r"(\d)\s*/\s*5")
_MONEY = re.compile(r"^\d{1,3}(?:,\d{3})+$")

# 全仓没有 EVENTS.get()：Queue 只放不取，涨满 4000 条后每条 emit 都撞 queue.Full。
# 换成定长 deque，最老的自己滚掉，写入永不失败也不需要 try。
EVENTS: "collections.deque[dict]" = collections.deque(maxlen=4000)
# 日志历史：新窗口/刷新后要把之前的日志补上，否则用户双击打开看到的是空面板，
# 会以为「服务没起来 / 啥都没发生」。
HISTORY: "collections.deque[dict]" = collections.deque(maxlen=500)
SUBSCRIBERS: "list[queue.Queue[dict]]" = []      # 每个 SSE 连接一个队列，避免多窗口抢事件
SUB_LOCK = threading.Lock()
STATE_LOCK = threading.Lock()
STATE = {
    "status": "starting",   # starting | idle | running | stopping | error
    "current": None,
    "queue": [],
    "last_error": None,
    # 体检时读不出设备配置留下的那条临时错误（正文见 _note_config_error）。
    # 单独立一份是为了自愈时只回收自己写的这条，不误清任务的失败理由。
    "config_error": None,
    "nodes": [],            # 当前任务节点轨迹
    "metrics": {},
    "last": None,           # 最近一次任务的执行结果（调度器用）
    "game_alive": None,
    "server_started": time.strftime("%Y-%m-%d %H:%M:%S"),
}

STARTED_AT = time.time()

# Maa 框架/agent 的日志噪声前缀（这些确实没必要刷进界面）
_MAA_NOISE = ("[ERR]", "[WRN]", "[INF]", "[DBG]", "[TRC]", "[MAA]", "[maa]")

# Agent 子进程：连接尝试次数 / 间隔 / 退出确认超时
_AGENT_CONNECT_ATTEMPTS = 60
_AGENT_CONNECT_INTERVAL = 0.3
_AGENT_EXIT_TIMEOUT = 5.0

# 设备/游戏体检缓存区间（秒）：前端 2 秒轮询一次，健康时拉到 5 秒才真省 adb 进程，
# 失败立刻压回 2.0，让掉线当轮可见。
_DEVICE_CACHE_MIN = 2.0
_DEVICE_CACHE_MAX = 5.0

# 落盘/读盘坏掉会每 2 秒刷一次屏：下面各处在首次失败时打标记，只报一次。
def emit(kind: str, **kw) -> None:
    ev = {"type": kind, "ts": time.strftime("%H:%M:%S"), **kw}
    if kind == "log":
        HISTORY.append(ev)
    with SUB_LOCK:
        subs = list(SUBSCRIBERS)
    for q in subs:
        try:
            q.put_nowait(ev)
        except queue.Full:
            pass
    EVENTS.append(ev)             # 兼容：仍留一份给老的读取者
    if kind == "log":
        print(f"[{ev['ts']}] {kw.get('text', '')}", flush=True)

def set_state(**kw) -> None:
    with STATE_LOCK:
        STATE.update(kw)
    emit("state", **{k: v for k, v in kw.items()})

# ---------------------------------------------------------------- 设备与控制
class _Stopped(Exception):
    """内部用：任务被用户主动停止（不是失败，不要记成异常）。"""

class _ShutdownRevoked(Exception):
    """R9-A6：出队检查之后、取设备锁之前看到关停 —— 作业整份撤销，不碰设备。"""

class DeviceAccessClosed(RuntimeError):
    """关停已开始：拒绝新的设备访问，避免归还标准锁之后还有线程碰设备。"""

from . import (runtime_support, http_common, process_control)
# 引擎按关注点分在 engine_*.py；这里是唯一的多重继承点，搬走的代码仍是 Engine 的方法，
# self 语义与 patch.object(server.Engine, ...) 都不变。
from .engine_research import _EngineResearch
from .engine_lifecycle import _EngineLifecycle
from .engine_metrics import _EngineMetrics
from .engine_ledger import _EngineLedger
from .engine_loading import _EngineLoading
from .engine_script import _EngineScript
from .engine_shutdown import _EngineShutdown
from .engine_worker import _EngineWorker
from .engine_device_gate import _EngineDeviceGate

class Engine(    _EngineResearch,
    _EngineLifecycle,
    _EngineMetrics,
    _EngineLedger,
    _EngineLoading,
    _EngineScript,
    _EngineShutdown,
    _EngineWorker,
    _EngineDeviceGate,):
    pass

ENGINE = Engine()

# 相对 import：脚本与两种包入口拿到的都是同一个 Scheduler 类（不再靠 try/except 兜）。
from .scheduler import Scheduler

SCHED = None  # constructed only after the exclusive listening socket is bound

# Same layout as the formal service: ``tools/webui/state``. Overridable only by the
# isolated HTTP harness; main() never passes a caller path.
STATE_ROOT = WEB_DIR / "state"
from . import (routes_daily, routes_legend, routes_static, routes_state, routes_loading, routes_events, routes_setup, routes_tasks, routes_settings)
# ---------------------------------------------------------------- HTTP 处理
class Handler(BaseHTTPRequestHandler):
    server_version = "MaaUmaUI/1.0"

    def log_message(self, fmt, *args):  # 静音默认访问日志
        return

    def handle_one_request(self) -> None:
        """客户端（浏览器/curl）中途断开时静默收尾，不要打 Traceback。"""
        try:
            super().handle_one_request()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            self.close_connection = True

    # -- 薄转发：实现在各模块，调用点保持 self.xxx 不变 --
    def _apply_saved_setup(self, *a, **k): return routes_setup._apply_saved_setup(self, *a, **k)
    def _body(self, *a, **k): return http_common._body(self, *a, **k)
    def _daily_difficulties_refresh(self, *a, **k): return routes_daily._daily_difficulties_refresh(self, *a, **k)
    def _daily_difficulties_refresh_state(self, *a, **k): return routes_daily._daily_difficulties_refresh_state(self, *a, **k)
    def _daily_normal_session(self, *a, **k): return routes_daily._daily_normal_session(self, *a, **k)
    def _file(self, *a, **k): return http_common._file(self, *a, **k)
    def _json(self, *a, **k): return http_common._json(self, *a, **k)
    def _report_now(self, *a, **k): return routes_tasks._report_now(self, *a, **k)
    def _restart_game(self, *a, **k): return routes_tasks._restart_game(self, *a, **k)
    def _setup_get(self, *a, **k): return routes_setup._setup_get(self, *a, **k)
    def _setup_loopback(self, *a, **k): return http_common._setup_loopback(self, *a, **k)
    def _setup_post(self, *a, **k): return routes_setup._setup_post(self, *a, **k)
    def _sse(self, *a, **k): return routes_events._sse(self, *a, **k)
    def _vendor(self, *a, **k): return routes_static._vendor(self, *a, **k)
    def runs_payload(self, *a, **k): return routes_state.runs_payload(self, *a, **k)
    def state_payload(self, *a, **k): return routes_state.state_payload(self, *a, **k)
    def tasks_payload(self, *a, **k): return routes_state.tasks_payload(self, *a, **k)

    def do_GET(self) -> None:
        p = self.path.split("?")[0]
        try:
            if p == "/index.html":
                return routes_static.index_page(self)
            elif p in ("/", "/skeleton.html"):
                return routes_static.skeleton_page(self)
            elif p == "/favicon.ico":
                return routes_static.favicon(self)
            elif p.startswith(VENDOR_PREFIX):
                return routes_static.vendor_route(self, p)
            elif p in ("/api/loading/permit", "/api/loading/state"):
                return routes_loading.loading_permit_or_state(self, p)
            elif p == "/api/tasks":
                return routes_state.tasks_route(self)
            elif p == "/api/state":
                return routes_state.state_route(self)
            elif p.startswith("/api/setup/"):
                return routes_setup.setup_get(self, p)
            elif p == "/api/shot.png":
                return routes_state.shot_png(self)
            elif p == "/api/events":
                return routes_events.events_route(self)
            elif p == "/api/sched":
                return routes_tasks.sched_snapshot(self)
            elif p == "/api/settings":
                return routes_settings.settings_get(self)
            elif p == "/api/daily/difficulties/refresh":
                return routes_daily.difficulties_refresh_state(self)
            elif p == "/api/daily/difficulties":
                return routes_daily.difficulties_payload(self)
            elif p == "/api/daily/normal/session":
                return routes_daily.normal_session(self)
            elif p == "/api/shop/catalog":
                return routes_legend.shop_catalog(self)
            elif p == "/api/resources":
                return routes_settings.resources_get(self)
            elif p == "/api/refill":
                return routes_settings.refill_get(self)
            elif p == "/api/legend/catalog":
                return routes_legend.legend_catalog(self)
            elif p == "/api/runs":
                return routes_state.runs_route(self)
            else:
                self._json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception as exc:
            try:
                emit("log", text=f"⚠️ 接口异常 GET {p}：{exc}")
                if p == "/api/daily/normal/session":
                    # 专用端点自己已把可预期的外部失败收成 4xx；还能落到这里的只剩
                    # 未预期的内部异常，必须给明确的非 200——网页按 ok 判定，落回 200
                    # 会被当成成功去读字段。原文可能带主机路径，正文只报固定话术。
                    self._json({"ok": False, "error": "隔离会话读回内部异常（详见服务日志）"}, 500)
                elif p.startswith("/api/setup/"):
                    # 向导的可预期失败已在 ``_setup_post`` 自己收敛成 400；能落到这里的
                    # 只剩未预期的内部异常，必须给非 200，别让界面当成「验过了」。
                    self._json({"ok": False, "error": "向导接口内部异常（详见服务日志）"}, 500)
                else:
                    self._json({"ok": False, "error": str(exc)})
            except OSError:
                pass

    def do_POST(self) -> None:
        p = self.path.split("?")[0]
        try:
            try:
                body = self._body()
            except json.JSONDecodeError as exc:
                # 向导要区分「请求体不合法」与「服务坏了」：只有它按 400 的字段三件套回，
                # 其余路由维持原状（继续上抛给下面的兜底，行为一个字节都不变）。
                if not p.startswith("/api/setup/"):
                    raise
                return self._json({"ok": False, "field": "body", "actual": str(exc),
                                   "expected": "JSON 对象",
                                   "error": "请求体不是合法 JSON"}, 400)
            if p.startswith("/api/setup/"):
                return routes_setup.setup_post(self, body)
            if p == "/api/run":
                return routes_tasks.run_tasks(self, body)
            elif p == "/api/stop":
                return routes_tasks.stop(self)
            elif p == "/api/metrics":
                return routes_tasks.metrics(self)
            elif p == "/api/resources/sync":
                return routes_settings.resources_sync(self)
            elif p == "/api/resources":
                return routes_settings.resources_post(self, body)
            elif p == "/api/ui_open":
                return routes_tasks.ui_open(self)
            elif p == "/api/restart_game":
                return routes_tasks.restart_game_route(self)
            elif p == "/api/sched/start":
                return routes_tasks.sched_start(self)
            elif p == "/api/sched/stop":
                return routes_tasks.sched_stop(self)
            elif p == "/api/refill/approve":
                return routes_settings.refill_approve(self)
            elif p == "/api/refill/clear":
                return routes_settings.refill_clear(self)
            elif p == "/api/refill/reject":
                return routes_settings.refill_reject(self)
            elif p == "/api/sched/run_now":
                return routes_tasks.sched_run_now(self, body)
            elif p == "/api/sched/cancel":
                return routes_tasks.sched_cancel(self, body)
            elif p == "/api/sched/toggle":
                return routes_tasks.sched_toggle(self, body)
            elif p == "/api/sched/set_next":
                return routes_tasks.sched_set_next(self, body)
            elif p == "/api/sched/clear":
                return routes_tasks.sched_clear(self)
            elif p == "/api/settings":
                return routes_settings.settings_post(self, body)
            elif p == "/api/daily/difficulties":
                return routes_daily.difficulties_refresh(self, body)
            elif p == "/api/legend/name/request":
                return routes_legend.legend_name_request(self, body)
            elif p == '/api/shop/request':
                return routes_legend.shop_request(self, body)
            elif p == '/api/story/notify':
                return routes_legend.story_notify(self, body)
            elif p == "/api/notify_test":
                return routes_settings.notify_test(self)
            elif p == "/api/report_now":
                return routes_tasks.report_now_route(self)
            else:
                self._json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception as exc:
            try:
                emit("log", text=f"⚠️ 接口异常 POST {p}：{exc}")
                if p.startswith("/api/setup/"):
                    self._json({"ok": False, "error": "向导接口内部异常（详见服务日志）"}, 500)
                else:
                    self._json({"ok": False, "error": str(exc)})
            except OSError:
                pass

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--device-config", default=None,
                    help="设备配置文件（默认 <本树>/device.local.json，首次启动向导写出）")
    args = ap.parse_args()
    device_config = process_control._apply_device_config(args.device_config)
    print(f"设备配置：{device_config or '（无：等向导或 MAA_DEVICE_CONFIG 给出）'}", flush=True)

    # Bind exclusively before booting an engine or starting scheduler threads.
    # Windows SO_REUSEADDR permits multiple listeners on the same port, which
    # can otherwise run independent schedulers against the same device.
    class ExclusiveHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = False

        def server_bind(self):
            if os.name == 'nt':
                import socket
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    httpd = ExclusiveHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    bound_host, bound_port = httpd.server_address[:2]
    permit_host = "127.0.0.1" if bound_host in ("0.0.0.0", "::") else bound_host
    ENGINE._loading_url = f"http://{permit_host}:{bound_port}/api/loading/permit"
    global SCHED
    SCHED = Scheduler(ENGINE)
    # Opt-in session ownership (fix increment over the sealed R9 bytes): the
    # console holds the workspace standard device lock for its whole lifetime, so
    # Engine.boot / read_metrics / anchor_ledger and the health poll cannot reach
    # the device while another cooperating owner holds it.  Off unless the
    # operator sets MAAUMA_SESSION_LEASE=1; refuse to boot rather than double-own.
    session_lease = None
    if os.environ.get("MAAUMA_SESSION_LEASE", "").strip() == "1":
        from device_lease import DeviceBusy, claim_session
        try:
            session_lease = claim_session()
        except DeviceBusy as exc:
            # The listener is already bound here, so hand the port back before
            # refusing: a refused start must not leave the socket held.
            httpd.server_close()
            print(f"启动失败：设备已被其他协作进程占用（会话租约）：{exc}", flush=True)
            return 3
        print(f"🔒 会话租约已取得：{session_lease.path}", flush=True)
    # Everything from here to serve_forever() returning runs inside the hand-back
    # scope.  The catalog install, the engine boot, the scheduler restore and the
    # serving loop can all raise; every one of them must still give the bound port
    # and the device lease back, so none of them may sit outside this finally.
    exit_code = 0
    try:
        # Bind already happened; load the trusted catalog index before serving any route.
        routes_legend.install_legend_name_source()
        try:
            ENGINE.boot()
        except Exception as exc:
            # The configured idle policy may have shut down MuMu before the
            # assistant itself restarted. Wake only the configured emulator, then
            # retry initialization once; never submit a game task from here.
            if str(exc) != '模拟器连接失败（已尝试 RawByNetcat 与默认截图方式）' or ENGINE.worker.is_alive():
                set_state(status="error", last_error=str(exc))
                print(f"启动失败：{exc}", flush=True)
            else:
                print(f"引擎首次启动失败：{exc}；尝试唤醒模拟器后重试一次", flush=True)
                try:
                    from power import ensure_vm
                    if not ensure_vm():
                        raise RuntimeError("模拟器未就绪，无法初始化引擎") from exc
                    ENGINE.boot()
                except Exception as retry_exc:
                    set_state(status="error", last_error=str(retry_exc))
                    print(f"启动失败：{retry_exc}", flush=True)

        exit_code = 0
        if not ENGINE.worker.is_alive() and session_lease is not None:
            # 设备模式：引擎没起来就不再开工。旧行为（零设备空配置时带着 error
            # 状态继续服务七个只读端点）保留在下面的 else 分支里。
            set_state(status="error", last_error="引擎未就绪")
            print("启动失败：引擎未就绪，设备模式拒绝服务并归还标准锁", flush=True)
            exit_code = 4
        else:
            if ENGINE.worker.is_alive():
                SCHED.restore_after_boot()
            print(f"🌐 MaaUma 控制台: http://{args.host}:{args.port}", flush=True)
            try:
                httpd.serve_forever()
            except KeyboardInterrupt:
                pass
    finally:
        # 关停顺序的唯一实现：设备访问先收尾（拒绝新调用 → 在途借用 →
        # 停止标记拒绝新派发 → Worker 退出信号与 join → 设备子脚本整棵退出 →
        # 启动锚定线程）→ 终止 Agent 并 wait → 关监听器 → 最后归还标准锁并核对。
        # drained=False 时不显式放锁，也不得被当成归还成功。
        drained, released = process_control._shutdown_scope(ENGINE, httpd, session_lease)
        if not drained or not released:
            exit_code = 5
    return exit_code

if __name__ == "__main__":
    raise SystemExit(main())
