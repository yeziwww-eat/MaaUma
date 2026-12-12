"""按赛事栏的场地、距离设置游戏内筛选；不提交参赛。"""
import json
import unicodedata
import re
from pathlib import Path
from uuid import uuid4
import numpy as np
from PIL import Image
from task_click_chain import _write_journal
from daily_race_plan import NeedsReview

GROUND=("草地","沙地")
DISTANCE=("短距離","一哩","中距離","長距離")

def normalized(text):
    return "".join(unicodedata.normalize("NFKC",text).split()).replace("距离","距離").replace("长距","長距")

def read_race_requirements(blocks):
    """只读上方赛事说明，不读取当前角色的资质面板。"""
    lines=[normalized(b["text"]) for b in blocks
           if b.get("score",0)>=.9 and 90<=b["box"][1]<150]
    candidates=[]
    for text in lines:
        ground=[x for x in GROUND if x in text]
        distance=[x for x in DISTANCE if x in text]
        if len(ground)==len(distance)==1:
            candidates.append(dict(ground=ground[0],distance=distance[0],text=text))
    if len(candidates)!=1:raise NeedsReview("赛事栏场地和距离未唯一识别")
    return candidates[0]

def checkbox_state(frame,center):
    """已取证界面：灰勾未选中，绿勾选中；未知颜色/遮罩拒绝。"""
    with Image.open(frame) as image:
        if image.size!=(720,1280):raise NeedsReview("筛选截图尺寸不符")
        x,y=map(round,center)
        pixels=np.asarray(image.convert("RGB").crop((x-10,y-10,x+11,y+11)),dtype=int)
    return _checkbox_pixels(pixels)

def _checkbox_pixels(pixels):
    # live401原帧：灰勾是未选；一次点击后只有沙地变绿，不能把勾形本身当True。
    pixels=np.asarray(pixels,dtype=int)
    if pixels.shape!=(21,21,3) or pixels.min()<0 or pixels.max()>255:
        raise NeedsReview("复选框像素格式不符")
    neutral=np.ptp(pixels,axis=2)<=12
    gray=neutral&(pixels.min(axis=2)>=185)&(pixels.max(axis=2)<220)
    bright=neutral&(pixels.min(axis=2)>=228)
    gray_count,bright_count=int(gray.sum()),int(bright.sum())
    if (int(neutral.sum())>=430 and 140<=gray_count<=260
            and 160<=bright_count<=285 and gray_count+bright_count>=380):
        return False
    red,green,blue=pixels[:,:,0],pixels[:,:,1],pixels[:,:,2]
    green_core=((green>=170)&(green<=235)&(green-red>=35)
                &(red-blue>=45)&(blue<=120))
    # 绿笔画边缘抗锯齿仍须保持绿>红>蓝和已见亮度；不放宽灰色门槛。
    green_edge=(green>=190)&(green>red)&(red>blue)&(green-blue>12)
    if (140<=int(green_core.sum())<=260 and 160<=bright_count<=285
            and gray_count<=3 and int((bright|green_edge).sum())>=420):
        return True
    raise NeedsReview("复选框颜色/对比度未匹配已取证灰勾或绿勾")

# 筛选流程三个固定入口：打开显示设置、切到筛选标签、应用筛选。值来自已取证布局。
SETTINGS_INTENT_POINT=(530,990)
FILTER_INTENT_POINT=(530,135)
APPLY_INTENT_POINT=(518,1180)
FILTER_CELLS={"草地":(71,276),"沙地":(295,276),"短距離":(71,416),"一哩":(295,416),"中距離":(521,416),"長距離":(71,492)}

def read_filter_options(frame,blocks,*,ocr_saved_frame=None):
    good=[b for b in blocks if b.get("score",0)>=.9]
    if not any(normalized(b["text"])=="顯示設定" for b in good):
        raise NeedsReview("未到显示设置页")
    options={}
    if ocr_saved_frame is not None:
        good=[b for b in good if not 240<=b["box"][1]<530]
        for cx,cy in FILTER_CELLS.values():
            good.extend(b for b in ocr_saved_frame(str(frame),(cx+25,cy-24,110,48),scale=4,only_rec=True) if b.get("score",0)>=.9)
    # 用户截图：只读取前两组，脚质和收藏不参与此次修改。
    for label in GROUND+DISTANCE:
        found=[b for b in good if normalized(b["text"])==label
               and 240<=b["box"][1]<530]
        if len(found)!=1:raise NeedsReview("筛选选项未唯一识别："+label)
        x,y,w,h=found[0]["box"]
        center=FILTER_CELLS[label]
        if abs(x-(center[0]+25))>22 or abs(y+h/2-center[1])>14:
            raise NeedsReview("筛选标签与复选框位置不符")
        options[label]={"point":list(center),"checked":checkbox_state(frame,center)}
    return options

def verify_first_candidate(frame,blocks):
    """已取证首卡下方评价数字证明有候选；详情姓名可能属于旧选择，不能代替列表证据。"""
    with Image.open(frame) as image:
        if image.size != (720,1280):
            return False
    good=[b for b in blocks if b.get("score",0)>=.9]
    if any(any(word in normalized(b["text"]) for word in
               ("沒有符合","没有符合","無符合","无符合","找不到","沒有賽馬娘","没有赛马娘"))
           for b in good):
        return False
    scores=[]
    for b in good:
        x,y,w,h=b["box"]
        value=normalized(b["text"])
        if (30<=x<130 and 730<=y<815 and x+w<=160 and y+h<=820
                and re.fullmatch(r"(?:[1-9][0-9]{2,5}|[1-9][0-9]{0,2},[0-9]{3})",value)):
            scores.append(value)
    return len(scores)==1


def filter_race_characters(nav,directory,*,guard,wait_ready,request_identity,verify_candidates,
                           expected_requirements=None,verify_start=None,verify_filter_tab=None,
                           read_requirements=None):
    """同原请求完成回执可只读复用；调用方点击前仍须新帧核实当前选人页。"""
    if (not isinstance(request_identity,str) or not request_identity.strip()
            or request_identity!=request_identity.strip() or len(request_identity)>1000):
        raise NeedsReview("筛选缺少稳定原请求身份")
    if not callable(verify_candidates):
        raise NeedsReview("筛选缺少候选存在核验")

    if verify_start is not None and not callable(verify_start):
        raise NeedsReview("筛选起点核验器无效")
    if expected_requirements is not None:
        if (type(expected_requirements) is not dict
                or set(expected_requirements)!={"ground","distance","text"}
                or expected_requirements.get("ground") not in GROUND
                or expected_requirements.get("distance") not in DISTANCE
                or type(expected_requirements.get("text")) is not str
                or not expected_requirements["text"].strip()):
            raise NeedsReview("筛选原赛事条件无效")
        expected_requirements=dict(expected_requirements)
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    journal=directory/"filter.json"
    try:state=json.loads(journal.read_text(encoding="utf8"))
    except FileNotFoundError:
        state={"schema":"race_character_filter/2","request_identity":request_identity,"phase":"new","actions":[]}
    except (ValueError,OSError) as exc:
        raise NeedsReview("筛选日志无法读取，保留原记录") from exc
    if (not isinstance(state,dict) or state.get("schema")!="race_character_filter/2"
            or state.get("request_identity")!=request_identity):
        raise NeedsReview("筛选日志不属于原请求或旧日志缺少身份，不自动迁移")
    if state.get("phase") not in ("new","settings_intent","filter_intent","toggle_intent","filtering","apply_intent","completed"):
        raise NeedsReview("筛选阶段未知")
    if (expected_requirements is not None and state["phase"]!="new"
            and state.get("requirements")!=expected_requirements):
        raise NeedsReview("筛选日志赛事与原请求不符，保留原记录")
    if state["phase"]=="completed":
        if state.get("candidates_verified") is not True:
            raise NeedsReview("筛选完成回执缺少候选核验")
        return state
    def save():_write_journal(journal,state)
    def ready():
        if guard() is False:raise NeedsReview("选人筛选门禁拒绝")
        wait_ready()
    def shot(label):
        ready();p=str(directory/(label+"-"+uuid4().hex+".png"))
        if nav.shot(p) is not True:raise NeedsReview("选人筛选截图失败")
        blocks=nav.ocr_saved_frame(p,(0,0,720,1280),scale=1)
        Path(p).with_suffix(".json").write_text(json.dumps(blocks,ensure_ascii=False),encoding="utf8")
        return p,blocks
    def dispatch(phase,point):
        # Loading未消失时动作尚未开始；许可后先落意图再输入，异常不重发。
        ready()
        state["phase"]=phase
        state["actions"].append({"phase":phase,"point":list(point)})
        save()
        if nav.tap(*point,wait=1) is False:
            raise NeedsReview("筛选输入未确认，保留原意图")
    def requirements_at(frame, blocks):
        if read_requirements is not None:
            return read_requirements(frame)
        return read_race_requirements(blocks)

    opened_here=False
    if state["phase"]=="new":
        p,blocks=shot("race")
        requirements=requirements_at(p, blocks)
        if expected_requirements is not None and requirements!=expected_requirements:
            raise NeedsReview("筛选起点赛事与原请求不符")
        if verify_start is not None and verify_start(p,blocks) is not True:
            raise NeedsReview("筛选起点页面未核实")
        state["requirements"]=requirements
        state["source"]=p
        dispatch("settings_intent",SETTINGS_INTENT_POINT)
        opened_here=True
    if state["phase"]=="settings_intent":
        # 正常路径把打开设置→筛选作为一段；中断只核已发输入的后继。
        if verify_filter_tab is not None:
            p, blocks = shot("settings")
            if verify_filter_tab(p, blocks) is not True:
                raise NeedsReview("显示设置或筛选标签未核实")
        elif not opened_here:
            p,blocks=shot("settings")
            good=[normalized(b["text"]) for b in blocks if b.get("score",0)>=.9]
            if "顯示設定" not in good:
                raise NeedsReview("显示设置未核实，不重复打开")
        dispatch("filter_intent",FILTER_INTENT_POINT)
    if state["phase"] in ("filter_intent","toggle_intent","filtering"):
        desired={state["requirements"]["ground"],state["requirements"]["distance"]}
        for _ in range(7):
            p,blocks=shot("options")
            options=read_filter_options(p,blocks,ocr_saved_frame=nav.ocr_saved_frame)
            if state["phase"]=="toggle_intent":
                pending=state["pending"]
                if options[pending["label"]]["checked"]!=pending["checked"]:
                    raise NeedsReview("原筛选切换未核实，不重发")
                state.pop("pending")
            state["phase"]="filtering";state["options"]=options;save()
            mismatch=next((k for k,v in options.items() if v["checked"]!=(k in desired)),None)
            if mismatch is None:
                state["verified_options_frame"]=p
                dispatch("apply_intent",APPLY_INTENT_POINT)
                break
            state["pending"]={"label":mismatch,"checked":mismatch in desired}
            dispatch("toggle_intent",options[mismatch]["point"])
        else:raise NeedsReview("筛选切换次数异常")
    if state["phase"]=="apply_intent":
        p,blocks=shot("filtered-selection")
        current=requirements_at(p, blocks)
        if current!=state["requirements"]:raise NeedsReview("筛选后赛事变化")
        good=[normalized(b["text"]) for b in blocks if b.get("score",0)>=.9]
        if "決定" not in good:raise NeedsReview("筛选后未回选人页")
        if verify_candidates(p,blocks) is not True:
            raise NeedsReview("筛选后候选未核实，不点击候选或重复应用")
        # 设置已逐项核实且同一赛事确有候选，才允许调用方点击。
        state.update(phase="completed",selected_frame=p,candidates_verified=True);save()
    if state["phase"]!="completed":raise NeedsReview("筛选阶段未知")
    return state
