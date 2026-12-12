"""空闲释放与模拟器电源管理。所有目标来自同一份显式设备配置。

旧 action/timeout 调用形式保留。无参调用由操作者设置 MAA_DEVICE_CONFIG；
也可传 --device-config 和字段覆盖。ensure 将同一设备配置传入游戏恢复流程。
导入本模块不查询设备、不启动进程、不读取或写入用户配置。
"""
from __future__ import annotations

from dataclasses import replace
import argparse
import json
import subprocess
import time

from device import PKG, add_device_arguments, config_from_args, load_runtime_config
from device_config import DeviceConfigError, parse_manager_state

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run(cmd: list, timeout: float = 120) -> subprocess.CompletedProcess:
    # 路径含中文、空格或 shell 元字符时仍是一个 argv 元素，绝不拼 shell 命令。
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                          creationflags=NO_WINDOW, shell=False)


def _mumu(*args: str, config=None, config_path=None, overrides=None) -> dict:
    cfg = load_runtime_config(config=config, config_path=config_path, overrides=overrides)
    result = _run([str(cfg.mumu_manager_executable), *args], 180)
    if result.returncode:
        raise RuntimeError("无法执行指定模拟器管理命令")
    if not (result.stdout or "").strip():
        return {}  # control 成功时允许空应答；info 另走严格 _query_vm。
    try:
        # 不从混杂输出截取 JSON；失败不是未运行，不能据此自动启动实例。
        info = json.loads(result.stdout)
    except ValueError:
        raise DeviceConfigError("manager: invalid JSON") from None
    if type(info) is not dict:
        raise DeviceConfigError("manager: expected object")
    return info


def _query_vm(cfg):
    argv = cfg.manager_info_args
    # 查询原文交给严格加载器解析，重复字段不能被普通 json.loads 静默覆盖。
    result = _run(list(argv), 180)
    if result.returncode:
        raise RuntimeError("无法查询指定模拟器实例")
    state = parse_manager_state(cfg, result.stdout, queried_index=int(argv[-1]))
    info = json.loads(result.stdout)
    node = info if "is_process_started" in info else info[str(cfg.instance_index)]
    return state, node


def vm_state(*, config=None, config_path=None, overrides=None) -> dict:
    """保留 running/android/raw 返回契约；错误必须与未运行区别开。"""
    cfg = load_runtime_config(config=config, config_path=config_path, overrides=overrides)
    state, node = _query_vm(cfg)
    return {"running": state.running, "android": state.android, "raw": node}


def adb(*args: str, timeout: float = 60, config=None, config_path=None, overrides=None) -> str:
    cfg = load_runtime_config(config=config, config_path=config_path, overrides=overrides)
    if (not args or any(not isinstance(a, str) or any(ord(c) < 32 for c in a) for a in args)
            or not args[0] or args[0].startswith("-")):
        raise DeviceConfigError("adb arguments: require command without target options")
    state, _ = _query_vm(cfg)
    if state.address is None:
        return ""
    try:
        result = _run([str(cfg.adb_executable), "-s", state.address, *args], timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (result.stdout or "").strip() if result.returncode == 0 else ""


def game_alive(*, config=None, config_path=None, overrides=None) -> bool:
    return bool(adb("shell", "pidof", PKG, config=config,
                    config_path=config_path, overrides=overrides))


def adb_connected(*, config=None, config_path=None, overrides=None) -> bool:
    return adb("get-state", config=config, config_path=config_path, overrides=overrides) == "device"


def ensure_vm(timeout: float = 180, *, config=None, config_path=None, overrides=None) -> bool:
    cfg = load_runtime_config(config=config, config_path=config_path, overrides=overrides)
    return _ensure_vm_config(timeout, cfg) is not None


def _ensure_vm_config(timeout, cfg):
    """返回已就绪的配置，将首次发现的地址固定为后续查询的断言。"""
    state, _ = _query_vm(cfg)
    if state.address is not None:
        cfg = replace(cfg, adb_address=state.address)
        if adb_connected(config=cfg):
            return cfg
    if not state.running:
        print("启动模拟器…", flush=True)
        _mumu("control", "--vmindex", str(cfg.instance_index), "launch", config=cfg)
    # Android 尚在启动时只等待；不把未知/冲突状态当成 launch 的理由。
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        state, _ = _query_vm(cfg)
        if state.address is not None:
            cfg = replace(cfg, adb_address=state.address)
            if adb_connected(config=cfg):
                print("模拟器已就绪（ADB 可连）", flush=True)
                return cfg
            # get-state 失败期间实例可能已经关闭；重连前再次核对绑定地址。
            current, _ = _query_vm(cfg)
            if current.address is not None:
                _run([str(cfg.adb_executable), "connect", current.address], timeout=15)
        time.sleep(3)
    print("模拟器启动超时", flush=True)
    return None


def quit_game(*, config=None, config_path=None, overrides=None) -> bool:
    cfg = load_runtime_config(config=config, config_path=config_path, overrides=overrides)
    if not adb_connected(config=cfg):
        print("ADB 未连接，跳过退出游戏", flush=True)
        return True
    adb("shell", "am", "force-stop", PKG, config=cfg)
    time.sleep(1)
    print("已退出游戏（模拟器保留）", flush=True)
    return True


def quit_vm(*, config=None, config_path=None, overrides=None) -> bool:
    cfg = load_runtime_config(config=config, config_path=config_path, overrides=overrides)
    if not vm_state(config=cfg)["running"]:
        print("模拟器本来就没运行", flush=True)
        return True
    print("关闭模拟器…", flush=True)
    _mumu("control", "--vmindex", str(cfg.instance_index), "shutdown", config=cfg)
    t0 = time.monotonic()
    while time.monotonic() - t0 < 90:
        if not vm_state(config=cfg)["running"]:
            print("模拟器已关闭", flush=True)
            return True
        time.sleep(2)
    print("关闭模拟器超时", flush=True)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["status", "quit_game", "quit_vm", "ensure", "ensure_vm"])
    ap.add_argument("--timeout", type=float, default=180)
    add_device_arguments(ap)
    args = ap.parse_args()
    try:
        cfg = config_from_args(args)
        if args.action == "status":
            state, _ = _query_vm(cfg)
            if state.address is not None:
                cfg = replace(cfg, adb_address=state.address)
            print(f"模拟器进程: {'运行中' if state.running else '未运行'}")
            print(f"Android:    {'已启动' if state.android else '未启动'}")
            print(f"ADB:        {'可连' if state.android and adb_connected(config=cfg) else '不可连'}")
            print(f"游戏进程:    {'运行中' if state.android and game_alive(config=cfg) else '未运行'}")
            return 0
        if args.action == "quit_game":
            return 0 if quit_game(config=cfg) else 1
        if args.action == "quit_vm":
            return 0 if quit_vm(config=cfg) else 1
        ready = _ensure_vm_config(args.timeout, cfg)
        if ready is None:
            return 1
        if args.action == "ensure":
            from restart_game import main as restart_game
            return restart_game(["--timeout", str(args.timeout)], config=ready)
        return 0
    except DeviceConfigError as exc:
        print(f"设备配置拒绝: {exc}")
        return 2
    except (OSError, subprocess.SubprocessError, RuntimeError):
        print("设备操作失败；未使用其他实例或默认地址")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
