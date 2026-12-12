import math
import unicodedata
from PIL import Image

if __package__:
    from .legend_catalog_layout import read_legend_card_boxes
else:
    from legend_catalog_layout import read_legend_card_boxes

_PROFILES = {
    '勝利獎券': (((27,27),(28,58),(90,43),(86,13)),
              ((41,56),(43,83),(103,67),(98,39))),
    '伏特加': (((28,41),(33,81),(122,59),(118,26)),),
}
_RECT_PROFILES = {'特別週': (36,17,118,65)}


def read_legend_adapted_name(frame, card_box, *, expected_name, recognize_image):
    if expected_name not in _PROFILES and expected_name not in _RECT_PROFILES:
        raise ValueError(f'传奇姓名尚未取证：{expected_name!r}')
    layout = read_legend_card_boxes(frame)
    if tuple(card_box) not in [tuple(c['box']) for c in layout['cards']]:
        raise ValueError('传奇姓名不在同帧完整卡框中')
    x,y,_,_ = card_box
    evidence = []
    with Image.open(frame) as source:
        image = source.convert('RGB')
        if expected_name in _RECT_PROFILES:
            dx,dy,width,height = _RECT_PROFILES[expected_name]
            left,top = x+dx,y+dy
            crop = image.crop((left,top,left+width,top+height)).resize(
                (width*4,height*4),Image.Resampling.LANCZOS)
            blocks = recognize_image(crop,only_rec=False)
            if len(blocks) != 1 or not .9 <= blocks[0]['score'] <= 1:
                raise ValueError(f'传奇姓名矩形OCR未核实：{blocks!r}')
            evidence.append({'roi':(left,top,width,height),'scale':4,'blocks':blocks})
        else:
            for relative in _PROFILES[expected_name]:
                ul,ll,lr,ur = tuple((x+px,y+py) for px,py in relative)
                width = round(max(math.dist(ul,ur),math.dist(ll,lr)))
                height = round(max(math.dist(ul,ll),math.dist(ur,lr)))
                crop = image.transform((width*4,height*4),Image.Transform.QUAD,
                                       ul+ll+lr+ur,Image.Resampling.BICUBIC)
                blocks = recognize_image(crop, only_rec=True)
                if len(blocks) != 1 or not .9 <= blocks[0]['score'] <= 1:
                    raise ValueError(f'传奇姓名矫正后OCR未核实：{blocks!r}')
                evidence.append({'quad':(ul,ll,lr,ur),'scale':4,'blocks':blocks})
    name = ''.join(e['blocks'][0]['text'] for e in evidence)
    if name != expected_name:
        raise ValueError(f'传奇姓名读到{name!r}，期望{expected_name!r}')
    return {'name':name,'card_box':tuple(card_box),'name_status':'verified',
            'evidence':evidence,'stable_key_verified':False,'selectable':None}


def _is_han(character):
    return character == '〇' or unicodedata.name(character, '').startswith(
        ('CJK UNIFIED IDEOGRAPH-', 'CJK COMPATIBILITY IDEOGRAPH-')
    )


def _name_block_order(block):
    x, y, _, height = block['box']
    return y + height / 2, x


def read_legend_card_names(frame, *, recognize_image):
    layout = read_legend_card_boxes(frame)
    cards = []
    with Image.open(frame) as source:
        image = source.convert('RGB')
        for card in layout['cards']:
            x, y, _, _ = card['box']
            left, top = x + 26, y + 8
            width, height = 120, 76
            crop = image.crop((left, top, left + width, top + height)).resize(
                (width * 4, height * 4), Image.Resampling.LANCZOS
            )
            blocks = recognize_image(crop, only_rec=False)
            name_blocks = [block for block in blocks if any(map(_is_han, block['text']))]
            name = None
            if len(name_blocks) in (1, 2) and all(
                all(map(_is_han, block['text'])) and .9 <= block['score'] <= 1
                for block in name_blocks
            ):
                ordered = sorted(name_blocks, key=_name_block_order)
                name = ''.join(block['text'] for block in ordered)
            cards.append({
                'row': card['row'],
                'column': card['column'],
                'box': card['box'],
                'name': name,
                'name_status': 'observed' if name is not None else 'unknown',
                'roi': (left, top, width, height),
                'blocks': blocks,
            })
    return {
        'status': 'observed_names',
        'cards': cards,
        'scan_complete': False,
        'stable_targets_verified': False,
        'can_submit': False,
    }
