"""只读合并调用方已核实的角色话数目录。"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter

try:
    from .story_character_rows import CharacterEpisodeCatalog, CharacterEpisodeRow
    from .story_submit import StorySubmitError
except ImportError:
    from story_character_rows import CharacterEpisodeCatalog, CharacterEpisodeRow
    from story_submit import StorySubmitError


_FIELD_ISSUES = {
    "title": {"clipped_title", "title_unverified"},
    "unlocked": {"unlock_fill_unknown"},
    "unread": {"unread_marker_unknown", "unread_marker_unverified"},
}
_PARTIAL_ISSUES = set().union(*_FIELD_ISSUES.values())


@dataclass(frozen=True)
class MergedCharacterEpisode:
    """跨帧语义记录；没有点击框和 needs_confirmation，不能冒充新帧行。"""

    character: str
    episode: int
    title: str | None
    unlocked: bool | None
    unread: bool | None
    issues: tuple[str, ...]
    observations: tuple[CharacterEpisodeRow, ...]


@dataclass(frozen=True)
class CharacterEpisodePages:
    """pages 保存原始逐帧证据，rows 供只读汇总。"""

    character: str
    pages: tuple[CharacterEpisodeCatalog, ...]
    rows: tuple[MergedCharacterEpisode, ...]
    traversal_complete: bool = field(default=False, init=False)
    free_semantics_confirmed: bool = field(default=False, init=False)
    can_start: bool = field(default=False, init=False)


def _verified(row: CharacterEpisodeRow, name: str):
    if _FIELD_ISSUES[name].intersection(row.issues):
        return None
    return getattr(row, name)


def _page_rows(page: CharacterEpisodeCatalog, character: str):
    if (type(page) is not CharacterEpisodeCatalog
            or type(page.character) is not str or not page.character.strip()
            or type(page.frame) is not str or not page.frame.strip()
            or page.character != character or type(page.issues) is not tuple or page.issues
            or type(page.rows) is not tuple or not 1 <= len(page.rows) <= 1000
            or any(getattr(page, key) is not False for key in
                   ("traversal_complete", "free_semantics_confirmed", "can_start"))):
        raise StorySubmitError("话数目录角色不一致、存在全局问题或无可用行")
    rows = {}
    for row in page.rows:
        if (type(row) is not CharacterEpisodeRow or row.character != character
                or type(row.episode) is not int or not 1 <= row.episode <= 999
                or row.episode in rows or type(row.issues) is not tuple
                or any(type(issue) is not str for issue in row.issues)
                or row.title is not None and (type(row.title) is not str or not row.title.strip())
                or any(value is not None and type(value) is not bool
                       for value in (row.unlocked, row.unread))):
            raise StorySubmitError("话数目录行角色不一致或同页话号重复")
        if set(row.issues) - _PARTIAL_ISSUES:
            raise StorySubmitError(f"第{row.episode}話的行定位不可信")
        rows[row.episode] = row
    return rows


def _merge_rows(observations: list[CharacterEpisodeRow]) -> MergedCharacterEpisode:
    def completeness(row):
        return (
            sum(_verified(row, name) is not None for name in _FIELD_ISSUES),
            -len(row.issues),
        )

    base = max(observations, key=completeness)
    values = {}
    unresolved = set()
    for name, field_issues in _FIELD_ISSUES.items():
        verified = {_verified(row, name) for row in observations}
        verified.discard(None)
        if len(verified) > 1:
            raise StorySubmitError(f"第{base.episode}話跨页字段 {name} 矛盾")
        values[name] = next(iter(verified), None)
        if values[name] is None:
            unresolved.update(field_issues)

    issues = tuple(dict.fromkeys(
        issue for row in observations for issue in row.issues if issue in unresolved
    ))
    return MergedCharacterEpisode(base.character, base.episode, **values,
                                  issues=issues, observations=tuple(observations))


def merge_character_episode_pages(
    catalogs: Iterable[CharacterEpisodeCatalog],
) -> CharacterEpisodePages:
    """合并按采集顺序传入的相邻目录，每个目录由调用方同帧核实。

    每对相邻页至少有一个共同话号，且该话在两页的已核实标题一致。
    rows 可含跨帧补全的字段，仅供读取，原帧证据见 pages。
    """
    pages = tuple(catalogs)
    if not pages:
        raise StorySubmitError("缺少角色话数目录页")

    character = pages[0].character
    previous = {}
    observations = {}
    order = TopologicalSorter()
    for index, page in enumerate(pages):
        current = _page_rows(page, character)
        if index and not any(
            _verified(current[number], "title") is not None
            and _verified(current[number], "title") == _verified(previous[number], "title")
            for number in current.keys() & previous.keys()
        ):
            raise StorySubmitError(f"第{index}、{index + 1}页缺少共同话号及一致的已核实标题")

        prior_number = None
        for number, row in current.items():
            observations.setdefault(number, []).append(row)
            if prior_number is None:
                order.add(number)
            else:
                order.add(number, prior_number)
            prior_number = number
        previous = current

    try:
        ordered = tuple(order.static_order())
    except CycleError as exc:
        raise StorySubmitError("话数目录跨页相对顺序矛盾") from exc
    rows = tuple(_merge_rows(observations[number]) for number in ordered)
    return CharacterEpisodePages(character, pages, rows)
