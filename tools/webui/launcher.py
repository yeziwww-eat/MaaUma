"""MaaUma 桌面控制台启动器。

效果：双击后
  1. 后台拉起 WebUI 服务（如果没在跑）
  2. 用 Edge/Chrome 的「应用模式」打开一个独立窗口（没有地址栏/标签页，看起来就是个桌面软件）
  3. 关掉窗口后服务继续留在后台（下次秒开）；加 --stop 可停掉服务

用法:
  python tools/webui/launcher.py            # 打开控制台窗口
  python tools/webui/launcher.py --stop     # 停止后台服务
  python tools/webui/launcher.py --browser  # 用默认浏览器打开（不装成应用窗口）
  python tools/webui/launcher.py --port 8800  # 换端口（默认 8765）

默认端口上的三种情况（双击场景，自动判定、不用问用户）：
  * 端口上应答的是**本树的服务** → 直接复用；
  * 本树的服务卡死 / 上次被强杀 → 杀掉重起；
  * 端口被别人的程序占用（别的树、别的软件一律算别人）→ 自己不杀，往后面
    找一个空闲端口并在输出里说明，绝不打开别人的页面。
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PORT = 8765
PORT = DEFAULT_PORT                      # main() 按 --port 改写
URL = f"http://127.0.0.1:{PORT}"         # main() 跟着 PORT 一起改写
PIDFILE = ROOT / "_debug" / "webui.pid"
LOGFILE = ROOT / "_debug" / "webui.log"
SERVER = ROOT / "tools" / "webui" / "server.py"
DEVICE_CONFIG = None                     # main() 按 --device-config 改写

EDGE_PATHS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]
CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]


def port_open(host: str = "127.0.0.1", port: int | None = None) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex((host, PORT if port is None else port)) == 0


def our_server_on_port(port: int | None = None, timeout: float = 4.0) -> bool:
    """端口上应答的是不是**本服务**。

    端口开着不等于我们的服务在：随便一个占 8765 的进程都会让旧逻辑
    「打开别人的页面」。所以真去 GET 一次 /api/state，命中我们那份
    state_payload() 的字段才算数。连不上 / 应答不是 JSON / 字段不对 → 不是我们。
    """
    import json
    import urllib.request

    url = f"http://127.0.0.1:{PORT if port is None else port}"
    try:
        with urllib.request.urlopen(f"{url}/api/state", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:
        return False
    # state_payload() 里 status 来自 STATE、sched 来自调度器快照、
    # engine_worker_alive 来自 Engine：三个都在才认这份应答。
    return isinstance(data, dict) and {"status", "sched", "engine_worker_alive"} <= set(data)


def find_free_port(start: int, tries: int = 50) -> int:
    """从 start+1 往后找第一个没人监听的端口；都占着就明确报错。"""
    for port in range(start + 1, start + 1 + tries):
        if not port_open(port=port):
            return port
    raise RuntimeError(f"端口 {start}+1..{start + tries} 全被占用，用 --port 指定一个空闲端口")


def tell_server_ui_opened() -> None:
    """让服务写一条「控制台已打开」日志——双击 vbs 后用户在窗口里能看到新动静。"""
    import urllib.request

    try:
        req = urllib.request.Request(
            f"{URL}/api/ui_open", data=b"{}", method="POST",
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=6).read()
    except Exception:
        pass


def find_browser() -> str | None:
    for p in EDGE_PATHS + CHROME_PATHS:
        if Path(p).exists():
            return p
    return None


# --------------------------------------------------------------- 窗口管理
NO_WINDOW = 0x08000000

# 找出「我们自己的」控制台窗口：用独立 profile 的 Edge/Chrome 应用模式进程
_WIN_QUERY = (
    "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' or Name='chrome.exe'\" | "
    "Where-Object { $_.CommandLine -like '*webui_profile*' -and $_.CommandLine -like '*--app=http*' } | "
    "ForEach-Object { $p = Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue; "
    "if ($p -and $p.MainWindowTitle) { '{0}|{1}' -f $_.ProcessId, $p.MainWindowTitle } }"
)


def _ps(cmd: str) -> str:
    """执行 PowerShell。输出按 GBK 解码——控制台重定向时 PowerShell 用系统代码页。"""
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
            capture_output=True, text=True, encoding="gbk", errors="replace",
            timeout=25, creationflags=NO_WINDOW,
        )
        return (r.stdout or "").strip()
    except Exception:
        return ""


def find_windows() -> list[tuple[int, str]]:
    """返回已打开的控制台窗口 [(pid, title)]。"""
    out: list[tuple[int, str]] = []
    for line in _ps(_WIN_QUERY).splitlines():
        line = line.strip()
        if "|" in line:
            pid, title = line.split("|", 1)
            if pid.strip().isdigit():
                out.append((int(pid), title.strip()))
    return out


def focus_window(pid: int) -> None:
    _ps(
        "Add-Type -MemberDefinition '[DllImport(\"user32.dll\")] public static extern bool "
        "SetForegroundWindow(System.IntPtr h);' -Name U -Namespace W > $null; "
        f"$p=Get-Process -Id {pid} $ErrorActionPreference; "
        "if($p){[W.U]::SetForegroundWindow($p.MainWindowHandle)}"
    )


def close_windows(keep_newest: bool = False) -> int:
    """关掉控制台窗口；keep_newest=True 时留下第一个（最新的）只切到前台。"""
    wins = find_windows()
    if not wins:
        return 0
    kept = wins[0] if keep_newest else None
    closed = 0
    for pid, _title in (wins[1:] if keep_newest else wins):
        subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                       capture_output=True, creationflags=NO_WINDOW)
        closed += 1
    if kept:
        focus_window(kept[0])
    return closed


def open_url(url: str) -> None:
    """用系统默认浏览器打开；失败只提示、不抛——双击场景要留下可用的 URL。"""
    try:
        os.startfile(url)  # noqa: S606
    except OSError as exc:
        print(f"⚠️ 打不开默认浏览器（{exc}）。请手动在浏览器打开：{url}", flush=True)


def open_window() -> None:
    """打开控制台窗口。

    每次都关掉旧窗口重新开一个——这样页面一定是新的（不会因为旧页面缓存
    而出现「点了没反应」「看不到新日志」这种假故障）。
    """
    closed = close_windows(keep_newest=False)

    exe = find_browser()
    if not exe:
        print("没找到 Edge/Chrome，用默认浏览器打开", flush=True)
        open_url(URL)
        return

    # --app 模式：独立窗口、无地址栏，视觉上就是一个桌面软件
    try:
        subprocess.Popen([
            exe, f"--app={URL}", "--window-size=1180,860",
            f"--user-data-dir={ROOT / '_debug' / 'webui_profile'}",
            "--no-first-run", "--no-default-browser-check",
        ], creationflags=NO_WINDOW)
    except OSError as exc:
        print(f"⚠️ 应用窗口起不来（{exc}）。改用默认浏览器/手动打开：{URL}", flush=True)
        open_url(URL)
        return
    time.sleep(1.5)
    msg = f"已打开控制台窗口：{URL}"
    if closed:
        msg += f"（关闭了 {closed} 个旧窗口）"
    print(msg, flush=True)


def resolve_py_libs() -> Path:
    """依赖目录：本树 py_libs → $MAA_PYLIBS → 两级上级 / 树根 的 py_libs。

    与 start-local-candidate.ps1:28-39 同一套顺序：候选树不自带 py_libs，
    依赖只读复用工作区那一份。**找不到就必须报错**——旧写法把
    ``<root>/py_libs`` 硬塞进 PYTHONPATH，候选树上是个不存在的目录，
    结果是「控制台能开、引擎 import 不到 maa、起来就是死的」。
    """
    local = ROOT / "py_libs"
    if local.is_dir():
        return local
    explicit = os.environ.get("MAA_PYLIBS", "").strip()
    if explicit:
        libs = Path(explicit).expanduser()
        if not libs.is_dir():
            raise RuntimeError(f"MAA_PYLIBS 不是目录：{explicit}")
        return libs
    tried = []
    for base in (ROOT.parent.parent, ROOT):     # 两级上级、然后用本树自身作根
        candidate = base / "py_libs"
        tried.append(candidate)
        if candidate.is_dir():
            return candidate
    raise RuntimeError(
        "找不到 py_libs（maa / MaaAgentBinary 依赖目录）。已找过：\n  "
        + "\n  ".join(str(p) for p in tried)
        + "\n修法：把依赖放到上面任一路径，或设置 MAA_PYLIBS=<依赖目录绝对路径>。"
    )


def start_server() -> None:
    libs = resolve_py_libs()
    LOGFILE.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    # 依赖目录与 agent 目录必须一起进 PYTHONPATH；MAA_PYLIBS 让 server.py
    # agent_pythonpath()（server.py:206-228）给 Agent 子进程用同一份依赖，不再猜。
    env["PYTHONPATH"] = rf"{libs};{ROOT / 'MaaUma' / 'assets' / 'agent'}"
    env["MAA_PYLIBS"] = str(libs)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    # 关键：服务必须跑在「隐藏的控制台」里。
    # 否则 pythonw 自身没有控制台，每次起子进程（adb / MaaFW / agent）时
    # Windows 都会新建一个可见的 Windows Terminal 窗口 → 表现为终端窗口一直往出弹。
    exe = sys.executable
    if exe.lower().endswith("pythonw.exe"):
        exe = exe[: -len("pythonw.exe")] + "python.exe"

    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0                      # SW_HIDE
    _rotate_log()
    print(f"依赖目录：{libs}")
    with open(LOGFILE, "ab") as log:
        try:
            proc = subprocess.Popen(
                [exe, "-u", str(SERVER), "--port", str(PORT), *_device_config_args()],
                stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                env=env, startupinfo=si, creationflags=subprocess.CREATE_NEW_CONSOLE,
            )
        except OSError as exc:
            print(f"❌ 服务进程起不来：{exc}")
            print(f"   命令行：{exe} {SERVER} --port {PORT}")
            print(f"   PYTHONPATH：{env['PYTHONPATH']}")
            raise
    PIDFILE.write_text(str(proc.pid), encoding="utf-8")
    print(f"服务已启动（端口 {PORT}，pid {proc.pid}），日志：{LOGFILE}")
    for _ in range(120):
        if port_open():
            return
        time.sleep(0.5)
    raise SystemExit("服务启动超时，看日志：%s" % LOGFILE)


def kill_orphan_agents() -> int:
    """杀掉残留的 agent 子进程（服务被强杀时会留下，会越积越多）。"""
    cmd = (
        "Get-CimInstance Win32_Process -Filter \"Name='python.exe' or Name='pythonw.exe'\" | "
        "Where-Object { $_.CommandLine -like '*MaaUma*agent*main.py*' } | "
        "ForEach-Object { $_.ProcessId }"
    )
    pids = [int(x) for x in _ps(cmd).split() if x.strip().isdigit()]
    for pid in pids:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                       capture_output=True, creationflags=NO_WINDOW)
    return len(pids)


def _looks_like_our_server(pid: str) -> bool:
    """确认这个 pid 真的是我们的服务。

    pid 会被系统复用：PID 文件放着不动，隔天开机那个号可能已经是别的程序，
    直接 taskkill /F 就会杀掉无关进程。
    """
    cmd = (
        "Get-CimInstance Win32_Process -Filter \"ProcessId=" + pid + "\" | "
        "Select-Object -ExpandProperty CommandLine"
    )
    line = _ps(cmd) or ""
    return ("server.py" in line) or ("launcher.py" in line) or ("MaaUma" in line)


def _rotate_log(max_bytes: int = 20 * 1024 * 1024) -> None:
    """日志超过 20MB 就轮转一份，长期挂机不至于把磁盘写满。"""
    try:
        if LOGFILE.exists() and LOGFILE.stat().st_size > max_bytes:
            bak = LOGFILE.with_suffix(".log.1")
            bak.unlink(missing_ok=True)
            LOGFILE.rename(bak)
    except Exception:
        pass


def stop_server() -> None:
    if PIDFILE.exists():
        pid = PIDFILE.read_text(encoding="utf-8").strip()
        if pid.isdigit():
            if _looks_like_our_server(pid):
                subprocess.run(["taskkill", "/PID", pid, "/F"],
                               capture_output=True, creationflags=NO_WINDOW)
                print(f"已停止服务 pid {pid}")
            else:
                print(f"⚠️ pid {pid} 已不是我们的服务（可能被系统复用），跳过不杀")
        PIDFILE.unlink(missing_ok=True)
    else:
        print(f"没有记录的 pid；如果服务还在跑，用 netstat -ano | findstr :{PORT} 查")
    n = kill_orphan_agents()
    if n:
        print(f"已清理 {n} 个残留 agent 进程")


def _stale_own_server() -> bool:
    """pid 文件里的进程还活着、且跑的确实是**本树**的 server.py → 本服务卡死的僵尸。

    只给「查不到监听 pid」的兜底用；判定口径与 serves_this_tree() 一致，
    不是本树的进程一律算别人。
    """
    if not PIDFILE.exists():
        return False
    pid = PIDFILE.read_text(encoding="utf-8").strip()
    return pid.isdigit() and serves_this_tree(int(pid))


def _await_our_server(seconds: float = 15.0) -> bool:
    """起完服务后确认应答的确实是我们（端口被抢的极端时序也能发现）。"""
    for _ in range(int(seconds / 0.5)):
        if our_server_on_port():
            return True
        time.sleep(0.5)
    return False


def listener_pid(port: int) -> int | None:
    """监听该端口的进程 pid；查不到就 None（调用方按「外来占用」处理）。"""
    cmd = (
        "Get-NetTCPConnection -State Listen -LocalPort " + str(port) +
        " -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty OwningProcess"
    )
    line = _ps(cmd).strip()
    return int(line) if line.isdigit() else None


def serves_this_tree(pid: int) -> bool:
    """这个 pid 跑的确实是**本树**的 server.py。

    /api/state 的字段只能证明「是 MaaUma 的服务」——同一个工作区里可能有别的
    候选树/正式树也在跑同一套服务，光看字段会把别人的进程当自己的复用，
    于是打开的还是别人那份代码的页面。用命令行里的 server.py 绝对路径认亲。
    """
    cmd = (
        "Get-CimInstance Win32_Process -Filter \"ProcessId=" + str(pid) + "\" | "
        "Select-Object -ExpandProperty CommandLine"
    )
    return str(SERVER).lower() in (_ps(cmd) or "").lower()


def _device_config_args() -> list[str]:
    """把 --device-config 原样转给服务进程（向导写出的配置文件由启动脚本指定）。"""
    return [] if not DEVICE_CONFIG else ["--device-config", str(DEVICE_CONFIG)]


def main() -> int:
    global PORT, URL, DEVICE_CONFIG
    ap = argparse.ArgumentParser()
    ap.add_argument("--stop", action="store_true")
    ap.add_argument("--browser", action="store_true", help="用默认浏览器打开")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT,
                    help=f"监听端口（默认 {DEFAULT_PORT}）")
    ap.add_argument("--device-config", default=None,
                    help="设备配置文件；缺省时服务自己用 <本树>/device.local.json")
    args = ap.parse_args()
    PORT = args.port
    URL = f"http://127.0.0.1:{PORT}"
    DEVICE_CONFIG = args.device_config

    if args.stop:
        close_windows()
        stop_server()
        return 0

    if port_open():
        pid = listener_pid(PORT)
        # 是本树的进程？查不到 pid 时退回 pid 文件记录兜底（同样只认本树）。
        ours = serves_this_tree(pid) if pid is not None else _stale_own_server()
        if ours:
            if our_server_on_port():
                print(f"服务已在运行（pid {pid}）：{URL}", flush=True)
            else:
                # 本树的服务卡死/上次被强杀 → 原地重起，别让用户面对「假活着」。
                # pid 上面已证实是本树的进程，直接杀（pid 文件可能已经不在了，
                # 只靠 stop_server() 会漏掉这个监听者，新服务就绑不上端口）。
                print(f"服务无应答（pid {pid}），正在重启…", flush=True)
                close_windows()
                if pid is not None:
                    subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                                   capture_output=True, creationflags=NO_WINDOW)
                stop_server()
                time.sleep(1)
                start_server()
        else:
            # 端口上是别人的程序（含别的树的控制台）：不打开别人的页面，也不 taskkill 它
            PORT = find_free_port(PORT)
            URL = f"http://127.0.0.1:{PORT}"
            print(f"⚠️ 端口 {args.port} 已被别的程序占用（pid {pid}），改用空闲端口 {PORT}", flush=True)
            start_server()
    else:
        start_server()

    if not _await_our_server():
        print(f"⚠️ 端口 {PORT} 上没有应答本服务，日志：{LOGFILE}", flush=True)

    tell_server_ui_opened()

    if args.browser:
        open_url(URL)
        return 0

    open_window()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
