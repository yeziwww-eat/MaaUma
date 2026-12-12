"""状态机导航的「黑匣子」：把每一轮 OCR / 判屏 / 动作 / 返回码落成轨迹。

为什么需要它：train_start.py / train_settle.py 线上失败时只留一行日志，
看不到「当时屏幕长什么样、判成什么状态、点了哪里」，夜里只能靠肉眼翻 OCR 文本猜。
这个模块只做**观察**：不 OCR、不点击、不碰 adb，由调用方把已经拿到的数据喂进来。

用法（3 行接进现有状态机）::

    with navtrace.Trace(script="train_start") as trc:      # ① 会话开始
        ...
        trc.step(state, act, code=code, blocks=blocks, repeat=same)   # ② 每轮一条
    print(trc.summary())                                   # ③ 失败时塞进日志/通知

产物：_debug/trace/<时间戳_pid>.jsonl，一行一条，可直接 tail -f / grep。

设计取舍（详见各处注释）：
  * **只存精简 blocks**（text + box）：判屏只吃 text，score 只在 find() 候选排序里
    当 tie-break，省掉能让单步体积砍掉约四成，回放时补 0.0 即可（sort 稳定，
    候选相对顺序不变，结论不受影响）。
  * **环形缓冲**：内存只留最近 N 步 —— 一次 900 秒的结算会话可能有上千步，
    全留内存没意义（看问题时永远只看最后几步），但**磁盘是全量**，一条不丢。
  * **追加写、绝不改写已有行**：进程被超时杀掉时最后一行可能是半截 JSON，
    load_trace() 会跳过它；如果改成「读全量→改一行→整体重写」，一次 kill 就能
    把整份 trace 写坏。截图路径因此单独成行（type=shot），由加载器合并。
  * **写盘异常静默降级**：调试设施不能反过来拖垮主流程，磁盘满/权限不足时
    内存里的 summary() 照样能用。
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from pathlib import Path

# 轨迹根目录：和 _debug 下其它现场文件放一起，方便打包回传
ROOT = Path(__file__).resolve().parents[1]
TRACE_DIR = ROOT / "_debug" / "trace"

FORMAT = "navtrace/1"


# ---------------------------------------------------------------- 会话 id

def new_session_id() -> str:
    """`时间戳_pid`：同一秒起多个进程也不会撞名，出问题能直接定位到进程。"""
    return f"{time.strftime('%Y%m%d-%H%M%S')}_{os.getpid()}"


# ---------------------------------------------------------------- blocks 精简

def _box_of(b: dict) -> list[int] | None:
    """兼容 [x,y,w,h] 与 {"x","y","w","h"} 两种 box 写法。"""
    box = b.get("box") or b.get("bbox")
    try:
        if isinstance(box, dict):
            return [int(box["x"]), int(box["y"]), int(box["w"]), int(box["h"])]
        vals = [int(v) for v in list(box)[:4]]
        return vals if len(vals) == 4 else None
    except Exception:
        return None


def trim_blocks(blocks: list[dict] | None, keep_score: bool = False) -> list[dict]:
    """OCR 块 → 落盘用的精简块（默认只留 text + box）。

    为什么不存 score：
      * 判屏逻辑只读 text（nav_lib.text_of / find 都是关键词包含判断），
        score 只在 find() 里做候选排序的 tie-break；
      * 一条 720×1280 全屏 OCR 典型 40~80 块，带 score 约 6~8KB/步，
        去掉后约 3~4KB/步 —— 一次 240 步会话从 ~1.6MB 降到 ~0.8MB；
      * 回放（replay.py）会补回 score=0.0，Python sort 是稳定的，
        同分候选保持 OCR 原顺序，等于保留了「线上会选哪个块」的信息。
    """
    out: list[dict] = []
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        text = str(b.get("text") or "")
        box = _box_of(b)
        if not text or box is None:
            continue
        item: dict = {"text": text, "box": box}
        if keep_score:
            try:
                item["score"] = round(float(b.get("score") or 0.0), 3)
            except Exception:
                item["score"] = 0.0
        out.append(item)
    return out


def tap_desc(block: dict, note: str = "") -> str:
    """把「点了哪个块」压成一行给人看的字符串：点「繼續」(355,1076)。

    直接拿来当 Trace.step(act=...) 用，省得每次调用方自己拼。
    """
    try:
        text = str(block.get("text") or "").replace(" ", "")
        x, y, w, h = _box_of(block) or (0, 0, 0, 0)
        s = f"点「{text}」({x + w // 2},{y + h // 2})"
        return f"{s}  [{note}]" if note else s
    except Exception:
        return "点 <无法解析的块>"


# ---------------------------------------------------------------- Trace

class Trace:
    """一次导航会话的轨迹记录器。上下文管理器 / 手动 close() 都行。

    参数：
      script      产生轨迹的脚本名（train_start / train_settle / ...），
                  replay.py 据此自动选 classify。
      session_id  默认 `时间戳_pid`；测试里可固定，方便断言文件名。
      trace_dir   默认 _debug/trace。
      max_steps   内存环形缓冲长度（默认 200），**不影响落盘**。
      max_shots   记住最近多少步的截图路径（默认 8）。
      summary_steps  summary() 默认打印最近几步（默认 8）。
      keep_score  需要连 score 一起存时置 True（体积换保真度）。
      echo        每步顺手打到 stdout（默认关：状态机自己已经在 print 了）。
      write       False = 只记内存不落盘（单测/演练用）。
    """

    def __init__(
        self,
        script: str = "",
        session_id: str | None = None,
        trace_dir: str | Path | None = None,
        max_steps: int = 200,
        max_shots: int = 8,
        summary_steps: int = 8,
        keep_score: bool = False,
        echo: bool = False,
        write: bool = True,
    ):
        self.script = str(script or "")
        self.session = str(session_id or new_session_id())
        self.dir = Path(trace_dir) if trace_dir else TRACE_DIR
        self.path = self.dir / f"{self.session}.jsonl"
        self.max_steps = max(1, int(max_steps))
        self.max_shots = max(0, int(max_shots))
        self.summary_steps = max(1, int(summary_steps))
        self.keep_score = bool(keep_score)
        self.echo = bool(echo)
        self.write_enabled = bool(write)

        self.steps: deque[dict] = deque(maxlen=self.max_steps)   # 环形缓冲
        self.shots: deque[tuple[int, str]] = deque(maxlen=self.max_shots or 1)
        self.total = 0
        self.t0 = time.time()
        self.errors: list[str] = []
        self.broken = False
        self._fh = None
        self._lock = threading.Lock()
        self._closed = False
        if self.write_enabled:
            self._open()

    # ------------------------------------------------------------ 落盘

    def _open(self) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            fresh = (not self.path.exists()) or self.path.stat().st_size == 0
            # 追加模式：多进程/多线程各写各的会话，互不覆盖
            self._fh = self.path.open("a", encoding="utf-8", newline="\n")
            if fresh:
                self._write({
                    "type": "session",
                    "format": FORMAT,
                    "session": self.session,
                    "script": self.script,
                    "pid": os.getpid(),
                    "start": round(self.t0, 3),
                    "start_text": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.t0)),
                })
        except Exception as e:                     # 磁盘满 / 权限 / 路径非法……
            self._fail(e)                          # 静默降级：只记内存

    def _fail(self, e: BaseException) -> None:
        if not self.broken:
            self.broken = True
            self.errors.append(f"{type(e).__name__}: {e}")
        try:
            if self._fh is not None:
                self._fh.close()
        except Exception:
            pass
        self._fh = None                            # 之后不再尝试写盘

    def _write(self, obj: dict) -> bool:
        if self._fh is None:
            return False
        try:
            self._fh.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
            self._fh.flush()   # 崩溃时最多丢最后半步；调试工具值得这一点 IO
            return True
        except Exception as e:
            self._fail(e)
            return False

    # ------------------------------------------------------------ 记录

    def step(
        self,
        state: str,
        act: str = "",
        code=None,
        blocks: list[dict] | None = None,
        repeat: int = 0,
        t: float | None = None,
        shot: str | None = None,
    ) -> dict:
        """记一步，返回这条记录（可以再交给 attach_screenshot）。

        t 不给就按「相对会话开始」自动算；code 是状态机的返回码（None = 继续跑）。
        """
        with self._lock:
            self.total += 1
            rec: dict = {
                "i": self.total,
                "t": round(float(t) if t is not None else time.time() - self.t0, 3),
                "state": str(state or ""),
                "act": str(act or ""),
                "repeat": int(repeat or 0),
                "code": code if isinstance(code, (int, float, str)) or code is None else str(code),
            }
            if blocks:
                rec["blocks"] = trim_blocks(blocks, self.keep_score)
            # 空 OCR 不写 blocks 键：省字节，回放时按「无 blocks」跳过即可
            self.steps.append(rec)
            self._write(rec)
        if shot:
            self.attach_screenshot(rec, shot)
        if self.echo:
            print(f"[trace] {self._line(rec)}", flush=True)
        return rec

    def attach_screenshot(self, step, path) -> str:
        """把截图路径挂到某一步上。step 可以是 step() 的返回值，也可以是步号 i。

        截图由**调用方**负责截（模块不碰 adb）；这里只记路径，且只留最近 max_shots 个
        —— 失败现场要看的是最后几屏，老图既没人看又占地方。
        """
        text = str(path or "")
        if not text:
            return ""
        try:
            idx = int(step.get("i")) if isinstance(step, dict) else int(step)
        except Exception:
            return ""
        if isinstance(step, dict):
            step["shot"] = text
        try:
            self.shots.append((idx, text))
        except Exception:
            pass
        try:
            self._write({"type": "shot", "i": idx, "shot": text})
        except Exception:
            pass
        return text

    # ------------------------------------------------------------ 读取（内存）

    def last(self) -> dict | None:
        return self.steps[-1] if self.steps else None

    def _line(self, s: dict) -> str:
        line = f"[{s.get('t', 0.0):.1f}s] state={s.get('state', '')} act={s.get('act', '')}"
        if s.get("repeat"):
            line += f" repeat={s['repeat']}"
        if s.get("code") is not None:
            line += f" → code={s['code']}"
        if s.get("shot"):
            line += f"  📷 {Path(str(s['shot'])).name}"
        return line

    def summary(self, limit: int | None = None, header: bool = True) -> str:
        """给人看的最近一段轨迹；失败时直接塞进日志和通知。

        只打最近 limit 步（默认 summary_steps），每步一行，形如::

            [12.3s] state=popup act=点「繼續」(355,1076)
        """
        n = self.summary_steps if limit is None else max(0, int(limit))
        with self._lock:
            steps = list(self.steps)[-n:] if n else []
        out: list[str] = []
        if header:
            tail = f"最近 {len(steps)} 步" if len(steps) < self.total else "全程"
            out.append(f"— 轨迹 {self.session}（共 {self.total} 步，{tail}）"
                       f" {'✅' if not self.broken else '⚠️ 落盘已降级'}")
        for s in steps:
            out.append(self._line(s))
        if self.errors:
            out.append(f"⚠️ 轨迹写盘异常：{self.errors[-1]}")
        return "\n".join(out) if out else "（空轨迹）"

    # ------------------------------------------------------------ 生命周期

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._fh is not None:
                self._fh.flush()
                self._fh.close()
        except Exception:
            pass
        self._fh = None

    def __enter__(self) -> "Trace":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False          # 不吃异常：调试工具不能改变主流程语义

    def __repr__(self) -> str:
        return f"<Trace {self.session} steps={self.total} path={self.path}>"


# ---------------------------------------------------------------- 读取（磁盘）

def load_trace(path: str | Path, want_meta: bool = False):
    """读一条轨迹，返回按时间排序的 step 列表（截图路径已合并进 "shot" 键）。

    容错：坏行/半行直接跳过 —— 进程被 kill 时最后一行常常是半截 JSON，
    不能因为那一行让整份现场读不出来。
    want_meta=True 时返回 (steps, meta)，meta 是会话头（script/pid/start…）。
    """
    steps: list[dict] = []
    meta: dict = {}
    p = Path(path)
    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if not isinstance(rec, dict):
                    continue
                kind = rec.get("type")
                if kind == "session":
                    meta = rec
                elif kind == "shot":
                    try:
                        idx = int(rec.get("i"))
                    except Exception:
                        continue
                    for s in reversed(steps):          # 挂到最近一条对应步上
                        if s.get("i") == idx:
                            s["shot"] = rec.get("shot")
                            break
                elif "state" in rec:
                    steps.append(rec)
    except Exception:
        pass
    return (steps, meta) if want_meta else steps


def list_traces(trace_dir: str | Path | None = None, limit: int | None = None) -> list[Path]:
    """列出历史轨迹文件，**新的在前**（mtime 排序）。"""
    d = Path(trace_dir) if trace_dir else TRACE_DIR
    try:
        files = [p for p in d.glob("*.jsonl") if p.is_file()]
    except Exception:
        return []
    try:
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    except Exception:
        pass
    return files[:limit] if limit else files


def latest_trace(trace_dir: str | Path | None = None) -> Path | None:
    got = list_traces(trace_dir, limit=1)
    return got[0] if got else None
