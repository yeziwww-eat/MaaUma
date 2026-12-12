"""给每张模板打分：够不够格当「屏身份证」。

这是整个识图方案的质量闸门。规则写死，不许下调阈值：

    TP      ≥ 0.98     在**本屏**的图上必须几乎满分
    FP      ≤ 0.80     在**别屏**的图上必须明显低
    margin  ≥ 0.15     TP − FP，两者之间的安全间隙

达不到就换锚点（换成图标/角标/带底纹的文字块），不要靠调低 `thr` 糊过去 ——
实测过反面教材：通用关闭按钮在 3 张不同屏上都能拿 0.912/0.912/0.913，
宽渐变标题条 TP 0.857 / FP 0.747，这种锚点再调阈值也是定时炸弹。

图片从哪来
----------
1. `_debug/shots/*_<屏名>.png` —— 导航脚本跑任务时**顺手存**的（`nav_lib.shot`），
   文件名自带屏名，所以标签是免费的。
2. `_debug/nav_labeled.json` —— 手工标注的补充表（老截图没有文件名标签时用）。

用法：
    python tools/nav/selfcheck.py                  # 打分，不过门槛退出码 1
    python tools/nav/selfcheck.py --verbose        # 打印每张图的分数
    python tools/nav/selfcheck.py --shots-dir _debug/shots
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

from nav import imgmatch                            # noqa: E402
from nav.screens import ALT, SCREENS, templates_dir  # noqa: E402

TP_MIN, FP_MAX, MARGIN_MIN = 0.98, 0.80, 0.15


def _load(img_path: Path):
    from PIL import Image
    import numpy as np
    im = Image.open(img_path).convert("RGB")
    return np.asarray(im)[:, :, ::-1]           # RGB→BGR


def _tpl(name: str):
    from PIL import Image
    import numpy as np
    p = templates_dir() / name
    if not p.exists():
        return None
    return np.asarray(Image.open(p).convert("RGB"))[:, :, ::-1]


def collect_labeled(shots_dir: Path) -> dict[str, list[Path]]:
    """按文件名里的屏名归组：`1101-143012_home.png` → home。"""
    out: dict[str, list[Path]] = {}
    if not shots_dir.exists():
        return out
    pat = re.compile(r"_([a-z_]+)\.png$", re.I)
    for p in sorted(shots_dir.glob("*.png")):
        m = pat.search(p.name)
        if m:
            out.setdefault(m.group(1).lower(), []).append(p)
    # 手工标注的补充表
    man = ROOT / "_debug" / "nav_labeled.json"
    if man.exists():
        try:
            for name, sid in json.loads(man.read_text(encoding="utf-8")).items():
                q = shots_dir / name
                if q.exists():
                    out.setdefault(str(sid).lower(), []).append(q)
        except Exception:
            pass
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots-dir", default=str(ROOT / "_debug" / "shots"))
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    shots = collect_labeled(Path(args.shots_dir))
    if not shots:
        print(f"⚠️ {args.shots_dir} 下没有带标签的截图。")
        print("   导航脚本跑任务时会自动存（_debug/shots/<时间戳>_<屏名>.png），先跑几局再来。")
        return 2

    print(f"截图样本：{sum(len(v) for v in shots.values())} 张，"
          f"覆盖 {len(shots)} 个屏名：{', '.join(sorted(shots))}\n")

    rows = []
    for sid, cfg in SCREENS.items():
        # 支持 all（多锚点取最小分），和 identify() 保持同一套判据
        parts = cfg.get("all") or [{"tpl": cfg.get("tpl"), "roi": cfg.get("roi")}]
        missing = [p2["tpl"] for p2 in parts if _tpl(p2["tpl"]) is None]
        if missing:
            rows.append((sid, None, None, None, False, f"缺模板 {','.join(missing)}"))
            continue

        def score_one(path, parts=parts):
            arr = _load(path)
            return min(imgmatch.match_in_roi(arr, _tpl(p2["tpl"]), p2["roi"])[0]
                       for p2 in parts)

        def score_dir(paths, worst: bool = False):
            """TP 取**最差**样本，FP 取**最好**样本。

            以前两边都取 max，于是 3 张 home 样本里只要有一张 1.000，
            另外两张 0.295 的坏样本就被完全掩盖 —— 实测真的发生过一次
            （截图方式把绿色通道搞坏了，selfcheck 却显示 TP 1.000 全绿）。
            门槛检查必须看最坏情况。
            """
            if not paths:
                return None
            vals = [score_one(p) for p in paths]
            return min(vals) if worst else max(vals)

        tp = score_dir(shots.get(sid), worst=True)
        fp_scores = {k: score_dir(v) for k, v in shots.items() if k != sid}
        fp_scores = {k: v for k, v in fp_scores.items() if v is not None}
        fp = max(fp_scores.values()) if fp_scores else None
        fp_worst = max(fp_scores, key=fp_scores.get) if fp_scores else "—"

        if tp is None:
            rows.append((sid, None, fp, None, False, f"没有 {sid} 的样本（攒图中）"))
            continue
        margin = tp - fp if fp is not None else None
        fp_cap = float(cfg.get("allow_fp", FP_MAX))      # 结构性嵌套可在屏表里登记上限
        ok = tp >= TP_MIN and (fp is None or fp <= fp_cap) and (margin is None or margin >= MARGIN_MIN)
        why = ""
        if tp < TP_MIN:
            why = f"TP {tp:.3f} < {TP_MIN}（锚点不稳，换一个）"
        elif fp is not None and fp > fp_cap:
            why = f"FP {fp:.3f} > {FP_MAX}（锚点不独特，和「{fp_worst}」撞了）"
        elif margin is not None and margin < MARGIN_MIN:
            why = f"margin {margin:.3f} < {MARGIN_MIN}（余量太薄）"
        rows.append((sid, tp, fp, margin, ok, why or f"FP 最高来自「{fp_worst}」"))

    print(f"{'屏':<12}{'TP':>7}{'FP':>7}{'margin':>8}  判定")
    print("-" * 62)
    bad = 0
    for sid, tp, fp, margin, ok, why in rows:
        f = lambda v: "  —  " if v is None else f"{v:6.3f}"
        if tp is None and fp is None:
            print(f"{sid:<12}{f(tp)}{f(fp)}{f(margin)}  ⏳ {why}")
            continue
        print(f"{sid:<12}{f(tp)}{f(fp)}{f(margin)}  {'✅' if ok else '❌'} {why}")
        if not ok:
            bad += 1

    if args.verbose:
        print("\n逐图明细：")
        for sid, cfg in SCREENS.items():
            tpl = _tpl(cfg["tpl"])
            if tpl is None:
                continue
            for k, paths in sorted(shots.items()):
                for p in paths:
                    s = imgmatch.match_in_roi(_load(p), tpl, cfg["roi"])[0]
                    mark = "本屏" if k == sid else "别屏"
                    print(f"  {cfg['tpl']:<20} vs {p.name:<34} [{mark}] {s:.3f}")

    print(f"\n门槛：TP≥{TP_MIN} / FP≤{FP_MAX} / margin≥{MARGIN_MIN}"
          f"　→　{'全部合格 ✅' if bad == 0 else f'{bad} 个屏未过关 ❌'}")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
