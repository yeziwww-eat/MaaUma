"""Engine子任务的目录采集薄适配；无CLI，不启动服务或开放生产功能。"""
import json
import os
from datetime import datetime, timezone
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from daily_race_plan import NeedsReview, game_day
from daily_device_source import read_device_source
from task_input_gate import wait_ready as parent_wait_ready
from task_click_chain import _write_journal
from legend_catalog_capture import capture_legend_catalog
from legend_catalog_scroll import GESTURE

ENV_KEYS=("MAAUMA_LOADING_URL","MAAUMA_LOADING_KEY","MAAUMA_LOADING_ADDRESS",
          "MAAUMA_LOADING_PARENT_RECOVERY")


def _permit_environment():
    env={key:os.environ.get(key) for key in ENV_KEYS}
    try:
        u=urlsplit(env["MAAUMA_LOADING_URL"] or "")
        loopback=u.hostname=="localhost" or ip_address(u.hostname).is_loopback
        valid=(u.scheme=="http" and loopback and u.port and u.path=="/api/loading/permit"
               and not u.query and not u.fragment and not u.username and not u.password)
    except (ValueError,TypeError):
        valid=False
    if (not valid or not env["MAAUMA_LOADING_KEY"] or not env["MAAUMA_LOADING_ADDRESS"]
            or env["MAAUMA_LOADING_PARENT_RECOVERY"]!="1"):
        raise NeedsReview("目录采集缺少本机父Engine许可和绑定地址")
    return env


def _paused(settings):
    tasks=settings.get("tasks") if type(settings) is dict else None
    features=[t for t in tasks if type(t) is dict and t.get("runner_kind")=="feature"] if type(tasks) is list else []
    if (type(settings) is not dict or settings.get("scheduler_enabled") is not False
            or len(features)!=5 or any(t.get("enabled") is not False or t.get("inflight") for t in features)):
        raise NeedsReview("目录研究要求调度暂停且五项功能关闭")


def _source(value,address):
    if (type(value) is not dict or set(value)!={"instance","package","address"}
            or type(value["instance"]) is not int or value["instance"]!=1
            or type(value["package"]) is not str or not value["package"].strip()
            or value["address"]!=address):
        raise NeedsReview("实时来源与父绑定设备不符")
    return value


def _claim(path,request):
    path.parent.mkdir(parents=True,exist_ok=True)
    try:
        with path.open("x",encoding="utf8") as stream:
            json.dump(request,stream,ensure_ascii=False,indent=2)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        if json.loads(path.read_text(encoding="utf8"))!=request:
            raise NeedsReview("原采集研究请求归属变化")


class CaptureNavigation:
    """能力限于采集，派发记录独立于可恢复子日志。"""
    def __init__(self,nav,ready,root,request):
        self.nav,self.ready,self.root,self.request=nav,ready,Path(root).resolve(),request

    def _path(self,path):
        path=Path(path).resolve()
        if not path.is_relative_to(self.root/"capture"):
            raise NeedsReview("目录取证路径越界")
        return path

    def shot(self,path):
        self.ready()
        target=self._path(path)
        if target.exists():
            raise NeedsReview("目录截图不能覆盖旧证据")
        return self.nav.shot(str(target))

    def ocr_saved_frame(self,path,roi,*,scale):
        self.ready()
        target=self._path(path)
        if not target.is_file():
            raise NeedsReview("目录OCR原帧不存在")
        return self.nav.ocr_saved_frame(str(target),roi,scale=scale)

    def swipe(self,x1,y1,x2,y2,ms):
        self.ready()
        if [x1,y1,x2,y2,ms]!=GESTURE:
            raise NeedsReview("目录研究不允许其他手势")
        session=json.loads((self.root/"capture/capture.json").read_text(encoding="utf8"))
        if (session.get("status")!="scrolling" or session.get("request_id")!=self.request["request_id"]
                or session.get("source_identity")!=self.request["source_identity"]):
            raise NeedsReview("滚动缺少原父采集状态")
        index=len(session["steps"])
        if not 0<=index<self.request["max_steps"]:
            raise NeedsReview("滚动超出研究预算")
        child=self.root/"capture"/("step-%03d"%index)/"scroll.json"
        intent=json.loads(child.read_text(encoding="utf8"))
        if (intent.get("status")!="intent" or intent.get("request_id")!=self.request["request_id"]+":scroll:%03d"%index
                or intent.get("source_identity")!=self.request["source_identity"]
                or intent.get("gesture")!=GESTURE or intent.get("game_day")!=self.request["game_day"]):
            raise NeedsReview("滚动缺少原子步骤意图")
        frame=self._path(intent["before"]["frame"])
        if sha256(frame.read_bytes()).hexdigest()!=intent["before"]["sha256"]:
            raise NeedsReview("滚动原取证被修改")
        destination=self.root/"dispatch"/("%03d.json"%index)
        destination.parent.mkdir(exist_ok=True)
        record=dict(request_id=self.request["request_id"],index=index,outcome="unknown",gesture=GESTURE)
        try:
            with destination.open("x",encoding="utf8") as stream:
                json.dump(record,stream)
                stream.flush();os.fsync(stream.fileno())
        except FileExistsError:
            raise NeedsReview("目录滚动已有派发记录，不重发") from None
        result=self.nav.swipe(x1,y1,x2,y2,ms=ms)
        record["outcome"]="returned" if result is not False else "unconfirmed"
        _write_journal(destination,record)
        if result is False:
            raise NeedsReview("目录滚动回执不明，不重发")
        return result


def run_catalog_research(nav,directory,*,request_id,expected_protected,read_protected,
                         read_settings,guard,read_current_source=read_device_source,
                         wait_ready=parent_wait_ready,clock=None,max_steps=40):
    """guard由持租约父任务提供；配置/JSON不能替代来源核验或设备所有权。"""
    if (type(request_id) is not str or not request_id.strip()
            or type(max_steps) is not int or not 1<=max_steps<=40
            or type(expected_protected) is not dict or not expected_protected
            or not all(callable(v) for v in (read_protected,read_settings,guard,read_current_source,wait_ready))):
        raise NeedsReview("目录研究缺少原请求、保护基线或父接口")
    root=Path(directory).resolve()
    path=root/"request.json"
    clock=clock or (lambda:datetime.now(timezone.utc))
    if path.exists():
        request=json.loads(path.read_text(encoding="utf8"))
        if (request.get("schema")!="legend_catalog_research/1" or request.get("request_id")!=request_id
                or request.get("protected")!=expected_protected or request.get("max_steps")!=max_steps
                or request.get("directory")!=str(root)):
            raise NeedsReview("目录研究只允许原身份和保护基线恢复")
        capture=root/"capture/capture.json"
        if capture.exists():
            state=json.loads(capture.read_text(encoding="utf8"))
            if state.get("status")=="captured":
                if (state.get("request_id")!=request_id or state.get("source_identity")!=request["source_identity"]):
                    raise NeedsReview("完成采集不属于原请求")
                return state
    else:
        if root.exists() and any(root.iterdir()):
            raise NeedsReview("研究目录已有证据但请求丢失，不重建")
        request=None
    env=_permit_environment()
    def parent_ready():
        if guard() is not True:
            raise NeedsReview("父Engine拒绝目录研究")
        if _permit_environment()!=env:
            raise NeedsReview("目录父许可发生变化")
    def local_ready():
        parent_ready()
        _paused(read_settings())
        if read_protected()!=expected_protected:
            raise NeedsReview("目录研究原保护文件变化")
        parent_ready()
    def base_ready():
        parent_ready()
        wait_ready()
        # 等待及来源查询都可能阻塞；返回后不得沿用之前的父许可或暂停状态。
        local_ready()
        actual=_source(read_current_source(),env["MAAUMA_LOADING_ADDRESS"])
        local_ready()
        return actual
    actual=base_ready()
    if request is None:
        identity=sha256(json.dumps(actual,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        request=dict(schema="legend_catalog_research/1",request_id=request_id,directory=str(root),
                     source=actual,source_identity=identity,game_day=game_day(clock()),
                     protected=expected_protected,max_steps=max_steps,historical_account_verified=False)
        _claim(path,request)
    def ready():
        actual=base_ready()
        if actual!=request["source"] or game_day(clock())!=request["game_day"]:
            raise NeedsReview("目录研究来源或游戏日变化")
        if json.loads(path.read_text(encoding="utf8"))!=request:
            raise NeedsReview("目录研究原请求变化")
        return True
    ready()
    wrapped=CaptureNavigation(nav,ready,root,request)
    return capture_legend_catalog(wrapped,root/"capture",request_id=request_id,
        source_identity=request["source_identity"],guard=ready,wait_ready=wait_ready,
        clock=clock,max_steps=max_steps)
