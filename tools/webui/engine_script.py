"""引擎子脚本：确保游戏在前台、子脚本运行与退出码收口、各业务脚本入队。"""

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
from .runtime_support import (clear_device_cache, _hidden)
from feature_runtime import is_unverified_feature
from game_maintenance import GameMaintenance, MAINTENANCE_RC
from task_loading_monitor import (GameLoadingCancelled, GameForegroundLost,
                                  GameCheckpointFailed, CHECKPOINT_FAILED_RC)
from game_loading import GameLoadingTimeout

_s = _shared.SRV





class _EngineScript:
    def ensure_game(self, wait: float = 300.0, need_home: bool = True, training_start: bool = False) -> bool:
        if self.stop_flag.is_set():
            return False
        argv = [str(_s.ROOT / "tools" / "restart_game.py"), "--timeout", str(int(wait + 600))]
        if not need_home:
            argv.append("--preserve-settlement")
        if training_start:
            argv.append("--preserve-training-start")
        rc = self._run_script_process(argv, timeout=wait + 120)
        if rc == MAINTENANCE_RC:
            raise GameMaintenance
        self._alive_checked_at = 0.0
        self._alive_cache_sec = _s._DEVICE_CACHE_MAX
        clear_device_cache()      # 重启游戏会重连实例，地址重新解析一遍
        if rc == 0:
            _s.emit("log", text="✅ 游戏已就绪（主页）")
            self.sync_resources_from_screen()
        return rc == 0

    def run_script(self, argv: list[str], timeout: float = 600.0) -> int:
        self._check_script_feature(argv)
        if self.stop_flag.is_set() or self._script_running():
            return -1
        if (self._loading_owner == threading.get_ident()
                and getattr(self, "_tour_rotation_owner", None) is None):
            return self._run_script_process(argv, timeout)
        with _s.STATE_LOCK:
            if (self._loading_monitor is not None or self.task_queue.unfinished_tasks
                    or getattr(self, "_tour_rotation_owner", None) is not None):
                return -1
            lease = _s.DeviceLease().acquire()
            self._device_lease = lease
        try:
            self._start_loading(uuid.uuid4().hex)
            return self._run_script_process(argv, timeout)
        except GameLoadingCancelled:
            return -1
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
            except GameLoadingCancelled:
                recovery_error = "任务已取消，恢复已停止"
            except Exception as recovery_exc:
                traceback.print_exc()
                recovery_error = str(recovery_exc)
            _s.set_state(last={"ok": False, "script_rc": rc,
                            "error_phase": phase, "error": str(exc),
                            "recovery_error": recovery_error, "stopped": self.stop_flag.is_set(),
                            "paused_seconds": self._loading_last["paused_seconds"]})
            return rc
        finally:
            if self._script_running():
                _s.emit("log", text="❌ 无法确认脚本已退出，保留进程和设备占用并阻止后续任务")
            else:
                self._stop_maa()
                self._close_loading()
                lease.release()
                self._device_lease = None

    def _run_script_process(self, argv: list[str], timeout: float = 600.0, *, stdin=None) -> int:
        """跑一个外部脚本，边跑边把输出写进日志。返回退出码（-1=被中断/异常）。

        育成的「开始」阶段用状态机脚本（tools/train_start.py）而不是 pipeline 链：
        那套链路要按顺序点 10 多屏，中途一次点击没生效整轮就废了。
        """
        self._script_train_tp_cost = None
        train_start = any(Path(str(a)).name == "train_start.py" for a in argv)
        script_name = Path(str(argv[0])).name if argv else ""
        live_refill = script_name == "refill.py" and "--dry-run" not in argv and "--probe" not in argv
        # 补充脚本自证的实测增量（RESULT 行）：调度器成功后按它记账，
        # 只按「要求点数」记会在道具一次 +10 时少记，之后排期全错。
        self._script_refill_result = None
        refill_expected_exit = False
        if self.stop_flag.is_set():
            return -1
        try:
            with _s.STATE_LOCK:
                if self.stop_flag.is_set() or self._script_running():
                    return -1
                proc = subprocess.Popen(
                    [sys.executable, "-u", *[str(a) for a in argv]],
                    stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace", env=self._loading_env(), **_hidden(),
                )
                self._script_process = proc
        except Exception as exc:
            _s.emit("log", text=f"❌ 无法运行脚本：{exc}")
            return -1
        # 用独立线程读 stdout：直接 readline() 会阻塞，脚本不打印东西时
        # 「停止」和超时都检查不到（实测要等 90~600 秒才有反应）。
        # 读者自己按 pipe_ready 短轮询，不用 `for ln in pipe`：那份读会一直
        # 阻塞在 read 上，连另一个线程 close() 都得等它有数据才返回（实测 30 秒），
        # 于是线程收不掉 —— 每轮重试留一个，实测一个 discover 上千个。
        q: "queue.Queue[str | None]" = queue.Queue()
        stop_reading = threading.Event()
        cached_peek = None

        def pipe_ready(fd: int) -> int:
            """不阻塞地问一次管道：1=有数据，0=暂时没有，-1=写端已全关（EOF）。

            只探测不读取，真正的 os.read 由调用方在返回 1 之后做。Windows 上
            PeekNamedPipe 在所有写端关闭后返回 ERROR_BROKEN_PIPE，正好就是 EOF；
            POSIX 用 select。定义在这里而不是模块级，是为了让只 exec 单个方法的
            测试夹具不必额外补一份桩。
            """
            nonlocal cached_peek
            if os.name != "nt":
                import select
                return 1 if select.select([fd], [], [], 0)[0] else 0
            if cached_peek is None:
                import ctypes
                import msvcrt
                peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
                peek.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                                 ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
                peek.restype = ctypes.c_int
                cached_peek = (ctypes, msvcrt, peek)
            ctypes, msvcrt, peek = cached_peek
            available = ctypes.c_uint32(0)
            ctypes.set_last_error(0)
            if not peek(ctypes.c_void_p(msvcrt.get_osfhandle(fd)), None, 0, None,
                        ctypes.byref(available), None):
                return -1
            return 1 if available.value else 0

        def _reader(pipe) -> None:
            try:
                fd = pipe.fileno()
            except (AttributeError, OSError, ValueError):
                # 夹具可能直接塞一组行（list）当 stdout：没有 fd 可探，退回逐行迭代。
                # 线上永远是真管道，走下面的 fd 分支。
                try:
                    for line in pipe:
                        q.put(line)
                except Exception:
                    pass
                finally:
                    q.put(None)
                return
            pending = b""

            def pump() -> bool:
                """读一次并把整行入队；返回 False 表示 EOF。"""
                nonlocal pending
                try:
                    state = pipe_ready(fd)
                    if state == 0:
                        return True
                    chunk = os.read(fd, 65536) if state > 0 else b""
                except (OSError, ValueError):
                    return False
                if not chunk:
                    return False
                # 按字节切行再逐行解码：UTF-8 的续字节都 >=0x80，0x0A 不会
                # 落在多字节字符中间，所以切行是安全的，也就不必打包一个
                # 增量解码器（少一个模块依赖，测试夹具不用跟着补桩）。
                pending += chunk
                while b"\n" in pending:
                    raw, pending = pending.split(b"\n", 1)
                    q.put(raw.decode("utf-8", "replace") + "\n")
                return True

            try:
                while not stop_reading.is_set():
                    if not pump():
                        break
                    if not pending:
                        stop_reading.wait(0.03)
            except Exception:
                pass
            finally:
                if pending:
                    q.put(pending.decode("utf-8", "replace"))
                q.put(None)

        reader = None
        if proc.stdout is not None:
            reader = threading.Thread(target=_reader, args=(proc.stdout,),
                                      name="script-reader", daemon=True)
            reader.start()

        def _join_reader() -> None:
            """收掉读者线程，一个进程配一个，进程结束后一定带走。"""
            if reader is None:
                return
            stop_reading.set()
            reader.join(timeout=0.5)
            if reader.is_alive():
                try:
                    proc.stdout.close()
                except (AttributeError, OSError, ValueError):
                    pass
                reader.join(timeout=1.0)

        def _kill(kind: str) -> int:
            try:
                self._stop_owned_process()
            except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                traceback.print_exc()
                _s.emit("log", text=f"❌ 无法确认脚本已退出，保留进程占用：{exc}")
            _s.emit("log", text=kind)
            return -1 if kind.startswith("⏹") else -2

        t0 = time.monotonic()
        paused = self.loading_snapshot()["paused_seconds"]
        eof = proc.stdout is None
        try:
            while True:
                try:
                    self._check_loading()
                    self._check_task_timeout()
                except BaseException:
                    self._stop_owned_process()
                    raise
                if eof:
                    # EOF can precede process exit. Keep checking stop/timeout
                    # without treating a closed pipe as successful completion.
                    self.stop_flag.wait(0.05)
                    line = ""
                else:
                    try:
                        line = q.get(timeout=0.3)
                    except queue.Empty:
                        line = ""
                if line is None:
                    eof = True
                elif line:
                    text = line.strip()
                    if live_refill and (text == "⏹ 被手动中断" or text.startswith("RESULT ok=False ")):
                        refill_expected_exit = text == "⏹ 被手动中断" or text.endswith(
                            (" reason=already_full", " reason=at_max", " reason=insufficient"))
                    if live_refill and text.startswith("RESULT "):
                        self._script_refill_result = text
                    cost_match = re.fullmatch(r"\[TRAIN_TP_COST\] (15|30)", text) if train_start else None
                    if cost_match:
                        self._script_train_tp_cost = int(cost_match[1])
                    # 只丢 Maa 框架自己的噪声行；**不能**按「以 [ 开头」一刀切 ——
                    # 那会把我们自己所有的结构化诊断行一起吞掉（[state] 判屏结果、
                    # [sid] 认图与文字判屏的分歧、轨迹摘要……）。
                    # 2026-11-01 踩过：整整半天看不到 [state]，排查时只能靠猜。
                    if text and not text.startswith(_s._MAA_NOISE):
                        _s.emit("log", text=text)
                if self.stop_flag.is_set():
                    return _kill("⏹ 脚本被中断")
                if time.monotonic() - t0 - (self.loading_snapshot()["paused_seconds"] - paused) > timeout:
                    rc = _kill("❌ 脚本执行超时")
                    if not self._script_running():
                        self._recover_stalled_connection()
                    return rc
                if eof and proc.poll() is not None:
                    break
        finally:
            _join_reader()
        self._check_loading()
        # poll() has proven an exit; never coerce an unknown return code to 0.
        if proc.returncode == 79:
            from task_loading_monitor import GameConnectionPending
            raise GameConnectionPending("断线恢复后原后继或投递结果未核实，保留未决")
        if proc.returncode == CHECKPOINT_FAILED_RC:
            raise GameCheckpointFailed("原任务检查点三次未达，恢复主页并跳过")
        if live_refill and proc.returncode == 1 and not refill_expected_exit:
            self._recover_stalled_connection()
        elif proc.returncode in (1, 2, 3) and script_name in (
                "daily_race_run.py", "legend_run.py", "shop_run.py", "story_run.py",
                "tour_run.py", "arena.py", "train_start.py", "train_settle.py", "restart_game.py"):
            self._recover_stalled_connection()
        return int(proc.returncode) if type(proc.returncode) is int else -2

    def submit_script(self, argv: list[str], source: str = "") -> str | bool:
        """把一段脚本当成一个 job 提交（前端/调度器都能用同一套状态跟踪）。"""
        job_id = uuid.uuid4().hex[:12]
        return self._admit_job({"id": job_id, "script": [str(a) for a in argv],
                               "pre": False, "source": source})

    def submit_shop_preview(self, binding, *, job_id, scheduler_permit, dispatch_lock,
                            source):
        """受信预览入原 Worker 队列；作业号由调度器在同一加锁段内先落盘。"""
        from shop_preview_worker import preview_binding

        binding = preview_binding(binding)
        if (type(job_id) is not str or not job_id.strip()
                or not callable(scheduler_permit) or is_unverified_feature("monthly_shop")):
            return False
        return self._admit_job({"id": job_id, "shop_preview": binding,
                                "scheduler_permit": scheduler_permit,
                                "dispatch_lock": dispatch_lock, "pre": False,
                                "source": source})

    def submit_legend_name(self, binding, *, scheduler_permit, dispatch_lock, source):
        """入原 Engine 队列，父许可只保留于同一个 Python 进程。"""
        from legend_name_engine import name_binding

        binding = name_binding(binding)
        if (binding["status"] != "dispatched" or not callable(scheduler_permit)
                or is_unverified_feature("daily_legend")):
            return False
        return self._admit_job({"id": uuid.uuid4().hex[:12], "legend_name": binding,
                                "scheduler_permit": scheduler_permit,
                                "dispatch_lock": dispatch_lock, "pre": False, "source": source})

    def submit_story_open(self, binding, *, scheduler_permit, dispatch_lock, source):
        """剧情旧逐话同样入原引擎队列；受限开播票据只留在同一个 Python 进程。"""
        from story_open_engine import story_open_binding

        try:
            binding = story_open_binding(binding)
        except Exception as exc:
            print(f"[webui] 剧情同进程开播原绑定被拒绝：{exc}", flush=True)
            self.current_story_request = None
            return False
        if (not callable(scheduler_permit) or not hasattr(dispatch_lock, "__enter__")
                or is_unverified_feature("story")):
            self.current_story_request = None
            return False
        # 原请求留在进程内（不落 argv、不进回执），供准入与事后对账直接比对；
        # Worker 离开该作业分支时清掉，所以它只覆盖这一个作业。
        self.current_story_request = binding
        admitted = self._admit_job({"id": uuid.uuid4().hex[:12], "story_open": binding,
                                    "scheduler_permit": scheduler_permit,
                                    "dispatch_lock": dispatch_lock, "pre": False, "source": source})
        if admitted is False:
            self.current_story_request = None
        return admitted

