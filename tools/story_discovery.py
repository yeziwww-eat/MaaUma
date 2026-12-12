"""已适配剧情的发现边界；只写队列与持久目标，不根据NEW推断解锁，不操作设备。"""
from dataclasses import dataclass
from datetime import datetime,timedelta,timezone
from pathlib import Path

try:
    from .story_queue import StoryQueueError,_text
    from .story_settings import merge_story_settings
except ImportError:
    from story_queue import StoryQueueError,_text
    from story_settings import merge_story_settings

MAX_DISCOVERIES=1000


class StoryBindAfterEnqueueError(StoryQueueError):
    """开放待办已入队，但持久已核目标没绑定成功；未决还在，不能当开放已准备好。"""


@dataclass(frozen=True)
class StoryCandidate:
    kind: str
    target: str
    revision: str
    content_adapted: bool
    free: bool
    unlocked: bool
    unread: bool


@dataclass(frozen=True)
class StoryDiscoveryEvidence:
    candidates: tuple[StoryCandidate,...]
    source: str  # catalog / unlock; known supported content only.
    confirmed: bool
    source_semantics_confirmed: bool
    serial_owner_confirmed: bool
    evidence: str
    observed_at: datetime
    valid_until: datetime


class StoryDiscoverer:
    def __init__(self,queue,*,read_settings,clock=None):
        if not callable(read_settings):raise StoryQueueError('缺少当前剧情设置读取器')
        self.queue=queue
        self.read_settings=read_settings
        self.clock=clock if clock is not None else lambda:datetime.now(timezone.utc)

    @staticmethod
    def _aware(value):
        if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
            raise StoryQueueError('剧情发现时间必须带明确时区')
        return value.astimezone(timezone.utc)

    def _now(self):return self._aware(self.clock())

    def _fresh(self,proof,started):
        observed=self._aware(proof.observed_at)
        deadline=self._aware(proof.valid_until)
        now=self._now()
        if not started<=observed<=now<deadline<=observed+timedelta(seconds=30):
            raise StoryQueueError('剧情发现证据陈旧、来自未来或已到期')
        if now>started+timedelta(seconds=30):raise StoryQueueError('剧情发现读取超时')

    def _settings(self,source):
        settings=self.read_settings()
        if type(settings) is not dict or 'story' not in settings:
            raise StoryQueueError('当前剧情设置缺失')
        config=merge_story_settings({}, {'story':settings['story']})['story']
        if config['enabled'] is not True or (source=='unlock' and config['character'] is not True):
            raise StoryQueueError('当前剧情发现来源未启用')
        return config

    def _original_queue(self):
        if not self.queue.path.is_file() or not self.queue.marker.is_file():
            raise StoryQueueError('剧情队列未初始化或缺失，禁止自动重建')
        # 空队列快照不含身份，另核对原队列 UUID 以防整库替换。
        with self.queue._transaction() as db:
            queue_id = db.execute('SELECT value FROM identity').fetchone()[0]

        def same_queue():
            if self.queue.marker.read_text(encoding='utf8').strip() != queue_id:
                raise StoryQueueError('剧情发现期间原队列身份变化')

        expected = self.queue.snapshot()
        same_queue()
        return expected, same_queue

    def discover_saved_unlock(self, *, frame, frame_sha256, observed_at, ocr_saved_frame, still_owned):
        """在原任务持有串行设备时消费已保存帧：登记解锁待办并立刻绑定持久已核目标。"""
        try:
            from .story_unlock_notice import read_saved_unlock_notice
        except ImportError:
            from story_unlock_notice import read_saved_unlock_notice

        observed = self._aware(observed_at)
        deadline = observed + timedelta(seconds=30)

        def check_capture():
            if not callable(still_owned) or still_owned() is not True:
                raise StoryQueueError('开放提示缺少仍有效的原任务串行归属')
            if not observed <= self._now() < deadline:
                raise StoryQueueError('开放提示帧时间无效或已过期')

        check_capture()
        config = self._settings('unlock')
        expected, same_queue = self._original_queue()
        notice = read_saved_unlock_notice(frame, frame_sha256=frame_sha256,
                                          ocr_saved_frame=ocr_saved_frame)
        if notice is None:
            return ()

        def guard():
            check_capture()
            if self._settings('unlock') != config:
                raise StoryQueueError('开放提示入队期间处理范围已变化')
            notice.check_frame()
            same_queue()

        jobs = self.queue.enqueue_many((notice.identity,), expected_jobs=expected,
                                       validate_current=guard)
        if not jobs:
            return jobs
        # 入队 CAS 已提交。仍在同一个串行归属窗口、同一次调用里立刻绑持久已核目标：
        # 调度 P6 唤醒前只认这份文件，缺失就会把任务永久冻结在 needs_review。
        try:
            self._bind_saved_unlock_target(notice, deadline=deadline,
                                           check_capture=check_capture)
        except Exception as exc:
            # 待办确已入队，不能报成「未入队」：单独成类，让上层说清失败在哪一步。
            raise StoryBindAfterEnqueueError(
                f'开放待办 {jobs[0].id} 已入队，但持久已核目标未绑定：{exc}') from exc
        return jobs

    def _bind_saved_unlock_target(self, notice, *, deadline, check_capture):
        """按原帧把刚入队的待办绑成持久已核目标；不重判弹窗版式，只补契约字段。"""
        try:
            from .story_discovery_binding import discover_and_bind_story_target
            from .story_submit import StoryOpenConfirmation
            from .story_unlock_notice import SUPPORTED_IDENTITIES
        except ImportError:
            from story_discovery_binding import discover_and_bind_story_target
            from story_submit import StoryOpenConfirmation
            from story_unlock_notice import SUPPORTED_IDENTITIES

        kind, target, revision = notice.identity
        # evidence 落原帧路径与摘要：目标写盘后仍可回到这一帧对账，来源可追溯。
        evidence = f"{notice.frame}#{notice.frame_sha256}"

        def read_confirmation():
            # 绑定也必须在原任务的串行窗口内：写目标前再核一次归属与帧时限。
            check_capture()
            notice.check_frame()
            # observed_at 取绑定读取这一刻（与 read_open 取 _now() 同理）：原帧的采集
            # 时刻早于本次读取，而 discover 的时间线以读取开始为下界；帧本身的时限仍由
            # check_capture 与 valid_until(=原帧截止) 守住。
            # 弹窗文案「已開放賽馬娘故事」本身就是 unlocked 的证明；刚开放必然未读，
            # 故 unread 同样直接为 True。free / no_spend_confirmed / skip_available /
            # rewards_supported **不在弹窗上取证**，沿用开播确认页的既有契约
            # （story_live_adapters.read_open 同样直接写 True），与开播判定保持一致。
            return StoryOpenConfirmation(
                kind=kind, target=target, revision=revision,
                confirmed=True, free=True, unlocked=True, unread=True,
                no_spend_confirmed=True, skip_available=True, rewards_supported=True,
                serial_owner_confirmed=True, evidence=evidence,
                observed_at=self._now(), valid_until=deadline)

        result = discover_and_bind_story_target(
            self.queue, read_confirmation=read_confirmation,
            adapted_identities=SUPPORTED_IDENTITIES, read_settings=self.read_settings,
            clock=self.clock, source='unlock',
            # 刚入队的待办后面可能还排着原任务未决的剧情，还不是队首；
            # 队首/未决的严格复核留给 P6 真正开播前。
            verify_target=False)
        if result['status'] == 'pending':
            path = result['target_path']
            if path is None or not Path(path).is_file():
                raise StoryQueueError('剧情持久已核目标未落到独立 JSON 文件')

    def discover(self,*,read_discoveries):
        """读取本次新证据，整批CAS入队；队列必须已显式初始化，不启动剧情。"""
        if not callable(read_discoveries):raise StoryQueueError('缺少剧情发现只读适配器')
        try:
            expected,same_queue=self._original_queue()
            started=self._now()
            proof=read_discoveries()
            if (type(proof) is not StoryDiscoveryEvidence or proof.source not in ('catalog','unlock')
                    or any(getattr(proof,key) is not True for key in
                           ('confirmed','source_semantics_confirmed','serial_owner_confirmed'))):
                raise StoryQueueError('剧情发现来源、免费解锁语义或设备归属未核实')
            _text(proof.evidence)
            self._fresh(proof,started)
            candidates=proof.candidates
            if type(candidates) is not tuple or len(candidates)>MAX_DISCOVERIES:
                raise StoryQueueError('剧情发现列表必须为有界不可变元组')
            config=self._settings(proof.source)
            identities=[]
            seen=set()
            for candidate in candidates:
                if (type(candidate) is not StoryCandidate or type(candidate.kind) is not str
                        or candidate.kind not in ('main','character')
                        or any(type(getattr(candidate,key)) is not bool for key in
                               ('content_adapted','free','unlocked','unread'))):
                    raise StoryQueueError('剧情候选身份或明确状态非法')
                for value in (candidate.target,candidate.revision):
                    if _text(value)!=value.strip():raise StoryQueueError('剧情稳定身份不得含首尾空白')
                identity=(candidate.kind,candidate.target,candidate.revision)
                if identity in seen:raise StoryQueueError('本次剧情发现身份重复或矛盾')
                seen.add(identity)
                if candidate.content_adapted is not True:
                    raise StoryQueueError('未适配后续章节，不自动发现或推进内容版本')
                if config[candidate.kind] and candidate.free and candidate.unlocked and candidate.unread:
                    identities.append(identity)
            def guard():
                # enqueue_many事务已校验库与标记配对；这里额外绑定读取前的UUID。
                same_queue()
                if self._settings(proof.source)!=config:
                    raise StoryQueueError('剧情发现期间处理范围已变化')
                self._fresh(proof,started)
                same_queue()
            guard()
            return self.queue.enqueue_many(tuple(identities),expected_jobs=expected,validate_current=guard)
        except Exception as exc:
            raise StoryQueueError('剧情发现未安全持久化，整批不新增；不播放、不自动重试') from exc
