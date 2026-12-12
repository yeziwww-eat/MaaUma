"""结果落盘与失败计数：留档、育成状态机推进、结算未决保护。"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_WEB_DIR = str(_Path(__file__).resolve().parent)
if _WEB_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_DIR)

from datetime import datetime, timedelta
from sched_env import now
# `_now` 与 now 同一条转发链；局部变量也叫 now 的现场改用 `now = _now()`（见 sched_device）。
from sched_env import now as _now
import json, time
from daily_race_settle import cleanup_probe_frames
from sched_defs import TRAIN_SETTLE_ENTRIES, TRAIN_START_ENTRIES, TRAIN_TP_COST
from sched_timeline import _fmt, _game_day, _next_refresh, _num, _parse
from skill_buy import pt_from_blocks
from task_loading_monitor import cleanup_loading_frames
from train_settle_evidence import finish_pending_train, finish_reconnected_train

def _cleanup_debug_frames(scheduler, paths) -> None:
    """任务收尾清理调试画面帧：只删已结束且已有记录归档的，失败只报一行。

    调用点在 _finish 落盘之后，所以清理失败不影响任务结果；被记录点名引用的帧
    （超时/失去前台的 error.evidence）两个清理函数都不动。
    """
    try:
        from daily_race_settle import cleanup_probe_frames
        from task_loading_monitor import cleanup_loading_frames

        (probes_deleted, probes_kept), (loads_deleted, loads_kept) = (
            cleanup_probe_frames(paths.root), cleanup_loading_frames(paths.root))
    except Exception as exc:
        scheduler._log(f"调试画面帧清理未完成：{exc!r}", "warn")
        return
    if probes_deleted or loads_deleted:
        scheduler._log(f"已清理过期调试画面帧：结算轮询 {probes_deleted} 个、加载画面 {loads_deleted} 个；"
                       f"保留 {probes_kept + loads_kept} 个")

def _sync_train_day(scheduler, paths, task: dict) -> None:
    """跨过 05:00 就重置当日计数（防止服务停了几天后计数还停在上次）。"""
    hour = int(_num(scheduler.settings.get("refresh_hour")) or 5)
    day = _game_day(now(), hour)
    if task.get("quota_day") != day:
        task["quota_day"] = day
        task["done_today"] = 0

def _sync_day_if_needed(scheduler, paths, save: bool = True) -> None:
    """把「今日已做几次」对齐到当前游戏日。

    以前只有 `_after_train_success` 会调 `_sync_train_day`，
    于是「服务停了 / 那天没跑成」的情况下计数会永远停在旧值，
    过了 05:00 也不会归零 —— 界面上会显示「今日已完成」，实际一次没跑。
    """
    tr = scheduler.task("train")
    if not tr:
        return
    with scheduler.lock:
        before = (tr.get("quota_day"), tr.get("done_today"))
        scheduler._sync_train_day(tr)
        if save and (tr.get("quota_day"), tr.get("done_today")) != before:
            scheduler._save_config()

def _train_quota(scheduler, paths) -> int:
    return max(1, min(20, int(_num(scheduler.settings.get("train_count")) or 3)))

def _train_mode(scheduler, paths) -> str:
    mode = str(scheduler.settings.get("train_mode"))
    return mode if mode in ("once", "unlimited") else "daily"

def _train_refresh(scheduler, paths) -> datetime:
    hour = int(_num(scheduler.settings.get("refresh_hour")) or 5)
    return _next_refresh(now(), hour)

def _record_run(scheduler, paths, task: dict, ok: bool, dur: int = 0, reason: str = "", phase: str | None = None,
                *, settlement_address: str | None = None) -> None:
    """把这一局写进留档（_debug/runs.json）。

    留档只做记录、不碰设备也不花资源。结算时能拿到的 OCR 细节
    （评价分/粉丝数/因子）由结算脚本负责采集，这里先记下调度层面确定的字段，
    拿不到就留空 —— 绝不臆造数据。
    """
    try:
        import runs as _runs
    except Exception as exc:
        # 留档模块缺失不能影响主流程，但这一局的战绩就永远丢了，得留一行
        scheduler._log(f"⚠️ 留档模块 runs 导入失败，本局不记档：{type(exc).__name__}: {exc}", "warn")
        return
    try:
        now = _now()
        record_phase = phase or scheduler._train_phase(task)
        started = _parse(task.get("started_at")) if record_phase == "settle" else None
        # dur 是秒；以前直接当分钟写进留档，88 秒被记成 88 分钟。
        # Settlement execution time alone is not the duration of a run
        # whose original start time is unknown (for example, takeover).
        span = ((now - started).total_seconds() / 60.0) if started else None
        # 结算过程中 settle 脚本会把每屏 OCR 落盘（结算页只闪几秒，事后再抓不到），
        # 这里把它拼起来交给 runs.calibrate_from_ocr 提取评价分/粉丝/因子。
        extra = {}
        try:
            log = paths.root / "_debug" / "settle_ocr.jsonl"
            if record_phase == "settle" and log.exists() and (time.time() - log.stat().st_mtime) < 900:
                # 只取「履历/结果」那一帧：整局所有帧混在一起会把奖励页的
                # 杂数字也吸进来（实测 fans=1、rank=C 这种垃圾就是这么来的）。
                frames: list[dict] = []
                for lineno, line in enumerate(log.read_text(encoding="utf-8").splitlines(), 1):
                    try:
                        frames.append(json.loads(line))
                    except Exception as exc:
                        scheduler._log(f"⚠️ 结算 OCR 留档第 {lineno} 行不是 JSON，跳过该行"
                                  f"（评价分/粉丝会少这一帧）：{type(exc).__name__}: {exc}", "warn")
                # train_rank 才是带「評價分數/RANK/戰績」的那一屏（2026-11-02 01:46 查明：
                # 以前漏了它，所以留档里 rank/score 一直是空的）
                want = ("history", "result", "detail", "level", "train_rank")
                picked: list[dict] = []
                for fr in frames:
                    if str(fr.get("state") or "") in want:
                        picked.extend(fr.get("blocks") or [])
                if not picked and frames and all(not fr.get("state") for fr in frames):
                    # Only genuinely legacy unlabelled frames may use the fallback.
                    for fr in frames:
                        picked.extend(fr.get("blocks") or [])
                if picked:
                    extra = _runs.calibrate_from_ocr(picked)
                    # Identity comes from the history screen alone; pooling
                    # geometrically unrelated frames can pair noise with an outfit.
                    histories = [fr for fr in frames if fr.get("state") == "history"]
                    if histories:
                        identity = _runs.calibrate_from_ocr(histories[-1].get("blocks") or [])
                        extra["uma_name"] = identity.get("uma_name")
                        extra["outfit"] = identity.get("outfit")
                # Reward-page parser records this separately from lifetime fans.
                for fr in reversed(frames):
                    if fr.get("state") == "reward1_fans" and isinstance(fr.get("fans_gained"), int):
                        extra["fans_gained"] = fr["fans_gained"]
                        break
                # The history page carries pre-purchase skill Pt; preserve the
                # separately captured post-confirmation value under its own key.
                for fr in reversed(frames):
                    if str(fr.get("state") or "") != "skill_pt_remaining":
                        continue
                    from skill_buy import pt_from_blocks
                    remaining = pt_from_blocks(fr.get("blocks") or [])
                    if remaining is not None:
                        extra["skill_pt_remaining"] = remaining
                        break
        except Exception as exc:
            scheduler._log(f"⚠️ 结果提取失败（不影响留档本身）：{exc}", "warn")
        identity = {}
        if ok and record_phase == "settle" and task.get("tp_start_confirmed") is True and settlement_address:
            identity = {"owner": scheduler.current_job_id, "address": settlement_address}
        _runs.record({
            **identity,
            "started_at": task.get("started_at") if record_phase == "settle" else None,
            "settled_at": _fmt(now) if ok else None,
            "duration_min": round(span, 1) if span else None,
            "ok": bool(ok),
            "fail_reason": None if ok else (reason or None),
            # A takeover has no confirmed debit in this scheduler session.
            # Failed starts/settlements may also have spent TP before failure.
            "tp_spent": task.get("tp_cost", TRAIN_TP_COST) if ok and record_phase == "settle" and task.get("tp_start_confirmed") is True else None,
            "tp_spent_evidence": "confirmed_start" if ok and record_phase == "settle" and task.get("tp_start_confirmed") is True else "unknown",
            # Configuration selects the entry flow, not proof of the in-game scenario.
            "script": None,
            **{k: v for k, v in extra.items()
               if k in ("uma_name", "outfit", "rank", "level", "score", "record",
                        "fans", "fans_gained", "skill_pt", "skill_pt_remaining", "factors") and v not in (None, [], "")},
        })
    except Exception as exc:
        scheduler._log(f"⚠️ 留档写入失败：{exc}", "warn")

def _after_train_success(scheduler, paths, task: dict, dur: int, matched: int, *, resumed: bool = False,
                         settlement_address: str | None = None) -> None:
    """一次育成（开始或结算）成功后推进状态机。

    用户要的流程：
      育成开始 → 计时器延后 50 分钟 → 50 分钟后走结算 → 算完成 1 次
      → 还有次数就继续下一次；没有次数则：
         每日育成 → 排到次日 05:00（游戏数据刷新）
         单次育成 → 停用自己，等待下次手动选取
    """
    now = _now()
    phase = scheduler._train_phase(task)
    delay = max(1.0, _num(scheduler.settings.get("settle_delay")) or 50.0)
    quota = scheduler._train_quota()
    mode = scheduler._train_mode()

    with scheduler.lock:
        scheduler._sync_train_day(task)
        if phase == "start":
            # 开始成功：扣 TP、进入等待结算
            if not resumed:
                scheduler._consume(tp=task.get("tp_cost", TRAIN_TP_COST), why="启动一次育成")
            elif task.get("tp_start_confirmed") is True:
                # 接管，但上次那笔「确认已按下、结果未核实」的 TP 已由调用方补记：
                # 这里只不重复扣「另开一局」的那一笔，别让日志把人误导成没记账。
                scheduler._log("📒 接管已运行的育成；上次已确认未核实的那笔 TP 已补记，不重复扣另一局")
            else:
                scheduler._log("📒 接管已运行的育成，不重复扣记 TP")
            due = now + timedelta(minutes=delay)
            task["phase"] = "settle"
            task["settle_due"] = _fmt(due)
            # A resumed run began at an unknown earlier time; do not invent it.
            task["started_at"] = None if resumed else _fmt(now)
            task["tp_start_confirmed"] = not resumed
            scheduler._set_next_run(task["id"], due, save=False)
            scheduler._save_config()
            scheduler._log(
                f"🚀 育成已开始，{delay:g} 分钟后自动结算"
                f"（约 {due.strftime('%H:%M')}）· 今日进度 "
                f"{int(task.get('done_today') or 0)}/{quota}"
            )
            return

        # 结算成功：算完成 1 次
        task["done_today"] = int(task.get("done_today") or 0) + 1
        done = task["done_today"]
        task["phase"] = "start"
        task["settle_due"] = None
        finished_round = mode != "unlimited" and done >= quota
        recovery_only = task.get("settle_only") is True
        # The recovery guard protects only the pending settlement. Once the
        # result chain is verified, normal daily scheduling resumes.
        task["settle_only"] = False
        if not finished_round:
            task["next_run"] = _fmt(now)          # 立刻开始下一次
            task["user_armed"] = True
        elif mode == "daily":
            nxt = scheduler._train_refresh()
            task["next_run"] = _fmt(nxt)
            # 跑满后保留本游戏日的完成证据；只能在真正跨过刷新点时
            # 由 _sync_train_day 清零。提前清零会让同日「立即运行」绕过额度。
            # next_run 只是计划，不代表游戏日已改变。
            task["quota_day"] = _game_day(now,
                                          int(_num(scheduler.settings.get("refresh_hour")) or 5))
        else:
            task["next_run"] = None
            task["enabled"] = False
            task["phase"] = "idle"
        scheduler._save_config()

    scheduler._record_run(task, ok=True, dur=dur, phase=phase, settlement_address=settlement_address)
    scheduler._log(f"✅ 第 {done}/{quota} 次育成完成（{dur}s，{matched} 节点）")
    if recovery_only:
        scheduler._log("✅ 仅结算恢复已完成，已解除保护并恢复每日育成排程")
    m = scheduler._metrics()
    if finished_round:
        if mode == "daily":
            scheduler._log(
                f"🌙 今日育成已完成 {quota} 次，下次自动开始："
                f"{(task.get('next_run') or '')[:16]}（游戏数据刷新后）"
            )
        else:
            scheduler._log(f"🏁 单次育成已完成 {quota} 次，已自动停用（需要时再手动「立即运行」）")
        if scheduler.settings["notify"].get("on_success"):
            scheduler.notify(
                "🏁 育成完成" if mode == "once" else "🌙 今日育成完成",
                f"本次共完成 {quota} 次育成。\n"
                f"当前金币：{m.get('coin') or '-'}\n"
                f"当前宝石：{m.get('jewel') or '-'}\n"
                f"剩余 TP：{m.get('tp') or '-'}\n"
                + ("明天 05:00 后会自动继续。"
                   if mode == "daily" else "任务已停用，需要时手动启动。"),
            )
    else:
        if mode == "unlimited":
            scheduler._log(f"⏭ 无限育成：今日已完成 {done} 次，继续下一局；TP 不足时等待自然恢复")
            return
        nxt = scheduler._train_refresh()
        scheduler._log(
            f"⏭ 继续下一次育成（现在开始，约 {nxt.strftime('%H:%M')} 前跑完今日 {quota} 次）"
        )

def _train_phase(scheduler, paths, task: dict) -> str:
    """育成当前处于哪一段：start=要开始新的一局，settle=等待结算。"""
    return "settle" if str(task.get("phase")) == "settle" else "start"

def _train_settle_pending(scheduler, paths, task: dict) -> bool:
    return ("train_settle_binding" in task or scheduler._train_phase(task) == "settle"
            and (task.get("inflight") is True
                 or (task.get("last_result") or {}).get("status") == "connection_pending"))

def _pause_train_settlement(scheduler, paths, task: dict) -> None:
    task["inflight"] = True
    task["next_run"] = None
    task["consecutive_failures"] = max(int(task.get("consecutive_failures") or 0),
                                       int(task.get("max_retries") or 0) + 1)
    scheduler._log("⏸ 原育成结算未决，已暂停派发", "warn")

def _restore_pending_train_settlement(scheduler, paths) -> None:
    from train_settle_evidence import finish_pending_train

    with scheduler.lock:
        task = scheduler.task("train")
        if scheduler.current is not None or not task or "train_settle_binding" not in task:
            return
        resolved = dict(task)
        try:
            finish_pending_train(resolved, paths.root / "_debug", now().astimezone())
        except (OSError, KeyError, TypeError, ValueError, OverflowError) as exc:
            scheduler._log(f"育成冷启动保留原待核：{exc}", "warn")
            return
        scheduler._save_pending_train_outcome(task, resolved)

def _save_pending_train_outcome(scheduler, paths, task: dict, outcome: dict) -> None:
    """调用方持锁，原绑定随核验结果一次落盘。"""
    original = dict(task)
    task.clear()
    task.update(outcome)
    if not scheduler._save_config():
        task.clear()
        task.update(original)
        scheduler._log("育成核验结果保存失败，保留原待核", "warn")
    elif "train_settle_binding" in task:
        scheduler._log("育成重登后保留原待核绑定", "warn")
    else:
        scheduler._log(f"育成只读归档，保留原计数：{task['last_result']['settled_at']}")

def _finish_pending_train_callback(scheduler, paths, task: dict, last: dict) -> None:
    from train_settle_evidence import finish_reconnected_train

    scheduler.current = None
    outcome = dict(task)
    finish_reconnected_train(outcome, last, scheduler.current_job_id, scheduler.current_started, paths.root / "_debug")
    scheduler._save_pending_train_outcome(task, outcome)

def _train_entries(scheduler, paths, task: dict) -> list[str]:
    return list(TRAIN_SETTLE_ENTRIES if scheduler._train_phase(task) == "settle"
                else TRAIN_START_ENTRIES)
