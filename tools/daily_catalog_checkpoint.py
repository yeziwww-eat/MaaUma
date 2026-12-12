"""已审核月光目录的同帧卡片检查；只输出目录证据。"""
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

try:
    from .daily_race_vision import identify, load_image, THRESHOLD, MAX_MAE, MAX_MEAN_SHIFT
    from .nav import imgmatch
    from .daily_race_entry_ocr import _modal_guard, EVENT_HEADING
    from .daily_race_control_ocr import CONTROLS
    from .story_catalog_ocr import line_text, normalized
    from .portable_layout_reference import portable_reference
except ImportError:
    from daily_race_vision import identify, load_image, THRESHOLD, MAX_MAE, MAX_MEAN_SHIFT
    from nav import imgmatch
    from daily_race_entry_ocr import _modal_guard, EVENT_HEADING
    from daily_race_control_ocr import CONTROLS
    from story_catalog_ocr import line_text, normalized
    from portable_layout_reference import portable_reference

ROOT = Path(__file__).resolve().parents[1]
REFERENCE = ROOT / "_research/feature-evidence/live400/difficulty-scroll-1.png"
REFERENCE_SHA = "6acb643d9c56d25c3b35e3f92d8622b1959c1d20aeb17b2901d85f076f8f3dad"
REGIONS = ((80,620,135,86), (80,764,135,88), (80,909,135,88),
           (0,1000,720,28), (690,615,30,413))
TOP_REFERENCE = REFERENCE.with_name("difficulty-scroll-origin.png")
TOP_SHA = "969d32860118b63fcabb6723c08462511683eb9e205d5eab60696df3fe1b7070"
# pixel-review 中的彩色赛事卡区域，同时覆盖赛事名、难度与可用外观。
TOP_REGIONS = ((80,674,135,88), (75,819,140,90))
BOTTOM_LABELS = (("HARD", (80,655,130,45)), ("NORMAL", (80,800,135,45)),
                 ("EASY", (80,948,135,45)))
TOP_LABELS = (("EXTREME", CONTROLS["extreme"][1]), ("VERY HARD", (75,860,145,43)))


def compare_anchors(current, tile, regions, page):
    """Judge one decoded frame against reference rectangles from `tile`.

    `tile` answers (x, y, w, h). The fixed-crop path passes
    `PortableReference.tile`, so its rectangles come from the pinned bundle; the
    current-frame path passes a slice of the run's own earlier frame. Both share
    this one judgement, so NCC score, MAE and mean shift stay bit-identical.
    """
    parts = []
    for x, y, w, h in regions:
        patch = current[y:y+h, x:x+w]
        tpl = tile(x, y, w, h)
        score, _, _ = imgmatch.match_in_roi(patch, tpl, (0,0,w,h))
        delta = patch.astype(float) - tpl.astype(float)
        mae = float(np.abs(delta).mean())
        shift = float(np.abs(delta.mean(axis=(0,1))).max())
        parts.append(dict(roi=[x,y,w,h], score=score, mae=mae, mean_shift=shift,
                          passed=score >= THRESHOLD and mae <= MAX_MAE and shift <= MAX_MEAN_SHIFT))
    return dict(page=page if all(p["passed"] for p in parts) else "unknown", anchors=parts)


def _layout_identity(frame, reference, digest, regions, page):
    # 摘要只解析为已注册的裁剪资产；参考矩形只来自 portable.tile，无整帧回退。
    portable = portable_reference(reference, digest, root=ROOT)
    current = load_image(frame)
    if current.shape != (1280,720,3):
        raise ValueError("非原始布局")
    return compare_anchors(current, portable.tile, regions, page)


# D2 第一次 NORMAL 点选后的原图。入口和开关的可用外观只与这张图比对。
NORMAL_RUN = ROOT / ("_debug/daily-normal-detail/2026-12-07/"
                     "0cab2bbd838944378a0d00cea5e7d5dd/805488458a1e44ef8c9886473491329a")
NORMAL_DETAIL_SHA = "2f3fddd8d37b51097e1c0f6aafe2857ab8538981d4d17f32ba46f20fe9bd19cb"
NORMAL_CARD_SHA = "bdf0d5627507d7204b422875d8f252255191baab2c51311c6028e09cc6e1b676"


def read_normal_identity(frame, read):
    _modal_guard(frame, read)
    evidence = {}
    for label, roi in (("競賽詳情", (265,35,190,60)), ("月光賞", (225,216,270,62)),
                       ("NORMAL", (225,278,270,47))):
        rows = read(frame, roi, scale=3)
        if len(rows) != 1 or rows[0]["text"] != label or line_text(rows, roi) != label:
            raise ValueError("详情文字未核实：" + label)
        evidence[label] = rows[0]
    return evidence


def read_normal_entry(frame, read):
    from daily_race_content import read_batch_mode
    from daily_race_probe import CONTENT_REGIONS, scaled_roi_reader

    layout = _layout_identity(frame, NORMAL_RUN / "selected-detail.png", NORMAL_DETAIL_SHA,
                              ((267,225,187,96), (270,1070,181,47), (378,1145,278,73)),
                              "normal_detail")
    if layout["page"] != "normal_detail":
        raise ValueError("未核实 NORMAL 详情及可用入口外观")
    identity = read_normal_identity(frame, read)
    if not read_batch_mode(scaled_roi_reader(read)(frame, CONTENT_REGIONS["daily_entry"])):
        raise ValueError("NORMAL 一併參賽未开启")
    roi = (445,1155,150,55)
    blocks = read(frame, roi, scale=2)
    if len(blocks) != 1 or line_text(blocks, roi) != "參賽!":
        raise ValueError("NORMAL 详情參賽入口原框未核实")
    return identity, blocks[0]


def read_normal_card_tickets(frame, read):
    from daily_race_content import _inside, _text

    # 难度目录右上角：独立核验票券图标，仅从数字原框读取余额。
    layout = _layout_identity(frame, NORMAL_RUN / "catalog-1.png", NORMAL_CARD_SHA,
                              ((531,11,36,27),), "daily_ticket")
    if layout["page"] != "daily_ticket" or bottom_identity(frame)["page"] != "moonlight_bottom":
        raise ValueError("NORMAL 目录或每日票券图标未核实")
    roi = (612,10,68,29)
    rows = read(frame, roi, scale=3)
    if len(rows) != 1 or not _inside(rows[0], (612,10,680,39)):
        raise ValueError("NORMAL 目录票数原框未核实")
    value = _text(rows[0])
    if not re.fullmatch(r"[0-3]/3", value):
        raise ValueError("NORMAL 目录票数未唯一识别")
    return int(value[0])


def bottom_identity(frame):
    return _layout_identity(frame, REFERENCE, REFERENCE_SHA, REGIONS, "moonlight_bottom")


def _read_labels(frame, read, labels, target=None):
    _modal_guard(frame, read)
    match = None
    for label, roi in (("每日競賽", EVENT_HEADING), *labels, ("返回", (35,1050,90,60))):
        blocks = read(frame, roi, scale=4)
        if line_text(blocks, roi) != normalized(label):
            raise ValueError("目录文字与已核卡位或页面不符")
        if label == target:
            visible = [b for b in blocks if b.get("text", "").strip()]
            if len(visible) != 1 or match is not None:
                raise ValueError("难度文字框不唯一")
            if visible[0]["text"].strip() != label:
                raise ValueError("难度原框文字与已核标签不完全一致")
            match = visible[0]
    return match


def verify_bottom(frame, ocr_saved_frame):
    identity = bottom_identity(frame)
    if identity["page"] != "moonlight_bottom":
        raise ValueError("月光底部模板不完整")
    _read_labels(frame, ocr_saved_frame, BOTTOM_LABELS)
    return identity


def locate_difficulty_card(frame, label, ocr_saved_frame):
    """返回已核布局与目标原框。仅在已核布局中允许目标不可见。"""
    identity = bottom_identity(frame)
    labels = BOTTOM_LABELS
    if identity["page"] == "unknown":
        if identify(frame)["sid"] != "daily_difficulties":
            raise ValueError("未核实月光难度目录")
        identity = _layout_identity(frame, TOP_REFERENCE, TOP_SHA, TOP_REGIONS, "moonlight_top")
        if identity["page"] == "unknown":
            raise ValueError("月光顶部卡片可用外观未核实")
        labels = TOP_LABELS
    return identity["page"], _read_labels(frame, ocr_saved_frame, labels, label)


def observe_difficulty_card(frame, label, ocr_saved_frame):
    page, block = locate_difficulty_card(frame, label, ocr_saved_frame)
    if block is None:
        raise ValueError("当前帧缺少所选难度的完整卡片")
    return page, block


def read_requested_catalog(request_path, catalog_path, *, now):
    """核对原请求、游戏日和目录来源，返回本次读取的原请求字节。"""
    try:
        from .daily_difficulty_catalog import catalog_digest, load_catalog, require_available, validate_catalog
        from .daily_race_plan import game_day
    except ImportError:
        from daily_difficulty_catalog import catalog_digest, load_catalog, require_available, validate_catalog
        from daily_race_plan import game_day

    request_path = Path(request_path)
    raw_request = request_path.read_bytes()
    request = json.loads(raw_request)
    if not isinstance(request, dict) or request.get("race") != "moonlight" or request.get("day") != game_day(now):
        raise ValueError("请求赛事或游戏日不符")
    catalog = load_catalog("moonlight", catalog_path, now=now)
    if not catalog.get("source") or "expires_at" not in catalog:
        raise ValueError("目录缺少设备来源或有效期")
    difficulty = request.get("difficulty")
    if require_available(catalog, difficulty, now=now)["id"] != difficulty:
        raise ValueError("原请求难度不是规范身份")
    digest = catalog_digest(catalog)
    if request.get("schema") == "daily-navigation-request/1":
        operation = request.get("operation_id")
        if request.get("catalog_sha256") != digest or request.get("phase") not in ("navigation", "prepared"):
            raise ValueError("原导航请求缺少匹配的目录身份或阶段")
    elif request.get("schema") == "daily-current-research/1":
        operation = request.get("request_id")
        # 原研究请求绑定源文件字节，其校验过的目录副本使用了不同的 JSON 排版。
        records = [r for r in request["sources"] if Path(r["path"]).name == "catalog.json"]
        if len(records) != 1:
            raise ValueError("请求的目录来源不唯一")
        original = (request_path.parent / records[0]["path"]).read_bytes()
        if (hashlib.sha256(original).hexdigest() != records[0]["sha256"]
                or validate_catalog(json.loads(original), race="moonlight", now=now) != catalog):
            raise ValueError("原请求目录来源摘要或副本不符")
    else:
        raise ValueError("未知每日请求格式")
    if not isinstance(operation, str) or not re.fullmatch("[0-9a-f]{32}", operation):
        raise ValueError("缺少原请求身份")
    return raw_request, request, operation, catalog, digest


def preview_requested_card(request_path, catalog_path, frame, *, ocr_saved_frame, clock=None):
    """以已保存请求预览其目录证据帧；不创建请求、推进导航或派发输入。"""
    try:
        from .daily_difficulty_catalog import validate_catalog
        from .daily_race_plan import game_day
    except ImportError:
        from daily_difficulty_catalog import validate_catalog
        from daily_race_plan import game_day
    clock = clock or (lambda: datetime.now(timezone.utc))
    request_path, frame = Path(request_path), Path(frame)
    now = clock()
    raw_request, request, operation, catalog, digest = read_requested_catalog(request_path, catalog_path, now=now)
    difficulty = request["difficulty"]
    frame_sha = hashlib.sha256(frame.read_bytes()).hexdigest()
    if frame_sha not in {item["sha256"] for item in catalog["evidence"]}:
        raise ValueError("保存帧不属于原请求目录证据")
    page, block = observe_difficulty_card(frame, difficulty.replace("_", " ").upper(), ocr_saved_frame)
    finished = clock()
    if (finished < now or game_day(finished) != request["day"]
            or request_path.read_bytes() != raw_request or hashlib.sha256(frame.read_bytes()).hexdigest() != frame_sha):
        raise ValueError("读取期间请求、截图或游戏日变化")
    validate_catalog(catalog, now=finished)
    return dict(status="observed", page=page, race="moonlight", difficulty=difficulty,
                request_id=operation, catalog_sha256=digest, frame_sha256=frame_sha,
                block=block, can_select=False, can_submit=False)
