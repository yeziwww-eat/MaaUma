"""每日竞赛的独立离线页面身份识别，不导入设备、OCR、导航动作或服务。

输入为 720×1280 uint8 BGR 数组或本地图片路径，identify() 返回 sid/证据。
只支持下列已取证布局；难度页限定月光奖顶部 EX/VERY HARD 可见，详情限定月光
EXTREME，选马限定该赛事，人物不作为页面身份，传奇列表限定当前排序控件。
其他布局宁可 unknown，不推断剩余次数。

运行：python tools/daily_race_vision.py --evaluate
      python tools/daily_race_vision.py --build-templates  # 只裁生产资产，不生成预览
"""
from __future__ import annotations

import argparse
import hashlib
import json
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image

try:
    from .nav import imgmatch
except ImportError:
    from nav import imgmatch

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "MaaUma/assets/templates/daily_race"
THRESHOLD = 0.90  # 沿用模板门槛，不能为了通过样本下调。
MAX_MAE = 10.0
MAX_MEAN_SHIFT = 8.0

# (文件名, 来源截图, 裁剪框 x/y/w/h)。只裁固定字形，避开 NEW、资源、次数、奖励状态。
CROPS = (
    ("hub_heading.png", "_shots/feature_daily_hub.png", (326, 770, 170, 28)),
    ("hub_daily_label.png", "_shots/feature_daily_hub.png", (150, 989, 124, 29)),
    ("events_moon.png", "_shots/feature_daily_events.png", (267, 645, 78, 30)),
    ("events_jupiter.png", "_shots/feature_daily_events.png", (268, 786, 76, 30)),
    ("difficulty_extreme.png", "_shots/feature_daily_difficulties.png", (93, 726, 106, 22)),
    ("difficulty_very_hard.png", "_shots/feature_daily_difficulties.png", (84, 870, 121, 24)),
    ("entry_title.png", "_shots/feature_daily_entry.png", (296, 50, 128, 32)),
    ("entry_moon_extreme.png", "_shots/feature_daily_entry.png", (258, 227, 205, 89)),
    ("legend_heading.png", "_research/feature-evidence/legend_list_ready.png", (378, 143, 255, 66)),
    ("legend_sort.png", "_research/feature-evidence/legend_list_ready.png", (419, 978, 128, 27)),
    ("selection_instruction.png", "_research/feature-evidence/live285/after-entry-stable.png", (40, 90, 450, 28)),
    ("selection_moon_extreme.png", "_research/feature-evidence/live285/after-entry-stable.png", (106, 73, 251, 28)),
    ("selection_oguri.png", "_research/feature-evidence/live285/after-entry-stable.png", (36, 501, 75, 25)),
    ("difficulty_extreme_available.png", "_research/feature-evidence/live285/difficulty-preclick.png", (89, 680, 109, 28)),
    ("selection_decide.png", "_research/feature-evidence/live285/after-entry-stable.png", (238, 1062, 245, 37)),
    ("final_ticket_holdings.png", "_research/feature-evidence/live285/batch-final-fresh.png", (220, 704, 34, 25)),
    ("final_ticket_cost.png", "_research/feature-evidence/live285/batch-final-fresh.png", (403, 840, 34, 24)),
    ("batch_confirm_heading.png", "_research/feature-evidence/live285/batch-final-fresh.png", (295, 393, 132, 41)),
    ("batch_confirm_instruction.png", "_research/feature-evidence/live285/batch-final-fresh.png", (253, 749, 212, 23)),
    ("summary_heading.png", "_research/feature-evidence/live285/batch-result-stable.png", (265, 42, 193, 48)),
    ("summary_rewards.png", "_research/feature-evidence/live285/batch-result-stable.png", (317, 524, 75, 27)),
    ("summary_close.png", "_research/feature-evidence/live285/batch-result-stable.png", (320, 1160, 80, 41)),
    ("sale_heading.png", "_research/feature-evidence/live285/after-result-close.png", (264, 396, 191, 37)),
    ("sale_cancel.png", "_research/feature-evidence/live285/after-result-close.png", (161, 814, 77, 35)),
    ("sale_destination.png", "_research/feature-evidence/live285/after-result-close.png", (428, 816, 178, 36)),
    ('date_changed_title.png', '_research/feature-evidence/live333/refresh-notice-fresh.png', (296, 398, 128, 34)),
    ('date_changed_message.png', '_research/feature-evidence/live333/refresh-notice-fresh.png', (301, 628, 120, 27)),
    ('date_changed_ok.png', '_research/feature-evidence/live333/refresh-notice-fresh.png', (330, 816, 60, 34)),
    ("race_heading.png", "_research/feature-evidence/legend_probe_race_hub.png", (53, 168, 78, 37)),
    ("race_daily_card.png", "_research/feature-evidence/legend_probe_race_hub.png", (120, 1068, 162, 30)),
)


def _anchor(name):
    _, _, (x, y, w, h) = next(c for c in CROPS if c[0] == name)
    # 静态 UI 只给 6px 搜索余量，避免跑到相邻列表行误认身份。
    return {"tpl": name, "roi": (x - 6, y - 6, w + 12, h + 12)}


PAGES = {
    "daily_hub": ("hub_heading.png", "hub_daily_label.png"),
    "daily_events": ("events_moon.png", "events_jupiter.png"),
    "daily_difficulties": ("difficulty_extreme.png", "difficulty_very_hard.png", "difficulty_extreme_available.png"),
    "daily_entry": ("entry_title.png", "entry_moon_extreme.png"),
    "legend_list": ("legend_heading.png", "legend_sort.png"),
    "race_hub": ("race_heading.png", "race_daily_card.png"),
    "daily_selection": ("selection_instruction.png", "selection_decide.png", "selection_moon_extreme.png"),
    "daily_batch_confirm": ("batch_confirm_heading.png", "batch_confirm_instruction.png"),
    "daily_batch_summary": ("summary_heading.png", "summary_rewards.png", "summary_close.png"),
    "daily_sale_offer": ("sale_heading.png", "sale_destination.png", "sale_cancel.png"),
    "date_changed": ("date_changed_title.png", "date_changed_message.png", "date_changed_ok.png"),
}
SCREENS = {sid: tuple(_anchor(name) for name in names) for sid, names in PAGES.items()}

# 私有图像只保留相对路径，不嵌入源码；安装环境缺失时测试显式 skip。
EVIDENCE = (
    ("_research/feature-evidence/live333/daily-hub-current.png", "date_changed"),
    ("_research/feature-evidence/live333/refresh-notice-fresh.png", "date_changed"),
    ("_research/feature-evidence/live333/after-refresh-3.png", "unknown"),
    ("_research/feature-evidence/live285/after-entry-stable.png", "daily_selection"),
    ("_research/feature-evidence/live285/selection-fresh.png", "daily_selection"),
    ("_research/feature-evidence/live285/batch-final-fresh.png", "daily_batch_confirm"),
    ("_research/feature-evidence/live285/batch-consume-visual-verified.png", "daily_batch_confirm"),
    ("_research/feature-evidence/live285/batch-result-stable.png", "daily_batch_summary"),
    ("_research/feature-evidence/live285/result-close-preclick.png", "daily_batch_summary"),
    ("_research/feature-evidence/live285/after-result-close.png", "daily_sale_offer"),
    ("_research/feature-evidence/live285/sale-cancel-fresh.png", "daily_sale_offer"),
    ("_research/feature-evidence/live285/hub-post-batch286.png", "daily_hub"),
    ("_shots/feature_daily_hub.png", "daily_hub"),
    ("_shots/feature_daily_events.png", "daily_events"),
    ("_shots/feature_daily_difficulties.png", "daily_difficulties"),
    ("_shots/feature_daily_entry.png", "daily_entry"),
    ("_research/feature-evidence/legend_list_ready.png", "legend_list"),
    ("_research/feature-evidence/legend_probe_race_hub.png", "race_hub"),
    ("_research/feature-evidence/legend_probe_before.png", "daily_events"),
    ("_research/feature-evidence/legend_probe_daily_hub.png", "daily_hub"),
    ("_research/feature-evidence/legend_list.png", "unknown"),  # 实图是 Connecting。
    ("_shots/feature_probe_initial.png", "unknown"),
    ("_shots/feature_race_hub.png", "race_hub"),
    ("_shots/feature_daily_events_return.png", "daily_events"),
)


def load_image(image):
    if isinstance(image, np.ndarray):
        return image
    with Image.open(image) as source:
        return np.asarray(source.convert("RGB"))[:, :, ::-1].copy()


def _unknown(why, candidates=()):
    return {"sid": "unknown", "score": 0.0, "why": why, "candidates": list(candidates)}


@lru_cache(maxsize=256)
def _template(decoder, directory: str, name: str) -> np.ndarray | None:
    """模板解码结果按（解码器, 目录, 文件名）缓存；模板是静态资产，帧不在这里缓存。

    失败（缺文件、坏 PNG、纯色无判别力）也返回 None 并被缓存：否则同一帧的后续
    锚点、以及 1s 级循环的下一轮都要重新开一次盘上不存在的文件。缓存的是解码后的
    数组本身，调用方只读它（identify 里只做 std/match/astype，都不写回模板）。

    decoder 也进键：生产里 load_image 是同一个函数，缓存照常命中；测试用
    patch 换上另一个 load_image 时会换一整份缓存，被替换掉的解码器才能真的被看见。
    """
    try:
        tpl = decoder(Path(directory) / name)
        if tpl.std() < 1 or tpl.shape[0] < 2 or tpl.shape[1] < 2:
            return None
        return tpl
    except (OSError, ValueError, TypeError):
        return None


def clear_template_cache() -> None:
    """build_templates 重建模板后必须调用，否则仍用旧像素。"""
    _template.cache_clear()


def identify(image, *, templates_dir=None):
    """纯本地识别；证据不足、多个候选、异常均 unknown，无阈值覆盖开关。

    每个候选要求所有锚点过 NCC、原始 BGR MAE 和均值偏移三道门槛。
    不做曝光归一化：遮罩下 NCC 仍可接近 1，归一化会把这道护栏消掉。
    无任意未知弹窗检测能力；返回值仅是静态视觉身份证据，不是动作许可。
    """
    try:
        arr = load_image(image)
        if arr.shape != (1280, 720, 3) or arr.dtype != np.uint8:
            return _unknown("仅支持 720x1280 uint8 BGR，拒绝自动缩放或转换异常输入")
        directory = Path(templates_dir) if templates_dir is not None else TEMPLATES
        cache_key = str(directory)
        candidates = []
        for sid, anchors in SCREENS.items():
            parts = []
            for anchor in anchors:
                try:
                    tpl = _template(load_image, cache_key, anchor["tpl"])
                    if tpl is None:
                        raise ValueError("模板没有判别力")
                    score, x, y = imgmatch.match_in_roi(arr, tpl, anchor["roi"])
                    th, tw = tpl.shape[:2]
                    if x < 0 or y < 0:
                        raise ValueError("模板超过 ROI 或匹配无位置")
                    patch = arr[y:y + th, x:x + tw].astype(np.float32)
                    delta = patch - tpl.astype(np.float32)
                    mae = float(np.abs(delta).mean())
                    mean_shift = float(np.abs(delta.mean(axis=(0, 1))).max())
                    passed = score >= THRESHOLD and mae <= MAX_MAE and mean_shift <= MAX_MEAN_SHIFT
                    parts.append({"tpl": anchor["tpl"], "roi": list(anchor["roi"]),
                                  "score": score, "x": x, "y": y, "mae": mae,
                                  "mean_shift": mean_shift, "passed": passed})
                except (OSError, ValueError, TypeError):
                    parts.append({"tpl": anchor["tpl"], "score": -1.0, "passed": False,
                                  "error": "模板不可用或无有效匹配"})
            candidates.append({"sid": sid, "score": min(p["score"] for p in parts),
                               "passed": all(p["passed"] for p in parts), "anchors": parts})
        hits = [c for c in candidates if c["passed"]]
        # 不依赖候选顺序抢答：多页同时满足也要拒识，避免底层页盖过 modal。
        if len(hits) != 1:
            return _unknown("没有完整证据" if not hits else "多个页面证据冲突", candidates)
        return {"sid": hits[0]["sid"], "score": hits[0]["score"],
                "why": "所有独有锚点与原始像素外观同时通过", "candidates": candidates}
    except Exception:
        # 上层可能把异常当命中；本模块只返回 unknown，绝不让坏输入变成成功。
        return _unknown("图片读取或匹配异常")


def build_templates():
    """从真实截图裁资产并记录来源哈希；不生成任何预览或整屏副本。"""
    TEMPLATES.mkdir(parents=True, exist_ok=True)
    manifest = []
    for name, source, box in CROPS:
        path = ROOT / source
        with Image.open(path) as image:
            if image.size != (720, 1280):
                raise ValueError(f"unexpected size: {source}")
            x, y, w, h = box
            image.convert("RGB").crop((x, y, x + w, y + h)).save(TEMPLATES / name)
        manifest.append({"template": name, "source": source, "crop_xywh": list(box),
                         "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    (TEMPLATES / "provenance.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    clear_template_cache()   # --build-templates 之后同进程直接 evaluate，必须换新像素


def evaluate():
    """只读已保存帧；报告数值证据，不保存衍生图片。缺帧明确列出。"""
    rows, missing = [], []
    for relative, expected in EVIDENCE:
        path = ROOT / relative
        if not path.is_file():
            missing.append(relative)
            continue
        result = identify(path)
        rows.append({"path": relative, "expected": expected, "predicted": result["sid"],
                     "template_source": any(source == relative for _, source, _ in CROPS),
                     "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                     "candidates": result["candidates"]})
    summary = {}
    for sid in SCREENS:
        positives = [r for r in rows if r["expected"] == sid]
        negatives = [r for r in rows if r["expected"] != sid]
        def score(row):
            return next(c["score"] for c in row["candidates"] if c["sid"] == sid)
        tp = min((score(r) for r in positives), default=None)
        fp = max((score(r) for r in negatives), default=None)
        summary[sid] = {"positive_count": len(positives), "negative_count": len(negatives),
                        "tp_min_ncc": tp, "fp_max_ncc": fp,
                        "margin": tp - fp if tp is not None and fp is not None else None,
                        "true_positives": sum(r["predicted"] == sid for r in positives),
                        "false_positives": sum(r["predicted"] == sid for r in negatives)}
    return {"threshold": THRESHOLD, "max_mae": MAX_MAE, "max_mean_shift": MAX_MEAN_SHIFT,
            "rows": rows, "summary": summary, "missing": missing,
            "limitations": ["裁模板来源帧属于训练集；少量同次采样不等于独立设备泛化验证",
                            "仅720x1280与已取证语言/布局；滚动、排序变化、其他赛事详情可拒识",
                            "像素门槛防明显遮罩；无法保证不覆盖锚点的未知弹窗均可检测",
                            "不读取次数/资源，不输出动作，不保证可参赛"]}


def evaluate_robustness():
    """内存中扰动已有帧，返回数值；这些是合成反例，不冒充真实采样。"""
    rows = []
    entry_path = ROOT / "_shots/feature_daily_entry.png"
    entry = load_image(entry_path) if entry_path.is_file() else None
    for relative, sid in EVIDENCE:
        if sid == "unknown" or not (ROOT / relative).is_file():
            continue
        original = load_image(ROOT / relative)
        for factor in (.5, .75, .9):
            result = identify((original.astype(float) * factor).astype(np.uint8))
            candidate = next(c for c in result["candidates"] if c["sid"] == sid)
            rows.append({"source": relative, "kind": "synthetic_dim", "factor": factor,
                         "expected": "unknown", "predicted": result["sid"],
                         "underlying_ncc": candidate["score"],
                         "underlying_passed": candidate["passed"], "anchors": candidate["anchors"]})
        if entry is not None and sid != "daily_entry":
            overlaid = original.copy()
            overlaid[32:1252, 8:712] = entry[32:1252, 8:712]
            result = identify(overlaid)
            candidate = next(c for c in result["candidates"] if c["sid"] == sid)
            rows.append({"source": relative, "kind": "synthetic_entry_overlay",
                         "expected": "daily_entry", "predicted": result["sid"],
                         "underlying_ncc": candidate["score"],
                         "underlying_passed": candidate["passed"], "anchors": candidate["anchors"]})
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-templates", action="store_true")
    parser.add_argument("--evaluate", action="store_true")
    args = parser.parse_args()
    if args.build_templates:
        build_templates()
    if args.evaluate:
        report = evaluate()
        report["robustness"] = evaluate_robustness()
        destination = ROOT / "_research/feature-evidence/daily_race_vision_matrix.json"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
        print(f"missing={len(report['missing'])}; report={destination}")
        return int(any(r["predicted"] != r["expected"] for r in report["rows"] + report["robustness"])
                   or bool(report["missing"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
