"""状态机导航共用的底层工具：整屏 OCR、点击、关键词查找。

设计原则：
  * 每次判断都基于**当场 OCR**，不依赖上一步是否成功；
  * 只点「有明确文案对应」的按钮，找不到就等，绝不盲点屏幕中央（会点坏游戏状态）；
  * OCR 走**常驻进程**（tools/ocr_server.py）：一次建连后每次识别百毫秒级，
    因为有些画面（比如进育成时的活动公告）只存在 2~3 秒。
    常驻进程不可用时自动退回「每次起一个 ocr_dump.py」的老路，功能不受影响。
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
import atexit
import hashlib
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import task_input_gate

from device import PKG as GAME_PACKAGE, load_runtime_config, resolve_mumu_address
from device_config import DeviceConfig, DeviceConfigError


ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable


_DEVICE_TARGET_TTL = 60.0
_device_lock = threading.Lock()

# 判屏每秒都在调 ocr/shot/back，同一处坏掉会刷满整个日志：
# 每个 key 只报一次，修好后重启进程再报。
_WARNED: set[str] = set()
_WARN_LOCK = threading.Lock()


def _warn_once(key: str, msg: str) -> None:
    """同一失败点只打印一次（key 自取，文案由调用方写清是什么坏了）。"""
    with _WARN_LOCK:
        if key in _WARNED:
            return
        _WARNED.add(key)
    print(f"⚠️ {msg}", flush=True)


# (会话配置对象, 值, 时间)：按对象身份比对，换了导航目标自然不复用。
_cfg_cache: "tuple[object, object, float] | None" = None
_addr_cache: "tuple[object, str, float] | None" = None


def clear_device_cache() -> None:
    """丢掉进程内的设备配置/地址缓存（设备重连、换实例后显式触发）。"""
    global _cfg_cache, _addr_cache
    with _device_lock:
        _cfg_cache = None
        _addr_cache = None


def _device_config(session_config):
    """``load_runtime_config``：会读配置文件，进程内缓存 60 秒。失败不写缓存。"""
    global _cfg_cache
    with _device_lock:
        if (_cfg_cache is not None and _cfg_cache[0] is session_config
                and time.monotonic() - _cfg_cache[2] < _DEVICE_TARGET_TTL):
            return _cfg_cache[1]
        cfg = load_runtime_config(config=session_config)
        _cfg_cache = (session_config, cfg, time.monotonic())
        return cfg


def _device_address(cfg, session_config) -> str:
    """``resolve_mumu_address``：每次都起一个 mumu 子进程，进程内缓存 60 秒。"""
    global _addr_cache
    with _device_lock:
        if (_addr_cache is not None and _addr_cache[0] is session_config
                and time.monotonic() - _addr_cache[2] < _DEVICE_TARGET_TTL):
            return _addr_cache[1]
        address = resolve_mumu_address(config=cfg)
        _addr_cache = (session_config, address, time.monotonic())
        return address


def _adb_read(*args: str, address=None) -> str:
    session_config = _navigation.get().config
    cfg = _device_config(session_config)
    if address is None:
        address = _device_address(cfg, session_config)
    elif session_config is not None and address != _device_address(cfg, session_config):
        raise DeviceConfigError("adb_address: navigation target conflict")
    result = subprocess.run(
        [str(cfg.adb_executable), "-s", address, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    output = result.stdout
    if result.returncode != 0:
        raise RuntimeError(
            f"adb {' '.join(args)} 失败: returncode={result.returncode}, "
            f"stdout={output!r}, stderr={(result.stderr or '')!r}"
        )
    return output


def _expand_component(raw: str) -> str:
    package, cls = raw.split("/", 1)
    if cls.startswith("."):
        cls = package + cls
    elif "." not in cls:
        cls = package + "." + cls
    return f"{package}/{cls}"


def _components_from_output(output: str) -> list[str]:
    import re
    raw = re.findall(
        r"(?<![A-Za-z0-9_.$])([A-Za-z][A-Za-z0-9_.]*/[A-Za-z_.][A-Za-z0-9_.$]*)",
        output,
    )
    return [_expand_component(item) for item in raw]


def _unique_component(output: str, *, source: str) -> str:
    components = list(dict.fromkeys(_components_from_output(output)))
    if len(components) != 1:
        raise RuntimeError(
            f"{source}组件解析失败: candidates={components!r}, output={output!r}"
        )
    return components[0]


def _current_focus_component(output: str) -> str | None:
    lines = [line for line in output.splitlines() if "mCurrentFocus" in line]
    if len(lines) != 1:
        raise RuntimeError(
            f"mCurrentFocus解析失败: lines={lines!r}, output={output!r}"
        )
    if lines[0].strip() == "mCurrentFocus=null":
        return None
    return _unique_component(lines[0], source="mCurrentFocus")


def resolve_home_component(*, address=None):
    home_output = _adb_read(
        "shell", "cmd", "package", "resolve-activity", "--brief",
        "-a", "android.intent.action.MAIN", "-c", "android.intent.category.HOME",
        **({"address": address} if address is not None else {}),
    )
    return _unique_component(home_output, source="HOME")


def foreground_state_for_home(home_component, *, address=None):
    window_output = _adb_read("shell", "dumpsys", "window",
                              **({"address": address} if address is not None else {}))
    component = _current_focus_component(window_output)
    if component is None:
        kind = "transition"
    elif component.split("/", 1)[0] == GAME_PACKAGE:
        kind = "game"
    elif component == home_component:
        kind = "launcher"
    else:
        kind = "other"
    return {"kind": kind, "component": component, "home_component": home_component}


def foreground_state():
    return foreground_state_for_home(resolve_home_component())


def env() -> dict:
    e = dict(os.environ)
    e["PYTHONUTF8"] = "1"
    e["PYTHONIOENCODING"] = "utf-8"
    e.setdefault("PYTHONPATH", str(ROOT / "py_libs"))
    path = _navigation.get().config_path
    if path is not None:
        e["MAA_DEVICE_CONFIG"] = str(path)
    for key in ("MAAUMA_RECOVERY_OWNER", "MAAUMA_RECOVERY_ADDRESS", "MAAUMA_RECOVERY_SESSION"):
        e.pop(key, None)
    e.update(_recovery_env.get())
    return e


_recovery_env = ContextVar("recovery_env", default={})


class _Server:
    """常驻 ocr_server.py 的瘦客户端（带读超时，挂了就换回慢路径）。"""

    def __init__(self, timeout: float = 25.0):
        self.timeout = timeout
        self.dead = False
        self.q: queue.Queue = queue.Queue()
        self.io_lock = threading.Lock()
        self.proc = subprocess.Popen(
            [PY, "-u", str(ROOT / "tools" / "ocr_server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1, env=env(),
        )
        threading.Thread(target=self._pump, daemon=True).start()
        hello = self._read(self.timeout)
        if not hello or not hello.get("ok"):
            self.dead = True
            self.close()
            if hello and "config_error" in hello:
                raise DeviceConfigError(hello["config_error"])
            raise RuntimeError("ocr_server 启动失败")

    def _pump(self) -> None:
        try:
            for line in self.proc.stdout:
                self.q.put(line)
        except Exception:
            pass
        finally:
            self.q.put(None)

    def _read(self, timeout: float) -> dict | None:
        try:
            line = self.q.get(timeout=timeout)
        except queue.Empty:
            return None
        if line is None:
            return None
        line = line.strip()
        if not line.startswith("{"):
            return None
        try:
            return json.loads(line)
        except Exception as exc:
            # 「解析失败」和「没输出」都返回 None，但 OCR 服务是坏了还是只是慢，全看这一行
            _warn_once("ocr-server-json",
                       f"OCR 服务响应不是合法 JSON，本次按「没响应」处理"
                       f"（{type(exc).__name__}: {exc}）：{line[:160]!r}")
            return None

    def call(self, cmd: str) -> dict | None:
        with self.io_lock:
            if self.dead or self.proc.poll() is not None:
                self.dead = True
                return None
            try:
                self.proc.stdin.write(cmd + "\n")
                self.proc.stdin.flush()
            except Exception:
                self.dead = True
                return None
            resp = self._read(self.timeout)
            if resp is None:
                self.dead = True
            return resp

    def close(self) -> None:
        try:
            if self.proc.poll() is None:
                try:
                    self.proc.stdin.write("quit\n")
                    self.proc.stdin.flush()
                except Exception:
                    pass
                self.proc.wait(timeout=3)
        except Exception:
            try:
                self.proc.kill()
                self.proc.wait(timeout=3)
            except Exception:
                pass


@dataclass
class _Navigation:
    config: DeviceConfig | None = None
    config_path: Path | None = None
    server: _Server | None = None
    failed: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)


_navigation = ContextVar("navigation", default=_Navigation())


@contextmanager
def configured_navigation(config):
    """独立 OCR 会话；子进程只看到本次已校验配置的快照。"""
    # 不起目录：TemporaryDirectory 建的目录在沙箱里是 0o700，子进程判死、退出 rmtree 抛 rc1。
    # 只有一个配置文件，直接落 %TEMP% 根，uuid4 唯一名避让并发，finally 只 unlink。
    # 写入也受 finally 管辖，写失败不留残片。
    path = Path(tempfile.gettempdir()) / f"uma-device-{uuid.uuid4().hex}.json"
    try:
        path.write_text(json.dumps({"schema_version": 1, **asdict(config)}, default=str),
                        encoding="utf-8")
        token = _navigation.set(_Navigation(config, path))
        try:
            yield
        finally:
            try:
                _shutdown()
            finally:
                _navigation.reset(token)
    finally:
        path.unlink(missing_ok=True)


def server() -> _Server | None:
    """懒启动本会话的 OCR 服务；普通启动故障交给原慢路径。"""
    session = _navigation.get()
    if session.config is not None:
        # 每屏 OCR/tap 都会走这里，配置校验经缓存，不再每次起 mumu 子进程
        _device_address(_device_config(session.config), session.config)
    with session.lock:
        if session.failed:
            return None
        if session.server is None:
            try:
                session.server = _Server()
            except DeviceConfigError:
                raise
            except Exception:
                session.failed = True
                return None
        return None if session.server.dead else session.server


def _shutdown() -> None:
    session = _navigation.get()
    if session.server is not None:
        session.server.close()
        session.server = None


atexit.register(_shutdown)


def shot(path: str) -> bool:
    """把当前画面存成 PNG（走常驻进程，不额外起进程）。

    用途：给识别方案攒「金标图集」。模板认屏需要每个屏若干张真实截图来
    量 TP/FP，而这些图只能在跑任务时顺手截 —— 事后补是补不到的。
    """
    s = server()
    if s is None:
        return False
    try:
        resp = s.call(f"shot {path}")
        return bool(resp and resp.get("ok"))
    except Exception as exc:
        _warn_once("nav-shot",
                   f"截图失败，这一帧没有画面（{type(exc).__name__}: {exc}）：{path}")
        return False


# 上一步的动作说明（谁点的谁写，navtrace 直接读）。
# 这样做是为了不在每个判屏分支里手工埋日志——那样一定会漏。
_LAST_ACTION: list[str] = [""]


def last_action() -> str:
    return _LAST_ACTION[0]


def _note_action(desc: str) -> None:
    _LAST_ACTION[0] = desc


def ocr(roi: str | None = None) -> list[dict]:
    """整屏 OCR，返回 [{text, score, box}]；失败返回空列表。"""
    s = server()
    if s is not None:
        resp = s.call("ocr" if not roi else f"ocr {roi}")
        if resp and resp.get("ok"):
            return [b for b in (resp.get("blocks") or []) if b.get("box")]
    # 慢路径：每次起一个 ocr_dump.py
    argv = [PY, str(ROOT / "tools" / "ocr_dump.py"), "--json"]
    if roi:
        argv += ["--roi", roi]
    try:
        result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=20, env=env())
    except (OSError, subprocess.SubprocessError) as exc:
        _warn_once("ocr-dump-run",
                   f"ocr_dump 子进程起不来或超时，本次按「整屏没文字」处理"
                   f"（{type(exc).__name__}: {exc}）｜roi={roi or '全屏'}")
        return []
    if result.returncode == 2:
        raise DeviceConfigError("ocr_dump: device configuration rejected")
    out = result.stdout or ""
    i = out.find("[")
    if i < 0:
        return []
    try:
        blocks = json.loads(out[i:])
    except Exception as exc:
        _warn_once("ocr-dump-json",
                   f"ocr_dump 输出的 JSON 解析失败，本次按「整屏没文字」处理"
                   f"（{type(exc).__name__}: {exc}）｜roi={roi or '全屏'}"
                   f"｜截到的东西：{out[i:i + 200]!r}")
        return []
    return [b for b in blocks if isinstance(b, dict) and b.get("box")]


def ocr_saved_frame(path: str, roi: tuple[int, int, int, int], scale: int = 1, *, only_rec=False) -> list[dict]:
    """Recognize a bounded crop of an existing frame; never recapture on failure."""
    s = server()
    if s is None:
        raise OSError("保存帧OCR服务不可用，不能将失败视为空白画面")
    request = {"path": str(path), "roi": list(roi), "scale": scale, "only_rec": only_rec}
    resp = s.call("ocr_file_scaled " + json.dumps(request, ensure_ascii=False))
    if not resp or not resp.get("ok"):
        raise OSError(f"保存帧OCR失败：{path}，ROI={roi}，响应={resp!r}")
    return [b for b in (resp.get("blocks") or []) if isinstance(b, dict) and b.get("box")]


class TapResultUnknown(RuntimeError):
    """点击可能已送到设备但回执不明：禁止重放，必须按「结果未知」处理。

    与明确失败分开：没有输入通道、`tap_checked` 尚无协议、设备配置被拒都说明点击
    没有发生；本类型说明「可能已经点下去」。商店付款只有后者必须留下派发记录，
    否则钱已经出去而核账永远读不到 `payment_dispatched`。仍是 `RuntimeError`
    子类，既有 `except RuntimeError` 的调用方语义不变；`tap*` 的返回值仍是 `None`。
    """


def tap_checked(x, y, *, wait, before_input):
    """Standalone IPC has no restricted final-validation contract: fail closed.

    Use the original Engine-owned session capability in-process. Never serialize
    a Python callback, call it before IPC, or fall back to tap/gui.
    """
    raise RuntimeError("独立nav_lib尚无受限跨进程最终验证协议；禁止输入，使用原Engine同进程受限session")


_SETTLE_POLL = 0.2


def _frame_sha(path: str) -> str | None:
    """取一帧并返回它的轻量指纹（帧文件字节的 sha256）；没有画面返回 None。

    不解码、不识别，只哈希已存帧的字节：这是点击后「画面动没动」的最小代价探针。
    `shot()` 在 dry-run / OCR 服务不可用时返回 False，本函数据此返回 None。
    """
    if not shot(path):
        return None
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _settle(wait: float, baseline: str | None, path: str) -> None:
    """以 wait 为总预算轮询画面：画面一变立即返回，预算用尽也返回。

    原来是无条件 `time.sleep(wait)`（调用方常传 1.2~3.5），等于每次点击都交固定税；
    而画面其实往往 0.2s 就换了，之后的时间是白等。这里只决定「什么时候回去看」，
    看到什么仍由调用方的 OCR 判定，判定阈值/坐标一个都不动。
    下限是 **一轮** `_SETTLE_POLL`，不退化成 0 睡：点击后立刻识屏会读到还没翻页的旧帧。
    `baseline` 为 None（dry-run / 无画面）时退回原盲睡，行为与改动前一致。
    """
    if wait <= 0:
        return
    if baseline is None:
        time.sleep(wait)
        return
    deadline = time.monotonic() + wait
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(_SETTLE_POLL, remaining))
        current = _frame_sha(path)
        # 取帧失败（None）不算画面变化，让剩余预算继续轮询，避免一次抖动就提前收工。
        if current is not None and current != baseline:
            return


def tap(x, y, wait: float = 1.2, *, input_window=None) -> None:
    task_input_gate.wait_ready()
    s = server()
    frame = str(Path(tempfile.gettempdir()) / f"uma-settle-{uuid.uuid4().hex}.png")
    try:
        # 点击前留下基线帧：之后画面任何变化都说明这一下已经有反应，可以马上回去识屏。
        # 放点击之前是因为点击效果通常要隔一两帧才开始，先取才不会把变化算进基线。
        baseline = _frame_sha(frame) if s is not None else None
        if input_window is not None:
            # 进程启动/管道排队可能耗尽凭证；必须由接收方在实际点击前复核。
            if s is None:
                raise RuntimeError("缺少可复核期限的输入通道，拒绝提交")
            task_input_gate.require_input_window(*input_window)
            start, end = input_window
            resp = s.call(f"tap-before {int(x)} {int(y)} {start} {end}")
            if not resp or resp.get("ok") is not True:
                # 接收方复核后仍回不确定：可能已点下去，按未确认派发处理。
                raise TapResultUnknown("限时输入被拒绝或回执未知，禁止重发")
            _settle(wait, baseline, frame)
            return
        done = False
        _note_action(f"点({int(x)},{int(y)})")
        if s is not None:
            resp = s.call(f"tap {int(x)} {int(y)}")
            if not resp or not resp.get("ok"):
                raise TapResultUnknown("点击结果未知；拒绝重放以避免重复点击，请重新识屏")
            done = True
        if not done:
            result = subprocess.run([PY, str(ROOT / "tools" / "gui.py"), "tap", str(int(x)), str(int(y))],
                           capture_output=True, env=env())
            if result.returncode == 2:
                raise DeviceConfigError("gui: device configuration rejected")
            if result.returncode != 0:
                # 非 0 退出：输入进程可能已经点过，只是没回报，按未确认派发处理。
                raise TapResultUnknown(
                    f"gui 点击回执未知（rc={result.returncode}）；拒绝重放以避免重复点击")
        _settle(wait, baseline, frame)
    finally:
        Path(frame).unlink(missing_ok=True)


def text_of(blocks: list[dict]) -> str:
    return "".join(b["text"] for b in blocks).replace(" ", "")


def find(blocks: list[dict], *keys: str, near_y: int | None = None) -> dict | None:
    """找第一个文本包含任一关键词的块。near_y 给了就优先靠近该纵坐标的。"""
    cands = []
    for b in blocks:
        t = b["text"].replace(" ", "")
        if any(k in t for k in keys):
            cands.append(b)
    if not cands:
        return None
    if near_y is not None:
        cands.sort(key=lambda b: (abs(b["box"][1] - near_y), -b["score"]))
    else:
        cands.sort(key=lambda b: -b["score"])
    return cands[0]


def center(b: dict) -> tuple[int, int]:
    x, y, w, h = b["box"]
    return x + w // 2, y + h // 2


def tap_box(b: dict, why: str = "", wait: float = 1.2, *, input_window=None) -> None:
    x, y = center(b)
    desc = f"点「{b['text']}」({x},{y})" + (f"  [{why}]" if why else "")
    print(f"  → {desc}", flush=True)
    if input_window is None:
        tap(x, y, wait=wait)
    else:
        tap(x, y, wait=wait, input_window=input_window)
    _note_action(desc)          # 放在 tap 之后：用具体描述覆盖 tap() 里的通用描述


def tap_at(x: int, y: int, why: str = "", wait: float = 1.2) -> None:
    desc = f"点固定位置 ({x},{y})" + (f"  [{why}]" if why else "")
    print(f"  → {desc}", flush=True)
    tap(x, y, wait=wait)
    _note_action(desc)


def has(blocks: list[dict], *keys: str) -> bool:
    t = text_of(blocks)
    return any(k in t for k in keys)


# ---------------------------------------------------------------- 遮罩层处理
# 过夜 / 跨日 / 长时间不动之后，游戏会连环弹一堆**非页面**的遮罩：
#   日期已變更 → 登入獎勵（GET! / 已獲得以上內容）→ 維護結束公告 → 新卡池公告
# 这些层没有「标题关键词」可认，不处理就会让每个状态机都卡在「未识别画面」干等。
# 注意：**不要**把「活動舉辦中」放进来。它是首页常年挂着的横幅，
# 几乎每个正常页面背景里都有，放进来会把「編組支援」这类正常页判成遮罩，
# 于是去点右上角 X / 关闭，把用户正在操作的页面关掉。
OVERLAY_WORDS = (
    "公告", "維護", "登入獎勵", "登久逸勵", "日期已變更", "變更日期",
    "已獲得以上內容", "更新情報",
)


def looks_like_overlay(blocks: list[dict]) -> bool:
    t = text_of(blocks)
    return any(w in t for w in OVERLAY_WORDS)


def dismiss(blocks: list[dict], level: int) -> str:
    """按「层级」尝试关掉遮罩，返回这次做了什么（给日志用）。

    层级从 0 递增，调用方把「同一画面重复次数」传进来即可，避免死循环：
      0: 有文字按钮就点（繼續/關閉/確定/OK）
      1: 奖励面板底部的关闭区
      2: 右上角 X
      3: 屏幕底部中央
    """
    # 只认"中性/推进"类按钮。曾经把「確定」放进来，结果一键点了
    # 「確定不選擇劇本技能進化」，直接把进化流程跳过去了。
    btn = find(blocks, "繼續", "關閉", "OK", "知道了")
    if btn and level == 0:
        tap_box(btn, "关闭遮罩")
        return "按钮"
    t = text_of(blocks)
    if level <= 1 and ("已獲得以上內容" in t or "登入獎勵" in t or "登久逸勵" in t):
        tap_at(360, 1230, "奖励面板 → 关闭")
        return "奖励面板底部"
    if level <= 2:
        tap_at(690, 68, "右上角关闭")
        return "右上角"
    tap_at(360, 1230, "底部中央")
    return "底部中央"


# ---------------------------------------------------------------- 卡死分级自愈
# 为什么分级：脚本整夜无人值守，"同一屏反复出现"是最常见的卡死形态。
# 一上来就按返回键会把正常流程也打断（比如结算页本来就要等动画），
# 所以从"最轻的动作"开始逐级加码，只有前面几级都无效才动返回键。
HEAL_LEVELS = (
    "点屏内推进键",        # 0 繼續/關閉/確定/OK/知道了
    "点奖励面板关闭区",     # 1 底部大片关闭区
    "点右上角 X",          # 2 通用关闭
    "点系统返回键",        # 3 adb keyevent 4
    "回主页后重来",        # 4 逃不出去了，先把界面拉回主页
)


# ---------------------------------------------------------------- 跨日/活动弹窗链
# 2026-11-03 12:00 用户反馈：**跨日（每天 05:00 刷新）后会弹一整套窗**，脚本不会点，
# 于是整夜卡死在「變更日期／日期已變更」上（实测 11:19~11:54 每 5 分钟报一次
# "没能进入游戏主页"，全靠用户手动点掉）。这一套按出现顺序是：
#   變更日期(日期已變更) → 只有一顆 OK(360,832)
#   登入獎勵 → 5 個 GET! 獎勵，右下角 ⏩(655,1165) 可跳过
#   公告（「XX 故事第N話開放」）→ 關閉
DATE_CHANGE_WORDS = ("變更日期", "变更日期", "日期已變更", "日期已变更")
LOGIN_BONUS_WORDS = ("登入獎勵", "登入奖励", "登久獎勵", "登久奖励")
POPUP_OK_XY = (360, 832)          # 變更日期 的 OK
POPUP_SKIP_XY = (655, 1165)       # 登入獎勵 的 ⏩


def research_increase_continue(blocks: list[dict]) -> dict | None:
    """Only the factor-research progress overlay's explicit continue button."""
    t = text_of(blocks)
    if not all(w in t for w in ('因子研究', '研究量條提升', '量條上升率')):
        return None
    if any(w in t for w in ('消耗', '寶石', '宝石', '回復', '回复', '取消', '確定')):
        return None
    buttons = [b for b in blocks if str(b.get('text') or '').strip() == '繼續'
               and float(b.get('score') or 0) >= .7
               and 300 <= center(b)[0] <= 420 and 1070 <= center(b)[1] <= 1150]
    return buttons[0] if len(buttons) == 1 else None


def event_reward_page(blocks: list[dict]) -> bool:
    """Recognize full reward identity without authorizing a button click."""
    labels = {str(b.get("text") or "").replace(" ", "").upper() for b in blocks}
    points = {"獲得報酬", "獲得活動PT", "活動PT報酬", "目前進度", "下一個報酬"}.issubset(labels)
    # Award animation following the points page has only this large heading.
    award = [b for b in blocks if str(b.get("text") or "").replace(" ", "") == "活動報酬"
             and float(b.get("score") or 0) >= .9
             and 230 <= center(b)[0] <= 490 and 25 <= center(b)[1] <= 160
             and b["box"][2] >= 180 and b["box"][3] >= 45]
    if not points and len(award) != 1:
        return False
    return not any(w in text_of(blocks) for w in ("消耗", "花費", "花费", "回復", "回复", "取消", "購買", "购买", "寶石", "宝石"))


def event_reward_continue(blocks: list[dict]) -> dict | None:
    """Return only a uniquely verified ready reward button."""
    if not event_reward_page(blocks):
        return None
    buttons = [b for b in blocks if str(b.get("text") or "").strip() in ("繼續", "继续")
               and float(b.get("score") or 0) >= .7
               and 280 <= center(b)[0] <= 440 and 1130 <= center(b)[1] <= 1230]
    return buttons[0] if len(buttons) == 1 else None


def reward_receipt_close(blocks: list[dict]) -> dict | None:
    """Close the explicit already-received reward list, never a spending dialog."""
    labels = {str(b.get("text") or "").replace(" ", "") for b in blocks}
    if not labels.intersection({"領取完畢", "领取完毕"}) or not labels.intersection({"已領取以上報酬", "已领取以上报酬"}):
        return None
    if any(w in text_of(blocks) for w in ("消耗", "花費", "花费", "回復", "回复", "是否使用", "取消", "購買", "购买")):
        return None
    headings = [b for b in blocks if str(b.get("text") or "").replace(" ", "") in ("領取完畢", "领取完毕")
                and 240 <= center(b)[0] <= 480 and 20 <= center(b)[1] <= 140]
    buttons = [b for b in blocks if str(b.get("text") or "").replace(" ", "") in ("關閉", "关闭")
               and float(b.get("score") or 0) >= .7
               and 260 <= center(b)[0] <= 460 and 1130 <= center(b)[1] <= 1230]
    return buttons[0] if len(headings) == 1 and len(buttons) == 1 else None


def is_daily_popup(blocks: list[dict]) -> str:
    """认是不是"跨日弹窗链"上的某一屏。返回标签，不是则返回 ""。"""
    t = text_of(blocks)
    if any(w in t for w in DATE_CHANGE_WORDS):
        return "date_change"
    if any(w in t for w in LOGIN_BONUS_WORDS) or ("GET" in t and "已獲得以上內容" in t):
        return "login_bonus"
    if "開放" in t and ("故事" in t or "賽馬娘故事" in t):
        return "notice"
    # Startup news list: require its distinct header and multiple tabs, not
    # individual gacha advertisements which may occur elsewhere.
    if (any(w in t for w in ("更新公告", "更新告示"))
            and any(w in t for w in ("活動公告", "活动公告"))
            and any(w in t for w in ("遊戲異常公告", "游戏异常公告"))):
        return "notice"
    return ""


def login_reward_skip_from_frame(path: str, blocks: list[dict], *, startup_promo: bool = False) -> tuple[int, int] | None:
    """Identify a startup animation from same-frame text and skip icon."""
    text = text_of(blocks)
    anchor = '特選轉蛋舉辦中' if startup_promo else '已獲得以上內容'
    if anchor not in text or any(w in text for w in ('消耗', '花費', '是否使用', '不足', '回復', '回复')):
        return None
    try:
        import numpy as np
        from PIL import Image
        template = ROOT / 'MaaUma/assets/templates/nav/login_reward_skip.png'
        with Image.open(path) as image, Image.open(template) as sample:
            if image.size != (720, 1280) or sample.size != (72, 70):
                return None
            a = np.asarray(image.convert('RGB').crop((619, 1179, 691, 1249)), dtype=float)
            b = np.asarray(sample.convert('RGB'), dtype=float)
        # Crop only the icon interior to avoid surrounding animated pixels.
        a, b = a[8:62, 8:64], b[8:62, 8:64]
        a -= a.mean()
        b -= b.mean()
        denom = np.linalg.norm(a) * np.linalg.norm(b)
        score = float((a * b).sum() / denom) if denom else 0.0
        return (655, 1214) if score >= 0.96 else None
    except Exception:
        return None


def dismiss_daily_popup(blocks: list[dict] | None = None, level: int = 0) -> str:
    """点掉一个跨日弹窗；返回做了什么（"": 没动手）。调用方循环直到回主页。

    level 用来"先礼后兵"：第一次用真机验证过的 ⏩(655,1165)，
    同一屏反复出现时退回旧的底部坐标 (360,1230) 兜底。
    """
    b = blocks if blocks is not None else ocr()
    kind = is_daily_popup(b)
    text = text_of(b)
    if (any(word in text for word in ('新郵件', '新邮件', '未讀郵件', '未读邮件'))
            and any(word in text for word in ('用戶中心', '用户中心'))):
        cancel = [item for item in b if str(item.get('text') or '').strip() == '取消'
                  and 740 <= center(item)[1] <= 900 and center(item)[0] < 360]
        if len(cancel) != 1:
            raise RuntimeError('未读邮件提示已识别，但取消按钮未唯一核实')
        tap_box(cancel[0], '未读邮件提示 → 取消', wait=2.2)
        return '关闭未读邮件提示，未进入用户中心'
    if '已獲得以上內容' in text_of(b):
        # Even if GET/login text is visible, the reward animation has its
        # own skip icon: require text and icon from the very same frame.
        # 不起目录：TemporaryDirectory 建的目录在沙箱里是 0o700，不可写/不可列/不可删，
        # shot() 静默失败、退出时 rmtree 抛 PermissionError 顶成 rc1。帧直接落 %TEMP% 根，
        # uuid4 唯一名避让并发，finally 只 unlink。
        path = str(Path(tempfile.gettempdir()) / f'uma-login-{uuid.uuid4().hex}.png')
        try:
            if not shot(path):
                return ''
            frame_blocks = ocr_saved_frame(path, (240, 650, 240, 300), 2)
            target = login_reward_skip_from_frame(path, frame_blocks)
            if target is None:
                return ''
            tap_at(*target, '登录奖励展示 → 跳过', wait=2.2)
            return '点掉已识别的登录奖励展示（跳过）'
        finally:
            Path(path).unlink(missing_ok=True)
    if kind == "date_change":
        tap_at(*POPUP_OK_XY, "變更日期 → OK", wait=2.5)
        return "点掉「變更日期」"
    if kind == "login_bonus":
        if max(0, int(level)) == 0:
            # 2026-11-03 12:02 真机实测：点 ⏩ 能连续翻过 5 个 GET 奖励
            tap_at(*POPUP_SKIP_XY, "登入獎勵 → ⏩ 跳过", wait=2.2)
            return "点掉「登入獎勵」（⏩）"
        tap_at(360, 1230, "登入獎勵 → 底部关闭区", wait=2.2)
        return "点掉「登入獎勵」（底部兜底）"
    matches = [item for item in b if str(item.get('text') or '').strip() in ('關閉', '关闭')
               and 1000 <= center(item)[1] <= 1250 and 200 <= center(item)[0] <= 520]
    if len(matches) == 1:
        tap_box(matches[0], "公告 → 關閉", wait=2.2)
        return "点掉公告弹窗"
    return ""


def heal(blocks: list[dict], level: int) -> str:
    """卡死自愈：level 越大动作越重。返回这次做了什么（写日志用）。

    调用方把「同一屏重复出现了几次」映射成 level（repeat-1），就能做到
    "先礼后兵"：第一遍只点按钮，第三遍才按返回键，第五遍拉回主页。
    """
    lv = max(0, int(level))
    # 掉线优先：只要认到「被顶下线 / 连不上」，任何等级都先试重登。
    # 其它等级的动作在错误框上全是无效点（2026-11-02 09:06 卡了 15 次就是这么来的）。
    from connection_recovery import child_checkpoint, idle_words, REVIEW_RC
    if idle_words(text_of(blocks)):
        # 通用自愈调用方没有原账本的续跑合同，交还原意图。
        child_checkpoint()
        raise SystemExit(REVIEW_RC)
    if is_login_error(blocks):
        return "掉线重登：" + relogin()
    # 跨日弹窗优先：它们会盖在任何画面上，其它等级的动作全是无效点
    _dp = dismiss_daily_popup(blocks, lv)
    if _dp:
        return _dp
    if lv == 0:
        return dismiss(blocks, 0)
    if lv == 1:
        return dismiss(blocks, 1)
    if lv == 2:
        return dismiss(blocks, 2)
    if lv == 3:
        back()
        return "系统返回键"
    if lv == 4:
        # ⚠️ 2026-11-01 23:18 踩过：这一屏根本没有「前往主頁面/選單」，
        # ensure_home() 返回 False 却照样报"回主页"，调用方以为动过了 →
        # L4 连着点了 18 次，界面一动不动，死循环。
        # 所以这里必须按"到底做没做成"继续降级。
        if ensure_home(blocks):
            return "回主页"
        back()
        return "回主页失败 → 系统返回键"
    if lv == 5:
        # 底栏是固定组件：只有确认底栏在（有「主頁面」且数值条在）才点页签
        b = blocks if blocks is not None else ocr()
        if "主頁面" in text_of(b):
            tap_at(355, 1215, "自愈 L5：底部「主頁面」页签", wait=2.0)
            return "底部主頁面页签"
        back()
        return "自愈 L5：底栏不在 → 系统返回键"
    # L6+：连按两次返回键，把叠起来的弹窗/面板都退掉
    back()
    time.sleep(0.5)
    back()
    return "自愈 L6：连按两次返回键"


def ensure_home(blocks: list[dict] | None = None) -> bool:
    """Return home using an explicit destination label, never a broad nav-bar match."""
    b = blocks if blocks is not None else ocr()
    if dismiss_daily_popup(b):
        b = ocr()
    t = text_of(b)
    home_markers = ("劇場", "剧场")
    if "TP" in t and "/100" in t and any(k in t for k in home_markers):
        return True
    btn = find(b, "前往主頁面")
    if btn:
        tap_box(btn, "回主页")
        return True
    tab = find(b, "主頁面", near_y=1215)
    if tab:
        tap_box(tab, "底部主頁面页签")
        return True
    menu = find(b, "選單")
    if menu:
        tap_box(menu, "打开选单")
        b2 = ocr()
        home = find(b2, "主頁面")
        if home:
            tap_box(home, "回主页")
            return True
    return False


# ---------------------------------------------------------------- 资源红线
# 2026-11-01 用户更新：
#   TP / RP / 金币 —— 允许脚本自己花
#   宝石（抽卡资源）—— **绝对不许**
#   用道具恢复 TP/RP —— 必须先问用户
FORBID_WORDS = ("寶石", "宝石", "有償", "有偿")
# 商品名称不是消耗资源；买入结晶/结晶片允许，实际花掉结晶仍禁止。
_CRYSTAL = r"彩虹(?:結晶|结晶)(?:片)?"
_CRYSTAL_AMOUNT = r"[\d,，.×xX*＊:：個个枚顆颗片（）()]*"
_CRYSTAL_USE = r"(?:將使用|将使用|將消耗|将消耗|使用|消耗|花費|花费|支付|扣除)"
_CRYSTAL_SPEND = re.compile(
    _CRYSTAL_USE + r"(?:以下(?:道具|物品|資源|资源)[:：]?)?"
    + _CRYSTAL_AMOUNT + _CRYSTAL
    + "|" + _CRYSTAL + _CRYSTAL_AMOUNT + r"(?:將被|将被|を)" + _CRYSTAL_USE)


def _crystal_spend(text):
    """只认结晶作为实际消耗项；购买/兑换结晶商品的名称不命中。"""
    match = _CRYSTAL_SPEND.search("".join(text.split()))
    return match.group(0) if match else ""

ASK_WORDS = ("使用道具", "道具回復", "道具回复", "回復道具", "回复道具",
             "使用物品", "消耗道具", "補充", "补充TP", "恢復TP", "恢复TP")


def spend_guard(blocks: list[dict]) -> tuple[str, str]:
    """点「确认消耗」前的最后一道闸。

    返回 ("forbid", 词)  → 屏幕上出现宝石/有偿资源，绝不能点确认
         ("ask", 词)     → 涉及用道具恢复 TP/RP，要先问用户
         ("ok", "")      → TP/RP/金币范围内的正常消耗，可以继续
    """
    t = text_of(blocks)
    for w in FORBID_WORDS:
        if w in t:
            return "forbid", w
    crystal_spend = _crystal_spend(t)
    if crystal_spend:
        return "forbid", crystal_spend
    for w in ASK_WORDS:
        if w in t:
            return "ask", w
    return "ok", ""


# ---------------------------------------------------------------- 宝石硬防护
# 新红线里唯一「绝对不许」的东西。转蛋页/确认框长这样：
#   "轉蛋確認" "將使用1500個寶石 抽取10次…" 「抽轉蛋！」（绿色大按钮）
# 一旦识别到这类画面，唯一合法动作是**退出去**，绝不能点右侧绿色按钮。
# 单个「轉蛋」不能算：它也是首页底部导航的一个页签，否则每个页面都会被当成转蛋页。
# 这里只放**转蛋页/确认框特有**的文案。
GEM_WORDS = ("轉蛋確認", "抽轉蛋", "抽1次", "抽10次", "將使用", "個寶石", "个宝石",
             "寶石", "宝石", "付費", "有償")


# 「要花宝石」的动作词：光有「寶石」两个字不算危险，
# 因为结算的報酬页会把寶石当奖励列出来（「獲得 寶石×50」），
# 那种页面绝不能拦——拦了就会按返回键跳出结算、白丢一局。
GEM_SPEND_VERBS = ("將使用", "消耗", "抽取", "購買", "购买", "兌換", "兑换", "花費", "花费")
# 转蛋页/确认框独有的、绝不会出现在奖励页的文案
GEM_STRONG = ("轉蛋確認", "抽轉蛋", "抽1次", "抽10次")


def gem_screen(blocks: list[dict]) -> str:
    """是不是「要花宝石」的界面；是就返回命中的词，否则空串。

    判据（要同时满足才算，避免把「奖励里给了宝石」误判成危险页）：
      A) 出现转蛋页独有文案（轉蛋確認/抽1次/抽10次…），或
      B) 出现宝石字样 **并且** 出现花宝石的动作词（將使用/消耗/購買…），或
      C) 明确使用/消耗结晶。结晶作为买入商品或奖励名称不拦截。
    """
    t = text_of(blocks)
    for w in GEM_STRONG:
        if w in t:
            return w
    crystal_spend = _crystal_spend(t)
    if crystal_spend:
        return crystal_spend
    if ("寶石" in t or "宝石" in t):
        for v in GEM_SPEND_VERBS:
            if v in t:
                return f"{v}寶石"
    return ""


# ---------------------------------------------------------------- 结算/领取页闸
# 结算的報酬页把寶石当**奖励**列出来（「獲得 寶石×50」）。`spend_guard` 对
# FORBID_WORDS 是无条件命中即 forbid、也没有奖励页豁免，所以它一看到「寶石」就拦；
# 直接把它套在结算/领取页上，奖励页一出现宝石就永远领不到——而那种页面点下去
# 其实一分宝石都不会花。
# 这里换一条**结算页专用**的判据：只认「这屏真的会花资源」的证据，照样拦得住：
#   1) GEM_STRONG（轉蛋確認/抽轉蛋/抽1次/抽10次）—— 结算页上弹出的只可能是抽卡；
#   2) gem_screen()：宝石/结晶 + 支付动作词 —— 奖励页「獲得 寶石×50」没有动作词，放过；
#   3) 有償/有偿 + 支付动作词 —— 奖励名里也可能带「有償」，所以同样要动作词。
# 与 `spend_guard` 的差别只在适用页：`spend_guard` 用于「点确认就付账」的购买/抽卡
# 确认页（宁可误拦），本函数用于结算/领取页（必须放过奖励页）。两者共用
# FORBID_WORDS 与 GEM_STRONG，改词表时两边同步。
SETTLE_PAY_VERBS = GEM_SPEND_VERBS + ("使用", "支付", "扣除", "消費")


def settlement_guard(blocks: list[dict]) -> str:
    """结算/领取页专用：这屏真会花宝石/结晶就返回命中的词，否则空串。

    只在结算/领取页替代 `spend_guard`；购买/抽卡确认页仍用 `spend_guard`。
    """
    t = text_of(blocks)
    for w in GEM_STRONG:
        if w in t:
            return w
    crystal_spend = _crystal_spend(t)
    if crystal_spend:
        return crystal_spend
    paid = ""
    for w in FORBID_WORDS:
        if w in t:
            paid = w
            break
    if not paid:
        return ""
    for v in SETTLE_PAY_VERBS:
        if v in t:
            return f"{v}{paid}"
    return ""


def back() -> None:
    """按系统返回键（对话框/面板通用退出方式）。"""
    task_input_gate.wait_ready()
    session = _navigation.get()
    try:
        cfg = _device_config(session.config)          # 缓存：不再每次起 mumu 子进程
        adb, addr = str(cfg.adb_executable), _device_address(cfg, session.config)
    except Exception as exc:
        _warn_once("nav-back-cfg",
                   f"取设备配置失败，本次返回键没按下去（{type(exc).__name__}: {exc}）")
        return
    try:
        subprocess.run([adb, "-s", addr, "shell", "input", "keyevent", "4"],
                       capture_output=True, timeout=8)
    except Exception:
        pass
    time.sleep(1.2)


def swipe(x1: int, y1: int, x2: int, y2: int, ms: int = 400) -> None:
    """滑动（列表翻页用）。常驻进程只认 ocr/tap/shot，滑动只好走 adb。

    2026-11-01 23:40 加：进化页的 技能進化② 有时在折叠区，需要往下滑才看得到。
    """
    task_input_gate.wait_ready()
    session = _navigation.get()
    cfg = _device_config(session.config)
    adb, addr = str(cfg.adb_executable), _device_address(cfg, session.config)
    subprocess.run([adb, "-s", addr, "shell", "input", "swipe",
                    str(x1), str(y1), str(x2), str(y2), str(ms)],
                   capture_output=True, timeout=8, check=True)
    time.sleep(0.9)


# ---------------------------------------------------------------- 掉线重登
# 2026-11-02 09:11 实测：另一台设备登录后，游戏弹
#   「連線整合錯誤 / 由於已在其他裝置上登入，將返回標題畫面」+ 按钮「返回標題」
# 手动走通的完整链路（约 45 秒）：
#   返回標題(358,833) → Cygames 閃屏 → 標題頁 TAP TO START(360,900)
#   → 遊戲啟動中(xx%) → NowLoading → 主頁面
LOGIN_ERR_WORDS = (
    "已在其他裝置上登入", "已在其他设备上登入",
    "連線整合錯誤", "连线整合错误",
)
LOGIN_BACK_TO_TITLE = (358, 833)   # 错误框唯一按钮
LOGIN_TAP_TO_START = (360, 900)    # 标题页轻点任意处


def is_login_error(blocks: list[dict] | None) -> bool:
    """这一屏是不是「被顶下线 / 连不上服务器」的错误框。"""
    if blocks is None:
        blocks = ocr()
    t = text_of(blocks)
    return any(w in t for w in LOGIN_ERR_WORDS)


def wait_title_home(observe, start, timeout, *, started=False, sleep=None):
    """返回标题可能仍在途。单次启动后只等可验证的主页。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        page = observe(started)
        if page == "home":
            return True
        if page == "error":
            return False
        if page == "title" and not started:
            started = True
            start()
        (sleep or time.sleep)(2)
    return False


def relogin(timeout: float = 180.0) -> str:
    """掉线自愈：从错误框一路点回主页面。返回一句说明（供日志用）。

    只在"被顶下线/连不上"时调用。绝不在正常界面上乱点：
    第一步必须先认到错误框（或标题页），否则直接返回，什么都不做。
    """
    from game_maintenance import GameMaintenance, leave_maintenance

    def read_login_frame():
        blocks = ocr()
        if leave_maintenance(blocks, tap_at):
            raise GameMaintenance
        return blocks

    t0 = time.time()
    blocks = read_login_frame()
    t = text_of(blocks)
 
    # ① 错误框 → 回到标题
    if any(w in t for w in LOGIN_ERR_WORDS):
        b = find(blocks, "返回標題", "返回标题")
        if b is not None:
            tap_box(b, "掉线 → 返回標題")
        else:
            tap_at(*LOGIN_BACK_TO_TITLE, "掉线 → 返回標題(固定坐标)")
        time.sleep(5.0)

    def observe(started):
        blocks = read_login_frame()
        t = text_of(blocks)
        if "主頁面" in t and "/100" in t:
            return "home"
        if dismiss_daily_popup(blocks):
            return "wait"
        if "TAPTOSTART" in t.upper().replace(" ", "") or "點擊畫面" in t or "点击画面" in t:
            return "title"
        if started:
            if any(w in t for w in ("通訊錯誤", "通讯错误", "連線中斷", "连线中断")):
                return "error"
            btn = find(blocks, "繼續", "關閉", "確定", "知道了", "OK")
            if btn is not None and looks_like_overlay(blocks):
                tap_box(btn, "重登途中 → 关掉遮罩")
        return "wait"

    if wait_title_home(observe, lambda: tap_at(*LOGIN_TAP_TO_START, "标题页 → TAP TO START", wait=4),
                       max(0, timeout - (time.time() - t0))):
        return f"重登成功（{time.time() - t0:.0f}s 回到主页）"
    return "重登失败：未能核实主页"


def escape_gem(blocks: list[dict]) -> str:
    """从宝石界面安全退出：只点「取消」，没有就按返回键。"""
    btn = find(blocks, "取消", "返回", "關閉")
    if btn:
        tap_box(btn, "🚫 宝石界面 → 取消")
        return "取消"
    back()
    return "返回键"
