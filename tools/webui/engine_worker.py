"""引擎 Worker：单线程任务队列消费、流水线停顿检查、单个作业执行。"""

from __future__ import annotations

import collections
import json
import os
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from . import _shared
from .runtime_support import (clear_device_cache)
from device import load_runtime_config, resolve_mumu_address
from feature_runtime import is_unverified_feature
from game_maintenance import GameMaintenance
from task_loading_monitor import (GameLoadingCancelled, GameForegroundLost,
                                  GameCheckpointFailed, CHECKPOINT_FAILED_RC)
from game_loading import GameLoadingTimeout

_s = _shared.SRV





class _EngineWorker:
    def _worker_loop(self) -> None:
        while not self._shutdown.is_set():
            job = self.task_queue.get()
            if job is None or self._shutdown.is_set():
                # 关停后连队列里已有的作业也不得开工：只记账，不执行。
                self.task_queue.task_done()
                break
            job_id = job.get("id") or ""
            tasks = job.get("tasks") or []
            script = job.get("script") or []
            pre = job["pre"]
            source = job.get("source") or ""
            results: list[tuple[str, bool]] = []
            matched = 0
            script_rc = None
            train_context = {}
            legend_name = job.get("legend_name")
            shop_preview = job.get("shop_preview")
            story_open = job.get("story_open")
            _training_start = False
            t_job = time.time()
            try:
                _s.set_state(status="running", queue=tasks, last_error=None)
                self._check_script_feature(script)
                prior = getattr(self, "_device_lease", None)
                if prior is not None:
                    if self._script_running():
                        raise RuntimeError("原脚本尚未退出，设备锁保持占用")
                    prior.release()
                    self._device_lease = None
                # R9-A6：出队检查（``job is None or self._shutdown.is_set()``）到
                # 这里之间还有一个窗口。关停可能在窗口里被置上，于是作业照样拿下
                # 设备锁并启动监控，等于「已经收尾」之后设备才被真正开工。
                # 复核与 ``mark_shutdown`` 共用 ``STATE_LOCK``；但取锁本身不能放在
                # 锁里：会话借用会在 interlock 上阻塞，而借用方也要 STATE_LOCK，
                # 那是反向锁序。所以取锁后再复核一次，看到关停就把锁退回去。
                with _s.STATE_LOCK:
                    if self._shutdown_marked or self._shutdown.is_set():
                        raise _s._ShutdownRevoked("pre-lease")
                lease = _s.DeviceLease().acquire()
                with _s.STATE_LOCK:
                    if self._shutdown_marked or self._shutdown.is_set():
                        lease.release()
                        raise _s._ShutdownRevoked("lease-rolled-back")
                    self._device_lease = lease
                if shop_preview is not None:
                    from shop_preview_worker import run_preview_job

                    receipt = run_preview_job(
                        self, job, lease=lease, gate=is_unverified_feature,
                        state_dir=_s.WEB_DIR / "state", config_path=_s.CFG_FILE,
                        hooks=getattr(self, "shop_preview_hooks", None))
                    train_context["shop_preview_receipt"] = receipt
                    results.append(("shop_preview", receipt.get("status") == "prepared"))
                elif legend_name is not None:
                    from legend_name_engine import run_name_job

                    script_rc, receipt = run_name_job(self, job, root=_s.ROOT, stop_lock=_s.STATE_LOCK,
                        resolve_address=resolve_mumu_address, read_config=load_runtime_config,
                        gate=is_unverified_feature)
                    train_context["legend_name_receipt"] = receipt
                    results.append(("legend_run", False))
                elif story_open is not None:
                    from story_open_engine import admit_story_open_job, run_story_open_job

                    # 动设备之前的准入：作业号绑父许可、持久目标严格校验都在这里做。
                    # 许可过期/撤销、错作业号、无效持久目标一律在这里拒绝 ——
                    # 下面的 ensure_game 与 run_story_open_job 一次都不会被调用。
                    # 同进程原请求只在准入这一段有效期；准入已用它重建过请求。
                    try:
                        admitted, receipt = admit_story_open_job(
                            self, job, state_dir=_s.ROOT / "tools/webui/state",
                            gate=is_unverified_feature)
                        if admitted:
                            # 与旧的 story_run.py 子进程入口同一前置：剧情脚本本来就不强制回主页。
                            if not self.ensure_game(need_home=False):
                                if self.stop_flag.is_set():
                                    raise _s._Stopped()
                                raise RuntimeError("游戏启动或页面预检未通过，已保留现场；请查看前面的识别日志")
                            script_rc, job_receipt = run_story_open_job(
                                self, job, root=_s.ROOT, state_dir=_s.ROOT / "tools/webui/state",
                                stop_lock=_s.STATE_LOCK, gate=is_unverified_feature,
                                settings_path=_s.ROOT / "tools/webui/scheduler.json")
                            # 准入已核的作业号与持久目标一并留在同一份回执里，便于事后对账。
                            receipt.update(job_receipt)
                        else:
                            # 零设备：准入拒绝照常落回执，租约仍由 worker 收尾释放。
                            script_rc = 2
                        train_context["story_open_receipt"] = receipt
                        results.append(("story_run", script_rc == 0))
                    finally:
                        # 一个作业一张票：离开该分支（含准入拒绝与异常）即失效。
                        self.current_story_request = None
                else:
                    self._start_loading(job_id or uuid.uuid4().hex)
                    if script and Path(str(script[0])).name == "train_settle.py":
                        train_context["train_settle_address"] = self._loading_monitor._address
                    # 任务前先确保游戏可用，否则后面全是无效识别（实测会卡到超时）
                    # 育成结算脚本本身就要处理非主页画面，不能强制先回主页
                    _need_home = not any(Path(str(a)).name in ("train_settle.py", "daily_race_run.py", "legend_run.py", "shop_run.py", "tour_run.py", "story_run.py") for a in script)
                    _training_start = any(Path(str(a)).name == "train_start.py" for a in script)
                    if not self.ensure_game(need_home=_need_home, training_start=_training_start):
                        if self.stop_flag.is_set():
                            raise _s._Stopped()
                        raise RuntimeError("游戏启动或页面预检未通过，已保留现场；请查看前面的识别日志")
                    if self.stop_flag.is_set():
                        raise _s._Stopped()
                    if script:
                        # Skill purchasing can exceed the generic ten-minute budget.
                        # The scheduler separately enforces a bounded task timeout.
                        script_timeout = 1500.0 if any(Path(str(a)).name == 'train_settle.py' for a in script) else 600.0
                        rc = self.run_script(script, timeout=script_timeout)
                        script_rc = rc
                        # rc 6 = 育成已经在后台跑，本次只是接管（不重复扣 TP）。
                        # 调度器（scheduler.py:3951）按成功处理，汇总也要一致，否则
                        # STATE["last"].ok 会判假、还平白打出「未匹配到目标节点」。
                        script_ok = rc == 0 or (rc == 6 and _training_start)
                        results.append((Path(str(script[0])).stem, script_ok))
                        # 这里不提前置 idle：等下面统一写 last 结果，
                        # 否则前端会先看到「空闲」再看到结果，状态闪一下
                # 调度任务由自身的 task.timeout 发起同任务检查。
                pipeline_options = {"watch_stall": False} if source.startswith("调度:") else {}
                for name in tasks:
                    if self.stop_flag.is_set():
                        break
                    if pre:
                        self._run_one("回到主页面", silent_nodes=True, count_nodes=False, **pipeline_options)
                        if self.stop_flag.is_set():
                            break
                    ok = self._run_one(name, **pipeline_options)
                    results.append((name, ok))
                    matched += self._last_node_count
                    self.read_metrics()
                # 「没东西可领」这类任务没匹配到节点属正常收尾，不中断后续任务
                failed = [n for n, ok in results if not ok]
                if failed and not self.stop_flag.is_set():
                    _s.emit("log", text="ℹ️ 以下任务未匹配到目标节点（可能无事可做）：" + "、".join(failed))
                overall_ok = bool(results) and all(ok for _, ok in results)
                with _s.STATE_LOCK:
                    _s.STATE["last"] = {
                        "job_id": job_id,
                        "entry": tasks[-1] if tasks else "",
                        "tasks": list(tasks),
                        "ok": overall_ok,
                        "matched": matched,
                        "stopped": self.stop_flag.is_set(),
                        "source": source,
                        "ts": time.time(),
                        "duration": time.time() - t_job,
                        "script_rc": script_rc,
                        **train_context,
                        "train_tp_cost": getattr(self, "_script_train_tp_cost", None) if _training_start else None,
                    }
                if self.stop_flag.is_set():
                    # 用户按了停止：安静收尾，不报异常、不记成失败
                    _s.emit("log", text="⏹ 任务已中止")
                _s.set_state(status="idle", current=None, queue=[])
            except _s._ShutdownRevoked as revoked_here:
                # 关停正好落在「出队检查之后、开始设备访问之前」：作业整份撤销，
                # 设备锁没有留存、监控没有启、设备访问次数必须为 0；队列在 finally 里结算。
                self._note_revoked_job(job, source, t_job, str(revoked_here) or "pre-lease")
                _s.set_state(status="idle", current=None, queue=[])
            except GameMaintenance:
                with _s.STATE_LOCK:
                    _s.STATE["last"] = {
                        "job_id": job_id, "tasks": list(tasks), "ok": False,
                        "matched": 0, "stopped": self.stop_flag.is_set(),
                        "source": source, "ts": time.time(), "maintenance": True,
                        "duration": time.time() - t_job,
                    }
                _s.set_state(status="idle", current=None, queue=[])
            except (GameLoadingTimeout, GameForegroundLost, GameCheckpointFailed) as exc:
                phase = getattr(exc, "error_phase", "loading_timeout")
                rc = {"game_exit": _s.GAME_EXIT_RC, "checkpoint_failed": CHECKPOINT_FAILED_RC, "connection_pending": 79}.get(phase, _s.LOADING_TIMEOUT_RC)
                recovery_error = None
                try:
                    self._recover_loading_timeout(exc)
                except GameCheckpointFailed as connection:
                    phase, rc, recovery_error = connection.error_phase, 79, str(connection)
                except GameMaintenance:
                    recovery_error = "游戏维护，恢复已停止"
                except Exception as recovery_exc:
                    traceback.print_exc()
                    recovery_error = str(recovery_exc)
                with _s.STATE_LOCK:
                    _s.STATE["last"] = {"job_id": job_id, "tasks": list(tasks), "ok": False,
                                     **train_context, "script_rc": rc, "error_phase": phase,
                                     "error": str(exc), "recovery_error": recovery_error,
                                     "stopped": self.stop_flag.is_set(), "source": source,
                                     "ts": time.time(), "duration": time.time() - t_job,
                                     "paused_seconds": self._loading_last["paused_seconds"]}
                _s.set_state(status="idle" if recovery_error is None else "error",
                          last_error=recovery_error or str(exc), current=None, queue=[])
            except (_s._Stopped, GameLoadingCancelled):
                with _s.STATE_LOCK:
                    _s.STATE["last"] = {
                        "job_id": job_id,
                        "entry": tasks[-1] if tasks else "", "tasks": list(tasks),
                        "ok": False, "matched": matched, "stopped": True,
                        "source": source, "ts": time.time(),
                        "duration": time.time() - t_job,
                    }
                _s.emit("log", text="⏹ 任务已中止")
                _s.set_state(status="idle", current=None, queue=[])
            except Exception as exc:
                traceback.print_exc()
                with _s.STATE_LOCK:
                    _s.STATE["last"] = {
                        "job_id": job_id,
                        "entry": tasks[-1] if tasks else "", "tasks": list(tasks),
                        "ok": False, "matched": matched, "stopped": self.stop_flag.is_set(),
                        "source": source, "ts": time.time(),
                        "duration": time.time() - t_job, "error": str(exc),
                    }
                _s.set_state(status="error", last_error=str(exc), current=None, queue=[])
                _s.emit("log", text=f"❌ 任务异常：{exc}")
            finally:
                lease = getattr(self, "_device_lease", None)
                if lease is not None:
                    if self._script_running():
                        _s.emit("log", text="❌ 无法确认脚本已退出，保留设备锁并拒绝后续任务")
                    else:
                        self._stop_maa()
                        if legend_name is None or self._loading_monitor is not None:
                            self._close_loading()
                            with _s.STATE_LOCK:
                                if _s.STATE["last"] is not None:
                                    _s.STATE["last"]["paused_seconds"] = self._loading_last["paused_seconds"]
                        session = (getattr(self, "_catalog_session", None)
                                   if legend_name is not None or story_open is not None else None)
                        if session is not None:
                            session.close()
                            self._catalog_session = None
                            self._catalog_owner = None
                        lease.release()
                        self._device_lease = None
                with _s.STATE_LOCK:
                    self.task_queue.task_done()

        # R9-A6：作业在途时投进来的哨兵没人会再取走（循环条件已见停止标记），
        # 留着会让 ``task_queue.join()`` 永久挂住。Worker 在自己的退出路径上结算。
        self._leftover_dropped = self._discard_leftover_sentinels()

    def _check_pipeline_stall(self, job, progress, paused):
        import tempfile
        from connection_recovery import return_button
        from task_loading_monitor import GameConnectionPending

        self._check_loading()
        if job.done or self._maa_job is not job:
            return
        nav = self._loading_monitor._nav
        observed = time.monotonic()
        try:
            # 只有一张待核帧：直接落 %TEMP% 根 + uuid4 唯一名，finally 只 unlink。
            frame = Path(tempfile.gettempdir()) / f"uma-pipeline-stall-{uuid.uuid4().hex}.png"
            try:
                if nav.shot(str(frame)) is not True or return_button(frame, nav.ocr_saved_frame) is None:
                    return
            finally:
                frame.unlink(missing_ok=True)
            current = job.get()
            if current is None or current.node_id_list != progress[0]:
                return
            nodes = current.nodes
            if (nodes[-1].completed if nodes else None) != progress[1]:
                return
        except Exception as exc:
            # 截图、严格识别或节点读取失败都不足以中止仍在运行的节点。
            _s.emit("log", text=f"手动任务断线检查未能确认弹窗：{exc}")
            return

        self._check_loading()
        snapshot = self.loading_snapshot()
        if (snapshot["observation"] != "clear" or snapshot["paused_seconds"] != paused
                or time.monotonic() - observed >= 30 or self._maa_job is not job or job.done):
            return
        self._stop_maa()
        self._check_loading()
        if job.succeeded:
            return
        self._recover_stalled_connection()
        raise GameConnectionPending("原执行器已停止，复查时弹窗已变化；保留原任务待核")

    def _run_one(self, name: str, silent_nodes: bool = False, count_nodes: bool = True,
                 *, watch_stall: bool = True) -> bool:
        _s.set_state(current=name)
        _s.emit("log", text=f"▶ 开始：{name}")
        t0 = time.perf_counter()
        try:
            self._wait_loading_ready()
            job = self.tasker.post_task(name)
            self._maa_job = job
        except (GameLoadingTimeout, GameLoadingCancelled, GameForegroundLost):
            raise
        except Exception as exc:
            _s.emit("log", text=f"❌ 无法启动 {name}：{exc}")
            return False

        # 边跑边把完成的节点推给前端
        # 注意：job.get() 每次都会调 MaaTaskerGetTaskDetail。设备一旦断开（模拟器被关掉），
        # 它会每秒刷几十条 ERR 日志并白耗 CPU，所以这里降频轮询 + 断线立刻停手。
        seen = 0
        last_poll = 0.0
        last_check = 0.0
        dead = False
        if watch_stall:
            budget = self._loading_monitor._timeout
            progress = ([], None)
            last_paused = self.loading_snapshot()["paused_seconds"]
            next_probe = time.monotonic() + budget
        while not job.done:
            self._check_loading()
            self._check_task_timeout()
            if self.stop_flag.is_set() and not self._stopping_pushed():
                self.tasker.post_stop()
            time.sleep(0.15)
            now = time.monotonic()
            # 每 2 秒确认一次设备还在（很轻的 adb get-state）
            if now - last_check >= 2.0:
                last_check = now
                if not self.device_ok():
                    dead = True
                    break
            if now - last_poll < 0.9:      # 0.9 秒查一次节点：0.4 秒纯属抢 MaaFW 的锁，
                continue                   # 推 SSE 的观感差别很小，断线另有 2 秒的 device_ok 兜底
            last_poll = now
            try:
                td = job.get()
            except Exception:
                continue
            nodes = getattr(td, "nodes", []) or []
            for node in nodes[seen:]:
                r = getattr(node, "recognition", None)
                box = getattr(r, "box", None) if r else None
                if not silent_nodes:
                    _s.emit("node", task=name, node=node.name,
                         box=[box.x, box.y, box.w, box.h] if box else None)
            seen = len(nodes)
            if watch_stall and td is not None:
                snapshot = self.loading_snapshot()
                current = (td.node_id_list, nodes[-1].completed if nodes else None)
                paused = snapshot["paused_seconds"]
                if current != progress or snapshot["observation"] != "clear" or paused != last_paused:
                    next_probe = now + budget
                elif now >= next_probe:
                    self._check_pipeline_stall(job, current, paused)
                    # 首次等待完整停滞窗口，之后每分钟至多取一次独立帧。
                    next_probe = time.monotonic() + 60
                progress, last_paused = current, paused

        if dead:
            # 设备已经没了：不再调 tasker（否则就是无休止的 ERR 刷屏还白耗 CPU），直接判失败
            try:
                self.tasker.post_stop()
            except Exception:
                pass
            self._last_node_count = seen
            self.device_lost_at = time.time()
            clear_device_cache()      # 断线后实例地址可能变，下次体检重新解析
            _s.emit("log", text=f"📵 模拟器/设备已断开，中止「{name}」（已识别 {seen} 个节点）")
            return False

        self._check_loading()
        self._maa_job = None
        td = job.get()
        dt = time.perf_counter() - t0
        nodes = getattr(td, "nodes", []) or []
        for node in nodes[seen:]:
            r = getattr(node, "recognition", None)
            box = getattr(r, "box", None) if r else None
            if not silent_nodes:
                _s.emit("node", task=name, node=node.name,
                     box=[box.x, box.y, box.w, box.h] if box else None)
        with _s.STATE_LOCK:
            _s.STATE["nodes"] = [n.name for n in nodes]
        self._last_node_count = len(nodes)
        ok = job.succeeded
        if ok:
            _s.emit("log", text=f"✅ 完成：{name}（{dt:.1f}s，{len(nodes)} 节点）")
        else:
            self._recover_stalled_connection()
            _s.emit("log", text=f"⚠️ 未完成：{name}（{dt:.1f}s，{len(nodes)} 节点）")
        return ok

