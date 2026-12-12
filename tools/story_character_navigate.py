"""黄金船角色故事导航，停在选话后新截图核实的播放确认窗。"""
from dataclasses import dataclass
from pathlib import Path
import uuid

from PIL import Image

if __package__:
    from .story_catalog_ocr import MODAL_ROI, REGIONS, line_text, normalized
    from .story_submit import StorySubmitError
else:
    from story_catalog_ocr import MODAL_ROI, REGIONS, line_text, normalized
    from story_submit import StorySubmitError

# live338 角色列表与黄金船首屏实际可见行。
HEADER_ROI = (10, 5, 145, 55)
CHARACTER_ROI = (245, 485, 122, 56)
CHARACTER = "黃金船"
EPISODES = {
    4: (922, "地表最強賽馬娘", ("地表最強賽馬娘",)),
    5: (777, "暈頭轉向兩人三腳！", ("暈頭轉向兩人三腳", "暈頭轉向兩人三腳！")),
    6: (632, "跟阿船一起守護和平！？", ("跟阿船一起守護和平!?",)),
    7: (487, "夏天就是要秘境大探險！", ("夏天就是要秘境大探險！", "夏天就是要祕境大探險！")),
}


@dataclass(frozen=True)
class CharacterStoryFrame:
    page: str
    frame: str
    episode: int | None = None
    title: str | None = None
    unlocked: bool | None = None
    tap_box: dict | None = None


@dataclass(frozen=True)
class CharacterStoryConfirmation:
    character: str
    episode: int
    title: str
    episode_frame: str
    confirm_frame: str


def _episode_layout(episode, character=CHARACTER):
    layouts = EPISODES if character == CHARACTER else {
        6: (632, "my road so long……", ("my road so long", "my road so long……")),
    } if character == "伏特加" else {}
    if type(episode) is not int or episode not in layouts:
        raise StorySubmitError(f"角色 {character!r} 话数 {episode!r} 不在已取证范围")
    return layouts[episode]


def _required_text(blocks, roi, allowed, description):
    try:
        actual = line_text(blocks, roi)
    except ValueError as exc:
        raise StorySubmitError(f"{description} OCR 未核实") from exc
    if actual not in tuple(normalized(label) for label in allowed):
        raise StorySubmitError(f"{description} OCR 不符：{actual!r}")


def _one_box(blocks, roi, allowed, description):
    _required_text(blocks, roi, allowed, description)
    visible = [block for block in blocks if block.get("text", "").strip()]
    if len(visible) != 1:
        raise StorySubmitError(f"{description}没有唯一 OCR 原框")
    return visible[0]


def _row_fill(image, y):
    # 第7话锁定前后文字完全相同。三个文字外底色点同时为已取证白色才准点。
    pixels = [image.getpixel((x, y)) for x in (405, 500, 570)]
    if all(pixel == (255, 255, 255) for pixel in pixels):
        return True
    if all(pixel == (162, 159, 164) for pixel in pixels):
        return False
    return None


def read_character_story_frame(frame, episode, *, ocr_saved_frame, character=CHARACTER):
    """只读保存帧。通用确认窗的身份由导航的前后帧建立关联。"""
    y, title, title_variants = _episode_layout(episode, character)
    frame = str(frame)

    def read(roi):
        return ocr_saved_frame(frame, roi, scale=4)

    def require(roi, labels, description):
        _required_text(read(roi), roi, labels, description)

    modal_blocks = read(MODAL_ROI)
    modal_tokens = "".join(normalized(b.get("text", "")) for b in modal_blocks)
    if any(word in modal_tokens for word in ("播放", "確認", "确认", "連線", "连线", "錯誤", "错误")):
        _required_text(modal_blocks, MODAL_ROI, ("故事播放確認",), "剧情弹窗标题")
        require(REGIONS["voice"], ("語音設定",), "播放确认语音区")
        require(REGIONS["cancel"], ("取消",), "播放确认取消按钮")
        return CharacterStoryFrame("story_play_confirm", frame)

    try:
        header = line_text(read(HEADER_ROI), HEADER_ROI)
    except ValueError as exc:
        raise StorySubmitError("未知角色剧情页面：页首 OCR 未核实") from exc
    names = (character, "黄金船") if character == CHARACTER else (character,)
    if header not in ("賽馬娘故事", *names):
        raise StorySubmitError(f"未知角色剧情页面：页首 {header!r}")
    require(REGIONS["back"], ("返回",), "角色剧情返回按钮")
    with Image.open(frame) as source:
        if source.size != (720, 1280):
            raise StorySubmitError(f"角色剧情截图尺寸不符：{source.size}")
        image = source.convert("RGB")
        if header == "賽馬娘故事":
            card_roi = CHARACTER_ROI if character == CHARACTER else (245, 630, 122, 56)
            box = _one_box(read(card_roi), card_roi, names, "目标角色卡")
            if _row_fill(image, card_roi[1] + 25) is not True:
                raise StorySubmitError("角色卡底色未核实，可能有遮挡")
            return CharacterStoryFrame("story_character_list", frame, tap_box=box)

        require(REGIONS["bookmark"], ("書籤設定",), "话数列表书签按钮")
        number_roi = (248, y, 98, 53)
        box = _one_box(read(number_roi), number_roi, (f"第{episode}話", f"第{episode}话"), "目标话数")
        require((247, y + 60, 266, 51), title_variants, "目标话标题")
        unlocked = _row_fill(image, y + 23)
        return CharacterStoryFrame("story_character_episodes", frame, episode, title, unlocked, box)


class StoryCharacterNavigation:
    """调用方持有同一个 DeviceLease，并提供核实空闲暂停的 guard（失败时抛异常）。"""

    def __init__(self, nav, directory, episode, *, guard, character=CHARACTER):
        _episode_layout(episode, character)
        self.nav = nav
        self.character = character
        self.directory = Path(directory)
        self.episode = episode
        self.guard = guard
        self.confirmation = None
        self._character_dispatched = False
        self._episode_source = None

    def advance_once(self):
        """每次新取帧，至多输入一次。confirm_ready 时通过 confirmation 读取前后证据。"""
        if self.confirmation is not None:
            return "confirm_ready"
        self.guard()
        self.directory.mkdir(parents=True, exist_ok=True)
        frame = str(self.directory / f"story_character_{uuid.uuid4().hex}.png")
        if self.nav.shot(frame) is not True or not Path(frame).is_file():
            raise StorySubmitError("角色剧情新截图失败")
        page = read_character_story_frame(frame, self.episode, ocr_saved_frame=self.nav.ocr_saved_frame,
                                          character=self.character)

        if self._episode_source is not None:
            if page.page != "story_play_confirm":
                raise StorySubmitError("选话后新帧未核实播放确认，停止且不重发选话")
            source = self._episode_source
            self.confirmation = CharacterStoryConfirmation(self.character, source.episode, source.title, source.frame, frame)
            return "confirm_ready"
        if page.page == "story_play_confirm":
            raise StorySubmitError("已有通用播放确认窗，无法归属指定话数")
        if page.page == "story_character_list":
            if self._character_dispatched:
                raise StorySubmitError("角色输入后仍在角色列表，停止且不重发")
            self.guard()
            self._character_dispatched = True
            self.nav.tap_box(page.tap_box, why="打开黄金船话数列表", wait=2)
            return "character_dispatched"
        if page.unlocked is not True:
            detail = "仍为锁定底色" if page.unlocked is False else "开放底色未知"
            raise StorySubmitError(f"{self.character}第{self.episode}话{detail}，禁止选话")
        self.guard()
        # 传输结果未知时仍只允许读新帧，避免重发落到弹窗上的点击。
        self._episode_source = page
        self.nav.tap_box(page.tap_box, why=f"打开黄金船第{self.episode}话播放确认", wait=2)
        return "episode_dispatched"
