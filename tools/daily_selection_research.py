"""候选页到三票结果的受信研究薄入口；无CLI，不开放生产门禁。"""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import time

from daily_race_plan import (FIRST_CARD_POINT, SELECTION_DECIDE_POINT, SETTLEMENT_RETURN_POINT,
                             NeedsReview, game_day)
from daily_batch_plan import DailyBatchJournal
from daily_device_source import read_device_source
from daily_selection_handoff import SelectionHandoff, read_completed_selection
from daily_race_run import run_daily_race

ROOT=Path(__file__).resolve().parents[1]
OUTPUT=ROOT/"_research/feature-evidence/live401/daily-selection-execution"


def claim_request(directory, request):
    """一个固定研究单元只能绑定一个请求；终态/未知派发均不能换UUID。"""
    directory=Path(directory)
    directory.mkdir(parents=True,exist_ok=True)
    path=directory/"request.json"
    if path.exists():
        if json.loads(path.read_text(encoding="utf8"))!=request:
            raise NeedsReview("原研究请求存在，不重建或换身份")
        return
    if any(directory.iterdir()):
        raise NeedsReview("研究请求丢失且已有执行证据，不重建")
    try:
        with path.open("x",encoding="utf8") as stream:
            stream.write(json.dumps(request,ensure_ascii=False,indent=2)+"\n")
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        raise NeedsReview("研究请求被并发建立，停止核对") from None


class GuardedNavigation:
    """只包装实际链路需要的方法；父保护/设备身份每次调用重新核实。"""
    def __init__(self,nav,ready,directory):
        self._nav=nav
        self._ready=ready
        self._directory=Path(directory).resolve()

    def _path(self,path):
        if not Path(path).resolve().is_relative_to(self._directory):
            raise NeedsReview("研究证据路径越界")

    def shot(self,path):
        self._ready()
        self._path(path)
        return self._nav.shot(path)

    def ocr_saved_frame(self,path,roi,*,scale):
        self._ready()
        self._path(path)
        return self._nav.ocr_saved_frame(path,roi,scale=scale)

    def tap(self,x,y,wait=1.2):
        self._ready()
        if (x,y,wait) not in ((*FIRST_CARD_POINT,2),(*SELECTION_DECIDE_POINT,2),(*SETTLEMENT_RETURN_POINT,2)):
            raise NeedsReview("候选后研究不允许额外固定输入")
        return self._nav.tap(x,y,wait=wait)

    def tap_box(self,block,*,why,wait=2,input_window=None):
        self._ready()
        allowed={"原批次最终参赛OCR控制","每日赛后OCR控制:summary_close",
                 "每日赛后OCR控制:sale_cancel","每日赛后OCR控制:events_back"}
        if why not in allowed or wait!=2:
            raise NeedsReview("候选后研究不允许导航/筛选/重报名")
        if input_window is not None:
            return self._nav.tap_box(block,why=why,wait=wait,input_window=input_window)
        return self._nav.tap_box(block,why=why,wait=wait)


def run_selection_research(nav,*,request_id,approved_tickets,approval_id,
                          guard,wait_ready,read_protected,
                          read_current_device_source=read_device_source,
                          clock=None,sleep=time.sleep,max_observations=180):
    """父Engine持租约及唯一monitor；须明确三票消费授权，不能用D6不报名授权替代。
    再入永远使用OUTPUT的同一request/journal；提交未决绕过新catalog/交接读取。
    """
    if (type(request_id) is not str or not re.fullmatch("[0-9a-f]{32}",request_id)
        or type(approved_tickets) is not int or approved_tickets!=3
        or type(approval_id) is not str or not approval_id.strip()
        or not all(callable(x) for x in (guard,wait_ready,read_protected,read_current_device_source))):
        raise NeedsReview("研究缺新身份、明确三票授权或父保护接口")
    clock=clock or (lambda:datetime.now(timezone.utc))
    path=OUTPUT/"request.json"
    if path.exists():
        request=json.loads(path.read_text(encoding="utf8"))
        if (set(request)!={"schema","request_id","authorization","evidence"}
            or request["schema"]!="daily-selection-research/1"
            or request["request_id"]!=request_id
            or request["authorization"]!=dict(tickets=3,approval_id=approval_id)):
            raise NeedsReview("只允许恢复原研究身份及授权")
        evidence=request["evidence"]
    else:
        evidence=read_completed_selection()
        request=dict(schema="daily-selection-research/1",request_id=request_id,
                     authorization=dict(tickets=3,approval_id=approval_id),evidence=evidence)

    journal=DailyBatchJournal(OUTPUT/"daily.json")
    existing=journal.load()
    if existing is not None and existing.operation_id!=request_id:
        raise NeedsReview("研究账本不是原请求")
    # 已完成零截图/零设备；仍要求原请求和原operation身份。
    if existing is not None and existing.phase=="completed":
        return dict(status="completed",game_day=existing.day)

    def ready():
        result=guard()
        if result is not None and result is not True:
            raise NeedsReview("研究父准入拒绝")
        wait_ready()
        if read_protected()!=evidence["protected"]:
            raise NeedsReview("原九保护发生变化")
        if read_current_device_source()!=evidence["original_binding"]["device"]:
            raise NeedsReview("研究原设备身份不符")
        if game_day(clock())!=evidence["original_binding"]["day"]:
            raise NeedsReview("研究跨游戏日，保留账本不重放")
        if path.exists() and json.loads(path.read_text(encoding="utf8"))!=request:
            raise NeedsReview("研究请求变化")
    ready()
    claim_request(OUTPUT,request)
    handoff=SelectionHandoff(request_id,evidence,request["authorization"],ready)
    settings=lambda:dict(daily_race=dict(enabled=True,race="moonlight",difficulty="extreme"))
    return run_daily_race(GuardedNavigation(nav,ready,OUTPUT),journal,OUTPUT/"execution",
        read_settings=settings,clock=clock,sleep=sleep,max_observations=max_observations,
        read_current_device_source=read_current_device_source,selection_handoff=handoff)
