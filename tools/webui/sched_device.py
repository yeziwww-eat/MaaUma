"""设备与子进程生命周期：空闲释放、任务前拉起、跨日重启、主循环。"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_WEB_DIR = str(_Path(__file__).resolve().parent)
if _WEB_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_DIR)

from datetime import datetime, timedelta
from sched_env import now
# `_now` 是 now 的同一条转发链，专给「局部变量也叫 now」的现场用：
# `now = now()` 会自己成 UnboundLocalError，`now = _now()` 才拿到真值又照样能被 patch。
from sched_env import now as _now
import subprocess, sys, time
from device_lease import DeviceBusy, DeviceLease
from sched_timeline import _fmt, _parse

NO_WINDOW = 0x08000000          # 子进程不弹黑框

def _idle_policy(scheduler, paths) -> str:
    v = str(scheduler.settings.get("idle_power") or "keep")
    return v if v in ("keep", "quit_game", "quit_vm") else "keep"

def _maybe_release_idle(scheduler, paths) -> None:
    """空闲超过 IDLE_RELEASE_SEC 就按策略关游戏/关模拟器。"""
    # A paused stateful task may have spent resources and left an
    # inspectable game screen. Preserve it until explicitly rescheduled.
    with scheduler.lock:
        uncertain = any(t.get("id") in ("train", "arena") and not t.get("next_run")
                        and (t.get("inflight") or int(t.get("consecutive_failures") or 0) > 0)
                        for t in scheduler.config.get("tasks", []))
    if uncertain:
        scheduler._idle_since = None
        return
    policy = scheduler._idle_policy()
    if policy == "keep":
        scheduler._idle_since = None
        return
    now = time.time()
    if scheduler._idle_since is None:
        scheduler._idle_since = now
        return
    if now - scheduler._idle_since < scheduler.IDLE_RELEASE_SEC:
        return
    if getattr(scheduler, "_released", False):
        return
    try:
        with DeviceLease():
            # 还有未来的任务 → 到点会重新拉起；没有任务 → 也可以放心关
            what = "模拟器 + 游戏" if policy == "quit_vm" else "游戏"
            scheduler._log(f"💤 空闲 {scheduler.IDLE_RELEASE_SEC // 60} 分钟，按设置释放资源：退出{what}")
            act = "quit_vm" if policy == "quit_vm" else "quit_game"
            proc = subprocess.run(
                [sys.executable, "-u", str(paths.root / "tools" / "power.py"), act],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=180, creationflags=NO_WINDOW,
            )
            for line in (proc.stdout or "").splitlines():
                if line.strip():
                    scheduler._log(line.strip())
            if proc.returncode != 0:
                raise RuntimeError(f"退出失败，退出码 {proc.returncode}")
            scheduler._released = True
            scheduler._idle_since = None
    except DeviceBusy:
        scheduler._idle_since = None
        scheduler._log("⏸ 设备被占用，暂缓空闲关机并重新计时", "warn")
    except Exception as exc:
        scheduler._idle_since = None
        scheduler._log(f"⚠️ 释放资源失败：{exc}", "warn")

def _ensure_awake(scheduler, paths) -> bool:
    """任务开始前确保模拟器 + 游戏都在（空闲时可能已被关掉）。"""
    try:
        with DeviceLease():
            try:
                st = subprocess.run(
                    [sys.executable, "-u", str(paths.root / "tools" / "power.py"), "status"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=120, creationflags=NO_WINDOW,
                )
                text = st.stdout or ""
            except Exception:
                text = ""
            vm_ok = "模拟器进程: 运行中" in text
            adb_ok = "ADB:        可连" in text
            if vm_ok and adb_ok:
                scheduler._released = False
                return True
            scheduler._log("⏰ 任务到点，正在拉起模拟器…")
            try:
                proc = subprocess.run(
                    [sys.executable, "-u", str(paths.root / "tools" / "power.py"), "ensure_vm"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=300, creationflags=NO_WINDOW,
                )
                for line in (proc.stdout or "").splitlines():
                    if line.strip():
                        scheduler._log(line.strip())
                ok = proc.returncode == 0
            except Exception as exc:
                scheduler._log(f"❌ 拉起模拟器失败：{exc}", "error")
                ok = False
            if ok:
                scheduler._released = False
            return ok
    except DeviceBusy:
        scheduler._log("⏸ 设备被占用，暂缓唤醒模拟器", "warn")
        return False

def _crossday_restart_pending(scheduler, paths, now: datetime | None = None) -> bool:
    now = now or _now()
    day = now.strftime("%Y-%m-%d")
    if now.hour < 5 or scheduler.config.get("crossday_restart_day") == day:
        return False
    return True

def _run_crossday_restart(scheduler, paths) -> bool:
    """Restart the game once after 05:00; defer due jobs by five minutes.

    Called only at a serialized idle boundary, never while an engine task is
    using the device. A pending training settlement is preserved and requeued.
    """
    now = _now()
    if not scheduler._crossday_restart_pending(now):
        return False
    retry_at = _parse(scheduler.config.get("crossday_restart_retry_at"))
    if retry_at is not None and now < retry_at:
        return True
    day = now.strftime("%Y-%m-%d")
    scheduler._log("🌅 跨日维护：暂停到期任务，重启游戏以刷新05:00会话")
    try:
        with DeviceLease():
            quit_proc = subprocess.run(
                [sys.executable, "-u", str(paths.root / "tools" / "power.py"), "quit_game"],
                capture_output=True, text=True, encoding="utf-8", timeout=45, creationflags=NO_WINDOW,
            )
            for line in (quit_proc.stdout or "").splitlines():
                if line.strip():
                    scheduler._log(line.strip())
            if quit_proc.returncode != 0:
                raise RuntimeError(f"关闭游戏失败，退出码 {quit_proc.returncode}")
            start_proc = subprocess.run(
                [sys.executable, "-u", str(paths.root / "tools" / "power.py"), "ensure", "--timeout", "240"],
                capture_output=True, text=True, encoding="utf-8", timeout=300, creationflags=NO_WINDOW,
            )
            for line in (start_proc.stdout or "").splitlines():
                if line.strip():
                    scheduler._log(line.strip())
            if start_proc.returncode != 0:
                raise RuntimeError(f"启动游戏并确认主页失败，退出码 {start_proc.returncode}")
    except Exception as exc:
        with scheduler.lock:
            scheduler.config["crossday_restart_retry_at"] = _fmt(_now() + timedelta(minutes=10))
            scheduler._save_config()
        scheduler._log(f"❌ 05:00跨日重启未完成，10分钟后重试：{exc}", "error")
        return True

    with scheduler.lock:
        scheduler.config["crossday_restart_day"] = day
        scheduler.config["crossday_restart_retry_at"] = None
        resume_at = _now() + timedelta(minutes=5)
        for task in scheduler.config.get("tasks", []):
            if not task.get("enabled", True):
                continue
            due = _parse(task.get("next_run"))
            is_pending_settlement = task.get("id") == "train" and scheduler._train_phase(task) == "settle"
            if is_pending_settlement and due is None:
                task["next_run"] = _fmt(resume_at)
                task["consecutive_failures"] = 0
            elif due is not None and due < resume_at:
                task["next_run"] = _fmt(resume_at)
        scheduler._save_config()
    scheduler._log("✅ 05:00跨日重启完成；到期任务已顺延5分钟，育成结算状态保留")
    return True

def _engine_worker_ready(scheduler, paths) -> bool:
    worker = getattr(scheduler.engine, "worker", None)
    return worker is None or worker.is_alive()

def _loop(scheduler, paths) -> None:
    while scheduler.running:
        try:
            if not scheduler._engine_worker_ready():
                with scheduler.lock:
                    scheduler.running = False
                    # A dead worker cannot prove whether its current action
                    # was dispatched. Preserve the durable uncertainty so
                    # start() pauses it instead of authorizing a fresh run.
                    if scheduler.current is not None:
                        scheduler.current["inflight"] = True
                    scheduler.current = None
                    scheduler.current_job_id = ""
                    scheduler._idle_since = None
                    scheduler._timeout_sent = False
                    saved = scheduler._save_config()
                scheduler._log("❌ 引擎工作线程不可用，已停止调度并保留执行未决标记与排期；恢复服务后先核实现场", "error")
                if saved is False:
                    scheduler._log("❌ 无法保存工作线程退出状态，当前进程已停调度；恢复服务前须核对磁盘记录与现场", "error")
                break
            if time.time() - getattr(scheduler, "_last_day_sync", 0) >= 30:
                scheduler._last_day_sync = time.time()
                scheduler._sync_day_if_needed()
            if scheduler.current is None and scheduler.engine.is_idle():
                # One serialized post-reset game restart per local day. Any
                # running task is allowed to finish its current attempt; no
                # queued task starts ahead of this maintenance boundary.
                if scheduler._run_crossday_restart():
                    time.sleep(1.0)
                    continue
                if scheduler._daily_due():
                    scheduler._run_daily_report()
                    continue
                task = scheduler._pick()
                if task:
                    scheduler._run_task(task)
                    continue
                # 没有到点任务 → 空闲：按策略释放资源（减少模拟器/游戏占用）
                scheduler._maybe_release_idle()
            if scheduler.current is not None:
                if scheduler.engine.is_idle():
                    last = scheduler.engine.last_result() or {}
                    if last.get("job_id") and last.get("job_id") == scheduler.current_job_id:
                        scheduler._finish(last)
                        scheduler._idle_since = None
                        continue
                    # 引擎空闲却拿不到本次 job 的结果（可能被手动任务覆盖）
                    if scheduler._idle_since is None:
                        scheduler._idle_since = time.time()
                    elif time.time() - scheduler._idle_since > 10:
                        scheduler._idle_since = None
                        scheduler._log("⚠️ 未拿到本次任务结果，执行结果不确定，暂停等待检查", "warn")
                        with scheduler.lock:
                            task = scheduler.current
                            task["consecutive_failures"] = max(int(task.get("consecutive_failures") or 0), int(task.get("max_retries") or 0) + 1)
                            scheduler._set_next_run(task["id"], None, save=True)
                            scheduler.current = None
                        continue
                else:
                    scheduler._idle_since = None
                # 超时保护：超过 task.timeout 请求中止，让任务尽快收尾
                if not scheduler._timeout_sent and scheduler.current_started:
                    loading = scheduler.engine.loading_snapshot()
                    elapsed = ((now() - scheduler.current_started).total_seconds()
                               - loading["paused_seconds"])
                    task_timeout = int(scheduler.current.get("timeout", 600))
                    if scheduler.current.get("id") == "train" and scheduler._train_phase(scheduler.current) == "settle":
                        task_timeout = max(task_timeout, 1800)
                    if not loading["loading"] and loading["error"] is None and elapsed > task_timeout:
                        scheduler._timeout_sent = True
                        scheduler._log(f"⏱ 「{scheduler.current['label']}」超过 "
                                  f"{task_timeout}s 未完成，交原任务检查连线状态", "warn")
                        try:
                            scheduler.engine.request_task_timeout(scheduler.current_job_id)
                        except Exception:
                            pass
            time.sleep(1.0)
        except Exception as exc:
            scheduler._log(f"调度器异常：{exc}", "error")
            time.sleep(2)

def _device_just_lost(scheduler, paths, window: float = 60.0) -> bool:
    """最近 window 秒内是不是刚发生过设备断开（用于区分断线和真失败）。"""
    t = getattr(scheduler.engine, "device_lost_at", 0.0) or 0.0
    return bool(t) and (time.time() - t) <= window
