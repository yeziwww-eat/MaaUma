"""每日挑战→传奇列表只读导航；不选对手、不创建计划、不参赛。"""
import argparse
from pathlib import Path
import json
import os
from datetime import datetime, timezone
import time
import uuid
try:
    from . import task_input_gate
    from .daily_race_entry_ocr import read_legend_hub_entry
    from .daily_race_probe import scaled_roi_reader, CONTENT_REGIONS, require_paused_idle
    from .daily_race_content import read_hub_tickets
    from .daily_race_plan import NeedsReview, game_day
    from .daily_race_vision import identify
    from .legend_catalog_name import read_legend_card_names
    from .legend_catalog_layout import read_legend_card_boxes
    from .legend_catalog_ocr import SORT_REGION, BACK_REGION, read_legend_list_page, read_visible_legend_cells
except ImportError:
    import task_input_gate
    from daily_race_entry_ocr import read_legend_hub_entry
    from daily_race_probe import scaled_roi_reader, CONTENT_REGIONS, require_paused_idle
    from daily_race_content import read_hub_tickets
    from daily_race_plan import NeedsReview, game_day
    from daily_race_vision import identify
    from legend_catalog_name import read_legend_card_names
    from legend_catalog_layout import read_legend_card_boxes
    from legend_catalog_ocr import SORT_REGION, BACK_REGION, read_legend_list_page, read_visible_legend_cells


def read_legend_card_names_saved(frame, *, ocr_saved_frame):
    boxes = iter(read_legend_card_boxes(frame)['cards'])
    def recognize_image(image, only_rec):
        x,y,_,_ = next(boxes)['box']
        return ocr_saved_frame(frame,(x+26,y+8,120,76),scale=4)
    return read_legend_card_names(frame,recognize_image=recognize_image)


class LegendCatalogNavigation:
    def __init__(self,nav,directory,*,clock=None,include_visible_cells=False,inspect_only=False):
        if type(include_visible_cells) is not bool:
            raise NeedsReview("传奇可见文字开关必须明确")
        if type(inspect_only) is not bool:
            raise NeedsReview(f"inspect_only 必须为 bool，实际为 {inspect_only!r}")
        self.include_visible_cells = include_visible_cells
        self.inspect_only = inspect_only
        self.nav,self.directory = nav,Path(directory)
        self.clock = clock or (lambda:datetime.now(timezone.utc))
        self.day = game_day(self.clock())
        self.expected_page = None
        self.tickets = None
        self.observation = None
        self.exhausted = False

    def advance_once(self):
        if self.observation is not None:
            return "catalog_ready"
        if self.exhausted:
            return "exhausted"
        task_input_gate.wait_ready()
        if game_day(self.clock()) != self.day:
            raise NeedsReview("传奇目录观察已跨游戏日，停止不重发")
        self.directory.mkdir(parents=True,exist_ok=True)
        frame = str(self.directory/("legend_"+uuid.uuid4().hex+".png"))
        if self.nav.shot(frame) is not True:
            raise NeedsReview("传奇截图失败，不沿用原帧")
        page = identify(frame)["sid"]
        if page == "unknown":
            return "waiting"
        if self.expected_page is not None and page != self.expected_page:
            raise NeedsReview("未到预期传奇目录，不重发原入口")
        read = self.nav.ocr_saved_frame
        if page == "legend_list":
            try:
                visible = None
                if self.include_visible_cells:
                    visible = read_visible_legend_cells(frame,ocr_saved_frame=read,identify_page=identify)
                    visible['name_observation'] = read_legend_card_names_saved(
                        frame,ocr_saved_frame=read)
                else:
                    read_legend_list_page(frame,ocr_saved_frame=read)
            except ValueError as exc:
                raise NeedsReview("传奇列表文字不完整，保留现场") from exc
            self.observation = {"page":"legend_list","evidence":frame,
                "sort_label":"競賽新增順序","scan_complete":False,
                "stable_targets_verified":False,"can_submit":False,"runnable":False,
                "inspect_only":self.inspect_only,"tickets_at_entry":self.tickets,
                "plan_created":False,"selected":False}
            if visible is not None:
                self.observation.update(visible)
            return "catalog_ready"
        if page != "daily_hub":
            raise NeedsReview("仅从每日挑战或已核实传奇列表开始，不猜入口")
        try:
            block = read_legend_hub_entry(frame,ocr_saved_frame=read)
            self.tickets = read_hub_tickets(scaled_roi_reader(read)(frame,
                CONTENT_REGIONS["daily_hub"][1]),"legend")
        except ValueError as exc:
            raise NeedsReview("传奇入口或独立免费次数未核实，不点击") from exc
        if self.tickets == 0 and not self.inspect_only:
            self.exhausted = True
            return "exhausted"
        task_input_gate.wait_ready()
        self.expected_page = "legend_list"
        self.nav.tap_box(block,why="只查看每日传奇目录，不选择或参赛",wait=2)
        return "legend_list"


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inspect",action="store_true",help="只到传奇列表即停")
    parser.add_argument("--inspect-zero-ticket",action="store_true",help="允许零票时只读查看目录（须同时指定 --inspect）")
    parser.add_argument("--visible-cells",action="store_true",help="同时观察前三行名称片段和NEW；不选择卡片")
    args=parser.parse_args()
    if args.inspect_zero_ticket and not args.inspect:
        parser.error("--inspect-zero-ticket 必须与 --inspect 同时使用")
    if not args.inspect:
        parser.print_help();return 0
    for key in ("MAAUMA_LOADING_URL", "MAAUMA_LOADING_KEY"):
        if not os.environ.get(key):
            parser.error(f"须由 Engine 启动只读任务，缺少 {key}")
    try:
        from . import nav_lib
        from .webui.run_via_api import call
    except ImportError:
        import nav_lib
        from webui.run_via_api import call
    root=Path(__file__).resolve().parents[1]/"_research/feature-evidence/legend_catalog"
    route=LegendCatalogNavigation(nav_lib,root,include_visible_cells=args.visible_cells,
        inspect_only=args.inspect_zero_ticket)
    for _ in range(8):
        require_paused_idle(call("/api/state"))
        status=route.advance_once()
        if status in ("catalog_ready","exhausted"):
            print(json.dumps({"status":status,"observation":route.observation},ensure_ascii=False))
            return 0
        if status=="waiting":time.sleep(1)
    raise NeedsReview("传奇目录观察超时，不恢复或重复入口")


if __name__=="__main__":raise SystemExit(main())
