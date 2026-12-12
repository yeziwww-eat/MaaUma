"""马娘故事固定链：第一话→无语音→跳过→续播；仅检查段落出口。"""
import json
import time
from pathlib import Path
try:
    from .task_click_chain import _write_journal
    from .story_submit import StorySubmitError
except ImportError:
    from task_click_chain import _write_journal
    from story_submit import StorySubmitError

# 720×1280；选第一话前须已核该角色列表底部。
CHAINS = {
    "enter_first": (((295, 910, 2),), ("confirm",)),
    "open": (((476, 693, .5), (518, 834, 2.5)), ("playing",)),
    "skip": (((646, 1224, 1.5), (651, 823, 2)), ("reward", "next", "catalog", "home")),
    "close_reward": (((360, 834, 2),), ("next", "catalog", "home")),
    "next": (((518, 816, 2.5),), ("confirm", "playing")),
}
NEXT = {"confirm": "open", "playing": "skip", "reward": "close_reward", "next": "next"}


def run_character_chain(nav, *, character, run_id, journal, observe, guard,
                        restart_home, wait_ready, max_segments=80):
    """observe返回同一新帧的page/frame/character；调用方持唯一设备租约。
    不读取话名、话号或NEW。不复用旧逐话队列。完成仅表示本轮已解锁内容结束。
    """
    if not isinstance(character, str) or not character.strip() or not run_id:
        raise StorySubmitError("缺少马娘姓名或本轮标识")
    if type(max_segments) is not int or not 1 <= max_segments <= 200:
        raise StorySubmitError("剧情点击段预算非法")
    path = Path(journal)
    path.parent.mkdir(parents=True, exist_ok=True)
    identity = dict(schema="character_chain/1", character=character, run_id=run_id)
    try:
        state = json.loads(path.read_text(encoding="utf8"))
    except FileNotFoundError:
        state = dict(identity=identity, status="new", history=[], skipped=0)
    if state.get("identity") != identity:
        raise StorySubmitError("原马娘或本轮身份不符")
    if state["status"] in ("completed", "error"):
        return state
    if state.get("suspension") is not None:
        raise StorySubmitError("原剧情横屏待核，保留原意图；缺少演唱会接续证据")

    def save():
        _write_journal(path, state)

    def ready():
        if guard() is False:
            raise StorySubmitError("剧情设备门禁拒绝")
        wait_ready()

    def read():
        ready()
        result = observe()
        if type(result) is not dict or not result.get("frame"):
            raise StorySubmitError("缺少剧情检查点新帧")
        if result.get("page")=="landscape_check":
            state["suspension"]=dict(reason="landscape_requires_concert_evidence",observation=result)
            save()
            raise StorySubmitError("横屏不证明演唱会；保留原剧情意图，不执行竖屏跳过或重启")
        if result["page"] in ("catalog", "catalog_bottom"):
            if result.get("character") != character:
                raise StorySubmitError("返回其他马娘目录，不标记读完")
        return result

    def fail(reason):
        state.update(status="error", error=reason)
        save()
        ready()
        restart_home()
        raise StorySubmitError(reason)

    checkpoint = None  # 仅复用本进程刚核实的段末帧；重启不信任旧帧。
    checkpoint_at = 0.0
    if state["status"] == "new":
        initial = read()
        if initial["page"] != "catalog_bottom":
            raise StorySubmitError("第一话入口尚未在该马娘目录底部")
        checkpoint, checkpoint_at = initial, time.monotonic()
        state.update(status="ready", page="catalog_bottom", before=initial)
        save()
    for _ in range(max_segments):
        if state["status"] == "ready":
            current = checkpoint if checkpoint is not None and time.monotonic() - checkpoint_at < 30 else read()
            checkpoint = None
            page = current["page"]
            if page in ("catalog", "catalog_bottom", "home") and state["skipped"] > 0:
                # 只有最后一段确实通向目录/主页才可结束，不能从外部导航完成。
                if state["page"] not in ("catalog", "catalog_bottom", "home"):
                    return fail("原故事流程尚未核实结束")
                state.update(status="completed", completion=current,
                             read_all_unlocked=True, completed_for_run=run_id)
                save()
                return state
            if page != state["page"]:
                return fail("剧情段起点与原检查点不一致")
            action = "enter_first" if page == "catalog_bottom" else NEXT.get(page)
            if action is None:
                return fail("未知剧情分支，不能按普通竖屏跳过")
            taps, expected = CHAINS[action]
            state.update(status="intent", pending=dict(action=action, expected=list(expected),
                                                       before=current, failures=0))
            save()
            # 整段不作中间OCR。输入发生前已经记录意图，传输异常不重发。
            for x, y, delay in taps:
                ready()
                if nav.tap(x, y, wait=delay) is False:
                    raise StorySubmitError("剧情点击结果未知，保留原意图")
        if state["status"] != "intent":
            raise StorySubmitError("未知剧情日志阶段")
        pending = state["pending"]
        while pending["failures"] < 3:
            result = read()
            # catalog_bottom是catalog的一种表现，只用于第一话入口定位。
            page = "catalog" if result["page"] == "catalog_bottom" else result["page"]
            if page in pending["expected"]:
                state["history"].append(dict(pending, after=result))
                if pending["action"] == "skip":
                    state["skipped"] += 1
                checkpoint, checkpoint_at = result, time.monotonic()
                state.update(status="ready", page=result["page"])
                del state["pending"]
                save()
                break
            pending["failures"] += 1
            save()
            if pending["failures"] == 3:
                return fail("剧情同一检查点三次未达；保留输入历史并跳过本马娘")
            time.sleep(1)  # 短转场后重取新帧；不重发任何点击。
        else:
            return fail("剧情检查点预算耗尽")
    raise StorySubmitError("本轮剧情段预算耗尽，保留原日志")
