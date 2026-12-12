"""NEW 模式实机入口：主页/每日挑战→自动选NEW→选人→单票比赛。"""
import json
import time
from pathlib import Path
from uuid import uuid4
from task_click_chain import run_click_chain
from daily_race_plan import NeedsReview
from daily_race_entry_ocr import read_daily_hub_listing
from daily_race_content import read_hub_tickets
from legend_catalog_ocr import read_legend_list_page
from legend_new_select import select_new_legend
from legend_selected_run import run_selected_legend
from train_start import is_home_screen

def run_new_legend(nav,directory,*,guard,wait_ready,restart_home):
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    selection_path=directory/"selection.json"
    race_path=directory/"race"/"race.json"
    if race_path.exists():
        result=json.loads(race_path.read_text(encoding="utf8"))
        if result.get("status")=="completed" and result.get("tickets_after")==0:
            return result
    def shot(label):
        if guard() is False:raise NeedsReview("传奇执行门禁拒绝")
        wait_ready();p=str(directory/(label+"-"+uuid4().hex+".png"))
        if nav.shot(p) is not True:raise NeedsReview("传奇入口截图失败")
        return p
    def check(page):
        p=shot(page)
        try:
            if page=="home":return is_home_screen(nav.ocr_saved_frame(p,(0,0,720,1280),scale=1))
            if page=="race":
                from daily_race_entry_ocr import read_race_hub_entry
                read_race_hub_entry(p,ocr_saved_frame=nav.ocr_saved_frame)
            elif page=="hub":read_daily_hub_listing(p,ocr_saved_frame=nav.ocr_saved_frame)
            elif page=="list":read_legend_list_page(p,ocr_saved_frame=nav.ocr_saved_frame)
            else:raise NeedsReview("未知传奇入口页")
            return True
        except ValueError:return False
    def chain(name,start,segments):
        result=run_click_chain(nav,task_id=name,start_check=lambda:check(start),segments=segments,
            checkpoint=check,recover=lambda *_:time.sleep(3),restart_home=restart_home,
            journal=directory/(name+".json"),guard=guard,wait_ready=wait_ready)
        if result["status"]!="completed":raise NeedsReview("传奇导航未完成")
    if not selection_path.exists():
        p=shot("entry")
        from daily_race_vision import identify
        page=identify(p)["sid"]
        if is_home_screen(nav.ocr_saved_frame(p,(0,0,720,1280),scale=1)):
            chain("home-to-hub","home",[
                ("race",[(520,1225,5)],"race"),("hub",[(201,1082,3)],"hub")])
            page="daily_hub"
        elif page=="race_hub":
            chain("race-to-hub","race",[("hub",[(201,1082,3)],"hub")]);page="daily_hub"
        if page=="daily_hub":
            p=shot("tickets");read_daily_hub_listing(p,ocr_saved_frame=nav.ocr_saved_frame)
            blocks=nav.ocr_saved_frame(p,(560,820,80,40),scale=4)
            if any(b.get("score",0)<.9 for b in blocks if b.get("text","").strip()):
                raise NeedsReview("传奇余票不清楚")
            if read_hub_tickets(blocks,"legend")==0:return {"status":"exhausted","tickets_after":0}
            chain("hub-to-list","hub",[("list",[(507,1000,4)],"list")])
        elif page!="legend_list":raise NeedsReview("传奇NEW入口页面未知")
    selection=select_new_legend(nav,directory/"select",journal=selection_path,
        guard=guard,wait_ready=wait_ready,restart_home=restart_home)
    return run_selected_legend(nav,directory/"race",selection=selection,
        guard=guard,wait_ready=wait_ready,restart_home=restart_home)
