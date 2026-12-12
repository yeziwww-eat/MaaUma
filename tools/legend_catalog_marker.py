import math
import numpy as np
from PIL import Image

if __package__:
    from .legend_catalog_layout import read_legend_card_boxes
    from .story_catalog_ocr import line_text
else:
    from legend_catalog_layout import read_legend_card_boxes
    from story_catalog_ocr import line_text


def _uncovered_new_corner(pixels, card_box):
    """live349/350完整卡：NEW会覆盖左边及内亮边；连续静态边缘才证明未覆盖。"""
    x,y,w,h = card_box
    if w != 208 or h != 152 or y-6 < 470 or y+h > 969 or x-9 < 0 or x+64 > 720:
        return False, {'reason':'new_corner_not_fully_visible'}
    red,green,blue = pixels.transpose(2,0,1)
    edge = ((abs(red-green)<=8)&(blue-red>=4)&(blue-red<=25)
            &(red>=160)&(red<=216))
    bright = (pixels.min(axis=2)>=245)&(np.ptp(pixels,axis=2)<=8)
    metrics = {
        'left_gray_edge_rows':int(edge[y+10:y+25,x:x+2].any(axis=1).sum()),
        'inner_bright_edge_rows':int(bright[y+10:y+25,x+2:x+5].any(axis=1).sum()),
        'outer_bright_pixels':int(bright[y-3:y+25,x-4:x-1].sum()),
        'top_gray_edge_columns':int(edge[y-2:y+2,x+14:x+61].any(axis=0).sum()),
    }
    # 要求每段完整，不以「没有黄色」或空OCR代替结构证据。
    verified = (metrics['left_gray_edge_rows']==15 and metrics['inner_bright_edge_rows']==15
                and metrics['outer_bright_pixels']==84 and metrics['top_gray_edge_columns']==47)
    return verified, metrics


def _marker_blocks(blocks, context, target):
    """Associate by box area, never by confidence; retain all excluded context evidence."""
    if type(blocks) not in (list,tuple):
        raise ValueError("角标OCR结果结构非法")
    cx,cy,cw,ch=context
    tx,ty,tw,th=target
    selected, outside=[],[]
    for block in blocks:
        if type(block) is not dict or type(block.get('text')) is not str:
            raise ValueError("角标OCR文字结构非法")
        box=block.get('box')
        if (type(box) not in (list,tuple) or len(box)!=4
                or any(type(v) not in (int,float) or not math.isfinite(v) for v in box)):
            raise ValueError("角标OCR位置非法")
        x,y,w,h=box
        if not (w>0 and h>0 and cx<=x and cy<=y and x+w<=cx+cw and y+h<=cy+ch):
            raise ValueError("角标OCR不在原上下文区域")
        overlap=max(0,min(x+w,tx+tw)-max(x,tx))*max(0,min(y+h,ty+th)-max(y,ty))
        # 跨界NEW仍交严格line_text核验；多数面积在角标外的姓名不属于角标。
        if overlap/(w*h)>=.5 or (overlap>0 and 'NEW' in block['text'].upper()):
            selected.append(block)
        else:
            outside.append(block)
    return selected,outside


def read_legend_new_marker(frame, card_box, *, ocr_saved_frame):
    layout = read_legend_card_boxes(frame)
    if tuple(card_box) not in [tuple(c['box']) for c in layout['cards']]:
        raise ValueError('传奇NEW不在同帧完整卡框中')
    x,y,_,_ = card_box
    # 74卡保存帧中66个高分NEW的完整范围：x-9..x+57.75、y-.5..y+31.25。
    # 固定同一读取范围，不按OCR结果重试裁剪；避开右侧姓名/背景干扰。
    top = max(470,y-2)
    roi = (x-9,top,68,y+32-top)
    with Image.open(frame) as source:
        pixels = np.asarray(source.convert('RGB'),dtype=np.int16)
        rgb = pixels[roi[1]:roi[1]+roi[3],roi[0]:roi[0]+roi[2]]
    red,green,blue = rgb.transpose(2,0,1)
    yellow = (red>=210)&(green>=125)&(red-green>=-8)&(green-blue>=55)
    # 固定完整卡片上部作为检测上下文，避免空白小裁剪的整框符号误识别。
    context = (x-9,top,217,78)
    blocks = ocr_saved_frame(str(frame),context,scale=4)
    evidence = {'card_box':tuple(card_box),'roi':roi,'context_roi':context,'blocks':blocks,
                'yellow_pixels':int(yellow.sum()),'negative_verified':False,
                'edge_yellow_pixels':int(yellow[:,:14].sum())}
    try:
        scoped,outside = _marker_blocks(blocks,context,roi)
        evidence.update(marker_blocks=scoped,context_blocks=outside)
        text = line_text(scoped,roi)
    except ValueError as exc:
        evidence['reason']=str(exc)
        return None,evidence
    evidence['text']=text
    if text=='NEW' and evidence['yellow_pixels']>0:
        evidence['reason']='same_card_new_text_and_yellow_verified'
        return True,evidence
    uncovered, metrics = _uncovered_new_corner(pixels,card_box)
    evidence['negative_structure'] = metrics
    evidence['negative_structure_region'] = (x-4,y-3,65,28)
    # NEW固定跨越卡片左边；卡内姓名黄色不代表角标，左侧14像素必须无黄。
    if text=='' and evidence['edge_yellow_pixels']==0 and uncovered:
        evidence.update(negative_verified=True,reason='complete_uncovered_card_edges_verified')
        return False,evidence
    evidence['reason']='no_positive_new_evidence_or_complete_uncovered_edges'
    return None,evidence
