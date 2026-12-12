"""角色列表中的动态姓名绑定；开入口不授予故事免费/未读/播放权限。"""
from dataclasses import dataclass
from PIL import Image
try:
 from .story_catalog_ocr import normalized,line_text
 from .story_character_rows import HEADER,BODY,BACK,_box,_inside
 from .story_character_navigate import _row_fill
 from .story_submit import StorySubmitError
except ImportError:
 from story_catalog_ocr import normalized,line_text
 from story_character_rows import HEADER,BODY,BACK,_box,_inside
 from story_character_navigate import _row_fill
 from story_submit import StorySubmitError

@dataclass(frozen=True)
class CharacterCard:
 character: str
 name_box: dict
 available: bool | None
 issues: tuple[str,...]
@dataclass(frozen=True)
class CharacterCards:
 frame: str
 cards: tuple[CharacterCard,...]
 issues: tuple[str,...]
 traversal_complete: bool = False

def read_character_cards(frame,*,ocr_saved_frame):
 head=ocr_saved_frame(str(frame),HEADER,scale=4)
 back=ocr_saved_frame(str(frame),BACK,scale=4)
 if line_text(head,HEADER)!='賽馬娘故事' or line_text(back,BACK)!='返回':
  raise StorySubmitError('角色列表页首/返回未核实')
 blocks=ocr_saved_frame(str(frame),BODY,scale=3)
 names=[];issues=[]
 for b in blocks:
  if type(b) is not dict or type(b.get('text')) is not str:
   raise StorySubmitError('角色列表OCR结构非法')
  _box(b)
  if not b['text'].strip():continue
  if not _inside(b,BODY):raise StorySubmitError('角色列表正文框越界')
  x,y,w,h=b['box'];name=normalized(b['text'])
  if not (245<=x<=275 and 480<=y and y+h<=1010):continue
  if b['score']<.9:issues.append('low_confidence_character');continue
  if not name or name in ('NEW','開放數') or name.startswith('第'):continue
  names.append((name,b))
 counts={}
 for name,_ in names:counts[name]=counts.get(name,0)+1
 cards=[]
 with Image.open(frame) as image:
  if image.size!=(720,1280):raise StorySubmitError('角色列表尺寸不符')
  image=image.convert('RGB')
  for name,b in names:
   row_issues=[]
   if counts[name]!=1:row_issues.append('duplicate_character')
   cy=b['box'][1]+b['box'][3]/2
   if any(other is not b and abs(other['box'][1]+other['box'][3]/2-cy)<110 for _,other in names):
    row_issues.append('overlapping_cards')
   available=_row_fill(image,round(cy))
   if available is None:row_issues.append('card_fill_unknown')
   cards.append(CharacterCard(name,b,available,tuple(row_issues)))
 if not cards:issues.append('no_verified_character_card')
 return CharacterCards(str(frame),tuple(sorted(cards,key=lambda c:c.name_box['box'][1])),tuple(issues))
