import os
import threading
import time
from pathlib import Path

from PIL import Image

from game_loading import (LOADING_ROI, GameLoadingTimeout, GameLoadingUnverified,
                          has_loading_ink, read_loading)

# 画面帧只保留"当前画面"语义：每轮覆盖写同一路径；跨 job 的旧帧由 cleanup_loading_frames 收尾清。
KEEP_LOADING_FRAMES = 5
STALE_LOADING_SECONDS = 24 * 3600

# ① 已在游戏内且非 loading 时的降频倍数（基准 1.0s → 2.5s）。loading 轮与前台刚
# 变化的轮次必须留在基准 1.0s，否则会漏掉 2–3 秒就消失的弹窗。
IDLE_SCALE = 2.5
# ② 前台状态每 N 轮才问一次 dumpsys；前台刚变化时当轮必跑。
FOREGROUND_CHECKS_EVERY = 3

# ③ 截帧失败不见得是断连：2026-12-11 19:10:02 / 19:14:52 两次都是 adb 侧单次
# get-state 空回（`child return error` → `AdbControlUnitMgr::screencap re-connect
# failed`），下一次截图其实就恢复了，但旧逻辑一次 False 就抛 OSError 把整单打死。
# 现在有界重试：单轮最多抓 SHOT_ATTEMPTS 次，间隔用可被 close() 打断的 wait。
SHOT_ATTEMPTS = 3
SHOT_RETRY_SECONDS = 0.6


class GameLoadingCancelled(RuntimeError):
    pass


class GameForegroundLost(RuntimeError):
    """已进入游戏的任务返回系统桌面，原动作必须保留，不继续等待许可。"""
    error_phase = "game_exit"

    def __init__(self, evidence):
        self.evidence = evidence
        super().__init__("游戏已离开前台回到系统桌面；保留原输入意图，停止本任务")


class GameCheckpointFailed(RuntimeError):
    """原脚本已记错并退出；父Engine持锁恢复，不重放原任务。"""
    error_phase = "checkpoint_failed"
    evidence = None


CHECKPOINT_FAILED_RC = 78


class GameConnectionPending(GameCheckpointFailed):
    error_phase = "connection_pending"


class GameLoadingMonitor:
    def __init__(self, nav, frame_path, *, interval=1.0, timeout=600,
                 clock=time.monotonic, cancel_event=None, address=None):
        self._nav = nav
        self._address = address
        self._home_component = nav.resolve_home_component(**({"address": address} if address is not None else {}))
        # 同一 job 内这一个路径就是全部帧：_scan 每轮覆盖写，不按轮次换名。
        self._frame_path = os.fspath(frame_path)
        self._interval = interval
        # 0 间隔（测试）跟着乘 0，仍然是「不等待」；生产 1.0s 时降到 2.5s。
        self._idle_interval = interval * IDLE_SCALE
        self._timeout = timeout
        self._clock = clock
        self._cancel_event = cancel_event
        self._stop = threading.Event()
        self._changed = threading.Condition()
        self._thread = None
        self._scanned = False
        self._game_ready = False
        self._game_seen = False
        self._launcher_starting = False
        self._foreground_transition = False
        self._observation = "unscanned"
        self._marker_reason = None
        self._loading_since = None
        self._paused_seconds = 0.0
        self._ended_at = None
        self._error = None
        # ② 前台状态的复用：距上次 dumpsys 的轮数、上一轮结论、以及「刚变化」标记。
        # 初值取满，保证首轮必定真查一次，_last_foreground 之后才有值可复用。
        self._foreground_checks = FOREGROUND_CHECKS_EVERY - 1
        self._foreground_changed = False
        self._last_foreground = None
        self._last_kind = None

    def _cancelled(self):
        return self._cancel_event is not None and self._cancel_event.is_set()

    def _stopping(self):
        return self._stop.is_set() or self._cancelled()

    def _start(self):
        if self._thread is None and not self._stopping():
            self._thread = threading.Thread(
                target=self._scan, name="game-loading-monitor", daemon=True
            )
            self._thread.start()

    def __enter__(self):
        with self._changed:
            self._start()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    def _finish(self, now):
        if self._ended_at is None:
            self._ended_at = now
        self._stop.set()
        self._changed.notify_all()

    def _scan(self):
        try:
            while not self._stopping():
                path = self._frame_path
                # 单次截图失败不立刻判死，先在同一轮里重试；重试用尽才上报。
                for attempt in range(1, SHOT_ATTEMPTS + 1):
                    if self._nav.shot(path):
                        break
                    if self._stopping():
                        return
                    if attempt < SHOT_ATTEMPTS:
                        self._stop.wait(SHOT_RETRY_SECONDS)
                else:
                    raise OSError(f"加载检查截图失败：{path}")
                if self._stopping():
                    return
                with Image.open(path, formats=("PNG",)) as frame:
                    frame.load()
                    size = frame.size
                    # ③ 先在本帧 ROI 上粗筛字形色：不命中就不跑 OCR（判据仍在下面原样保留）。
                    ink = has_loading_ink(frame) if size == (720, 1280) else True
                if self._stopping():
                    return
                # ② dumpsys 不必每轮：每 FOREGROUND_CHECKS_EVERY 轮一次；前台刚变化时当轮必跑。
                if self._foreground_changed or self._foreground_checks >= FOREGROUND_CHECKS_EVERY - 1:
                    foreground = self._nav.foreground_state_for_home(
                        self._home_component, **({"address": self._address} if self._address is not None else {}))
                    if self._stopping():
                        return
                    kind = foreground["kind"]
                    self._foreground_checks = 0
                    self._foreground_changed = kind != self._last_kind
                    self._last_kind = kind
                    self._last_foreground = foreground
                else:
                    self._foreground_checks += 1
                    foreground = self._last_foreground
                    kind = self._last_kind
                marker_reason = None
                if kind in ("launcher", "transition"):
                    observation = kind
                elif kind == "game" and size == (720, 1280):
                    if ink:
                        blocks = self._nav.ocr_saved_frame(path, LOADING_ROI, scale=3)
                        if self._stopping():
                            return
                        try:
                            observation = "loading" if read_loading(self._nav, path, blocks) else "clear"
                        except GameLoadingUnverified as exc:
                            # 首个疑似加载帧同样阻止输入，等下一张新帧；不把低分当clear或已核实loading。
                            observation = "pending_loading" if self._loading_since is None else "pending_clear"
                            marker_reason = str(exc)
                    else:
                        observation = "clear"     # ROI 无字形色 = 原判据「无 now/loading 候选」
                else:
                    raise RuntimeError(
                        f"加载检查场景不支持：kind={kind!r}, component={foreground['component']!r}, "
                        f"size={size!r}, frame={path}；要求720×1280游戏或系统HOME")
                with self._changed:
                    if self._stopping():
                        return
                    now = self._clock()
                    # ① 只有「在游戏里 + 已明确非 loading + 前台没刚变化」才降频。
                    next_scan = time.monotonic() + (
                        self._idle_interval
                        if kind == "game" and observation == "clear" and not self._foreground_changed
                        else self._interval)
                    self._scanned = True
                    self._game_ready = kind == "game"
                    self._game_seen = self._game_seen or self._game_ready
                    self._launcher_starting = kind == "launcher"
                    self._foreground_transition = kind == "transition"
                    self._observation = observation
                    self._marker_reason = marker_reason
                    if observation in ("loading", "pending_loading") and self._loading_since is None:
                        self._loading_since = now
                    elif observation in ("clear", "launcher", "transition") and self._loading_since is not None:
                        self._paused_seconds += now - self._loading_since
                        self._loading_since = None
                    if self._game_seen and self._launcher_starting:
                        self._error = GameForegroundLost(path)
                        self._finish(now)
                        return
                    if self._loading_since is not None:
                        elapsed = now - self._loading_since
                        if elapsed >= self._timeout:
                            self._error = GameLoadingTimeout(path, elapsed)
                            self._finish(now)
                            return
                    self._changed.notify_all()
                while not self._stopping():
                    remaining = next_scan - time.monotonic()
                    if remaining <= 0:
                        break
                    delay = min(remaining, 0.2) if self._cancel_event is not None else remaining
                    self._stop.wait(delay)
        except BaseException as exc:
            with self._changed:
                if not self._stopping():
                    self._error = exc
                    self._finish(self._clock())
        finally:
            with self._changed:
                if not self._stop.is_set():
                    self._finish(self._clock())

    def snapshot(self):
        with self._changed:
            loading = self._loading_since is not None
            paused_seconds = self._paused_seconds
            if loading:
                now = self._clock() if self._ended_at is None else self._ended_at
                paused_seconds += now - self._loading_since
            return {
                "loading": loading,
                "paused_seconds": paused_seconds,
                "error": self._error,
                "scanned": self._scanned,
                "game_ready": self._game_ready,
                "launcher_starting": self._launcher_starting,
                "foreground_transition": self._foreground_transition,
                "observation": self._observation,
                "marker_reason": self._marker_reason,
            }

    def wait_ready(self):
        with self._changed:
            self._start()
            while True:
                if self._cancelled():
                    raise GameLoadingCancelled("加载监控已取消")
                if self._error is not None:
                    raise self._error
                if self._stop.is_set():
                    raise RuntimeError("加载监控已关闭")
                if self._scanned and self._game_seen and self._launcher_starting:
                    raise GameForegroundLost(self._frame_path)
                if self._scanned and self._game_ready and self._loading_since is None:
                    return
                self._changed.wait(0.2 if self._cancel_event is not None else None)

    def close(self):
        with self._changed:
            self._finish(self._clock())
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()


def cleanup_loading_frames(root, *, keep=KEEP_LOADING_FRAMES, stale_seconds=STALE_LOADING_SECONDS,
                           now=None):
    """清理 _debug/loading 里旧 job 的画面帧，返回 (已删, 仍留)。

    判据保守，三条件同时成立才删：不属最近 keep 个 job、没被任何同类 JSON 记录点名
    （超时/失去前台的 error.evidence 会引用原帧）、且已超过 stale_seconds。目录缺失按 0 处理；
    unlink 失败原样抛给调用方打印。
    """
    directory = Path(root) / "_debug" / "loading"
    frames = sorted((path for path in directory.glob("*.png") if path.is_file()),
                    key=lambda path: path.stat().st_mtime, reverse=True)
    if len(frames) <= keep:
        return 0, len(frames)
    referenced = "\n".join(path.read_text(encoding="utf8") for path in directory.rglob("*.json")
                           if path.is_file() and path.stat().st_size <= 65536)
    now = time.time() if now is None else now
    deleted = 0
    for path in frames[keep:]:
        if path.name in referenced or now - path.stat().st_mtime < stale_seconds:
            continue
        path.unlink()
        deleted += 1
    return deleted, len(frames) - deleted
