"""从育成结算保存帧识别已取证的角色故事开放弹窗。"""
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from PIL import Image

try:
    from .story_catalog_ocr import line_text
    from .story_queue import StoryQueueError
except ImportError:
    from story_catalog_ocr import line_text
    from story_queue import StoryQueueError


# _debug/settle_unknown_20261123-223215.png 的真实弹窗。话数和标题只区分开放版本。
_TITLE = (230, 385, 255, 55)
_STATUS = (245, 688, 235, 53)
_RETURN = (265, 805, 195, 60)
_CHARACTER = (20, 447, 160, 40)
_EPISODE = (247, 498, 140, 55)
_EPISODE_TITLE = (247, 554, 375, 58)
_CHARACTER_OCR = {"鶴丸強志": "鶴丸強志", "鹤丸強志": "鶴丸強志", "鹤丸强志": "鶴丸強志"}
_SUPPORTED = {("鶴丸強志", "第5話", "藍色夜空中")}
# 与 StoryUnlockNotice.identity 同构的已适配身份；绑定只认这份白名单，未知版式不落目标。
SUPPORTED_IDENTITIES = tuple(
    ("character", character, f"{episode}/{title}") for character, episode, title in _SUPPORTED)


@dataclass(frozen=True)
class StoryUnlockNotice:
    frame: Path
    frame_sha256: str
    character: str
    episode: str
    title: str

    @property
    def identity(self):
        return ("character", self.character, f"{self.episode}/{self.title}")

    def check_frame(self):
        if sha256(self.frame.read_bytes()).hexdigest() != self.frame_sha256:
            raise StoryQueueError("开放提示原帧已变化或不属于本次采集")


def unlock_return_button(blocks):
    """从结算主循环的同帧 OCR 中筛出已取证弹窗和唯一返回控件。"""
    def in_region(roi):
        rx, ry, rw, rh = roi
        matches = []
        for block in blocks:
            x, y, w, h = block["box"]
            if rx <= x <= x + w <= rx + rw and ry <= y <= y + h <= ry + rh:
                matches.append(block)
        return matches

    try:
        if (line_text(in_region(_TITLE), _TITLE) != "開放賽馬娘故事"
                or line_text(in_region(_STATUS), _STATUS) != "已開放賽馬娘故事"):
            return None
        buttons = in_region(_RETURN)
        if len(buttons) == 1 and line_text(buttons, _RETURN) == "前往主頁面":
            return buttons[0]
    except (KeyError, TypeError, ValueError):
        pass
    return None


def read_saved_unlock_notice(frame, *, frame_sha256, ocr_saved_frame):
    """用原帧上的弹窗、角色和内容行识别开放事件。未知版式或身份返回 None。"""
    path = Path(frame)
    data = path.read_bytes()
    if sha256(data).hexdigest() != frame_sha256:
        raise StoryQueueError("开放提示原帧摘要不匹配")
    with Image.open(BytesIO(data), formats=("PNG",)) as image:
        if image.size != (720, 1280):
            return None
        image.verify()

    def read(roi, scale):
        blocks = ocr_saved_frame(str(path), roi, scale=scale)
        return line_text(blocks, roi)

    try:
        if (read(_TITLE, 3) != "開放賽馬娘故事"
                or read(_STATUS, 3) != "已開放賽馬娘故事"
                or read(_RETURN, 3) != "前往主頁面"):
            return None
        character = _CHARACTER_OCR.get(read(_CHARACTER, 2))
        episode = read(_EPISODE, 2)
        title = read(_EPISODE_TITLE, 2)
    except ValueError:
        return None
    if (character, episode, title) not in _SUPPORTED:
        return None
    notice = StoryUnlockNotice(path, frame_sha256, character, episode, title)
    notice.check_frame()
    return notice
