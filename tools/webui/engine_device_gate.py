"""引擎设备门：停止标记判定、设备借用上下文、关停前在途使用收尾。"""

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

_s = _shared.SRV





class _EngineDeviceGate:
    def _stopping_pushed(self) -> bool:
        """停止请求是否**已经**下发给引擎（用于「只推一次 post_stop」）。

        以前这里直接返回 stop_flag.is_set()，而调用处写的是
        `if stop_flag.is_set() and not self._stopping_pushed()` → 恒为 False，
        于是 post_stop 永远不会被调用，停止键形同虚设。
        """
        if not self.stop_flag.is_set():
            self._stop_pushed = False
            return False
        if self._stop_pushed:
            return True
        self._stop_pushed = True
        return False

    # ---- R9-A2：设备访问门与会话租约收尾 --------------------------------
    @contextmanager
    def device_borrow(self, timeout: float = 30.0):
        """面板里直接读设备的分支取一次会话借用。

        没有会话租约时保持旧行为（空操作）；有会话时这次借用会登记进租约
        登记表，于是 (1) 与 Worker 作业、其他面板请求同会话跨线程互斥，
        (2) 关停在 ``await_quiescent()`` 处必须等它结束才归还标准锁。

        关停开始后拒绝新的借用并抛 :class:`DeviceAccessClosed`。
        """
        with self._device_cond:
            if self._closing:
                raise _s.DeviceAccessClosed("服务正在关停，新的设备访问被拒绝")
            self._device_inflight += 1
        try:
            from device_lease import DeviceLease, session_owner
            holder = session_owner()
            if holder is None:
                yield None
                return
            view = _s.DeviceLease(holder.path)
            view.acquire(timeout=timeout)
            try:
                yield view
            finally:
                view.release()
        finally:
            with self._device_cond:
                self._device_inflight -= 1
                self._device_cond.notify_all()

    def await_quiescent(self, timeout: float = 30.0) -> bool:
        """归还原标准锁之前，等在途的设备使用全部收尾。

        顺序：先拒绝新的设备借用，再等在途借用、Worker 当前作业、设备子脚本
        整棵退出、启动锚定线程读完最后一次屏幕。任何一项在时限内没有结束都
        返回 False，由调用方记账；未收尾时不得宣称租约已归还。
        """
        deadline = time.time() + max(0.0, float(timeout))
        # R9-A4：先关准入，再等在途借用。旧顺序（先等在途借用归零、最后才
        # mark_shutdown）留了一个窗口：等待期间仍可派发新作业，新作业还能在
        # 锁外 new 一把 DeviceLease，于是「已判定收尾」之后作业才真正开工，
        # 标准锁在 join 之后才被拿下——归还时机会被这份迟到作业顶掉。
        with self._device_cond:
            self._closing = True
        self.mark_shutdown()
        with self._device_cond:
            self._closing = True
            while self._device_inflight > 0:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                self._device_cond.wait(min(remaining, 0.1))
            inflight = self._device_inflight
        drained = inflight == 0
        # R9-A3/A4：停止标记与 Worker 退出信号已在上面「等借用之前」置好；
        # 这里不再重复（mark_shutdown 本身幂等，但顺序必须早于借用等待）。
        timed_out = False
        try:
            if self.tasker is not None:
                self.tasker.post_stop()
        except Exception:
            pass
        while True:
            process = getattr(self, "_script_process", None)
            if process is not None and process.poll() is None:
                # 子脚本仍在设备上：整棵结束，然后再确认它真的退出了。
                self._stop_owned_process()
            if self._script_running() or _s.STATE.get("status") == "running":
                # R9-A3：这里只说明「还在跑」，不代表最后没收尾；收尾后必须重新判定。
                if time.time() >= deadline:
                    timed_out = True
                    break
                time.sleep(0.1)
                continue
            break
        drained = drained and not timed_out
        worker = getattr(self, "worker", None)
        if (worker is not None and worker is not threading.current_thread()
                and worker.is_alive()):
            # Worker 当前作业必须真的结束，不能只发停止标志。
            worker.join(max(0.0, deadline - time.time()))
            drained = drained and not worker.is_alive()
            if not worker.is_alive():
                # R9-A4：Worker 已退出，清掉没人取走的哨兵/未开工作业，
                # 否则 task_queue.join() 会永久挂住。
                self._leftover_dropped += self._discard_leftover_sentinels()
        anchor = getattr(self, "_anchor_thread", None)
        if anchor is not None and anchor.is_alive():
            anchor.join(max(0.1, deadline - time.time()))
            drained = drained and not anchor.is_alive()
        return drained

