"""设置驱动的任务调度器（ALAS 风格 NextRun 时间轴 + 单线程队列消费）。

对照 ALAS (`module/config/config.py`):

    ALAS                         本项目
    ─────────────────────────    ──────────────────────────────
    Task.Scheduler.NextRun       每个 task 的 next_run 时间戳
    get_next_task() 取 pending   取 next_run <= now 的任务，按时间排序
    task_call('Restart')         call_task(tid, minutes) 把别的任务排到 N 分钟后
    task_delay(minute=30)        set_next(tid, minutes) 把任务排到 N 分钟后
    连续失败 3 次告警             consecutive_failures >= 3 告警并冷却 10 分钟

与上一版的区别：
  * 全局设置放在 `settings` 里（竞技场模式/场次、结算延迟、通知、每日汇总），
    任务表只描述「怎么跑」；旧 scheduler.json（无 settings / 有 plan 字段）
    会自动迁移，未知字段忽略，不会崩
  * 通知支持 Webhook 与 SMTP 邮件，可同时启用，失败只记 warn 日志
  * 竞技场两种模式：
      count —— 连打 settings.arena_count 场
      drain —— 打一场，然后从 engine 缓存资源判断 RP：
               RP 恢复到指定点数（arena_resume_rp，默认 1）再打下一场
  * 内置虚拟任务 daily_report：不点游戏，只把「每日资源汇总」推送出去
  * 育成成功 / 任务最终失败 / 每日汇总 都会按通知开关推送

特点：
  * 「育成」是隐式两阶段状态机：开始 → 等 settle_delay 分钟（默认 50）→ 结算
    → 算完成 1 次 → 还有次数就继续，没有就按「每日/单次」模式收尾
  * 到点的任务若碰上当前任务在跑，就自然排队等待，当前任务一结束立刻接上
  * 状态全在任务的 next_run 里（落盘 scheduler.json），重启后过期任务自动变回待执行
"""

from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_WEB_DIR = str(_Path(__file__).resolve().parent)
if _WEB_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_DIR)

import json
import os
import re
import smtplib
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta
from email.header import Header
from email.mime.text import MIMEText
from pathlib import Path

import sched_env
import sched_timeline  # 必须先于 sched_defs：两者互为环，叶子一侧要先初始化完

# tools/ 不在 sys.path 时（runpy/直接导包）先补进去：下面这些是 tools 层模块，
# 与 server.py 的做法一致。
try:
    from feature_runtime import is_unverified_feature
    from daily_race_settings import validate_daily_selection
except ModuleNotFoundError as _exc:
    if _exc.name not in ("feature_runtime", "daily_race_settings"):
        raise
    _tools_dir = str(_Path(__file__).resolve().parents[1])
    if _tools_dir not in _sys.path:
        _sys.path.insert(0, _tools_dir)
    from feature_runtime import is_unverified_feature
    from daily_race_settings import validate_daily_selection

from sched_defs import (  # noqa: F401  (对外仍是 scheduler.<name>)
    DAILY_REPORT_HELP, DAILY_REPORT_ID, DAILY_REPORT_LABEL, DEFAULT_SETTINGS,
    DEFAULT_TASK_DEFS, KNOWN_TASK_IDS, TRAIN_MODES, TRAIN_SCRIPTS, TRAIN_TP_COST,
    _merge_dict, _normalize_config, _normalize_task, feature_task_definitions,
)
from sched_timeline import (  # noqa: F401
    _fmt, _game_day, _next_refresh, _norm_hhmm, _num, _parse, _tour_rotation_clock,
    _tour_wait_time,
)
import sched_timeline
import sched_notify
import sched_settings
import sched_guard
import sched_queue
import sched_control
import sched_device
import sched_result
import sched_story
import sched_tour
import sched_shop
import sched_finish
import sched_config
import sched_run


ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = Path(__file__).resolve().parent
CFG_FILE = WEB_DIR / "scheduler.json"
# 打桩点：sched_env.now() 现场转发到这里，测试 patch.object(scheduler, "_now") 才生效；
# 绑的必须是 sched_timeline 里的真实现（`now` 是 sched_env 的转发口，绑它会自己成环）。
_now = sched_timeline._now
sched_env.bind(sys.modules[__name__])


def _paths():
    """每次调用现场取模块全局，测试改写 ROOT/WEB_DIR/CFG_FILE 后立刻生效。"""
    return sched_env.paths()


# ---------------------------------------------------------------- 调度器
class Scheduler:
    # Legacy fixtures that bypass __init__ have no daily isolation scope.
    _daily_test = None


    IDLE_RELEASE_SEC = 180          # 空闲满 3 分钟才释放（避免任务间隙反复开关模拟器）

    def __init__(self, engine, *, daily_test=None) -> None:
        self.engine = engine
        self._daily_test = daily_test
        self.running = False
        self.current: dict | None = None
        self.current_started: datetime | None = None
        self.current_retries = 0
        self.current_job_id = ""
        self.thread: threading.Thread | None = None
        self.lock = threading.RLock()
        self.events: list[dict] = []
        self._timeout_sent = False
        self._idle_since: float | None = None
        self.config, migrated = self._load_config()
        self._rearm_daily_report(log=False)
        # 打开已有配置只读；新默认字段留在内存，不能因服务重启改写用户排期。
        # 新建/迁移及备份恢复仍须落盘；后续明确设置或任务更新照常保存。
        if migrated or self._config_from_backup:
            self._save_config()
        if migrated:
            self._log("检测到旧版 scheduler.json，已自动迁移为设置驱动格式")

    # ------------------------------------------------------------------ 配置
    def _save_config(self) -> bool:
        """Serialize snapshots and report whether the primary was saved."""
        with self.lock:
            return self._save_config_locked()

    @property
    def settings(self) -> dict:
        return self.config["settings"]

    def task(self, tid: str) -> dict | None:
        return next((t for t in self.config["tasks"] if t.get("id") == tid), None)
    def _log(self, text: str, level: str = "info") -> None:
        ev = {"ts": time.strftime("%H:%M:%S"), "text": text, "level": level}
        self.events.append(ev)
        del self.events[:-200]
        try:
            if hasattr(self.engine, "emit_log"):
                self.engine.emit_log(text)
        except Exception:
            pass

    # ------------------------------------------------------------------ sched_timeline
    def _next_at_hhmm(self, *a, **kw): return sched_timeline._next_at_hhmm(self, _paths(), *a, **kw)
    def _next_daily_time(self, *a, **kw): return sched_timeline._next_daily_time(self, _paths(), *a, **kw)
    def _parse_daily_next(self, *a, **kw): return sched_timeline._parse_daily_next(self, _paths(), *a, **kw)
    def _rearm_daily_report(self, *a, **kw): return sched_timeline._rearm_daily_report(self, _paths(), *a, **kw)
    def _daily_due(self, *a, **kw): return sched_timeline._daily_due(self, _paths(), *a, **kw)
    def _daily_report_row(self, *a, **kw): return sched_timeline._daily_report_row(self, _paths(), *a, **kw)
    def _next_run(self, *a, **kw): return sched_timeline._next_run(self, _paths(), *a, **kw)
    def _set_next_run(self, *a, **kw): return sched_timeline._set_next_run(self, _paths(), *a, **kw)
    def _has_pending(self, *a, **kw): return sched_timeline._has_pending(self, _paths(), *a, **kw)
    def _has_any_armed(self, *a, **kw): return sched_timeline._has_any_armed(self, _paths(), *a, **kw)
    def _has_future_work(self, *a, **kw): return sched_timeline._has_future_work(self, _paths(), *a, **kw)
    # ------------------------------------------------------------------ sched_notify
    def notify_providers(self, *a, **kw): return sched_notify.notify_providers(self, _paths(), *a, **kw)
    def _notify_webhook(self, *a, **kw): return sched_notify._notify_webhook(self, _paths(), *a, **kw)
    def _notify_email(self, *a, **kw): return sched_notify._notify_email(self, _paths(), *a, **kw)
    def notify(self, *a, **kw): return sched_notify.notify(self, _paths(), *a, **kw)
    def notify_test(self, *a, **kw): return sched_notify.notify_test(self, _paths(), *a, **kw)
    def push_report(self, *a, **kw): return sched_notify.push_report(self, _paths(), *a, **kw)
    def notify_shop(self, *a, **kw): return sched_notify.notify_shop(self, _paths(), *a, **kw)
    def notify_story(self, *a, **kw): return sched_notify.notify_story(self, _paths(), *a, **kw)
    # ------------------------------------------------------------------ sched_settings
    def train_scripts(self, *a, **kw): return sched_settings.train_scripts(self, _paths(), *a, **kw)
    def train_modes(self, *a, **kw): return sched_settings.train_modes(self, _paths(), *a, **kw)
    def settings_payload(self, *a, **kw): return sched_settings.settings_payload(self, _paths(), *a, **kw)
    def update_settings(self, *a, **kw): return sched_settings.update_settings(self, _paths(), *a, **kw)
    def reset_failures(self, *a, **kw): return sched_settings.reset_failures(self, _paths(), *a, **kw)
    def snapshot(self, *a, **kw): return sched_settings.snapshot(self, _paths(), *a, **kw)
    # ------------------------------------------------------------------ sched_guard
    def _metrics(self, *a, **kw): return sched_guard._metrics(self, _paths(), *a, **kw)
    def _consume(self, *a, **kw): return sched_guard._consume(self, _paths(), *a, **kw)
    def _resource_cur(self, *a, **kw): return sched_guard._resource_cur(self, _paths(), *a, **kw)
    def _rp_cur(self, *a, **kw): return sched_guard._rp_cur(self, _paths(), *a, **kw)
    def _tp_cur(self, *a, **kw): return sched_guard._tp_cur(self, _paths(), *a, **kw)
    def _refill_cfg(self, *a, **kw): return sched_guard._refill_cfg(self, _paths(), *a, **kw)
    def refill_requests(self, *a, **kw): return sched_guard.refill_requests(self, _paths(), *a, **kw)
    def clear_refill_requests(self, *a, **kw): return sched_guard.clear_refill_requests(self, _paths(), *a, **kw)
    def pending_refill(self, *a, **kw): return sched_guard.pending_refill(self, _paths(), *a, **kw)
    def _request_refill(self, *a, **kw): return sched_guard._request_refill(self, _paths(), *a, **kw)
    def _run_refill(self, *a, **kw): return sched_guard._run_refill(self, _paths(), *a, **kw)
    def _refill_gained(self, *a, **kw): return sched_guard._refill_gained(self, _paths(), *a, **kw)
    def _recalibrate_after_refill(self, *a, **kw): return sched_guard._recalibrate_after_refill(self, _paths(), *a, **kw)
    def approve_refill(self, *a, **kw): return sched_guard.approve_refill(self, _paths(), *a, **kw)
    def reject_refill(self, *a, **kw): return sched_guard.reject_refill(self, _paths(), *a, **kw)
    def _resource_ok(self, *a, **kw): return sched_guard._resource_ok(self, _paths(), *a, **kw)
    def _may_spend(self, *a, **kw): return sched_guard._may_spend(self, _paths(), *a, **kw)
    def _apply_rp_dialog_calibration(self, *a, **kw): return sched_guard._apply_rp_dialog_calibration(self, _paths(), *a, **kw)
    # ------------------------------------------------------------------ sched_queue
    def is_unverified_entry(self, *a, **kw): return sched_queue.is_unverified_entry(self, _paths(), *a, **kw)
    def _feature_blocked(self, *a, **kw): return sched_queue._feature_blocked(self, _paths(), *a, **kw)
    def run_now(self, *a, **kw): return sched_queue.run_now(self, _paths(), *a, **kw)
    def set_next(self, *a, **kw): return sched_queue.set_next(self, _paths(), *a, **kw)
    def delay(self, *a, **kw): return sched_queue.delay(self, _paths(), *a, **kw)
    def call_task(self, *a, **kw): return sched_queue.call_task(self, _paths(), *a, **kw)
    def cancel(self, *a, **kw): return sched_queue.cancel(self, _paths(), *a, **kw)
    def toggle(self, *a, **kw): return sched_queue.toggle(self, _paths(), *a, **kw)
    def _arm_arena(self, *a, **kw): return sched_queue._arm_arena(self, _paths(), *a, **kw)
    def _sync_arena_day(self, *a, **kw): return sched_queue._sync_arena_day(self, _paths(), *a, **kw)
    def _arena_drain_target_rp(self, *a, **kw): return sched_queue._arena_drain_target_rp(self, _paths(), *a, **kw)
    def _arena_drain_next(self, *a, **kw): return sched_queue._arena_drain_next(self, _paths(), *a, **kw)
    def _arena_drain_skip(self, *a, **kw): return sched_queue._arena_drain_skip(self, _paths(), *a, **kw)
    def _after_arena_success(self, *a, **kw): return sched_queue._after_arena_success(self, _paths(), *a, **kw)
    def _pick(self, *a, **kw): return sched_queue._pick(self, _paths(), *a, **kw)
    def _run_daily_report(self, *a, **kw): return sched_queue._run_daily_report(self, _paths(), *a, **kw)
    def _call_delay(self, *a, **kw): return sched_queue._call_delay(self, _paths(), *a, **kw)
    def _tour_check_row(self, *a, **kw): return sched_queue._tour_check_row(self, _paths(), *a, **kw)
    def _run_tour_check(self, *a, **kw): return sched_queue._run_tour_check(self, _paths(), *a, **kw)
    def _daily_report_enabled(self, *a, **kw): return sched_queue._daily_report_enabled(self, _paths(), *a, **kw)
    # ------------------------------------------------------------------ sched_control
    def start(self, *a, **kw): return sched_control.start(self, _paths(), *a, **kw)
    def stop(self, *a, **kw): return sched_control.stop(self, _paths(), *a, **kw)
    def restore_after_boot(self, *a, **kw): return sched_control.restore_after_boot(self, _paths(), *a, **kw)
    def _ensure_running(self, *a, **kw): return sched_control._ensure_running(self, _paths(), *a, **kw)
    def _ensure_thread(self, *a, **kw): return sched_control._ensure_thread(self, _paths(), *a, **kw)
    # ------------------------------------------------------------------ sched_device
    def _idle_policy(self, *a, **kw): return sched_device._idle_policy(self, _paths(), *a, **kw)
    def _maybe_release_idle(self, *a, **kw): return sched_device._maybe_release_idle(self, _paths(), *a, **kw)
    def _ensure_awake(self, *a, **kw): return sched_device._ensure_awake(self, _paths(), *a, **kw)
    def _crossday_restart_pending(self, *a, **kw): return sched_device._crossday_restart_pending(self, _paths(), *a, **kw)
    def _run_crossday_restart(self, *a, **kw): return sched_device._run_crossday_restart(self, _paths(), *a, **kw)
    def _engine_worker_ready(self, *a, **kw): return sched_device._engine_worker_ready(self, _paths(), *a, **kw)
    def _loop(self, *a, **kw): return sched_device._loop(self, _paths(), *a, **kw)
    def _device_just_lost(self, *a, **kw): return sched_device._device_just_lost(self, _paths(), *a, **kw)
    # ------------------------------------------------------------------ sched_result
    def _sync_train_day(self, *a, **kw): return sched_result._sync_train_day(self, _paths(), *a, **kw)
    def _sync_day_if_needed(self, *a, **kw): return sched_result._sync_day_if_needed(self, _paths(), *a, **kw)
    def _train_quota(self, *a, **kw): return sched_result._train_quota(self, _paths(), *a, **kw)
    def _train_mode(self, *a, **kw): return sched_result._train_mode(self, _paths(), *a, **kw)
    def _train_refresh(self, *a, **kw): return sched_result._train_refresh(self, _paths(), *a, **kw)
    def _record_run(self, *a, **kw): return sched_result._record_run(self, _paths(), *a, **kw)
    def _after_train_success(self, *a, **kw): return sched_result._after_train_success(self, _paths(), *a, **kw)
    def _train_phase(self, *a, **kw): return sched_result._train_phase(self, _paths(), *a, **kw)
    def _train_settle_pending(self, *a, **kw): return sched_result._train_settle_pending(self, _paths(), *a, **kw)
    def _pause_train_settlement(self, *a, **kw): return sched_result._pause_train_settlement(self, _paths(), *a, **kw)
    def _restore_pending_train_settlement(self, *a, **kw): return sched_result._restore_pending_train_settlement(self, _paths(), *a, **kw)
    def _save_pending_train_outcome(self, *a, **kw): return sched_result._save_pending_train_outcome(self, _paths(), *a, **kw)
    def _finish_pending_train_callback(self, *a, **kw): return sched_result._finish_pending_train_callback(self, _paths(), *a, **kw)
    def _train_entries(self, *a, **kw): return sched_result._train_entries(self, _paths(), *a, **kw)
    # ------------------------------------------------------------------ sched_story
    def _story_dispatch_enabled(self, *a, **kw): return sched_story._story_dispatch_enabled(self, _paths(), *a, **kw)
    def _story_open_permit(self, *a, **kw): return sched_story._story_open_permit(self, _paths(), *a, **kw)
    def _story_continuation_due(self, *a, **kw): return sched_story._story_continuation_due(self, _paths(), *a, **kw)
    def _hold_story_continuation(self, *a, **kw): return sched_story._hold_story_continuation(self, _paths(), *a, **kw)
    def _finish_character_story(self, *a, **kw): return sched_story._finish_character_story(self, _paths(), *a, **kw)
    def _legend_name_task(self, *a, **kw): return sched_story._legend_name_task(self, _paths(), *a, **kw)
    def _run_legend_name_task(self, *a, **kw): return sched_story._run_legend_name_task(self, _paths(), *a, **kw)
    def _legend_name_prefetch(self, *a, **kw): return sched_story._legend_name_prefetch(self, _paths(), *a, **kw)
    def _legend_name_status(self, *a, **kw): return sched_story._legend_name_status(self, _paths(), *a, **kw)
    def _schedule_story_followup(self, *a, **kw): return sched_story._schedule_story_followup(self, _paths(), *a, **kw)
    # ------------------------------------------------------------------ sched_tour
    def _tour_dispatch_enabled(self, *a, **kw): return sched_tour._tour_dispatch_enabled(self, _paths(), *a, **kw)
    def tour_rotation_configuration(self, *a, **kw): return sched_tour.tour_rotation_configuration(self, _paths(), *a, **kw)
    def _tour_rotation_available(self, *a, **kw): return sched_tour._tour_rotation_available(self, _paths(), *a, **kw)
    def _next_tour_request(self, *a, **kw): return sched_tour._next_tour_request(self, _paths(), *a, **kw)
    def _verify_partial_tour_restore(self, *a, **kw): return sched_tour._verify_partial_tour_restore(self, _paths(), *a, **kw)
    def _restore_tour_task(self, *a, **kw): return sched_tour._restore_tour_task(self, _paths(), *a, **kw)
    def _archive_reconnected_tour(self, *a, **kw): return sched_tour._archive_reconnected_tour(self, _paths(), *a, **kw)
    # ------------------------------------------------------------------ sched_shop
    def _shop_preview_permit(self, *a, **kw): return sched_shop._shop_preview_permit(self, _paths(), *a, **kw)
    # ------------------------------------------------------------------ sched_finish
    def _finish(self, *a, **kw): return sched_finish._finish(self, _paths(), *a, **kw)
    def _finish_locked(self, *a, **kw): return sched_finish._finish_locked(self, _paths(), *a, **kw)
    # ------------------------------------------------------------------ sched_config
    def _load_config(self, *a, **kw): return sched_config._load_config(self, _paths(), *a, **kw)
    def _save_config_locked(self, *a, **kw): return sched_config._save_config_locked(self, _paths(), *a, **kw)
    # ------------------------------------------------------------------ sched_run
    def _run_task(self, *a, **kw): return sched_run._run_task(self, _paths(), *a, **kw)
