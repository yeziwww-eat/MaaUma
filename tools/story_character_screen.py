"""故事固定链段末检查：只读当前弹窗/播放器/返回页，不遍历故事目录。"""
from PIL import Image
try:
    from .story_catalog_ocr import line_text, REGIONS
    from .story_player_ocr import PLAYER_REGIONS
except ImportError:
    from story_catalog_ocr import line_text, REGIONS
    from story_player_ocr import PLAYER_REGIONS

# live400/story-menu.png 与 story-list.png；这里只识别固定段起止页，绝不OCR OK按钮。
SORT_REGIONS = {
    "menu_title": (285,35,150,60), "group": (68,130,105,45),
    "default": (95,195,80,50), "new": (385,195,85,50), "name": (95,295,85,50),
    "list_title": (10,5,220,55), "list_back": (40,1055,90,55),
    "list_new": (405,965,75,45),
}

def read_character_sort_checkpoint(frame, *, ocr_saved_frame, expected):
    """已取证NEW选中菜单，或确认后的NEW列表顶部；不证明列表播放后稳定。"""
    if expected not in ("menu", "list"):
        raise ValueError("未知排序检查点")
    with Image.open(frame) as src:
        if src.size != (720,1280):
            return dict(page="unknown",frame=str(frame))
        pixels=src.convert("RGB")
    def text(key):
        roi=SORT_REGIONS[key]
        return line_text(ocr_saved_frame(str(frame),roi,scale=4),roi)
    def near(x,y,rgb):
        return all(abs(a-b)<=8 for a,b in zip(pixels.getpixel((x,y)),rgb))
    try:
        if expected=="menu":
            labels={"menu_title":"顯示設定","group":"顯示順序","default":"預設","new":"NEW","name":"名稱"}
            if all(text(k)==v for k,v in labels.items()) and (
                    near(359,222,(133,208,33)) and near(70,222,(217,217,222))
                    and near(70,322,(217,217,222))):
                return dict(page="sort_menu_new",sort="new",frame=str(frame))
        elif (text("list_title")=="賽馬娘故事" and text("list_back")=="返回"
                and text("list_new")=="NEW"
                and all(near(696,y,(123,121,140)) for y in (486,490,495,500))
                and all(near(696,y,(211,210,217)) for y in (510,520,1000))):
            return dict(page="sort_list_top",sort="new",at_top=True,frame=str(frame))
    except ValueError:
        return dict(page="unknown",frame=str(frame))
    return dict(page="unknown",frame=str(frame))


def character_order_portraits(frame):
    """前三完整卡静态肖像摘要；不读取姓名、NEW或话数，不扩大为目录扫描。"""
    import hashlib
    with Image.open(frame) as src:
        if src.size != (720,1280):
            raise ValueError("角色列表尺寸未核实")
        image=src.convert("RGB")
        # live400顶部列表：避开左上NEW与右侧话数、底部控件；只算摘要不输出裁图。
        return [hashlib.sha256(image.crop((90,520+145*i,225,600+145*i)).tobytes()).hexdigest()
                for i in range(3)]


def read_character_checkpoint(frame, *, ocr_saved_frame):
    with Image.open(frame) as src:
        if src.width > src.height:
            return dict(page="landscape_check", frame=str(frame),size=[src.width,src.height],
                        concert_verified=False,can_skip=False)
        if src.size != (720, 1280):
            return dict(page="unknown", frame=str(frame))
        image = src.convert("RGB")
    def text(roi, scale=4):
        try:
            return line_text(ocr_saved_frame(str(frame), roi, scale=scale), roi)
        except ValueError:
            return ""
    def result(page, **fields):
        return dict(page=page, frame=str(frame), **fields)
    title = text(PLAYER_REGIONS["continue_title"])
    if title == "領取完畢":
        if (text(PLAYER_REGIONS["reward_desc"]) == "已領取以上報酬"
                and text(PLAYER_REGIONS["reward_close"]) == "關閉"):
            return result("reward")
        return result("unknown")
    if title == "確認播放":
        if (text(PLAYER_REGIONS["continue_cancel"]) == "取消"
                and text(PLAYER_REGIONS["continue_play"]) == "播放"):
            return result("next")
        return result("unknown")
    if title == "故事播放確認":
        if text(REGIONS["voice"]) == "語音設定" and text(REGIONS["cancel"]) == "取消":
            return result("confirm")
        return result("unknown")
    if any(word in title for word in ("確認", "錯誤", "購買", "消耗")):
        return result("unknown")
    if (text(PLAYER_REGIONS["photo_btn"]) == "拍攝"
            and text(PLAYER_REGIONS["auto_btn"], 3) == "AUTO"):
        return result("playing")
    if text(REGIONS["bookmark"], 3) == "書籤設定" and text(REGIONS["back"]) == "返回":
        name = text((10,5,220,55), 3)
        if name:
            dark = all(max(image.getpixel((x,1005))) < 180 for x in (695,696,697))
            light = all(min(image.getpixel((x,500))) > 190 for x in (695,696,697))
            return result("catalog_bottom" if dark and light else "catalog", character=name)
    if (text(REGIONS["home_menu"]) == "選單" and text(REGIONS["story_tab"]) == "故事"
            and text(REGIONS["home_lower"], 3) == "培育"):
        return result("home")
    return result("unknown")
