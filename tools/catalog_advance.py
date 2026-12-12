"""剧情目录推进：页面骨架共享，取点方式与文案按家族注入。

两个已取证家族只差「怎么取点」：模板坐标版用 `story_dialogs.identify_dialog` 判页、按固定坐标点击；
局部OCR版用 `story_catalog_ocr.read_story_page` 判页、按单一文字框点击。骨架（截图、等待、预期页、
身份复核、插槽守卫）一致，故收在 `catalog_advance()`；家族差异全是注入值，骨架里没有「是哪个家族」
的分支：

- `page_source(frame)` 判页；模板版把主页归成 `story_entry_home` 再交给步骤表，OCR版原生返回入口页。
- `steps[page]` 是「下一页 + 点击回调」，回调自己复核（OCR 版核标签和唯一框）并落输入。
- `texts` 保留各家族的失败文案；`max_wait` 是观察次数上限，None 表示不计数（已点击后仍停在原页
  即失败），OCR 版传 3；`slot_guard(catalog, episode)` 是家族自带的额外身份守卫，模板版不设。
- `walk` 是一程的状态、`nav` 是驱动。

到话数列表即停，不开播、不创建队列任务；调用方持 DeviceLease。
"""
import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import time
import uuid

try:
    from .story_dialogs import identify_dialog
    from .nav.identify import identify as identify_main
    from .story_catalog_ocr import read_story_page, line_text, REGIONS
    from .story_submit import StorySubmitError
    from .story_catalog_content import (HEADER_REGION, EPISODE_REGION, TITLE_REGION,
                                        read_chapter_identity, read_episode_identity)
except ImportError:
    from story_dialogs import identify_dialog
    from nav.identify import identify as identify_main
    from story_catalog_ocr import read_story_page, line_text, REGIONS
    from story_submit import StorySubmitError
    from story_catalog_content import (HEADER_REGION, EPISODE_REGION, TITLE_REGION,
                                        read_chapter_identity, read_episode_identity)

ENTRY_HOME = "story_entry_home"


@dataclass(frozen=True)
class CatalogTexts:
    """家族文案：共同的骨架失败点 + 只该家族走得到的两处分支。

    留空表示本家族走不到该分支（模板版不计数，所以没有观察耗尽的文案；OCR版无入口文案）。
    """

    frame_prefix: str
    shot_failed: str
    dialogs: dict
    page_mismatch: str
    catalog_unadapted: str
    chapter_mismatch: str
    entry_not_left: str = ""
    wait_exhausted: str = ""


@dataclass
class CatalogWalk:
    """一程的状态；键名与两个原类一致，调用方可继续读 expected_page。"""

    directory: Path
    expected_page: str | None = None
    dispatched_page: str | None = None
    wait_observations: int = 0
    ready: bool = False
    catalog: object = None
    episode: object = None


def catalog_advance(page_source, steps, *, max_wait, slot_guard, walk, nav, texts):
    """读一帧、最多一次目录点击；旧页不重放，加载页只等待。"""
    if walk.ready:
        return "catalog_ready"
    walk.directory.mkdir(parents=True, exist_ok=True)
    frame = str(walk.directory / (texts.frame_prefix + uuid.uuid4().hex + ".png"))
    if nav.shot(frame) is not True:
        raise StorySubmitError(texts.shot_failed)
    page = page_source(frame)

    def wait():
        walk.wait_observations += 1
        if max_wait is not None and walk.wait_observations > max_wait:
            raise StorySubmitError(texts.wait_exhausted)

    if page in texts.dialogs:
        raise StorySubmitError(texts.dialogs[page])
    if page == "unknown":
        if walk.expected_page is not None and max_wait is not None:
            wait()
        return "waiting"
    if walk.expected_page is not None and page != walk.expected_page:
        if page != walk.dispatched_page:
            raise StorySubmitError(texts.page_mismatch)
        # 还停在上一次点击的页面：不计数就硬失败，计数的家族靠观察次数用尽再失败。
        if max_wait is None:
            raise StorySubmitError(texts.entry_not_left)
        wait()
        return "waiting"
    walk.wait_observations = 0
    if page == "story_chapter1_episodes":
        catalog = read_chapter_identity(nav.ocr_saved_frame(frame, HEADER_REGION, scale=4))
        if (catalog.part, catalog.chapter) != (1, 1):
            raise StorySubmitError(texts.chapter_mismatch)
        episode = read_episode_identity(catalog,
            nav.ocr_saved_frame(frame, EPISODE_REGION, scale=4),
            nav.ocr_saved_frame(frame, TITLE_REGION, scale=4))
        if slot_guard is not None:
            slot_guard(catalog, episode)
        walk.catalog, walk.episode, walk.ready = catalog, episode, True
        return "catalog_ready"
    step = steps.get(page)
    if step is None:
        raise StorySubmitError(texts.catalog_unadapted)
    next_page, click = step
    click(frame)
    walk.expected_page, walk.dispatched_page = next_page, page
    return next_page


TEMPLATE_TEXTS = CatalogTexts(
    frame_prefix="catalog_",
    shot_failed="剧情目录截图失败，保留现场",
    dialogs={"connection_error": "连线错误，保留原执行；目录导航不返回标题或重播",
             "story_play_confirm": "已在播放确认，目录导航不确认开播或取消原执行"},
    page_mismatch="目录未到预期页面，不重放上一点击",
    catalog_unadapted="未适配的剧情目录",
    chapter_mismatch="读取章节与已适配的第1部第1章不符",
    entry_not_left="未离开主页，不重复点击故事入口")

# 模板坐标：已取证的固定点，模板命中即坐标可信，不再另核文字。
TEMPLATE_STEPS = {
    ENTRY_HOME: ("story_categories", (204, 1227)),
    "story_categories": ("story_main_parts", (212, 850)),
    "story_main_parts": ("story_part1_chapters", (186, 540)),
    "story_part1_chapters": ("story_chapter1_episodes", (368, 496)),
}

OCR_TEXTS = CatalogTexts(
    frame_prefix="story_ocr_",
    shot_failed="剧情OCR截图失败，保留现场",
    dialogs={"story_play_confirm": "剧情播放确认或连线错误未决；目录导航不处理或重播",
             "connection_error": "剧情播放确认或连线错误未决；目录导航不处理或重播"},
    page_mismatch="未到预期剧情目录，不重放上一输入",
    catalog_unadapted="未适配剧情OCR目录",
    chapter_mismatch="实际章节与已适配范围不符",
    wait_exhausted="剧情页面尚未切换，观察次数已用尽；保留预期页面，不重发输入")

# OCR 步骤：(目标文字, 下一页)；文字所属的已取证区由 REGIONS 给。
OCR_STEPS = {
    ENTRY_HOME: ("story_tab", "故事", "story_categories"),
    "story_entry_roster": ("story_tab", "故事", "story_categories"),
    "story_categories": ("category_main", "主線故事", "story_main_parts"),
    "story_main_parts": ("part1", "第1部", "story_part1_chapters"),
    "story_part1_chapters": ("chapter1", "第1章", "story_chapter1_episodes"),
}


def _tap_point(nav, point):
    def click(frame):
        nav.tap(*point, wait=2)
    return click


def _tap_ocr(nav, key, label):
    def click(frame):
        roi = REGIONS[key]
        blocks = nav.ocr_saved_frame(frame, roi, scale=4)
        if line_text(blocks, roi) != label:
            raise StorySubmitError("剧情目录目标文字未复核")
        visible = [b for b in blocks if b.get("text", "").strip()]
        # 目标点击必须有单一明确文字框；拆段仅用于只读身份，不合成点击框。
        if len(visible) != 1:
            raise StorySubmitError("剧情目录目标点击框不唯一")
        nav.tap_box(visible[0], why="剧情OCR目录：" + label, wait=2)
    return click


class StoryCatalogNavigation:
    """模板坐标版：主页及已取证主线第1章目录；到话数列表即停。"""

    def __init__(self, nav, root):
        self.nav = nav
        self.walk = CatalogWalk(Path(root) / "_research/feature-evidence/story_catalog")
        self.steps = {page: (nxt, _tap_point(nav, point)) for page, (nxt, point) in TEMPLATE_STEPS.items()}

    def page_source(self, frame):
        page = identify_dialog(frame)
        if page == "unknown" and identify_main(frame)["sid"] == "home":
            return ENTRY_HOME
        return page

    def advance_once(self):
        return catalog_advance(self.page_source, self.steps, walk=self.walk, nav=self.nav,
                               texts=TEMPLATE_TEXTS, max_wait=None, slot_guard=None)


class StoryCatalogOcrNavigation:
    """局部OCR版：从已取证主页、选人页底栏或主线目录到话数列表即停。"""

    def __init__(self, nav, root):
        self.nav = nav
        self.walk = CatalogWalk(Path(root) / "_research/feature-evidence/story_catalog_ocr")
        self.steps = {page: (nxt, _tap_ocr(nav, key, label))
                      for page, (key, label, nxt) in OCR_STEPS.items()}

    def page_source(self, frame):
        return read_story_page(frame, ocr_saved_frame=self.nav.ocr_saved_frame, allow_entry=True).page

    def _slot_guard(self, catalog, episode):
        # 当前只取证过第一话序幕；未来内容不能自动套用本槽位。
        if episode.episode != 1 or episode.title != "序幕":
            raise StorySubmitError("本话身份超出已取证槽位")

    def advance_once(self):
        return catalog_advance(self.page_source, self.steps, walk=self.walk, nav=self.nav,
                               texts=OCR_TEXTS, max_wait=3, slot_guard=self._slot_guard)


def _observe(route, require_paused_idle, call, *, limit, pause, timeout_text, entry_text=None):
    """实机循环：每步先核实暂停空闲；家族只差步数上限、重试间隔与越界文案。"""
    for _ in range(limit):
        require_paused_idle(call("/api/state"))
        status = route.advance_once()
        print(status, flush=True)
        if status == "catalog_ready":
            print(json.dumps(asdict(route.walk.episode), ensure_ascii=False), flush=True)
            return 0
        if status == "waiting" and entry_text is not None and route.walk.expected_page is None:
            raise StorySubmitError(entry_text)
        if status == "waiting":
            time.sleep(pause)
    raise StorySubmitError(timeout_text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--navigate", action="store_true", help="只到第1章话数目录，不开播")
    parser.add_argument("--ocr", action="store_true", help="用局部OCR取点，默认模板坐标")
    parser.add_argument("--frame", help="只读识别已有帧（OCR口径），不操作设备")
    args = parser.parse_args()
    if args.frame and not args.ocr:
        parser.error("--frame 以局部OCR口径识别，须同时指定 --ocr")
    if args.frame and args.navigate:
        parser.error("保存帧读取与实机导航不能混用")
    if not args.frame and not args.navigate:
        parser.print_help()
        return 0
    try:
        from . import nav_lib
    except ImportError:
        import nav_lib
    if args.frame:
        listing = read_story_page(args.frame, ocr_saved_frame=nav_lib.ocr_saved_frame)
        print(json.dumps(asdict(listing), ensure_ascii=False))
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
        if args.ocr:
            return _observe(StoryCatalogOcrNavigation(nav_lib, root), require_paused_idle, call,
                            limit=8, pause=0,
                            timeout_text="剧情目录步骤超出边界，保留现场",
                            entry_text="当前不是已取证入口或剧情目录；停止，不猜入口或自动恢复")
        return _observe(StoryCatalogNavigation(nav_lib, root), require_paused_idle, call,
                        limit=12, pause=1, timeout_text="剧情目录观察超时，保留现场")


if __name__ == "__main__":
    raise SystemExit(main())
