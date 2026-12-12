"""实际取证的剧情目录、播放确认和连线错误；只读固定ROI，不开播/领奖。"""
import argparse
import hashlib
import json

import numpy as np
from PIL import Image

try:
    from .daily_race_vision import ROOT, load_image, THRESHOLD, MAX_MAE, MAX_MEAN_SHIFT
    from .nav.imgmatch import match_in_roi
except ImportError:
    from daily_race_vision import ROOT, load_image, THRESHOLD, MAX_MAE, MAX_MEAN_SHIFT
    from nav.imgmatch import match_in_roi

TEMPLATES = ROOT / "MaaUma/assets/templates/story"
# 只裁目录身份和控件静态字形，不含背景角色、NEW、开放数或选中状态。
CROPS = (
    ("play_title.png", "episode-current.png", (264, 398, 193, 35)),
    ("voice_heading.png", "episode-current.png", (32, 618, 94, 29)),
    ("play_ok.png", "episode-current.png", (481, 815, 75, 38)),
    ("connection_title.png", "story-playing.png", (295, 398, 132, 34)),
    ("connection_message.png", "story-playing.png", (230, 597, 251, 28)),
    ("return_title.png", "story-playing.png", (301, 816, 119, 36)),
    ("category_heading.png", "story-categories.png", (52, 164, 79, 45)),
    ("category_main.png", "story-categories.png", (151, 908, 122, 29)),
    ("category_character.png", "story-categories.png", (430, 908, 157, 30)),
    ("parts_heading.png", "main-parts-stable.png", (22, 17, 86, 24)),
    ("parts_first.png", "main-parts-stable.png", (35, 537, 148, 52)),
    ("parts_second.png", "main-parts-stable.png", (375, 536, 130, 54)),
    ("chapter_part_heading.png", "part1-chapters.png", (15, 12, 82, 33)),
    ("chapter_first.png", "part1-chapters.png", (477, 441, 168, 41)),
    ("chapter_first_title.png", "part1-chapters.png", (468, 497, 176, 27)),
    ("episodes_heading.png", "chapter1-episodes.png", (21, 17, 128, 27)),
    ("episodes_back.png", "chapter1-episodes.png", (51, 1066, 62, 28)),
    ("episodes_book_settings.png", "chapter1-episodes.png", (570, 1068, 102, 27)),
)
PAGES = {
    "story_play_confirm": ("play_title.png", "voice_heading.png", "play_ok.png"),
    "connection_error": ("connection_title.png", "connection_message.png", "return_title.png"),
    "story_categories": ("category_heading.png", "category_main.png", "category_character.png"),
    "story_main_parts": ("parts_heading.png", "parts_first.png", "parts_second.png"),
    "story_part1_chapters": ("chapter_part_heading.png", "chapter_first.png", "chapter_first_title.png"),
    "story_chapter1_episodes": ("episodes_heading.png", "episodes_back.png", "episodes_book_settings.png"),
}


def identify_dialog(frame):
    """目录及弹窗的单一图像边界；全部锚点通过才命中，不推断NEW或开放数。"""
    arr = load_image(frame)
    if arr.shape != (1280, 720, 3) or arr.dtype != np.uint8:
        return "unknown"
    hits = []
    for page, names in PAGES.items():
        passed = True
        for name in names:
            _, _, (x, y, w, h) = next(c for c in CROPS if c[0] == name)
            tpl = load_image(TEMPLATES / name)
            score, left, top = match_in_roi(arr, tpl, (x-6, y-6, w+12, h+12))
            if left < 0 or top < 0:
                passed = False
                break
            delta = arr[top:top+h, left:left+w].astype(np.float32) - tpl.astype(np.float32)
            if (score < THRESHOLD or float(np.abs(delta).mean()) > MAX_MAE
                    or float(np.abs(delta.mean(axis=(0, 1))).max()) > MAX_MEAN_SHIFT):
                passed = False
                break
        if passed:
            hits.append(page)
    return hits[0] if len(hits) == 1 else "unknown"


def inspect_saved_dialog(frame):
    """页面观察不是开播/跳过/领奖凭证；不生成队列任务或完成标记。"""
    page = identify_dialog(frame)
    reasons = {
        "story_play_confirm": "仅核实播放选项弹窗；具体剧情和跳过领奖流程仍待核实",
        "connection_error": "连线错误，原打开结果未核实；保留现场，不自动重播",
        "story_categories": "仅核实故事分类目录",
        "story_main_parts": "仅核实主线部目录",
        "story_part1_chapters": "仅核实第1部章节目录",
        "story_chapter1_episodes": "仅核实第1章话数目录；不推断免费、未读或完成",
        "unknown": "没有完整已取证页面证据",
    }
    return {"page": page,
            "status": "needs_review" if page in ("unknown", "connection_error") else "page_only",
            "reason": reasons[page]}


def build_templates():
    source_root = ROOT / "_research/feature-evidence/live291"
    TEMPLATES.mkdir(parents=True, exist_ok=True)
    manifest = []
    for name, source, (x, y, w, h) in CROPS:
        path = source_root / source
        with Image.open(path) as frame:
            if frame.size != (720, 1280):
                raise ValueError("只支持已取证720x1280布局")
            frame.convert("RGB").crop((x, y, x+w, y+h)).save(TEMPLATES / name)
        manifest.append({"template": name, "source": str(path.relative_to(ROOT)),
                         "crop_xywh": [x, y, w, h],
                         "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    (TEMPLATES / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-templates", action="store_true")
    parser.add_argument("--frame", help="读取已有截图，不捕获或操作设备")
    args = parser.parse_args()
    if args.build_templates:
        build_templates()
    if args.frame:
        print(json.dumps(inspect_saved_dialog(args.frame), ensure_ascii=False))


if __name__ == "__main__":
    main()
