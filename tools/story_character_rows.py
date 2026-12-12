"""动态角色话数目录读取；不把NEW、白底或标题当作免费/开播许可。"""
from dataclasses import dataclass
import math
import re
from pathlib import Path
from PIL import Image
try:
 from .story_catalog_ocr import line_text,normalized
 from .story_character_navigate import _row_fill
 from .story_submit import StorySubmitError
except ImportError:
 from story_catalog_ocr import line_text,normalized
 from story_character_navigate import _row_fill
 from story_submit import StorySubmitError

HEADER=(10,5,220,55)
BODY=(15,460,690,570)
BACK=(40,1055,90,55)
BOOKMARK=(560,1055,130,55)

@dataclass(frozen=True)
class CharacterEpisodeRow:
 character: str
 episode: int
 title: str | None
 unlocked: bool | None
 unread: bool | None
 number_box: dict
 title_blocks: tuple
 new_blocks: tuple
 issues: tuple[str,...]
 @property
 def target(self):
  return None if self.title is None else f'{self.character}/第{self.episode}話/{self.title}'
 @property
 def needs_confirmation(self):
  return not self.issues and self.unlocked is True and self.unread is True

@dataclass(frozen=True)
class CharacterEpisodeCatalog:
 character: str
 frame: str
 rows: tuple[CharacterEpisodeRow,...]
 issues: tuple[str,...]
 # 一帧不是完整遍历，候选不是已核免费故事。
 traversal_complete: bool = False
 free_semantics_confirmed: bool = False
 can_start: bool = False

def _box(block):
 b=block.get('box');score=block.get('score')
 if (type(b) not in (tuple,list) or len(b)!=4 or
     any(type(v) not in (int,float) or not math.isfinite(v) for v in b)
     or b[2]<=0 or b[3]<=0 or type(score) not in (int,float)
     or not math.isfinite(score) or not 0<=score<=1):
  raise StorySubmitError('角色目录OCR框或置信度非法')
 return b

def _inside(block,roi):
 x,y,w,h=_box(block);rx,ry,rw,rh=roi
 return rx<=x and ry<=y and x+w<=rx+rw and y+h<=ry+rh

def read_episode_rows(image,blocks,*,character,frame):
 """调用方先核同帧页首角色与返回/书签；无静态话数表或全开放提示偏移。"""
 if type(character) is not str or not character.strip() or normalized(character)!=character:
  raise StorySubmitError('角色身份须为本次目录已核规范名称')
 if image.size!=(720,1280) or type(blocks) not in (tuple,list):
  raise StorySubmitError('角色目录尺寸或OCR列表非法')
 image=image.convert('RGB');body=[];issues=[]
 for b in blocks:
  if type(b) is not dict or type(b.get('text')) is not str:
   raise StorySubmitError('角色目录OCR字段非法')
  _box(b)
  if b['text'].strip():
   if not _inside(b,BODY):raise StorySubmitError('正文OCR框越出已核滚动区域')
   body.append(b)
 anchors=[]
 for b in body:
  text=normalized(b['text']);x,y,w,h=b['box']
  if not (245<=x<=285):continue
  match=re.fullmatch(r'第([1-9][0-9]{0,2})[話话]',text)
  if match:
   if b['score']<.9:
    issues.append('low_confidence_episode');continue
   anchors.append((int(match[1]),b))
  elif text.startswith('第') and ('話' in text or '话' in text):
   issues.append('unparsed_episode')
 if not anchors:issues.append('no_complete_episode_anchor')
 anchors.sort(key=lambda v:v[1]['box'][1]);counts={}
 for num,_ in anchors:counts[num]=counts.get(num,0)+1
 rows=[]
 for num,anchor in anchors:
  x,y,w,h=anchor['box'];cy=y+h/2;row_issues=[]
  if counts[num]!=1:row_issues.append('duplicate_episode')
  if any(other is not anchor and abs((other['box'][1]+other['box'][3]/2)-cy)<110 for _,other in anchors):
   row_issues.append('overlapping_rows')
  title_roi=(247,cy+37,430,56)
  if title_roi[1]+title_roi[3]>BODY[1]+BODY[3]:
   row_issues.append('clipped_title');titles=()
  else:
   # Include intersecting fragments so clipped/truncated titles cannot be silently discarded.
   titles=tuple(b for b in body if b is not anchor and b['box'][0]>=240
      and cy+37<=b['box'][1]+b['box'][3]/2<=cy+93)
  title=None
  try:
   title=line_text(titles,title_roi)
   if not title:raise ValueError('empty')
  except ValueError:row_issues.append('title_unverified');title=None
  marker_roi=(20,cy-46,90,45)
  markers=tuple(b for b in body if b['box'][0]<110 and cy-46<=b['box'][1]<cy)
  unread=None
  if markers:
   try:
    if line_text(markers,marker_roi)=='NEW':unread=True
    else:row_issues.append('unread_marker_unknown')
   except ValueError:row_issues.append('unread_marker_unverified')
  # Absence of OCR NEW is unknown, never proof of read/completed.
  unlocked=_row_fill(image,round(cy))
  if unlocked is None:row_issues.append('unlock_fill_unknown')
  rows.append(CharacterEpisodeRow(character,num,title,unlocked,unread,anchor,titles,markers,tuple(row_issues)))
 return CharacterEpisodeCatalog(character,str(frame),tuple(rows),tuple(issues))

def read_character_episode_catalog(frame,*,character,ocr_saved_frame):
 """所有读取来自同一保存帧；角色名由前面的新角色列表绑定。"""
 name=normalized(character)
 def text(roi):return line_text(ocr_saved_frame(str(frame),roi,scale=4),roi)
 if text(HEADER)!=name or text(BACK)!='返回' or text(BOOKMARK)!='書籤設定':
  raise StorySubmitError('角色话数目录页首/返回/书签不符')
 blocks=ocr_saved_frame(str(frame),BODY,scale=3)
 with Image.open(frame) as image:
  return read_episode_rows(image,blocks,character=name,frame=frame)
