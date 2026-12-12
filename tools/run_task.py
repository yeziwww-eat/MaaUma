"""跑一个 pipeline 任务，带全局超时保护与节点轨迹打印。

用法:
  python tools/run_task.py 任务名 [--timeout 120] [--shot 结束截图名]
"""

import argparse
import os
import threading
import time
from dataclasses import replace
from pathlib import Path

from device import PKG, add_device_arguments, config_from_args, load_runtime_config, resolve_mumu_address
from device_config import DeviceConfigError

ROOT = Path(__file__).resolve().parents[1]

ASSET = (ROOT / "MaaUma" / "assets" / "resource")
DEBUG = (ROOT / "_debug")
SHOTS = (ROOT / "_shots")


def build(*, config=None):
    """保留旧调用方使用的 (controller, tasker, resource) 返回值。"""
    ctrl, tasker, res, _ = _open_task(config)
    return ctrl, tasker, res


def _open_task(config):
    cfg = load_runtime_config(config=config)
    address = resolve_mumu_address(config=cfg)

    from maa.controller import AdbController
    from maa.define import MaaAdbInputMethodEnum, MaaAdbScreencapMethodEnum
    from maa.resource import Resource
    from maa.tasker import Tasker

    ctrl = AdbController(
        adb_path=str(cfg.adb_executable),
        address=address,
        screencap_methods=int(MaaAdbScreencapMethodEnum.Default),
        input_methods=int(MaaAdbInputMethodEnum.Default),
        config={},
    )
    if not ctrl.post_connection().wait().succeeded:
        raise SystemExit("controller connect failed")
    res = Resource()
    if not res.post_bundle(ASSET).wait().succeeded:
        raise SystemExit("resource load failed")
    tasker = Tasker()
    tasker.bind(res, ctrl)
    tasker.set_save_draw(True)
    tasker.set_save_on_error(True)
    tasker.set_log_dir(DEBUG / "maa_log")
    tasker.set_stdout_level(2)
    return ctrl, tasker, res, replace(cfg, adb_address=address)


def start_agent(res):
    """拉起 Agent 子进程并连接，使 pipeline 里的 custom_recognition / custom_action 可用。"""
    import subprocess
    import sys

    from maa.agent_client import AgentClient

    client = AgentClient.create_tcp(0)
    ident = str(client.identifier)
    agent_py = (ROOT / "MaaUma" / "assets" / "agent" / "main.py")
    env = os.environ.copy()
    python_paths = [env["PYTHONPATH"]] if env.get("PYTHONPATH") else []
    python_paths.extend((str(ROOT / "py_libs"), str(agent_py.parent)))
    env["PYTHONPATH"] = os.pathsep.join(python_paths)
    # 中文节点名经 Agent 协议传输时按 UTF-8 解码，必须强制 UTF-8 否则日志里全是乱码
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen([sys.executable, "-u", str(agent_py), ident], env=env)
    if not client.bind(res):
        raise SystemExit("agent bind 失败")
    for _ in range(40):
        if client.connect():
            print(f"agent 已连接（identifier={ident}）")
            return client, proc
        time.sleep(0.3)
    proc.terminate()
    raise SystemExit("agent 连接失败")


def preflight(ctrl, *, config=None) -> None:
    """开跑前体检：游戏没在前台 / 屏幕变成横屏（如游戏崩溃回到桌面）时立刻失败，
    而不是拿着 720x1280 的 ROI 在 1280x720 的桌面上空转刷日志。"""
    import subprocess

    cfg = load_runtime_config(config=config)
    address = resolve_mumu_address(config=cfg)
    out = subprocess.run(
        [str(cfg.adb_executable), "-s", address, "shell", "pidof", PKG],
        capture_output=True, text=True, timeout=30, shell=False,
    ).stdout.strip()
    if not out:
        raise SystemExit("❌ 游戏进程不存在（已崩溃/被关掉），请先重启游戏再跑")

    ctrl.post_screencap().wait()
    img = ctrl.cached_image
    h, w = img.shape[:2]
    if (w, h) != (720, 1280):
        raise SystemExit(
            f"❌ 截图尺寸 {w}x{h}，不是游戏竖屏 720x1280"
            "（可能游戏已退出停在桌面，或模拟器旋转了）"
        )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("task")
    ap.add_argument("--timeout", type=float, default=120.0, help="全局超时秒数")
    ap.add_argument("--shot", default=None, help="结束后截图名")
    ap.add_argument("--agent", action="store_true", help="同时拉起 Agent（自定义识别/动作）")
    ap.add_argument("--pre", default=None, help="先跑的节点（如 回到主页面），顺序执行，不用 JumpBack")
    ap.add_argument("--repeat", type=int, default=1, help="重复次数；每轮前都会先跑 --pre")
    add_device_arguments(ap)
    args = ap.parse_args()

    try:
        ctrl, tasker, res, cfg = _open_task(config_from_args(args))
        preflight(ctrl, config=cfg)
    except DeviceConfigError as exc:
        ap.error(str(exc))
    agent = None
    if args.agent:
        client, proc = start_agent(res)
        agent = proc
    t0 = time.perf_counter()

    for round_no in range(1, max(1, args.repeat) + 1):
        if args.pre:
            pre = tasker.post_task(args.pre)
            pre.wait()
            print(f"[{round_no}/{args.repeat}] 前置 {args.pre} 完成")
        if args.repeat > 1:
            print(f"[{round_no}/{args.repeat}] 开始 {args.task}")
        job = tasker.post_task(args.task)

        timed_out = threading.Event()

        def guard() -> None:
            while not job.done:
                if time.perf_counter() - t0 > args.timeout:
                    timed_out.set()
                    print(f"!! 超时 {args.timeout}s，强制停止任务")
                    tasker.post_stop()
                    return
                time.sleep(0.2)

        th = threading.Thread(target=guard, daemon=True)
        th.start()
        job.wait()

        td = job.get()
        print(f"\n耗时 {time.perf_counter() - t0:.1f}s  超时={timed_out.is_set()}")
        for node in td.nodes:
            r = node.recognition
            box = getattr(r, "box", None) if r else None
            print(f"  {node.name:<24} box={box}")
        if timed_out.is_set():
            break

    if args.shot:
        from PIL import Image

        ctrl.post_screencap().wait()
        img = ctrl.cached_image
        SHOTS.mkdir(parents=True, exist_ok=True)
        p = SHOTS / f"{args.shot}.png"
        Image.fromarray(img[:, :, ::-1]).save(p)
        print("shot:", p)
    if agent is not None:
        agent.terminate()
    return 0 if not timed_out.is_set() else 2


if __name__ == "__main__":
    raise SystemExit(main())
