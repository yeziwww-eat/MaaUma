"""引擎关停：停止标记、哨兵作业撤销、Agent 子进程收尸与撤销作业记账。"""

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
from .process_control import (_shutdown_scope)

_s = _shared.SRV





class _EngineShutdown:
    def mark_shutdown(self) -> bool:
        """置停止标记并点亮 Worker 退出信号（关停第一步，幂等）。

        停止标记 ``_shutdown_marked`` 与准入共用 ``STATE_LOCK``，只负责拒绝
        新派发；退出信号 ``_shutdown`` 与队列哨兵只负责让 Worker 从阻塞的
        ``get()`` 返回。两者独立，因此空闲 Worker 与在途 Worker 都能退出。
        """
        with _s.STATE_LOCK:
            first = not self._shutdown_marked
            self._shutdown_marked = True
        self.stop_flag.set()
        self._shutdown.set()
        # 只叫醒还活着的 Worker；已经自己退出的不留一个永远不 task_done 的哨兵。
        # R9-A4：哨兵只投一次（重复 mark_shutdown 幂等），残留由
        # ``_discard_leftover_sentinels()`` 在 Worker 确认退出后清掉。
        if not getattr(self, "_sentinel_pushed", False):
            if getattr(self, "worker", None) is not None and self.worker.is_alive():
                # R9-A6：「至多一次」必须在锁里比对。旧写法两个并发线程都能通过
                # 上面的 ``_sentinel_pushed`` 检查，于是队列里出现两个哨兵。
                with getattr(self, "_sentinel_lock", threading.Lock()):
                    if not self._sentinel_pushed and self.worker.is_alive():
                        self.task_queue.put_nowait(None)
                        self._sentinel_pushed = True
        return first

    def _discard_leftover_sentinels(self) -> int:
        """Worker 已退出后清掉队列里没人取走的条目（哨兵 / 未开工作业）。

        只在 Worker 确认死亡后调用：这些条目永远不会被执行，留着会让
        ``task_queue.join()`` 永久挂住。返回丢弃条数，供回执记录。
        """
        dropped = 0
        while True:
            try:
                self.task_queue.get_nowait()
            except Exception:
                break
            dropped += 1
            try:
                self.task_queue.task_done()
            except Exception:
                pass
        return dropped

    @staticmethod
    def _reap_one_agent(proc, timeout: float) -> bool:
        """terminate → wait 确认退出；超时/抛错则 kill 再 wait。返回是否确认退出。"""
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=timeout)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except Exception:
                return False
        try:
            return proc.poll() is not None
        except Exception:
            return False

    def stop_agent(self, timeout: float = 10.0) -> bool:
        """终止 Agent 子进程并等它真的退出（关停顺序中的一步，含 wait）。

        R9-A6：启动失败时清理没确认退出的句柄留在 ``_agent_orphans``，这里必须
        一起收；收不掉就保留归属并回报 False，由 ``_shutdown_scope`` 记成非零退出。
        """
        confirmed = True
        proc = getattr(self, "agent", None)
        if proc is not None and not self._reap_one_agent(proc, timeout):
            confirmed = False
        for pid, orphan in list(getattr(self, "_agent_orphans", {}).items()):
            if self._reap_one_agent(orphan, timeout):
                self._agent_orphans.pop(pid, None)
                cleanup = getattr(self, "_agent_cleanup", None)
                if cleanup is not None and cleanup.get("pid") == pid:
                    cleanup["exit_confirmed"] = True
                    cleanup["detail"] = f"{cleanup.get('detail')}/reaped-on-shutdown"
                _s.emit("log", text=f"✅ 关停补收 Agent 孤儿 pid={pid} 已确认退出")
            else:
                confirmed = False
                _s.emit("log", text=f"⚠️ 关停仍无法确认 Agent 孤儿 pid={pid} 退出，保留归属")
        return confirmed

    def _note_revoked_job(self, job, source, started_at, shutdown_seen="pre-lease") -> None:
        """记账一次「出队后、设备访问前被关停撤销」的作业：只结算，不执行、不碰设备。"""
        record = {
            "id": job.get("id") or "",
            "source": source or "",
            "pre": bool(job.get("pre")),
            "tasks": len(job.get("tasks") or []),
            "script": len(job.get("script") or []),
            "scheduler_permit": callable(job.get("scheduler_permit")),
            "dispatch_lock": job.get("dispatch_lock") is not None,
            "device_access": 0,
            "lease_taken": getattr(self, "_device_lease", None) is not None,
            "monitor_started": self._loading_monitor is not None,
            "shutdown_seen": shutdown_seen,
            "reason": "shutdown-between-dequeue-check-and-device-access",
            "ts": time.time(),
            "revoked_after_seconds": round(time.time() - started_at, 3),
        }
        self._revoked_jobs.append(record)
        _s.emit("log", text=f"⏹ 关停撤销作业 {record['id']}：未取设备锁、未启监控（{shutdown_seen}）")

