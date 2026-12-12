"""已取证月光赏EXTREME控制文字框；同一保存帧，未连接设备。"""
try:
    from .daily_race_vision import identify
    from .story_catalog_ocr import line_text
    from .daily_race_plan import NeedsReview
except ImportError:
    from daily_race_vision import identify
    from story_catalog_ocr import line_text
    from daily_race_plan import NeedsReview

CONTROLS = {
    "extreme": ("daily_difficulties",(75,716,150,40),"EXTREME"),
    "entry": ("daily_entry",(445,1155,150,55),"參賽!"),
    "decide": ("daily_selection",(285,1053,150,55),"決定"),
    "submit": ("daily_batch_confirm",(445,798,150,40),"參賽!"),
}

SETTLEMENT_CONTROLS = {
    "summary_close": ("daily_batch_summary",(300,1148,120,65),"關閉"),
    "sale_cancel": ("daily_sale_offer",(135,800,135,65),"取消"),
    "difficulty_back": ("daily_difficulties",(35,1050,90,60),"返回"),
    "events_back": ("daily_events",(35,1050,90,60),"返回"),
}
_ALL_CONTROLS = {**CONTROLS, **SETTLEMENT_CONTROLS}
SCALES = {"extreme":4,"entry":2,"decide":4,"submit":4,
          **{key:4 for key in SETTLEMENT_CONTROLS}}


def read_control(frame,control,*,ocr_saved_frame):
    """只返回唯一可信原OCR框；不证明票数、赛事链、角色或提交许可。"""
    if type(control) is not str or control not in _ALL_CONTROLS:
        raise NeedsReview("未知每日竞赛控制，不提供点击框")
    page,roi,label=_ALL_CONTROLS[control]
    if identify(frame)["sid"]!=page:
        raise NeedsReview("每日竞赛控制所在页面不符")
    try:
        blocks=ocr_saved_frame(frame,roi,scale=SCALES[control])
        if type(blocks) is not list or line_text(blocks,roi)!=label:
            raise ValueError("控制文字不符")
        visible=[b for b in blocks if b.get("text","").strip()]
        if len(visible)!=1:
            raise ValueError("控制文字框不唯一")
        return visible[0]
    except (ValueError,TypeError,AttributeError,KeyError) as exc:
        raise NeedsReview("每日竞赛控制文字或位置未唯一核实，不点击") from exc
