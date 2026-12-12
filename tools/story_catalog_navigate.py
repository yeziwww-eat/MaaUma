"""主页及已取证主线第1章目录导航；到话数列表即停，不开播、不创建队列任务。

调用方持DeviceLease。页面识别复用story_dialogs；不解读NEW、锁或开放数。
"""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
import time
import uuid

try:
    from .story_dialogs import identify_dialog
    from .nav.identify import identify as identify_main
    from .story_submit import StorySubmitError
    from .story_catalog_content import (HEADER_REGION, EPISODE_REGION, TITLE_REGION,
                                        read_chapter_identity, read_episode_identity)
except ImportError:
    from story_dialogs import identify_dialog
    from nav.identify import identify as identify_main
    from story_submit import StorySubmitError
    from story_catalog_content import (HEADER_REGION, EPISODE_REGION, TITLE_REGION,
                                        read_chapter_identity, read_episode_identity)


class StoryCatalogNavigation:
    def __init__(self, nav, directory):
        self.nav = nav
        self.directory = Path(directory)
        self.expected_page = None
        self.ready = False
        self.catalog = None
        self.episode = None

    def advance_once(self):
        """读取一个新帧、最多一个目录点击；旧页不重放，加载页只等待。"""
        if self.ready:
            return "catalog_ready"
        self.directory.mkdir(parents=True, exist_ok=True)
        frame = self.directory / ("catalog_" + uuid.uuid4().hex + ".png")
        if self.nav.shot(str(frame)) is not True:
            raise StorySubmitError("剧情目录截图失败，保留现场")
        page = identify_dialog(str(frame))
        if page == "connection_error":
            raise StorySubmitError("连线错误，保留原执行；目录导航不返回标题或重播")
        if page == "story_play_confirm":
            raise StorySubmitError("已在播放确认，目录导航不确认开播或取消原执行")
        if page == "unknown":
            if identify_main(str(frame))["sid"] == "home":
                if self.expected_page is not None:
                    raise StorySubmitError("未离开主页，不重复点击故事入口")
                self.expected_page = "story_categories"
                self.nav.tap(204, 1227, wait=2)
                return "story_categories"
            return "waiting"
        if self.expected_page is not None and page != self.expected_page:
            raise StorySubmitError("目录未到预期页面，不重放上一点击")
        if page == "story_chapter1_episodes":
            self.catalog = read_chapter_identity(
                self.nav.ocr_saved_frame(str(frame), HEADER_REGION, scale=4))
            if (self.catalog.part, self.catalog.chapter) != (1, 1):
                raise StorySubmitError("读取章节与已适配的第1部第1章不符")
            self.episode = read_episode_identity(
                self.catalog,
                self.nav.ocr_saved_frame(str(frame), EPISODE_REGION, scale=4),
                self.nav.ocr_saved_frame(str(frame), TITLE_REGION, scale=4))
            self.ready = True
            return "catalog_ready"
        if page == "story_categories":
            next_page, point = "story_main_parts", (212, 850)
        elif page == "story_main_parts":
            next_page, point = "story_part1_chapters", (186, 540)
        elif page == "story_part1_chapters":
            next_page, point = "story_chapter1_episodes", (368, 496)
        else:
            raise StorySubmitError("未适配的剧情目录")
        self.expected_page = next_page
        self.nav.tap(*point, wait=2)
        return next_page


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--navigate", action="store_true", help="只到第1章话数目录，不开播")
    args = parser.parse_args()
    if not args.navigate:
        parser.print_help()
        return 0
    try:
        from . import nav_lib
        from .device_lease import DeviceLease
        from .daily_race_probe import require_paused_idle
        from .webui.run_via_api import call
    except ImportError:
        import nav_lib
        from device_lease import DeviceLease
        from daily_race_probe import require_paused_idle
        from webui.run_via_api import call
    root = Path(__file__).resolve().parents[1]
    with DeviceLease():
        route = StoryCatalogNavigation(nav_lib, root / "_research/feature-evidence/story_catalog")
        for _ in range(12):
            require_paused_idle(call("/api/state"))
            status = route.advance_once()
            print(status, flush=True)
            if status == "catalog_ready":
                print(json.dumps(asdict(route.episode), ensure_ascii=False), flush=True)
                return 0
            if status == "waiting":
                time.sleep(1)
        raise StorySubmitError("剧情目录观察超时，保留现场")


if __name__ == "__main__":
    raise SystemExit(main())
