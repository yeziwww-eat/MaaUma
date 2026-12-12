"""原逐场巡演单步驱动；不创建批次、不睡眠等待、不自动重放。"""
from dataclasses import dataclass
from datetime import datetime

try:
    from .tour_venue_start import TourVenueProgress
    from .tour_venue_submit import TourVenueSubmitter
    from .tour_submit import TourSubmitError
except ImportError:
    from tour_venue_start import TourVenueProgress
    from tour_venue_submit import TourVenueSubmitter
    from tour_submit import TourSubmitError


@dataclass(frozen=True)
class TourAdapters:
    read_start: object = None
    click_start: object = None
    read_status: object = None
    click_claim: object = None
    finish_claim: object = None
    prepare_start: object = None


@dataclass(frozen=True)
class TourStep:
    phase: str
    progress: TourVenueProgress
    ordinal: int | None = None
    next_check_at: datetime | None = None


class TourDriver:
    def __init__(self,venues,*,read_configuration,clock=None):
        self.venues=venues
        self.submitter=TourVenueSubmitter(venues,read_configuration=read_configuration,clock=clock)

    def snapshot(self,job_id):
        return self.venues.snapshot(job_id)

    def _step(self,phase,progress,ordinal=None):
        if self.snapshot(progress.job.id)!=progress:
            raise TourSubmitError("逐场单步后完整快照读回不符")
        ends=[v.actual_end_at for v in progress.venues if v.state=="running"]
        return TourStep(phase,progress,ordinal,min(ends) if ends else None)

    def advance_once(self,expected,*,adapters):
        """开始或领取至多一次；未决只核对/结束结果页，到时仅本地更新，终态不创建下一批。

        due先只读区分已领取/可领取，再由原协调器独立新帧核对或双帧单次领取；
        读失败不作为可领取条件，也不降级到其他场次。
        """
        if type(expected) is not TourVenueProgress or type(adapters) is not TourAdapters:
            raise TourSubmitError("缺少原父子快照或明确巡演适配器")
        try:
            now=self.submitter._now()
            if now<expected.job.updated_at or self.snapshot(expected.job.id)!=expected:
                raise TourSubmitError("巡演旧快照或时间倒退")
            if expected.job.state=="completed":
                return self._step("completed",expected)
            if expected.job.state!="start_intent":
                raise TourSubmitError("不支持的原批次阶段")
            for item in expected.venues:
                if item.state=="start_intent":
                    result=self.submitter.confirm_running(expected,item.ordinal,
                        read_status=adapters.read_status)
                    return self._step("running_confirmed",result,item.ordinal)
                if item.state=="claim_uncertain":
                    if adapters.finish_claim is not None:
                        adapters.finish_claim(expected,item.ordinal)
                    result=self.submitter.confirm_completed(expected,item.ordinal,
                        read_status=adapters.read_status)
                    return self._step("completion_confirmed",result,item.ordinal)
            if any(v.state=="running" and v.actual_end_at<=now for v in expected.venues):
                result=self.venues.mark_due(expected,now=now)
                return self._step("due_marked",result)
            if all(v.state=="completed" for v in expected.venues):
                result=self.venues.archive_completed(expected,now=now)
                return self._step("completed",result)
            for item in expected.venues:
                if item.state=="due_unclaimed":
                    proof,_=self.submitter._read(expected,item.ordinal,adapters.read_status,
                                                 ("claimable","completed"))
                    if proof.status=="completed":
                        result=self.submitter.confirm_completed(expected,item.ordinal,
                            read_status=adapters.read_status)
                        return self._step("completion_confirmed",result,item.ordinal)
                    result=self.submitter.claim_once(expected,item.ordinal,
                        read_status=adapters.read_status,click_once=adapters.click_claim)
                    return self._step("claim_uncertain",result,item.ordinal)
            for item in expected.venues:
                if item.state=="planned":
                    if adapters.prepare_start is not None:
                        adapters.prepare_start(expected,item.ordinal)
                    result=self.submitter.start_once(expected,item.ordinal,
                        read_confirmation=adapters.read_start,click_once=adapters.click_start)
                    return self._step("start_intent",result,item.ordinal)
            if all(v.state in ("running","completed") for v in expected.venues):
                return self._step("waiting",expected)
            raise TourSubmitError("未知逐场组合，不猜测下一动作")
        except Exception as exc:
            raise TourSubmitError("巡演单步未核实；保留原局，不重放开始或领取") from exc
