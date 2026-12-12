"""从赛场选择查看选项及人员，默认停在人员页；确认页不开始。"""
from pathlib import Path
from dataclasses import asdict
import uuid
try:
    from .tour_catalog_ocr import VENUE_NAMES, exact
    from .tour_setup_ocr import (read_option, read_roster, read_confirmation_listing,
                                 _VERIFIED_CATALOG_TITLES, VERIFIED_VENUES)
except ImportError:
    from tour_catalog_ocr import VENUE_NAMES, exact
    from tour_setup_ocr import (read_option, read_roster, read_confirmation_listing,
                                _VERIFIED_CATALOG_TITLES, VERIFIED_VENUES)


class TourSetupNavigation:
    def __init__(self,nav,directory,venue="sapporo",*,stop_at="roster"):
        for index,(name,venue_id) in enumerate(VENUE_NAMES.items()):
            if venue==venue_id:break
        else:raise ValueError(f"未知巡演场地ID：{venue!r}")
        titles=[title for title in _VERIFIED_CATALOG_TITLES if title.startswith('【'+name+'】')]
        if not titles:
            raise ValueError(f"{name}选项尚未取证")
        if venue not in VERIFIED_VENUES:
            # 只读查看不改状态，未取证场地照走：让缺证场地能挣到选项页证据。
            print(f"{name}活动名尚未取证，表内只有猜的 {titles[0]}；本帧不符即在选项页报选项标题未取证")
        if stop_at not in ("roster","confirmation"):raise ValueError("未知巡演观察停止点")
        self.venue,self.venue_name=venue,name
        self.venue_roi=(195+335*(index%2),670+145*(index//2),135,50)
        self.stop_at=stop_at
        self.nav,self.directory=nav,Path(directory)
        self.expected=None
        self.option=None
        self.option_frame=None
        self.roster=None
        self.roster_frame=None
        self.observation=None

    def advance_once(self):
        if self.observation is not None:return self.stop_at+"_ready"
        self.directory.mkdir(parents=True,exist_ok=True)
        frame=str(self.directory/(uuid.uuid4().hex+".png"))
        if self.nav.shot(frame) is not True:raise ValueError("巡演截图失败")
        read=self.nav.ocr_saved_frame
        header=read(frame,(5,5,220,50),scale=3)
        if exact(header,"選擇賽場"):
            if self.expected is None:
                hits=exact(read(frame,self.venue_roi,scale=3),self.venue_name)
                if len(hits)!=1:raise ValueError(f"{self.venue_name}入口未准确读取")
                self.expected="detail"
                self.nav.tap_box(hits[0],f"查看{self.venue_name}选项",wait=2)
                return "detail"
            if self.expected!="detail":raise ValueError("未离开场地页，不重放继续")
            if len(exact(read(frame,(310,155,105,65),scale=3),self.venue_name.removesuffix('賽場')))!=1:
                raise ValueError("未核实当前场地详情，不重复选择")
            hits=exact(read(frame,(300,1050,130,65),scale=3),"繼續",.95)
            if len(hits)!=1:raise ValueError("场地继续按钮未核实")
            self.expected="option"
            self.nav.tap_box(hits[0],"只查看巡演选项",wait=3)
            return "option"
        if exact(header,"選擇巡演"):
            if self.expected!="option":raise ValueError("缺少原场地选择上下文，不重放")
            option=read_option(frame,ocr_saved_frame=read)
            if option.venue_id!=self.venue:raise ValueError("选项场地与指定场地不一致")
            self.option=option
            self.option_frame=frame
            hits=exact(read(frame,(240,1045,260,70),scale=3),"前往選擇賽馬娘",.95)
            if len(hits)!=1:raise ValueError("前往选择赛马娘按钮未核实")
            self.expected="roster"
            self.nav.tap_box(hits[0],"只查看人员设置",wait=3)
            return "roster"
        if exact(header,"選擇參加的賽馬娘"):
            if self.expected!="roster":raise ValueError("缺少原选项上下文；可单独只读人员页")
            self.roster=read_roster(frame,ocr_saved_frame=read)
            self.roster_frame=frame
            if self.stop_at=="confirmation":
                if (self.roster.selected_count,self.roster.displayed_capacity)!=(5,5):
                    raise ValueError("未读到已取证5/5布局，不推进人员页")
                hits=exact(read(frame,(275,1035,180,90),scale=3),"繼續")
                if len(hits)!=1:raise ValueError("人员页继续按钮未核实")
                self.expected="confirmation"
                self.nav.tap_box(hits[0],"只查看开始确认，不开始",wait=3)
                return "confirmation"
            self.observation={"option":asdict(self.option),"roster":asdict(self.roster),
                "option_evidence":self.option_frame,"roster_evidence":self.roster_frame,
                "evidence":frame,"started":False,"selection_modified":False}
            return "roster_ready"
        if exact(header,"巡演開始確認"):
            if self.expected!="confirmation" or self.option is None or self.roster is None:
                raise ValueError("缺少原巡演选项或人员上下文；只能单独读取确认页")
            listing=read_confirmation_listing(frame,ocr_saved_frame=read)
            if (listing.venue_id,listing.title)!=(self.option.venue_id,self.option.title):
                raise ValueError("开始确认页与原选项不一致")
            self.observation={"option":asdict(self.option),"roster":asdict(self.roster),
                "confirmation":asdict(listing),"option_evidence":self.option_frame,
                "roster_evidence":self.roster_frame,"evidence":frame,"started":False,
                "selection_modified":False,"character_ids_verified":False,
                "no_spend_verified":False,"batch_action_verified":False}
            return "confirmation_ready"
        return "waiting"
