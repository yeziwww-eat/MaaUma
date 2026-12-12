"""首次启动向导的后端：安装根探测 / 配置静态校验 / 连上后体检 / 保存配置。

只服务 ``tools/webui/server.py`` 的 ``/api/setup/*``：不参加引擎（不 import maa、
不建 controller、不写离线测试）。外部边界全在 ``_device_fields``：

  1. 请求体形状（必须是对象、只认三个字段、类型对得上）；
  2. 路径与索引交给 ``device_config.load_device_config`` 静态校验（不 spawn、不写盘、
     不建 socket），**保存前**和**试连前**都过一遍；
  3. 试连只走 ``tools/power.py status`` 子进程，就绪判据只看输出里有没有「ADB: 可连」，
     退出码 0/1/2 分别对「跑完了」「连不上」「配置被拒」——三种结果彼此区分，不合并。

安装根**不读注册表**（``InstallLocation`` 已失效，实测指向不存在的目录）：按「现有配置里的
``mumu_manager_executable`` 上级 → 盘符 × ``MuMu`` → ProgramFiles 下两个常见目录」的顺序逐个
试候选，每个候选只认**它自己**下面（或它那份 ``nx_main\\mumu模拟器.lnk`` 的 Target 反推结果）
确实有 ``nx_main\\adb.exe``，第一个成立的胜出。全都不成立就报 ``reason`` 让人手填。

为什么不用 ``adb devices`` 的第一条：5037 上还挂着别人的设备条目（实测 5 条，含
``emulator-5556``），第一条往往不是目标实例，所以体检一律按 ``-s <地址>`` 指定。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from device import PKG, SCREEN_H, SCREEN_W, screen_size_ok
from device_config import DeviceConfigError, load_device_config

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
CONFIG_PATH = ROOT / "device.local.json"
# 安装根的候选来源（不做注册表，也不做全盘遍历）：盘符逐个试、ProgramFiles 两个常见位置，
# 每个候选都必须「自己下面真有 nx_main\adb.exe」才成立，避免同名空目录冒充。
DRIVES = ("C", "D", "E", "F", "G")
MUMU_DIR = "MuMu"
PROGRAM_SUBDIRS = (r"Netease\MuMuPlayer-12.0", "MuMuPlayer-12.0")
# 候选根下的相对路径：adb.exe 是成立判据，.lnk 是 Target 反推的兜底。
ADB_REL = Path("nx_main") / "adb.exe"
MUMU_LNK_REL = Path("nx_main") / "mumu模拟器.lnk"
MANAGER_REL = Path("nx_main") / "MuMuManager.exe"
NO_ROOT_REASON = "未找到 MuMu 安装目录，请检出后手填"
# adb.exe 单独拿走会跑不起来：这两个 DLL 必须同目录存在。
ADB_DLLS = ("AdbWinApi.dll", "AdbWinUsbApi.dll")
FIELDS = ("adb_executable", "mumu_manager_executable", "instance_index")
# 分辨率接口的入参：``instance_index`` 必需；两个可执行文件与模式是选填（向导会顺带发，
# 只给 index 也要能跑，那时可执行文件从现有配置或安装根自查）。
RESOLUTION_FIELDS = ("instance_index", "adb_executable", "mumu_manager_executable",
                     "resolution_mode")
# MuMu 的 resolution_mode 枚举值：phone.3 = 720×1280@320，正是识别标定的竖屏尺寸。
# 配置里存的是转置的 1280:720，不可信；唯一验收依据是设备上的 ``wm size``。
RESOLUTION_MODE = "phone.3"
RESOLUTION_TARGET = f"{SCREEN_W}x{SCREEN_H}"
# 管理器自己的失败话术：除了非 0 退出，这三种输出同样算失败（实测此时退出码仍是 0）。
MANAGER_FAIL_MARKS = ("key not writable", "player setting value invalid",
                      "param value invalid")
# 重启后等 adb 回来的上限（秒）与轮询间隔；连上之后再等 wm size 落到目标值一小会儿
# （重启刚回来的一瞬可能还是旧值，读一次就判会把"还没生效完"误报成失败）。
RECONNECT_LIMIT = 90.0
RECONNECT_INTERVAL = 1.5
SETTLE_LIMIT = 20.0
SETTLE_INTERVAL = 1.0
# 端口预算的规律（16384 + 32 * index）；优先读 .nemu 里真实的 ADB_PORT 转发项。
ADB_PORT_BASE = 16384
ADB_PORT_STEP = 32
_NEMU_PORT = re.compile(r'name="ADB_PORT"[^>]*hostport="(\d+)"')
_ADB_READY = re.compile(r"ADB:\s*可连")
_PHYSICAL = re.compile(r"Physical size:\s*(\d+)\s*x\s*(\d+)")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class SetupRefused(Exception):
    """外部输入的边界拒绝：始终带 field/actual/expected，由路由回 400。"""

    status = 400

    def __init__(self, field: str, actual, expected, message: str) -> None:
        super().__init__(message)
        self.field, self.actual, self.expected, self.message = field, actual, expected, message

    def payload(self) -> dict:
        return {"ok": False, "field": self.field, "actual": self.actual,
                "expected": self.expected, "error": self.message}


def _run(argv: list[str], *, timeout: float, env: dict | None = None):
    """一个 argv 起的子进程；绝不拼 shell 命令（安装路径含中文与空格）。"""
    return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, shell=False,
                          env=env, creationflags=_NO_WINDOW)


# --------------------------------------------------------------- 安装根探测
def _has_adb(root: Path) -> bool:
    """候选根的成立判据：它下面真有 ``nx_main\\adb.exe``。"""
    return (root / ADB_REL).is_file()


def _root_from_existing_config() -> tuple[Path | None, str | None]:
    """现有 ``device.local.json`` 里配过的管理器，用它的上级上级当根（配过就最可信）。"""
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None, f"现有配置不存在：{CONFIG_PATH}"
    except OSError as exc:
        return None, f"现有配置读不了（{exc.__class__.__name__}）"
    except ValueError:
        return None, "现有配置不是合法 JSON"
    raw = data.get("mumu_manager_executable") if isinstance(data, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return None, "现有配置里没有 mumu_manager_executable"
    root = Path(raw).parent.parent
    if not _has_adb(root):
        return None, f"现有配置的管理器上级没有 nx_main\\adb.exe：{root}"
    return root, None


def _root_from_install_config(install_config: Path) -> tuple[Path | None, str | None]:
    """读一份 ``install_config.json`` 的 ``product.install_dir``，并要求它下面真有 adb.exe。"""
    try:
        data = json.loads(install_config.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None, f"安装配置不存在：{install_config}"
    except OSError as exc:
        return None, f"安装配置读不了（{exc.__class__.__name__}）"
    except ValueError:
        return None, f"安装配置不是合法 JSON：{install_config}"
    product = data.get("product") if isinstance(data, dict) else None
    raw = product.get("install_dir") if isinstance(product, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return None, f"安装配置里没有 product.install_dir：{install_config}"
    root = Path(raw)
    if not _has_adb(root):
        return None, f"product.install_dir 下没有 nx_main\\adb.exe：{raw}"
    return root, None


def _root_from_lnk(lnk: Path) -> tuple[Path | None, str | None]:
    """解析快捷方式的 Target，用它的父目录反推安装根。

    Target 一般是 ``<root>\\nx_main\\MuMuNxMain.exe``，所以候选依次是它的目录、它的
    两级上级；只认「候选下确实有 nx_main\\adb.exe」的那个。.lnk 把 LocalBasePath 存成
    本地 ANSI 字节（实测 cp936），另有 UTF-16 相对路径段，两种都试一遍。
    """
    try:
        raw = lnk.read_bytes()
    except FileNotFoundError:
        return None, f"快捷方式不存在：{lnk}"
    except OSError as exc:
        return None, f"快捷方式读不了（{exc.__class__.__name__}）"
    texts = [raw.decode("mbcs", "ignore"), raw.decode("utf-16-le", "ignore")]
    for text in texts:
        for match in re.finditer(r'[A-Za-z]:\\[^"\x00\r\n<>|*?]*?\.exe', text):
            exe = Path(match.group(0))
            for candidate in (exe.parent, exe.parent.parent):
                if _has_adb(candidate):
                    return candidate, None
    return None, "快捷方式里认不出安装目录（没有指向 nx_main\\adb.exe）"


def _try_lnk(base: Path, reason: str) -> tuple[Path | None, str | None]:
    """候选直接判据已失败时，再拿它自己那份 .lnk 反推一次；两处原因都留着。"""
    lnk = base / MUMU_LNK_REL
    if not lnk.is_file():
        return None, reason
    root, why = _root_from_lnk(lnk)
    if root is not None:
        return root, None
    return None, f"{reason}；{why}"


def _root_from_drive(base: Path) -> tuple[Path | None, str | None]:
    """一个 ``<盘>:\\MuMu`` 候选：先看 install_config，配置缺失或失效再退到 .lnk。"""
    install_config = base / "configs" / "install_config.json"
    if install_config.is_file():
        root, reason = _root_from_install_config(install_config)
        if root is not None:
            return root, None
    else:
        reason = f"没有安装配置：{install_config}"
    return _try_lnk(base, reason)


def _root_from_drives() -> tuple[Path | None, str | None]:
    """盘符 × MuMu 依次试；没配置的盘合起来报一句，有配置但没命中的单独报原因。"""
    reasons, absent = [], []
    for drive in DRIVES:
        base = Path(f"{drive}:\\") / MUMU_DIR
        root, reason = _root_from_drive(base)
        if root is not None:
            return root, None
        if (base / "configs" / "install_config.json").is_file():
            reasons.append(reason)
        else:
            absent.append(str(base))
    if absent:
        reasons.append("这些位置没有安装配置：" + "、".join(absent))
    return None, "；".join(reasons) or "没有可试的盘符"


def _root_from_program_files() -> tuple[Path | None, str | None]:
    """``%ProgramFiles%`` 下的两个常见安装位置。"""
    base_dir = os.environ.get("ProgramFiles")
    if not base_dir:
        return None, "%ProgramFiles% 不可知"
    reasons = []
    for sub in PROGRAM_SUBDIRS:
        base = Path(base_dir) / sub
        if _has_adb(base):
            return base, None
        root, reason = _try_lnk(base, f"{base} 下没有 nx_main\\adb.exe")
        if root is not None:
            return root, None
        reasons.append(reason)
    return None, "；".join(reasons) or "没有可试的 ProgramFiles 子目录"


def _install_root() -> tuple[Path | None, str | None]:
    """四条来源依次尝试；全失败时把各路原因与「请手填」一起报出去。"""
    reasons = []
    for finder in (_root_from_existing_config, _root_from_drives, _root_from_program_files):
        root, reason = finder()
        if root is not None:
            return root, None
        reasons.append(reason)
    return None, "；".join([*reasons, NO_ROOT_REASON])


# --------------------------------------------------------------- 探针
def _adb_ok(adb: Path) -> tuple[bool, str | None]:
    """真跑一次 ``adb version``：认「Android Debug Bridge」+ 两个必需 DLL 同目录。"""
    if not adb.is_file():
        return False, f"adb 不存在：{adb}"
    missing = [name for name in ADB_DLLS if not (adb.parent / name).is_file()]
    if missing:
        return False, f"adb 同目录缺少 {'、'.join(missing)}"
    try:
        result = _run([str(adb), "version"], timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"adb version 起不来（{exc.__class__.__name__}）"
    if result.returncode != 0:
        return False, f"adb version 退出码 {result.returncode}"
    if "Android Debug Bridge" not in (result.stdout or ""):
        return False, "adb version 输出里没有 Android Debug Bridge"
    return True, None


def _estimated_port(root: Path, index: int) -> int:
    """已停止实例没有 adb_port：先读 .nemu 的 ADB_PORT 转发项，再退回 16384+32*index。"""
    for pattern in (f"MuMuPlayer-12.0-{index}", f"MuMuPlayer-*-{index}"):
        for nemu in sorted((root / "vms").glob(f"{pattern}/*.nemu")):
            try:
                text = nemu.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            match = _NEMU_PORT.search(text)
            if match is not None:
                return int(match.group(1))
    return ADB_PORT_BASE + ADB_PORT_STEP * index


def _instances(root: Path, manager: Path) -> tuple[list[dict], str | None]:
    """``info --vmindex all`` 的 JSON 投影；解析不了就只报原因，不给半个列表。"""
    if not manager.is_file():
        return [], f"管理器不存在：{manager}"
    try:
        result = _run([str(manager), "info", "--vmindex", "all"], timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return [], f"管理器起不来（{exc.__class__.__name__}）"
    if result.returncode != 0:
        return [], f"管理器退出码 {result.returncode}"
    try:
        payload = json.loads(result.stdout or "")
    except ValueError:
        return [], "管理器输出不是 JSON"
    if not isinstance(payload, dict):
        return [], "管理器输出不是对象"
    # 单实例时管理器直接给节点，多实例时给 index→节点 的映射，两种都要认。
    if "is_process_started" in payload:
        nodes = [payload]
    else:
        nodes = [node for key, node in payload.items() if isinstance(node, dict)]
    rows = []
    for node in nodes:
        try:
            index = int(node.get("index"))
        except (TypeError, ValueError):
            continue
        port = node.get("adb_port")
        estimated = not (isinstance(port, int) and 1 <= port <= 65535)
        rows.append({
            "index": index,
            "name": node.get("name") or "",
            "running": node.get("is_process_started") is True,
            "android": node.get("is_android_started") is True,
            "port": _estimated_port(root, index) if estimated else port,
            "port_estimated": estimated,
        })
    rows.sort(key=lambda row: row["index"])
    return rows, None


def _existing_config() -> dict:
    """工作区现有配置的只读摘要（不清洗错误原文：它就是给向导界面看的）。"""
    info = {"path": str(CONFIG_PATH), "exists": CONFIG_PATH.is_file(), "valid": False,
            "error": None}
    if not info["exists"]:
        return info
    try:
        cfg = load_device_config(CONFIG_PATH)
    except DeviceConfigError as exc:
        info["error"] = str(exc)
        return info
    info.update(valid=True, instance_index=cfg.instance_index)
    return info


def probe() -> dict:
    """返回安装根、两个可执行文件的实测结果、实例清单与现有配置摘要。

    探测失败不抛：失败项置 False 并给 ``reason``，让界面把原因显示出来。
    """
    root, reason = _install_root()
    out = {"root": str(root) if root is not None else None, "adb": None, "adb_ok": False,
           "manager": None, "manager_ok": False, "instances": [],
           "existing_config": _existing_config(), "reason": None}
    if root is None:
        out["reason"] = reason
        return out
    reasons = []
    adb = root / ADB_REL
    out["adb"] = str(adb)
    out["adb_ok"], why = _adb_ok(adb)
    if why:
        reasons.append(why)
    manager = root / "nx_main" / "MuMuManager.exe"
    out["manager"] = str(manager)
    rows, why = _instances(root, manager)
    out["instances"] = rows
    out["manager_ok"] = why is None
    if why:
        reasons.append(why)
    out["reason"] = "；".join(reasons) or None
    return out


# --------------------------------------------------------------- 请求体边界
def _device_fields(body) -> dict:
    """三道边界里的前两道：形状 + 静态校验。拒绝一律带 field/actual/expected。"""
    if type(body) is not dict:
        raise SetupRefused("body", type(body).__name__, "JSON 对象", "请求体必须是 JSON 对象")
    extra = sorted(set(body) - set(FIELDS))
    if extra:
        raise SetupRefused("body", extra, list(FIELDS), "请求体只接受这三个字段")
    for name in ("adb_executable", "mumu_manager_executable"):
        value = body.get(name)
        if type(value) is not str or not value.strip():
            raise SetupRefused(name, repr(value), "非空的绝对 .exe 路径", f"{name} 必须是非空字符串")
    index = body.get("instance_index")
    if type(index) is not int or isinstance(index, bool):
        raise SetupRefused("instance_index", repr(index), "非负整数",
                           "instance_index 必须是非负整数（布尔/字符串不算）")
    try:
        load_device_config(overrides={name: body[name] for name in FIELDS})
    except DeviceConfigError as exc:
        field, _, why = str(exc).partition(": ")
        actual = body.get(field) if field in body else None
        raise SetupRefused(field or "config", repr(actual) if actual is not None else None,
                           why or "通过 device_config 校验", str(exc)) from None
    return {name: body[name] for name in FIELDS}


def _power_status(fields: dict) -> tuple[int | None, str]:
    """跑一次 ``power.py status``，返回 (退出码, 合并输出)；超时用 None 表示。"""
    argv = [sys.executable, str(TOOLS / "power.py"), "status",
            "--adb-executable", fields["adb_executable"],
            "--mumu-manager-executable", fields["mumu_manager_executable"],
            "--instance-index", str(fields["instance_index"])]
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    # 显式字段优先于环境文件：这里不传 --device-config，就让覆盖值单独生效，
    # 别让 MAA_DEVICE_CONFIG 指着的旧文件参与（它缺失会把本次校验带偏）。
    env.pop("MAA_DEVICE_CONFIG", None)
    try:
        result = _run(argv, timeout=90, env=env)
    except subprocess.TimeoutExpired:
        return None, "试连超时（90 秒）"
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"试连子进程起不来（{exc.__class__.__name__}）"
    return result.returncode, "\n".join(
        part for part in (result.stdout, result.stderr) if part).strip()


def verify(body) -> dict:
    """静态校验 → 真试连。``stage`` 停在 static/connect/ready 里最远的那一步。"""
    fields = _device_fields(body)
    code, output = _power_status(fields)
    # 输出是「ADB:」+ 补位空格 + 结论（实测 8 个空格），按空白匹配而不是定长 substr。
    if code == 0 and _ADB_READY.search(output):
        return {"ok": True, "stage": "ready", "message": "ADB 可连，设备就绪", "detail": output}
    if code == 2:
        # 静态校验我们自己已经过了，走到 2 说明 power 侧另有拒绝理由，原样回给界面。
        return {"ok": False, "stage": "static", "message": "配置被校验拒绝", "detail": output}
    if code == 0:
        return {"ok": False, "stage": "connect",
                "message": "配置有效，但 ADB 连不上（实例多半没在运行）", "detail": output}
    if code == 1:
        return {"ok": False, "stage": "connect",
                "message": "试连失败：实例查不到或 ADB 连不上", "detail": output}
    if code is None:
        return {"ok": False, "stage": "connect", "message": output or "试连失败", "detail": ""}
    return {"ok": False, "stage": "connect",
            "message": f"试连失败（退出码 {code}）", "detail": output}


# --------------------------------------------------------------- 连上后体检
def _address(fields: dict) -> tuple[str | None, bool, str | None]:
    """按 manager 现查所选实例的 address；停了就用预算端口，并标 estimated。"""
    manager = Path(fields["mumu_manager_executable"])
    try:
        result = _run([str(manager), "info", "--vmindex", str(fields["instance_index"])],
                      timeout=30)
        payload = json.loads(result.stdout or "") if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return None, True, f"实例地址查不到（{exc.__class__.__name__}）"
    if not isinstance(payload, dict):
        return None, True, "实例地址查不到（管理器没有给 JSON）"
    node = payload.get(str(fields["instance_index"]))
    if not isinstance(node, dict):
        node = payload
    port = node.get("adb_port")
    host = node.get("adb_host_ip")
    if isinstance(port, int) and 1 <= port <= 65535:
        return f"{host if isinstance(host, str) else '127.0.0.1'}:{port}", False, None
    root, _ = _install_root()
    if root is None:
        return None, True, "实例没运行且安装根不可知，算不出端口"
    return f"127.0.0.1:{_estimated_port(root, fields['instance_index'])}", True, None


def _adb(adb: str, address: str, *args: str, timeout: float = 15):
    return _run([adb, "-s", address, *args], timeout=timeout)


def check(body) -> dict:
    """分辨率 / 游戏包名 / 屏幕方向。**不拦**：连不上也把已知信息报全。"""
    fields = _device_fields(body)
    adb = fields["adb_executable"]
    address, estimated, reason = _address(fields)
    out = {"ok": True, "address": address, "address_estimated": estimated,
           "connected": False,
           "resolution": {"raw": None, "width": None, "height": None, "override": None,
                          "ok": False},
           "package": {"name": PKG, "found": False, "path": None},
           "orientation": {"raw": None, "value": None, "portrait": False},
           "ready": False, "notes": [reason] if reason else []}
    if address is None:
        return out
    try:
        state = _adb(adb, address, "get-state", timeout=10)
        if (state.stdout or "").strip() != "device":
            # 设备条目还没登记（5037 上挂着别人的条目，不能靠列表第一条），先显式连接。
            _adb(adb, address, "connect", address, timeout=15)
            state = _adb(adb, address, "get-state", timeout=10)
        out["connected"] = (state.stdout or "").strip() == "device"
    except (OSError, subprocess.SubprocessError) as exc:
        out["notes"].append(f"get-state 失败（{exc.__class__.__name__}）")
    if not out["connected"]:
        out["notes"].append("ADB 连不上，三项都没法实测")
        return out

    size = _adb(adb, address, "shell", "wm", "size", timeout=15)
    raw = (size.stdout or "").strip()
    out["resolution"]["raw"] = raw or None
    physical = re.search(r"Physical size:\s*(\d+)\s*x\s*(\d+)", raw)
    override = re.search(r"Override size:\s*(\d+)\s*x\s*(\d+)", raw)
    if physical is not None:
        out["resolution"]["width"] = int(physical.group(1))
        out["resolution"]["height"] = int(physical.group(2))
    if override is not None:
        out["resolution"]["override"] = f"{override.group(1)}x{override.group(2)}"
    out["resolution"]["ok"] = bool(
        physical is not None
        and screen_size_ok(int(physical.group(1)), int(physical.group(2)))
        and (override is None or (int(override.group(1)), int(override.group(2)))
             == (SCREEN_W, SCREEN_H)))

    pkg = _adb(adb, address, "shell", "pm", "path", PKG, timeout=20)
    paths = [line.strip() for line in (pkg.stdout or "").splitlines()
             if line.strip().startswith("package:")]
    out["package"]["found"] = bool(paths)
    out["package"]["path"] = paths[0] if paths else None

    rot = _adb(adb, address, "shell", "dumpsys", "input", timeout=20)
    found = re.search(r"SurfaceOrientation:\s*(\d+)", rot.stdout or "")
    if found is not None:
        out["orientation"].update(raw=found.group(0), value=int(found.group(1)),
                                  portrait=int(found.group(1)) == 0)
    out["ready"] = (out["resolution"]["ok"] and out["package"]["found"]
                    and out["orientation"]["portrait"])
    return out


# --------------------------------------------------------------- 分辨率切换
def _resolution_fields(body) -> dict:
    """分辨率接口的入参边界：``instance_index`` 必需，其余选填但给了就要像样。"""
    if type(body) is not dict:
        raise SetupRefused("body", type(body).__name__, "JSON 对象", "请求体必须是 JSON 对象")
    extra = sorted(set(body) - set(RESOLUTION_FIELDS))
    if extra:
        raise SetupRefused("body", extra, list(RESOLUTION_FIELDS), "请求体只接受这四个字段")
    index = body.get("instance_index")
    if type(index) is not int or isinstance(index, bool) or index < 0:
        raise SetupRefused("instance_index", repr(index), "非负整数",
                           "instance_index 必须是非负整数（布尔/字符串不算）")
    fields = {"instance_index": index, "resolution_mode": RESOLUTION_MODE}
    for name in ("adb_executable", "mumu_manager_executable", "resolution_mode"):
        value = body.get(name)
        if value is None:
            continue
        if type(value) is not str or not value.strip():
            raise SetupRefused(name, repr(value), "非空字符串", f"{name} 给了就必须是非空字符串")
        fields[name] = value.strip()
    return fields


def _resolution_tools(fields: dict) -> tuple[Path | None, Path | None, str | None]:
    """``(adb, 管理器)``：入参给的先认（必须是存在的文件），再现有配置，再安装根。"""
    adb = Path(fields["adb_executable"]) if "adb_executable" in fields else None
    manager = Path(fields["mumu_manager_executable"]) if "mumu_manager_executable" in fields else None
    reasons = []
    if adb is None or manager is None:
        try:
            cfg = load_device_config(CONFIG_PATH)
        except DeviceConfigError as exc:
            reasons.append(f"现有配置不可用：{exc}")
        except OSError as exc:
            reasons.append(f"现有配置读不了（{exc.__class__.__name__}）")
        else:
            adb = adb or cfg.adb_executable
            manager = manager or cfg.mumu_manager_executable
        if adb is None or manager is None:
            root, why = _install_root()
            if root is None:
                reasons.append(why)
            else:
                adb = adb or root / ADB_REL
                manager = manager or root / MANAGER_REL
    for path, what in ((manager, "管理器"), (adb, "adb")):
        if path is None or not path.is_file():
            reasons.append(f"{what}不存在：{path}")
    if reasons:
        return adb, manager, "；".join(reasons)
    return adb, manager, None


def _live_port(manager: Path, index: int) -> int | None:
    """管理器 ``info`` 里的 ``adb_port``；查不到就给 None（调用方退回端口规律）。"""
    try:
        result = _run([str(manager), "info", "--vmindex", str(index)], timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout or "")
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    node = payload.get(str(index))
    if not isinstance(node, dict):
        node = payload
    port = node.get("adb_port")
    return port if isinstance(port, int) and 1 <= port <= 65535 else None


def _manager(argv: list[str], *, timeout: float) -> tuple[int | None, str]:
    """跑一次管理器子命令，返回 (退出码, 合并输出)；超时/起不来都用 None 表示。"""
    try:
        result = _run(argv, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"管理器超时（{int(timeout)} 秒）"
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"管理器起不来（{exc.__class__.__name__}）"
    code = result.returncode
    if code is not None and code > 2**31 - 1:
        code -= 2**32          # Windows 给的是无符号 DWORD：-200 会显示成 4294967096
    return code, "\n".join(
        part for part in (result.stdout, result.stderr) if part).strip()


def _manager_failed(code: int | None, output: str) -> bool:
    """非 0 退出，或输出里带管理器自己的拒绝话术，一律判失败。"""
    if code != 0:
        return True
    lowered = output.lower()
    return any(mark in lowered for mark in MANAGER_FAIL_MARKS)


def _wait_adb(adb: Path, address: str, limit: float = RECONNECT_LIMIT) -> tuple[bool, list[str]]:
    """等 ``-s <address> get-state`` 回 ``device``，上限 ``limit`` 秒。

    重启后 5037 上的旧条目会失效，所以每轮先 connect 再 get-state —— 不靠
    ``adb devices`` 的第一条（那里还挂着别人的设备条目）。
    """
    trace: list[str] = []
    deadline = time.monotonic() + limit
    while True:
        try:
            _adb(str(adb), address, "connect", address, timeout=15)
            state = (_adb(str(adb), address, "get-state", timeout=10).stdout or "").strip()
        except (OSError, subprocess.SubprocessError) as exc:
            state = f"（{exc.__class__.__name__}）"
        trace.append(f"get-state: {state or '空'}")
        if state == "device":
            return True, trace
        if time.monotonic() >= deadline:
            return False, trace
        time.sleep(RECONNECT_INTERVAL)


def _wm_size(adb: Path, address: str) -> str:
    return (_adb(str(adb), address, "shell", "wm", "size", timeout=15).stdout or "").strip()


def _wm_matches(raw: str) -> bool:
    """唯一验收判据：Physical size 是 720x1280，且**不出现** Override size。"""
    physical = _PHYSICAL.search(raw)
    if physical is None:
        return False
    if (int(physical.group(1)), int(physical.group(2))) != (SCREEN_W, SCREEN_H):
        return False
    return "Override size" not in raw


def resolution(body) -> dict:
    """把实例分辨率改成 ``phone.3`` 并实测回来：setting → restart → 等连上 → wm size。

    只认设备上的 ``wm size`` 有没有变成 ``720x1280`` 且不留 Override size；管理器配置
    里存的是转置的 1280:720，信它会把"其实没生效"当成成功。物理尺寸对了但还残留
    Override size 的（以前手工 ``wm size`` 留下的，重启带不走）会 ``wm size reset`` 一次。
    失败按最远走到的那一步报 ``stage``：``setting|restart|reconnect|verify``，
    每种失败都把管理器/adb 的原话留在 ``detail`` 里。
    """
    fields = _resolution_fields(body)
    index = fields["instance_index"]
    adb, manager, reason = _resolution_tools(fields)
    out = {"ok": False, "wm_size": None, "restarted": False, "detail": "",
           "stage": "setting"}
    if manager is None or adb is None:
        out["detail"] = reason or "没有可用的 adb / 管理器路径"
        return out
    code, text = _manager([str(manager), "setting", "--vmindex", str(index),
                           "--key", "resolution_mode",
                           "--value", fields["resolution_mode"]], timeout=30)
    out["detail"] = f"setting resolution_mode={fields['resolution_mode']} → 退出码 {code}\n{text}"
    if _manager_failed(code, text):
        return out

    # 重启前先记一次端口：实例停着的时候 info 给不出 adb_port，得留个底。
    known = _live_port(manager, index)
    out["stage"] = "restart"
    code, text = _manager([str(manager), "control", "--vmindex", str(index), "restart"],
                          timeout=60)
    out["restarted"] = not _manager_failed(code, text)
    out["detail"] += f"\ncontrol restart → 退出码 {code}\n{text}"
    if not out["restarted"]:
        return out

    port = _live_port(manager, index) or known or ADB_PORT_BASE + ADB_PORT_STEP * index
    address = f"127.0.0.1:{port}"
    out["stage"] = "reconnect"
    ready, trace = _wait_adb(adb, address)
    out["detail"] += f"\n地址 {address}\n" + "\n".join(trace)
    if not ready:
        out["detail"] += f"\n{RECONNECT_LIMIT:.0f} 秒内 adb 没回来"
        return out

    out["stage"] = "verify"
    deadline = time.monotonic() + SETTLE_LIMIT
    cleared = False
    while True:
        try:
            raw = _wm_size(adb, address)
        except (OSError, subprocess.SubprocessError) as exc:
            raw = f"（wm size 起不来：{exc.__class__.__name__}）"
        out["wm_size"] = raw or None
        if _wm_matches(raw):
            out["ok"] = True
            out["detail"] += f"\nwm size 已是 {RESOLUTION_TARGET}：\n{raw}"
            return out
        physical = _PHYSICAL.search(raw)
        # 物理尺寸已经对了却还留着 Override size：那是以前手工 ``wm size`` 留下的
        # 覆盖值，重启不会带走（实测跨重启保留），清一次再看。只清一次，不反复抖。
        if (not cleared and physical is not None
                and (int(physical.group(1)), int(physical.group(2))) == (SCREEN_W, SCREEN_H)
                and "Override size" in raw):
            cleared = True
            try:
                _adb(str(adb), address, "shell", "wm", "size", "reset", timeout=15)
                out["detail"] += f"\n残留 Override size，已 wm size reset：\n{raw}"
            except (OSError, subprocess.SubprocessError) as exc:
                out["detail"] += f"\n残留 Override size，reset 起不来（{exc.__class__.__name__}）：\n{raw}"
            time.sleep(SETTLE_INTERVAL)
            continue
        if time.monotonic() >= deadline:
            out["detail"] += f"\nwm size 未落到 {RESOLUTION_TARGET}：\n{raw}"
            return out
        time.sleep(SETTLE_INTERVAL)


# --------------------------------------------------------------- 保存 / 状态
def save(body) -> dict:
    """写 device.local.json：写前静态校验 → 原子替换 → 回读再校验一次。"""
    fields = _device_fields(body)
    payload = {"schema_version": 1, **fields, "adb_address": None}
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    temp = CONFIG_PATH.parent / (CONFIG_PATH.name + ".tmp")
    try:
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, CONFIG_PATH)
    except OSError:
        temp.unlink(missing_ok=True)
        raise
    try:
        cfg = load_device_config(CONFIG_PATH)
    except DeviceConfigError as exc:
        field, _, why = str(exc).partition(": ")
        raise SetupRefused(field or "config_path", str(CONFIG_PATH), why or "可回读的配置",
                           f"写入后回读校验失败：{exc}") from None
    return {"ok": True, "config_path": str(CONFIG_PATH),
            "instance_index": cfg.instance_index, "configured": True}


def state() -> dict:
    out = {"configured": CONFIG_PATH.is_file(), "config_path": str(CONFIG_PATH), "error": None}
    if not out["configured"]:
        return out
    try:
        load_device_config(CONFIG_PATH)
    except DeviceConfigError as exc:
        out.update(configured=False, error=str(exc))
    return out
