"""唯一父Engine的当日三票研究适配；原业务日志先落盘，父许可再核身份与证据。"""
import json
import re
import time
from pathlib import Path
from datetime import datetime, timezone
from bounded_catalog_session import CatalogSession, sha
from daily_race_plan import (FIRST_CARD_POINT, SELECTION_DECIDE_POINT, SETTLEMENT_RETURN_POINT,
                             game_day)
from race_character_filter import (APPLY_INTENT_POINT, FILTER_CELLS, FILTER_INTENT_POINT,
                                   SETTINGS_INTENT_POINT)
from story_catalog_ocr import line_text

def validate_request(path):
    path=Path(path).resolve()
    value=json.loads(path.read_text(encoding="utf8"))
    if (value.get("schema")!="daily-current-research/1"
        or not re.fullmatch("[0-9a-f]{32}",value.get("request_id",""))
        or value.get("day")!=game_day(datetime.now(timezone.utc))
        or value.get("race")!="moonlight" or value.get("difficulty")!="extreme"
        or value.get("free_tickets")!=3 or value.get("authorized") is not True
        or value.get("new_request_not_recovery") is not True
        or not value.get("authorization_reference") or not value.get("sources")):
        raise ValueError("独立当日免费票请求不符")
    for record in value["sources"]:
        if sha(record["path"])!=record["sha256"]:raise ValueError("请求来源已变化")
    return value

class NormalDetailRequest:
    """目录观察专用请求。与允许参赛的三票请求走不同的动作检查。"""
    def __init__(self, path, catalog):
        self.path = Path(path).resolve()
        self.catalog = Path(catalog).resolve()

    def read(self):
        from daily_catalog_checkpoint import read_requested_catalog
        _, request, _, _, _ = read_requested_catalog(
            self.path, self.catalog, now=datetime.now(timezone.utc))
        if (request.get("schema"), request.get("phase"), request.get("difficulty")) != (
                "daily-navigation-request/1", "navigation", "normal"):
            raise ValueError("目录观察要求当日月光赏 NORMAL 导航请求")
        return request


class NormalExperimentContract(NormalDetailRequest):
    """Separate request type for the bounded NORMAL experiment."""


class NormalSuccessorRequest(NormalDetailRequest):
    """只续已观察到详情的原导航。保存帧的取得时间与请求身份来自父级回执。"""
    def __init__(self, path, catalog, report):
        super().__init__(path, catalog)
        request = super().read()
        report = Path(report).resolve()
        run = report.parent
        if (report.name != "result.json" or run.parent != self.path.parent / request["operation_id"]
                or not re.fullmatch("[0-9a-f]{32}", run.name)):
            raise ValueError("详情回执不属于原导航")
        intent = self.path.parent / "normal-select-intent.json"
        result = json.loads(report.read_bytes())
        source = json.loads(intent.read_bytes())
        if (result.get("selection") != source or result.get("status") != "observed"
                or result.get("can_submit") is not False
                or (result.get("race"), result.get("difficulty")) != ("moonlight", "normal")
                or source.get("request_id") != request["operation_id"]
                or source.get("page") != "moonlight_bottom" or source["block"]["text"] != "NORMAL"):
            raise ValueError("原请求缺少已核 NORMAL 点选及详情回执")
        detail = run / "selected-detail.png"
        card = Path(source["frame"]).resolve()
        if (Path(result["frame"]).resolve() != detail or card.parent != run
                or not re.fullmatch(r"catalog-[0-2]\.png", card.name)):
            raise ValueError("原详情或票数帧路径不符")
        events_file = run / "events.jsonl"
        events = [json.loads(line) for line in events_file.read_bytes().splitlines()]
        def capture(path, digest):
            hits = [i for i, e in enumerate(events) if e["event"] == "frame"
                    and e["path"] == str(path) and e["sha256"] == digest]
            if len(hits) != 1:
                raise ValueError("缺少唯一父级截图回执")
            return hits[0]
        start = capture(card, source["frame_sha256"])
        end = capture(detail, result["frame_sha256"])
        x, y, w, h = source["block"]["box"]
        expected = dict(key="normal-detail", kind="click", args=[round(x+w/2), round(y+h/2)],
                        frame_sha=source["frame_sha256"], request_id=request["operation_id"])
        segment = events[start+1:end]
        actions = [e for e in segment if "action" in e]
        if ([e["event"] for e in actions] != ["input_intent", "input_permit", "native_input_started",
                                              "native_input_receipt", "input_returned"]
                or any(e["action"] != expected for e in actions) or actions[3].get("succeeded") is not True
                or any(e["event"] == "frame" and Path(e["path"]).name != "loading.png" for e in segment)
                or any("action" in e for e in events[end+1:])):
            raise ValueError("原 NORMAL 选择到详情的输入链不符")
        self.ticket_at = datetime.fromisoformat(events[start]["captured_at"])
        if self.ticket_at.tzinfo is None or game_day(self.ticket_at) != request["day"]:
            raise ValueError("原票数帧游戏日不符")
        self.ticket_frame = card
        self.sources = {intent: sha(intent), report: sha(report), events_file: sha(events_file),
                        card: source["frame_sha256"], detail: result["frame_sha256"]}

    def read(self):
        request = super().read()
        if any(sha(path) != digest for path, digest in self.sources.items()):
            raise ValueError("原 NORMAL 观察证据已变化")
        return request

class DailySession(CatalogSession):
    def __init__(self,engine,directory,guard,request):
        super().__init__(engine,directory,guard)
        from daily_normal_preview import NormalPreviewRequest

        self.normal_experiment = request if isinstance(request, NormalExperimentContract) else None
        self.normal_preview = (isinstance(request, NormalPreviewRequest)
                               or (self.normal_experiment is not None and request.preview_enabled))
        self.normal_successor = isinstance(request, NormalSuccessorRequest)
        if self.normal_experiment is not None:
            self.final_dispatch_check = self._final_experiment_check
        elif self.normal_preview:
            self.final_dispatch_check = self._final_preview_check
        elif self.normal_successor:
            self.final_dispatch_check = self._final_normal_entry_check
        if self.normal_preview and request.previous is not None:
            self.issued.add("normal-entry")  # Proven by the previous session's native receipt.
        self.normal_hub_report = request.hub_report if self.normal_preview else None
        if self.normal_hub_report is not None:
            self.issued.update(("home-race", "race-daily"))
        self.normal_detail = isinstance(request, NormalDetailRequest)
        self.request_path = request.path if self.normal_detail else Path(request).resolve()
        self.read_request = request.read if self.normal_detail else lambda: validate_request(self.request_path)
        self.request = self.read_request()
        self.request_sha = sha(self.request_path)
        self.job_id = "daily-" + self.request["operation_id" if self.normal_detail else "request_id"]
        self.latest=None
        self.latest_at=None
        self.latest_sha=None
    def shot(self,value):
        path=self.path(value)
        business=path.name!="loading.png"
        if business:
            self.guard();self.engine._wait_loading_ready()
        result=super().shot(path)
        if business:
            self.latest=path;self.latest_at=time.monotonic();self.latest_sha=sha(path)
            blocks=self.ocr_saved_frame(path,(0,0,720,1280),scale=1)
            from nav_lib import gem_screen
            if gem_screen(blocks):raise RuntimeError("宝石消费提示停止")
            text="".join(b["text"] for b in blocks)
            if any(w in text for w in ("繼續競賽","繼續挑戰","日期已變更","是否繼續")):
                raise RuntimeError("未知旧局/日切提示停止")
        return result
    @property
    def route(self):
        return self.directory/"execution"/self.request["day"]/self.request["request_id"]
    def read(self,path):
        return json.loads(self.path(path).read_text(encoding="utf8"))
    def navigation(self):
        s=self.read(self.route/"navigation.json")
        if (s["identity"],s["day"],s["difficulty"])!=("daily:"+self.request["request_id"],self.request["day"],"extreme"):
            raise RuntimeError("导航原请求不符")
        r=self.read(self.route.parent/"request.json")
        if r["operation_id"]!=self.request["request_id"]:raise RuntimeError("原导航身份变化")
        return s
    def batch(self,phase):
        s=self.read(self.directory/"daily.json")["run"]
        if ((s["operation_id"],s["day"],s["race"],s["difficulty"],s["tickets_before"],s["target_count"],s["phase"])
            !=(self.request["request_id"],self.request["day"],"moonlight","extreme",3,3,phase)):
            raise RuntimeError("原批次意图不符")
        return s
    def chain(self,path,segment):
        s=self.read(path)
        if s.get("status")!="intent" or s.get("segment")!=segment:
            raise RuntimeError("固定段原意图缺失")
        return s
    def revalidate_dispatch(self):
        self.guard()
        if (sha(self.request_path)!=self.request_sha or
            self.read_request()!=self.request or
            self.latest is None or time.monotonic()-self.latest_at>30 or
            sha(self.latest)!=self.latest_sha):
            raise RuntimeError("派发前原请求/帧时效复核失败")

    def _validate_successor_action(self, action):
        from daily_catalog_checkpoint import read_normal_entry
        if (self.issued or self.inputs or action["key"] != "normal-entry" or action["kind"] != "click"
                or action.get("frame_sha") != self.latest_sha
                or action.get("request_id") != self.request["operation_id"]):
            raise RuntimeError("NORMAL 后继观察仅允许一次详情入口")
        _, block = read_normal_entry(self.latest, self.ocr_saved_frame)
        x, y, w, h = block["box"]
        if action["args"] != [round(x+w/2), round(y+h/2)]:
            raise RuntimeError("NORMAL 详情入口原框不符")
        # 详情入口仅打开候选页。票数和扣费由最终确认弹窗独立核验。
        self.revalidate_dispatch()
        intent = self.request_path.parent / self.request["operation_id"] / "normal-entry-intent.json"
        with intent.open("x", encoding="utf8") as f:
            json.dump(dict(action=action, detail=str(self.latest), block=block), f, ensure_ascii=False)
        self.issued.add("normal-entry")

    def _final_normal_entry_check(self, action, before_input):
        # Engine 在持有原租约、确认加载许可的 native 线程上调用。
        intent = self.request_path.parent / self.request["operation_id"] / "normal-entry-intent.json"
        if (before_input is not None or self.issued != {"normal-entry"} or self.inputs
                or json.loads(intent.read_bytes())["action"] != action
                or action["frame_sha"] != self.latest_sha):
            raise RuntimeError("NORMAL 入口派发意图变化或已尝试")
        self.revalidate_dispatch()
        return True

    def read_preview_selection(self, *, require_candidate=False):
        from daily_normal_preview import selection_page
        from race_character_filter import verify_first_candidate

        blocks = self.ocr_saved_frame(self.latest, (0,0,720,1280), scale=1)
        if (not selection_page(self.ocr_saved_frame, self.latest, blocks)
                or (require_candidate and not verify_first_candidate(self.latest, blocks))):
            raise RuntimeError("月光賞 NORMAL 同赛事候选未核实")

    def _validate_preview(self, action):
        from daily_normal_preview import preview_point

        self.revalidate_dispatch()
        key = action["key"]
        if (self.inputs >= 18 or key in self.issued or action["frame_sha"] != self.latest_sha
                or action["request_id"] != self.request["operation_id"]):
            raise RuntimeError("NORMAL 输入预算、身份或新帧不符")
        kind, args = preview_point(self, key)
        if (kind, args) != (action["kind"], action["args"]):
            raise RuntimeError("NORMAL 输入不属于当前核实控件")
        self.revalidate_dispatch()
        self.preview_intent = action.copy()
        self._dispatch_consumed = False  # Each unique, newly validated action has one native permit.
        self.issued.add(key)

    def _final_experiment_check(self, action, before_input):
        if action["key"].startswith("experiment:"):
            return self.normal_experiment.final_check(action, before_input)
        if not self.normal_preview:
            raise RuntimeError("实验未启用预览输入")
        return self._final_preview_check(action, before_input)

    def _final_preview_check(self, action, before_input):
        if (before_input is not None or getattr(self, "preview_intent", None) != action
                or action["frame_sha"] != self.latest_sha):
            raise RuntimeError("NORMAL 最终派发意图不符")
        self.revalidate_dispatch()
        self.preview_intent = None
        return True

    def validate_action(self,a):
        if self.engine.stop_flag.is_set():raise RuntimeError("停止后拒绝输入")
        if self.normal_experiment is not None and (not self.normal_preview or a["key"].startswith("experiment:")):
            self.normal_experiment.validate_action(self, a)
            return
        if self.normal_preview:
            self._validate_preview(a)
            return
        if self.normal_successor:
            self.revalidate_dispatch()
            self._validate_successor_action(a)
            return
        if self.normal_detail:
            self.revalidate_dispatch()
            self._validate_normal_action(a)
            return
        if sha(self.request_path)!=self.request_sha or validate_request(self.request_path)!=self.request:
            raise RuntimeError("请求变化")
        if self.inputs>=24 or a["key"] in self.issued:raise RuntimeError("输入预算或防重拒绝")
        if self.latest is None or time.monotonic()-self.latest_at>30 or sha(self.latest)!=self.latest_sha:
            raise RuntimeError("新帧证据过期/变化")
        if a.get("frame_sha")!=self.latest_sha or a.get("request_id")!=self.request["request_id"] or a["kind"]!="click":
            raise RuntimeError("父许可请求或证据不匹配")
        key=a["key"];point=a["args"]
        if key.startswith("ocr:"):
            self._validate_ocr(key[4:],a)
        elif key.startswith("filter:"):
            s=self.read(self.route/"runner-filter/filter.json")
            if s["request_identity"]!="daily:"+self.request["request_id"] or not s["actions"]:
                raise RuntimeError("筛选原请求缺失")
            last=s["actions"][-1]
            if s["phase"]!=last["phase"] or point!=last["point"]:raise RuntimeError("筛选意图不符")
            phase=s["phase"]
            fixed={"settings_intent":SETTINGS_INTENT_POINT,"filter_intent":FILTER_INTENT_POINT,
                   "apply_intent":APPLY_INTENT_POINT}
            if phase=="toggle_intent":
                label=s["pending"]["label"]
                if key!="filter:toggle:"+label or tuple(point)!=FILTER_CELLS[label]:
                    raise RuntimeError("筛选切换不符")
            elif key!="filter:"+phase or tuple(point)!=fixed.get(phase):
                raise RuntimeError("筛选固定入口不符")
            if phase=="filter_intent" and "filter:settings_intent" not in self.issued:
                raise RuntimeError("未打开本次设置")
        elif key.startswith("selection:"):
            s=self.navigation()
            chain=self.chain(self.route/"selection-chain.json","first-runner-and-decide")
            if (chain["task_id"]!="daily:"+self.request["request_id"] or
                s["selection_intent"] is not True or s["expected_page"]!="daily_batch_confirm"):
                raise RuntimeError("选人意图不符")
            if key=="selection:first":
                if tuple(point)!=FIRST_CARD_POINT:raise RuntimeError("首卡坐标不符")
            elif key=="selection:decide":
                if (tuple(point)!=SELECTION_DECIDE_POINT
                        or "selection:first" not in self.issued):raise RuntimeError("决定顺序不符")
            else:raise RuntimeError("选人动作未知")
        elif key.startswith("return:"):
            self.batch("result_saved")
            from daily_settlement_return import read_return,validate_binding
            state=self.read(self.directory/"execution"/("settlement-controls-"+self.request["request_id"])/"intent.json")
            binding=state["return_chain"];validate_binding(binding,self.request["request_id"])
            chain=read_return(self.directory/"execution"/binding["journal"],binding["task_id"])
            if chain["status"]!="intent" or tuple(point)!=SETTLEMENT_RETURN_POINT or key not in ("return:0","return:1"):
                raise RuntimeError("双返回原日志不符")
            if key=="return:1" and "return:0" not in self.issued:raise RuntimeError("双返回顺序不符")
        else:raise RuntimeError("非受支持每日输入")
        self.issued.add(key)
    def _validate_normal_action(self, action):
        from daily_catalog_checkpoint import locate_difficulty_card
        if "normal-detail" in self.issued or action["key"] in self.issued:
            raise RuntimeError("NORMAL 目录操作已派发")
        if (action.get("request_id") != self.request["operation_id"]
                or action.get("frame_sha") != self.latest_sha):
            raise RuntimeError("NORMAL 目录请求或截图变化")
        page, block = locate_difficulty_card(self.latest, "NORMAL", self.ocr_saved_frame)
        if block is None and page == "moonlight_top" and len(self.issued) < 2:
            expected = ("scroll-" + str(len(self.issued)+1), "swipe", [650,970,650,650,600])
        elif block is not None and page == "moonlight_bottom":
            x, y, w, h = block["box"]
            expected = ("normal-detail", "click", [round(x+w/2), round(y+h/2)])
        else:
            raise RuntimeError("目录观察已达边界")
        if (action["key"], action["kind"], action["args"]) != expected:
            raise RuntimeError("仅允许已核目录滚动或 NORMAL 原框")
        self.issued.add(action["key"])

    def normal_input(self, key, *args):
        if not self.normal_detail:
            raise RuntimeError("缺少 NORMAL 目录观察请求")
        return self.engine._catalog_input(self, dict(key=key,
            kind="swipe" if key.startswith(("scroll-", "candidate-top-")) else "click", args=list(args),
            request_id=self.request["operation_id"], frame_sha=self.latest_sha))

    def _validate_ocr(self,control,a):
        from daily_race_entry_ocr import DAILY_LABEL,MOON_LABEL
        from daily_race_control_ocr import CONTROLS,SETTLEMENT_CONTROLS
        if control in ("daily-events","moonlight"):
            roi,label=(DAILY_LABEL,"每日競賽") if control=="daily-events" else (MOON_LABEL,"月光賞")
            expected="daily_events" if control=="daily-events" else "daily_difficulties"
            if self.navigation()["expected_page"]!=expected:raise RuntimeError("目录后继意图不符")
        elif control in ("extreme","entry"):
            _,roi,label=CONTROLS[control]
            expected="daily_entry" if control=="extreme" else "daily_selection"
            if self.navigation()["expected_page"]!=expected:raise RuntimeError("赛前后继意图不符")
        elif control=="submit":
            self.batch("submitting")
            _,roi,label=CONTROLS[control]
        elif control in ("summary_close","sale_cancel","events_back"):
            self.batch("result_saved")
            _,roi,label=SETTLEMENT_CONTROLS[control]
            s=self.read(self.directory/"execution"/("settlement-controls-"+self.request["request_id"])/"intent.json")
            if not s["controls"] or s["controls"][-1]!=control:raise RuntimeError("赛后原意图不符")
        else:raise RuntimeError("不支持OCR控制")
        b=a["block"];x,y,w,h=b["box"];rx,ry,rw,rh=roi
        if (line_text([b],roi)!=label or b["score"]<.9 or
            not (rx<=x<x+w<=rx+rw and ry<=y<y+h<=ry+rh)
            or a["args"]!=[round(x+w/2),round(y+h/2)]):
            raise RuntimeError("原OCR文字框/坐标不符")
    def tap(self,x,y,wait=2):
        point=[x,y]
        if self.normal_preview:
            state = self.read(self.directory / "runner-filter/filter.json")
            key = "filter:" + state["phase"]
            if state["phase"] == "toggle_intent":
                key += ":" + state["pending"]["label"]
            return self.normal_input(key, *point)
        if tuple(point) in (SETTINGS_INTENT_POINT,FILTER_INTENT_POINT,APPLY_INTENT_POINT,
                            *FILTER_CELLS.values()):
            state=self.read(self.route/"runner-filter/filter.json")
            key="filter:"+state["phase"]
            if state["phase"]=="toggle_intent":key="filter:toggle:"+state["pending"]["label"]
        elif tuple(point)==FIRST_CARD_POINT:key="selection:first"
        elif tuple(point)==SELECTION_DECIDE_POINT:key="selection:decide"
        elif tuple(point)==SETTLEMENT_RETURN_POINT:key="return:"+str(sum(k.startswith("return:") for k in self.issued))
        else:raise RuntimeError("未支持固定输入")
        return self._send(key,point)
    def tap_box(self,block,*,why,wait=2,input_window=None):
        if why=="每日竞赛OCR入口":key="daily-events"
        elif why=="月光赏OCR入口":key="moonlight"
        elif why=="原批次最终参赛OCR控制":key="submit"
        elif why.startswith("每日竞赛OCR控制:") or why.startswith("每日赛后OCR控制:"):key=why.split(":")[-1]
        else:raise RuntimeError("未支持OCR输入意图")
        if (key == "submit") != (input_window is not None):
            raise RuntimeError("最终参赛输入必须绑定原证据期限")
        x,y,w,h=block["box"]
        return self._send("ocr:"+key,[round(x+w/2),round(y+h/2)],block,
                          input_window=input_window)

    def _send(self,key,point,block=None,*,input_window=None):
        action = dict(key=key,kind="click",args=point,block=block,
                      request_id=self.request["request_id"],frame_sha=self.latest_sha,frame=str(self.latest))
        if input_window is None:
            self.engine._catalog_input(self, action)
            return True

        from task_input_gate import require_input_window

        if hasattr(self, "final_dispatch_check"):
            raise RuntimeError("当前会话的派发合同不允许 EXTREME 三票提交")

        def check(final_action, before_input):
            if (final_action is not action or before_input is not None or key not in self.issued
                    or action["frame_sha"] != self.latest_sha or action["frame"] != str(self.latest)):
                raise RuntimeError("最终参赛派发意图不符")
            self.batch("submitting")
            self.revalidate_dispatch()
            require_input_window(*input_window)
            return True

        # 最终检查须在原生队列放行后运行，排队可能耗尽原帧期限。
        self.final_dispatch_check = check
        try:
            self.engine._catalog_input(self, action)
        finally:
            del self.final_dispatch_check
        return True
