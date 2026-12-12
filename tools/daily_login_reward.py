"""登录奖励已领取展示的局部读取；调用方持锁，不自动跳过或恢复原导航。"""
try:
    from .story_catalog_ocr import line_text
    from .daily_race_plan import NeedsReview
except ImportError:
    from story_catalog_ocr import line_text
    from daily_race_plan import NeedsReview

RECEIPT_REGIONS = ((250,700,220,50),(250,885,230,55))


def read_received_login_reward(frame, *, ocr_saved_frame, match_skip):
    """两种已取证位置唯一领取文字 + 同帧图标；只证明展示已领取内容。"""
    matches=[]
    raw=[]
    for roi in RECEIPT_REGIONS:
        blocks=ocr_saved_frame(frame,roi,scale=2)
        if type(blocks) is not list:
            raise NeedsReview("登录奖励OCR结构不符")
        raw.extend(blocks)
        try:
            if line_text(blocks,roi)=="已獲得以上內容":
                visible=[b for b in blocks if b.get('text','').strip()]
                if len(visible)!=1:
                    raise NeedsReview("登录奖励领取文字不唯一")
                matches.append(visible[0])
        except (ValueError,TypeError,AttributeError,KeyError):
            # 另一布局相同区域可能是奖励图形/数值，不能拼接或修补。
            continue
    if len(matches)!=1:
        raise NeedsReview("登录奖励领取位置未唯一核实")
    if match_skip(frame,raw)!=(655,1214):
        raise NeedsReview("登录奖励同帧跳过图标未核实")
    return {"receipt":matches[0],"target":(655,1214),"frame":frame,
            "can_submit":False,"can_use_item":False,"navigation_reset_required":True}
