"""固定角色卡入口及第一话定位；不读取话数、标题或NEW。"""
import hashlib
import json
import time
from pathlib import Path
from uuid import uuid4
from PIL import Image
from story_catalog_ocr import line_text
from story_character_screen import read_character_checkpoint, read_character_sort_checkpoint, character_order_portraits
from story_submit import StorySubmitError
from task_click_chain import _write_journal, run_click_chain

def enter_character(nav, directory, *, row, guard, wait_ready, restart_home, journal, excluded=(),
                    run_id=None, original_order=None):
    """列表可见完整行1..3；选定后读左上姓名，滑到底部固定第一话入口。"""
    if type(row) is not int or row not in (1,2,3):
        raise StorySubmitError("只允许前三个完整角色卡固定入口")
    directory, journal = Path(directory), Path(journal)
    directory.mkdir(parents=True,exist_ok=True)
    if (not isinstance(excluded,(list,tuple,set,frozenset))
            or any(not isinstance(name,str) or not name.strip() for name in excluded)):
        raise StorySubmitError("跳过名单姓名非法")
    excluded = tuple(sorted(set(excluded)))
    identity=dict(schema="character_entry/1", row=row)
    if excluded:identity["excluded"] = list(excluded)
    if original_order is not None:
        _validate_character_order_proof(original_order, run_id)
        identity.update(run_id=run_id, original_order_sha256=original_order["frame_sha256"])
    try:
        state=json.loads(journal.read_text(encoding="utf8"))
    except FileNotFoundError:
        state=dict(identity=identity,status="new",history=[])
    if state["identity"]!=identity:raise StorySubmitError("角色入口日志不匹配")
    if state["status"]=="error":raise StorySubmitError("角色入口已失败")
    if original_order is not None and state["status"] != "new":
        validate_character_entry_source(state, run_id=run_id, row=row,
                                        original_order=original_order, excluded=excluded)
    if state["status"] in ("completed", "skipped"):return state["result"]  # 仅返回身份；开播链另取新帧。
    def save():_write_journal(journal,state)
    def ready():
        if guard() is False:raise StorySubmitError("角色入口门禁拒绝")
        wait_ready()
    def shot():
        ready();p=directory/("entry-"+uuid4().hex+".png")
        if nav.shot(str(p)) is not True:raise StorySubmitError("角色入口截图失败")
        return str(p)
    def fail(reason):
        if original_order is not None:
            raise StorySubmitError(reason)
        state.update(status="error",error=reason);save()
        ready();restart_home();raise StorySubmitError(reason)
    resuming_scroll = state["status"] == "scroll_intent" and original_order is not None
    if state["status"]=="new":
        if original_order is not None:
            save()
        p=shot()
        if original_order is not None:
            source_sha256 = hashlib.sha256(Path(p).read_bytes()).hexdigest()
            checkpoint = read_character_sort_checkpoint(p, ocr_saved_frame=nav.ocr_saved_frame, expected="list")
            if (checkpoint["page"] != "sort_list_top"
                    or character_order_portraits(p) != original_order["portraits"]):
                raise StorySubmitError("续角须有当前 NEW 顶部列表及一致的首列肖像")
        else:
            head=(10,5,220,55);back=(40,1055,90,55)
            if (line_text(nav.ocr_saved_frame(p,head,scale=4),head)!="賽馬娘故事"
                    or line_text(nav.ocr_saved_frame(p,back,scale=4),back)!="返回"):
                raise StorySubmitError("角色列表起点不符")
        # 当前完整卡片白底；不给遮罩/锁定卡发点击。
        with Image.open(p) as im:
            y=510+(row-1)*145
            if im.size!=(720,1280) or any(im.convert("RGB").getpixel((x,y))!=(255,255,255) for x in (405,500,570)):
                raise StorySubmitError("角色卡未核实白底")
        if original_order is not None:
            if hashlib.sha256(Path(p).read_bytes()).hexdigest() != source_sha256:
                raise StorySubmitError("续角当前列表帧已变化")
            state["source_sha256"] = source_sha256
        state.update(status="select_intent",source=p);save()
        ready()
        if nav.tap(350,y,wait=1) is False:
            raise StorySubmitError("角色入口输入结果未知，保留原意图")
    # 含意图的恢复只看后继，不重发入口/滑动。
    for _ in range(12):
        seen=None
        for attempt in range(3):
            p=shot()
            observation=read_character_checkpoint(p,ocr_saved_frame=nav.ocr_saved_frame)
            if observation["page"] in ("catalog","catalog_bottom"):
                seen=observation;break
        if seen is None:return fail("角色目录检查点三次未达")
        if state.get("character") and state["character"]!=seen["character"]:
            return fail("角色姓名发生变化")
        state["character"]=seen["character"]
        if state["status"] in ("select_intent","scroll_intent"):
            state["history"].append(dict(action=state["status"],after=seen))
        if seen["character"] in excluded:
            result=dict(seen,page="character_skipped",reason="excluded")
            state.update(status="skipped",result=result);save();return result
        if seen["page"]=="catalog_bottom":
            state.update(status="completed",result=seen);save();return seen
        if resuming_scroll:
            raise StorySubmitError("原角色滑动尚未核实到第一话入口，保留原意图")
        state.update(status="scroll_intent",before=seen);save()
        ready()
        # 一段滑动到列表下方；不逐话OCR。
        if nav.swipe(550,940,550,480,500) is False:
            raise StorySubmitError("角色滑动结果未知，保留原意图")
    return fail("第一话入口定位预算耗尽")


def confirm_new_sort_menu(nav, directory, *, run_id, guard, wait_ready, restart_home):
    """已选NEW菜单→固定OK→NEW列表顶部；不选角色、不播放、不证明播放后顺序稳定。

    仅本段适配：调用方须先进入菜单，当前仍不自动接入生产prepare_order。
    live400菜单实图的OK中心(518,1182)已取证；段内不逐按钮OCR。
    """
    import hashlib
    if not isinstance(run_id,str) or not run_id.strip():
        raise StorySubmitError("缺少排序请求身份")
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    identity=dict(schema="character_sort_confirm/1",run_id=run_id,sort="new")
    proof_path=directory/"sort-confirm-proof.json"
    try:
        saved=json.loads(proof_path.read_text(encoding="utf8"))
    except FileNotFoundError:
        saved=None
    if saved is not None:
        if (saved.get("identity")!=identity or saved.get("run_id")!=run_id
                or saved.get("confirmed") is not True or saved.get("at_top") is not True
                or saved.get("sort")!="new" or not saved.get("frame")):
            raise StorySubmitError("排序确认凭证不属于原请求")
        return saved
    observed={}
    def check(expected):
        if guard() is False:raise StorySubmitError("排序确认门禁拒绝")
        wait_ready()
        frame=directory/("sort-"+expected+"-"+uuid4().hex+".png")
        if nav.shot(str(frame)) is not True:raise StorySubmitError("排序检查点截图失败")
        result=read_character_sort_checkpoint(frame,ocr_saved_frame=nav.ocr_saved_frame,expected=expected)
        result["frame_sha256"]=hashlib.sha256(frame.read_bytes()).hexdigest()
        observed[expected]=result
        _write_journal(directory/("sort-"+expected+"-observation.json"),dict(identity=identity,**result))
        return result["page"]==("sort_menu_new" if expected=="menu" else "sort_list_top")
    result=run_click_chain(nav,task_id="story-sort-confirm-"+run_id,start_check=lambda:check("menu"),
        segments=[("confirm-new",[(518,1182,1)],"list")],checkpoint=lambda _:check("list"),
        # 尚无纠正导航的实证；两次纠偏机会仅等待，不重发OK。
        recover=lambda *_:time.sleep(1),restart_home=restart_home,journal=directory/"sort-confirm-chain.json",
        guard=guard,wait_ready=wait_ready)
    if result["status"]!="completed":raise StorySubmitError("排序确认检查点未达")
    if "list" not in observed and not check("list"):
        raise StorySubmitError("原排序已确认但后继凭证缺失，保留原意图")
    proof=dict(identity=identity,run_id=run_id,sort="new",confirmed=True,at_top=True,
               frame=observed["list"]["frame"],frame_sha256=observed["list"]["frame_sha256"])
    _write_journal(proof_path,proof)
    return proof


def prepare_new_character_order(nav, directory, *, run_id, guard, wait_ready, restart_home):
    """顶部NEW列表→显示设定→选NEW→OK→顶部NEW列表，不进入任何角色。

    当前只接已取证的NEW列表起点；其他排序/非顶部停止，不猜滚动或排序状态。
    新请求生成独立原帧和链日志，段内不逐按钮检查。
    """
    import hashlib
    if not isinstance(run_id,str) or not run_id.strip():
        raise StorySubmitError("缺少排序请求身份")
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    identity=dict(schema="character_order_prepare/1",run_id=run_id,sort="new")
    path=directory/"order-proof.json"
    try:
        proof=json.loads(path.read_text(encoding="utf8"))
    except FileNotFoundError:
        proof=None
    if proof is not None:
        _validate_character_order_proof(proof,run_id)
        return proof
    inputs_path=directory/"order-inputs.json"
    try:
        inputs=json.loads(inputs_path.read_text(encoding="utf8"))
    except FileNotFoundError:
        inputs=dict(identity=identity,events=[])
    if inputs.get("identity")!=identity or type(inputs.get("events")) is not list:
        raise StorySubmitError("原排序输入身份不符")
    class InputAdapter:
        def tap(self,x,y,wait):
            event=dict(point=[x,y],status="intent")
            inputs["events"].append(event);_write_journal(inputs_path,inputs)
            result=nav.tap(x,y,wait=wait)
            if result is not False:
                event["status"]="sent";_write_journal(inputs_path,inputs)
            return result
    seen={}
    def check(checkpoint_id=None):
        if checkpoint_id is not None:
            events=inputs["events"]
            if (len(events)!=3 or [e.get("point") for e in events]!=[[440,988],[359,222],[518,1182]]
                    or any(e.get("status")!="sent" for e in events[:2])
                    or events[-1].get("status") not in ("intent","sent")):
                raise StorySubmitError("原排序段未派发到确认，保留未决，不重放")
        if guard() is False:raise StorySubmitError("角色排序门禁拒绝")
        wait_ready()
        frame=directory/("order-list-"+uuid4().hex+".png")
        if nav.shot(str(frame)) is not True:raise StorySubmitError("角色排序截图失败")
        result=read_character_sort_checkpoint(frame,ocr_saved_frame=nav.ocr_saved_frame,expected="list")
        result["frame_sha256"]=hashlib.sha256(frame.read_bytes()).hexdigest()
        seen.update(result)
        _write_journal(frame.with_suffix(".json"),dict(identity=identity,**result))
        return result["page"]=="sort_list_top"
    result=run_click_chain(InputAdapter(),task_id="story-new-order-"+run_id,start_check=check,
        segments=[("open-select-confirm-new",[(440,988,1),(359,222,1),(518,1182,1)],"list")],
        checkpoint=check,recover=lambda *_:time.sleep(1),restart_home=restart_home,
        journal=directory/"order-chain.json",guard=guard,wait_ready=wait_ready)
    if result["status"]!="completed":raise StorySubmitError("角色NEW排序段未完成")
    if not seen and not check("list"):raise StorySubmitError("角色NEW排序后继凭证缺失")
    proof=dict(identity=identity,run_id=run_id,sort="new",confirmed=True,at_top=True,
               frame=seen["frame"],frame_sha256=seen["frame_sha256"],
               portraits=character_order_portraits(seen["frame"]))
    _write_journal(path,proof)
    return proof


def _validate_character_order_proof(proof,run_id):
    if (type(proof) is not dict
            or proof.get("identity")!=dict(schema="character_order_prepare/1",run_id=run_id,sort="new")
            or proof.get("run_id")!=run_id or proof.get("confirmed") is not True
            or proof.get("at_top") is not True or proof.get("sort")!="new"
            or type(proof.get("portraits")) is not list or len(proof["portraits"])!=3):
        raise StorySubmitError("原角色排序凭证不符")
    try:
        frame=Path(proof["frame"])
        if (hashlib.sha256(frame.read_bytes()).hexdigest()!=proof["frame_sha256"]
                or character_order_portraits(frame)!=proof["portraits"]):
            raise StorySubmitError("原角色排序帧或肖像摘要变化")
    except (KeyError,TypeError,OSError,ValueError) as exc:
        raise StorySubmitError("原角色排序证据无法读取") from exc


def validate_character_entry_source(state, *, run_id, row, original_order, excluded):
    """复核原续角点卡帧及其行绑定，用于恢复及正式结果确认。"""
    identity = dict(schema="character_entry/1", row=row, run_id=run_id,
                    original_order_sha256=original_order["frame_sha256"])
    if excluded:
        identity["excluded"] = sorted(excluded)
    if state.get("identity") != identity:
        raise StorySubmitError("续角点卡行或同任务账本绑定不符")
    try:
        frame = Path(state["source"])
        if (hashlib.sha256(frame.read_bytes()).hexdigest() != state["source_sha256"]
                or character_order_portraits(frame) != original_order["portraits"]):
            raise StorySubmitError("原续角点卡帧或首列肖像变化")
    except (KeyError, TypeError, OSError, ValueError) as exc:
        raise StorySubmitError("原续角点卡帧无法读取") from exc


def verify_character_list_order(nav, directory, *, run_id, row, original_proof, guard, wait_ready):
    """只读：NEW顶部与前三肖像位置不变才报告stable；摘要变化只拒绝，不猜换人。"""
    import hashlib
    if type(row) is not int or row not in (1,2,3):
        raise StorySubmitError("角色顺序行号非法")
    _validate_character_order_proof(original_proof,run_id)
    if guard() is False:raise StorySubmitError("角色顺序核验门禁拒绝")
    wait_ready()
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    frame=directory/("order-return-"+uuid4().hex+".png")
    if nav.shot(str(frame)) is not True:raise StorySubmitError("角色顺序核验截图失败")
    seen=read_character_sort_checkpoint(frame,ocr_saved_frame=nav.ocr_saved_frame,expected="list")
    portraits=character_order_portraits(frame) if seen["page"]=="sort_list_top" else []
    proof=dict(run_id=run_id,sort=seen.get("sort"),confirmed=seen["page"]=="sort_list_top",
        at_top=seen.get("at_top") is True,stable=seen["page"]=="sort_list_top" and portraits==original_proof["portraits"],
        row=row,portraits=portraits,frame=str(frame),frame_sha256=hashlib.sha256(frame.read_bytes()).hexdigest(),
        original_frame=original_proof["frame"],original_frame_sha256=original_proof["frame_sha256"])
    _write_journal(directory/(frame.stem+".json"),proof)
    return proof
