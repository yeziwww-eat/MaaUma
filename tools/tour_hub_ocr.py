import re

if __package__:
    from .tour_catalog_ocr import normalized
else:
    from tour_catalog_ocr import normalized

BANNERS = ((40, 580, 205, 65), (40, 725, 205, 65), (40, 870, 205, 65))
BODY = (0, 400, 720, 650)
# Heading bands follow the actual card title baselines, independently of timer bands.
TITLE_ROWS = ((530, 680), (680, 830), (830, 980))
TIMERS = ((440,600,170,42),(440,745,170,42),(440,890,170,42))


def _timer_line(blocks, roi):
    if not blocks:
        return []
    blocks=sorted(blocks,key=lambda b:b['box'][0])
    left,top,width,height=roi
    if any(b['score']<.9 or not(left<=b['box'][0]<b['box'][0]+b['box'][2]<=left+width
            and top<=b['box'][1]<b['box'][1]+b['box'][3]<=top+height) for b in blocks):
        raise ValueError('计时窗文字低于0.9或越界')
    if len(blocks)==1:
        text=normalized(blocks[0]['text'])
    elif len(blocks)==2:
        a,b=blocks;x,y,w,h=a['box'];bx,by,bw,bh=b['box']
        if normalized(a['text'])!='還有' or not(0<=bx-(x+w)<=16) or abs(y+h/2-by-bh/2)>6:
            raise ValueError('计时窗两块不是同一基线的相邻還有与数字')
        text='還有'+normalized(b['text'])
    else:
        raise ValueError('计时窗不是完整一行或已取证相邻两块')
    if re.fullmatch(r'還有[0-9]{1,6}:[0-5][0-9]:[0-5][0-9]',text) is None:
        raise ValueError(f'计时窗不是严格還有H:MM:SS：{text!r}')
    x=min(b['box'][0] for b in blocks);y=min(b['box'][1] for b in blocks)
    right=max(b['box'][0]+b['box'][2] for b in blocks);bottom=max(b['box'][1]+b['box'][3] for b in blocks)
    return [dict(text=text,score=min(b['score'] for b in blocks),box=[x,y,right-x,bottom-y],source_blocks=blocks)]


def read_hub_body(frame, *, ocr_saved_frame):
    blocks = ocr_saved_frame(frame, BODY, scale=3)
    result = []
    for block in blocks:
        x, y, w, h = block['box']
        timer = '還有' in block['text'] or re.search(r'[0-9]:[0-9]',block['text'])
        if timer and any(top<=y+h/2<top+height for left,top,width,height in TIMERS):
            continue
        if not any(left <= x+w/2 < left+width and top <= y+h/2 < top+height
                   for left, top, width, height in (*BANNERS,*TIMERS)):
            result.append(block)
    for roi in BANNERS:
        result.extend(ocr_saved_frame(frame, roi, scale=4))
    for roi in TIMERS:
        left,top,width,height=roi
        prefix=(left,top,44,height)
        digits=(left+44,top,width-44,height)
        blocks=ocr_saved_frame(frame,prefix,scale=4)+ocr_saved_frame(frame,digits,scale=4)
        result.extend(_timer_line(blocks,roi))
    return result
