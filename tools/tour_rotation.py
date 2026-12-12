"""归档后唯一后继；观察器缺失时等待，不从旧来源复制新现场。"""
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

if __package__:
    from .daily_race_plan import game_day
    from .nationwide_tour import TourStore, TourObservation, TourSkipped
    from .tour_choice_plan import plan_choice_tour
    from .tour_setup_ocr import PREPARABLE_VENUES
    from .tour_route import TourRequest, _digest, verify_tour_request
    from .tour_submit import TourSubmitError
    from .tour_verified_source import publish_rotation_source
else:
    from daily_race_plan import game_day
    from nationwide_tour import TourStore, TourObservation, TourSkipped
    from tour_choice_plan import plan_choice_tour
    from tour_setup_ocr import PREPARABLE_VENUES
    from tour_route import TourRequest, _digest, verify_tour_request
    from tour_submit import TourSubmitError
    from tour_verified_source import publish_rotation_source


ROTATION_FRAME_WINDOW = timedelta(seconds=30)


@dataclass(frozen=True)
class RotationObservation:
    predecessor: TourRequest
    observation: TourObservation
    observed_at: datetime  # 最终大厅帧的原始采集时间
    valid_until: datetime
    catalog_complete: bool
    slots: tuple  # 三个独立已核槽位：empty / occupied；未知不按空槽处理。
    requires_verified_setup: bool = False


def successor_key(request):
    request.validate()
    return "rotation-" + sha256(
        (request.ledger_id + ":" + request.job_id + ":" + request.plan_sha256).encode()).hexdigest()


def next_tour_request(root, *, read_configuration, read_observation, guard, clock,
                      commit_lock=None):
    """仅创建本地planned；实际开场仍由正式tour_run双新帧/原意图控制。

    read_observation 接收归档请求；正式目录观察器见 tour_rotation_observer。
    缺少已取证的目录页读取器时返回 None。
    """
    if guard() is not True:
        return None
    store = TourStore(Path(root) / "tour.sqlite3")
    jobs = store.snapshot()
    if not jobs or jobs[-1].execution_mode != "per_venue":
        return None
    prior = jobs[-1]
    request = TourRequest(store._identity(), prior.id, _digest(prior))
    if prior.state != "completed":
        return request if publish_rotation_source(root, store, request) else None
    progress = verify_tour_request(store, request)
    if not callable(read_observation):
        return None
    settings, rules = read_configuration(request)
    if settings.enabled is False:
        return None
    rules.validate()
    started = clock()
    proof = read_observation(request)
    if proof is None:
        return None
    now = clock()
    if (type(proof) is not RotationObservation or proof.predecessor != request
            or proof.catalog_complete is not True
            or type(proof.requires_verified_setup) is not bool
            or type(proof.observation) is not TourObservation
            or type(proof.observation.active_count) is not int
            or type(proof.slots) is not tuple or len(proof.slots) != 3
            or any(s not in ("empty", "occupied") for s in proof.slots)
            or proof.observation.active_count != proof.slots.count("occupied")):
        raise TourSubmitError("下一批缺完整目录、独立三槽或原归档身份")
    for value in (started, now, proof.observed_at, proof.valid_until):
        if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
            raise TourSubmitError("轮换证据时间必须含时区")
    if not (prior.updated_at <= started <= proof.observed_at <= now
            < proof.valid_until <= proof.observed_at + ROTATION_FRAME_WINDOW
            and game_day(started) == game_day(now)):
        raise TourSubmitError("轮换必须使用归档后的当前证据")
    if proof.observation.active_count >= min(settings.concurrency, rules.max_concurrent):
        return None
    key = successor_key(request)
    try:
        plan = plan_choice_tour(settings, rules, proof.observation,
                                batch_key=key, cursor=store.rotation_cursor())
    except TourSkipped:
        return None
    if plan is None:
        return None
    # 准备一旦开始就落库里源，未取证场地在此拦下才不用白跑；只读查看则降级继续。
    if proof.requires_verified_setup and not set(plan.venue_ids) <= PREPARABLE_VENUES:
        unverified = [venue for venue in plan.venue_ids if venue not in PREPARABLE_VENUES]
        raise TourSubmitError("下一批含尚未取证的正式场地准备流程：" + "、".join(unverified))
    with (commit_lock if commit_lock is not None else nullcontext()):
        if guard() is not True:
            return None
        if read_configuration(request) != (settings, rules) or verify_tour_request(store, request) != progress:
            raise TourSubmitError("生成后继前配置或原归档变化")
        if guard() is not True:
            return None
        commit_at = clock()
        if not (now <= commit_at < proof.valid_until and game_day(commit_at) == game_day(started)):
            raise TourSubmitError("生成后继前证据已过期、跨游戏日或时钟倒退")
        # 原SQLite在同一事务复核尾批和游标，唯一request_key防止崩溃后另建一批。
        job = store.record_start_intent(key, plan, now=commit_at, settings=settings,
                                        execution_mode="per_venue", predecessor=prior,
                                        rotation_source=(rules, proof.observation.venues))
        result = TourRequest(request.ledger_id, job.id, _digest(job))
        return result if publish_rotation_source(root, store, result) else None
