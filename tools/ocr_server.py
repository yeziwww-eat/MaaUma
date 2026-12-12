"""常驻 OCR/点击 服务：一次建连，之后每次识别只有百毫秒级。

为什么需要：`ocr_dump.py` 每次调用都要重新 AdbController 连接 + 全量加载
resource bundle，单次要 2~4 秒。状态机导航每轮都要「看一眼再点」，
一屏只存在 2~3 秒（活动公告弹窗会自动取消进入育成），根本来不及。

用法（由 nav_lib 自动拉起，一般不用手工跑）：
  python tools/ocr_server.py
  stdin 每行一条命令，stdout 每行一条应答：
    ocr               → {"ok":true,"blocks":[{"text","score","box"}]}
    ocr_file_scaled {"path","roi","scale","only_rec"}
                      → {"ok":true,"blocks":[...]}（离线识别指定保存帧的一小块）
    ocr_file_scaled_multi {"path","roi","scales","only_rec"}
                      → {"ok":true,"results":[{"scale","blocks"} | {"scale","error"}]}
                        （同一帧、同一 ROI 的多个倍数：帧只解码一次）
    tap <x> <y>       → {"ok":true}
    tap-before <x> <y> <not_before> <expires_at> → {"ok":true}（限时输入，Unix 秒）
    shot <path>       → {"ok":true,"path":"..."}
    ping              → {"ok":true,"pong":true}
    quit              → 退出
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

ASSET = ROOT / "MaaUma" / "assets" / "resource"


def out(**kw) -> None:
    print(json.dumps(kw, ensure_ascii=False), flush=True)


def _tap_before(ctrl, x, y, not_before, expires_at):
    from task_input_gate import require_input_window, wait_ready

    wait_ready()
    require_input_window(not_before, expires_at)
    if ctrl.post_click(x, y).wait().succeeded is not True:
        raise RuntimeError("限时输入回执未知，禁止重发")


def _scaled_request(req):
    """校验保存帧请求，返回 ((x, y, w, h), scales, only_rec)。倍数保持调用方给的顺序。"""
    x, y, w, h = (int(v) for v in req["roi"])
    scales = [int(v) for v in req["scales"]] if "scales" in req else [int(req.get("scale", 1))]
    if not (0 <= x < 720 and 0 <= y < 1280 and w > 0 and h > 0
            and x + w <= 720 and y + h <= 1280
            and scales and all(1 <= scale <= 4 for scale in scales)):
        raise ValueError("invalid ROI or scale")
    only_rec = req.get("only_rec", False)
    if type(only_rec) is not bool:
        raise ValueError(f"only_rec must be boolean, got {only_rec!r}")
    return (x, y, w, h), scales, only_rec


def _scaled_frame(path):
    """整帧解码一次，后面每个倍数只在这张已解码图上各自裁一次。"""
    from PIL import Image

    with Image.open(path) as source:
        img = source.convert("RGB")
    if img.size != (720, 1280):
        raise ValueError("unexpected frame dimensions")
    return img


def _recognize_crop(tasker, img, roi, scale, only_rec):
    """裁一块、放大 scale 倍、识别，并把结果框换算回整帧坐标。"""
    import numpy as np
    from PIL import Image
    from maa.pipeline import JOCR, JRecognitionType

    x, y, w, h = roi
    crop = img.crop((x, y, x + w, y + h)).resize((w * scale, h * scale),
                                                 Image.Resampling.LANCZOS)
    target = np.asarray(crop)[:, :, ::-1].copy()
    job = tasker.post_recognition(JRecognitionType.OCR, JOCR(roi=(0, 0, 0, 0), only_rec=only_rec), target)
    job.wait()
    results = (job.get().nodes[0].recognition.raw_detail or {}).get("all", [])
    blocks = []
    for r in results:
        bx, by, bw, bh = r["box"]
        blocks.append({"text": r["text"], "score": r["score"],
                       "box": [x + bx / scale, y + by / scale, bw / scale, bh / scale]})
    return blocks


def ocr_file_scaled_multi(path, roi, scales, *, only_rec=False):
    """客户端侧：一次请求取回同一保存帧、同一 ROI 的多个倍数结果。

    返回 ({scale: blocks}, {scale: 错误原文})。某倍数识别失败只让该倍数留在错误表里，
    其余倍数照常返回（逐次请求时后倍数本来就可能根本没跑，所以不能一错全废）；
    整请求失败（路径、ROI、倍数非法、解码失败）抛 OSError。
    块过滤与 ocr_saved_frame 一致：只要带 box 的 dict。
    """
    import nav_lib as N

    s = N.server()
    if s is None:
        raise OSError("保存帧OCR服务不可用，不能将失败视为空白画面")
    request = {"path": str(path), "roi": list(roi), "scales": list(scales), "only_rec": only_rec}
    resp = s.call("ocr_file_scaled_multi " + json.dumps(request, ensure_ascii=False))
    if not resp or not resp.get("ok"):
        raise OSError(f"保存帧多倍数OCR失败：{path}，ROI={roi}，响应={resp!r}")
    blocks, errors = {}, {}
    for result in resp["results"]:
        if "error" in result:
            errors[result["scale"]] = result["error"]
        else:
            blocks[result["scale"]] = [b for b in result["blocks"]
                                       if isinstance(b, dict) and b.get("box")]
    return blocks, errors


def main() -> int:
    from maa.controller import AdbController
    from maa.define import MaaAdbInputMethodEnum, MaaAdbScreencapMethodEnum
    from maa.pipeline import JOCR, JRecognitionType
    from maa.resource import Resource
    from maa.tasker import Tasker

    # 统一走 device.make_controller：它会挑最快的截图方式（RawByNetcat）
    # 并真的截一张图确认能出画面，见 tools/device.py 顶部说明。
    import device as _dev
    try:
        ctrl = _dev.make_controller()
    except _dev.DeviceConfigError as exc:
        out(ok=False, config_error=str(exc))
        return 2
    if ctrl is None:
        out(ok=False, error="connect failed")
        return 1

    res = Resource()
    res.post_bundle(ASSET).wait()
    tasker = Tasker()
    tasker.bind(res, ctrl)
    out(ok=True, ready=True)          # 首行握手

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        cmd = parts[0]
        try:
            if cmd == "quit":
                break
            if cmd == "ping":
                out(ok=True, pong=True)
                continue
            if cmd == "ocr_file_scaled":
                # Offline recognition of the exact captured frame, never recapture.
                req = json.loads(line[len(cmd):].strip())
                roi, (scale,), only_rec = _scaled_request(req)
                img = _scaled_frame(req["path"])
                out(ok=True, blocks=_recognize_crop(tasker, img, roi, scale, only_rec))
                continue
            if cmd == "ocr_file_scaled_multi":
                # 同一帧的多倍数：帧只解一次，各倍数各裁一次。
                req = json.loads(line[len(cmd):].strip())
                roi, scales, only_rec = _scaled_request(req)
                img = _scaled_frame(req["path"])
                results = []
                for scale in scales:
                    try:
                        results.append({"scale": scale,
                                        "blocks": _recognize_crop(tasker, img, roi, scale, only_rec)})
                    except Exception as exc:      # 一个倍数失败不拖累其余倍数
                        results.append({"scale": scale, "error": f"{type(exc).__name__}: {exc}"})
                out(ok=True, results=results)
                continue
            if cmd == "ocr":
                roi = tuple(int(v) for v in parts[1].split(",")) if len(parts) > 1 else (0, 0, 0, 0)
                ctrl.post_screencap().wait()
                img = ctrl.cached_image
                job = tasker.post_recognition(
                    JRecognitionType.OCR, JOCR(roi=roi, only_rec=False), img
                )
                job.wait()
                td = job.get()
                rd = td.nodes[0].recognition
                results = (rd.raw_detail or {}).get("all", [])
                blocks = [
                    {"text": r["text"], "score": r["score"], "box": r["box"]}
                    for r in results
                ]
                out(ok=True, blocks=blocks)
                continue
            if cmd == "tap-before":
                _, x, y, not_before, expires_at = parts
                _tap_before(ctrl, int(x), int(y), float(not_before), float(expires_at))
                out(ok=True)
                continue
            if cmd == "tap":
                x, y = int(parts[1]), int(parts[2])
                if len(parts) != 3:
                    if len(parts) != 4 or not parts[3].startswith("recovery:"):
                        raise ValueError("invalid tap envelope")
                    from connection_recovery_action import receive

                    out(**receive(ROOT, ctrl, [x, y], parts[3].removeprefix("recovery:")))
                    continue
                ctrl.post_click(x, y).wait()
                out(ok=True)
                continue
            if cmd == "shot":
                from PIL import Image
                import numpy as np

                if not ctrl.post_screencap().wait().succeeded:
                    out(ok=False, error="capture failed")
                    continue
                img = ctrl.cached_image
                p = Path(line[len(cmd):].strip())
                p.parent.mkdir(parents=True, exist_ok=True)
                Image.fromarray(np.asarray(img)[:, :, ::-1]).save(p)
                out(ok=True, path=str(p))
                continue
            out(ok=False, error=f"unknown cmd {cmd}")
        except Exception as exc:                      # 单条命令失败不能拖垮常驻进程
            out(ok=False, error=f"{type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
