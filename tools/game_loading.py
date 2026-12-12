"""固定点击链的 Now Loading 等待检查。"""
import math
import os
import time
from uuid import uuid4

import numpy as np
from PIL import Image

from story_catalog_ocr import line_text, normalized


LOADING_ROI = (380, 1205, 227, 60)
# 兜底用的反色墨迹图：只画 ROI，不再按帧名派生一张张全屏 PNG。
# 文件名必须每次唯一：调用方（tour_sequential_native.read_saved）按 (path, roi, scale)
# 缓存 OCR，固定名会让第二次及以后的兜底直接命中第一次的缓存结果，永远拿到同一份
# nowloading 文本；同时唯一名也顺手隔开了监控线程与工作线程的并发写（不再互相覆盖）。
INK_NAME = "loading-ink-{token}.png"
# 粗筛门槛：ROI 内的字形色像素数。只是「值不值得跑 OCR」的开关，不参与判定。
# 依据：真 loading 帧 ROI 实测 1670 个字形像素；305 张实机帧里 44 张为 0、
# 其余最低也在 80 以上，40 正落在这段空档里。
LOADING_INK_MIN = 40


class GameLoadingUnverified(ValueError):
    pass


class GameLoadingTimeout(TimeoutError):
    def __init__(self, evidence, elapsed):
        self.evidence = evidence
        self.elapsed = elapsed
        super().__init__(f"Now Loading 等待超时（{elapsed:.2f}s），最终帧：{evidence}")


def _is_loading(blocks, evidence, roi=LOADING_ROI):
    now = []
    loading = []
    candidates = []
    for block in blocks:
        text = normalized(block["text"]).casefold().rstrip(".")
        if text == "nowloading":
            candidates.append((block,))
        elif text == "now":
            now.append(block)
        elif text == "loading":
            loading.append(block)

    candidates.extend((left, right) for left in now for right in loading)
    last_error = None
    for candidate in candidates:
        try:
            text = line_text(candidate, roi)
        except ValueError as exc:
            last_error = exc
            continue
        if text.casefold().rstrip(".") == "nowloading":
            return True

    if candidates or loading or now:
        raise GameLoadingUnverified(f"Now Loading 未核实：期望完整标志、ROI={roi}内且置信度>=0.9，实际={blocks!r}，当前帧：{evidence}") from last_error
    return False


from pathlib import Path


def _loading_ink(source):
    """ROI 字形色掩码：粗筛与兜底墨迹图共用同一条判据，不许各写一份。

    逐条照抄原来的阈值，只是换成一次布尔掩码：r/g/b 先升 int16，
    免得 r-g、g-b 在 uint8 上回绕。
    """
    r = source[:, :, 0].astype(np.int16)
    g = source[:, :, 1].astype(np.int16)
    b = source[:, :, 2].astype(np.int16)
    return ((r > 100) & (r < 210) & (r - g > 10) & (r - g < 70)
            & (g - b > 10) & (g - b < 65))


def has_loading_ink(frame) -> bool:
    """粗筛：这一帧的 ROI 里到底有没有像 Now Loading 字色的像素。

    只决定跑不跑 OCR，不参与判定：命中仍走原 OCR + 原判据；
    不命中按原判据在「now/loading 候选为空」时的结果（False）直接判非 loading。
    先 crop 再 convert：只碰 227×60，不把整帧 720×1280 转成数组。
    """
    left, top, width, height = LOADING_ROI
    source = np.asarray(frame.crop((left, top, left + width, top + height)).convert("RGB"))
    if source.ndim != 3 or source.dtype != np.uint8:
        return True                     # 测试替身没有真像素：不省这一步，交给原 OCR
    if frame.size[0] < left + width or frame.size[1] < top + height:
        raise ValueError(f"帧尺寸放不下 LOADING_ROI：frame={frame.size}，ROI={LOADING_ROI}")
    return int(np.count_nonzero(_loading_ink(source))) >= LOADING_INK_MIN


def read_loading(nav, evidence, blocks):
    try:
        return _is_loading(blocks, evidence)
    except GameLoadingUnverified as original:
        if not any(normalized(b['text']).casefold().rstrip('.') == 'loading'
                   and b.get('score', 0) >= .9 for b in blocks):
            raise
        left, top, width, height = LOADING_ROI
        with Image.open(evidence, formats=('PNG',)) as frame:
            source = np.asarray(frame.convert('RGB'))
        # 画布必须还是整帧：OCR 服务（ocr_server._scaled_frame）只收 720×1280，
        # 之前存成 227×60 的 ROI 小块，每次兜底都被判 "unexpected frame dimensions" 打死。
        ink = np.full(source.shape, 255, np.uint8)
        roi = slice(top, top + height), slice(left, left + width)
        ink[roi][_loading_ink(source[roi])] = 0
        ink_path = str(Path(evidence).with_name(INK_NAME.format(token=uuid4().hex)))
        Image.fromarray(ink).save(ink_path)
        # 框是整帧坐标（和正常路径一致），判据仍按 LOADING_ROI 校验。
        verified = nav.ocr_saved_frame(ink_path, LOADING_ROI, scale=4)
        if not _is_loading(verified, evidence):
            raise original
        return True


def wait_game_loading(nav, frame_path, *, timeout=600, poll_interval=1.0,
                      clock=time.monotonic, sleep=time.sleep):
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("timeout 必须是有限的非负秒数")
    if not math.isfinite(poll_interval) or poll_interval <= 0:
        raise ValueError("poll_interval 必须是有限的正秒数")
    path = os.fspath(frame_path)
    if not isinstance(path, str) or not path:
        raise ValueError("frame_path 必须是非空文本路径")

    start = clock()
    loading_seen = False
    while True:
        if not nav.shot(str(path)):
            raise OSError(f"加载检查截图失败：{path}")
        blocks = nav.ocr_saved_frame(path, LOADING_ROI, scale=3)
        loading = read_loading(nav, path, blocks)
        elapsed = clock() - start
        if not loading:
            return {"loading_seen": loading_seen, "evidence": path, "elapsed": elapsed}
        loading_seen = True
        remaining = timeout - elapsed
        if remaining <= 0:
            raise GameLoadingTimeout(path, elapsed)
        sleep(min(poll_interval, remaining))
