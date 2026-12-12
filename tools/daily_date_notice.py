"""已取证日切提示的同帧读取；不确认弹窗，不重置上下文或账本。"""
try:
    from .daily_race_vision import identify
    from .story_catalog_ocr import line_text
    from .daily_race_plan import NeedsReview
except ImportError:
    from daily_race_vision import identify
    from story_catalog_ocr import line_text
    from daily_race_plan import NeedsReview

REGIONS = {
    "title": ((275,390,175,50),4,"變更日期"),
    "message": ((290,620,145,45),4,"日期已變更"),
    "ok": ((305,805,110,55),2,"OK"),
}


def read_date_notice(frame, *, ocr_saved_frame):
    """核实唯一OK原框；不证明新游戏日、免费票数或允许继续原执行。"""
    if identify(frame)["sid"] != "date_changed":
        raise NeedsReview("不是已取证的日期变更提示")
    try:
        result = None
        for key,(roi,scale,label) in REGIONS.items():
            blocks = ocr_saved_frame(frame,roi,scale=scale)
            if type(blocks) is not list or line_text(blocks,roi) != label:
                raise ValueError("日切提示文字不符")
            if key == "ok":
                visible = [b for b in blocks if b.get("text","").strip()]
                if len(visible) != 1:
                    raise ValueError("日切确认框不唯一")
                result = visible[0]
        return result
    except (ValueError,TypeError,AttributeError,KeyError) as exc:
        raise NeedsReview("日期变更提示文字或按钮未核实，不输入") from exc


def stop_for_date_notice(frame, *, ocr_saved_frame):
    """已命中日切页面即终止原链；缺证不点击，不清账本，不自动重新导航。"""
    read_date_notice(frame,ocr_saved_frame=ocr_saved_frame)
    raise NeedsReview("游戏显示日期已变更；停止原链，保留账本并重新核实入口和免费票数")
