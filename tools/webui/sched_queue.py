"""队列消费与准入判定：取任务、排期、入队、取消、启用开关。"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_WEB_DIR = str(_Path(__file__).resolve().parent)
if _WEB_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_DIR)

from datetime import datetime, timedelta
from sched_env import is_unverified_feature, now
# `_now` 与 now 同一条转发链；局部变量也叫 now 的现场改用 `now = _now()`（见 sched_device）。
from sched_env import now as _now
from sched_defs import DAILY_REPORT_ID, DAILY_REPORT_LABEL, DEFAULT_TASK_DEFS
from sched_timeline import _fmt, _game_day, _next_refresh, _num, _parse
from tour_check import advance_due as tour_advance_due, reservation as tour_reservation

def is_unverified_entry(scheduler, paths, entry):
    return any(entry in (task['id'], task['label']) for task in DEFAULT_TASK_DEFS
               if is_unverified_feature(task['id']))

def _feature_blocked(scheduler, paths, tid):
    if not is_unverified_feature(tid):
        return False
    scheduler._log('⏸ 该功能的适配尚未验证，拒绝启用、排期或重复入队；配置已保留', 'warn')
    return True

def run_now(scheduler, paths, tid: str) -> bool:
    """立刻入队（等价于 ALAS 的 task_call(scheduler)）。"""
    if scheduler._feature_blocked(tid):
        return False
    if tid == DAILY_REPORT_ID:
        with scheduler.lock:
            scheduler.settings["notify"]["on_daily"] = True
            scheduler.config["daily_report_next"] = _fmt(now())
            scheduler._save_config()
        scheduler._log("已入队：每日资源汇总")
        if not scheduler.settings["notify"].get("enabled"):
            scheduler._log("提示：通知总开关未开启，汇总只会记录日志、不会推送", "warn")
        scheduler._ensure_running()
        return True
    t = scheduler.task(tid)
    if not t:
        return False
    with scheduler.lock:
        if t.get('inflight') or (scheduler.current and scheduler.current.get('id') == tid):
            scheduler._log(f'⏸ 「{t["label"]}」执行中或状态未确认，拒绝重新入队', 'warn')
            return False
        if tid == 'train':
            if scheduler._train_settle_pending(t):
                scheduler._log("⏸ 原育成结算未决，拒绝重新入队", "warn")
                return False
            scheduler._sync_train_day(t)
            if scheduler._train_mode() != 'unlimited' and scheduler._train_phase(t) != 'settle' and int(t.get('done_today') or 0) >= scheduler._train_quota():
                scheduler._log('⏸ 今日育成额度已用完，拒绝重新入队', 'warn')
                return False
            if scheduler._train_phase(t) != 'settle':
                t['settle_only'] = False
            scheduler._log(f'🎯 育成继续：已完成 {int(t.get("done_today") or 0)}/{scheduler._train_quota()}，阶段 {scheduler._train_phase(t)}')
        t["enabled"] = True
        t["user_armed"] = True        # 用户点名：允许消耗资源
        t["consecutive_failures"] = 0
        scheduler._set_next_run(tid, now())
        if tid == "arena":
            scheduler._arm_arena(t)
        scheduler._save_config()
    scheduler._log(f"已入队：{t['label']}")
    scheduler._ensure_running()
    return True

def set_next(scheduler, paths, tid: str, minutes, *, settle_only: bool = False) -> bool:
    """排到 N 分钟后；minutes=0 表示立刻。"""
    if scheduler._feature_blocked(tid):
        return False
    if minutes in (None, ""):
        mins = 0.0
    else:
        n = _num(minutes)
        if n is None:
            scheduler._log(f"set_next 参数非法：minutes={minutes!r}", "warn")
            return False
        mins = max(0.0, n)
    when = now() + timedelta(minutes=mins)
    if tid == DAILY_REPORT_ID:
        with scheduler.lock:
            scheduler.settings["notify"]["on_daily"] = True
            scheduler.config["daily_report_next"] = _fmt(when)
            scheduler._save_config()
        scheduler._log(f"⏰ 已安排「每日资源汇总」在 {when.strftime('%m-%d %H:%M')} 执行")
        return True
    t = scheduler.task(tid)
    if not t:
        return False
    with scheduler.lock:
        # 通用排期不是剧情原结果凭证，不能清除未决后再次派发同一请求。
        if ((tid in ("story", "nationwide_tour") or scheduler._legend_name_task(t))
                and (t.get("inflight") or (scheduler.current and scheduler.current.get("id") == tid))):
            scheduler._log("⏸ 原剧情、巡演或指定姓名执行中或未决，拒绝重新排期", "warn")
            return False
        if settle_only and (tid != "train" or scheduler._train_phase(t) != "settle"):
            return False
        if tid == "train":
            if scheduler._train_settle_pending(t):
                scheduler._log("⏸ 原育成结算未决，拒绝重新排期", "warn")
                return False
            t["settle_only"] = settle_only
        t["enabled"] = True
        # 显式排期就是用户点名；结算（settle_only）不跑新的育成、但也是用户
        # 亲自把它排上的，同样授权，否则到点会被判未授权、排期作废。
        t["user_armed"] = True
        t["consecutive_failures"] = 0
        t["inflight"] = False         # explicit rescheduling acknowledges inspection
        scheduler._set_next_run(tid, when)
        if tid == "arena":
            scheduler._arm_arena(t)
        scheduler._save_config()
    scheduler._log(f"⏰ 已安排「{t['label']}」在 {when.strftime('%m-%d %H:%M:%S')} 执行")
    return True

def delay(scheduler, paths, tid: str, minutes) -> bool:
    return scheduler.set_next(tid, minutes)

def call_task(scheduler, paths, tid: str, delay_minutes, why: str = "") -> bool:
    """把另一个任务排到 N 分钟后（ALAS 的 task_call + task_delay）。"""
    if scheduler._feature_blocked(tid):
        return False
    if tid == DAILY_REPORT_ID:
        return False
    t = scheduler.task(tid)
    if not t:
        return False
    when = now() + timedelta(minutes=max(0.0, _num(delay_minutes) or 0.0))
    with scheduler.lock:
        if (tid == "story" or scheduler._legend_name_task(t)) and (t.get("inflight") or scheduler.current is t):
            return False
        t["enabled"] = True
        t["user_armed"] = True        # 任务之间的接力也是用户点名：允许消耗资源
        scheduler._set_next_run(tid, when)
        if tid == "arena":
            scheduler._arm_arena(t)
        scheduler._save_config()
    scheduler._log(
        f"⏰ 已安排「{t['label']}」在 {when.strftime('%H:%M:%S')} 执行"
        + (f"（{why}）" if why else "")
    )
    return True

def cancel(scheduler, paths, tid: str) -> bool:
    if tid == DAILY_REPORT_ID:
        with scheduler.lock:
            scheduler.config["daily_report_next"] = None
            scheduler._save_config()
        scheduler._log("已取消「每日资源汇总」的排期", "warn")
        return True
    t = scheduler.task(tid)
    if not t:
        return False
    with scheduler.lock:
        if tid == "story":
            scheduler._hold_story_continuation(t, save=False)
        scheduler._set_next_run(tid, None, save=True)
    scheduler._log(f"已取消「{t['label']}」的排期", "warn")
    return True

def toggle(scheduler, paths, tid: str, enabled: bool) -> bool:
    """只启用/停用任务（不自动排期——排期由「立即执行 / 设置下次」决定）。"""
    enabled = bool(enabled)
    if enabled and scheduler._feature_blocked(tid):
        return False
    if tid == DAILY_REPORT_ID:
        with scheduler.lock:
            scheduler.settings["notify"]["on_daily"] = enabled
            scheduler.config["daily_report_next"] = (
                _fmt(scheduler._next_daily_time()) if enabled else None
            )
            scheduler._save_config()
        scheduler._log(f"「每日资源汇总」已{'启用' if enabled else '停用'}")
        return True
    t = scheduler.task(tid)
    if not t:
        return False
    with scheduler.lock:
        t["enabled"] = enabled
        if not enabled:
            t["next_run"] = None
            if tid == "story":
                scheduler._hold_story_continuation(t, save=False)
            if tid in ("train", "arena"):
                t["user_armed"] = False        # 取消勾选 = 撤销自动消耗授权
        else:
            # 勾上「启用」= 用户点名：授权与要不要补排期是两件事，先无条件授权。
            # 以前授权和「没有排期」绑在一个条件里，于是「本来就有排期」的
            # 任务勾回来不会重新授权，到点照旧被判未授权。
            t["user_armed"] = True    # 用户点名：允许消耗资源
            if (not _parse(t.get("next_run"))
                    and not ((tid == "story" or scheduler._legend_name_task(t)) and t.get("inflight"))):
                # 再补一次排期（否则会出现「勾了但什么都不发生」的错觉）
                t["next_run"] = _fmt(now())
                if tid == "arena":
                    scheduler._arm_arena(t)
        scheduler._save_config()
    scheduler._log(f"「{t['label']}」已{'启用（已排期，稍后执行）' if enabled else '停用'}")
    if enabled:
        scheduler._ensure_running()
    return True

def _arm_arena(scheduler, paths, t: dict) -> None:
    mode = str(scheduler.settings.get("arena_mode") or "count")
    if mode in ("count", "daily"):
        t["arena_remaining"] = int(scheduler.settings.get("arena_count") or 1)
        if mode == "daily":
            t["arena_day"] = _game_day(now(), int(_num(scheduler.settings.get("refresh_hour")) or 5))
            scheduler._log(f"竞技场(每日)：今天打 {t['arena_remaining']} 场，打完排到下次刷新")
        else:
            scheduler._log(f"竞技场(count)：本次连打 {t['arena_remaining']} 场")
    else:
        t["arena_remaining"] = 0
        scheduler._log("竞技场(drain)：打空 RP 后按恢复时间预约下一点")

def _sync_arena_day(scheduler, paths, task: dict) -> bool:
    """每日竞技场跨日复位：新的一天把场次补回来。返回是否发生了复位。"""
    if str(scheduler.settings.get("arena_mode") or "count") != "daily":
        return False
    hour = int(_num(scheduler.settings.get("refresh_hour")) or 5)
    today = _game_day(now(), hour)
    with scheduler.lock:
        if task.get("arena_day") == today:
            return False
        task["arena_day"] = today
        task["arena_remaining"] = int(_num(scheduler.settings.get("arena_count")) or 1)
        scheduler._save_config()
    scheduler._log(f"竞技场(每日)：新的一天，场次复位为 {task['arena_remaining']} 场")
    return True

def _arena_drain_target_rp(scheduler, paths) -> int:
    """drain 模式下「RP 恢复到几点才开始打」的阈值（1..5）。"""
    n = _num(scheduler.settings.get("arena_resume_rp"))
    return max(1, min(5, int(n))) if n is not None else 1

def _arena_drain_next(scheduler, paths) -> datetime:
    """drain 模式：算出下一场竞技场的时间。

    优先看「RP 恢复到 N 点」这个阈值（用户可选 1~5），
    其次才用 arena_resume_at（指定时刻）兜底。
    """
    s = scheduler.settings
    now = _now()
    rp = scheduler._rp_cur()
    target = scheduler._arena_drain_target_rp()
    if rp is not None and rp >= target:
        scheduler._log(f"竞技场(drain)：RP={rp}/5 ≥ 目标 {target} 点，立刻开打")
        return now
    if s.get("arena_resume_at"):
        at = scheduler._next_at_hhmm(s["arena_resume_at"])
        if at:
            scheduler._log(f"竞技场(drain)：预约到 {at.strftime('%m-%d %H:%M')}"
                      f"（arena_resume_at={s['arena_resume_at']}）")
            return at
    recover = _num(s.get("rp_recover_minutes")) or 120
    need = max(1, target - (rp if rp is not None else 0))
    m = scheduler._metrics()
    first = m.get("rp_next_in")
    if (rp is not None and not isinstance(first, bool)
            and isinstance(first, (int, float)) and 0 <= first <= recover * 60):
        seconds = first + (need - 1) * recover * 60
        ref = "（使用账本恢复锚点）"
    else:
        seconds = recover * need * 60
        ref = "（完整周期保守估计）"
    when = now + timedelta(seconds=seconds + 90)
    scheduler._log(
        f"竞技场(drain)：当前 RP={rp if rp is not None else '?'}，"
        f"恢复到 {target} 点约需 {need} × {recover:g} 分钟，"
        f"下次开打 {when.strftime('%m-%d %H:%M:%S')}（+90 秒缓冲）{ref}"
    )
    return when

def _arena_drain_skip(scheduler, paths) -> bool:
    """drain 模式开打前检查：RP 没到目标点数就别点，直接排期。"""
    if scheduler.settings.get("arena_mode") != "drain":
        return False
    rp = scheduler._rp_cur()
    target = scheduler._arena_drain_target_rp()
    if rp is None or rp >= target:
        return False
    with scheduler.lock:
        when = scheduler._arena_drain_next()
        scheduler._set_next_run("arena", when)
        scheduler._save_config()
    scheduler._log(f"竞技场(drain)：RP={rp}/5 未达目标 {target} 点，跳过本次点击，"
              f"已排到 {when.strftime('%H:%M:%S')}", "warn")
    return True

def _after_arena_success(scheduler, paths, task: dict) -> None:
    mode = str(scheduler.settings.get("arena_mode") or "count")
    if mode in ("count", "daily"):
        left = int(task.get("arena_remaining") or 0) - 1
        with scheduler.lock:
            task["arena_remaining"] = max(0, left)
            if left > 0:
                scheduler._set_next_run("arena", now())
            elif mode == "daily":
                # 每日模式：今天打完了，排到下次刷新（05:00）自动接着打，
                # 这样"每日竞技场"才算真的不用人管。
                hour0 = int(_num(scheduler.settings.get('refresh_hour')) or 5)
                nxt = _next_refresh(now(), hour0)
                scheduler._set_next_run("arena", nxt)
                scheduler._log(f"竞技场(每日)：今天 {scheduler.settings.get('arena_count')} 场已完成，"
                          f"下次 {nxt.strftime('%m-%d %H:%M')}")
                scheduler._save_config()
                return
            else:
                scheduler._set_next_run("arena", None)
            scheduler._save_config()
        if left > 0:
            scheduler._log(f"竞技场：还剩 {left} 场，马上继续")
        elif mode == "count":
            scheduler._log("竞技场(count)：本次场次已打完")
        return
    # drain：按 RP 决定下一场
    with scheduler.lock:
        when = scheduler._arena_drain_next()
        scheduler._set_next_run("arena", when, save=True)
    scheduler._log(f"竞技场(drain)：下一场预约时间 {when.strftime('%m-%d %H:%M:%S')}")

def _pick(scheduler, paths) -> dict | None:
    """取 next_run 最早且已到点的任务（ALAS get_next_task 的简化版）。

    安全阀：育成/竞技场会消耗 TP/RP，如果它们的 next_run 是很久以前的残留
    （上次会话没跑完、或配置里留着的过期排期），**不自动执行**——清掉排期并
    记日志。否则重启后可能一声不响就花掉 15 TP。
    """
    now = _now()
    if now.hour == 4 and now.minute >= 55:
        # Reserve the reset boundary. Do not begin a new device operation
        # immediately before 05:00; an already active job finishes normally.
        resume_at = now.replace(hour=5, minute=5, second=0)
        changed = False
        with scheduler.lock:
            for pending in scheduler.config.get("tasks", []):
                due = _parse(pending.get("next_run"))
                if (not is_unverified_feature(pending['id']) and pending.get("enabled", True)
                        and due is not None and due < resume_at):
                    pending["next_run"] = _fmt(resume_at)
                    changed = True
            if changed:
                scheduler._save_config()
        if changed:
            scheduler._log("🌅 预留05:00跨日重启窗口：临近到期任务顺延至05:05")
        return None
    until = _parse(scheduler.config.get("maintenance_until"))
    if until is not None and now < until:
        return None
    if scheduler._daily_test is not None:
        task = scheduler.task("daily_race")
        due = _parse(task.get("next_run"))
        if task["enabled"] and not task.get("inflight") and due is not None and due <= now:
            return task
        return None
    cand = [
        t for t in scheduler.config["tasks"]
        if not is_unverified_feature(t['id']) and t.get("enabled", True) and (nxt := _parse(t.get("next_run"))) and nxt <= now
    ]
    check = scheduler._tour_check_row(now)
    if check['enabled'] and (due := _parse(check['next_run'])) and due <= now:
        cand.append(check)
    if not cand:
        return None
    cand.sort(key=lambda t: _parse(t["next_run"]))
    for t in cand:
        if t.get("inflight") and (scheduler._legend_name_task(t)
                or t["id"] == "story" and not scheduler._story_continuation_due(t, now)):
            continue
        # 育成的「等待结算」阶段不消耗资源，允许自动续跑（服务重启也能接上）
        resuming_settle = t["id"] == "train" and scheduler._train_phase(t) == "settle"
        if t["id"] == "train" and scheduler._train_settle_pending(t):
            continue
        if t["id"] == "arena":
            scheduler._sync_arena_day(t)      # 每日竞技场跨日复位（其他模式是空操作）
        # 消耗资源的任务：按红线判断能不能自动花（TP/RP 允许，宝石禁止）
        if t["id"] in ("train", "arena") and not resuming_settle and not scheduler._may_spend(t):
            with scheduler.lock:
                t["next_run"] = None
                scheduler._save_config()
            scheduler._log(
                f"⏸ 「{t['label']}」有排期但本次会话未确认（未勾选/未点名），已跳过（不擅自消耗资源）"
                f"；要跑请点该行「立即运行」",
                "warn",
            )
            continue
        if t["id"] not in ("train", "arena"):
            return t
        # 等结算的育成不消耗资源，晚到了也要接上——否则那局 15 TP 白花
        if t["id"] == "train" and scheduler._train_phase(t) == "settle":
            return t
        overdue = (now - _parse(t["next_run"])).total_seconds()
        if overdue <= 120:          # 2 分钟内到点：正常排期，照跑
            return t
        # 迟到了但仍属于同一个游戏日（比如 05:00 那次因为电脑关机错过，
        # 上午开机才补上）→ 直接补跑，不要作废那天的份额。
        hour = int(_num(scheduler.settings.get("refresh_hour")) or 5)
        if _game_day(_parse(t["next_run"]), hour) == _game_day(now, hour)                     and overdue <= 24 * 3600:
            scheduler._log(f"⏰ 「{t['label']}」今天这一轮迟到了 {int(overdue // 60)} 分钟，现在补跑")
            return t
        with scheduler.lock:
            t["next_run"] = None
            scheduler._save_config()
        scheduler._log(
            f"⚠️ 「{t['label']}」有一条过期排期（{int(overdue // 60)} 分钟前），"
            f"已作废以免误消耗资源；要跑请点该行「立即运行」",
            "warn",
        )
    return None

def _run_daily_report(scheduler, paths) -> str:
    """到点执行：不点游戏，只读资源生成汇总并推送。"""
    scheduler.current = {"id": DAILY_REPORT_ID, "label": DAILY_REPORT_LABEL, "entries": []}
    scheduler.current_started = now()
    scheduler.current_job_id = ""
    scheduler._log(f"▶ 执行：{DAILY_REPORT_LABEL}")
    text = ""
    try:
        text = scheduler.engine.daily_report()
    except Exception as exc:
        scheduler._log(f"❌ 每日资源汇总生成失败：{exc}", "error")
    finally:
        with scheduler.lock:
            scheduler.config["daily_report_next"] = _fmt(scheduler._next_daily_time())
            scheduler._save_config()
        scheduler.current = None
    if text:
        scheduler._log("✅ 完成：每日资源汇总")
        scheduler.notify("赛马娘助手 · 每日汇总", text)
    return text

def _call_delay(scheduler, paths, task: dict, call: dict) -> float:
    key = call.get("use_setting")
    if key:
        v = _num(scheduler.settings.get(key))
        if v is not None:
            return max(0.0, v)
    return max(0.0, _num(call.get("delay_minutes")) or 0.0)

def _tour_check_row(scheduler, paths, now):
    # The validated ledger, rather than a second mutable next_run, owns the reservation.
    proof = tour_reservation(paths.web / 'state', now=now.astimezone())
    due = datetime.fromisoformat(proof['next_check_at']) if proof['next_check_at'] else None
    local_due = due.astimezone().replace(tzinfo=None) if due else None
    if local_due is not None and local_due.microsecond:
        local_due = (local_due + timedelta(seconds=1)).replace(microsecond=0)
    retry = getattr(scheduler, '_tour_check_retry_at', None)
    effective = max(local_due, retry) if local_due and retry else local_due
    row = dict(proof, next_run=_fmt(effective), actual_end_at=proof['next_check_at'],
               runnable=False, blocked_reason='仅自动本地检查，设备执行仍未开放')
    if effective is not None:
        key = 'overdue' if effective <= now else 'in_seconds'
        row[key] = int(abs((effective - now).total_seconds()))
    return row

def _run_tour_check(scheduler, paths):
    # Called by the same scheduler worker, never through an engine/device pipeline.
    if scheduler.current is not None or not scheduler.engine.is_idle():
        return
    try:
        result = tour_advance_due(paths.web / 'state', now=now().astimezone())
        scheduler._tour_check_retry_at = None
        scheduler._log('巡演实际结束时间已到：仅更新本地待核验状态，未领取')
        return result
    except Exception as exc:
        scheduler._tour_check_retry_at = now() + timedelta(seconds=60)
        scheduler._log(f'巡演本地到时检查未通过，保留账本并延后检查：{exc}', 'warn')

def _daily_report_enabled(scheduler, paths) -> bool:
    return bool((scheduler.settings.get("notify") or {}).get("on_daily"))
