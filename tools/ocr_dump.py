"""OCR 全屏 dump：把当前画面所有文字 + 坐标打出来，作为「看屏幕」的可靠手段。

用法:
  python tools/ocr_dump.py                # 全屏
  python tools/ocr_dump.py --roi 0,0,720,300
  python tools/ocr_dump.py --shot 名字     # 同时存一张截图
"""

import argparse
from pathlib import Path

import numpy as np

from device import load_runtime_config, resolve_mumu_address
from device_config import DeviceConfigError

ROOT = Path(__file__).resolve().parents[1]

ASSET = (ROOT / "MaaUma" / "assets" / "resource")
SHOTS = (ROOT / "_shots")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--roi", default=None, help="x,y,w,h")
    ap.add_argument("--shot", default=None)
    ap.add_argument("--json", action="store_true", help="输出 JSON（供脚本调用）")
    args = ap.parse_args()

    from maa.controller import AdbController
    from maa.define import MaaAdbInputMethodEnum, MaaAdbScreencapMethodEnum
    from maa.pipeline import JOCR, JRecognitionType
    from maa.resource import Resource
    from maa.tasker import Tasker

    cfg = load_runtime_config()
    ctrl = AdbController(
        adb_path=str(cfg.adb_executable),
        address=resolve_mumu_address(config=cfg),
        screencap_methods=int(MaaAdbScreencapMethodEnum.Default),
        input_methods=int(MaaAdbInputMethodEnum.Default),
        config={},
    )
    if not ctrl.post_connection().wait().succeeded:
        print("!! connect failed")
        return 1
    ctrl.post_screencap().wait()
    img = ctrl.cached_image

    if args.shot:
        from PIL import Image

        SHOTS.mkdir(parents=True, exist_ok=True)
        p = SHOTS / f"{args.shot}.png"
        Image.fromarray(img[:, :, ::-1]).save(p)
        print("shot:", p)

    res = Resource()
    res.post_bundle(ASSET).wait()
    tasker = Tasker()
    tasker.bind(res, ctrl)

    roi = tuple(int(v) for v in args.roi.split(",")) if args.roi else (0, 0, 0, 0)
    job = tasker.post_recognition(
        JRecognitionType.OCR, JOCR(roi=roi, only_rec=False), img
    )
    job.wait()
    results = []
    try:
        td = job.get()
        if td is not None and getattr(td, "nodes", None):
            rd = td.nodes[0].recognition
            results = (rd.raw_detail or {}).get("all", []) or []
    except Exception:
        results = []                    # 识别失败就当没看到字，别让调用方崩在 IndexError

    if args.json:
        import json as _json
        out = [{"text": r["text"], "score": r["score"], "box": r["box"]} for r in results]
        print(_json.dumps(out, ensure_ascii=False))
        return 0

    print(f"\n共 {len(results)} 个文字块（按 y 排序）：")
    for r in sorted(results, key=lambda x: (x["box"][1], x["box"][0])):
        x, y, w, h = r["box"]
        print(f"  [{x:>3},{y:>4},{w:>3},{h:>3}] {r['text']}  ({r['score']:.2f})")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except DeviceConfigError as exc:
        print(f"设备配置拒绝: {exc}")
        raise SystemExit(2)
