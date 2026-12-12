"""每日提交后 Connecting 的保存帧读取；不截图、不输入、不启动控制器或哨兵。"""
try:
    from .daily_race_plan import NeedsReview
    from .daily_race_content import _inside
    from .story_catalog_ocr import line_text, normalized
except ImportError:
    from daily_race_plan import NeedsReview
    from daily_race_content import _inside
    from story_catalog_ocr import line_text, normalized

FULL_FRAME = (0, 0, 720, 1280)
# 2026-12-07 原失败帧：右上文字框 (489,57,212,41)；不改变全局右下加载ROI。
CONNECTING = (480, 45, 235, 60)
TITLE = (5, 5, 210, 45)
RACE = (100, 65, 265, 42)
COURSE = (30, 108, 360, 40)
MAX_OBSERVATIONS = 180
MAX_ACTIVE_SECONDS = 180


def read_connecting(frame, *, page, run, ocr_saved_frame):
    """仅返回观察证据；同帧模板身份由结算器传入，不能当作汇总或输入许可。"""
    if (page != "daily_selection" or run.phase not in ("submitting", "submitted")
            or (run.race, run.difficulty, run.batch, run.tickets_before, run.target_count)
            != ("moonlight", "extreme", True, 3, 3)
            or run.summary_id is not None or run.cursor or run.result_ids):
        raise NeedsReview("不是原每日提交后的已取证选马背景")
    blocks = ocr_saved_frame(frame, FULL_FRAME, scale=1)
    if type(blocks) is not list or any(type(b) is not dict for b in blocks):
        raise NeedsReview("提交后观察OCR结构不成立")
    try:
        for b in blocks:
            text = b.get("text", "")
            if type(text) is not str:
                raise ValueError("invalid text")
            # 连接错误/未知对话框不能借底层选马模板获得等待许可；低分提示也停。
            if any(word in normalized(text) for word in (
                    "確認", "确认", "確定", "确定", "取消", "關閉", "关闭",
                    "錯誤", "错误", "連線", "连线", "重試", "重试",
                    "重新", "返回標題", "日期", "是否", "購買", "购买")):
                raise ValueError("unexpected dialog")
            # 原帧中央弹窗标题区域只见下沿的角色详情，其他文字均不能解释为过渡。
            if _inside(b, (245, 385, 480, 465), minimum=0) and text.strip():
                if normalized(text) != "詳情":
                    raise ValueError("unexpected modal title")
        for roi, expected in (
                (CONNECTING, "Connecting"), (TITLE, "選擇參賽賽馬娘"),
                (RACE, "月光賞EXTREME"), (COURSE, "京都草地1600m(一哩)順·外")):
            x, y, w, h = roi
            selected = [b for b in blocks if _inside(b, (x, y, x+w, y+h), minimum=0)]
            if line_text(selected, roi) != expected:
                raise ValueError("missing or untrusted transition anchor")
        return {"page": page, "connecting": True, "frame": str(frame)}
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise NeedsReview("提交后同赛事背景、Connecting或无弹窗证据不足") from exc
