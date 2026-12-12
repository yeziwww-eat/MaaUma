"""已取证活动选项、人员页文字；不提供开始、无消费或人员名单凭证。

活动名按场地固定，完整标题形如「【<场地>】<活动名>」。14 个场地里只有前五条
在仓内有实机取证，活动名不可按「迷你慶典/迷你演唱會/粉絲見面會」的搭配外推；
其余九条在仓内找不到任何完整标题字样，一律按「迷你慶典」补，逐条标未取证。
全 14 条都在 _VERIFIED_CATALOG_TITLES 里（读选项、选场地要全表核对标题）；
「取没取证」另由 VERIFIED_VENUES 区分：据此选项页可降级继续，正式准备流程才拒。
逐条取证来源（相对工作区根；候选树未随附 _debug）：
  札幌賽場 迷你慶典   _debug/tour-due-observation-20261209/report.json 大厅槽位全文
  盛岡賽場 迷你演唱會 _debug/tour-morioka-start-intent-dispatch-audit-20261209/start-confirmation-ocr.json
  函館賽場 粉絲見面會 _debug/readonly-observations/tour-original-successor-*/maa-log/maafw.log
  新潟賽場 迷你慶典   _debug/story-new-20261208-live/events.jsonl 同帧大厅槽位全文
  福島賽場 迷你演唱會 _debug/tour-fukushima-live-prepare-20261208/parent.stdout.log 选项页与确认页
"""
from dataclasses import dataclass
import re
try:
    from .tour_catalog_ocr import VENUE_NAMES, normalized, require_heading, exact
except ImportError:
    from tour_catalog_ocr import VENUE_NAMES, normalized, require_heading, exact


_ACTIVITY_BY_VENUE = {
    '札幌賽場': ('迷你慶典', True),
    '函館賽場': ('粉絲見面會', True),
    '盛岡賽場': ('迷你演唱會', True),
    '新潟賽場': ('迷你慶典', True),
    '福島賽場': ('迷你演唱會', True),
    '中山賽場': ('迷你慶典', False),  # 未取证
    '東京賽場': ('迷你慶典', False),  # 未取证
    '船橋賽場': ('迷你慶典', False),  # 未取证
    '大井賽場': ('迷你慶典', False),  # 未取证
    '川崎賽場': ('迷你慶典', False),  # 未取证
    '中京賽場': ('迷你慶典', False),  # 未取证
    '京都賽場': ('迷你慶典', False),  # 未取证
    '阪神賽場': ('迷你慶典', False),  # 未取证
    '小倉賽場': ('迷你慶典', False),  # 未取证
}
# 全 14 场地；VENUE_NAMES 缺项会在导入期 KeyError，不静默留空。
_VERIFIED_CATALOG_TITLES = frozenset(f'【{name}】{_ACTIVITY_BY_VENUE[name][0]}'
                                    for name in VENUE_NAMES)
# 有实机取证的场地；其余场地的活动名是猜的，只能按猜的标题核对。
VERIFIED_VENUES = frozenset(VENUE_NAMES[name] for name in VENUE_NAMES
                            if _ACTIVITY_BY_VENUE[name][1])
UNVERIFIED_VENUES = frozenset(VENUE_NAMES[name] for name in VENUE_NAMES
                              if not _ACTIVITY_BY_VENUE[name][1])
# 准备流程要多份凭证，只走已取证场地。
PREPARABLE_VENUES = VERIFIED_VENUES


def _title_venue_id(title):
    match = re.fullmatch(r'【([^【】]+)】.+',title)
    if match is None or match[1] not in VENUE_NAMES or title not in _VERIFIED_CATALOG_TITLES:
        raise ValueError(f'巡演完整活动标题尚未取证：{title!r}')
    venue_id = VENUE_NAMES[match[1]]
    if venue_id in UNVERIFIED_VENUES:
        # 该场地活动名是猜的：与猜测相符只说明猜对，不升级为已取证。
        print(f'{match[1]}活动名未取证，只有按「{_ACTIVITY_BY_VENUE[match[1]][0]}」猜的标题；本帧与猜测相符：{title}')
    return venue_id


def _one(blocks):
    good=[b for b in blocks if b.get("text", "").strip()]
    if len(good)!=1 or good[0].get("score",0)<.9:
        raise ValueError("巡演详情文字未准确读取")
    return normalized(good[0]["text"])


@dataclass(frozen=True)
class TourOptionListing:
    venue_id: str
    title: str
    duration_seconds: int


def read_option(frame,*,ocr_saved_frame):
    read=ocr_saved_frame
    require_heading(read(frame,(5,5,125,50),scale=3),"選擇巡演")
    title=_one(read(frame,(240,355,300,50),scale=4))
    venue_id=_title_venue_id(title)
    text=_one(read(frame,(580,625,110,55),scale=4))
    match=re.fullmatch(r"([1-9][0-9]?)小時",text)
    if match is None:raise ValueError("巡演时长未准确读取")
    return TourOptionListing(venue_id,title,int(match.group(1))*3600)


@dataclass(frozen=True)
class TourRosterListing:
    selected_count: int | None
    displayed_capacity: int | None
    affinity_sort_label: bool
    ascending_verified: bool
    duplicate_candidate_marker: bool | None
    # 没有角色ID、亲密度数值或可用性，不能用于开始确认。


def _count(blocks,*,allow_zero):
    good=[b for b in blocks if b.get("text", "").strip()]
    if len(good)!=1 or good[0].get("score",0)<.9:
        return None
    text=normalized(good[0]["text"])
    pattern=r"(?:0|[1-9][0-9]?)" if allow_zero else r"[1-9][0-9]?"
    return int(text) if re.fullmatch(pattern,text) else None


def read_roster(frame,*,ocr_saved_frame):
    read=ocr_saved_frame
    require_heading(read(frame,(5,5,220,50),scale=3),"選擇參加的賽馬娘")
    # 数字与斜杠分开读取；绝不把515猜为5/5。
    selected=_count(read(frame,(174,891,30,38),scale=4),allow_zero=True)
    capacity=_count(read(frame,(214,891,30,38),scale=4),allow_zero=False)
    if selected is None or capacity is None or selected>capacity:
        selected,capacity=None,None
    sort=read(frame,(405,880,90,50),scale=4)
    ascending=read(frame,(601,894,50,31),scale=3)
    warning=read(frame,(300,470,135,50),scale=4)
    # 该ROI位于候选卡片，不能证明已选角色重复或不可开始。
    duplicate=any(normalized(b.get("text","")).lstrip("!")=="賽馬娘重複"
                  and b.get("score",0)>=.9 for b in warning)
    return TourRosterListing(selected,capacity,bool(exact(sort,"親密度")),
                             bool(exact(ascending,"升序")),True if duplicate else None)


@dataclass(frozen=True)
class TourConfirmationListing:
    venue_id: str
    title: str
    # 仅当前单场页面身份；没有角色ID、无消费或批次原子动作证明。


def read_confirmation_listing(frame,*,ocr_saved_frame):
    read=ocr_saved_frame
    require_heading(read(frame,(5,5,170,50),scale=3),"巡演開始確認")
    title=_one(read(frame,(235,460,295,55),scale=3))
    venue_id=_title_venue_id(title)
    prompt=_one(read(frame,(215,991,300,49),scale=3))
    if prompt not in ("要以此內容開始巡演嗎?","要以此内容開始巡演嗎?"):
        raise ValueError("巡演开始询问文字未核实")
    start=_one(read(frame,(300,1050,100,60),scale=3))
    if start not in ("開始","開始!"):
        raise ValueError("巡演开始控件未准确读取")
    require_heading(read(frame,(30,1050,110,60),scale=3),"返回")
    return TourConfirmationListing(venue_id,title)
