"""Crop-backed reference substitution for the NORMAL layout judges (hardened).

What this is
------------
Drop-in replacement for `tools/portable_layout_reference.py`. It keeps every
judged geometry and threshold exactly as they are and only changes *where the
reference rectangle comes from*: the bounded ROI is cut out of the pinned
historical frame once, byte-pinned by sha256, and shipped as a tightly bounded
asset. No private full screenshot and no device value is carried.

What hardening changes, relative to the rehearsal version
--------------------------------------------------------
1. **Registration is code, not discovery.** The previous version scanned the
   asset root and trusted whichever `reference.json` claimed the wanted source
   digest. A dropped-in directory could therefore hijack a registered digest.
   Now `REGISTRY` hard-codes `source_sha256 -> (bundle name, raw
   reference.json sha256)` for the eleven audited references. The asset root is
   never scanned, so a stray bundle is never even opened.

2. **Metadata is digest-verified before it is parsed.** The raw bytes of
   `<bundle>/reference.json` are hashed and compared to the pinned metadata
   digest *first*; `json.loads` only ever sees bytes that already matched. A
   rewritten `reference.json` - including one rewritten together with a
   re-hashed crop so its internal hashes are self-consistent - is rejected on
   the raw pin.

3. **One read, one buffer.** Each crop is read once into memory, hashed, and
   decoded from that same `BytesIO` buffer. The previous version hashed with
   `read_bytes()` and then decoded the *path* again via `load_image`, so a file
   swapped between the two reads was hashed as A but compared as B.

4. **Sizes are bounded before allocation.** Metadata bytes, per-crop bytes,
   cumulative crop bytes, region count, ROI extent and decoded shape all have
   explicit ceilings.

5. **Registration is the only way in.** The bundle is selected by looking the
   digest up in `REGISTRY`, so an unregistered digest raises on that lookup. A
   registered digest whose bundle or crop is missing, oversized or tampered
   raises too. Nothing degrades to the full-frame comparison: in the R6
   packaging that full frame is exactly what is absent, so "compare against
   something else" was never a fallback, it was a silent substitution. The
   judged rectangle comes from the pinned crop and from nowhere else.

6. **A resolved digest is re-verified, never remembered.** The rehearsal kept a
   process-wide cache of resolved bundles and short-circuited `verify()` with a
   `_verified` flag, so a bundle tampered *after* the first resolve was answered
   from memory for the rest of the process lifetime. Convergence removes that
   hole: every `portable_reference()` call re-reads the metadata and the crops
   through `_read_bounded()` and re-checks them against the pins. The cached
   object survives only as a holder of already-decoded tiles, and those tiles
   were cut from bytes that hashed to the pin, so they cannot be stale content:
   a changed bundle surfaces as an integrity error on the next resolve instead
   of being answered from the previous one.

Bit-exactness
-------------
PIL `crop` is a pixel-region operation and `convert("RGB")` is per-pixel, so
cropping commutes with the loader's `convert("RGB")[:, :, ::-1]`. A stored tile
therefore reproduces `reference[y:y+h, x:x+w]` bit for bit, so NCC score, MAE and
mean-shift are bit-identical to the full-frame comparison.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path

import numpy as np
from PIL import Image

SCHEMA = "daily-normal-layout-reference/1"
RELATIVE_ASSETS = "MaaUma/assets/templates/daily_normal_layout"
# Isolation hook: set only when exercising the patch outside the tree that owns
# the assets (e.g. a portability rehearsal). Unset in production.
ENV_ASSET_ROOT = "NORMAL_LAYOUT_ASSET_ROOT"

FRAME_HEIGHT, FRAME_WIDTH = 1280, 720
# Ceilings. Measured maxima for the audited bundles are 1,556 B (metadata),
# 72,186 B (one crop) and 5 regions; the limits leave headroom without letting a
# corrupted bundle allocate anything interesting.
MAX_METADATA_BYTES = 32 * 1024
MAX_CROP_BYTES = 256 * 1024
MAX_BUNDLE_CROP_BYTES = 1024 * 1024
MAX_REGIONS = 16

INTEGRITY = "目录模板来源摘要变化"
MISSING = "目录模板资产缺失："
OVERSIZED = "目录模板资产超限："
BAD_ANCHOR = "目录模板缺少已核锚点："
BAD_SHAPE = "目录模板锚点尺寸不符："
BAD_METADATA = "目录模板元数据不合法："

# source_sha256 -> (bundle directory name, sha256 of the RAW reference.json bytes)
#
# Both halves are pinned. The source digest is what the judging modules already
# carry as a module constant (`REFERENCE_SHA`, `TOP_SHA`, `NORMAL_DETAIL_SHA`,
# `NORMAL_CARD_SHA`, `SUMMARY_LAYOUTS`); the metadata digest makes the shipped
# region table and crop digests immutable too. Confirmed against
# `manifest.json` byte-for-byte by `hardened/confirm_digests.py` before these
# constants were written.
REGISTRY: dict[str, tuple[str, str]] = {
    "a6f16e91acbdb9ab3a3129c8e0cbc2058685fe061d296bb3914687de245b7df4":
        ("preview-minus",
         "8382ea9edae555f181e3a4b2954877f2dda254f2a8422b48398baf2689ca4007"),
    "e368f01b91224acfd2551274b421a0482db6a0444d2348088802bf48dfa81987":
        ("preview-aptitude-a",
         "e76c92700d5035169b76beb0c5af53f18d0286e370b2cf790f922641f128054e"),
    "fc5b0c697a9e7e673b28c91d715f2ae3f8acb1a6437a886a70ae72cfaa656a46":
        ("preview-aptitude-s",
         "b3d14f7c0b2f1299452fc05b62eb318c6eb80a9b234ad00dc0c269d855e1d524"),
    "6acb643d9c56d25c3b35e3f92d8622b1959c1d20aeb17b2901d85f076f8f3dad":
        ("catalog-bottom", "8f9701d2e2468804e4a18b7f32ff6cc439f80d33a8e487247acaf619353fa240"),
    "969d32860118b63fcabb6723c08462511683eb9e205d5eab60696df3fe1b7070":
        ("catalog-top", "c6f70d3be4d715bf68ab6ac75a528e120ea711d8983fcd5056612939599ae368"),
    "bdf0d5627507d7204b422875d8f252255191baab2c51311c6028e09cc6e1b676":
        ("normal-detail-catalog",
         "64882d8e4757f8ffe1f1e6cc22d60b3370eb58666b6d6c0657352d39fcc93df9"),
    "2f3fddd8d37b51097e1c0f6aafe2857ab8538981d4d17f32ba46f20fe9bd19cb":
        ("normal-detail-selected",
         "fd3accd29517e127c94dbaa34766cbac3f3e6a6958111d873d9c6fc6841bf333"),
    "a21f9c19eb93cbf67079880f50756282d801d3317751275da867dea565c956b0":
        ("one-post-submit-001",
         "7cbeb717271630b4cdb5e117ba42bdf805b06c65c09d4ba1fef67ef3f0e36923"),
    "8ddf9f67948bf19e8a0c005a35b981d9deee1de4b4294db23f0b85a3a67da10c":
        ("one-pre-submit",
         "a049906215a831ce6faf626f94f39c1bde0a0951823bb78bab569b8c9dda958f"),
    "21e98af171e2b8c66393683afe91aa6dec95e87849ee2d1647605e9eb9efda0a":
        ("one-successor",
         "db3e6a324e26ca204e69db87822c62689e0628578357b72e997ee5dc0c8ed7a2"),
    "d76bff8eeebd8461fbf4621a8ba9a71fba0ff1bffcaff26c5b44c591a3c2d39e":
        ("two-successor",
         "ce48a4a3cc01955b90d164fa9f86b7f626cb0340b372cd514e54965f0c59923f"),
    "e9766789c57355304f4e0ab8feb6c5b1bea6ad24e1846dc4ceca5fc2e07de071":
        ("two-post-submit-002",
         "8f571fdf697d716052ae7c47cbd9c31176878f541fb5d519725321075835834a"),
    "2e367fbc44f3a9044f0834ae8a3263a30a09fb5481ddec1295b7ee37f1c9e60e":
        ("two-after-sale-cancel",
         "2b734558e43531e5c80c7401eba30d0ff32bdd8ddeb82c3826f15e89a45744e4"),
    "e855e64bdcbb08f2ae6384b9ae4011d6d7aac621c6573a4993162c381420fc65":
        ("single-result-transition",
         "d2f2805105ca6dedb828660d29aa5de41addbb808ec5182f4f09a5023c6385b6"),
}

_HEX = "0123456789abcdef"


def assets_root(root: Path) -> Path:
    override = os.environ.get(ENV_ASSET_ROOT)
    if override:
        return Path(override)
    return Path(root) / RELATIVE_ASSETS


def _digest(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


def _is_digest(value) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(char in _HEX for char in value))


def _read_bounded(path: Path, limit: int, label: str) -> bytes:
    """Read a file once, with the size ceiling enforced before and after."""
    try:
        stat = path.stat()
    except OSError as exc:
        raise ValueError(MISSING + label) from exc
    if not path.is_file():
        raise ValueError(MISSING + label)
    if stat.st_size > limit:
        raise ValueError(OVERSIZED + f"{label} ({stat.st_size} > {limit} B)")
    try:
        blob = path.read_bytes()
    except OSError as exc:
        raise ValueError(MISSING + label) from exc
    if len(blob) > limit:
        raise ValueError(OVERSIZED + f"{label} ({len(blob)} > {limit} B)")
    return blob


def _decode_bgr(blob: bytes, shape: tuple[int, int, int], label: str) -> np.ndarray:
    """Decode a pinned crop buffer exactly as `daily_race_vision.load_image` would."""
    height, width, channels = shape
    with Image.open(io.BytesIO(blob)) as source:
        if source.size != (width, height):
            raise ValueError(BAD_SHAPE + f"{label} ({source.size} != {(width, height)})")
        image = np.asarray(source.convert("RGB"))[:, :, ::-1].copy()
    if image.shape != shape:
        raise ValueError(BAD_SHAPE + f"{label} ({image.shape} != {shape})")
    return image


def _parse_key(raw) -> tuple[int, int, int, int]:
    if not isinstance(raw, str):
        raise ValueError(BAD_METADATA + "锚点键非字符串")
    parts = raw.split(",")
    if len(parts) != 4:
        raise ValueError(BAD_METADATA + "锚点键字段数不为 4")
    try:
        key = tuple(int(part) for part in parts)
    except ValueError as exc:
        raise ValueError(BAD_METADATA + "锚点键含非整数") from exc
    x, y, w, h = key
    if w <= 0 or h <= 0 or x < 0 or y < 0:
        raise ValueError(BAD_METADATA + f"锚点范围非法：{raw}")
    if x + w > FRAME_WIDTH or y + h > FRAME_HEIGHT:
        raise ValueError(BAD_METADATA + f"锚点越出原始布局：{raw}")
    return key


def _parse_regions(meta: dict, digest: str) -> dict[tuple[int, int, int, int], dict]:
    # Reached only after the raw bytes matched the pinned metadata digest, so the
    # fields below are read straight out of the audited table: a missing key is a
    # pin that lied, and it surfaces as the KeyError naming that key.
    if meta["schema"] != SCHEMA:
        raise ValueError(INTEGRITY)
    if meta["source_sha256"] != digest:
        raise ValueError(INTEGRITY)
    regions = meta["regions"]
    if not isinstance(regions, dict) or not 1 <= len(regions) <= MAX_REGIONS:
        raise ValueError(BAD_METADATA + f"锚点表缺失或超限：{len(regions)} 条")
    parsed: dict[tuple[int, int, int, int], dict] = {}
    for raw_key, entry in regions.items():
        key = _parse_key(raw_key)
        if key in parsed:
            raise ValueError(BAD_METADATA + f"锚点重复：{raw_key}")
        if not isinstance(entry, dict):
            raise ValueError(BAD_METADATA + f"锚点条目非对象：{raw_key}")
        name = entry["crop"]
        if (not isinstance(name, str) or not name or name in (".", "..")
                or "/" in name or "\\" in name or not name.endswith(".png")):
            raise ValueError(BAD_METADATA + f"裁剪文件名非法：{raw_key} -> {name!r}")
        if not _is_digest(entry["sha256"]):
            raise ValueError(BAD_METADATA + f"裁剪摘要非法：{raw_key} -> {entry['sha256']!r}")
        shape = entry["shape"]
        if shape != [key[3], key[2], 3]:
            raise ValueError(BAD_METADATA + f"裁剪形状与锚点不符：{raw_key} {shape} != "
                                            f"{[key[3], key[2], 3]}")
        parsed[key] = entry
    return parsed


class PortableReference:
    """A pinned reference frame materialised only inside its judged ROIs."""

    def __init__(self, bundle: Path, digest: str, meta_digest: str):
        self.bundle = Path(bundle)
        self.digest = digest
        self.meta_digest = meta_digest
        self.name = self.bundle.name
        self.regions: dict[tuple[int, int, int, int], dict] = {}
        self._blobs: dict[tuple[int, int, int, int], bytes] = {}
        self._tiles: dict[tuple[int, int, int, int], np.ndarray] = {}
        self.meta_bytes = 0
        self.crop_bytes = 0
        self.decodes = 0
        self.verify_calls = 0

    # -- integrity ---------------------------------------------------------
    def verify(self) -> None:
        """Re-read the pinned bytes and fail closed unless they still match.

        Order matters: the raw metadata digest is checked before the JSON is
        parsed, so a crafted `reference.json` never reaches the parser, and each
        crop is hashed from the same buffer that is later decoded.

        This deliberately has no "already verified" short circuit. It runs on
        every resolve, so bytes changed after an earlier resolve are caught here
        rather than answered from the previous one. The new state is published
        only once every crop matched, so a partial failure cannot leave the
        object holding a mixed generation of blobs.
        """
        self.verify_calls += 1
        label = f"{self.name}/reference.json"
        blob = _read_bounded(self.bundle / "reference.json",
                             MAX_METADATA_BYTES, label)
        if _digest(blob) != self.meta_digest:
            raise ValueError(INTEGRITY)
        try:
            meta = json.loads(blob.decode("utf8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(INTEGRITY) from exc
        if not isinstance(meta, dict):
            raise ValueError(INTEGRITY)
        regions = _parse_regions(meta, self.digest)
        blobs: dict[tuple[int, int, int, int], bytes] = {}
        total = 0
        for key, entry in regions.items():
            label = f"{self.name}/{entry['crop']}"
            crop = _read_bounded(self.bundle / entry["crop"], MAX_CROP_BYTES, label)
            if _digest(crop) != entry["sha256"]:
                raise ValueError(INTEGRITY)
            total += len(crop)
            if total > MAX_BUNDLE_CROP_BYTES:
                raise ValueError(OVERSIZED + f"{self.name} 累计 {total} B")
            blobs[key] = crop
        self.meta_bytes, self.regions = len(blob), regions
        self._blobs, self.crop_bytes = blobs, total

    # -- tiles -------------------------------------------------------------
    def tile(self, x: int, y: int, w: int, h: int) -> np.ndarray:
        """The exact reference rectangle the judge would slice out of the frame.

        The object is only ever handed out by `portable_reference()` after
        `verify()` published `regions` and `_blobs`, so an anchor missing from
        `regions` here is missing from the pinned bundle - not "not loaded yet".
        A missing tile is an incomplete portability build, never a licence to
        compare against something else.
        """
        key = (int(x), int(y), int(w), int(h))
        if key in self._tiles:
            return self._tiles[key]
        if key not in self.regions:
            raise ValueError(BAD_ANCHOR + ",".join(str(part) for part in key))
        entry = self.regions[key]
        image = _decode_bgr(self._blobs[key], (key[3], key[2], 3), f"{self.name}/{entry['crop']}")
        self.decodes += 1
        self._tiles[key] = image
        return image


_CACHE: dict[tuple[str, str], PortableReference] = {}


def reset_cache() -> None:
    """Drop resolved bundles. Only needed by tests that inspect the cache."""
    _CACHE.clear()


def portable_reference(reference, digest: str, *, root) -> PortableReference:
    """Resolve a registered digest to its pinned crop bundle.

    `reference` is the frame path the judge already carries and stays in the call
    shape the judges and the replay harness use; it is never opened. Which
    rectangle answers a judge is decided by `digest` alone, so a digest that is
    not registered raises on the registry lookup rather than handing the caller a
    full-frame comparison that the packaging motivating this module does not even
    ship.

    Resolution never answers from memory alone. The cached object is reused only
    so already-decoded tiles do not have to be cut again; `verify()` re-reads and
    re-hashes the bundle on every call, so a bundle that changed since the last
    resolve raises `目录模板来源摘要变化` instead of being served stale.
    """
    bundle_name, meta_digest = REGISTRY[digest]
    base = assets_root(root)
    bundle = base / bundle_name
    if not bundle.is_dir():
        raise ValueError(MISSING + str(bundle_name))
    cache_key = (str(base), digest)
    if cache_key not in _CACHE:
        _CACHE[cache_key] = PortableReference(bundle, digest, meta_digest)
    resolved = _CACHE[cache_key]
    resolved.verify()
    return resolved
