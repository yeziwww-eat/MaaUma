"""读取已取证主线目录及序幕槽位的内容身份；不生成开播或完成凭证。"""
from dataclasses import dataclass
import re
import unicodedata

try:
    from .story_submit import StorySubmitError
except ImportError:
    from story_submit import StorySubmitError

HEADER_REGION = (12, 8, 155, 42)
EPISODE_REGION = (249, 561, 95, 52)
TITLE_REGION = (249, 621, 100, 55)

@dataclass(frozen=True)
class StoryCatalogIdentity:
    kind: str
    target: str
    part: int
    chapter: int

@dataclass(frozen=True)
class StoryEpisodeIdentity:
    kind: str
    target: str
    episode: int
    title: str


def _one_text(blocks, region):
    x, y, w, h = region
    values = []
    for block in blocks:
        text = unicodedata.normalize("NFKC", block.get("text", "")).strip()
        if not text:
            continue
        box = block.get("box", ())
        if (len(box) != 4 or not x <= box[0] or not y <= box[1]
                or box[0] + box[2] > x+w or box[1] + box[3] > y+h
                or block.get("score", 0) < .9):
            raise StorySubmitError("主线目录内容读数未核实")
        values.append(text)
    if len(values) != 1:
        raise StorySubmitError("主线目录内容缺失或不唯一")
    return values[0]


def read_chapter_identity(blocks):
    try:
        try:
            from .story_catalog_ocr import line_text
        except ImportError:
            from story_catalog_ocr import line_text
        text = line_text(blocks, HEADER_REGION)
    except ValueError as exc:
        raise StorySubmitError("主线部章标题不是可信同一行") from exc
    match = re.fullmatch(r"第([1-9][0-9]?)部第([1-9][0-9]?)章", text)
    if match is None:
        raise StorySubmitError("主线目录部章编号无法准确读取")
    part, chapter = map(int, match.groups())
    return StoryCatalogIdentity("main", f"part{part}.chapter{chapter}", part, chapter)


def read_episode_identity(catalog, number_blocks, title_blocks):
    """仅读取已取证槽位；章节、话数及标题来自同一已识别帧的独立ROI。"""
    text = "".join(_one_text(number_blocks, EPISODE_REGION).split())
    match = re.fullmatch(r"第([1-9][0-9]?)話", text)
    if match is None:
        raise StorySubmitError("话数编号无法准确读取")
    episode = int(match.group(1))
    title = _one_text(title_blocks, TITLE_REGION)
    return StoryEpisodeIdentity(catalog.kind, f"{catalog.target}.episode{episode}", episode, title)
