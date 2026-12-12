"""每日竞赛批次单步流程；联接既有协调器，不包含设备导航或自动重试。"""
from dataclasses import dataclass

try:
    from .daily_batch_plan import DailyBatchJournal, DailyBatchRun
    from .daily_batch_submit import DailyBatchSubmitter, DailyFinalEvidence, explicit_difficulty
    from .daily_batch_reconcile import DailyBatchReconciler
    from .daily_race_plan import NeedsReview
except ImportError:
    from daily_batch_plan import DailyBatchJournal, DailyBatchRun
    from daily_batch_submit import DailyBatchSubmitter, DailyFinalEvidence, explicit_difficulty
    from daily_batch_reconcile import DailyBatchReconciler
    from daily_race_plan import NeedsReview


@dataclass(frozen=True)
class DailyBatchAdapters:
    verify_entry: object = None
    click_once: object = None
    read_debit: object = None
    read_result: object = None  # 仅保留历史逐场离线协议
    read_summary: object = None
    read_confirmation: object = None  # 真实最终扣票弹窗，优先于历史详情协议
    check_summary_permit: object = None


@dataclass(frozen=True)
class DailyBatchStep:
    phase: str
    run: DailyBatchRun


class DailyBatchDriver:
    def __init__(self, journal, *, read_settings, clock=None):
        self.journal = journal
        self.submitter = DailyBatchSubmitter(journal, read_settings=read_settings, clock=clock)
        self.reconciler = DailyBatchReconciler(journal, clock=clock)

    def snapshot(self):
        """读取原批次；缺失返回None，不初始化、不选择新任务。"""
        return self.journal.load()

    def prepare_once(self, plan, *, verify_entry):
        """新帧验证候选计划后CAS保存；不输入，不自动替换未决批次。"""
        if type(plan) is not DailyBatchRun or not callable(verify_entry):
            raise NeedsReview("缺少明确准备计划或新帧读取器")
        try:
            plan.validate()
            if (plan.phase != "prepared" or plan.batch is not True
                    or not explicit_difficulty(plan.difficulty)):
                raise NeedsReview("准备计划须为具体难度的免费批量竞赛")
            previous = self.snapshot()
            # Reuse the journal policy for day continuity and unresolved runs.
            DailyBatchRun.prepare(plan.day, plan.race, plan.difficulty,
                                  plan.tickets_before, batch=plan.batch, previous=previous,
                                   target_count=plan.target_count)
            self.submitter._require_current_day(plan)
            proof, started = self.submitter._verify(plan, verify_entry)
            if self.snapshot() != previous:
                raise NeedsReview("准备期间原批次已变化")
            self.submitter._fresh(proof, started)
            self.submitter._require_current_day(plan)
            self.journal.save(plan, expected=previous)
            if self.snapshot() != plan:
                raise NeedsReview("准备计划落盘后读回不符")
            return DailyBatchStep("prepared", plan)
        except Exception as exc:
            raise NeedsReview("准备未核实，先读取账本；不自动重建或派发参赛") from exc

    def _submit_partial_normal(self, expected, adapters):
        if not callable(adapters.read_confirmation) or not callable(adapters.click_once):
            raise NeedsReview("NORMAL 单票批次缺少最终确认或提交读取器")
        final = None

        def verify(run):
            nonlocal final
            final = adapters.read_confirmation(run)
            if (type(final) is not DailyFinalEvidence
                    or final.ticket_currency_confirmed is not True or final.runner_confirmed is not True
                    or any(type(value) is not int for value in (
                        final.selected, final.selected_max, final.tickets_after, final.cost))
                    or (final.selected, final.selected_max, final.tickets_after, final.cost) != (1, 3, 2, 1)):
                raise NeedsReview("NORMAL 单票确认必须实读 3 张持票、消耗 1 张、剩余 2 张")
            return final.entry

        def dispatch(run, _entry):
            return adapters.click_once(run, final)

        return self.submitter.submit_once(expected, verify_entry=verify, click_once=dispatch)

    def advance_once(self, expected, *, adapters):
        """一个阶段、至多一次输入。调用方持设备锁，每步重新读取账本。

        实机批量先read_summary存整批汇总，再result_saved只读核扣；terminal不建新批次。
        未提供read_summary时仅保留历史逐场离线协议，不作为实机批量执行路径。
        读取适配器不得隐藏导航输入；目前真实页面/批量赛果仍待验证。
        """
        if type(expected) is not DailyBatchRun or type(adapters) is not DailyBatchAdapters:
            raise NeedsReview("缺少原批次快照或明确适配器集合")
        try:
            expected.validate()
            if self.snapshot() != expected:
                raise NeedsReview("原批次已变化，不使用旧调用派发")
            if expected.phase in ("completed", "cancelled"):
                return DailyBatchStep(expected.phase, expected)
            if expected.phase == "prepared":
                if expected.is_partial_normal():
                    run = self._submit_partial_normal(expected, adapters)
                elif adapters.read_confirmation is not None:
                    run = self.submitter.submit_final_once(
                        expected, read_confirmation=adapters.read_confirmation, click_once=adapters.click_once)
                else:
                    run = self.submitter.submit_once(
                        expected, verify_entry=adapters.verify_entry, click_once=adapters.click_once)
            elif expected.phase == "submitting":
                if adapters.read_summary is not None:
                    run = self.reconciler.capture_summary(
                        expected, read_summary=adapters.read_summary, check_permit=adapters.check_summary_permit)
                else:
                    run = self.reconciler.confirm_debit(expected, read_debit=adapters.read_debit)
            elif expected.phase == "result_saved":
                run = self.reconciler.confirm_debit(expected, read_debit=adapters.read_debit)
            elif expected.phase == "submitted":
                if adapters.read_summary is not None:
                    run = self.reconciler.capture_summary(
                        expected, read_summary=adapters.read_summary, check_permit=adapters.check_summary_permit)
                else:
                    run = self.reconciler.append_result(expected, read_result=adapters.read_result)
            else:
                raise NeedsReview("未知每日批次阶段")
            if self.snapshot() != run:
                raise NeedsReview("单步结束后的批次读回不符")
            return DailyBatchStep(run.phase, run)
        except Exception as exc:
            raise NeedsReview("每日竞赛单步未核实，先读取原账本；禁止自动重试输入") from exc
