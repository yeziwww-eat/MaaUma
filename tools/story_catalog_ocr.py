"""已取证剧情目录/弹窗的局部OCR边界；不证明未读、免费或已完成。"""
from dataclasses import dataclass
import math
import unicodedata

TOP_ROI = (10,5,200,55)
CATEGORY_ROI = (47,155,100,65)
MODAL_ROI = (245,385,235,65)
REGIONS = {
    "category_main": (146,895,140,55),
    "category_character": (425,903,167,40),
    "part1": (30,530,170,70),
    "part2": (370,530,160,70),
    "chapter1": (518,436,135,52),
    "chapter_title": (463,492,195,40),
    "back": (40,1055,90,55),
    "bookmark": (560,1055,130,55),
    "voice": (27,608,120,50),
    "cancel": (140,800,170,65),
    "connection_message": (225,590,270,45),
    "return_title": (290,805,150,60),
    "story_tab": (155,1220,90,50),
    "home_lower": (470,1065,155,65),
    "home_menu": (600,35,110,65),
    "roster_back": (15,1040,140,90),
    "roster_continue": (275,1035,180,90),
}


def normalized(text):
    return "".join(unicodedata.normalize("NFKC",text).split()).replace("赛","賽").replace("国","國")


def line_text(blocks, roi):
    """只拼接可信同一行的左右邻段；缺字、低分、越界、重叠不修补。"""
    rx,ry,rw,rh = roi
    rows = []
    for block in blocks:
        text = block.get("text","")
        if type(text) is not str:
            raise ValueError("剧情OCR文字类型非法")
        if not text.strip():
            continue
        box,score = block.get("box"),block.get("score")
        if (type(score) not in (int,float) or not math.isfinite(score) or not .9 <= score <= 1
                or type(box) not in (tuple,list) or len(box) != 4
                or any(type(v) not in (int,float) or not math.isfinite(v) for v in box)):
            raise ValueError("剧情OCR置信度或位置未核实")
        x,y,w,h = box
        if not (w>0 and h>0 and rx<=x and ry<=y and x+w<=rx+rw and y+h<=ry+rh):
            raise ValueError("剧情OCR文字不在已取证区域")
        rows.append((x,y,w,h,normalized(text)))
    if not rows:
        return ""
    if len(rows)>4:
        raise ValueError("剧情OCR片段过多")
    rows.sort()
    for left,right in zip(rows,rows[1:]):
        if (right[0] < left[0]+left[2]-2 or right[0]-(left[0]+left[2]) > 30
                or abs((left[1]+left[3]/2)-(right[1]+right[3]/2)) > 12
                or max(left[3],right[3]) > min(left[3],right[3])*1.8):
            raise ValueError("剧情OCR片段不是已取证同一行邻段")
    return "".join(row[4] for row in rows)


@dataclass(frozen=True)
class StoryOcrListing:
    page: str
    # 页面身份不携带开播、NEW语义、无消费或完成许可。


def read_story_page(frame, *, ocr_saved_frame, allow_entry=False):
    def text(roi):
        return line_text(ocr_saved_frame(frame,roi,scale=4),roi)
    modal_blocks = []
    try:
        modal_blocks = ocr_saved_frame(frame,MODAL_ROI,scale=4)
        modal = line_text(modal_blocks,MODAL_ROI)
        if modal == "故事播放確認":
            if text(REGIONS["voice"]) == "語音設定" and text(REGIONS["cancel"]) == "取消":
                return StoryOcrListing("story_play_confirm")
            return StoryOcrListing("unknown")
        if modal == "連線錯誤":
            message = text(REGIONS["connection_message"]).rstrip("。!,，")
            if message == "由於一段時間沒有操作" and text(REGIONS["return_title"]) == "返回標題":
                return StoryOcrListing("connection_error")
            return StoryOcrListing("unknown")
        if any(any(word in normalized(b.get("text", "")) for word in ("確認", "連線", "錯誤"))
               for b in modal_blocks):
            return StoryOcrListing("unknown")
    except ValueError:
        # 非弹窗页面的此ROI可能含插图；不能当作任何弹窗证据。
        if any(any(word in normalized(b.get("text", "")) for word in ("確認", "連線", "錯誤"))
               for b in modal_blocks):
            return StoryOcrListing("unknown")
    try:
        top = text(TOP_ROI)
        if top == "主線故事":
            if text(REGIONS["part1"]) == "第1部" and text(REGIONS["part2"]) == "第2部":
                return StoryOcrListing("story_main_parts")
        elif top == "第1部":
            if text(REGIONS["chapter1"]) == "第1章" and text(REGIONS["chapter_title"]) == "初出茅廬的一等星":
                return StoryOcrListing("story_part1_chapters")
        elif top == "第1部第1章":
            if text(REGIONS["back"]) == "返回" and text(REGIONS["bookmark"]) == "書籤設定":
                return StoryOcrListing("story_chapter1_episodes")
    except ValueError:
        pass
    try:
        # 分类页上方是账号/TP状态，不要求顶栏为空；只读取三处目录标题。
        if (text(CATEGORY_ROI) == "故事" and text(REGIONS["category_main"]) == "主線故事"
                and text(REGIONS["category_character"]) == "賽馬娘故事"):
            return StoryOcrListing("story_categories")
    except ValueError:
        pass
    if allow_entry is True:
        try:
            tab = text(REGIONS["story_tab"])
            if tab != "故事":
                return StoryOcrListing("unknown")
            # Round311一次点击后延迟到达故事分类；仅核实当前选人上下文及故事标签。
            if (text(TOP_ROI) == "選擇參加的賽馬娘"
                    and text(REGIONS["roster_back"]) == "返回"
                    and text(REGIONS["roster_continue"]) == "繼續"):
                return StoryOcrListing("story_entry_roster")
        except ValueError:
            # 主页顶栏是账号状态，不能把其低分当成首页证据；另核实两处正文锚点。
            pass
        try:
            if text(REGIONS["story_tab"]) != "故事":
                return StoryOcrListing("unknown")
            if text(REGIONS["home_menu"]) != "選單":
                return StoryOcrListing("unknown")
            lower = ocr_saved_frame(frame,REGIONS["home_lower"],scale=3)
            region = REGIONS["home_lower"]
            blocks = [b for b in lower if normalized(b.get("text","")) == "培育"]
            if line_text(blocks,region) != "培育":
                return StoryOcrListing("unknown")
            return StoryOcrListing("story_entry_home")
        except ValueError:
            pass
    return StoryOcrListing("unknown")
