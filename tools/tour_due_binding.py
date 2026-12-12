"""从巡演大厅保存帧读取原场次的可领按钮。"""
import re

if __package__:
    from .tour_catalog_ocr import VENUE_NAMES, normalized
    from .tour_hub_ocr import TITLE_ROWS
    from .tour_live_adapters import BODY, SLOT_ROWS, TourLiveBinding, _utc, hub_observation, inspect_tour_hub_frame
    from .tour_submit import TourSubmitError
else:
    from tour_catalog_ocr import VENUE_NAMES, normalized
    from tour_hub_ocr import TITLE_ROWS
    from tour_live_adapters import BODY, SLOT_ROWS, TourLiveBinding, _utc, hub_observation, inspect_tour_hub_frame
    from tour_submit import TourSubmitError


def read_due_binding(frame, expected, ordinal, *, slot, observed_at, ocr_saved_frame):
    if type(slot) is not int or not 1 <= slot <= 3:
        raise TourSubmitError(f"巡演槽位 slot={slot!r}，期望 1 至 3 的整数")
    item = expected.venues[ordinal]
    if (item.intent_at is None or item.actual_end_at is None
            or _utc(item.actual_end_at) > _utc(observed_at)):
        raise TourSubmitError("原巡演场次缺少开始意图或尚未确认到期")

    # 使用大厅检查核实过的同一份 BODY OCR。
    body = None

    def read(saved_frame, roi, *, scale):
        nonlocal body
        blocks = ocr_saved_frame(saved_frame, roi, scale=scale)
        if roi == BODY:
            body = blocks
        return blocks

    slots = inspect_tour_hub_frame(frame, ocr_saved_frame=read, observed_at=observed_at)
    live_slot = slots[slot - 1]
    if (live_slot.status != "completion_shown" or live_slot.confirmed is not True
            or live_slot.blocked is not False):
        raise TourSubmitError("指定巡演槽位未核实为显示完成")

    top, bottom = SLOT_ROWS[slot - 1]
    title_top, title_bottom = TITLE_ROWS[slot - 1]
    venues, completions = [], []
    for block in body:
        if not block["text"].strip() or block["score"] < .9:
            continue
        text = normalized(block["text"])
        y, height = block["box"][1], block["box"][3]
        title = re.match(r"【([^【】]+)】", text)
        if title and title_top <= y < y + height <= title_bottom:
            venues.append(VENUE_NAMES.get(title[1]))
        if top <= y < y + height <= bottom and text.rstrip("/!") == "巡演完成":
            completions.append(block)
    if len(venues) != 1 or venues[0] != item.venue_id:
        raise TourSubmitError("指定槽位缺少唯一且与原场次一致的场地标题")
    if len(completions) != 1:
        raise TourSubmitError("指定槽位缺少唯一的巡演完成按钮")

    hub = hub_observation(frame, observed_at, slots)
    hub["slots"][slot - 1].update(status="claimable", job_id=expected.job.id,
                                 venue_id=item.venue_id, ordinal=ordinal)
    return TourLiveBinding(
        job_id=expected.job.id,
        venue_id=item.venue_id,
        character_ids=(),
        slot=slot,
        observed_at=observed_at,
        no_spend_confirmed=True,
        observation=None,
        completed_verified=False,
        actual_end_at=item.actual_end_at,
        ordinal=ordinal,
        status="claimable",
        hub_observation=hub,
        target_box=completions[0],
        confirmed=True,
        single_action_confirmed=True,
    )
