"""引擎加载监控与超时：任务超时记账、停止请求、前台包检查、加载许可起停与卡死恢复。"""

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
from .runtime_support import (_adb_target, _adb_command, _hidden)
from feature_runtime import is_unverified_feature
from task_loading_monitor import (GameLoadingCancelled, GameForegroundLost)
from game_loading import GameLoadingTimeout

_s = _shared.SRV





class _EngineLoading:
    def request_task_timeout(self, job_id):
        # 与停止请求共用最后派发边界；这里只撤销原 job 许可。
        with _s.STATE_LOCK:
            self._timeout_job_id = job_id

    def _check_task_timeout(self):
        if (getattr(self, "_timeout_job_id", None)
                and self._timeout_job_id == self._loading_job_id):
            self._timeout_job_id = None
            self._check_loading()
            self._stop_owned_process()
            self._stop_maa()
            self._recover_stalled_connection()
            self.request_stop()
            raise GameLoadingCancelled("原任务超过调度时限")

    def request_stop(self) -> None:
        with _s.STATE_LOCK:
            self.stop_flag.set()
        _s.emit("log", text="⏹ 收到停止请求…")
        try:
            if self.tasker is not None:
                self.tasker.post_stop()
        except Exception:
            pass

    # -- 游戏可用性：任务开始前确保游戏在前台，不在就自动拉起来 --
    def _focus_pkg(self) -> str:
        """当前前台应用的包名（读不到返回空串）。"""
        try:
            out = subprocess.run(
                _adb_command("shell", "dumpsys", "window"),
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=8, **_hidden(),
            ).stdout
        except Exception:
            return ""
        m = re.search(r"mCurrentFocus=Window\{[^}]*?\s([A-Za-z0-9_.]+)/", out or "")
        return m.group(1) if m else ""

    @staticmethod
    def _check_script_feature(argv):
        if argv and is_unverified_feature(_s._FEATURE_SCRIPTS.get(Path(str(argv[0])).name)):
            raise RuntimeError("新功能执行流程尚未验证，不能通过脚本入口运行")

    def loading_snapshot(self):
        monitor = self._loading_monitor
        if monitor is not None:
            return monitor.snapshot()
        return {"loading": False, "paused_seconds": 0.0, "error": None, "scanned": False}

    def _check_loading(self):
        if self.stop_flag.is_set():
            raise GameLoadingCancelled("任务已取消")
        monitor = self._loading_monitor
        error = monitor.snapshot()["error"] if monitor is not None else None
        if error is not None:
            raise error

    def _wait_loading_ready(self):
        monitor = self._loading_monitor
        if monitor is None:
            raise RuntimeError("没有激活任务，禁止设备输入")
        monitor.wait_ready()

    def _start_loading(self, job_id, *, nav=None, frame=None, address=None):
        if nav is None:
            import nav_lib
            nav = nav_lib
        elif ((nav is not getattr(self, "_catalog_session", None)
               and nav is not getattr(self, "_tour_rotation_nav", None))
              or getattr(self, "_device_lease", None) is None):
            raise RuntimeError("共享控制器监控缺少父Engine租约")
        frame = frame or _s.ROOT / "_debug" / "loading" / (job_id + ".png")
        frame.parent.mkdir(parents=True, exist_ok=True)
        self._loading_key = secrets.token_urlsafe(32)
        self._loading_owner = threading.get_ident()
        self._loading_job_id = job_id
        # 1.0 是「基准」间隔：loading 轮 / 前台刚变化必须是它；游戏内已确认非 loading
        # 的轮次由监视器自己按 IDLE_SCALE 降到 2.5s（见 task_loading_monitor）。
        self._loading_monitor = _s.GameLoadingMonitor(nav, frame, interval=1.0,
                                                  timeout=600, cancel_event=self.stop_flag,
                                                  address=address or _adb_target()[1])
        self._loading_monitor.__enter__()

    def _close_loading(self):
        monitor = self._loading_monitor
        if monitor is not None:
            monitor.close()
            self._loading_last = monitor.snapshot()
            self._loading_monitor = None
        self._loading_key = None
        self._loading_owner = None

    def _recover_stalled_connection(self):
        from connection_recovery import recover_owned
        from task_loading_monitor import GameConnectionPending
        lease, monitor, key = self._device_lease, self._loading_monitor, self._loading_key

        def guard():
            self._check_loading()
            self._wait_loading_ready()
            self._check_loading()
            if (self._loading_owner != threading.get_ident() or not key or self._loading_key != key
                    or lease is None or self._device_lease is not lease or lease._file is None
                    or monitor is None or self._loading_monitor is not monitor
                    or getattr(self, "_catalog_session", None) is not None or self._script_running()
                    or self._maa_job is not None):
                raise RuntimeError("断线恢复没有独占原任务输入")

        try:
            guard()
            if recover_owned(self._loading_job_id, monitor._address, guard, diagnostics=True,
                             permit=(self._loading_url, key)):
                raise GameConnectionPending("已重登主页；原执行器已退出，保留原任务待核")
        except (GameConnectionPending, GameLoadingCancelled, GameForegroundLost, GameLoadingTimeout):
            raise
        except Exception as exc:
            raise GameConnectionPending(f"断线检查未完成：{exc}") from exc

    def _loading_env(self):
        env = dict(os.environ)
        for key in ("MAAUMA_LOADING_URL", "MAAUMA_LOADING_KEY", "MAAUMA_LOADING_PARENT_RECOVERY",
                    "MAAUMA_LOADING_ADDRESS", "MAAUMA_CONNECTION_JOB"):
            env.pop(key, None)
        env["MAAUMA_LOADING_PARENT_RECOVERY"] = "1"
        if self._loading_monitor is not None:
            if self._loading_url is None:
                raise RuntimeError("加载许可服务尚未绑定监听地址")
            env["MAAUMA_CONNECTION_JOB"] = self._loading_job_id
            env.update(MAAUMA_LOADING_URL=self._loading_url, MAAUMA_LOADING_KEY=self._loading_key,
                       MAAUMA_LOADING_PARENT_RECOVERY="1")
            # 只转交本任务实际monitor绑定值，不继承旧地址；每日新执行缺值即拒绝。
            address = getattr(self._loading_monitor, "_address", None)
            if type(address) is str and address.strip():
                env["MAAUMA_LOADING_ADDRESS"] = address
        return env

    def _stop_owned_process(self):
        proc = self._script_process
        if proc is not None and proc.poll() is None:
            if os.name == "nt":
                result = subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                        capture_output=True, timeout=10, **_hidden())
                # 子进程也可能因许可拒绝自行退出；taskkill非零不能证明它仍活着。
                # 下方有界wait加poll独立确认退出，超时仍保留设备锁。
            else:
                proc.kill()
            proc.wait(timeout=10)
        if self._script_running():
            raise RuntimeError("无法确认原脚本已退出，保持设备锁")

    def _stop_maa(self):
        job = self._maa_job
        if job is not None:
            self.tasker.post_stop().wait()
            job.wait()
            if not job.done:
                raise RuntimeError("无法确认原Maa任务已退出，保持设备锁")
            self._maa_job = None

    def _recover_loading_timeout(self, exc):
        self._stop_owned_process()
        self._stop_maa()
        if getattr(exc, "error_phase", None) == "connection_pending":
            return
        phase = getattr(exc, "error_phase", "loading_timeout")
        if phase == "checkpoint_failed":
            self._recover_stalled_connection()
        if phase == "loading_timeout" and not self.stop_flag.is_set():
            # 600秒时监控已冻结。先看原设备新帧；普通加载保留原来的重启路径。
            import tempfile
            from connection_recovery import diagnostic_frame_sha256, record_diagnostic
            from story_dialogs import identify_dialog
            from task_loading_monitor import GameConnectionPending
            monitor = self._loading_monitor
            # 只有一张诊断帧：不建目录（Sandbox 下 TemporaryDirectory 是 0o700，删不掉），
            # 直接落 %TEMP% 根 + uuid4 唯一名，finally 只 unlink，两条 raise 也照样清理。
            frame = Path(tempfile.gettempdir()) / f"uma-loading-probe-{uuid.uuid4().hex}.png"
            try:
                requested_at = time.time()
                captured = monitor._nav.shot(str(frame)) is True
                captured_at = time.time() if captured else None
                dialog = identify_dialog(frame) if captured else None
                record_diagnostic(_s.ROOT, "loading_probe", owner=self._loading_job_id,
                                  elapsed_seconds=getattr(exc, "elapsed", None),
                                  threshold_seconds=monitor._timeout,
                                  final_frame_sha256=diagnostic_frame_sha256(exc.evidence),
                                  requested_at=requested_at, captured_at=captured_at, dialog=dialog,
                                  frame_sha256=diagnostic_frame_sha256(frame) if captured else None)
                if not captured:
                    raise GameConnectionPending("加载超时后未取得新帧，保留现场")
                if dialog == "connection_error":
                    owner, address = self._loading_job_id, monitor._address
                    self._close_loading()
                    self._start_loading(owner, address=address)
                    self._recover_stalled_connection()
                    raise GameConnectionPending("加载超时后弹窗已变化，保留原意图")
            finally:
                frame.unlink(missing_ok=True)
        snapshot = self.loading_snapshot()
        evidence = _s.ROOT / "_debug" / "loading" / (uuid.uuid4().hex + ".json")
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(json.dumps({"state": getattr(exc, "error_phase", "loading_timeout"), "error": str(exc),
                                       "frame": str(exc.evidence),
                                       "paused_seconds": snapshot["paused_seconds"],
                                       "ts": time.time()}, ensure_ascii=False), encoding="utf-8")
        self._close_loading()
        if self.stop_flag.is_set():
            return
        recovery_id = uuid.uuid4().hex
        try:
            subprocess.run(_adb_command("shell", "am", "force-stop", _s.PKG),
                           check=True, timeout=20, **_hidden())
            self._start_loading(recovery_id)
            if not self.ensure_game():
                raise RuntimeError("任务异常恢复未回到主页")
        finally:
            self._close_loading()
            recovery = self._loading_last
            self._loading_last = snapshot
            (evidence.parent / ("recovery-" + recovery_id + ".json")).write_text(
                json.dumps({"task_id": recovery_id, "original_error": str(evidence),
                            "recovery_error": str(sys.exc_info()[1]) if sys.exc_info()[1] is not None else None,
                            "loading": {**recovery, "error": str(recovery["error"]) if recovery["error"] is not None else None}},
                           ensure_ascii=False), encoding="utf-8")

