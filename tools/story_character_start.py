"""角色正式入口的分类页到列表段；仅使用 live400 已记录的入口，不扫描角色目录。"""
import hashlib
import json
from pathlib import Path
from uuid import uuid4

try:
    from .story_catalog_ocr import CATEGORY_ROI, REGIONS, line_text
    from .story_character_screen import read_character_sort_checkpoint
    from .story_character_entry import prepare_new_character_order
    from .story_submit import StorySubmitError
    from .task_click_chain import _write_journal, run_click_chain
except ImportError:
    from story_catalog_ocr import CATEGORY_ROI, REGIONS, line_text
    from story_character_screen import read_character_sort_checkpoint
    from story_character_entry import prepare_new_character_order
    from story_submit import StorySubmitError
    from task_click_chain import _write_journal, run_click_chain


def read_character_start(frame, *, ocr_saved_frame):
    """只认分类页或 NEW 顶部列表，不读任何角色姓名、标题、NEW 徽标或话号。"""
    seen = read_character_sort_checkpoint(frame, ocr_saved_frame=ocr_saved_frame, expected="list")
    if seen["page"] == "sort_list_top":
        return seen
    try:
        labels = ((CATEGORY_ROI, "故事"), (REGIONS["category_main"], "主線故事"),
                  (REGIONS["category_character"], "賽馬娘故事"))
        if all(line_text(ocr_saved_frame(str(frame), roi, scale=4), roi) == label
               for roi, label in labels):
            # 与排序判屏共用尺寸约束；横屏不能凭底层分类文字发竖屏点击。
            from PIL import Image
            with Image.open(frame) as image:
                if image.size == (720, 1280):
                    return dict(page="story_categories", frame=str(frame))
    except ValueError:
        pass
    return dict(page="unknown", frame=str(frame))


def enter_character_list(nav, directory, *, run_id, guard, wait_ready, restart_home):
    """分类页→列表一次固定点击；已在 NEW 顶部时零输入，含意图的恢复只核后继。"""
    if type(run_id) is not str or not run_id.strip():
        raise StorySubmitError("缺少角色入口原请求")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "entry.json"
    identity = dict(schema="character_start/1", run_id=run_id)
    try:
        state = json.loads(path.read_text(encoding="utf8"))
    except FileNotFoundError:
        if (directory / "entry-chain.json").exists():
            raise StorySubmitError("角色入口主日志缺失，禁止接管孤立点击链")
        state = dict(identity=identity, status="new")
    if state.get("identity") != identity or state.get("status") not in ("new", "navigating", "ready"):
        raise StorySubmitError("角色分类入口身份或阶段不符")

    def save():
        _write_journal(path, state)

    def observe():
        if guard() is False:
            raise StorySubmitError("角色分类入口门禁拒绝")
        wait_ready()
        frame = directory / ("start-" + uuid4().hex + ".png")
        if nav.shot(str(frame)) is not True:
            raise StorySubmitError("角色分类入口截图失败")
        seen = read_character_start(frame, ocr_saved_frame=nav.ocr_saved_frame)
        seen["frame_sha256"] = hashlib.sha256(frame.read_bytes()).hexdigest()
        _write_journal(frame.with_suffix(".json"), dict(identity=identity, **seen))
        return seen

    if state["status"] == "ready":
        # 已核结果是原段的回执，不能把缓存当新现场；随后排序段仍独立核起点。
        proof = state.get("result", {})
        try:
            if (proof.get("page") != "sort_list_top"
                    or hashlib.sha256(Path(proof["frame"]).read_bytes()).hexdigest() != proof["frame_sha256"]):
                raise StorySubmitError("角色入口原帧变化")
        except (KeyError, TypeError, OSError) as exc:
            raise StorySubmitError("角色入口原帧缺失") from exc
        return proof
    # 新入口已持久化 navigating 后，原链丢失无法区分未点与响应未知；宁可停下，不重建。
    if state["status"] == "navigating" and not (directory / "entry-chain.json").is_file():
        raise StorySubmitError("角色入口原点击日志缺失，禁止重建或重放")
    seen = {}
    if state["status"] == "new":
        seen = observe()
        if seen["page"] == "sort_list_top":
            state.update(status="ready", result=seen)
            save()
            return seen
        if seen["page"] != "story_categories":
            raise StorySubmitError("当前不是已取证故事分类或 NEW 顶部列表")
        state.update(status="navigating", source=seen)
        save()

    def check(expected):
        nonlocal seen
        seen = observe()
        return seen["page"] == expected

    # live400/story-list-observation.json：分类起点、(508,920) sent、NEW列表后继。
    # 返回未知不再点击入口；没有已取证纠偏导航时仅等待下一检查点。
    result = run_click_chain(
        nav, task_id="story-character-entry-" + run_id,
        start_check=lambda: check("story_categories"),
        segments=[("category-to-character-list", [(508, 920, 2)], "list")],
        checkpoint=lambda _: check("sort_list_top"), recover=lambda *_: wait_ready(),
        restart_home=restart_home, journal=directory / "entry-chain.json",
        guard=guard, wait_ready=wait_ready)
    if result["status"] != "completed":
        raise StorySubmitError("角色分类到列表检查点失败，保留原入口意图")
    if not seen and not check("sort_list_top"):
        raise StorySubmitError("原角色入口已派发但后继凭证缺失")
    state.update(status="ready", result=seen)
    save()
    return seen


def prepare_character_story_start(nav, directory, *, run_id, guard, wait_ready, restart_home):
    """正式角色默认路径：分类入口→既有 NEW 排序段→批次第一行。"""
    directory = Path(directory)
    # 旧排序段已经开始时只交回它原有的恢复逻辑，不能导航离开原排序未决现场。
    if not any((directory / name).exists()
               for name in ("order-chain.json", "order-inputs.json", "order-proof.json")):
        enter_character_list(nav, directory / "entry", run_id=run_id, guard=guard,
                             wait_ready=wait_ready, restart_home=restart_home)
    return prepare_new_character_order(nav, directory, run_id=run_id, guard=guard,
                                       wait_ready=wait_ready, restart_home=restart_home)
