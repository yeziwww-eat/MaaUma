"""全国巡演实帧回调，只走一步大厅入口、不重试、不猜测原批次身份。

真实识别到唯一「連線錯誤」后交既有恢复核销主页，再从主页回到原大厅继续原场次；
大厅以外的导航（准备选场）仍由原准备链负责。导航仅此一条固定入口。

nav提供shot/ocr_saved_frame/tap_box和read_tour_binding(frame,expected,ordinal,stage)
->TourLiveBinding。后者核实OCR尚不能提供的稳定身份与无消费条件；hub_frame、
roster_frame是有连续动作记录的导航来源，原采集时间须由读取器保留；observed_at
是当前场景截图的实际起始时间。历史来源不得改时伪装成新帧。缺失即拒单。
"""
from dataclasses import dataclass, replace
from copy import deepcopy
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import uuid
try:
    from .tour_catalog_ocr import SLOT_ROWS, normalized, read_hub_slot, require_heading
    from .tour_setup_ocr import read_roster, read_confirmation_listing
    from .tour_driver import TourAdapters
    from .tour_venue_submit import TourVenueEvidence
    from .tour_venue_start import TourVenueProgress
    from .tour_submit import TourSubmitError
    from .nationwide_tour import TourObservation, Character, Venue, select_characters
    from .tour_choice_plan import choice_batch, validate_choice_observation
    from .connection_recovery import UnresolvedConnection, child_checkpoint, return_button
    from .daily_home_start import verify_home_start
    from .tour_due_controls import read_navigation_control
    from .device_config import DeviceConfigError
except ImportError:
    from tour_catalog_ocr import SLOT_ROWS, normalized, read_hub_slot, require_heading
    from tour_setup_ocr import read_roster, read_confirmation_listing
    from tour_driver import TourAdapters
    from tour_venue_submit import TourVenueEvidence
    from tour_venue_start import TourVenueProgress
    from tour_submit import TourSubmitError
    from nationwide_tour import TourObservation, Character, Venue, select_characters
    from tour_choice_plan import choice_batch, validate_choice_observation
    from connection_recovery import UnresolvedConnection, child_checkpoint, return_button
    from daily_home_start import verify_home_start
    from tour_due_controls import read_navigation_control
    from device_config import DeviceConfigError

HEADER = (5, 5, 220, 50)
BODY = (0, 400, 720, 650)
FULL = (0, 0, 720, 1280)

@dataclass(frozen=True)
class TourLiveBinding:
    job_id: str
    venue_id: str
    character_ids: tuple[str, ...]
    slot: int
    observed_at: datetime
    no_spend_confirmed: bool = False
    observation: TourObservation | None = None
    hub_frame: str | None = None
    roster_frame: str | None = None
    completed_verified: bool = False
    actual_end_at: datetime | None = None
    ordinal: int | None = None
    status: str | None = None
    target_box: dict | None = None
    confirmed: bool = False
    single_action_confirmed: bool = False
    hub_observation: dict | None = None

@dataclass(frozen=True)
class TourLiveSlot:
    slot: int
    status: str
    actual_end_at: datetime | None = None
    confirmed: bool = False
    blocked: bool = False

def _utc(value):
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        raise TourSubmitError("现场时间必须带明确时区")
    return value.astimezone(timezone.utc)

FORBIDDEN = ("縮短時間", "缩短时间", "寶石", "宝石", "鑽石", "钻石",
             "加速", "有償", "有偿", "ジュエル", "jewel", "gem", "消耗", "消費", "刷新")


def _danger(text):
    return any(word in normalized(text).lower() for word in FORBIDDEN)


def _checked(blocks, *, minimum_score=.9):
    if type(blocks) not in (list, tuple):
        raise TourSubmitError("OCR列表未核实")
    result = []
    for b in blocks:
        if type(b) is not dict or type(b.get("text")) is not str:
            raise TourSubmitError("OCR文字结构未核实")
        if not b["text"].strip():
            continue
        box, score = b.get("box"), b.get("score")
        if (type(score) not in (int, float) or not minimum_score <= score <= 1
                or type(box) not in (list, tuple) or len(box) != 4
                or any(type(n) not in (int, float) or not 0 <= n <= 1280 for n in box)
                or box[2] <= 0 or box[3] <= 0
                or box[0] + box[2] > 720 or box[1] + box[3] > 1280):
            raise TourSubmitError("OCR置信度或坐标未核实")
        result.append(b)
    return result


def _fixed_hub_shorten_control(block):
    x, y, w, h = block["box"]
    return (normalized(block["text"]) in ("一起縮短時間", "縮短時間")
            and 350 <= x and x + w <= 530 and 1040 <= y and y + h <= 1130)


def parse_tour_countdown(text, *, observed_at):
    """严格解析完整還有H:MM:SS，零倒计时绝不是领取证明。"""
    observed_at = _utc(observed_at)
    if type(text) is not str or _danger(text):
        raise TourSubmitError("倒计时文字未知或含消费提示")
    match = re.fullmatch(r"還有([0-9]{1,6}):([0-5][0-9]):([0-5][0-9])", normalized(text))
    if match is None:
        raise TourSubmitError("倒计时未严格核实")
    try:
        return observed_at + timedelta(hours=int(match[1]), minutes=int(match[2]), seconds=int(match[3]))
    except OverflowError as exc:
        raise TourSubmitError("倒计时超出日期范围") from exc


def _live_slot(index, blocks, observed_at, blocked):
    status = read_hub_slot(index, blocks).label
    timers = [b for b in blocks if "還有" in normalized(b["text"])
              or re.search(r"[0-9]:[0-9]", normalized(b["text"]))]
    if len(timers) > 1 or (timers and status == "empty"):
        raise TourSubmitError("槽位状态矛盾或倒计时重复")
    if timers:
        end = parse_tour_countdown(timers[0]["text"], observed_at=observed_at)
        if status == "unknown":
            _checked(timers)
            if end <= observed_at:
                raise TourSubmitError("零倒计时不能证明运行或已领取")
            return TourLiveSlot(index, "running", end, not blocked, blocked)
        if end != observed_at:
            raise TourSubmitError("槽位完成文字与非零倒计时矛盾")
    return TourLiveSlot(index, status, None, status != "unknown" and not blocked, blocked)


def read_live_slots(header, body, observed_at, *, partial=False):
    """动作读取遇到矛盾即失败；只读目录可将该行保留为未知。"""
    observed_at = _utc(observed_at)
    try:
        header, body = _checked(header), _checked(body, minimum_score=0)
        require_heading(header, "全國巡演")
        blocked = any(_danger(b["text"]) for b in (*header, *body))
        result = []
        for index, (top, bottom) in enumerate(SLOT_ROWS, 1):
            blocks = [b for b in body if top <= b["box"][1] < bottom]
            try:
                result.append(_live_slot(index, blocks, observed_at, blocked))
            except ValueError:
                if not partial:
                    raise
                result.append(TourLiveSlot(index, "unknown", blocked=True))
        return tuple(result)
    except TourSubmitError:
        raise
    except Exception as exc:
        raise TourSubmitError("大厅三槽读取未核实") from exc


def inspect_tour_hub_blocks(header, body, whole, observed_at, *, partial=False):
    whole = _checked(whole, minimum_score=0)
    slots = read_live_slots(header, body, observed_at, partial=partial)
    if not whole or any(_danger(b["text"]) and not _fixed_hub_shorten_control(b) for b in whole):
        return tuple(replace(s, confirmed=False, blocked=True) for s in slots)
    return slots


def hub_observation(frame, observed_at, slots):
    """同帧槽号、状态与轮换容量投影。未知占用量不参与规划。"""
    rows = []
    occupancy = []
    for s in slots:
        status = s.status if s.confirmed and not s.blocked else "unknown"
        rows.append(dict(slot=s.slot, status=status, blocked=s.blocked,
                         actual_end_at=s.actual_end_at.isoformat() if status == "running" else None))
        occupancy.append({"empty": "empty", "completion_shown": "occupied",
                          "running": "occupied"}.get(status))
    return dict(evidence=str(frame), observed_at=_utc(observed_at).isoformat(), slots=rows,
                rotation_slots=tuple(occupancy) if None not in occupancy else None)


def inspect_tour_hub_frame(frame, *, ocr_saved_frame, observed_at):
    """纯OCR帮助函数；危险词标记整个帧blocked，未知槽位confirmed=False。

    只包被调用方明文声明的失败：隐藏OCR服务不可用/失败的OSError（nav_lib
    ocr_saved_frame）与计时窗、目录文字未核实的ValueError（tour_hub_ocr
    _timer_line、tour_catalog_ocr）。已核实的TourSubmitError与设备配置拒绝
    DeviceConfigError原样透传，不降级身份；其余程序缺陷留原traceback。
    """
    try:
        whole = ocr_saved_frame(frame, FULL, scale=2)
        header = ocr_saved_frame(frame, HEADER, scale=3)
        body = ocr_saved_frame(frame, BODY, scale=3)
        return inspect_tour_hub_blocks(header, body, whole, observed_at)
    except (TourSubmitError, DeviceConfigError):
        raise
    except (OSError, ValueError) as exc:
        raise TourSubmitError("巡演大厅新帧未核实") from exc


def connection_checkpoint(frame, ocr_saved_frame, guard):
    """只有真实识别唯一「連線錯誤」完整原文且检查点核销成功，才算命中。

    未命中（本帧确非弹窗）返回 False，页面内容仍交回各页判据。帧不可解码、模板缺失或OCR
    服务失败的OSError判不出是否弹窗，是该步的明确失败：带cause中止，绝不当未命中继续到
    业务输入。弹窗已命中后message行几何/分数未核实的ValueError仍如实上抛为「完整原文
    未核实」。恢复内部失败由它自己退79（SystemExit不经此处catch），child_checkpoint返回
    False（无检查点能力或未核销）同样不得包装成恢复成功，保留现场中止。命中时现场已核销
    回主页，调用方必须让恢复后的独立新帧重过同一门禁。
    """
    try:
        if return_button(frame, ocr_saved_frame) is None:
            return False
    except (UnresolvedConnection, ValueError) as exc:
        raise TourSubmitError("疑似連線錯誤，完整原文未核实") from exc
    except OSError as exc:
        raise TourSubmitError("断线检查帧未核实，不进入业务输入") from exc
    if child_checkpoint(guard) is not True:
        raise TourSubmitError("断线检查点未核销，保留现场不进入业务输入")
    return True


def ensure_tour_hub(nav, frame, observed, *, shot, clock, guard):
    """领前状态只认大厅三槽：已核主页时用唯一固定入口走一步，不做别的导航。

    非大厅也非主页就拒单；入口帧与转入后的新帧都必须是当前帧。
    本函数只管「怎么回大厅」，不判「回大厅是否被原任务阶段接受」：结果链须先用已存
    收据证明大厅是原按钮的后继，否则应先拒单再调用，避免白发一次入口点击。
    """
    read = nav.ocr_saved_frame
    try:
        inspect_tour_hub_frame(frame, ocr_saved_frame=read, observed_at=observed)
        return frame, observed
    except TourSubmitError as exc:
        hub_error = exc
    if not verify_home_start(frame, read):
        # 大厅判据的原因不能丢：是真大厅但槽位矛盾时报「非大厅也未核主页」会把排障引向页面身份。
        raise TourSubmitError(f"当前既非原巡演大厅（大厅判据：{hub_error}）也未核主页") from hub_error
    try:
        control = read_navigation_control(frame, "to_tour")
    except OSError as exc:  # 原参考帧缺失/不可读，不能用猜的坐标顶上
        raise TourSubmitError("大厅入口参考帧缺失，不猜坐标") from exc
    guard()
    if not observed <= clock() < observed + timedelta(seconds=20):
        raise TourSubmitError("大厅入口帧已过期")
    nav.tap_box(control, "巡演恢复：回大厅", wait=3)
    frame, observed = shot()
    try:
        inspect_tour_hub_frame(frame, ocr_saved_frame=read, observed_at=observed)
    except TourSubmitError as exc:
        raise TourSubmitError("恢复后未进入原巡演大厅") from exc
    return frame, observed


class TourLiveAdapter:
    """调用方持有DeviceLease；进程内防重放不能替代账本的持久化意图/CAS。

    read_binding(frame, expected, ordinal, stage) 或 nav.read_tour_binding 提供
    TourLiveBinding；stage为start/status。target_box须为该帧已核实的按钮OCR块。
    hub_frame/roster_frame是独立核实器有连续动作记录的导航来源；observed_at是
    当前场景截图的实际起始时间。读取器保留各来源原时间，不能重标历史帧。
    hub_read的读取（status/领取）遇到真实连线错误先核销主页，再回归原大厅。
    """
    def __init__(self, nav, directory, *, guard=None, serial_owner=True, clock=None, read_binding=None):
        if guard is not None and not callable(guard):
            raise TourSubmitError("设备门禁必须可调用")
        if read_binding is not None and not callable(read_binding):
            raise TourSubmitError("身份绑定读取器必须可调用")
        self.nav, self.directory = nav, Path(directory)
        self.guard, self.serial_owner = guard, serial_owner
        self.clock = clock if clock is not None else lambda: datetime.now(timezone.utc)
        self.read_binding = read_binding
        self._issued, self._spent = {}, set()
        self._lock = threading.RLock()

    def adapters(self):
        return TourAdapters(self.read_start, self.click_start, self.read_status, self.click_claim)

    def result_adapters(self, *, slot_by_ordinal):
        if __package__:
            from .tour_claim_results import finish_tour_claim
        else:
            from tour_claim_results import finish_tour_claim

        preflight = {}

        def status(expected, ordinal):
            with self._lock:
                item = expected.venues[ordinal]
                key = (expected.job.id, ordinal)
                if item.state != 'claim_uncertain':
                    proof = self.read_status(expected, ordinal)
                    if item.state == 'due_unclaimed' and proof.status == 'claimable':
                        preflight[key] = proof.evidence
                    return proof
                before = preflight.pop(key, None)
                if before is not None and before == item.claim_evidence:
                    return self.read_status(expected, ordinal)
                self._issued.clear()
                return finish_tour_claim(expected, ordinal,
                    slot=slot_by_ordinal[ordinal], nav=self.nav,
                    journal=self.directory / f'claim-{expected.job.id}-{ordinal}.json',
                    guard=self._ready, clock=self.clock)

        def finish(expected, ordinal):
            with self._lock:
                self._issued.clear()
                return finish_tour_claim(expected, ordinal,
                    slot=slot_by_ordinal[ordinal], nav=self.nav,
                    journal=self.directory / f'claim-{expected.job.id}-{ordinal}.json',
                    guard=self._ready, clock=self.clock)

        return TourAdapters(self.read_start, self.click_start, status, self.click_claim, finish)

    def _now(self):
        return _utc(self.clock())

    def _ready(self):
        owner = self.serial_owner() if callable(self.serial_owner) else self.serial_owner
        if owner is not True:
            raise TourSubmitError("设备串行归属未核实")
        if self.guard is not None:
            result = self.guard()
            if result is not None and result is not True:
                raise TourSubmitError("设备锁检查拒绝")

    def _capture_frame(self):
        self._issued.clear()  # 任何新读取（包括失败读取）都使旧按钮凭证失效。
        self._ready()
        now = self._now()
        self.directory.mkdir(parents=True, exist_ok=True)
        frame = str(self.directory / ("tour_" + uuid.uuid4().hex + ".png"))
        if self.nav.shot(frame) is not True or not Path(frame).is_file():
            raise TourSubmitError("巡演截图失败")
        return frame, now

    def _shot(self, *, hub_read=False):
        frame, now = self._capture_frame()
        if connection_checkpoint(frame, self.nav.ocr_saved_frame, self._ready):
            # 恢复已核主页后的独立新帧；弹窗帧本身不再判闸，但新帧必须过同一道_safe才回业务。
            frame, now = self._capture_frame()
        self._safe(frame, hub_read=hub_read)
        return frame, now

    def _safe(self, frame, *, hub_read=False):
        blocks = _checked(self.nav.ocr_saved_frame(frame, FULL, scale=2), minimum_score=0)
        dangers = [b for b in blocks if _danger(b["text"])]
        if blocks and not dangers:
            return
        if hub_read and dangers and all(_fixed_hub_shorten_control(b) for b in dangers):
            header = _checked(self.nav.ocr_saved_frame(frame, HEADER, scale=3))
            require_heading(header, "全國巡演")
            if not any(_danger(b["text"]) for b in header):
                return
        raise TourSubmitError("全帧未核实或发现缩时/宝石/加速提示，禁止点击")

    def _binding(self, frame, expected, ordinal, observed, stage):
        if (type(expected) is not TourVenueProgress or type(ordinal) is not int
                or not 0 <= ordinal < len(expected.venues) or expected.job.state != "start_intent"):
            raise TourSubmitError("原批次或场次索引不符")
        reader = self.read_binding if self.read_binding is not None else getattr(self.nav, "read_tour_binding", None)
        if not callable(reader):
            raise TourSubmitError("缺少现场稳定身份核实器")
        binding = reader(frame, expected, ordinal, stage)
        item = expected.venues[ordinal]
        if (type(binding) is not TourLiveBinding or binding.confirmed is not True
                or binding.single_action_confirmed is not True or binding.no_spend_confirmed is not True
                or binding.job_id != expected.job.id or type(binding.ordinal) is not int
                or binding.ordinal != ordinal or item.ordinal != ordinal or item.job_id != expected.job.id
                or binding.venue_id != item.venue_id or item.venue_id != expected.job.plan.venue_ids[ordinal]
                or type(binding.slot) is not int or not 1 <= binding.slot <= 3
                or not observed - timedelta(seconds=20) <= _utc(binding.observed_at) <= observed):
            raise TourSubmitError("现场身份、原批次或无消费条件未核实")
        if stage == "status":
            # 原角色组仅供账本兼容，避免把历史名单当成当前帧的人物证明。
            return deepcopy(replace(binding, character_ids=item.character_ids, observation=None)), item
        binding = deepcopy(binding)
        if (binding.character_ids != item.character_ids
                or item.character_ids != expected.job.plan.character_groups[ordinal]
                or type(item.character_ids) is not tuple or not item.character_ids
                or any(type(c) is not str or not c.strip() for c in item.character_ids)
                or len(set(item.character_ids)) != len(item.character_ids)):
            raise TourSubmitError("现场身份、角色、原批次或无消费条件未核实")
        obs = binding.observation
        if (type(obs) is not TourObservation or obs.evidence != frame or obs.confirmed is not True
                or type(obs.active_count) is not int
                or not 0 <= obs.active_count <= 3 or type(obs.characters) is not tuple
                or not obs.characters or type(obs.venues) is not tuple or not obs.venues):
            raise TourSubmitError("缺少同帧已核实的角色名单（完整或升序前缀）与场地观察")
        ids = set()
        for c in obs.characters:
            if (type(c) is not Character or type(c.character_id) is not str or not c.character_id.strip()
                    or c.character_id in ids or type(c.available) is not bool or type(c.locked) is not bool):
                raise TourSubmitError("角色ID重复或可用状态未核实")
            ids.add(c.character_id)
        game_selected = (expected.job.plan.character_mode == 'game_random'
            and obs.random_reset_confirmed is True
            and obs.game_random_groups == (item.character_ids,)
            and len(obs.characters) == expected.job.plan.people_per_venue
            and all(c.character_id.startswith('selection:') and c.affinity is None for c in obs.characters))
        if choice_batch(expected.job.plan) is not None:
            validate_choice_observation(expected.job.plan, ordinal, obs)
        elif not (obs.roster_complete is True or obs.roster_ranked_prefix is True or game_selected):
            raise TourSubmitError('缺少完整/升序前缀或游戏随机选择过程证据')
        venues = set()
        for v in obs.venues:
            if (type(v) is not Venue or type(v.venue_id) is not str or not v.venue_id.strip()
                    or v.venue_id in venues or type(v.available) is not bool
                    or (v.completed is not None and type(v.completed) is not bool)):
                raise TourSubmitError("完整场地列表重复或未核实")
            venues.add(v.venue_id)
        if not set(item.character_ids) <= ids or item.venue_id not in venues:
            raise TourSubmitError("原角色或场地不在完整绑定中")
        return binding, item

    def _slots(self, frame, observed):
        slots = inspect_tour_hub_frame(frame, ocr_saved_frame=self.nav.ocr_saved_frame, observed_at=observed)
        if any(not s.confirmed or s.blocked for s in slots):
            raise TourSubmitError("大厅存在未核实槽位或危险控件")
        return slots

    def read_start(self, expected, ordinal):
        with self._lock:
            try:
                frame, observed = self._shot()
                b, item = self._binding(frame, expected, ordinal, observed, "start")
                if (item.state not in ("planned", "start_intent") or b.status != "start_confirmation"
                        or b.actual_end_at is not None or b.completed_verified is not False):
                    raise TourSubmitError("运行或完成状态不能作为可开始凭证")
                if not b.hub_frame or not b.roster_frame:
                    raise TourSubmitError("缺少同次大厅与选人新帧")
                for path in (b.hub_frame, b.roster_frame):
                    if not Path(path).is_file():
                        raise TourSubmitError("现场上下文帧缺失")
                self._safe(b.hub_frame, hub_read=True)
                self._safe(b.roster_frame)
                slots = self._slots(b.hub_frame, _utc(b.observed_at))
                if slots[b.slot-1].status != "empty":
                    raise TourSubmitError("目标槽位非空")
                listing = read_confirmation_listing(frame, ocr_saved_frame=self.nav.ocr_saved_frame)
                if listing.venue_id != item.venue_id:
                    raise TourSubmitError("确认页面场地不符")
                roster = read_roster(b.roster_frame, ocr_saved_frame=self.nav.ocr_saved_frame)
                plan, obs = expected.job.plan, b.observation
                if (roster.selected_count != plan.people_per_venue
                        or roster.displayed_capacity != plan.people_per_venue):
                    raise TourSubmitError("人数未核实")
                if plan.character_mode == "lowest_affinity" and (
                        roster.affinity_sort_label is not True or roster.ascending_verified is not True):
                    raise TourSubmitError("最低亲密度升序未核实")
                if choice_batch(plan) is not None:
                    group = validate_choice_observation(plan, ordinal, obs)
                else:
                    random = None
                    if plan.character_mode == "game_random":
                        if type(obs.game_random_groups) is not tuple or len(obs.game_random_groups) != len(expected.venues)-ordinal:
                            raise TourSubmitError("游戏随机名单未核实")
                        random = obs.game_random_groups[0]
                    excluded = () if plan.reuse_characters else tuple(c for v in expected.venues[:ordinal] for c in v.character_ids)
                    group = select_characters(plan.character_mode, obs.characters,
                        people_per_venue=plan.people_per_venue, confirmed=obs.confirmed, evidence=frame,
                        roster_complete=obs.roster_complete, game_random=random,
                        roster_ranked_prefix=obs.roster_ranked_prefix,
                        position_order_verified=obs.position_order_verified,
                        reset_confirmed=obs.random_reset_confirmed, excluded_ids=excluded)
                if group != item.character_ids or obs.active_count != sum(s.status != "empty" for s in slots):
                    raise TourSubmitError("当前角色组或活动槽位数不符")
                return self._proof(expected, ordinal, frame, observed, b, "start_confirmation", None)
            except TourSubmitError:
                raise
            except Exception as exc:
                raise TourSubmitError("开始现场读取失败") from exc

    def read_status(self, expected, ordinal):
        with self._lock:
            try:
                frame, observed = self._shot(hub_read=True)
                # 状态只认大厅三槽：断线恢复后须先站回原大厅。取帧走自身，子类记账才跟上。
                frame, observed = ensure_tour_hub(self.nav, frame, observed,
                    shot=lambda: self._shot(hub_read=True), clock=self._now, guard=self._ready)
                b, item = self._binding(frame, expected, ordinal, observed, "status")
                if item.state not in ("start_intent", "running", "due_unclaimed", "claim_uncertain"):
                    raise TourSubmitError("原场次不允许现场状态读取")
                slot = self._slots(frame, observed)[b.slot-1]
                end = _utc(b.actual_end_at)  # 绑定器必须明确核实，绝不用配置时长推算。
                if item.intent_at is None or end < _utc(item.intent_at):
                    raise TourSubmitError("实际结束时间早于原开始意图")
                if item.actual_end_at is not None and end != _utc(item.actual_end_at):
                    raise TourSubmitError("实际结束时间与原记录不符")
                if b.status == "running":
                    # 同一倒计时被适配器与本绑定器各自推算成绝对时刻：已落账时 end 来自旧帧，
                    # 两次读取时刻的亚秒差不等于「倒计时与原场次冲突」，按显示秒级取整容差比较。
                    if (slot.status != "running"
                            or abs(slot.actual_end_at - end) > timedelta(seconds=2)
                            or end <= self._now()
                            or item.state not in ("start_intent", "running") or b.completed_verified is not False):
                        raise TourSubmitError("运行倒计时与原场次冲突")
                    status = "running"
                elif b.status == "claimable":
                    if slot.status != "completion_shown" or end > self._now() or b.completed_verified is not False:
                        raise TourSubmitError("未核实原批次可领取状态")
                    status = "claimable"
                elif b.status == "completed":
                    if slot.status != "empty" or b.completed_verified is not True or end > self._now():
                        raise TourSubmitError("空槽不能单独证明原批次已领取")
                    status = "completed"
                else:
                    raise TourSubmitError("现场绑定状态未核实")
                return self._proof(expected, ordinal, frame, observed, b, status, end)
            except TourSubmitError:
                raise
            except Exception as exc:
                raise TourSubmitError("状态现场读取失败") from exc

    def _target(self, frame, slot, kind, target):
        if not _checked([target]) or _danger(target["text"]):
            raise TourSubmitError("绑定按钮未核实或属于消费控件")
        if kind == "start":
            blocks = _checked(self.nav.ocr_saved_frame(frame, (300,1050,100,60), scale=3))
            hits = [b for b in blocks if normalized(b["text"]) in ("開始", "開始!")]
        else:
            top, bottom = SLOT_ROWS[slot-1]
            blocks = _checked(self.nav.ocr_saved_frame(frame, BODY, scale=3), minimum_score=0)
            if any(_danger(b['text']) for b in blocks):
                raise TourSubmitError('领取区域含消费或缩时提示')
            hits = [b for b in blocks if top <= b["box"][1] < bottom
                    and normalized(b["text"]).rstrip("/!") in ("巡演完成", "領取", "領取獎勵")]
            _checked(hits)
        if len(hits) != 1 or hits[0] != target:
            raise TourSubmitError("目标不是绑定的同帧唯一开始/领取控件")
        return deepcopy(target)

    def _proof(self, expected, ordinal, frame, observed, b, status, end):
        deadline = min(observed+timedelta(seconds=20), _utc(b.observed_at)+timedelta(seconds=20))
        action = status in ("start_confirmation", "claimable")
        target = self._target(frame, b.slot, "start" if status == "start_confirmation" else "claim", b.target_box) if action else None
        if not action and b.target_box is not None:
            raise TourSubmitError("只读状态不能携带按钮")
        self._ready()
        if not observed <= self._now() < deadline:
            raise TourSubmitError("现场证据已过期或来自未来")
        proof = TourVenueEvidence(expected.job.id, ordinal, b.venue_id,
            b.character_ids, status, frame, True, True, True, True, observed, deadline, end, b.observation)
        if action:
            self._issued[id(proof)] = (proof, deepcopy(proof), deepcopy(expected), ordinal, b.slot, target)
        return proof

    def _click(self, expected, ordinal, proof, kind):
        with self._lock:
            try:
                issued = self._issued.get(id(proof))
                if (type(expected) is not TourVenueProgress or type(ordinal) is not int
                        or not 0 <= ordinal < len(expected.venues)):
                    raise TourSubmitError("原场次索引不符")
                key = (expected.job.id, ordinal, kind)
                desired = "start_confirmation" if kind == "start" else "claimable"
                state = "start_intent" if kind == "start" else "claim_uncertain"
                if (type(proof) is not TourVenueEvidence or issued is None or issued[0] is not proof
                        or issued[1] != proof or issued[2] != expected or issued[3] != ordinal
                        or proof.status != desired or expected.venues[ordinal].state != state or key in self._spent):
                    raise TourSubmitError("非本适配器凭证、旧快照、篡改或重放")
                item = expected.venues[ordinal]
                if proof.evidence == (item.intent_evidence if kind == "start" else item.claim_evidence):
                    raise TourSubmitError("落盘后必须读取独立新帧")
                self._safe(proof.evidence, hub_read=kind == 'claim')
                target = self._target(proof.evidence, issued[4], kind, issued[5])
                self._ready()  # guard可能耗时，时效检查必须在它之后。
                if not _utc(proof.observed_at) <= self._now() < _utc(proof.valid_until):
                    raise TourSubmitError("点击前证据已过期或来自未来")
                self._spent.add(key)  # 在不确定的派发前加锁；新帧也不能解除。
                del self._issued[id(proof)]
                # 开始后先等页面过渡；下一次读取仍经唯一加载监控，绝不重发开始。
                self.nav.tap_box(target, "巡演单次" + kind, wait=3 if kind == "start" else 0)
            except TourSubmitError:
                raise
            except Exception as exc:
                raise TourSubmitError("巡演单次派发结果未知，禁止重放") from exc

    def click_start(self, expected, ordinal, proof):
        self._click(expected, ordinal, proof, "start")

    def click_claim(self, expected, ordinal, proof):
        self._click(expected, ordinal, proof, "claim")
