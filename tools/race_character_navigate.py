"""Fixed-click selection ending at the Round341 legend race roster."""

import json
from pathlib import Path
from uuid import uuid4

from PIL import Image

from legend_race_ocr import _unique
from task_click_chain import run_click_chain

HEADER = (12, 10, 165, 36)
OPPONENT = (196, 56, 108, 40)
SORT_LABEL = (415, 975, 126, 31)
ORDER_LABEL = (603, 974, 51, 32)
DECIDE_LABEL = (307, 1055, 105, 51)
# live341/legend-final-loaded.png、live398/automatic-race-resume/roster-*.png（長賽事名在此 ROI 被裁）。
ROSTER_TITLE = (311, 71, 173, 35)
ROSTER_CONTINUE = (310, 1150, 100, 51)
ROSTER_BACK = (38, 1153, 84, 46)
# 標題是賽事名本身（難度後綴會被 ROI 裁掉，故不作判據）；選人頁這一帶只剩卡片斜紋與賽事名字尾。
ROSTER_TITLE_MARKS = {"選擇參賽賽馬娘", "決定"}
# 賽事名本身不帶句末標點；win 頁「真的是非常厲害的成就。」只有行尾被 ROI 裁進來，命中的正是
# 「成就。」（live341/legend-win-settled.png 實測），這條是唯一擋得住它又碰不到賽事名的判據。
ROSTER_TITLE_SENTENCE_END = {"。", "、", "."}
# 標題至少要有 2 個非標點字：單字廢塊（'福'、'-'、'た'、'さ'、'*'）靠下面的漢字判據兜不住。
# _unique 會把全形標點 NFKC 成 ASCII（「（」→「(」），故這裡只列正規化後真正會出現的字元。
ROSTER_TITLE_PUNCTUATION = ROSTER_TITLE_SENTENCE_END | {"!", "?", "・", "(", ")", "*", "-"}
DISTANCE_SORT = {"距離資質", "距离资质"}
ASCENDING = {"升序", "昇序"}
DESCENDING = {"降序"}


class RaceCharacterNavigationError(RuntimeError):
    pass


def _label(nav, frame, roi):
    hits = []
    for block in nav.ocr_saved_frame(str(frame), roi, scale=3):
        text, valid = _unique([block], roi)
        if valid is not None:
            hits.append((valid["box"][0], text))
    return "".join(text for _, text in sorted(hits))


def _capture(nav, frame):
    if nav.shot(str(frame)) is not True:
        raise RaceCharacterNavigationError(f"无法保存选马导航新帧：{frame}")
    with Image.open(frame) as source:
        if source.size != (720, 1280):
            raise RaceCharacterNavigationError(f"截图应为 720×1280，实为 {source.size}：{frame}")
        return source.convert("RGB")


def _selection(nav, frame):
    image = _capture(nav, frame)
    if (_label(nav, frame, HEADER) != "選擇參賽賽馬娘"
            and _label(nav, frame, OPPONENT) != "VS神鷹"):
        return None
    red, green, blue = image.getpixel((250, 1070))
    if (not (105 <= red <= 175 and green >= 200 and blue <= 55)
            or _label(nav, frame, DECIDE_LABEL) != "決定"):
        return None
    sort = _label(nav, frame, SORT_LABEL)
    order = _label(nav, frame, ORDER_LABEL)
    if sort and order in ASCENDING | DESCENDING:
        return {"sort": sort, "order": order}
    return None


def _is_roster(nav, frame):
    _capture(nav, frame)
    if (_label(nav, frame, ROSTER_CONTINUE) != "繼續"
            or _label(nav, frame, ROSTER_BACK) != "返回"):
        return False
    # 標題不綁具體賽事名：確有漢字/假名賽事名，且不是選人頁文案（選人頁此帶只有卡片斜紋與字尾）。
    # 位置判據（首字不貼 ROI 左沿）不可用：長賽事名同樣被 ROI 從左裁（live398 的「駿（日本打比）」
    # 首字 x 就貼在 311 左沿，垂直也只差 6.3px，跟 win 頁的 0px/0px 分不開）。
    title = _label(nav, frame, ROSTER_TITLE)
    return (not any(char in ROSTER_TITLE_SENTENCE_END for char in title)
            and sum(char not in ROSTER_TITLE_PUNCTUATION for char in title) >= 2
            and any("\u3040" <= char <= "\u9fff" for char in title)
            and not any(mark in title for mark in ROSTER_TITLE_MARKS))


def _taps(selection, menu_distance_y):
    taps = []
    if selection["sort"] not in DISTANCE_SORT:
        if menu_distance_y is None:
            raise RaceCharacterNavigationError("需用选马排序菜单的新帧取证提供 menu_distance_y")
        if type(menu_distance_y) is not int or not 0 <= menu_distance_y < 1280:
            raise RaceCharacterNavigationError(f"menu_distance_y 应为 0–1279 的整数，实为 {menu_distance_y!r}")
        taps.extend(((530, 990, .5), (530, menu_distance_y, .75)))
    if selection["order"] in DESCENDING:
        taps.append((640, 990, .75))
    return taps + [(90, 700, .75), (360, 1080, 1.0)]


def run_character_chain(nav, directory, *, guard, wait_ready, restart_home, menu_distance_y,
                        roster_check=None, context="legend",request_identity=None,selection_check=None):
    """Run one segment in an operation-specific evidence directory and stop at the roster."""
    if context not in ("legend", "story") or (context == "story" and not callable(roster_check)):
        raise RaceCharacterNavigationError("主线选马须提供比赛后继页面核验")
    if context=="story":
        if not request_identity or not callable(selection_check):
            raise RaceCharacterNavigationError("主线选马须绑定原请求并核验赛事选人页")
        from story_race_selection import run_story_race_selection
        return run_story_race_selection(nav,directory,request_identity=request_identity,
            selection_check=selection_check,roster_check=roster_check,guard=guard,
            wait_ready=wait_ready,restart_home=restart_home)
    directory = Path(directory).absolute()
    plan = directory / "race_character_plan.json"
    journal = directory / "race_character_chain.json"
    roster_frame = directory / "race_character_roster.png"
    selection = None

    def observe_start():
        frame = directory / f"race_character_start_{uuid4().hex}.png"
        return frame, _selection(nav, frame)

    if plan.is_file():
        saved = json.loads(plan.read_text(encoding="utf-8"))
        if saved.get("context", "legend") != context:
            raise RaceCharacterNavigationError("选马日志属于另一任务，禁止复用")
        taps = _taps(saved["selection"], saved["menu_distance_y"])
    else:
        if guard() is False:
            raise RaceCharacterNavigationError("选马链起点被 guard 拒绝")
        wait_ready()
        directory.mkdir(parents=True, exist_ok=True)
        start_frame, selection = observe_start()
        if selection is None:
            raise RaceCharacterNavigationError(f"未核实选马页、当前排序名及方向：{start_frame}")
        taps = _taps(selection, menu_distance_y)
        saved = {"start_frame": str(start_frame), "selection": selection,
                 "menu_distance_y": menu_distance_y if selection["sort"] not in DISTANCE_SORT else None}
        if context != "legend":
            saved["context"] = context
        with plan.open("x", encoding="utf-8") as output:
            json.dump(saved, output, ensure_ascii=False)

    def start_check():
        nonlocal selection
        if selection is None:
            _, selection = observe_start()
        observed, selection = selection, None
        return observed == saved["selection"]

    result = run_click_chain(
        nav, task_id="race_character" if context == "legend" else "story_race_character", start_check=start_check,
        segments=[("select_character", taps, "race_roster")],
        checkpoint=lambda _: (roster_check(nav, roster_frame) if roster_check is not None
                               else _is_roster(nav, roster_frame)), recover=lambda *_: None,
        restart_home=restart_home, journal=journal, guard=guard, wait_ready=wait_ready,
    )
    return {**result, "page": "race_roster" if result["status"] == "completed" else None,
            "start_frame": saved["start_frame"],
            "checkpoint_frame": str(roster_frame) if roster_frame.is_file() else None}
