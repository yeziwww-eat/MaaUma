"""Explicit "current capture frame" comparison for the daily catalog observation.

Why this exists
---------------
`daily_catalog_checkpoint._layout_identity(frame, reference, digest, ...)` answers
one question: *does this frame match the audited layout*. Since the D2
convergence it can only answer it from the fixed-crop registry, keyed by a
pinned digest (`portable_layout_reference.REGISTRY[digest]`). That is deliberate:
an unregistered digest used to fall through to a whole-frame comparison against a
reference image the R6 packaging does not even ship, i.e. a silent substitution
rather than a fallback.

`daily_catalog_collect.observe_route` asks a different question after the second
scroll: *are these two scroll positions the same complete list bottom*. Both
sides are private frames saved by that same observation, so the second frame is
compared against the first frame of the run - never against the audited layout.
Handing that run-local digest to `_layout_identity` is a category error and
raises `KeyError` on the registry lookup (`portable_layout_reference.py`: the
lookup is the only way in).

What this module guarantees
--------------------------
1. **Separated from the fixed crops.** No registry lookup, no bundle, no asset
   root. A run-local digest can never be resolved into a pinned crop, and a
   pinned digest is never used as a stand-in for the run's earlier frame.
2. **One read, one buffer.** Each frame is read once through a single binary
   handle, hashed from those bytes, and decoded from the very same buffer, so the
   frame that was hashed is the frame that is compared.
3. **Bounded before allocation.** The read itself is capped at `MAX_FRAME_BYTES + 1`
   on the already-open handle, so an oversized or substituted file cannot
   allocate past the ceiling; the decoded size must be the original 1280x720
   layout *before* the PIL conversion to RGB.
4. **Two recorded digests, both verified.** The earlier frame and the current
   frame each carry the sha256 recorded by the capturing `photo()` call. Both are
   re-checked against the bytes actually read before any comparison, so a frame
   that changed on disk after capture can never be compared as if it were current.
5. **One judgement.** Scoring is `daily_catalog_checkpoint.compare_anchors`, the
   same NCC / MAE / mean-shift test the fixed-crop path uses, so a pass here
   means exactly what a pass there means.
"""
from __future__ import annotations

import hashlib
import io
from pathlib import Path

import numpy as np
from PIL import Image

try:  # 平铺导入：tools/ 直接进入 sys.path 时的既有用法
    from daily_catalog_checkpoint import compare_anchors
except ImportError:  # 包内导入：两种导入方式同时保留
    from .daily_catalog_checkpoint import compare_anchors

FRAME_HEIGHT, FRAME_WIDTH = 1280, 720
# Audited catalog frames are 720x1280 PNGs well under 2 MB; the ceiling stops a
# corrupted or substituted file from allocating anything interesting.
MAX_FRAME_BYTES = 4 * 1024 * 1024

MISSING = "当前采集帧缺失："
OVERSIZED = "当前采集帧超限："
BASELINE_CHANGED = "当前采集帧基线摘要不符："
CURRENT_CHANGED = "当前采集帧摘要不符："
BAD_SHAPE = "当前采集帧非原始布局："


def read_frame(path, expected=None, *, role="baseline") -> tuple[str, np.ndarray]:
    """Return (sha256, BGR image) for `path`, read once and decoded from that buffer.

    The read is bounded on the already-open handle, the recorded `expected`
    digest (when given) is verified against the very bytes that get decoded, and
    the geometry is checked before PIL converts the pixels to RGB.
    """
    path = Path(path)
    label = path.name
    if not path.is_file():
        raise ValueError(MISSING + label)
    try:
        with path.open("rb") as handle:
            blob = handle.read(MAX_FRAME_BYTES + 1)
    except OSError as exc:
        raise ValueError(MISSING + label) from exc
    if len(blob) > MAX_FRAME_BYTES:
        raise ValueError(OVERSIZED + f"{label} (> {MAX_FRAME_BYTES} B)")
    if not blob:
        raise ValueError(MISSING + label)
    digest = hashlib.sha256(blob).hexdigest()
    if expected is not None and digest != expected:
        prefix = CURRENT_CHANGED if role == "current" else BASELINE_CHANGED
        raise ValueError(f"{prefix}{label} {digest} != {expected}")
    try:
        source = Image.open(io.BytesIO(blob))
    except (OSError, ValueError) as exc:
        raise ValueError(MISSING + label) from exc
    try:
        if source.size != (FRAME_WIDTH, FRAME_HEIGHT):
            raise ValueError(BAD_SHAPE + f"{label} {source.size}")
        try:
            rgb = source.convert("RGB")
        except (OSError, ValueError) as exc:
            raise ValueError(MISSING + label) from exc
        image = np.asarray(rgb)[:, :, ::-1].copy()
    finally:
        source.close()
    return digest, image


def current_frame_identity(frame, baseline, baseline_digest, current_digest, regions, page):
    """Compare the current frame with this run's earlier frame inside `regions`.

    `baseline`/`baseline_digest` and `frame`/`current_digest` name two private
    saved frames of the same observation and the sha256 recorded for each when
    `photo()` captured it. Both pairs are verified before the comparison: a frame
    whose bytes changed, or whose recorded digest belongs to some other frame,
    raises instead of being compared as if it were current.
    """
    _, current = read_frame(frame, current_digest, role="current")
    _, earlier = read_frame(baseline, baseline_digest, role="baseline")
    return compare_anchors(current, lambda x, y, w, h: earlier[y:y+h, x:x+w], regions, page)
