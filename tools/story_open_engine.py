"""P6 正式剧情默认入口：Scheduler→Engine→Story 同进程受限开播。

接线与指定姓名（`legend_name_engine`）同构，父许可与受限票据都不出这个 Python 进程：

    Scheduler._run_task("story") 旧逐话请求
      -> Engine.submit_story_open(binding, scheduler_permit, dispatch_lock)   # 原队列
      -> worker 的真队列分支 run_story_open_job
      -> StoryOpenSession（CatalogSession 子类）
      -> run_story_live(..., restricted=ParentOKDispatch(engine, session))
      -> 同一 Engine._catalog_input 派发槽：每个控件与开播 OK 都在同一个派发槽里做
         最终复核，复核只返回字面 True，原生坐标只来自本会话真正读过的那一帧。

顺序合同（本轮补强）：
1. 前置不动父槽：原请求、持久已核目标（同一 job/kind/target/revision）、免费与无消费、
   门禁、租约、控制器、调度父许可、加载前提（无别人的监控/MAA job/在跑脚本/目录会话）
   全部在写入 `_catalog_session`/启动监控/建目录之前核完。
2. 控件也有最终复核：不止 OK。`tap_box` 把动作、来源帧摘要与派发槽复核一起交给
   `_catalog_input`，复核在 `dispatch_lock`+`stop_lock` 内、原生 post 之前重读同一帧，
   要求该文字仍唯一落在已核控件框里；文字变了、框变了、帧变了、帧过期都拒绝。
3. 回执不猜：`accepted`/`native_count` 只记父槽真正接受过的原生派发（控件与 OK 走
   同一条 `dispatch` 记录路径），取消或异常都不会把它清零。
4. 收尾交回：本次 job 只关自己启动的监控与会话，租约与控制器仍归 worker；native 未
   确认退出时保留会话（worker 因此保留租约），不提前释放设备。

拒绝面（全部停在派发前、零原生点击）：缺原请求/队首身份、缺持久已核目标、目标未显式
免费或无消费、目标与原请求已不同一、门禁关闭、缺父 Engine 设备租约或控制器、缺调度
父许可、父槽已有其它占用、加载未确认退出、控件来源帧不在本会话或被改过。这里不接受
外部输入窗口，也没有子进程或独立 IPC 兜底：受限票据拿不到就是拒绝，不是换一条路点击。
"""
import json
import math
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from bounded_catalog_session import CatalogSession

try:
    from .story_confirm_dispatch import ParentOKDispatch, frame_digest, parent_slot
    from .story_live_binding import run_story_live
    from .story_queue import StoryQueue
    from .story_route import StoryRequest, verify_story_request
    from .story_submit import StorySubmitError
    from .story_verified_store import load_verified_story_target, verified_story_target_path
except ImportError:
    from story_confirm_dispatch import ParentOKDispatch, frame_digest, parent_slot
    from story_live_binding import run_story_live
    from story_queue import StoryQueue
    from story_route import StoryRequest, verify_story_request
    from story_submit import StorySubmitError
    from story_verified_store import load_verified_story_target, verified_story_target_path

BINDING_KEYS = ("queue_id", "job_id", "content_sha256")
OK_KEY = "story-open-ok"
# 非 OK 控件：文字 -> (动作键, 允许的动画间隔)。坐标只来自调用方在该帧上已核的控件框。
TAP_BOX_KEYS = {
    "無語音": ("story-novoice", (0.5,)),
    "菜單": ("story-player-menu", (1.5,)),
    "跳過": ("story-skip", (2.0,)),
    "關閉": ("story-reward-close", (2.0,)),
    "取消": ("story-continue-cancel", (1.5, 4.0)),
}
INPUT_BUDGET = 6
# 控件来源帧自本会话读帧起的有效期：派发拖过这段时间就重新取证，不拿旧帧点新画面。
CONTROL_FRAME_AGE = 20.0
# 同帧重读时框外留的像素余量，以及重读中心与已核控件中心的允许偏差。
CONTROL_BOX_PAD = 2
CONTROL_BOX_TOLERANCE = 3.0


def story_open_binding(value):
    """校验由调度持久化的原剧情身份；只接受原请求三字段，不从配置推断。"""
    if type(value) is not dict or set(value) != set(BINDING_KEYS):
        raise StorySubmitError("缺少有效的同进程开播原绑定")
    for key in BINDING_KEYS:
        if type(value[key]) is not str:
            raise StorySubmitError(f"同进程开播原绑定字段 {key} 必须是字符串")
    request = StoryRequest(**value).validate()
    return {key: getattr(request, key) for key in BINDING_KEYS}


def story_open_read_settings(path):
    """原调度设置读取器：每次派发前重读，读不到就拒绝而不是用默认值。"""
    def read():
        try:
            settings = json.loads(Path(path).read_text(encoding="utf8"))["settings"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StorySubmitError(f"剧情设置无法读取：{exc}") from exc
        if type(settings) is not dict:
            raise StorySubmitError("剧情设置结构不完整")
        return settings
    return read


class StoryOpenSession(CatalogSession):
    """只借用原 Engine 控制器与派发槽；一次开播只放行已核控件与唯一 OK。"""

    def __init__(self, engine, directory, guard, *, job_id, address, reader,
                 dispatch_lock, stop_lock):
        super().__init__(engine, directory, guard)
        self.job_id, self.address, self.reader = job_id, address, reader
        self.ctrl = engine.ctrl
        self.dispatch_lock, self.stop_lock = dispatch_lock, stop_lock
        self._armed = None
        self._recent = None          # 最近一次读帧：(解析路径, sha256)
        self._frames = {}            # 本会话真正读过的帧：路径 -> (sha256, 读帧时刻)
        self._digests = {}           # (mtime_ns, size) -> sha256，同帧多次OCR不重复哈希
        self.accepted = []           # 父槽已接受的原生派发（控件与OK同一路径）
        self._accepted_keys = set()
        self._accepted_lock = threading.Lock()

    # -- 读帧即留证：最终复核只能引用本会话真正读过的同一帧 --
    def _frame_digest(self, path):
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        cached = self._digests.get(path)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        digest = frame_digest(path)
        self._digests[path] = (stamp, digest)
        return digest

    def ocr_saved_frame(self, frame, roi, *, scale=1, only_rec=False):
        """只读本会话目录里的保存帧；读过的帧记下摘要与时刻供派发前复核。"""
        if only_rec:
            raise StorySubmitError("同进程开播只接受普通保存帧OCR")
        path = self.path(frame)
        with self._native_scope():
            digest = self._frame_digest(path)
            blocks = self.reader.ocr_saved_frame(frame, roi, scale=scale)
            if self._frame_digest(path) != digest:
                raise RuntimeError("OCR期间保存帧改变")
        self._frames[path] = (digest, time.monotonic())
        self._recent = (path, digest)
        return blocks

    def _frame_source(self, frame):
        """控件来源帧：只接受本会话读过、摘要仍一致的帧；未指定则用最近读的那张。"""
        if frame is None:
            if self._recent is None:
                raise StorySubmitError("剧情控件缺少同帧来源，禁止派发")
            return self._recent
        if type(frame) is not str:
            raise StorySubmitError("剧情控件源帧身份未核实")
        path = self.path(frame)
        remembered = self._frames.get(path)
        if remembered is None:
            raise StorySubmitError("剧情控件来源帧未经本会话读取，禁止派发")
        return path, remembered[0]

    def tap_box(self, box, why="", wait=1.2, *, input_window=None):
        """非OK控件也走父Engine唯一派发槽，并在派发槽里做与 OK 同款的最终复核。"""
        if input_window is not None:
            raise StorySubmitError("同进程开播不接受外部输入窗口")
        if type(box) is not dict or type(box.get("text")) is not str:
            raise StorySubmitError("剧情控件框未核实")
        text = box["text"].strip()
        spec = TAP_BOX_KEYS.get(text)
        if spec is None:
            raise StorySubmitError("剧情控件不在受限开播范围")
        key, waits = spec
        if type(wait) not in (int, float) or not math.isfinite(wait) or float(wait) not in waits:
            raise StorySubmitError("剧情控件动画间隔未核实")
        coords = box.get("box")
        if (type(coords) not in (list, tuple) or len(coords) != 4
                or any(type(value) not in (int, float) or not math.isfinite(value)
                       for value in coords)):
            raise StorySubmitError("剧情控件坐标未核实")
        left, top, width, height = (int(round(value)) for value in coords)
        if width <= 0 or height <= 0:
            raise StorySubmitError("剧情控件尺寸未核实")
        point = [left + width // 2, top + height // 2]
        if not (0 <= point[0] < 720 and 0 <= point[1] < 1280):
            raise StorySubmitError("剧情控件落点不在游戏画面内")
        path, digest = self._frame_source(box.get("frame"))
        action = {"key": key, "kind": "click", "args": point,
                  "frame": str(path), "sha256": digest}

        def check(dispatched, before_input):
            # 与 OK 同款：父槽 dispatch_lock+stop_lock 内、原生 post 之前复核。
            return self._verify_control(dispatched, action, text,
                                        (left, top, width, height), path, digest,
                                        before_input=before_input)

        slot = parent_slot(self.engine, self, owner=getattr(self.engine, "_catalog_owner", None),
                           monitor=getattr(self.engine, "_loading_monitor", None),
                           controller=self.ctrl)
        self._armed = action
        self.final_dispatch_check = check
        try:
            result = self.engine._catalog_input(self, action, before_input=slot, wait=wait)
        finally:
            self._armed = None
            vars(self).pop("final_dispatch_check", None)
        if result is not True:
            raise StorySubmitError("剧情控件原生派发未完成，保留原任务")
        self.event("story_control_dispatched", key=key, args=list(point), wait=float(wait))
        return None

    def _verify_control(self, dispatched, action, text, box, path, digest, *, before_input=None):
        """控件最终复核：父槽证明、同帧、同文字、同落点、同预算都成立才返回字面 True。

        引擎在本函数返回之后才冻结坐标并 post，所以这里不重新取点；它只回答
        「这一帧上仍唯一存在这个控件，且这次派发仍属于本次已核控件」。
        """
        if before_input is not None and before_input() is not True:
            raise StorySubmitError("剧情控件最终复核父槽未通过")
        if self.engine.stop_flag.is_set():
            raise StorySubmitError("错误或取消后禁止剧情输入")
        if dispatched is not action or self._armed is not action:
            raise StorySubmitError("剧情控件最终复核不属于本次已核控件")
        if action["key"] in self._accepted_keys:
            raise StorySubmitError("剧情控件已经派发过，禁止重发")
        if self.inputs >= INPUT_BUDGET:
            raise StorySubmitError("剧情开播输入超出本次预算")
        remembered = self._frames.get(path)
        if remembered is None or remembered[0] != digest:
            raise StorySubmitError("剧情控件缺少同帧来源，禁止派发")
        if time.monotonic() - remembered[1] > CONTROL_FRAME_AGE:
            raise StorySubmitError("剧情控件来源帧已过期，禁止派发")
        if self._frame_digest(path) != digest:
            raise StorySubmitError("剧情控件来源帧在派发前已变化，禁止派发")
        left, top, width, height = box
        x0, y0 = max(0, left - CONTROL_BOX_PAD), max(0, top - CONTROL_BOX_PAD)
        x1 = min(720, left + width + CONTROL_BOX_PAD)
        y1 = min(1280, top + height + CONTROL_BOX_PAD)
        if x1 <= x0 or y1 <= y0:
            raise StorySubmitError("剧情控件落点不在游戏画面内")
        blocks = [b for b in self.ocr_saved_frame(path, (x0, y0, x1 - x0, y1 - y0), scale=4)
                  if b.get("text", "").strip()]
        if len(blocks) != 1:
            raise StorySubmitError("剧情控件在派发前不再唯一，禁止派发")
        block = blocks[0]
        if block["text"].strip() != text:
            raise StorySubmitError("剧情控件文字在派发前已变化，禁止派发")
        geometry = block.get("box")
        if (type(geometry) not in (list, tuple) or len(geometry) != 4
                or any(type(value) not in (int, float) or not math.isfinite(value)
                       for value in geometry)):
            raise StorySubmitError("剧情控件重读位置未核实")
        center = (geometry[0] + geometry[2] / 2, geometry[1] + geometry[3] / 2)
        if (abs(center[0] - (left + width / 2)) > CONTROL_BOX_TOLERANCE
                or abs(center[1] - (top + height / 2)) > CONTROL_BOX_TOLERANCE):
            raise StorySubmitError("剧情控件落点在派发前已变化，禁止派发")
        return True

    def validate_action(self, action):
        """动作范围：只放行本次已核控件与一次开播 OK；坐标与次数都复核。"""
        if self.engine.stop_flag.is_set():
            raise StorySubmitError("错误或取消后禁止剧情输入")
        if type(action) is not dict or action.get("kind") != "click":
            raise StorySubmitError("同进程开播只接受单次点击")
        key, args = action.get("key"), action.get("args")
        if (type(key) is not str or type(args) is not list or len(args) != 2
                or any(type(value) is not int for value in args)):
            raise StorySubmitError("剧情控件动作参数未核实")
        if not (0 <= args[0] < 720 and 0 <= args[1] < 1280):
            raise StorySubmitError("剧情控件落点不在游戏画面内")
        if key in self.issued:
            raise StorySubmitError("剧情控件已经派发过，禁止重发")
        if self.inputs >= INPUT_BUDGET:
            raise StorySubmitError("剧情开播输入超出本次预算")
        if action.get("frame") is not None or action.get("sha256") is not None:
            if type(action.get("frame")) is not str or type(action.get("sha256")) is not str:
                raise StorySubmitError("剧情控件帧身份未核实")
        if key == OK_KEY:
            if self._armed is not None:
                raise StorySubmitError("开播OK不能与控件票据混用")
        elif self._armed is not action:
            raise StorySubmitError("剧情控件动作不属于本次已核控件框")
        self.issued.add(key)

    def dispatch(self, action, *, before_input=None, wait=2):
        """每个已核动作各自一次最终派发；接受过的原生派发在这里留底，取消也不清零。"""
        before = self.inputs
        try:
            return super().dispatch(action, before_input=before_input, wait=wait)
        finally:
            # 父槽的 `_dispatch_consumed` 是 per-session 的一次性标记；本会话每个
            # key 只放行一次（`issued` + OK 票据 `_used`），所以这里恢复 per-action
            # 语义，否则第二个控件永远拿不到最终复核。
            self._dispatch_consumed = False
            if self.inputs > before:
                self._record_accepted(action)

    def _record_accepted(self, action):
        """父槽已受理这次原生派发（post 已发出）：与异常/取消无关地留底。"""
        args = action.get("args") or ()
        entry = dict(key=action.get("key"),
                     args=[int(value) for value in args] if len(args) == 2 else [],
                     frame=action.get("frame"), sha256=action.get("sha256"))
        with self._accepted_lock:
            self.accepted.append(entry)
            if type(entry["key"]) is str:
                self._accepted_keys.add(entry["key"])
        self.event("story_native_accepted", **entry)

    def final_dispatch_scope(self, stack):
        # 与指定姓名同款：复核与父派发期间不许调度改写原任务状态。
        stack.enter_context(self.dispatch_lock)
        stack.enter_context(self.stop_lock)

    def close(self):
        # 控制器属于 worker；这里只等本次同进程 native 调用退出，不销毁父控制器。
        with self.engine.lock:
            if not self.calls.settle(15):
                raise RuntimeError("剧情开播 native 调用未退出，保留设备租约")


def _story_reader(resource_path):
    """保存帧 OCR 只为同进程复核提供读数；不新建控制器、不接设备。"""
    lock = threading.Lock()
    local = None

    def read(method, *args, **kwargs):
        nonlocal local
        with lock:
            if local is None:
                from legend_saved_ocr import SavedCatalogOCR
                local = SavedCatalogOCR(resource_path)
            return getattr(local, method)(*args, **kwargs)

    return SimpleNamespace(
        ocr_saved_frame=lambda *args, **kwargs: read("ocr_saved_frame", *args, **kwargs),
        recognize_image=lambda *args, **kwargs: read("recognize_image", *args, **kwargs))


def admit_story_open_job(engine, job, *, state_dir, gate):
    """Worker 取出作业后的**动设备之前**准入：作业号绑父许可 + 持久目标严格校验。

    这一层只回答「要不要叫醒设备」，顺序固定：

    1. 门禁关闭 -> 拒绝（不碰设备、不建目录、不取帧）；
    2. 原绑定三键 -> `StoryRequest.validate()`；
    3. 持久已核目标复用 `load_verified_story_target(...)`：读取时强制
       `free/unlocked/unread/no_spend_confirmed/skip_available/rewards_supported`
       全为字面 True，并要求 `id/kind/target/revision` 与原队列 job 全等；
    4. **调度锁内绑定作业号**：`with job["dispatch_lock"]` 里调用
       `job["scheduler_permit"](job_id)`，父许可必须是发给这个确切作业号的那张；
       过期、撤销、换绑、错号一律 False。

    任何一步不成立都返回 `(False, receipt)`，调用方据此**跳过 ensure_game**：
    零设备唤醒、零控制器调用、零原生输入、零保存帧。
    """
    job_id = job.get("id")
    receipt = dict(queue_id=None, job_id=None, content_sha256=None,
                   status="needs_review", completed=False, native=False,
                   native_count=0, posted=[], controls=[], ok_posted=[], accepted=[],
                   admitted=False, bound_job_id=None, verified_target=None)
    try:
        if not callable(gate):
            raise StorySubmitError("剧情同进程开播缺少门禁读取器")
        if type(job_id) is not str or not job_id:
            raise StorySubmitError("剧情同进程开播的作业号未核实")
        if gate("story"):
            raise StorySubmitError("剧情执行门禁关闭，禁止同进程开播")
        binding = story_open_binding(job.get("story_open"))
        request = StoryRequest(**binding)
        receipt.update(binding)
        permit = job.get("scheduler_permit")
        if not callable(permit):
            raise StorySubmitError("剧情同进程开播缺少调度父许可")
        lock = job.get("dispatch_lock")
        if not hasattr(lock, "__enter__"):
            raise StorySubmitError("剧情同进程开播缺少调度派发锁")
        queue = StoryQueue(Path(state_dir) / "story.sqlite3")
        verify_story_request(queue, request)
        target = load_verified_story_target(
            verified_story_target_path(queue, request), queue, request)
        # 目标已过 `validate()`（免费/无消费显式 True）与 job/kind/target/revision 全等；
        # 回执只记它的身份，不做第二次推断。
        receipt["verified_target"] = target.job_id
        with lock:
            # 调度锁内绑定：Worker 的确切作业号必须正是父许可当前持有的那一个。
            # 过期/撤销/换绑/错号在这里都是 False，退出时锁一定已经释放。
            if permit(job_id) is not True:
                raise StorySubmitError("剧情同进程开播的父许可未绑定该作业号")
            receipt["bound_job_id"] = job_id
        receipt["admitted"] = True
        return True, receipt
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        return False, dict(receipt, reason=str(exc))


def run_story_open_job(engine, job, *, root, state_dir, stop_lock, gate, settings_path):
    """从原队列 worker 运行：原请求、持久目标、父许可与加载前提先核实再动父槽。"""
    job_id = job.get("id") or ""
    owner = threading.get_ident()
    lease, controller = getattr(engine, "_device_lease", None), getattr(engine, "ctrl", None)
    session = ticket = None
    request = queue = target = None
    started = False
    receipt = dict(queue_id=None, job_id=None, content_sha256=None, status="needs_review",
                   completed=False, native=False, native_count=0, posted=[], controls=[],
                   ok_posted=[], accepted=[])

    def permitted():
        try:
            # 父许可按 Worker 的确切作业号复核：换绑或错号都算撤销。
            return job["scheduler_permit"](job_id) is True
        except Exception:
            return False

    def owns():
        return (not gate("story") and not engine.stop_flag.is_set()
                and getattr(engine, "_device_lease", None) is lease and lease is not None
                and lease._file is not None
                and getattr(engine, "_timeout_job_id", None) != job_id
                and not engine._script_running() and getattr(engine, "_maa_job", None) is None
                and engine.ctrl is controller and controller is not None
                and permitted()
                and (threading.get_ident() == owner or
                     (session is not None
                      and session._dispatch_thread == threading.get_ident())))

    def same_target():
        """持久已核目标与原请求仍是同一件事：job/kind/target/revision 全等。"""
        current, _ = verify_story_request(queue, request)
        return (current.id == target.job_id and current.kind == target.kind
                and current.target == target.target and current.revision == target.revision)

    def free_evidence(active, proof):
        """派发瞬间的无消费/原任务前置：持久已核目标与原请求仍成立、父许可仍有效。

        免费与无消费由 `load_verified_story_target` 在读取时强制（`validate()` 要求两个
        字段都是 True），这里复核派发瞬间目标、原请求与父许可没有变化。
        """
        if gate("story") or not owns() or session is None:
            return False
        try:
            if not same_target():
                return False
        except Exception:
            return False
        return getattr(active, "id", None) == request.job_id

    def preflight():
        """任何父槽状态写入（会话/监控/目录）之前的前置：目标、许可、加载前提。"""
        if gate("story"):
            raise StorySubmitError("剧情执行门禁关闭，禁止同进程开播")
        if lease is None or getattr(lease, "_file", None) is None or getattr(
                engine, "_device_lease", None) is not lease:
            raise StorySubmitError("剧情同进程开播缺少父Engine设备租约")
        if controller is None or engine.ctrl is not controller:
            raise StorySubmitError("剧情同进程开播缺少父Engine控制器")
        if not callable(job.get("scheduler_permit")):
            raise StorySubmitError("剧情同进程开播缺少调度父许可")
        if not hasattr(job.get("dispatch_lock"), "__enter__"):
            raise StorySubmitError("剧情同进程开播缺少调度派发锁")
        if not same_target():
            raise StorySubmitError("已核实剧情目标与原请求不同一，禁止开播")
        if not permitted():
            raise StorySubmitError("剧情同进程开播的父许可未成立")
        if (getattr(engine, "_loading_monitor", None) is not None
                or getattr(engine, "_loading_owner", None) is not None
                or getattr(engine, "_maa_job", None) is not None
                or engine._script_running()
                or getattr(engine, "_catalog_session", None) is not None
                or getattr(engine, "_catalog_owner", None) not in (None, owner)):
            raise StorySubmitError("剧情同进程开播缺少加载前提，父Engine仍有其它占用")
        return True

    def finish():
        """回执只记录父槽真正接受过的派发；未派发就是空，不用推断补。"""
        accepted = list(session.accepted) if session is not None else []
        receipts = list(ticket.receipts) if ticket is not None else []
        keys = {item["key"] for item in accepted if type(item.get("key")) is str}
        receipt.update(native=bool(accepted) or bool(receipts),
                       native_count=(session.inputs if session is not None else 0),
                       accepted=accepted,
                       posted=[list(item["args"]) for item in accepted],
                       ok_posted=[list(item.get("args") or ()) for item in receipts],
                       controls=sorted(keys))
        return receipt

    def handoff():
        """把会话与加载监控交回 worker：只清本次占用，租约与控制器仍归 worker。"""
        if not started or session is None:
            return
        try:
            engine._close_loading()
        finally:
            # native 未确认退出时 `close()` 会抛错：会话与租约都留着，由 worker 收尾。
            session.close()
        if getattr(engine, "_catalog_session", None) is session:
            engine._catalog_session = None
        if getattr(engine, "_catalog_owner", None) == owner:
            engine._catalog_owner = None

    try:
        if not callable(gate):
            raise StorySubmitError("剧情同进程开播缺少门禁读取器")
        binding = story_open_binding(job.get("story_open"))
        request = StoryRequest(**binding)
        queue = StoryQueue(Path(state_dir) / "story.sqlite3")
        verify_story_request(queue, request)
        receipt.update(binding)
        target = load_verified_story_target(
            verified_story_target_path(queue, request), queue, request)
        # 免费与无消费已在读取时强制（`VerifiedStoryTarget.validate()`）；不从 0.00 MB 推断。
        preflight()
        directory = Path(root) / "_debug" / "story_open" / job_id
        directory.mkdir(parents=True, exist_ok=True)
        session = StoryOpenSession(
            engine, directory, owns, job_id=job_id, address=None,
            reader=_story_reader(Path(root) / "MaaUma" / "assets" / "resource"),
            dispatch_lock=job["dispatch_lock"], stop_lock=stop_lock)
        engine._catalog_session = session
        engine._catalog_owner = owner
        started = True
        engine._start_loading(job_id, nav=session,
                              frame=directory / "engine" / (job_id + ".png"))
        engine._check_loading()
        engine._wait_loading_ready()
        engine._check_loading()
        if not owns():
            raise StorySubmitError("剧情同进程开播的父许可在等待后被撤销")
        if not same_target():
            raise StorySubmitError("加载等待后已核实剧情目标与原请求不同一")
        ticket = ParentOKDispatch(engine=engine, session=session, wait=2.5)
        # 会话本身就是适配器要的 nav（shot/ocr_saved_frame/tap_box 都在这里）：
        # 控件仍由 `_catalog_input` 的父槽复核，读帧仍走同一 native 预算。
        result = run_story_live(
            queue, request, session, directory, verified_target=target, guard=owns,
            read_settings=story_open_read_settings(settings_path),
            free_evidence=free_evidence, restricted=ticket)
        completed = (type(result) is dict and result.get("status") == "completed"
                     and result.get("job_id") == request.job_id)
        receipt.update(status=(result.get("status") if type(result) is dict else "needs_review"),
                       completed=completed)
        return (0 if completed else 2), finish()
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        return 2, dict(finish(), reason=str(exc))
    finally:
        handoff()
