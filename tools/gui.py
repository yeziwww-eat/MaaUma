"""赛马娘助手日常操作工具：截图 / 点击 / 滑动 / 跑任务。

用法:
  python tools/gui.py shot 名字 [--grid]
  python tools/gui.py tap 360 640
  python tools/gui.py swipe 360 900 360 300
  python tools/gui.py back                 # 系统返回键
  python tools/gui.py run 任务名 [--seconds N]
"""

import argparse
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

from device import load_runtime_config, resolve_mumu_address
from device_config import DeviceConfigError

ROOT = Path(__file__).resolve().parents[1]

SHOTS = (ROOT / "_shots")
DEBUG = (ROOT / "_debug")
ASSET = (ROOT / "MaaUma" / "assets" / "resource")


def adb(*args: str) -> str:
    cfg = load_runtime_config()
    out = subprocess.run([str(cfg.adb_executable), "-s", resolve_mumu_address(config=cfg), *args], capture_output=True, text=True, timeout=60)
    return out.stdout.strip()


def controller():
    from maa.controller import AdbController
    from maa.define import MaaAdbInputMethodEnum, MaaAdbScreencapMethodEnum

    cfg = load_runtime_config()
    ctrl = AdbController(
        adb_path=str(cfg.adb_executable),
        address=resolve_mumu_address(config=cfg),
        screencap_methods=int(MaaAdbScreencapMethodEnum.Default),
        input_methods=int(MaaAdbInputMethodEnum.Default),
        config={},
    )
    if not ctrl.post_connection().wait().succeeded:
        raise SystemExit("controller connect failed")
    return ctrl


def save(ctrl, name: str, grid: bool = False) -> Path:
    from PIL import Image

    ctrl.post_screencap().wait()
    img = ctrl.cached_image
    SHOTS.mkdir(parents=True, exist_ok=True)
    p = SHOTS / f"{name}.png"
    Image.fromarray(img[:, :, ::-1]).save(p)
    if grid:
        sys.path.insert(0, str(Path(__file__).parent))
        import grid as gridmod  # type: ignore

        sys.argv = ["grid.py", str(p), "--step", "50", "--out", str(DEBUG / f"grid_{name}.png")]
        gridmod.main()
    print("shot:", p)
    return p


def cmd_shot(args) -> None:
    ctrl = controller()
    save(ctrl, args.name, args.grid)


def cmd_tap(args) -> None:
    ctrl = controller()
    ctrl.post_click(args.x, args.y).wait()
    print(f"tap {args.x},{args.y}")
    time.sleep(args.wait)
    if args.shot:
        save(ctrl, args.shot)


def cmd_swipe(args) -> None:
    ctrl = controller()
    ctrl.post_swipe(args.x1, args.y1, args.x2, args.y2, 400).wait()
    print(f"swipe {args.x1},{args.y1} -> {args.x2},{args.y2}")
    time.sleep(args.wait)


def cmd_back(args) -> None:
    print(adb("shell", "input", "keyevent", "4"))


def cmd_run(args) -> None:
    from maa.resource import Resource
    from maa.tasker import Tasker

    ctrl = controller()
    res = Resource()
    if not res.post_bundle(ASSET).wait().succeeded:
        raise SystemExit("resource load failed")
    tasker = Tasker()
    tasker.bind(res, ctrl)
    tasker.set_save_draw(True)
    tasker.set_save_on_error(True)
    tasker.set_log_dir(DEBUG / "maa_log")

    job = tasker.post_task(args.task)
    job.wait()
    td = job.get()
    print("status:", job.status)
    for node in td.nodes:
        r = node.recognition
        box = r.box if r else None
        print(f"  node={node.name} box={box}")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("shot")
    p.add_argument("name")
    p.add_argument("--grid", action="store_true")
    p.set_defaults(func=cmd_shot)

    p = sub.add_parser("tap")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.add_argument("--wait", type=float, default=0.8)
    p.add_argument("--shot", default=None)
    p.set_defaults(func=cmd_tap)

    p = sub.add_parser("swipe")
    p.add_argument("x1", type=int)
    p.add_argument("y1", type=int)
    p.add_argument("x2", type=int)
    p.add_argument("y2", type=int)
    p.add_argument("--wait", type=float, default=0.8)
    p.set_defaults(func=cmd_swipe)

    p = sub.add_parser("back")
    p.set_defaults(func=cmd_back)

    p = sub.add_parser("run")
    p.add_argument("task")
    p.set_defaults(func=cmd_run)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    try:
        main()
    except DeviceConfigError as exc:
        print(f"设备配置拒绝: {exc}")
        raise SystemExit(2)
