"""传奇列表首屏局部OCR观察；不生成LegendCard、稳定身份、可选性或完整扫描。"""
from dataclasses import asdict, dataclass
try:
    from .daily_race_entry_ocr import _modal_guard, _text
    from .story_catalog_ocr import line_text
    from .daily_race_vision import identify
except ImportError:
    from daily_race_entry_ocr import _modal_guard, _text
    from story_catalog_ocr import line_text
    from daily_race_vision import identify

SORT_REGION = (400,960,175,65)
BACK_REGION = (10,1035,150,90)
# Round318实帧中完全可见的前三行；下方露出的第四行不读，也不推断末尾。
NAME_REGIONS = (
    (58,501,115,62), (292,500,118,65), (508,490,106,76),
    (76,665,92,68), (294,655,108,80), (514,650,108,85),
    (68,829,110,73), (274,827,116,79), (502,837,120,67),
)
NEW_REGIONS = tuple((22+225*c,475+168*r,73,39) for r in range(3) for c in range(3))


@dataclass(frozen=True)
class LegendVisibleCell:
    row: int
    column: int
    # 原显示文字片段，保持分行；不是规范角色名或LegendCard.key。
    name_fragments: tuple[str,...]
    name_status: str
    new_marker: bool | None
    stable_key: None = None
    selectable: None = None


def read_legend_list_page(frame, *, ocr_saved_frame):
    _modal_guard(frame,ocr_saved_frame)
    for roi,label in ((SORT_REGION,"競賽新增順序"),(BACK_REGION,"返回")):
        if _text(ocr_saved_frame(frame,roi,scale=4),roi) != label:
            raise ValueError("传奇目录排序或返回文字未核实")


def read_legend_catalog_controls(frame, *, ocr_saved_frame):
    _modal_guard(frame, ocr_saved_frame)
    controls = (
        ("header", (10, 8, 200, 40), "每日傳奇競賽"),
        ("sort", (410, 974, 145, 35), "競賽新增順序"),
        ("direction", (605, 975, 45, 30), "升序"),
        ("filter_off", (330, 975, 42, 28), "OFF"),
        ("back", BACK_REGION, "返回"),
    )
    texts, evidence = {}, {}
    for key, roi, expected in controls:
        blocks = ocr_saved_frame(frame, roi, scale=4)
        raw = line_text(blocks, roi)
        text = raw.replace("赛", "賽").replace("顺", "順") if key == "sort" else raw
        if text != expected:
            raise ValueError(f"传奇目录 {key} 未核实：读到 {raw!r}，期望 {expected!r}")
        texts[key] = text
        evidence[key] = {"roi": roi, "raw": raw, "blocks": blocks}
    return {**texts, "evidence": evidence}


def _name_fragments(blocks,roi):
    """每个非空片段均须可信且在ROI内；两行仅排序保留，不拼接身份。"""
    if type(blocks) not in (list,tuple):
        raise ValueError("传奇卡片OCR结构非法")
    parts=[]
    for block in blocks:
        if type(block) is not dict:
            raise ValueError("传奇卡片OCR片段非法")
        text=line_text([block],roi)
        if text:
            x,y,w,h=block["box"]
            if not (20 <= w and 20 <= h <= 65):
                raise ValueError("传奇名称片段尺寸未核实")
            parts.append((y+h/2,x,w,h,text))
    if not 1 <= len(parts) <= 2:
        raise ValueError("传奇名称片段缺失或过多")
    parts.sort()
    if len(parts)==2:
        top,bottom=parts
        if not (14 <= bottom[0]-top[0] <= 45 and abs(top[1]-bottom[1]) <= 40
                and min(top[1]+top[2],bottom[1]+bottom[2]) > max(top[1],bottom[1])
                and top[4]!=bottom[4]):
            raise ValueError("传奇名称不是已取证的相邻两行")
    return tuple(part[4] for part in parts)


def read_visible_legend_cells(frame, *, ocr_saved_frame, identify_page=identify):
    """同帧模板及列表文字复核后，观察九个固定格；单格失败保留未知。"""
    if identify_page(frame).get("sid") != "legend_list":
        raise ValueError("不是已核实的传奇列表布局")
    read_legend_list_page(frame,ocr_saved_frame=ocr_saved_frame)
    cells=[]
    for index,(name_roi,new_roi) in enumerate(zip(NAME_REGIONS,NEW_REGIONS)):
        try:
            fragments=_name_fragments(ocr_saved_frame(frame,name_roi,scale=4),name_roi)
            status="observed_fragments"
        except ValueError:
            fragments=()
            status="unknown"
        try:
            marker=True if _text(ocr_saved_frame(frame,new_roi,scale=4),new_roi)=="NEW" else None
        except ValueError:
            marker=None
        cells.append(asdict(LegendVisibleCell(index//3,index%3,fragments,status,marker)))
    return {"visible_cells":cells,"scan_complete":False,
            "stable_targets_verified":False,"can_submit":False,"runnable":False,
            "observation_scope":"first_three_visible_rows",
            "identity_source":"template_and_local_ocr"}
