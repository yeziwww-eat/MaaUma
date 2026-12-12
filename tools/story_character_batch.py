"""按马娘姓名串行处理可见角色；不读取话名，不把有限批次当全目录完成。"""
import json
from pathlib import Path
from task_click_chain import _write_journal
from story_submit import StorySubmitError

def run_visible_character_batch(*, directory, run_id, excluded, completed, enter, play, back,
                                max_characters=1, max_entries=6, prepare_order=None, verify_order=None,
                                previous_batch=None):
    if type(max_characters) is not int or not 1<=max_characters<=20:
        raise StorySubmitError("马娘批次预算非法")
    if type(max_entries) is not int or not 1<=max_entries<=60:
        raise StorySubmitError("角色入口预算非法")
    if not isinstance(run_id,str) or not run_id.strip():
        raise StorySubmitError("缺少马娘批次标识")
    if (not isinstance(excluded,(list,tuple,set,frozenset))
            or any(not isinstance(n,str) or not n.strip() for n in excluded)
            or not isinstance(completed,dict)
            or any(not isinstance(n,str) or not n.strip() or not isinstance(p,str) or not p.strip()
                   for n,p in completed.items())):
        raise StorySubmitError("马娘跳过/完成名单非法")
    if not all(callable(f) for f in (enter,play,back)):
        raise StorySubmitError("缺少马娘执行适配器")
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    path=directory/("batch.json" if previous_batch is None else "continuation.json")
    identity=dict(schema="character_batch/2",order="new",run_id=run_id,excluded=sorted(excluded),seed_completed=sorted(completed),
                  max_characters=max_characters,max_entries=max_entries)
    first_ordinal = None
    if previous_batch is not None:
        first_ordinal = previous_batch["ordinal"]
        if (previous_batch["identity"] != identity or previous_batch["reason"] != "budget_reached"
                or previous_batch["row"] not in (2, 3)):
            raise StorySubmitError("原批次没有已锚定的下一完整角色行，须核实当前列表")
    try:
        state=json.loads(path.read_text(encoding="utf8"))
    except FileNotFoundError:
        if previous_batch is None:
            state=dict(identity=identity,phase="ordering",row=1,ordinal=0,completed=dict(completed),
                       new_completed=0,history=[],traversal_complete=False)
        else:
            if (directory/f"character-{first_ordinal:03}").exists():
                raise StorySubmitError("原续角日志缺失，禁止重建或重放")
            state={key: previous_batch[key] for key in ("identity","row","ordinal","new_completed",
                   "traversal_complete","order_proof")}
            state.update(phase="selecting", continued_from=first_ordinal,
                         history=list(previous_batch["history"]), completed=dict(previous_batch["completed"]))
    if state["identity"]!=identity:raise StorySubmitError("原马娘批次身份/排序协议不符，保留旧未决记录")
    if first_ordinal is not None and (
            state.get("continued_from") != first_ordinal
            or state.get("ordinal") not in (first_ordinal, first_ordinal+1)
            or state.get("row") != state["ordinal"]+1
            or len(state.get("history", [])) != state["ordinal"]
            or state["history"][:first_ordinal] != previous_batch["history"]
            or state.get("order_proof") != previous_batch["order_proof"]
            or any(state.get("completed", {}).get(name) != proof
                   for name, proof in previous_batch["completed"].items())
            or state["phase"] == "ordering"
            or (state["ordinal"] > first_ordinal and state["phase"] not in ("selecting","stopped"))):
        raise StorySubmitError("原续角日志与已核实批次不符")
    def save():_write_journal(path,state)
    if state.get("phase") not in ("ordering","selecting","entering","playing","returning","verifying_order","stopped"):
        raise StorySubmitError("未知马娘批次阶段")
    if state["phase"]=="stopped":return state
    if not callable(prepare_order) or not callable(verify_order):
        raise StorySubmitError("NEW排序及返回列表顺序核验尚未接入，不启动角色批次")
    def check_order(proof, initial=False):
        if (type(proof) is not dict or proof.get("run_id")!=run_id
                or proof.get("sort")!="new" or proof.get("confirmed") is not True
                or not isinstance(proof.get("frame"),str) or not proof["frame"].strip()
                or proof.get("at_top") is not True
                or (initial and (not isinstance(proof.get("frame_sha256"),str)
                                 or len(proof["frame_sha256"])!=64
                                 or type(proof.get("portraits")) is not list or len(proof["portraits"])!=3))
                or (not initial and (proof.get("stable") is not True
                    or type(proof.get("row")) is not int or proof["row"]!=state["row"]
                    or proof.get("original_frame")!=state["order_proof"]["frame"]
                    or proof.get("original_frame_sha256")!=state["order_proof"]["frame_sha256"]
                    or proof.get("portraits")!=state["order_proof"]["portraits"]))):
            raise StorySubmitError("NEW排序/列表顺序证据不符，保留原进度")
    if state["phase"]!="ordering":
        check_order(state.get("order_proof"),initial=True)
    if state["phase"]=="ordering":
        # 适配器须持久化排序点击意图；响应丢失后只核后继，不能重排列表。
        save()
        proof=prepare_order(run_id,directory/"order")
        check_order(proof,initial=True)
        state.update(phase="selecting",order_proof=proof);save()
    def admit(operation, journal):
        if first_ordinal is None:
            return
        exists = (operation / journal).is_file()
        if state.get("admitted") == journal:
            if not exists:
                raise StorySubmitError("原续角操作日志缺失，禁止重建或重放")
        else:
            if exists:
                raise StorySubmitError("续角操作日志没有对应原意图，保留现场")
            state["admitted"] = journal
            save()

    while state["phase"]!="stopped":
        if state["phase"]=="selecting":
            if first_ordinal is not None:
                budget_reached = state["ordinal"] > first_ordinal
            else:
                budget_reached = state["new_completed"]>=max_characters or state["ordinal"]>=max_entries
            if budget_reached or state["row"]>3:
                state.update(phase="stopped",status="partial",reason="budget_reached" if state["row"]<=3 else "visible_rows_exhausted")
                save();break
            state["phase"]="entering";save()
        operation=directory/f"character-{state['ordinal']:03}"
        if state["phase"]=="entering":
            admit(operation, "entry.json")
            seen=enter(state["row"],operation,set(excluded)|set(state["completed"]))
            if not isinstance(seen,dict) or not seen.get("character"):
                raise StorySubmitError("角色入口未返回姓名")
            name=seen["character"];skip=name in excluded or name in state["completed"]
            if skip and seen["page"]!="character_skipped":
                raise StorySubmitError("应跳过马娘的入口状态不符")
            if not skip and seen["page"]!="catalog_bottom":
                raise StorySubmitError("第一话入口未核实")
            state.update(character=name,skip=skip,phase="returning" if skip else "playing")
            save()
        if state["phase"]=="playing":
            admit(operation, "story.json")
            result=play(state["character"],operation)
            if (result.get("status")!="completed" or result.get("read_all_unlocked") is not True
                    or result.get("identity",{}).get("character")!=state["character"]
                    or result.get("identity",{}).get("run_id")!=run_id):
                raise StorySubmitError("原马娘未读完，保留本任务，不能前进")
            state["completed"][state["character"]]=str(operation/"story.json")
            state["new_completed"]+=1;state["phase"]="returning";save()
        if state["phase"]=="returning":
            # back必须使用持久化点击链；重启时只核后继，禁止重复返回。
            admit(operation, "back.json")
            back(state["character"],operation)
            state["phase"]="verifying_order";save()
        if state["phase"]=="verifying_order":
            # NEW是排序，不是读完即移除的筛选。动态重排未经核实不得机械推进。
            proof=verify_order(run_id,state["row"],state["order_proof"])
            check_order(proof)
            state["history"].append(dict(character=state["character"],skipped=state["skip"],row=state["row"],order_after=proof))
            state["row"]+=1
            state["ordinal"]+=1;state["phase"]="selecting";save()
    return state
