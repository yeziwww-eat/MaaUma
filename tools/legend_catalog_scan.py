"""只读已捕获目录序列：合并同卡观察；不滚动、不选卡、不产生跳过或报名许可。"""
from hashlib import sha256
from pathlib import Path
import json
from legend_catalog_overlap import measure_legend_overlap
from legend_catalog_bounds import verify_legend_sequence_bounds

from legend_catalog_layout import read_legend_card_boxes
from legend_catalog_ocr import read_legend_catalog_controls
from legend_catalog_marker import read_legend_new_marker
from legend_catalog_sequence import assemble_legend_observed_rows


def read_legend_new_sequence(pages, links=None, *, ocr_saved_frame, bottom_observations=None):
    """从实际帧重新配准；可选历史证明须与实算相同。本地位置不是永久角色身份。

    每帧实际布局、摘要和控件必须一致。未知观察保留；同卡存在确定的相反
    判定时停止汇总，不通过多数票消除矛盾。即使全阴性也不证明目录从顶部开始。
    """
    if type(pages) is not list or not 1 <= len(pages) <= 100:
        raise ValueError("传奇目录帧序列必须有界且非空")
    if links is not None and (type(links) is not list or len(links) != len(pages)-1):
        raise ValueError("传奇目录相邻证明不完整")
    frames = {}
    controls = []
    for page in pages:
        frame = str(Path(page["frame"]).resolve(strict=True))
        if frame in frames:
            raise ValueError("传奇目录帧重复，不将重放作为覆盖")
        digest = sha256(Path(frame).read_bytes()).hexdigest()
        if digest != page["sha256"]:
            raise ValueError("传奇目录原帧摘要不符")
        layout = read_legend_card_boxes(frame)
        # JSON保存的列表和实时布局的元组等价；其余字段须完全相同。
        if json.loads(json.dumps(layout)) != json.loads(json.dumps(page["layout"])):
            raise ValueError("传奇目录布局不属于原帧")
        cards = layout["cards"]
        if not cards or len(cards) > 9:
            raise ValueError("传奇完整卡框数量不符")
        cells = [(c["row"],c["column"]) for c in cards]
        if (any(type(v) is not int or v < 0 for cell in cells for v in cell)
                or len(set(cells)) != len(cells)):
            raise ValueError("传奇局部卡位重复或非法")
        frames[frame] = digest
        controls.append(read_legend_catalog_controls(frame,ocr_saved_frame=ocr_saved_frame))
    bounds = None
    bottom_controls = []
    if bottom_observations is not None:
        if type(bottom_observations) is not list or len(bottom_observations) != 2:
            raise ValueError("稳定底部必须提供两帧及其摘要")
        bottom_paths = []
        for observation in bottom_observations:
            frame = str(Path(observation["frame"]).resolve(strict=True))
            if frame in frames:
                raise ValueError("稳定底部帧不能重用目录序列或彼此重复")
            digest = sha256(Path(frame).read_bytes()).hexdigest()
            if digest != observation["sha256"]:
                raise ValueError("稳定底部原帧摘要不符")
            frames[frame] = digest
            bottom_paths.append(frame)
        bounds = verify_legend_sequence_bounds(pages[0]["frame"],pages[-1]["frame"],*bottom_paths)
        for frame in bottom_paths:
            bottom_controls.append(read_legend_catalog_controls(frame,ocr_saved_frame=ocr_saved_frame))
    measured = [measure_legend_overlap(a["frame"],b["frame"])
                for a,b in zip(pages,pages[1:])]
    if links is not None and json.loads(json.dumps(links)) != json.loads(json.dumps(measured)):
        raise ValueError("传奇外部重叠证明与实际帧配准不一致")
    sequence = assemble_legend_observed_rows(pages, measured)
    cells = []
    for row, columns in sorted(sequence["rows"].items()):
        for column, observations in sorted(columns.items()):
            values = set()
            evidence = []
            for observation in observations:
                value, proof = read_legend_new_marker(observation["frame"],observation["box"],
                                                      ocr_saved_frame=ocr_saved_frame)
                if value is not None and type(value) is not bool:
                    raise ValueError("传奇角标不是三态结果")
                if value is False and proof.get("negative_verified") is not True:
                    raise ValueError("传奇阴性缺少独立结构证明")
                if value is not None:
                    values.add(value)
                evidence.append(dict(**observation,new=value,evidence=proof))
            conflict = len(values) > 1
            value = next(iter(values)) if len(values) == 1 else None
            cells.append(dict(row=row,column=column,new=value,conflict=conflict,
                              observations=evidence))
    # 读取期间原证据被替换也不能返回可用汇总。
    if any(sha256(Path(frame).read_bytes()).hexdigest()!=digest for frame,digest in frames.items()):
        raise ValueError("传奇目录帧在读取期间变化")
    conflicts = [dict(row=c["row"],column=c["column"]) for c in cells if c["conflict"]]
    first_new = None
    if not conflicts:
        for cell in cells:
            if cell["new"] is None:
                break
            if cell["new"] is True:
                first_new = dict(row=cell["row"],column=cell["column"])
                break
    status = ("conflict" if conflicts else "first_new_observed" if first_new is not None
              else "unknown" if any(c["new"] is None for c in cells) else "observed_no_new")
    return dict(status=status,cells=cells,first_new=first_new,conflicts=conflicts,
                frames=len(pages),observations=sum(len(c["observations"]) for c in cells),
                controls=controls,overlap_proof=sequence["overlap_proof"],
                bounds=bounds,bottom_controls=bottom_controls,
                captured_range_verified=bounds is not None,
                scope="captured_local_positions",scan_complete=False,can_skip=False,
                can_submit=False)
