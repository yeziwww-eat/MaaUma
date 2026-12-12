"""动态话数→通用播放确认→取消，持久绑定原角色/话数/标题；没有开播能力。"""
from pathlib import Path
from dataclasses import asdict
from uuid import uuid4
import json,time
try:
 from .story_catalog_ocr import read_story_page,REGIONS,line_text,normalized
 from .story_character_rows import read_character_episode_catalog
 from .story_submit import StorySubmitError
 from .task_click_chain import _write_journal
except ImportError:
 from story_catalog_ocr import read_story_page,REGIONS,line_text,normalized
 from story_character_rows import read_character_episode_catalog
 from story_submit import StorySubmitError
 from task_click_chain import _write_journal

class CharacterEpisodePreview:
 def __init__(self,nav,directory,*,character,episode,title,guard,journal):
  if (not callable(guard) or type(character) is not str or not character.strip()
      or type(title) is not str or not title.strip() or type(episode) is not int or not 1<=episode<=999):
   raise StorySubmitError('动态角色话数目标或设备门禁缺失')
  self.nav,self.directory,self.guard=nav,Path(directory),guard
  self.journal=Path(journal)
  identity=dict(character=normalized(character),episode=episode,title=normalized(title))
  try:self.state=json.loads(self.journal.read_text(encoding='utf8'))
  except FileNotFoundError:self.state=dict(identity=identity,phase='new',actions=[],can_start=False,free_semantics_confirmed=False)
  if (self.state.get('identity')!=identity or self.state.get('phase') not in
      ('new','selecting','confirmed','cancelling','cancelled')):
   raise StorySubmitError('动态话数日志身份或阶段不符')
 def ready(self):
  if self.guard() is False:raise StorySubmitError('角色话数设备门禁拒绝')
 def save(self):
  self.journal.parent.mkdir(parents=True,exist_ok=True)
  _write_journal(self.journal,self.state)
 def shot(self,label):
  self.ready();self.directory.mkdir(parents=True,exist_ok=True)
  p=self.directory/(label+'-'+uuid4().hex+'.png')
  started=time.monotonic()
  if self.nav.shot(str(p)) is not True:raise StorySubmitError('动态话数新截图失败')
  full=self.nav.ocr_saved_frame(str(p),(0,0,720,1280),scale=1)
  if self.nav.spend_guard(full)[0]!='ok' or self.nav.gem_screen(full):
   raise StorySubmitError('动态话数资源闸未通过')
  return p,started
 def row(self,p):
  identity=self.state['identity']
  c=read_character_episode_catalog(p,character=identity['character'],ocr_saved_frame=self.nav.ocr_saved_frame)
  if c.issues:raise StorySubmitError('话数目录存在未核实字段')
  rows=[r for r in c.rows if r.episode==identity['episode']]
  if len(rows)!=1 or rows[0].title!=identity['title'] or not rows[0].needs_confirmation:
   raise StorySubmitError('原话数/标题/开放/NEW不符，不选择其他话')
  return rows[0]
 def confirm(self,p):
  if read_story_page(str(p),ocr_saved_frame=self.nav.ocr_saved_frame).page!='story_play_confirm':
   raise StorySubmitError('原选话后未核实播放确认，不重放选话')
 def inspect(self):
  if self.state['phase'] in ('cancelling','cancelled'):
   raise StorySubmitError('原预览已取消或取消未决，不重开')
  if self.state['phase']=='new':
   p,started=self.shot('episode');row=self.row(p)
   self.ready()
   if time.monotonic()-started>=30:raise StorySubmitError('动态话数原帧过期')
   self.state.update(phase='selecting',row=asdict(row),episode_frame=str(p))
   self.state['actions'].append(dict(kind='select_episode',frame=str(p),box=row.number_box))
   self.save();self.ready()
   if time.monotonic()-started>=30:raise StorySubmitError('选话意图后原帧过期')
   self.nav.tap_box(row.number_box,'打开动态话数播放确认（不开播）',wait=2)
  p,_=self.shot('confirmation');self.confirm(p)
  self.state.update(phase='confirmed',confirmation_frame=str(p))
  self.state['actions'][0]['observed_after']=str(p);self.save()
  return dict(identity=self.state['identity'],episode_frame=self.state['episode_frame'],
              confirmation_frame=str(p),can_start=False,free_semantics_confirmed=False)
 def cancel(self):
  if self.state['phase']=='cancelled':return dict(status='cancelled',can_start=False)
  if self.state['phase'] not in ('confirmed','cancelling'):
   raise StorySubmitError('没有已核实的原话数确认')
  if self.state['phase']=='confirmed':
   p,started=self.shot('cancel-before');self.confirm(p)
   roi=REGIONS['cancel'];blocks=self.nav.ocr_saved_frame(str(p),roi,scale=4)
   if line_text(blocks,roi)!='取消' or len([b for b in blocks if b['text'].strip()])!=1:
    raise StorySubmitError('取消按钮未唯一核实')
   box=next(b for b in blocks if b['text'].strip())
   self.ready()
   if time.monotonic()-started>=30:raise StorySubmitError('取消前证据过期')
   self.state['phase']='cancelling';self.state['actions'].append(dict(kind='cancel',frame=str(p),box=box));self.save()
   self.ready()
   if time.monotonic()-started>=30:raise StorySubmitError('取消意图后证据过期')
   self.nav.tap_box(box,'取消动态话数预览（不开播）',wait=2)
  # 取消未知结果只读原目录，不重复点取消。
  p,_=self.shot('returned');row=self.row(p)
  self.state.update(phase='cancelled',returned_row=asdict(row),returned_frame=str(p))
  self.state['actions'][-1]['observed_after']=str(p);self.save()
  return dict(status='cancelled',can_start=False)
