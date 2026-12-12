"""Collect or replay the reviewed daily difficulty route in a fresh directory.

赛事由 --race 决定（moonlight 默认 / jupiter）。难度档位文字与页内卡位整套仍是月光
已核帧上的同一套；木星只换赛事入口框，实帧未取证。
"""
import argparse
from contextlib import chdir
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import sys
from time import monotonic

from bounded_catalog_session import sha
from connection_recovery import REVIEW_RC, return_button
from daily_catalog_checkpoint import (
    BOTTOM_LABELS, REFERENCE, REFERENCE_SHA, REGIONS, TOP_LABELS, TOP_REFERENCE,
    TOP_SHA, TOP_REGIONS, _layout_identity,
)
from daily_catalog_current_frame import current_frame_identity
from daily_difficulty_catalog import (
    DifficultyCatalogError, SCHEMA, catalog_digest, normalize_difficulty, publication_expiry,
)
from daily_normal_scope import (
    PACKAGE, RACE, RACE_NAMES, RACES, ROOT, checked_catalog, current_day, local_path,
)
from daily_race_content import _inside, read_hub_tickets
from daily_race_control_ocr import SETTLEMENT_CONTROLS
from daily_race_entry_ocr import (
    EVENT_HEADING, JUPITER_LABEL, MOON_LABEL, _modal_guard, read_daily_hub_entry,
    read_moonlight_entry,
)
from daily_race_plan import NeedsReview, game_day
from daily_race_probe import CONTENT_REGIONS, HUB_DAILY_SCALES, read_daily_hub_tickets
from daily_race_vision import identify
from nav_lib import gem_screen
import nav_lib as N
import ocr_server
from story_catalog_ocr import line_text, normalized
from task_loading_monitor import GameConnectionPending

ARCHIVE = ROOT / "_debug/catalog-navigation/moon-catalog-20261207-03"
HISTORICAL_DEVICE = REFERENCE.with_name("device-source.json")
ARCHIVE_HASHES = {
    "catalog.json": "13de987eddcc5eda38ad10d5af5bad36a91742fe98cf934cf7ad16485b04c41d",
    "summary.json": "9192f3067c0af84e4a5749b6080df9bbe4bb5ee4b76cc79e614a0317759ba20b",
    "pixel-review.json": "fa7eff51bc28f6dbd2f897681fc11f251d39d3024a0e3904c7629714bce07f6d",
    "live/events.jsonl": "e77a38bca1196289944cb75c1bc3521e8fba587cb2bbba8bb90413bd8231f42a",
}
HISTORICAL_DEVICE_SHA = "08f7e07215ab47387611c2bc6c3ca5d026126de1940adc1f3b8a4bb50d503f59"
FRAMES = ("01-current-events", "04-moonlight-top", "05-scroll-1", "05-scroll-2")
STAGES = ("daily_events", "difficulties", "scroll-1", "scroll-2")
FULL = (0, 0, 720, 1280)
LIST = (0, 615, 720, 413)
SWIPE = (650, 970, 650, 650, 600)
OLD_MODAL = ("繼續競賽", "继续竞赛", "競賽繼續", "日切", "日期已變更", "是否繼續")
ACTIONS = ("input_intent", "input_permit", "native_input_started",
           "native_input_receipt", "input_returned")
RETURN_POINT = (80, 1080)
RETURN_STEPS = (("catalog-return-1", RETURN_POINT), ("catalog-return-2", RETURN_POINT))
RETURN_FRAMES = (("06-bottom-before-return", "moonlight_bottom"),
                 ("07-returned-events", "daily_events"),
                 ("08-events-before-return", "daily_events"),
                 ("09-returned-hub", "daily_hub"))
RETURN_EVENT = "daily_catalog_return_frame"
HUB_ROI = CONTENT_REGIONS["daily_hub"][0]
# 赛事卡片原框与「点击哪个赛事」一一对应；两项赛事在同一张每日赛事目录里上下相邻。
RACE_ENTRY = {"moonlight": (MOON_LABEL, "月光賞"), "jupiter": (JUPITER_LABEL, "木星盃")}
RACE_ACTION = {"moonlight": "events-moonlight", "jupiter": "events-jupiter"}
# 真实历史父 Engine 日志对票券区 (250,810,100,70) 只录过一枚 3× 行；这些行就是「旧证据」。
# 单尺度只对 pin 住的 (帧摘要, 倍数) → 行内容摘要 成立；新采集的帧摘要一定不在表里，
# 所以新日志拿不到单尺度授权。pin 的来源与逐位复核见 receipts/verify-return-strict.json。
LEGACY_HUB_TICKET_ROWS = {
    ("7ca9eb2c454e520d32c1f5e61b2c7a0c25721176813ff869e434081268be86e8", 3):
        "5a8147c74af1ff670e5d75716870eaf70dba0f164182a50ac28412d8dce52974",
    ("ca6d3ab2f1f176aaecc5c8a91d428dbaa0eb92dc725320c5cdbf2794352954c7", 3):
        "375fee92e55bc79c0123533334f8d2e447996680c95c7b4ce73847fcefe6a6c3",
    ("df27b315d29a47cf5b9405253c1eded3bc7dbe3ca7e7cb20fe23d2f0b0e0b07c", 3):
        "4c32f29af3ca1fa6ba893500e2c07511f2258e45ea6280ae07fcbcca7e940716",
}


def write_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)


def read_events(raw):
    return [json.loads(line) for line in raw.splitlines()]


class EvidenceMissing(NeedsReview):
    """证据源没有这张帧、这个区域、这个倍数的记录：是「没录」，不是读错也不是矛盾。

    父 Engine 日志按（帧, 区域, 倍数）各记一行 OCR，只有真跑过那个倍数的帧才有那一行；
    设备侧识别总能给出结果，所以本异常只表示「历史日志缺该行」，供调用方如实报缺，
    不能用来把一个真实读数失败或跨尺度矛盾降级成「没录」。
    """


def one(rows, description):
    matches = list(rows)
    if not matches:
        raise EvidenceMissing(f"父 Engine 记录缺失：{description}")
    if len(matches) > 1:
        raise NeedsReview(f"父 Engine 记录不唯一：{description}")
    return matches[0]


def observation_time(value):
    at = datetime.fromisoformat(value)
    if at.utcoffset() is None:
        raise NeedsReview("截帧时间缺少时区")
    return at


def original_bytes(path, expected):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise NeedsReview(f"原证据摘要不符：{path.name}")
    return data


def photo(directory, nav, name, wait, *, strict_connection=False):
    wait()
    path = directory / (name + ".png")
    if path.exists() or nav.shot(path) is not True:
        raise NeedsReview("无法独占保存目录原帧")
    digest = sha(path)
    if strict_connection:
        check_connection(path, nav.ocr_saved_frame)
    blocks = nav.ocr_saved_frame(path, FULL, scale=1)
    if sha(path) != digest:
        raise NeedsReview("保存帧在识别期间变化")
    text = "".join(normalized(block["text"]) for block in blocks)
    if gem_screen(blocks) or any(word in text for word in OLD_MODAL):
        raise NeedsReview("宝石、旧局或日切提示，保留原帧")
    return path, {"name": name, "sha256": digest, "blocks": blocks}


def check_connection(path, read):
    if return_button(path, read) is not None:
        raise GameConnectionPending("已核实連線錯誤，保留目录原帧与输入意图")


def review_page(path, blocks, *, top, race=RACE):
    # 难度档位文字（EXTREME/VERY HARD/HARD/NORMAL/EASY）与卡位整套沿用月光已核帧：
    # 档位名是玩法级、不随赛事改写，但卡位是在月光帧上定的，木星实帧尚未取证。
    labels = TOP_LABELS if top else BOTTOM_LABELS
    reference, digest = (TOP_REFERENCE, TOP_SHA) if top else (REFERENCE, REFERENCE_SHA)
    regions = (*TOP_REGIONS, LIST) if top else (*REGIONS, LIST)
    page = "moonlight_top" if top else "moonlight_bottom"
    if top and identify(path)["sid"] != "daily_difficulties":
        raise NeedsReview(f"未核实{RACE_NAMES[race]}顶部页面")
    layout = _layout_identity(path, reference, digest, regions, page)
    if layout["page"] != page:
        raise NeedsReview("卡片可用外观、列表边界或滚条与审核原图不符")
    anchors = {}
    for label, roi in (("每日競賽", EVENT_HEADING), *labels, ("返回", (35, 1050, 90, 60))):
        x, y, w, h = roi
        inside = [b for b in blocks if b["text"].strip() and
                  x <= b["box"][0] < x+w and y <= b["box"][1] < y+h]
        if len(inside) != 1 or line_text(inside, roi) != normalized(label):
            raise NeedsReview(f"保存帧缺少同一原框文字：{label}")
        anchors[label] = inside[0]
    return {"layout": layout, "text_anchors": anchors,
            "labels": [label for label, _ in labels]}


def read_race_entry(path, read, race):
    """核实每日赛事目录的三处文字，返回所选赛事的唯一入口框。

    与 read_moonlight_entry 逐字同序同框（每日競賽/月光賞/木星盃），只是按 race 挑要返回的
    那张卡：月光赏沿用原框，木星盃用自己的已核卡位，绝不复用月光点。
    """
    if race not in RACE_ENTRY:
        raise NeedsReview(f"赛事未知：{race!r}，期望 {'/'.join(RACES)}")
    target_roi, target_label = RACE_ENTRY[race]
    _modal_guard(path, read)
    target = None
    for roi, label in ((EVENT_HEADING, "每日競賽"), RACE_ENTRY["moonlight"], RACE_ENTRY["jupiter"]):
        blocks = read(path, roi, scale=4)
        if line_text(blocks, roi) != normalized(label):
            raise NeedsReview("每日赛事目录标题或两项赛事文字未核实")
        if roi == target_roi:
            visible = [b for b in blocks if b.get("text", "").strip()]
            if len(visible) != 1:
                raise NeedsReview(f"{target_label}入口不是唯一明确文字框")
            target = visible[0]
    return target


def observe_route(directory, nav, wait, *, race=RACE, strict_connection=False):
    entry, first = photo(directory, nav, FRAMES[0], wait, strict_connection=strict_connection)
    if identify(entry)["sid"] != "daily_events":
        raise NeedsReview("采集须从已核实的每日竞赛赛事目录开始")
    chosen = read_race_entry(entry, nav.ocr_saved_frame, race)
    x, y, w, h = chosen["box"]
    first["race_entry"] = chosen
    steps = ((RACE_ACTION[race], (round(x+w/2), round(y+h/2))),
             ("scroll-1", SWIPE), ("scroll-2", SWIPE))
    records = [first]
    nav.bind_checkpoint(STAGES[0], entry)
    for index, (key, args) in enumerate(steps, 1):
        if nav.input(key, *args) is not True:
            raise NeedsReview("目录动作缺少成功返回")
        path, record = photo(directory, nav, FRAMES[index], wait,
                             strict_connection=strict_connection)
        record.update(review_page(path, record["blocks"], top=index == 1, race=race))
        records.append(record)
        nav.bind_checkpoint(STAGES[index], path)
    bottom = directory / (FRAMES[-2] + ".png")
    # 当次保存帧的动态摘要只在本轮两次帧之间比较：固定裁片注册表按 pinned
    # 摘要查表，不能拿本轮摘要去查；也不回退到未登记摘要的整帧比对。
    stability = current_frame_identity(path, bottom, records[-2]["sha256"],
                                        records[-1]["sha256"], (LIST,), "stable_bottom")
    if stability["page"] != "stable_bottom" or records[-2]["labels"] != records[-1]["labels"]:
        raise NeedsReview("两次滚动未核实同一完整列表底部")
    return records, steps, stability


def hub_ticket_blocks(path, read):
    """同一保存帧的票券区按每个已取证倍数各读一次；缺行只记为「这个源没录这个倍数」。

    实机路径（read 就是 nav_lib.ocr_saved_frame）走一次多倍数请求：帧只解码一次，
    不再为 1×/2×/3× 各开一次同一张 PNG。倍数仍逐个识别、逐个换算，表决语义不变；
    任一倍数失败照旧当场中断（与逐次请求时先失败即抛出同序）。
    回放路径的 read 是日志/归档查表，既没有服务也不解码，照旧逐倍数取。
    """
    if read is N.ocr_saved_frame:
        blocks, errors = ocr_server.ocr_file_scaled_multi(path, HUB_ROI, HUB_DAILY_SCALES)
        if errors:
            scale = min(errors)
            raise OSError(f"保存帧OCR失败：{path}，ROI={HUB_ROI}，scale={scale}，{errors[scale]}")
        return blocks, []
    blocks = {}
    absent = []
    for scale in HUB_DAILY_SCALES:
        try:
            blocks[scale] = read(path, HUB_ROI, scale=scale)
        except EvidenceMissing:
            absent.append(scale)
    return blocks, absent


def hub_ticket_reader(blocks):
    """把已读到的同帧裁片交回既有判据：不换区域、不补倍数。"""
    def read(frame, roi, *, scale):
        if tuple(roi) != HUB_ROI:
            raise NeedsReview("多尺度判决请求了未经读取的原框")
        if scale not in blocks:
            raise EvidenceMissing(f"票券区没有 {scale}× 识别记录")
        return blocks[scale]
    return read


def ticket_row_digest(blocks):
    """票券区 OCR 行的规范摘要：只认内容本身，不受键序与空白影响。"""
    return hashlib.sha256(json.dumps(blocks, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


class LegacyTicketEvidence:
    """只读历史兼容凭证：证明「这一枚票券行就是 pinned 的旧证据」。

    可信边界：只覆盖 `LEGACY_HUB_TICKET_ROWS` 的 (帧摘要, 倍数) → 行摘要；它证明该行
    内容与旧日志逐位相同，不证明日志其余行、采集时间或目录归属，也不提供任何写能力。
    新采集的帧摘要不在表里，因此拿不到凭证；凭证只能由下面的显式入口创建，判据不自行
    推断「看起来像旧记录」。
    """

    def __init__(self, frame):
        self.frame = frame

    def grants(self, path, scale, blocks):
        """只对同一帧、同一倍数、逐位相同的旧行成立。"""
        return (sha(path) == self.frame
                and LEGACY_HUB_TICKET_ROWS.get((self.frame, scale)) == ticket_row_digest(blocks))


def legacy_ticket_evidence(path):
    """显式只读历史兼容入口：只给 pinned 旧帧开凭证，其它帧一律 None（新采集拿不到）。"""
    frame = sha(path)
    if not any(pinned == frame for pinned, _ in LEGACY_HUB_TICKET_ROWS):
        return None
    return LegacyTicketEvidence(frame)


def hub_daily_tickets(path, read, *, legacy=None):
    """每日挑战左卡票数：1×/2×/3× 全取后交既有 read_daily_hub_tickets 表决。

    真实原帧本身够读：12-09 返回帧、`hub-recheck-20261207-04`、`d2-normal-20261207-183234`
    的大厅帧在 1×/2×/3× 上都读得出同一个 N/M。缺的是**历史父 Engine 日志**——它对票券区
    (250,810,100,70) 只记了 3× 那一行；同帧全屏 1× 是另一个区域，不能顶替。

    所以单尺度只在 `legacy` 凭证（显式只读历史兼容入口）证明「这一枚就是 pinned 旧行」
    时成立；新采集与采集后核验缺任何一枚都拒绝——不按两枚多数取、不补造、不降级。
    其余任何失败（读数含混、跨尺度矛盾、上限变化）照原样抛出。
    """
    blocks, absent = hub_ticket_blocks(path, read)
    if len(blocks) == len(HUB_DAILY_SCALES):
        return read_daily_hub_tickets(path, hub_ticket_reader(blocks))
    if not blocks:
        raise NeedsReview(f"返回帧票券区没有任何识别记录（缺 {absent}），禁止猜测")
    if len(blocks) == 1 and legacy is not None:
        (scale, row), = blocks.items()
        if not legacy.grants(path, scale, row):
            raise NeedsReview(f"票券区 {scale}× 单尺度记录与 pinned 旧证据不符，禁止采信")
        return read_hub_tickets(row, "daily")
    raise NeedsReview(
        f"返回帧票券区缺少 1×/2×/3× 完整识别记录（现有 {sorted(blocks)}，缺 {absent}）："
        "新采集与采集后核验必须三尺度全取，单尺度仅限已核验旧证据回放")


def interpret_return_frame(path, page, blocks, read, *, race=RACE, legacy=None):
    if page == "moonlight_bottom":
        _modal_guard(path, read)
        review_page(path, blocks, top=False, race=race)
    else:
        if identify(path)["sid"] != page:
            raise NeedsReview(f"返回检查点未核实：{page}")
        if page == "daily_hub":
            read_daily_hub_entry(path, ocr_saved_frame=read)
            return {"daily_tickets": hub_daily_tickets(path, read, legacy=legacy),
                    "daily_capacity": 3}
        read_moonlight_entry(path, ocr_saved_frame=read)

    # The two archived clicks use the same point and separate on-screen controls.
    control = "difficulty_back" if page == "moonlight_bottom" else "events_back"
    _, roi, label = SETTLEMENT_CONTROLS[control]
    x, y, w, h = roi
    candidates = [b for b in blocks if b["text"].strip()
                  and _inside(b, (x, y, x+w, y+h))]
    if len(candidates) != 1 or line_text(candidates, roi) != label:
        raise NeedsReview("返回文字原框不唯一或不符")
    bx, by, bw, bh = candidates[0]["box"]
    if not (bx <= RETURN_POINT[0] < bx+bw and by <= RETURN_POINT[1] < by+bh):
        raise NeedsReview("已审核返回点偏离当前原框")
    return {"control": control, "block": candidates[0]}


def finish_to_hub(directory, nav, bottom, bottom_sha, source, *, race=RACE):
    engine = nav.engine

    def observe(index, wait):
        name, page = RETURN_FRAMES[index]
        path, frame = photo(directory, nav, name, wait, strict_connection=True)
        # 新采集不给单尺度凭证：票券区必须 1×/2×/3× 全取；设备识别读不全即停手。
        evidence = interpret_return_frame(path, page, frame["blocks"], nav.ocr_saved_frame,
                                         race=race)
        if sha(path) != frame["sha256"]:
            raise NeedsReview("返回检查点原帧变化")
        nav.event(RETURN_EVENT, path=str(path), sha256=frame["sha256"],
                  page=page, evidence=evidence)
        return path, frame["sha256"], evidence

    def click_once(index, origin, digest):
        key, point = RETURN_STEPS[index]
        action = {"key": key, "kind": "click", "args": list(point)}
        if (key in nav.issued or hasattr(nav, "final_dispatch_check")
                or engine.stop_flag.is_set() or sha(origin) != digest):
            raise NeedsReview("目录返回已尝试、许可失效或检查点变化")
        # CatalogSession uses this legacy token for both approved keys. The
        # distinct origins and their fresh page identities are enforced here.
        nav.bind_checkpoint("catalog-bottom", origin)

        def check_origin():
            state = engine.loading_snapshot()
            if (engine.stop_flag.is_set() or state["error"] is not None
                    or state["observation"] != "clear" or state["game_ready"] is not True
                    or nav.source_frame != origin or nav.source_sha != digest
                    or not 0 <= monotonic() - nav.source_at <= 30 or sha(origin) != digest):
                raise NeedsReview("目录返回前原检查点过期或加载许可失效")

        def final_check(expected, before_input):
            if expected != action or key not in nav.issued or before_input is not None:
                raise NeedsReview("目录返回最终许可与原输入意图不符")
            nav.guard()
            check_origin()
            foreground = nav.foreground_state_for_home(nav.home, address=nav.address)
            if foreground["kind"] != "game" or foreground["component"] != source["component"]:
                raise NeedsReview("目录返回派发前同一实例的游戏前台已变化")
            fresh, fresh_sha, _ = observe(index * 2, lambda: None)
            nav.guard()
            check_origin()
            if sha(fresh) != fresh_sha:
                raise NeedsReview("目录返回派发前新帧已变化")
            return True

        # A distinct key is validated and consumed by the existing parent Engine
        # and native one-shot guard. No return can be rearmed after its attempt.
        nav._dispatch_consumed = False
        nav.final_dispatch_check = final_check
        try:
            if nav.input(key, *point) is not True:
                raise NeedsReview("目录返回缺少成功回执")
        finally:
            del nav.final_dispatch_check

    click_once(0, bottom, bottom_sha)
    events, events_sha, _ = observe(1, engine._wait_loading_ready)
    click_once(1, events, events_sha)
    _, _, evidence = observe(3, engine._wait_loading_ready)
    if evidence["daily_tickets"] != 3:
        raise NeedsReview(f"每日挑战返回后实读 {evidence['daily_tickets']}/3，未达到 NORMAL 起点")


def review_parent(directory, records, steps, day, source, *, replay, race=RACE, hub_return=None):
    log = (directory / "events.jsonl").read_bytes()
    rows = read_events(log)
    if not rows or rows[-1]["event"] != "lease_released" or len({r["pid"] for r in rows}) != 1:
        raise NeedsReview("父 Engine 未完成独占观察与释放")
    controller = one((r for r in rows if r["event"] == "controller_created"), "控制器")
    lease = one((r for r in rows if r["event"] == "lease_acquired"), "租约")
    task = one((r for r in rows if r["event"] == "task_started"), "目录任务")
    foregrounds = [r for r in rows if r["event"] == "foreground"]
    if (not rows.index(lease) < rows.index(controller) < rows.index(task)
            or controller["address"] != source["address"] or not foregrounds
            or any(r["address"] != source["address"] or r["kind"] != "game"
                   or r["component"].split("/", 1)[0] != source["package"] for r in foregrounds)):
        raise NeedsReview("原控制器、实例地址或前台包不符")
    journal = []
    for record, stage in zip(records, STAGES, strict=True):
        name, digest = record["name"] + ".png", record["sha256"]
        path = directory / name
        if sha(path) != digest:
            raise NeedsReview("目录原帧摘要不符")
        frame = one((r for r in rows if r["event"] == "frame"
                     and PureWindowsPath(r["path"]).name == name), name)
        ocr = one((r for r in rows if r["event"] == "ocr" and r["path"] == frame["path"]
                   and tuple(r["roi"]) == FULL and r["scale"] == 1), name + " OCR")
        checkpoint = one((r for r in rows if r["event"] == "checkpoint"
                          and r["stage"] == stage), stage)
        if (frame["sha256"] != digest or ocr["sha256"] != digest
                or ocr["blocks"] != record["blocks"] or checkpoint["frame"] != frame["path"]
                or checkpoint["sha256"] != digest):
            raise NeedsReview("原帧、同帧 OCR 或检查点摘要不符")
        if not replay and Path(frame["path"]) != path:
            raise NeedsReview("父 Engine 原帧路径不在本次观察目录")
        record["captured_at"] = frame["captured_at"]
        journal.append([rows.index(r) for r in (frame, ocr, checkpoint)])
        if stage == "daily_events":
            entry = read_race_entry(
                path, lambda _, roi, *, scale: one(
                    (r for r in rows[journal[-1][1]+1:journal[-1][2]] if r["event"] == "ocr"
                     and r["path"] == frame["path"] and r["sha256"] == digest
                     and tuple(r["roi"]) == roi and r["scale"] == scale),
                    "赛事入口同帧 OCR")["blocks"], race)
            if entry != record["race_entry"]:
                raise NeedsReview(f"父 Engine {RACE_NAMES[race]}入口原框不符")
    events = tuple(name for name in ACTIONS if not (replay and name == "native_input_receipt"))
    actions = [(i, r) for i, r in enumerate(rows) if "action" in r]
    planned = (*steps, *RETURN_STEPS) if hub_return is not None else steps
    if [r["event"] for _, r in actions] != list(events) * len(planned):
        raise NeedsReview("原目录动作、许可与回执数量不符")
    return_actions = []
    for index, (key, args) in enumerate(planned):
        group = actions[index*len(events):(index+1)*len(events)]
        expected = {"key": key, "kind": "swipe" if key.startswith("scroll") else "click",
                    "args": list(args)}
        if any(r["action"] != expected or
               (r["event"] == "native_input_receipt" and r.get("succeeded") is not True)
               for _, r in group):
            raise NeedsReview("存在计划外动作或未知回执")
        if index < len(steps):
            journal[index].extend(i for i, _ in group)
        else:
            return_actions.append([i for i, _ in group])
    indexes = [i for group in journal for i in group]
    times = [observation_time(r["captured_at"]) for r in records]
    if hub_return is not None:
        return_indexes, returned = review_hub_return(directory, rows, return_actions, journal,
                                                     race=race)
        indexes.extend(return_indexes)
        times.extend(observation_time(r["captured_at"]) for r in returned)
        hub_return.update(status="daily_hub_3_of_3_verified", **returned[-1]["evidence"],
                          frames=returned)
    close = [rows.index(one((r for r in rows if r["event"] == event), event))
             for event in ("monitor_closed", "device_closed", "lease_released")]
    started = rows.index(task)
    if not replay:
        checks = [(i, r["source"]) for i, r in enumerate(rows)
                  if r["event"] == "daily_catalog_source_verified"]
        if (len(checks) != 2 or any(snapshot != source for _, snapshot in checks)
                or not started < checks[0][0] < indexes[0] <= indexes[-1] < checks[1][0] < close[0]):
            raise NeedsReview("缺少采集前后同一实例和前台游戏包核验")
    if (not started < indexes[0] or indexes + close != sorted(set(indexes + close))
            or times != sorted(set(times)) or any(game_day(t) != day for t in times)):
        raise NeedsReview("原帧、动作或释放顺序不符，或取证跨游戏日")
    return hashlib.sha256(log).hexdigest()


def review_hub_return(directory, rows, actions, journal, *, race=RACE):
    proofs = [r for r in rows if r["event"] == RETURN_EVENT]
    bindings = [r for r in rows if r["event"] == "checkpoint" and r["stage"] == "catalog-bottom"]
    if len(proofs) != len(RETURN_FRAMES) or len(bindings) != len(RETURN_STEPS):
        raise NeedsReview("两次返回缺少独立原帧或绑定")
    indexes, returned = [], []
    for (name, page), proof in zip(RETURN_FRAMES, proofs, strict=True):
        path = directory / (name + ".png")
        frame = one((r for r in rows if r["event"] == "frame" and r["path"] == str(path)), name)
        digest = sha(path)
        if (proof["path"], proof["sha256"], proof["page"], frame["sha256"]) != (
                str(path), digest, page, digest):
            raise NeedsReview("返回检查点原帧、页面或摘要不符")
        frame_index, proof_index = rows.index(frame), rows.index(proof)

        def read(_, roi, *, scale):
            return one((r for r in rows[frame_index+1:proof_index] if r["event"] == "ocr"
                        and r["path"] == str(path) and r["sha256"] == digest
                        and tuple(r["roi"]) == roi and r["scale"] == scale),
                       name + " 同帧 OCR")["blocks"]

        evidence = interpret_return_frame(path, page, read(path, FULL, scale=1), read,
                                         race=race, legacy=legacy_ticket_evidence(path))
        if evidence != proof["evidence"]:
            raise NeedsReview("返回检查点与同帧 OCR 不符")
        indexes.append((frame_index, proof_index))
        returned.append(dict(name=name, page=page, sha256=digest,
                             captured_at=frame["captured_at"], evidence=evidence))

    last_checkpoint = rows[journal[-1][-1]]
    origins = ((last_checkpoint["frame"], last_checkpoint["sha256"]),
               (proofs[1]["path"], proofs[1]["sha256"]))
    if ([(r["frame"], r["sha256"]) for r in bindings] != list(origins)
            or returned[-1]["evidence"]["daily_tickets"] != 3):
        raise NeedsReview("两次返回来源或每日免费票 3/3 未核实")
    # Within each action, fresh evidence follows permit and precedes the native click.
    ordered = []
    for binding, action, (fresh_frame, successor) in zip(
            bindings, actions, (indexes[:2], indexes[2:]), strict=True):
        ordered.extend((rows.index(binding), *action[:2], *fresh_frame, *action[2:], *successor))
    return ordered, returned


class ArchiveNavigation:
    """Only serve byte-verified original images and OCR from the archived parent log."""

    def __init__(self, archive, summary, events):
        self.directory = archive / "live"
        self.frames = {row["name"]: row for row in summary["frames"]}
        self.events = events

    def shot(self, path):
        with path.open("xb") as stream:
            stream.write(original_bytes(self.directory / path.name, self.frames[path.stem]["sha256"]))
        return True

    def ocr_saved_frame(self, path, roi, *, scale):
        digest = sha(path)
        row = one((r for r in self.events if r["event"] == "ocr"
                   and PureWindowsPath(r["path"]).name == path.name and r["sha256"] == digest
                   and tuple(r["roi"]) == roi and r["scale"] == scale), path.name + " OCR")
        return row["blocks"]

    def bind_checkpoint(self, stage, path):
        # review_parent matches each checkpoint and action in the archived journal.
        pass

    def input(self, key, *args):
        return True


def replay_archive(directory, archive, race=RACE):
    original = directory.parent / "archive"
    original.mkdir()
    copies = {}
    for name, digest in ARCHIVE_HASHES.items():
        path = directory / "events.jsonl" if name == "live/events.jsonl" else original / name
        path.write_bytes(original_bytes(archive / name, digest))
        copies[name] = path
    device_file = original / "device-source.json"
    device_file.write_bytes(original_bytes(HISTORICAL_DEVICE, HISTORICAL_DEVICE_SHA))
    archived = json.loads(copies["catalog.json"].read_bytes())
    summary = json.loads(copies["summary.json"].read_bytes())
    source = json.loads(device_file.read_bytes())
    if (tuple(row["name"] for row in summary["frames"]) != FRAMES
            or archived["observed_at"] != summary["frames"][-1]["at"]
            or [(PureWindowsPath(r["frame"]).name, r["sha256"]) for r in archived["evidence"]] !=
            [(r["name"] + ".png", r["sha256"]) for r in summary["frames"][1:]]
            or (archived["source"]["instance"], archived["source"]["package"]) !=
            (source["instance"], source["package"])):
        raise NeedsReview("历史取证摘要、目录与设备来源不相符")
    nav = ArchiveNavigation(archive, summary, read_events(copies["live/events.jsonl"].read_bytes()))
    observed = observe_route(directory, nav, lambda: None, race=race)
    provenance = {path: ARCHIVE_HASHES[name] for name, path in copies.items()}
    provenance[device_file] = HISTORICAL_DEVICE_SHA
    return observed, summary["day"], source, provenance, archived["observed_at"]


def collect_today(directory, *, day, address, config_path, race=RACE, return_to_daily_hub=False):
    import device
    from device_config import validate_adb_address
    from daily_batch_plan import DailyBatchJournal, STATE_FILENAME

    address = validate_adb_address(address)
    config = device.load_runtime_config(config_path=config_path)
    if config.instance_index != 1 or config.adb_address not in (None, address):
        raise NeedsReview("设备配置须绑定实例 1 和本次观察地址")
    config = replace(config, adb_address=address)
    device_file = directory.parent / "device.json"
    write_json(device_file, {"schema_version": 1, **{k: str(v) if isinstance(v, Path) else v
                                                     for k, v in asdict(config).items()}})
    config_sha = sha(device_file)
    web = ROOT / "tools/webui"

    def guard():
        if current_day() != day or sha(device_file) != config_sha:
            raise NeedsReview("当前游戏日或隔离设备配置变化")
        saved = json.loads((web / "scheduler.json").read_bytes())
        task = one((t for t in saved["tasks"] if t["id"] == "daily_race"), "生产每日任务")
        if (saved["scheduler_enabled"] is not False or task["enabled"] is not False
                or task["inflight"] is not False):
            raise NeedsReview("生产调度及每日任务须暂停，且每日任务无未决派发")
        run = DailyBatchJournal(web / "state" / STATE_FILENAME).load()
        if run is not None and run.phase not in ("completed", "cancelled"):
            raise NeedsReview("生产每日原批次尚未结清")

    def task(nav):
        def verify_source():
            nav.engine._wait_loading_ready()
            if (device.load_runtime_config() != config or nav.address != address
                    or device.resolve_mumu_address(config=config) != address):
                raise NeedsReview("父 Engine 控制器与实例 1 的实际地址不符")
            foreground = nav.foreground_state_for_home(nav.home, address=address)
            component = foreground.get("component") or ""
            package, sep, activity = component.partition("/")
            if foreground["kind"] != "game" or package != PACKAGE or not (sep and activity):
                raise NeedsReview("实例 1 的前台游戏包未核实")
            source = {"instance": config.instance_index, "package": package, "address": address,
                      "component": component}
            nav.event("daily_catalog_source_verified", source=source)
            return source

        source = verify_source()
        observed = observe_route(directory, nav, nav.engine._wait_loading_ready, race=race,
                                 strict_connection=return_to_daily_hub)
        if return_to_daily_hub:
            bottom = observed[0][-1]
            finish_to_hub(directory, nav, directory / (bottom["name"] + ".png"),
                          bottom["sha256"], source, race=race)
        if verify_source() != source:
            raise NeedsReview("采集前后设备来源不一致")
        return observed, source

    guard()
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from webui import server

    previous = os.environ.get("MAA_DEVICE_CONFIG")
    os.environ["MAA_DEVICE_CONFIG"] = str(device_file)
    try:
        with chdir(directory):
            observed, source = server.ENGINE.run_catalog_task(directory, task, guard)
        guard()
    finally:
        if previous is None:
            os.environ.pop("MAA_DEVICE_CONFIG", None)
        else:
            os.environ["MAA_DEVICE_CONFIG"] = previous
    return observed, day, source, {device_file: config_sha}, None


def assemble(directory, collection, *, replay, race=RACE, return_to_daily_hub=False):
    (records, steps, stability), day, source, provenance, observed_at = collection
    if type(source["instance"]) is not int or (source["instance"], source["package"]) != (1, PACKAGE):
        raise NeedsReview(f"需要实例 1 的{RACE_NAMES[race]}原始来源")
    log = directory / "live/events.jsonl"
    hub_return = {} if return_to_daily_hub else None
    log_sha = review_parent(directory / "live", records, steps, day, source, replay=replay,
                            race=race, hub_return=hub_return)
    if replay and log_sha != provenance[log]:
        raise NeedsReview("历史父 Engine 日志摘要变化")
    captured_at = records[-1]["captured_at"]
    if replay and not (observation_time(captured_at) <= observation_time(observed_at)
                       and game_day(observation_time(observed_at)) == day):
        raise NeedsReview("历史目录观察时间与实际末帧不符")
    observed_at = observed_at if replay else captured_at
    expires_at = publication_expiry(observed_at)
    options = [{"id": normalize_difficulty(label), "label": label, "available": True}
               for record in records[1:3] for label in record["labels"]]
    review = directory / "review.json"
    report = {"mode": "replay" if replay else "capture", "day": day,
              "observed_at": observed_at, "expires_at": expires_at,
              "device": source, "frames": records, "bottom_stability": stability,
              "options": options, "complete": True}
    if hub_return is not None:
        report["hub_return"] = hub_return
    write_json(review, report)
    path = directory / ("replay-catalog.json" if replay else "catalog.json")
    stage = directory / "catalog.pending.json"
    provenance = {**provenance, log: log_sha, review: sha(review)}
    if hub_return is not None:
        provenance.update({directory / "live" / (r["name"] + ".png"): r["sha256"]
                           for r in hub_return["frames"]})
    payload = {"schema": SCHEMA, "race": race, "complete": True, "observed_at": observed_at,
               "expires_at": expires_at, "options": options,
               "evidence": [{"frame": f"live/{r['name']}.png", "sha256": r["sha256"]}
                            for r in records],
               "source": {"instance": source["instance"], "package": source["package"],
                          "current_device_verified": True, "historical_account_verified": False,
                          "expiry_policy": "next_game_day_boundary_cache_only",
                          "records": [{"path": p.relative_to(directory).as_posix(), "sha256": digest}
                                      for p, digest in provenance.items()]}}
    write_json(stage, payload)
    now = observation_time(observed_at) if replay else datetime.now(timezone.utc)
    catalog = checked_catalog(stage, day, race=race, now=now)
    if replay:
        try:
            checked_catalog(stage, day, race=race, now=observation_time(expires_at))
        except DifficultyCatalogError as exc:
            if "已过期" not in str(exc):
                raise
        else:
            raise NeedsReview("历史重放未在原到期时间拒绝")
    elif current_day() != day:
        raise NeedsReview("目录审核结束时已跨游戏日")
    stage.rename(path)
    result = {"status": "replayed" if replay else "observed", "race": race, "catalog": str(path),
            "catalog_sha256": catalog_digest(catalog), "day": day, "observed_at": observed_at,
            "expires_at": expires_at, "normal_available": True, "option_count": len(options)}
    if hub_return is not None:
        result["hub_return"] = {key: value for key, value in hub_return.items() if key != "frames"}
    return result


def new_directory(path, archive):
    path = local_path(path.absolute())
    source = archive.resolve()
    if ((path.is_relative_to(ROOT) and not path.is_relative_to(ROOT / "_debug"))
            or path.is_relative_to(source) or path.is_relative_to(ARCHIVE)
            or path.is_relative_to(REFERENCE.parent)
            or (os.name == "nt" and (str(path).startswith("\\\\") or ":" in str(path)[2:]))):
        raise NeedsReview("输出须在隔离目录，不得写生产或原始证据")
    # Windows 上 0o700 建出的目录连创建它的受限工作进程都读不回（实测 WinError 5），
    # 那里省略 mode 沿用父目录的默认 Windows 继承 ACL；POSIX 仍排他建 0700。
    # 只作用于本次新建，既有目录的权限一律不重写。
    if os.name == "nt":
        path.mkdir(exist_ok=False)
    else:
        path.mkdir(mode=0o700, exist_ok=False)
    (path / "live").mkdir()
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    replay = modes.add_parser("replay", help="离线回放真实历史原图和原始父 Engine 记录")
    replay.add_argument("--archive", type=Path, default=ARCHIVE)
    capture = modes.add_parser("capture", help="在专用父 Engine 与标准租约下采集当日原帧")
    capture.add_argument("--game-day", required=True)
    capture.add_argument("--address", required=True)
    capture.add_argument("--device-config", type=Path, required=True)
    capture.add_argument("--return-to-daily-hub", action="store_true",
                         help="在原租约内双返回并核实每日免费票 3/3")
    for mode in (replay, capture):
        mode.add_argument("--output", type=Path, required=True, help="必须尚不存在，父目录须存在")
        mode.add_argument("--race", choices=RACES, default=RACE,
                          help="赛事；默认 moonlight 保既有调用不变")
    args = parser.parse_args(argv)
    try:
        archive = getattr(args, "archive", ARCHIVE)
        if args.mode == "capture" and args.game_day != current_day():
            raise NeedsReview("显式游戏日与当前游戏日不符")
        if args.mode == "replay" and args.race != RACE:
            raise NeedsReview(f"回放归档只有{RACE_NAMES[RACE]}原图，"
                              f"{RACE_NAMES[args.race]}只能用 capture")
        directory = new_directory(args.output, archive)
        if args.mode == "replay":
            result = assemble(directory, replay_archive(directory / "live", archive, args.race),
                              replay=True, race=args.race)
        else:
            collection = collect_today(directory / "live", day=args.game_day, address=args.address,
                                       config_path=args.device_config.absolute(), race=args.race,
                                       return_to_daily_hub=args.return_to_daily_hub)
            result = assemble(directory, collection, replay=False, race=args.race,
                              return_to_daily_hub=args.return_to_daily_hub)
    except GameConnectionPending as exc:
        print(json.dumps({"status": "connection_pending", "error": str(exc)}, ensure_ascii=False),
              file=sys.stderr)
        return REVIEW_RC
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError) as exc:
        print(json.dumps({"status": "needs_review", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
