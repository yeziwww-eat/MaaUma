"""离线重放判屏：把历史轨迹里的 OCR 块重新喂给 classify()，对比「当时」vs「现在」。

这是改 classify 之后的安全网 —— 手里没有游戏也能验证「没有把旧屏幕判错」。

用法::

    python tools/replay.py --trace _debug/trace/20261101-120819_12345.jsonl
    python tools/replay.py --trace latest --diff-only
    python tools/replay.py --trace latest --classify-module train_settle
    python tools/replay.py --list                 # 看看有哪些轨迹

退出码：全部一致 0 / 有不一致（或判屏抛异常）1 / 用法或读文件出错 2。

红线（2026-11-01）：本工具**纯离线**。
  * 不调用 tap()、不连 adb、不碰模拟器；
  * 连 nav_lib 里会碰设备的入口都在下面被替换成「一调就炸」的哨兵，
    任何人以后不小心在 classify 路径里引入副作用，回放会立刻报错而不是悄悄点下去；
  * 回放只看「判成什么」，不执行 step()、不产生任何动作。
"""

from __future__ import annotations

import argparse
import importlib
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"

# tools/ 要进 sys.path 才能 import nav_lib；py_libs 是仓库惯例（maa 等依赖）
for _p in (str(TOOLS), str(ROOT / "py_libs")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import navtrace   # noqa: E402  （同目录兄弟模块，上面已把 tools/ 加进 sys.path）

# 可选的两套判屏。key 同时是 args 取值、trace 头部 script 的取值
MODULES = {
    "train_start": "train_start.py（育成开始：主页→育成→弹窗→模式→确认 15TP）",
    "train_settle": "train_settle.py（育成结算：履历→进化→等级→因子→报酬→主页）",
}


# ---------------------------------------------------------------- 离线护栏

class OfflineViolation(RuntimeError):
    """回放里有人想碰设备。"""


def _boom(*_a, **_k):
    raise OfflineViolation(
        "replay.py 是纯离线工具：禁止 tap/ocr/adb/back。"
        "要在真机上验证请用 train_start.py，不要在这里放开。"
    )


# 会在 classify 路径上被误用的**碰设备**入口，全部打成哨兵。
# 注意别把纯逻辑函数（text_of / find / spend_guard…）列进来：哨兵只拦副作用。
IO_NAMES = ("ocr", "tap", "tap_at", "tap_box", "back", "dismiss", "escape_gem")


def forbid_io() -> list[str]:
    """把 nav_lib 的设备入口换成哨兵，返回被替换的函数名。

    必须在 import 判屏模块**之前**调用；train_settle 用的是
    `from nav_lib import ocr, tap_at`，它自己那份绑定在 import 时就固定了，
    所以这里顺手也把已加载模块里的同名全局变量替换掉。
    """
    import nav_lib

    patched = []
    for name in IO_NAMES:
        if hasattr(nav_lib, name):
            try:
                setattr(nav_lib, name, _boom)
                patched.append(name)
            except Exception:
                pass
    for mod_name in MODULES:
        mod = sys.modules.get(mod_name)
        if mod is None:
            continue
        for name in IO_NAMES:
            if hasattr(mod, name):
                try:
                    setattr(mod, name, _boom)
                except Exception:
                    pass
    return patched


# ---------------------------------------------------------------- 判屏模块

def load_classifier(name: str = "train_start"):
    """import 指定判屏模块，返回 (classify, module)。import 本身没有副作用。"""
    if name not in MODULES:
        raise ValueError(f"未知判屏模块 {name!r}，可选：{', '.join(MODULES)}")
    mod = importlib.import_module(name)
    fn = getattr(mod, "classify", None)
    if not callable(fn):
        raise ValueError(f"{name}.classify 不可用")
    return fn, mod


def feed_blocks(blocks: list[dict]) -> list[dict]:
    """轨迹块 → classify 能吃的块。

    trace 为了省体积不存 score（见 navtrace 注释），但 nav_lib.find() 排序要用 b["score"]，
    缺了就 KeyError。这里补 0.0：同分时 Python 的稳定排序保持 OCR 原顺序，
    等于还原了「线上同一批候选、同样的相对次序」。
    """
    out = []
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        box = b.get("box")
        try:
            box = [int(v) for v in list(box)[:4]]
        except Exception:
            continue
        if len(box) != 4:
            continue
        out.append({"text": str(b.get("text") or ""), "box": box,
                    "score": float(b.get("score", 0.0) or 0.0)})
    return out


# ---------------------------------------------------------------- 对比

def compare(steps: list[dict], classify, module_name: str = "") -> list[dict]:
    """逐帧重放，返回每帧一行结果。

    status:
      ok    历史判定 == 现在判定
      diff  不一致（回归嫌疑）
      error 现在代码抛异常
      skip  这一步没存 blocks（比如 OCR 空帧），无法重放
    """
    rows: list[dict] = []
    seen_training = False      # 复现 train_start 模块级 _SEEN_TRAINING 的状态变化

    for s in steps:
        old = str(s.get("state") or "")
        t = s.get("t")
        blocks = s.get("blocks") or []
        row = {"i": s.get("i"), "t": t, "old": old, "new": None, "status": "ok",
               "note": "", "blocks": blocks, "act": s.get("act", "")}

        if not blocks:
            row["status"] = "skip"
            row["note"] = "无 blocks（OCR 空帧）"
            rows.append(row)
            # 空帧照样能推动 _SEEN_TRAINING 吗？不能：线上 classify(空)=unknown，不改标志
            continue

        # train_start.classify 里「前往主頁面」判 to_home_menu 还是 end_page 取决于
        # 本次会话是否真的见过「自主訓練中」。不还原这个全局量，回放会把每条
        # 「前往主頁面」都报成不一致 —— 那是假阳性，不是回归。
        if module_name == "train_start":
            mod = sys.modules.get("train_start")
            if mod is not None:
                try:
                    setattr(mod, "_SEEN_TRAINING", seen_training)
                except Exception:
                    pass

        try:
            new = str(classify(feed_blocks(blocks)))
        except Exception as e:                       # 判屏崩了也算不一致，别静默吞
            row["status"] = "error"
            row["new"] = f"<{type(e).__name__}: {e}>"
            row["note"] = "classify 抛异常"
            rows.append(row)
            continue

        row["new"] = new
        if new != old:
            row["status"] = "diff"
            row["note"] = f"{old} → {new}"
        rows.append(row)

        if old == "training" or new == "training":
            seen_training = True

    return rows


# ---------------------------------------------------------------- 输出

def _w(text: str) -> int:
    """显示宽度：CJK 全角算 2，否则中文列永远对不齐。"""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in str(text))


def _pad(text: str, width: int) -> str:
    return str(text) + " " * max(0, width - _w(text))


def render(rows: list[dict], diff_only: bool = False, show_blocks: bool = False,
           max_text: int = 70) -> str:
    shown = [r for r in rows if (not diff_only) or r["status"] in ("diff", "error", "skip")]
    if not shown:
        return "（没有需要打印的步骤）"

    widths = {
        "i": max([_w("步")] + [_w(r["i"]) for r in shown]),
        "t": max([_w("时刻")] + [_w(f"{float(r['t'] or 0):.1f}s") for r in shown]),
        "old": max([_w("当时判定")] + [_w(r["old"]) for r in shown]),
        "new": max([_w("现在判定")] + [_w(r["new"] or "-") for r in shown]),
    }
    mark = {"ok": "✅", "diff": "❌ 不一致", "error": "💥 异常", "skip": "⊘ 跳过"}
    out = [
        f"{_pad('步', widths['i'])}  {_pad('时刻', widths['t'])}  "
        f"{_pad('当时判定', widths['old'])}  {_pad('现在判定', widths['new'])}  结果",
        "-" * (widths["i"] + widths["t"] + widths["old"] + widths["new"] + 26),
    ]
    for r in shown:
        out.append(
            f"{_pad(r['i'], widths['i'])}  {_pad(f'{float(r["t"] or 0):.1f}s', widths['t'])}  "
            f"{_pad(r['old'], widths['old'])}  {_pad(r['new'] or '-', widths['new'])}  "
            f"{mark.get(r['status'], r['status'])}"
            + (f"   {r['note']}" if r["note"] and r["status"] != "diff" else "")
        )
        if r["status"] in ("diff", "error") or show_blocks:
            text = "|".join(str(b.get("text", "")) for b in (r["blocks"] or []))
            if text:
                out.append(f"{'':{widths['i']}}  └ OCR：{text[:max_text]}"
                           + ("…" if len(text) > max_text else ""))
            if r.get("act"):
                out.append(f"{'':{widths['i']}}  └ 当时动作：{r['act']}")
    return "\n".join(out)


def _counts(rows: list[dict]) -> dict:
    c = {"ok": 0, "diff": 0, "error": 0, "skip": 0}
    for r in rows:
        c[r["status"]] = c.get(r["status"], 0) + 1
    return c


# ---------------------------------------------------------------- CLI

def build_args(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="replay.py",
        description="离线重放判屏（不连 adb、不点击游戏）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="退出码：0 全部一致 / 1 有不一致 / 2 用法或文件错误",
    )
    ap.add_argument("--trace", default=None,
                    help="轨迹 jsonl 路径；latest = 最近一条；省略等同 latest")
    ap.add_argument("--diff-only", action="store_true", help="只打印不一致的步骤")
    ap.add_argument("--classify-module", choices=list(MODULES) + ["auto"], default="auto",
                    help="用哪套 classify（默认 auto：读轨迹头部记录的 script）")
    ap.add_argument("--list", action="store_true", help="列出已有轨迹后退出")
    ap.add_argument("--show-blocks", action="store_true", help="一致的行也打印 OCR 文本")
    ap.add_argument("--max-text", type=int, default=70, help="OCR 文本截断长度（默认 70）")
    ap.add_argument("--trace-dir", default=None, help="轨迹目录（默认 _debug/trace）")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = build_args(argv)

    if args.list:
        traces = navtrace.list_traces(args.trace_dir)
        if not traces:
            print(f"（{navtrace.TRACE_DIR} 下还没有轨迹）")
            return 0
        print(f"共 {len(traces)} 条轨迹（新的在前）：")
        for p in traces:
            steps, meta = navtrace.load_trace(p, want_meta=True)
            try:
                size = p.stat().st_size
                mt = p.stat().st_mtime
                import time as _t
                when = _t.strftime("%m-%d %H:%M:%S", _t.localtime(mt))
            except Exception:
                size, when = 0, "?"
            print(f"  {p.name}  {len(steps):>4} 步  {size/1024:>7.1f}KB  "
                  f"{when}  {meta.get('script', '')}")
        return 0

    # ---- 定位轨迹文件
    target = args.trace or "latest"
    if target == "latest":
        path = navtrace.latest_trace(args.trace_dir)
        if path is None:
            print(f"✗ {args.trace_dir or navtrace.TRACE_DIR} 下没有轨迹文件", flush=True)
            return 2
        print(f"（--trace 省略/latest → 用最近一条：{path.name}）")
    else:
        path = Path(target)
        if not path.is_absolute():
            # 相对路径先按当前目录找，找不到再按仓库根目录找（--trace _debug/... 两种 cwd 都能用）
            cand = Path.cwd() / path
            path = cand if cand.exists() else ROOT / path
        if not path.exists():
            print(f"✗ 找不到轨迹文件：{target}", flush=True)
            return 2

    steps, meta = navtrace.load_trace(path, want_meta=True)
    if not steps:
        print(f"✗ 轨迹里没有可用的 step：{path}", flush=True)
        return 2

    # ---- 选判屏模块
    module_name = args.classify_module
    if module_name == "auto":
        meta_script = str(meta.get("script") or "").strip()
        module_name = meta_script if meta_script in MODULES else "train_start"
        via = "轨迹头部" if meta_script in MODULES else "默认"
    else:
        via = "命令行"
    if module_name not in MODULES:
        module_name = "train_start"
        via = "默认"

    # ---- 离线护栏必须在 import 判屏模块之前
    forbid_io()
    try:
        classify, _mod = load_classifier(module_name)
    except Exception as e:
        print(f"✗ 加载 {module_name}.classify 失败：{type(e).__name__}: {e}", flush=True)
        return 2

    rows = compare(steps, classify, module_name)
    c = _counts(rows)

    print(f"轨迹：{path}")
    print(f"会话：{meta.get('session', path.stem)}"
          f"   记录于 {meta.get('start_text', '?')}   pid={meta.get('pid', '?')}")
    print(f"判屏：{module_name}（来源：{via}）   共 {len(rows)} 步")
    print()
    print(render(rows, diff_only=args.diff_only, show_blocks=args.show_blocks,
                 max_text=args.max_text))
    print()
    print(f"合计：一致 {c['ok']} / 不一致 {c['diff']} / 异常 {c['error']} / 跳过 {c['skip']}")
    if c["diff"] or c["error"]:
        print("⚠️ 有差异 = 现在的 classify 和历史判定不一致，改过的规则可能把旧屏幕判错了")
        print("   排查建议：先看上面每步的 OCR 文本，再对照该模块 classify 的判定顺序")
    else:
        print("✅ 全部一致：这次改动没有把历史轨迹判错")
    print("（纯离线：未连接 adb、未点击游戏）")
    return 0 if (c["diff"] == 0 and c["error"] == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
