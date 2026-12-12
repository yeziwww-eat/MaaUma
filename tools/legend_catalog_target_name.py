"""同一卡框低分姓名只作候选，已取证几何校正的高分精确结果才可确认。"""
from legend_catalog_name import (read_legend_adapted_name, _PROFILES, _RECT_PROFILES,
                                 _is_han, _name_block_order)
from daily_race_plan import NeedsReview


def resolve_target_name(frame, observation, *, recognize_image):
    blocks = observation.get("blocks")
    if type(blocks) is not list:
        raise NeedsReview("首个NEW缺少原姓名观察")
    name_blocks = [b for b in blocks if type(b.get("text")) is str and any(map(_is_han,b["text"]))]
    if len(name_blocks) not in (1,2) or any(
            not all(map(_is_han,b["text"])) or type(b.get("score")) not in (int,float)
            or not 0 <= b["score"] <= 1 for b in name_blocks):
        raise NeedsReview("首个NEW姓名候选不完整")
    candidate = "".join(b["text"] for b in sorted(name_blocks,key=_name_block_order))
    if candidate not in _PROFILES and candidate not in _RECT_PROFILES:
        raise NeedsReview("首个NEW姓名候选没有已取证校正布局")
    try:
        proof = read_legend_adapted_name(frame, observation["box"],
                                       expected_name=candidate,recognize_image=recognize_image)
    except ValueError as exc:
        raise NeedsReview("首个NEW同卡姓名校正未通过") from exc
    return dict(observation,name=proof["name"],name_status="adapted_verified",
                original_name_observation=observation,adapted_evidence=proof)
