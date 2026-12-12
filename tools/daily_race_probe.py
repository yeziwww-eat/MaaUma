"""每日挑战只读检查；不点击、不提交、不重启调度，不修改参赛日志。

必须经由本机空闲且调度已暂停的API状态门槛。读同一保存帧的模板与ROI
内容，避免「先认页面、再OCR到下一帧」的证据混用。unknown不允许推算票数。
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import uuid

try:
    from .daily_race_content import (HUB_TICKET_REGIONS, read_batch_mode, read_hub_fraction,
                                     read_hub_tickets)
    from .daily_race_plan import NeedsReview
except ImportError:
    from daily_race_content import (HUB_TICKET_REGIONS, read_batch_mode, read_hub_fraction,
                                    read_hub_tickets)
    from daily_race_plan import NeedsReview

ROOT = Path(__file__).resolve().parents[1]
CONTENT_REGIONS = {
    "daily_hub": ((250, 810, 100, 70), (560, 820, 80, 40)),
    "daily_entry": (250, 1040, 220, 90),
}
ROI_SCALES = {
    CONTENT_REGIONS["daily_hub"][0]: 3,
    CONTENT_REGIONS["daily_hub"][1]: 4,
    CONTENT_REGIONS["daily_entry"]: 2,
}


def scaled_roi_reader(ocr_saved_frame):
    """固定已验证ROI的缩放；未知区域拒绝调用，坐标由底层还原至原图。"""
    def read(frame, roi):
        if roi not in ROI_SCALES:
            raise NeedsReview("未验证的内容识别区域")
        return ocr_saved_frame(frame, roi, scale=ROI_SCALES[roi])
    return read


# 每日挑战左卡票数的三个已取证倍数。2026-12-09 05:35:12 大厅原帧（SHA 6559ef37…）目视为
# 2/3，固定 scale=3 却把斜杠并成 "1"（"213"）；而 12-07 的 0/3、2/3、3/3 又分别有某个
# 其它固定倍数失败，所以不存在能同时覆盖两天版面、又不偷看期望值的单一倍数。
HUB_DAILY_SCALES = (1, 2, 3)
# 每日左卡既在 scaled_roi_reader 里按 ROI_SCALES 钉死一个倍数（其它调用方仍这么读），
# 又在 read_daily_hub_tickets 里按 HUB_DAILY_SCALES 多尺度表决。两处各自漂移会让同一张卡
# 出现互相矛盾的"已取证倍数"，所以在两者都定义完之后当场钉死。
assert (ROI_SCALES[CONTENT_REGIONS["daily_hub"][0]] in HUB_DAILY_SCALES
        and HUB_DAILY_SCALES == (1, 2, 3)), \
    "每日左卡固定倍数与多尺度清单必须同步（已取证 1×/2×/3×，固定倍数须落在其中）"


def read_daily_hub_tickets(frame, read):
    """每日挑战左卡票数：同一帧多尺度重读，只采信跨尺度一致的真 N/M。

    判据仍是 daily_race_content 的原斜杠判据：NFKC 归一化后必须完整匹配合法 "N/M"、
    落在原 ROI、score≥0.8、必须唯一；不解析合并串（如 "213"）、不按期望票数推断、
    不做近似匹配、不放宽上限校验。三个尺度全部读完再表决，且必须同时满足三条：

    1. 至少两个尺度读到显式 N/M —— 合并串只是弃权，一个尺度支持不算证据；
    2. 这些显式分数必须完全一致；**任一尺度读到不同的显式分数即判矛盾并拒绝**，
       即使有两个尺度互相一致（例如 2/3、2/3、2/4 必须拒，不能按多数取 2）；
    3. 上限仍是每日卡的 3、且 0 <= 当前 <= 上限（原 read_hub_tickets 的规则）。

    read 必须是可显式给 scale 的同一帧识别器（ocr_saved_frame(frame, roi, scale=…)），
    不能是已钉死倍数的 scaled_roi_reader，否则同一帧证据会退化成单尺度猜测。
    """
    roi = CONTENT_REGIONS["daily_hub"][0]
    fractions, reasons = [], []
    for scale in HUB_DAILY_SCALES:
        # 读不到帧/识别器故障不算"该档弃权"：读取本身先抛出，只把判据弃权旁记进 reasons。
        blocks = read(frame, roi, scale=scale)
        try:
            fractions.append(read_hub_fraction(blocks, "daily"))
        except NeedsReview as error:
            reasons.append(str(error))
    if len(fractions) < 2:
        raise NeedsReview("票数未能跨尺度一致识别，禁止猜测剩余次数"
                          + (f"（原判据:{reasons[0]}）" if reasons else ""))
    if len(set(fractions)) != 1:
        raise NeedsReview("多尺度票数互相矛盾，禁止猜测剩余次数")
    current, maximum = fractions[0]
    if maximum != HUB_TICKET_REGIONS["daily"][1] or not 0 <= current <= maximum:
        raise NeedsReview("票券上限或数量变化，先核实游戏规则")
    return current


def require_paused_idle(state):
    """API缺字段也视为无法证明空闲；不得仅依据旧截图操作设备。"""
    if not isinstance(state, dict) or state.get("status") != "idle":
        raise NeedsReview("引擎未确认空闲，停止只读检查")
    sched = state.get("sched")
    if (not isinstance(sched, dict) or sched.get("running") is not False
            or "current" not in sched or sched["current"] is not None):
        raise NeedsReview("必须先确认调度已暂停且没有正在执行任务")


def inspect_frame(frame, *, identify, read_roi):
    """依赖注入只读函数；先判屏，只有已知页才读取内容，不输出动作许可。

    read_roi 必须是可直接给 scale 的同一帧识别器（ocr_saved_frame(frame, roi, scale=…)），
    与 read_daily_hub_tickets 的契约一致；scaled_roi_reader 无 scale 形参，不能直接传。
    """
    visual = identify(frame)
    sid = visual.get("sid", "unknown") if isinstance(visual, dict) else "unknown"
    result = {"page": sid, "status": "page_only",
              "can_submit": False, "content": {},
              "reason": "只读检查不构成参赛授权"}
    roi = CONTENT_REGIONS.get(sid)
    if roi is None:
        if sid == "unknown":
            result.update(status="unknown", reason="页面身份未确认")
        return result
    try:
        if sid == "daily_hub":
            # 两张卡的票数字号不同，分别取ROI：左卡走多尺度表决，右卡仍是唯一取证的固定4×；
            # 任一读取失败都保留为未知。
            content = {"daily_tickets": read_daily_hub_tickets(frame, read_roi),
                       "legend_tickets": read_hub_tickets(
                           read_roi(frame, roi[1], scale=ROI_SCALES[roi[1]]), "legend")}
        else:
            blocks = read_roi(frame, roi, scale=ROI_SCALES[roi])
            content = {"batch_mode": read_batch_mode(blocks)}
        result.update(status="observed", content=content)
    except NeedsReview as exc:
        result.update(status="needs_review", reason=str(exc))
    return result


def capture_probe(*, state_reader, capture, identify, read_roi, directory, clock=None):
    """有界采集时段及帧摘要；API核对不是原子设备锁，因此始终只读。"""
    clock = clock if clock is not None else lambda: datetime.now(timezone.utc)
    def now():
        value = clock()
        if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
            raise NeedsReview("取证时间须带明确时区")
        return value.astimezone(timezone.utc)
    require_paused_idle(state_reader())
    started = now()
    local = started.astimezone(timezone(timedelta(hours=8)))
    refresh = local.replace(hour=5, minute=0, second=0, microsecond=0)
    if local >= refresh:
        refresh += timedelta(days=1)
    deadline = min(started + timedelta(seconds=30), refresh.astimezone(timezone.utc))
    last = started
    def fresh():
        nonlocal last
        current = now()
        if not last <= current < deadline:
            raise NeedsReview("取证超时、时钟倒退或跨05:00边界，不发布当前观察")
        last = current
        return current
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    frame = directory / ("daily_probe_" + uuid.uuid4().hex + ".png")
    if capture(str(frame)) is not True:
        raise NeedsReview("截图失败，不沿用上次截图")
    captured = fresh()
    def digest():
        try:
            if not frame.is_file() or not 0 < frame.stat().st_size <= 16 * 1024 * 1024:
                raise NeedsReview("保存帧缺失、空白或超出边界")
            return hashlib.sha256(frame.read_bytes()).hexdigest()
        except OSError as exc:
            raise NeedsReview("保存帧无法核验") from exc
    original = digest()
    def checked(callback):
        def read(*args, **kwargs):
            fresh()
            if digest() != original:
                raise NeedsReview("取证帧已变化，不混用页面与内容")
            result = callback(*args, **kwargs)
            fresh()
            if digest() != original:
                raise NeedsReview("取证期间帧已变化")
            return result
        return read
    require_paused_idle(state_reader())
    report = inspect_frame(str(frame), identify=checked(identify), read_roi=checked(read_roi))
    require_paused_idle(state_reader())
    finished = fresh()
    if digest() != original:
        raise NeedsReview("发布前取证帧已变化")
    report.update(observed_at=started.isoformat(), captured_at=captured.isoformat(),
                  reported_at=finished.isoformat(), valid_until=deadline.isoformat(),
                  frame=frame.name, frame_sha256=original)
    report_path = frame.with_suffix(".json")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview-frame", type=Path, help="仅在已保存的目录原帧上预览所选难度")
    parser.add_argument("--request", type=Path, help="原每日请求 JSON")
    parser.add_argument("--catalog", type=Path, help="请求绑定的难度目录 JSON")
    args = parser.parse_args(argv)
    if any((args.preview_frame, args.request, args.catalog)):
        if not all((args.preview_frame, args.request, args.catalog)):
            parser.error("保存帧预览须同时给出 --preview-frame、--request 和 --catalog")
        try:
            from .daily_catalog_checkpoint import preview_requested_card
            from .legend_saved_ocr import SavedCatalogOCR
        except ImportError:
            from daily_catalog_checkpoint import preview_requested_card
            from legend_saved_ocr import SavedCatalogOCR
        try:
            reader = SavedCatalogOCR(ROOT / "MaaUma/assets/resource")
            result = preview_requested_card(args.request, args.catalog, args.preview_frame,
                                            ocr_saved_frame=reader.ocr_saved_frame)
        except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
            result = dict(status="needs_review", reason=str(exc), can_select=False, can_submit=False)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["status"] == "observed" else 2
    # 所有设备依赖仅在实机入口导入；离线测试可导入本模块。
    try:
        from . import nav_lib
        from .daily_race_vision import identify
        from .webui.run_via_api import call
    except ImportError:
        import nav_lib
        from daily_race_vision import identify
        from webui.run_via_api import call
    try:
        try:
            from .device_lease import DeviceLease, DeviceBusy
        except ImportError:
            from device_lease import DeviceLease, DeviceBusy
        with DeviceLease():
            report = capture_probe(
                state_reader=lambda: call("/api/state"), capture=nav_lib.shot,
                identify=identify, read_roi=nav_lib.ocr_saved_frame,
                directory=ROOT / "_research" / "feature-evidence")
        print(json.dumps(report, ensure_ascii=False))
        return 0 if report["status"] in ("observed", "page_only") else 2
    except (NeedsReview, DeviceBusy) as exc:
        print(json.dumps({"status": "needs_review", "can_submit": False,
                          "reason": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
