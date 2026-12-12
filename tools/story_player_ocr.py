"""已取证剧情播放、菜单、跳过、领取完毕及连续播放确认的局部OCR边界。

严格只读保存帧：不操作设备、不推断NEW/开放数语义、不构造开播或完成凭证。
"""
from dataclasses import dataclass
import math

try:
    from .story_catalog_ocr import line_text, normalized
except ImportError:
    from story_catalog_ocr import line_text, normalized


PLAYER_REGIONS = {
    "photo_btn": (435, 1210, 80, 50),
    "auto_btn": (515, 1195, 95, 48),
    "menu_skip_text": (620, 830, 65, 30),
    "menu_rotate_text": (610, 1025, 85, 32),
    "menu_history_text": (620, 1125, 65, 32),
    "reward_title": (280, 385, 160, 55),
    "reward_amount": (245, 565, 65, 45),
    "reward_desc": (260, 690, 200, 40),
    "reward_close": (310, 805, 100, 55),
    "continue_title": (245, 385, 235, 65),
    "continue_msg": (185, 670, 350, 70),
    "continue_cancel": (140, 800, 170, 65),
    "continue_play": (475, 795, 85, 42),
    "confirm_ok": (465, 800, 105, 65),
    "confirm_novoice": (425, 665, 105, 50),
}

PLAYER_MENU_BUTTON_BOX = [633.0, 1212.0, 26.0, 25.0]
MENU_SKIP_ICON_ROI = (625, 790, 55, 75)


@dataclass(frozen=True)
class StoryPlayerPage:
    page: str
    reward_amount: int | None = None
    skip_box: tuple[float, float, float, float] | None = None


def _read_exact(ocr_saved_frame, frame, roi, expected, *, scale=4):
    blocks = ocr_saved_frame(frame, roi, scale=scale)
    return line_text(blocks, roi) == expected


def _valid_box(block, roi, *, min_score, max_w=None, max_h=None):
    score = block.get("score")
    box = block.get("box")
    if (type(score) not in (int, float) or not math.isfinite(score)
            or not min_score <= score <= 1.0
            or type(box) not in (tuple, list) or len(box) != 4
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in box)):
        return False
    x, y, w, h = box
    rx, ry, rw, rh = roi
    if not (w > 0 and h > 0 and rx <= x and ry <= y and x + w <= rx + rw and y + h <= ry + rh):
        return False
    if max_w is not None and w > max_w:
        return False
    if max_h is not None and h > max_h:
        return False
    return True


def read_story_player_page(frame, *, ocr_saved_frame):
    """识别剧情播放器四类页面及奖励金额；低分/缺失/越界一律归unknown。"""
    try:
        modal = line_text(ocr_saved_frame(frame, PLAYER_REGIONS["continue_title"], scale=4),
                          PLAYER_REGIONS["continue_title"])
        if modal == "領取完畢":
            desc = line_text(ocr_saved_frame(frame, PLAYER_REGIONS["reward_desc"], scale=4),
                             PLAYER_REGIONS["reward_desc"])
            close = line_text(ocr_saved_frame(frame, PLAYER_REGIONS["reward_close"], scale=4),
                              PLAYER_REGIONS["reward_close"])
            amt_text = line_text(ocr_saved_frame(frame, PLAYER_REGIONS["reward_amount"], scale=4),
                                 PLAYER_REGIONS["reward_amount"])
            if (desc == "已領取以上報酬" and close == "關閉" and amt_text.isdigit()
                    and int(amt_text) > 0):
                return StoryPlayerPage("story_reward_receipt", reward_amount=int(amt_text))
            return StoryPlayerPage("unknown")
        if modal == "確認播放":
            cancel = line_text(ocr_saved_frame(frame, PLAYER_REGIONS["continue_cancel"], scale=4),
                               PLAYER_REGIONS["continue_cancel"])
            play = line_text(ocr_saved_frame(frame, PLAYER_REGIONS["continue_play"], scale=4),
                             PLAYER_REGIONS["continue_play"])
            msg_blocks = ocr_saved_frame(frame, PLAYER_REGIONS["continue_msg"], scale=3)
            valid_msgs = [
                b for b in msg_blocks
                if b.get("text", "").strip()
                and _valid_box(b, PLAYER_REGIONS["continue_msg"], min_score=0.9)
            ]
            joined = "".join(normalized(b["text"]) for b in valid_msgs)
            if cancel == "取消" and play == "播放" and "連續播放" in joined:
                return StoryPlayerPage("story_continue_confirm")
            return StoryPlayerPage("unknown")
    except ValueError:
        pass

    try:
        photo_ok = _read_exact(ocr_saved_frame, frame, PLAYER_REGIONS["photo_btn"], "拍攝", scale=4)
        auto_ok = _read_exact(ocr_saved_frame, frame, PLAYER_REGIONS["auto_btn"], "AUTO", scale=3)
    except ValueError:
        photo_ok = auto_ok = False

    if not (photo_ok and auto_ok):
        return StoryPlayerPage("unknown")

    try:
        history_ok = _read_exact(
            ocr_saved_frame, frame, PLAYER_REGIONS["menu_history_text"], "履歷", scale=3)
    except ValueError:
        history_ok = False

    if history_ok:
        skip_blocks = ocr_saved_frame(frame, PLAYER_REGIONS["menu_skip_text"], scale=4)
        non_empty = [b for b in skip_blocks if b.get("text", "").strip()]
        valid_skip = [
            b for b in non_empty
            if normalized(b.get("text", "")) in ("跳過", "跳通", "跳調")
            and _valid_box(b, PLAYER_REGIONS["menu_skip_text"], min_score=0.65, max_w=65, max_h=30)
            and 625 <= b["box"][0] <= 665 and 830 <= b["box"][1] <= 855
        ]
        if len(non_empty) == 1 and len(valid_skip) == 1:
            return StoryPlayerPage("story_player_menu", skip_box=(631.0, 794.0, 40.0, 58.0))
        return StoryPlayerPage("unknown")

    return StoryPlayerPage("story_playing")
