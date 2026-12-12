"""引擎生命周期：状态初始化、控制器绑定、启动/重连/失效、设备体检、截图与 OCR 取帧。"""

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
from .runtime_support import (_spawn_agent, _reap_agent_proc, _record_agent_failure,
                                   clear_device_cache, _adb_command, _note_config_error,
                                   _clear_config_error, _hidden)
from device_config import DeviceConfigError

_s = _shared.SRV





class _EngineLifecycle:
    """常驻 MaaFW 控制器与任务执行器。"""

    def __init__(self) -> None:
        self.ctrl = None
        self.tasker = None
        self.res = None
        self.agent = None
        self.lock = threading.Lock()          # 保护 ctrl / tasker 的串行使用
        self.task_queue: "queue.Queue[dict]" = queue.Queue()
        self.stop_flag = threading.Event()
        self._last_node_count = 0
        self._screen_cache = None
        self._alive_cached = False
        self._alive_checked_at = 0.0
        self._alive_cache_sec = _s._DEVICE_CACHE_MAX
        self._dev_cached = False
        self._dev_checked_at = 0.0
        self._dev_cache_sec = _s._DEVICE_CACHE_MAX
        self.ledger_lock = threading.RLock()   # 账本读改写必须互斥，否则并发会丢记账/读坏
        self._ledger_cache = None           # (mtime_ns, size) → 解析结果；写后必须失效
        self._stop_pushed = False
        self._script_process = None      # Retain ownership until exit is proven.
        self._loading_monitor = None
        self._loading_key = None
        self._loading_url = None
        self._loading_owner = None
        self._loading_last = {"loading": False, "paused_seconds": 0.0, "error": None, "scanned": False}
        self._loading_controller = None
        self._maa_job = None
        self.current_story_request = None   # 已交给 Worker、尚未开跑的同进程开播原请求
        self.device_lost_at = 0.0       # 最近一次「设备断开」的时间戳
        self.worker = threading.Thread(target=self._worker_loop, daemon=True)
        # R9-A: the boot-time ledger anchor is part of the device lifecycle.  A
        # daemon thread that nobody joins can still be reading the screen when
        # main() hands the standard lock back, so keep the handle here and wait
        # for it in Engine.await_quiescent().
        self._anchor_thread = None
        # R9-A2: 面板请求与关停共用的设备门。``await_quiescent()`` 先置
        # closing 拒绝新借用，再等 ``_device_inflight`` 归零。
        self._device_cond = threading.Condition()
        self._device_inflight = 0
        self._closing = False
        # R9-A3：停止标记（拒绝新派发）与 Worker 退出信号是两件事。
        # 关停先置标记，再点亮信号；Worker 从阻塞的 get() 里见信号即退，
        # 于是空闲与在途两种 Worker 都能结束，join() 不再定时失败。
        self._shutdown_marked = False
        self._shutdown = threading.Event()
        # R9-A6：Agent 启动失败的进程归属。清理没确认退出时，**同一个** ``proc``
        # 句柄必须留在 ``_agent_orphans[pid]``，否则它离开作用域后没人能再 wait
        # 这个 pid，孤儿会活过本进程、继续占着它 bind 的端口。
        self._agent_cleanup = None
        self._agent_orphans = {}
        # R9-A6：哨兵「至多一次」的比对必须互斥，否则两个并发 ``mark_shutdown()``
        # 都能通过 ``_sentinel_pushed`` 检查，各投一个哨兵进队列。
        self._sentinel_lock = threading.Lock()
        self._sentinel_pushed = False
        # R9-A6：出队检查之后、设备访问之前被关停撤销的作业记账。
        self._revoked_jobs = []
        self._leftover_dropped = 0
        # 受信预览的驱动体：作业体在 Worker 里取它，复用本条 Worker 的控制器与租约，
        # 不另开 ENGINE 也不另开控制器。
        self.shop_preview_hooks = {"prepare_factory": self._shop_preview_prepare_factory}

    # -- 启动 --
    def _bind_session(self) -> None:
        """建控制器 + 资源 + Tasker 并装上 ``self``（boot 与 reconnect 共用这一条路）。

        抽取的唯一理由是首次启动和「向导保存后重连」必须是同一条路：两条各写一份，
        迟早出现只在其中一条修好的分支。
        """
        from maa.resource import Resource
        from maa.tasker import Tasker

        _s.emit("log", text="连接模拟器…")
        # 截图方式是每帧成本的大头（实测 RawByNetcat 223 ms vs 默认 349 ms），
        # 统一由 tools/device.py 决定，别再各写一份。
        from device import make_controller
        ctrl = make_controller()
        if ctrl is None:
            raise RuntimeError("模拟器连接失败（已尝试 RawByNetcat 与默认截图方式）")
        res = Resource()
        if not res.post_bundle(str(_s.ASSET)).wait().succeeded:
            raise RuntimeError("资源包加载失败")
        tasker = Tasker()
        from loading_controller import make_loading_controller
        loading = make_loading_controller(ctrl, self._wait_loading_ready)
        if not loading.post_connection().wait().succeeded:
            raise RuntimeError("加载输入代理控制器连接失败")
        tasker.bind(res, loading)
        tasker.set_save_on_error(True)
        tasker.set_log_dir(str(_s.ROOT / "_debug" / "maa_log"))
        self._loading_controller = loading
        self.ctrl, self.res, self.tasker = ctrl, res, tasker

    def boot(self) -> None:
        from maa.controller import AdbController
        from maa.define import MaaAdbInputMethodEnum, MaaAdbScreencapMethodEnum

        self._bind_session()

        _s.emit("log", text="启动 Agent（自定义识别/动作）…")
        try:
            self.agent = self._start_agent()
        except Exception as exc:  # agent 失败不致命，只是自定义节点不可用
            _s.emit("log", text=f"⚠️ Agent 启动失败：{exc}")

        self.worker.start()
        _s.emit("log", text="✅ 就绪")
        # last_error 一并清掉：连上了就不该再挂着上一次的失败理由（向导保存后重连同一条路）
        _s.set_state(status="idle", last_error=None)
        # 启动时 OCR 一次 TP/RP 作为账本锚点，之后完全靠推算（不再读屏）
        self._anchor_thread = threading.Thread(target=self.anchor_ledger, daemon=True)
        self._anchor_thread.start()
        self.read_metrics()

    def invalidate_device_cache(self) -> None:
        """设备/实例换了：60 秒的 adb 目标缓存与两个 5 秒体检缓存一起丢掉。

        不丢的话，保存成功后第一次 ``/api/state`` 仍会拿旧地址查到旧设备，
        界面要等缓存过期才改口。
        """
        clear_device_cache()
        self._dev_checked_at = 0.0
        self._dev_cache_sec = _s._DEVICE_CACHE_MIN
        self._alive_checked_at = 0.0
        self._alive_cache_sec = _s._DEVICE_CACHE_MIN

    def reconnect(self) -> None:
        """按当前配置重建会话（向导保存设备配置后用）。

        Worker 还活着时只换控制器那一族：``boot()`` 会把同一个 Thread 再 start 一次会撞
        「threads can only be started once」。Worker 没起来（零设备首启失败）才走完整
        ``boot()``。失败原样抛出，由调用方如实记进 ``last_error``。
        """
        if not self.worker.is_alive():
            self.boot()
            return
        with self.lock:
            self._bind_session()
        self.invalidate_device_cache()
        self._screen_cache = None
        _s.set_state(status="idle", last_error=None)
        self.read_metrics()

    def _start_agent(self):
        from maa.agent_client import AgentClient

        phase = "spawn"
        proc = None
        pid = None
        try:
            client = AgentClient.create_tcp(0)
            ident = str(client.identifier)
            proc = _spawn_agent(ident)
            pid = getattr(proc, "pid", None)
            phase = "bind"
            if not client.bind(self.res):
                raise RuntimeError("agent bind 失败")
            phase = "connect"
            for _ in range(_s._AGENT_CONNECT_ATTEMPTS):
                if client.connect():
                    self._agent_cleanup = None
                    return proc
                time.sleep(_s._AGENT_CONNECT_INTERVAL)
            raise RuntimeError("agent 连接超时")
        except RuntimeError as exc:
            exited, detail = _reap_agent_proc(proc) if proc is not None else (True, "spawn-failed")
            _record_agent_failure(self, proc, pid, phase, exited, detail)
            raise RuntimeError(
                f"{exc}；Agent 子进程 pid={pid} 已确认退出={exited}（{detail}）"
            ) from exc
        except BaseException:
            # R9-A6：非 RuntimeError（``OSError`` 等）也要记账并保留未确认退出的句柄，
            # 然后把真实异常原样上抛，不换成 RuntimeError。
            if proc is None:
                exited, detail = True, "spawn-failed"
            else:
                exited, detail = _reap_agent_proc(proc)
            _record_agent_failure(self, proc, pid, phase, exited, detail)
            raise

    # -- 体检 --
    def device_ok(self) -> bool:
        """设备还在不在（adb get-state）。

        调用方 2 秒一轮，缓存必须长于它才真省进程：健康时 5 秒（每次成功再 +1 到顶），
        一失败立刻压回 2.0——设备掉线的当下，下一轮就能看见。

        ``DeviceConfigError`` 单独接：那是「配置读不出来」，不是「设备没连」，
        记进 ``last_error``（见 ``_note_config_error``），返回值仍是 False 让调用方照常走。
        其它异常维持原语义（只是一个 False），不加兜底包装。
        """
        now = time.time()
        if now - self._dev_checked_at < self._dev_cache_sec:
            return self._dev_cached
        self._dev_checked_at = now
        config_broken = False
        try:
            out = subprocess.run(
                _adb_command("get-state"),
                capture_output=True, text=True, timeout=5, **_hidden(),
            ).stdout.strip()
            self._dev_cached = out == "device"
        except DeviceConfigError as exc:
            self._dev_cached = False
            config_broken = True
            _note_config_error(exc)
        except Exception:
            self._dev_cached = False
        if not config_broken:
            _clear_config_error()
        if self._dev_cached:
            self._dev_cache_sec = min(self._dev_cache_sec + 1.0, _s._DEVICE_CACHE_MAX)
        else:
            self._dev_cache_sec = _s._DEVICE_CACHE_MIN
        return self._dev_cached

    def game_alive(self) -> bool:
        """查游戏进程。缓存策略同 device_ok：前端 2 秒轮询，健康时 5 秒一次。

        配置类错误与 device_ok 同样单独记一条，不能折成「游戏没开」了事。
        """
        now = time.time()
        if now - self._alive_checked_at < self._alive_cache_sec:
            return self._alive_cached
        self._alive_checked_at = now
        config_broken = False
        try:
            out = subprocess.run(
                _adb_command("shell", "pidof", _s.PKG),
                capture_output=True, text=True, timeout=5, **_hidden(),
            ).stdout.strip()
            self._alive_cached = bool(out)
        except DeviceConfigError as exc:
            self._alive_cached = False
            config_broken = True
            _note_config_error(exc)
        except Exception:
            self._alive_cached = False
        if not config_broken:
            _clear_config_error()
        if self._alive_cached:
            self._alive_cache_sec = min(self._alive_cache_sec + 1.0, _s._DEVICE_CACHE_MAX)
        else:
            self._alive_cache_sec = _s._DEVICE_CACHE_MIN
        return self._alive_cached

    # -- 截图 --
    def screenshot(self, short: int = 360) -> bytes:
        import io

        from PIL import Image

        with self.lock:
            self.ctrl.post_screencap().wait()
            img = self.ctrl.cached_image
        pil = Image.fromarray(img[:, :, ::-1])
        w, h = pil.size
        self._screen_cache = (w, h)
        if short and w > short:
            pil = pil.resize((short, int(h * short / w)), Image.LANCZOS)
        buf = io.BytesIO()
        pil.save(buf, format="JPEG", quality=72)
        return buf.getvalue()

    def screen_size(self, force: bool = False, *, cached_only: bool = False) -> tuple[int, int] | None:
        """返回已知分辨率；状态轮询只读缓存，不因缓存为空触发截屏。"""
        if cached_only:
            return self._screen_cache
        if self._screen_cache and not force:
            return self._screen_cache
        with self.lock:
            self.ctrl.post_screencap().wait()
            h, w = self.ctrl.cached_image.shape[:2]
        self._screen_cache = (w, h)
        return self._screen_cache

    # -- OCR 基础 --
    def _ocr_blocks(self, roi: tuple[int, int, int, int], scale: int = 1) -> list[str]:
        """返回该区域内所有文字块（按位置排序）。

        scale>1 时先裁剪+放大再识别——顶部资源栏字号太小，
        放大 2 倍后 OCR 才能稳定把「還剩1:51:09」和「4/5」分成两块。
        """
        from maa.pipeline import JOCR, JRecognitionType

        with self.lock:
            self.ctrl.post_screencap().wait()
            img = self.ctrl.cached_image
            self._screen_cache = (img.shape[1], img.shape[0])
            target = img
            use_roi = roi
            if scale > 1:
                import numpy as np
                from PIL import Image as PILImage

                x, y, w, h = roi
                crop = img[y:y + h, x:x + w]
                pil = PILImage.fromarray(crop[:, :, ::-1]).resize(
                    (w * scale, h * scale), PILImage.LANCZOS
                )
                target = np.array(pil)[:, :, ::-1].copy()
                use_roi = (0, 0, target.shape[1], target.shape[0])
            job = self.tasker.post_recognition(JRecognitionType.OCR, JOCR(roi=use_roi), target)
            job.wait()
            detail = job.get()
        texts: list[str] = []
        for node in (detail.nodes or []):
            reco = node.recognition
            for item in ((getattr(reco, "raw_detail", None) or {}).get("all", []) or []):
                t = (item.get("text") or "").strip()
                if t:
                    texts.append(t)
        return texts

    def _ocr_roi(self, roi: tuple[int, int, int, int]) -> str:
        return "".join(self._ocr_blocks(roi))

    def _ratio_from_row(self, texts: list[str]) -> str:
        """从「還剩1:57:064/5」这类粘连文本里取出 4/5。"""
        for t in texts:
            joined = t.replace(" ", "")
            m = _s._RP_LAST.search(joined)          # 倒计时粘住时直接抓「X/5」
            if m:
                return f"{m.group(1)}/5"
            stripped = _s._TIMER.sub("", joined)
            m = _s._RATIO.search(stripped)
            if m:
                return f"{m.group(1)}/{m.group(2)}"
        return "-"

    @staticmethod
    def _timer_seconds(texts: list[str]) -> int | None:
        """从「還剩0:17:05」取剩余秒数；没有倒计时返回 None。兼容 H:MM:SS 与 M:SS。"""
        for t in texts:
            for raw in _s._TIMER.findall(t.replace(" ", "")):
                parts = [p for p in re.split(r"[:：]", raw) if p != ""]
                try:
                    nums = [int(p) for p in parts]
                except ValueError:
                    continue
                if len(nums) == 3:
                    return nums[0] * 3600 + nums[1] * 60 + nums[2]
                if len(nums) == 2:
                    return nums[0] * 60 + nums[1]
        return None

