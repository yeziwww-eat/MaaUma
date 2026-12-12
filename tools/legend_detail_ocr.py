from dataclasses import dataclass
from PIL import Image
if __package__:
    from .daily_race_entry_ocr import _modal_guard
    from .story_catalog_ocr import line_text
else:
    from daily_race_entry_ocr import _modal_guard
    from story_catalog_ocr import line_text

_REGIONS=(
    ('header',(10,8,200,40),4,('每日傳奇競賽',)),
    ('back',(30,1050,100,60),4,('返回',)),
    ('tickets',(600,0,100,45),3,('0/1','1/1')),
    ('race_summary',(80,345,310,50),4,()),
    ('difficulty',(70,719,150,24),4,('HARD',)),
)
@dataclass(frozen=True)
class LegendDetail:
    tickets:int
    race_summary:str
    difficulty:str
    evidence:dict
    back_box:tuple


def read_legend_detail(frame,*,ocr_saved_frame):
    with Image.open(frame) as image:
        if image.size!=(720,1280):
            raise ValueError(f'传奇详情帧尺寸为{image.size}，要求720×1280')
        image.load()
    _modal_guard(frame,ocr_saved_frame)
    evidence={}
    for field,roi,scale,expected in _REGIONS:
        blocks=tuple(ocr_saved_frame(frame,roi,scale=scale))
        text=line_text(blocks,roi)
        if not text or (expected and text not in expected):
            raise ValueError(f'传奇详情{field}未核实：{text!r}')
        visible=tuple(dict(b,box=tuple(b['box'])) for b in blocks if b.get('text','').strip())
        if field.endswith('back') and len(visible)!=1:
            raise ValueError('传奇详情返回不是唯一明确文字框')
        evidence[field]={'roi':roi,'scale':scale,'text':text,'blocks':visible}
    return LegendDetail(int(evidence['tickets']['text'][0]),evidence['race_summary']['text'],
                        evidence['difficulty']['text'],evidence,evidence['back']['blocks'][0]['box'])
