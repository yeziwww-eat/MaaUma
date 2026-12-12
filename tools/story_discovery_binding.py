"""已核实发现目标的绑定；保存待办与原证明，不启动或抢占故事。"""
from dataclasses import replace
from datetime import datetime, timezone

try:
    from .story_discovery import StoryCandidate, StoryDiscoverer, StoryDiscoveryEvidence
    from .story_live_binding import VerifiedStoryTarget
    from .story_route import StoryRequest, _identity, _digest
    from .story_submit import StoryOpenConfirmation, StorySubmitError
    from .story_verified_store import (bind_verified_story_target, load_verified_story_target,
                                       verified_story_target_path)
except ImportError:
    from story_discovery import StoryCandidate, StoryDiscoverer, StoryDiscoveryEvidence
    from story_live_binding import VerifiedStoryTarget
    from story_route import StoryRequest, _identity, _digest
    from story_submit import StoryOpenConfirmation, StorySubmitError
    from story_verified_store import (bind_verified_story_target, load_verified_story_target,
                                      verified_story_target_path)


def discover_and_bind_story_target(queue, *, read_confirmation, adapted_identities,
                                  read_settings, clock=None, source='catalog',
                                  verify_target=True):
    confirmation = None

    def read_discoveries():
        nonlocal confirmation
        confirmation = read_confirmation()
        if type(confirmation) is not StoryOpenConfirmation:
            raise StorySubmitError('read_confirmation 必须返回 StoryOpenConfirmation，不能为 None')
        for field in ('no_spend_confirmed', 'skip_available', 'rewards_supported',
                      'confirmed', 'serial_owner_confirmed'):
            if getattr(confirmation, field) is not True:
                raise StorySubmitError(f'剧情确认字段 {field} 必须显式为 True')
        identity = (confirmation.kind, confirmation.target, confirmation.revision)
        if identity not in adapted_identities:
            raise StorySubmitError(f'剧情身份未明确适配：{identity!r}')
        candidate = StoryCandidate(*identity, True, confirmation.free,
                                   confirmation.unlocked, confirmation.unread)
        return StoryDiscoveryEvidence(
            (candidate,), source, confirmation.confirmed, True,
            confirmation.serial_owner_confirmed, confirmation.evidence,
            confirmation.observed_at, confirmation.valid_until)

    jobs = StoryDiscoverer(queue, read_settings=read_settings, clock=clock).discover(
        read_discoveries=read_discoveries)
    result = dict(status='not_planned', job_id=None, request=None, target_path=None)
    if not jobs:
        return result
    job = jobs[0]
    result.update(status='existing', job_id=job.id)
    if job.state != 'pending':
        return result
    request = StoryRequest(_identity(queue), job.id, _digest(job))
    target = VerifiedStoryTarget(
        job.id, job.kind, job.target, job.revision, confirmation.evidence,
        confirmation.free, confirmation.unlocked, confirmation.unread,
        confirmation.no_spend_confirmed, confirmation.skip_available,
        confirmation.rewards_supported)
    path = verified_story_target_path(queue, request)
    now = clock() if clock is not None else datetime.now(timezone.utc)
    if (type(now) is not datetime or now.tzinfo is None or now.utcoffset() is None
            or not confirmation.observed_at <= now < confirmation.valid_until):
        raise StorySubmitError('剧情目标证据已过期，保留原待办且禁止绑定')
    if path.exists():
        # verify_target=False 时只比原请求与本次证据：`load` 的队首复核留给真正的
        # 消费者（P6 开播前），开放待办排在原任务之后时本来就还不是队首。
        saved = load_verified_story_target(path, queue, request, verify=verify_target)
        # 新截图路径不属于内容身份；重复发现保留首次证明，不覆盖或刷新播放许可。
        if saved != replace(target, evidence=saved.evidence):
            raise StorySubmitError('已有原剧情目标与本次证据不一致，禁止覆盖')
    else:
        path = bind_verified_story_target(queue, request, target, verify=verify_target)
    return dict(status='pending', job_id=job.id, request=request, target_path=path)
