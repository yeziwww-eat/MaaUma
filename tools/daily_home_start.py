"""每日首页起点的局部OCR；不改剧情公共ROI或过滤低分检测。"""
try:
    from .daily_home_identity import identify_home
    from .story_catalog_ocr import line_text
except ImportError:
    from daily_home_identity import identify_home
    from story_catalog_ocr import line_text

# 原A三帧選單框约(631.7,57,46.7,22.3)；右上装饰横线位于(689,38.7,6.3,12.3)。
# 重新裁OCR输入范围，不从宽ROI返回列表中筛掉低分块。
MENU_ROI = (625,52,60,34)
TRAINING_ROI = (470,1065,155,65)


def verify_home_start(frame, ocr_saved_frame):
    if identify_home(frame)["sid"] != "home":
        return False
    try:
        return all(line_text(ocr_saved_frame(frame, roi, scale=3), roi) == label
                   for roi,label in ((MENU_ROI,"選單"),(TRAINING_ROI,"培育")))
    except ValueError:
        return False
