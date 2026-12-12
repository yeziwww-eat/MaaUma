"""开关控制：启动 / 停止调度与重启后恢复。"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_WEB_DIR = str(_Path(__file__).resolve().parent)
if _WEB_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_DIR)

from datetime import timedelta
from sched_env import is_unverified_feature, now
import threading
from sched_timeline import _fmt, _next_refresh, _num, _parse

def start(scheduler, paths) -> bool:
    scheduler._sync_day_if_needed()          # 先把「今日已做几次」对齐到当前游戏日
    with scheduler.lock:
        scheduler._rearm_daily_report(log=False)
        scheduler.running = True
        scheduler.config["scheduler_enabled"] = True
        # 首次开启：把「从没排期过」的周期任务排到当前时间，否则用户打开总开关后
        # 什么都看不到（日志会是「0 个任务已排期」，像坏了一样）。
        # 只自动排「不会消耗游戏资源」的日常任务；育成/竞技场会花 TP/RP，
        # 需要用户自己点该行的「立即运行」或显式排期。
        seeded: list[str] = []
        waiting_spend: list[str] = []
        for t in scheduler.config["tasks"]:
            if is_unverified_feature(t['id']):
                continue
            if t["id"] == "nationwide_tour" and (t.get("tour_binding") is not None or t.get("inflight")):
                scheduler._restore_tour_task(t)
                continue
            if t["id"] == "train" and scheduler._train_settle_pending(t):
                scheduler._pause_train_settlement(t)
                continue
            if t.get("inflight"):
                # 剧情原未决不能由总开关核销，否则 run_now 可绕过停止后的防重。
                t["inflight"] = t["id"] == "story" or scheduler._legend_name_task(t)
                if t["id"] == "story":
                    scheduler._hold_story_continuation(t, save=False)
                t["next_run"] = None
                t["consecutive_failures"] = max(int(t.get("consecutive_failures") or 0), int(t.get("max_retries") or 0) + 1)
                scheduler._log(f"⏸ 「{t['label']}」上次执行中断，现场未确认，暂停等待检查", "warn")
            # 用户按下总开关就是点名：已勾选的消耗类任务在这里补一次授权。
            # stop() 撤销全部授权，而下面「已有排期 → continue」不重新排期，
            # 缺这步就是 dead end：勾着任务并排好期 → 停止 → 启动 → 到点被判
            # 未授权、排期被 _pick 清掉，排期一声不响地消失。
            if t.get("enabled", True) and t["id"] in ("train", "arena"):
                t["user_armed"] = True        # 用户点名：允许消耗资源
            if not t.get("enabled", True) or _parse(t.get("next_run")):
                continue
            retry_limit = 0 if t.get("id") == "arena" else int(t.get("max_retries") or 0)
            if int(t.get("consecutive_failures") or 0) > retry_limit:
                scheduler._log(f"⏸ 「{t['label']}」此前已因失败暂停，需手动重新排期", "warn")
                continue
            if t["id"] == "train" and scheduler._train_phase(t) == "settle":
                # 上次没结算完（关机/重启/失败了）：按 settle_due 接回去，
                # 过期的立刻补结算（结算不花资源，不能让那局 15 TP 白费）
                due = _parse(t.get("settle_due")) or now()
                t["next_run"] = _fmt(max(due, now() + timedelta(minutes=1)))
                seeded.append(t["label"] + "·结算")
                continue
            if t["id"] == "train" and t.get("settle_only"):
                waiting_spend.append(t["label"])
                continue
            if t["id"] == "train" and scheduler._may_spend(t):
                # 育成（花 TP，红线允许）：没有排期就自己接上——
                #   本游戏日还有份额 → 立刻跑；份额已用完 → 排到下一个 05:00。
                # 以前这里一律「等用户点立即运行」，导致「每日育成」永远不会自动跑。
                quota = scheduler._train_quota()
                hour = int(_num(scheduler.settings.get("refresh_hour")) or 5)
                if scheduler._train_mode() == "unlimited":
                    t["next_run"] = _fmt(now() + timedelta(seconds=30))
                    seeded.append(t["label"] + "（无限）")
                elif scheduler._train_mode() == "daily":
                    if int(t.get("done_today") or 0) < quota:
                        t["next_run"] = _fmt(now() + timedelta(seconds=30))
                        seeded.append(t["label"] + "（今日份额未跑完）")
                    else:
                        t["next_run"] = _fmt(_next_refresh(now(), hour))
                        seeded.append(t["label"] + "（排到下次刷新）")
                else:
                    waiting_spend.append(t["label"])
                continue
            if (_num(t.get("delay_after_success_minutes")) or 0) > 0:
                t["next_run"] = _fmt(now())
                seeded.append(t["label"])
            elif t["id"] in ("train", "arena"):
                waiting_spend.append(t["label"])
        scheduler._save_config()
        armed = sum(
            1 for t in scheduler.config["tasks"]
            if t.get("enabled", True) and _parse(t.get("next_run"))
        )
        if scheduler._daily_report_enabled() and scheduler._parse_daily_next():
            armed += 1
        scheduler._log(f"调度器启动（{armed} 个任务已排期）")
        if seeded:
            scheduler._log("已排入：" + "、".join(seeded) + "（到点自动执行）")
        if waiting_spend:
            quota = scheduler._train_quota()
            mode = "每日" if scheduler._train_mode() == "daily" else "单次"
            scheduler._log(
                "「" + "」「".join(waiting_spend) + "」会消耗 TP/RP，未自动排期："
                "点该行「立即运行」即可开始"
                + (f"（育成当前为「{mode}」模式，每轮 {quota} 次）" if "育成" in waiting_spend else ""),
                "warn",
            )
    scheduler._ensure_thread()
    return True

def stop(scheduler, paths) -> None:
    """停止调度：连同正在跑的任务一起停，并把界面上的「运行中」清掉。

    之前只把 running=False，调度线程退出循环时 current 没清理，
    界面就会一直显示「运行中 · 领取礼物」并继续计时 —— 看起来像没停掉。
    """
    with scheduler.lock:
        scheduler.running = False
        scheduler.config["scheduler_enabled"] = False
        rotation_cancel = getattr(scheduler, "_tour_rotation_cancel", None)
        if rotation_cancel is not None:
            rotation_cancel.set()
        cur = scheduler.current
        cur_id = cur["id"] if cur else None
        cur_label = cur["label"] if cur else ""
        scheduler.current = None
        scheduler.current_job_id = ""
        scheduler.current_legend_name = None
        scheduler._timeout_sent = False
        scheduler._idle_since = None
        story = scheduler.task("story")
        if story is not None:
            scheduler._hold_story_continuation(story, save=False)
        if cur_id:
            # 剧情停止不能抹掉原未决，否则重新启动会重复派发旧开播/跳过。
            cur["inflight"] = cur_id in ("story", "nationwide_tour") or scheduler._legend_name_task(cur)
            if cur_id == "train" and scheduler._train_phase(cur) == "settle":
                cur["inflight"] = True
            if cur_id in ("train", "arena"):
                cur["consecutive_failures"] = max(int(cur.get("consecutive_failures") or 0), int(cur.get("max_retries") or 0) + 1)
            # 中断的任务不自动重排：用户是主动停的，别过两分钟又自己跑起来
            scheduler._set_next_run(cur_id, None, save=False)
        # 停止 = 本轮结束，消耗资源的任务需要下次重新点名
        for t in scheduler.config["tasks"]:
            t["user_armed"] = False
    if cur_id:
        try:
            scheduler.engine.request_stop()
        except Exception:
            pass
    scheduler._save_config()
    scheduler._log("⏹ 调度器已停止" + (f"（已中断：{cur_label}）" if cur_label else ""))
    # 双保险：不等引擎自己收尾，立刻把运行态清掉
    try:
        scheduler.engine.clear_running_state()
    except Exception:
        pass

def restore_after_boot(scheduler, paths) -> bool:
    """Resume only a persisted enabled switch after the engine is ready.

    start() retains the existing inflight/failure guards: an uncertain paid
    operation stays paused rather than being replayed after a crash.
    """
    if scheduler.config.get("scheduler_enabled") is not True or not scheduler._engine_worker_ready():
        return False
    scheduler._log("🔄 服务重启后恢复已保存的调度开关与排期")
    scheduler._restore_pending_train_settlement()
    return scheduler.start()

def _ensure_running(scheduler, paths) -> None:
    with scheduler.lock:
        scheduler.running = True
        scheduler.config["scheduler_enabled"] = True
        scheduler._save_config()
    scheduler._ensure_thread()

def _ensure_thread(scheduler, paths) -> None:
    if scheduler.thread is None or not scheduler.thread.is_alive():
        scheduler.thread = threading.Thread(target=scheduler._loop, daemon=True)
        scheduler.thread.start()
