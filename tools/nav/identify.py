"""屏身份识别：模板优先，未命中返回 unknown。

这一层只回答一个问题：**现在这一屏是哪个屏？** 不点屏幕、不读内容、不碰设备。

调用方式（两条路都支持）
------------------------
    from nav.identify import identify
    r = identify(img)                 # img: BGR numpy（来自 maa cached_image）或 ndarray
    r = identify("/path/to/shot.png") # 也可以直接给路径
    r["sid"]    # "home" / "history" / "gacha" / "unknown"
    r["score"]  # 命中分数
    r["why"]    # 人话解释（写日志用）

为什么不在这里做 OCR
--------------------
OCR 是兜底，不是主判据。实测：模板 6.5 ms/次、全屏 OCR 568 ms/次，而判据强度反过来
（通用标题条当身份证的假阳性高达 0.747~0.891）。所以正常路径永远是模板；
模板全不中时才由调用方决定要不要退到 `classify(ocr())`。
本模块**故意不 import nav_lib**，保证可以在没有模拟器、没有 OCR 的环境里跑测试。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import numpy as np

try:                                    # 作为包导入（生产路径 / selfcheck 走这条）
    from . import imgmatch
    from .screens import ALT, SCREENS, templates_dir
except ImportError:                     # 直接 `python tools/nav/identify.py` 跑自检
    import sys as _sys
    from pathlib import Path as _P
    _sys.path.insert(0, str(_P(__file__).resolve().parents[1]))
    from nav import imgmatch                                    # noqa: F811
    from nav.screens import ALT, SCREENS, templates_dir          # noqa: F811


def _load_image(img) -> np.ndarray:
    if isinstance(img, np.ndarray):
        return img
    from PIL import Image
    return np.asarray(Image.open(str(img)).convert("RGB"))[:, :, ::-1]   # RGB→BGR


@lru_cache(maxsize=64)
def _tpl(name: str) -> np.ndarray | None:
    """按名字读模板（带缓存；模板是静态资产，一个进程内读一次就够）。"""
    p = templates_dir() / name
    if not p.exists():
        return None
    from PIL import Image
    return np.asarray(Image.open(p).convert("RGB"))[:, :, ::-1]


def identify(img, *, thr_override: float | None = None, debug: bool = False) -> dict:
    """返回 {"sid", "score", "x", "y", "tpl", "why", ["candidates"]}。

    判定是「取所有屏里的最高分」而不是「按顺序第一个过阈值的」：前者可以给出候选排名，
    出问题时有据可查；后者会让顺序变成隐式配置，改一个 dict 的顺序就能让行为变。
    """
    arr = _load_image(img)
    results: list[dict] = []

    for sid, cfg in SCREENS.items():
        # 两种写法：
        #   tpl + roi          —— 单个锚点（大多数屏）
        #   all: [{tpl, roi}…] —— 多个锚点必须**同时**命中，取最小值
        # 为什么要 all：首页那种"每个页面都长得差不多"的屏，单个锚点必然和别的屏撞
        # （实测：右上「選單」按钮在后续每个页面都有，FP 0.900）。用"选单按钮 + 底部
        # 主页页签高亮"两个一起判，就既独有又稳定。
        parts = cfg.get("all") or [{"tpl": cfg.get("tpl"), "roi": cfg.get("roi")}]
        best = None
        for part in parts:
            names = [part["tpl"], *ALT.get(sid, [])]
            sub = None
            for name in names:
                tpl = _tpl(name)
                if tpl is None:
                    continue
                sc, sx, sy = imgmatch.match_in_roi(arr, tpl, part["roi"])
                if sub is None or sc > sub[0]:
                    sub = (sc, sx, sy, name)
            if sub is None:
                best = None
                break
            # 取所有部件里的最小分：任何一个部件不像，这一屏就不算
            if best is None or sub[0] < best[0]:
                best = sub
        if best is None:
            continue
        thr = thr_override if thr_override is not None else cfg["thr"]
        results.append({"sid": sid, "score": best[0], "x": best[1], "y": best[2],
                        "tpl": best[3], "thr": thr})

    results.sort(key=lambda r: r["score"], reverse=True)
    if not results:
        return {"sid": "unknown", "score": 0.0, "x": -1, "y": -1, "tpl": None,
                "why": "没有任何可用模板（先跑 tools/nav/build_templates.py）"}

    top = results[0]
    out = {"sid": top["sid"], "score": top["score"], "x": top["x"], "y": top["y"],
           "tpl": top["tpl"],
           "why": f"模板 {top['tpl']} 得分 {top['score']:.3f}（门槛 {top['thr']:.2f}）"}
    if debug:
        out["candidates"] = results

    if top["score"] < top["thr"]:
        runner = results[1] if len(results) > 1 else None
        out.update(sid="unknown",
                   why=f"最高分 {top['score']:.3f}（{top['sid']}）未过门槛 {top['thr']:.2f}"
                       + (f"，次高 {runner['score']:.3f}（{runner['sid']}）" if runner else ""))
    return out


def selftest() -> int:
    """不依赖模拟器的自检：造一张合成图，验证"模板出现在里面就命中、消失就 unknown"。"""
    from PIL import Image
    base = np.zeros((1280, 720, 3), dtype=np.uint8)
    cfg = SCREENS.get("home")
    if not cfg:
        print("❌ SCREENS 里没有 home")
        return 1
    tpl = _tpl(cfg["tpl"])
    if tpl is None:
        print(f"❌ 缺模板 {cfg['tpl']}，先跑 python tools/nav/build_templates.py")
        return 1
    x, y, w, h = cfg["roi"]
    th, tw = tpl.shape[:2]
    base[y + (h - th) // 2: y + (h - th) // 2 + th,
         x + (w - tw) // 2: x + (w - tw) // 2 + tw] = tpl
    hit = identify(base)
    miss = identify(np.zeros((1280, 720, 3), dtype=np.uint8))
    ok1 = hit["sid"] == "home" and hit["score"] > 0.99
    ok2 = miss["sid"] == "unknown"
    print(f"{'✅' if ok1 else '❌'} 贴到 ROI 正中：{hit['sid']} {hit['score']:.3f}")
    print(f"{'✅' if ok2 else '❌'} 空白画面：{miss['sid']}（{miss['why']}）")
    return 0 if (ok1 and ok2) else 1


if __name__ == "__main__":
    raise SystemExit(selftest())
