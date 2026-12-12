"""马娘固定链的设备适配：每角色一次姓名定位，不读取逐话标题。"""
import json
import time
from pathlib import Path
from uuid import uuid4
from story_character_batch import run_visible_character_batch
from story_character_entry import enter_character, verify_character_list_order
from story_character_start import prepare_character_story_start
from story_character_chain import run_character_chain
from story_character_screen import read_character_checkpoint
from story_catalog_ocr import line_text
from story_settings import merge_story_settings
from story_submit import StorySubmitError
from task_click_chain import run_click_chain
from task_input_gate import wait_ready, request_checkpoint_recovery
from daily_device_source import read_device_source
from daily_race_plan import NeedsReview

def run_character_stories_live(nav, directory, *, run_id, read_settings, guard,
                               excluded=(), completed=None, max_characters=1, max_entries=6,
                               prepare_order=None, verify_order=None, previous_batch=None):
    """调用方持父Engine；支持故事分类或NEW顶部列表，已完成批次复调零输入。
    默认先接已取证分类入口，再接NEW排序段和返回顺序只读核验；其他初态拒绝。
    prepare_order(run_id, directory)必须持久化原点击意图并只核实后继；
    verify_order(run_id, row, original_proof)只读核实列表未重排，不能点击排序。
    本入口只处理当前可见三行，返回partial，不将预算结束报告为全部故事完成。
    """
    completed = {} if completed is None else completed
    if not isinstance(completed, dict):
        raise StorySubmitError("本轮完成凭证必须为姓名到日志的映射")
    # 只允许同轮完整凭证；新run_id不得继承旧轮完成记录。
    for name, filename in completed.items():
        proof=json.loads(Path(filename).read_text(encoding="utf8"))
        if (proof.get("identity") != dict(schema="character_chain/1",character=name,run_id=run_id)
                or proof.get("status")!="completed" or proof.get("read_all_unlocked") is not True
                or proof.get("completed_for_run")!=run_id):
            raise StorySubmitError("本轮马娘完成凭证不符")
    directory=Path(directory)
    def ready():
        settings=read_settings()
        try:
            fields=merge_story_settings({},{"story":settings.get("story",{})})["story"]
        except (ValueError,AttributeError) as exc:
            raise StorySubmitError("马娘故事设置无效") from exc
        if fields["enabled"] is not True or fields["character"] is not True:
            raise StorySubmitError("马娘故事未启用，停止新输入")
        if guard() is False:
            raise StorySubmitError("马娘故事设备门禁拒绝")
        wait_ready()
    def shot(tag):
        ready();directory.mkdir(parents=True,exist_ok=True)
        p=directory/(tag+"-"+uuid4().hex+".png")
        if nav.shot(str(p)) is not True:raise StorySubmitError("马娘故事截图失败")
        return p
    def observe():
        p=shot("checkpoint")
        seen=read_character_checkpoint(p,ocr_saved_frame=nav.ocr_saved_frame)
        if seen["page"]=="landscape_check":
            from hashlib import sha256
            digest=sha256(p.read_bytes()).hexdigest()
            try:
                source=read_device_source()
            except NeedsReview:
                seen.update(game_foreground_verified=False,source_status="unverified")
            else:
                seen.update(game_foreground_verified=True,source_status="verified",source=source)
            if sha256(p.read_bytes()).hexdigest()!=digest:
                raise StorySubmitError("横屏原帧在前台核验期间变化")
            seen.update(frame_sha256=digest,concert_verified=False,can_skip=False)
        if seen["page"] in ("confirm","next"):
            blocks=nav.ocr_saved_frame(str(p),(0,0,720,1280),scale=1)
            if not blocks or nav.spend_guard(blocks)[0]!="ok" or nav.gem_screen(blocks):
                raise StorySubmitError("故事播放确认未通过消费闸")
        return seen
    def list_checkpoint(_=None):
        p=shot("list")
        head=(10,5,220,55);back=(40,1055,90,55)
        try:
            return (line_text(nav.ocr_saved_frame(str(p),head,scale=4),head)=="賽馬娘故事"
                    and line_text(nav.ocr_saved_frame(str(p),back,scale=4),back)=="返回")
        except ValueError:return False
    def enter(row,operation,skipped):
        anchor = {} if previous_batch is None else {
            "run_id": run_id, "original_order": previous_batch["order_proof"]}
        return enter_character(nav,operation,row=row,guard=ready,wait_ready=wait_ready,
            restart_home=request_checkpoint_recovery,journal=operation/"entry.json",excluded=skipped,
            **anchor)
    def play(name,operation):
        return run_character_chain(nav,character=name,run_id=run_id,journal=operation/"story.json",
            observe=observe,guard=ready,wait_ready=wait_ready,restart_home=request_checkpoint_recovery)
    def back(name,operation):
        def start():
            seen=observe()
            return seen["page"] in ("catalog","catalog_bottom") and seen.get("character")==name
        result=run_click_chain(nav,task_id="character-back-"+operation.name,start_check=start,
            segments=[("back-to-list",[(80,1080,2)],"list")],checkpoint=list_checkpoint,
            recover=lambda *_:time.sleep(1),restart_home=request_checkpoint_recovery,
            journal=operation/"back.json",guard=ready,wait_ready=wait_ready)
        if result["status"]!="completed":raise StorySubmitError("返回马娘列表未完成")
    if prepare_order is None:
        def prepare_order(request_id, operation):
            return prepare_character_story_start(nav,operation,run_id=request_id,guard=ready,
                wait_ready=wait_ready,restart_home=request_checkpoint_recovery)
    if verify_order is None:
        def verify_order(request_id, row, proof):
            return verify_character_list_order(nav,directory/"order-return",run_id=request_id,row=row,
                original_proof=proof,guard=ready,wait_ready=wait_ready)
    ready()
    return run_visible_character_batch(directory=directory,run_id=run_id,excluded=excluded,
        completed=completed,enter=enter,play=play,back=back,max_characters=max_characters,max_entries=max_entries,
        prepare_order=prepare_order,verify_order=verify_order,previous_batch=previous_batch)

def run_character_request(nav,directory,request,*,read_settings,guard,previous_batch=None):
    if (type(request) is not dict or set(request)!={"run_id","excluded","completed","max_characters","max_entries"}
            or not isinstance(request["run_id"],str) or not request["run_id"].strip()):
        raise StorySubmitError("马娘固定链请求字段不完整")
    return run_character_stories_live(nav,directory,read_settings=read_settings,guard=guard,
        previous_batch=previous_batch,**request)
