"""局部OCR导航已取证剧情目录；从已取证主页、选人页底栏或主线目录到话数列表即停。

不使用模板，不开播、不解释NEW、不修改剧情队列。
设备调用必须持有DeviceLease，逐步核实空闲暂停；未知页面仅等待。
"""
from dataclasses import asdict
import argparse
import json
from pathlib import Path
import uuid

try:
    from .story_catalog_ocr import read_story_page, line_text, REGIONS
    from .story_catalog_content import (HEADER_REGION, EPISODE_REGION, TITLE_REGION,
                                        read_chapter_identity, read_episode_identity)
    from .story_submit import StorySubmitError
except ImportError:
    from story_catalog_ocr import read_story_page, line_text, REGIONS
    from story_catalog_content import (HEADER_REGION, EPISODE_REGION, TITLE_REGION,
                                       read_chapter_identity, read_episode_identity)
    from story_submit import StorySubmitError

STEPS = {
    "story_entry_home": ("story_tab","故事","story_categories"),
    "story_entry_roster": ("story_tab","故事","story_categories"),
    "story_categories": ("category_main","主線故事","story_main_parts"),
    "story_main_parts": ("part1","第1部","story_part1_chapters"),
    "story_part1_chapters": ("chapter1","第1章","story_chapter1_episodes"),
}


class StoryCatalogOcrNavigation:
    def __init__(self, nav, directory):
        self.nav = nav
        self.directory = Path(directory)
        self.expected_page = None
        self.dispatched_page = None
        self.wait_observations = 0
        self.ready = False
        self.catalog = None
        self.episode = None

    def advance_once(self):
        if self.ready:
            return "catalog_ready"
        self.directory.mkdir(parents=True,exist_ok=True)
        frame = self.directory / ("story_ocr_" + uuid.uuid4().hex + ".png")
        if self.nav.shot(str(frame)) is not True:
            raise StorySubmitError("剧情OCR截图失败，保留现场")
        page = read_story_page(str(frame),ocr_saved_frame=self.nav.ocr_saved_frame,allow_entry=True).page
        if page in ("story_play_confirm","connection_error"):
            raise StorySubmitError("剧情播放确认或连线错误未决；目录导航不处理或重播")
        if page == "unknown" or (self.expected_page is not None and page == self.dispatched_page):
            if self.expected_page is not None:
                self.wait_observations += 1
                if self.wait_observations > 3:
                    raise StorySubmitError("剧情页面尚未切换，观察次数已用尽；保留预期页面，不重发输入")
            return "waiting"
        if self.expected_page is not None and page != self.expected_page:
            raise StorySubmitError("未到预期剧情目录，不重放上一输入")
        self.wait_observations = 0
        if page == "story_chapter1_episodes":
            catalog = read_chapter_identity(
                self.nav.ocr_saved_frame(str(frame),HEADER_REGION,scale=4))
            if (catalog.part,catalog.chapter) != (1,1):
                raise StorySubmitError("实际章节与已适配范围不符")
            episode = read_episode_identity(catalog,
                self.nav.ocr_saved_frame(str(frame),EPISODE_REGION,scale=4),
                self.nav.ocr_saved_frame(str(frame),TITLE_REGION,scale=4))
            # 当前只取证过第一话序幕；未来内容不能自动套用本槽位。
            if episode.episode != 1 or episode.title != "序幕":
                raise StorySubmitError("本话身份超出已取证槽位")
            self.catalog, self.episode = catalog, episode
            self.ready = True
            return "catalog_ready"
        if page not in STEPS:
            raise StorySubmitError("未适配剧情OCR目录")
        key,label,next_page = STEPS[page]
        roi = REGIONS[key]
        blocks = self.nav.ocr_saved_frame(str(frame),roi,scale=4)
        if line_text(blocks,roi) != label:
            raise StorySubmitError("剧情目录目标文字未复核")
        visible = [b for b in blocks if b.get("text","").strip()]
        # 目标点击必须有单一明确文字框；拆段仅用于只读身份，不合成点击框。
        if len(visible) != 1:
            raise StorySubmitError("剧情目录目标点击框不唯一")
        self.expected_page = next_page
        self.dispatched_page = page
        self.nav.tap_box(visible[0],why="剧情OCR目录：" + label,wait=2)
        return next_page


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frame",help="只读识别已有帧，不操作设备")
    parser.add_argument("--navigate",action="store_true",help="从已取证主页/选人页底栏或剧情目录到话数列表即停")
    args = parser.parse_args()
    if not args.frame and not args.navigate:
        parser.print_help()
        return 0
    if args.frame and args.navigate:
        parser.error("保存帧读取与实机导航不能混用")
    try:
        from . import nav_lib
    except ImportError:
        import nav_lib
    if args.frame:
        print(json.dumps(asdict(read_story_page(args.frame,ocr_saved_frame=nav_lib.ocr_saved_frame)),ensure_ascii=False))
        return 0
    try:
        from .device_lease import DeviceLease
        from .daily_race_probe import require_paused_idle
        from .webui.run_via_api import call
    except ImportError:
        from device_lease import DeviceLease
        from daily_race_probe import require_paused_idle
        from webui.run_via_api import call
    root = Path(__file__).resolve().parents[1]
    with DeviceLease():
        route = StoryCatalogOcrNavigation(nav_lib,root/"_research/feature-evidence/story_catalog_ocr")
        for _ in range(8):
            require_paused_idle(call("/api/state"))
            status = route.advance_once()
            print(status,flush=True)
            if status == "catalog_ready":
                print(json.dumps(asdict(route.episode),ensure_ascii=False),flush=True)
                return 0
            if status == "waiting" and route.expected_page is None:
                raise StorySubmitError("当前不是已取证入口或剧情目录；停止，不猜入口或自动恢复")
        raise StorySubmitError("剧情目录步骤超出边界，保留现场")


if __name__ == "__main__":
    raise SystemExit(main())
