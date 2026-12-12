"""P6 确认帧控件与最后派发位置的接线；仅剧情文件，零设备。

原生合同边界（实测，见 _delivery/p6-final-ok-binding-20261209/boundary-probe.json）：
正式 Engine 的最终复核只接受字面 True（返回按钮框会被「最终验证合同拒绝」），且原生
坐标在调用复核之前就已从动作参数冻结，复核拿不到改坐标的机会。因此切换「無語音」后
的新 OK 框不能由复核返回值携带，只能随动作参数进派发，再由复核从同一帧重读核对。

本模块只做五件事，全部 fail-closed：
1. 从指定保存帧读取「故事播放確認」页身份、唯一 OK 控件与無語音选中态，坐标只从该帧来；
2. 需要切换时新帧必须与原确认帧的画面绑定一致（对话框静态身份带逐像素复核），
   并自证無語音已选中；缺任一项就停在 OK 之前，不派发；
3. 派发前复核该帧摘要、免费证据、时限与父许可仍然成立，一次派发后不再重发；
4. 免费及无消费证据先于取帧与派发，证据不成立则不取新控件、不派发；
5. 需要走受限原生会话时，`ok_action` + `OKFinalCheck` 把新帧唯一 OK 框绑进动作参数，
   复核内从同一帧重读并比对该框，只返回字面 True：旧框、错话帧、付款帧都拿不到派发；
6. `ParentOKDispatch` 把该票据接进父 Engine 受限会话的同一派发槽；缺会话、会话拒绝或
   复核不成立时只报错，绝不降级成独立 IPC 点击。

画面绑定只证明是同一张确认弹窗，不是话数语义证明；本模块不推断话数身份、
不授予免费/跳过/领奖许可、不重试未知回执。
"""
from dataclasses import dataclass
from hashlib import sha256
import math
from pathlib import Path
import time

import numpy as np

import nav_lib as N
import ocr_server

try:
    from .story_catalog_ocr import line_text, read_story_page
    from .story_player_ocr import PLAYER_REGIONS
    from .story_submit import StorySubmitError
    from .daily_race_vision import load_image
except ImportError:
    from story_catalog_ocr import line_text, read_story_page
    from story_player_ocr import PLAYER_REGIONS
    from story_submit import StorySubmitError
    from daily_race_vision import load_image

CONFIRM_PAGE = "story_play_confirm"
OK_TEXT = "OK"
NOVOICE_TEXT = "無語音"
OK_ACTION_KEY = "story-open-ok"

FRAME_SHAPE = (1280, 720, 3)
# 已取证 720x1280 布局：确认弹窗静态身份带（标题/設定行，及有語音檔案大小）。
# 这两条带不含无线电、OK/取消与外层背景，切换無語音时不应变化。
CONFIRM_STATIC_BANDS = ((10, 385, 700, 280), (100, 700, 180, 45))
# 两个语音单选的圆形指示器；选中时为亮绿实心，未选中为灰白。
VOICE_RADIO_BOXES = {"voice": (52, 695, 28, 28), "novoice": (390, 695, 28, 28)}
RADIO_GREEN_SELECTED = .5
RADIO_GREEN_UNSELECTED = .05
BINDING_MAX_MEAN_ERROR = 1.0
NOVOICE_SELECTED = "novoice"
VOICE_SELECTED = "voice"
SELECTION_UNKNOWN = "unknown"


def frame_digest(frame):
    """保存帧摘要；文件缺失直接失败，不把缺失当作未变化。"""
    path = Path(frame)
    if not path.is_file():
        raise StorySubmitError(f"确认帧不存在：{frame}")
    return sha256(path.read_bytes()).hexdigest()


def _box_or_error(box, roi):
    if box is None:
        raise StorySubmitError("故事播放确认OK按钮未核实")
    values = [float(v) for v in box]
    if len(values) != 4 or any(not math.isfinite(v) for v in values):
        raise StorySubmitError("确认控件位置非法")
    x, y, w, h = values
    if w <= 0 or h <= 0:
        raise StorySubmitError("确认控件尺寸非法")
    rx, ry, rw, rh = roi
    if not (rx <= x and ry <= y and x + w <= rx + rw and y + h <= ry + rh):
        raise StorySubmitError("确认控件不在已取证区域")
    return (x, y, w, h)


def unique_ok_box(ocr_saved_frame, frame):
    """只返回唯一 OK 控件框；OCR 读不出唯一 OK 就失败，模板不再作为替代来源。

    真实确认帧在 scale=2 给出唯一「OK」，scale=3/4 会切段或掉到 0.9 门槛以下；
    因此三个缩放都只走文字路径，读不出唯一 OK 就不再借用模板坐标。

    实机路径（ocr_saved_frame 就是 nav_lib.ocr_saved_frame）一次请求取回三个倍数，
    帧只解码一次；但判据仍逐倍数按原顺序跑，先读出唯一 OK 就返回 —— 表决语义不变。
    某倍数识别失败只跳过该倍数（逐次请求时后倍数本来就可能根本没跑），三个都失败
    才算传输失败。
    """
    roi = PLAYER_REGIONS["confirm_ok"]
    scales = (2, 3, 4)
    if ocr_saved_frame is N.ocr_saved_frame:
        fetched, failed = ocr_server.ocr_file_scaled_multi(frame, roi, scales)
        if len(failed) == len(scales):
            raise OSError(f"保存帧OCR失败：{frame}，ROI={roi}，{failed[min(failed)]}")
    else:
        fetched, failed = None, {}
    for scale in scales:
        if scale in failed or (fetched is not None and scale not in fetched):
            continue
        source = fetched[scale] if fetched is not None else ocr_saved_frame(frame, roi, scale=scale)
        blocks = [b for b in source if b.get("text", "").strip()]
        try:
            text = line_text(blocks, roi)
        except ValueError:
            continue
        if text != OK_TEXT:
            continue
        if len(blocks) == 1:
            return _box_or_error(blocks[0].get("box"), roi)
        xs = [b["box"][0] for b in blocks]
        ys = [b["box"][1] for b in blocks]
        x2s = [b["box"][0] + b["box"][2] for b in blocks]
        y2s = [b["box"][1] + b["box"][3] for b in blocks]
        # 同一行被切段时合并；合并结果仍须落在取证区域内。
        return _box_or_error([min(xs), min(ys), max(x2s) - min(xs), max(y2s) - min(ys)], roi)
    raise StorySubmitError("故事播放确认OK按钮未核实")


def _frame_array(frame):
    try:
        array = load_image(frame)
    except Exception as exc:
        raise StorySubmitError("确认帧不可读，禁止派发确认") from exc
    if array.shape != FRAME_SHAPE or array.dtype != np.uint8:
        raise StorySubmitError("确认帧不是已取证的720x1280画面")
    return array


def _band_mean_error(left, right, band):
    x, y, w, h = band
    diff = np.abs(left[y:y + h, x:x + w].astype(np.int16)
                  - right[y:y + h, x:x + w].astype(np.int16))
    return float(diff.mean())


def binding_error(reference, candidate):
    """同一确认弹窗静态身份带的平均像素差；文件不相等不等于画面不同。"""
    left, right = _frame_array(reference), _frame_array(candidate)
    return max(_band_mean_error(left, right, band) for band in CONFIRM_STATIC_BANDS)


def verify_binding(reference, candidate):
    """新帧必须仍是原确认弹窗那张画面；绑定不成立就停在 OK 之前。"""
    error = binding_error(reference, candidate)
    if error > BINDING_MAX_MEAN_ERROR:
        raise StorySubmitError("确认帧画面绑定不符，禁止在OK前继续")
    return error


def _green_fraction(array, box):
    x, y, w, h = box
    patch = array[y:y + h, x:x + w].astype(np.int16)
    blue, green, red = patch[:, :, 0], patch[:, :, 1], patch[:, :, 2]
    return float(((green > red + 25) & (green > blue + 25) & (green > 100)).mean())


def voice_selection(frame):
    """只从两个单选指示器的颜色读选中态；颜色不成立就给 unknown，不做推断。"""
    array = _frame_array(frame)
    fractions = {name: _green_fraction(array, box)
                 for name, box in VOICE_RADIO_BOXES.items()}
    if (fractions["novoice"] >= RADIO_GREEN_SELECTED
            and fractions["voice"] <= RADIO_GREEN_UNSELECTED):
        return NOVOICE_SELECTED
    if (fractions["voice"] >= RADIO_GREEN_SELECTED
            and fractions["novoice"] <= RADIO_GREEN_UNSELECTED):
        return VOICE_SELECTED
    return SELECTION_UNKNOWN


def parent_slot(engine, session, *, owner, monitor, controller):
    """父槽零参证明：与 `Engine._catalog_input` 里 `owned()` 同款的所有权与加载检查。

    只回答「派发那一瞬间仍是原来那个父任务、同一台控制器、同一份租约、同一个加载
    监控，且监控没报错且已确认不在加载」。Engine 自己前后各调一次 `owned()`，这里补
    的正是两次之间、也就是真正要 post 的那一处；`owned` 是 Engine 的私有实现，子任务
    这一侧只能用自己的可达状态把同一组事实再证一次。

    未比 `_loading_key`：会话看不到它，且前后两次 `owned()` 已各比一次，派发槽内不会
    变化。`monitor is None` 单独成句，避免把「没有监控」误报成「所有权失效」。
    """
    def slot():
        if (engine.stop_flag.is_set()
                or getattr(engine, "_catalog_session", None) is not session
                or getattr(engine, "_catalog_owner", None) != owner
                or getattr(engine, "_loading_owner", None) != owner
                or getattr(engine, "_device_lease", None) is None
                or getattr(engine, "_loading_monitor", None) is not monitor
                or getattr(session, "ctrl", None) is not controller):
            raise StorySubmitError("确认派发前父任务所有权失效")
        if monitor is None:
            raise StorySubmitError("确认派发前加载监控缺失")
        state = monitor.snapshot()
        if state["error"] is not None or state["loading"] or not state["scanned"]:
            raise StorySubmitError("确认派发前加载许可失效")
        return True
    return slot


def control_point(box):
    """与 nav_lib.center/tap 完全一致的取点，保证记录的派发点就是实际点击点。"""
    x, y, w, h = (float(v) for v in box)
    point = (int(x + w // 2), int(y + h // 2))
    if not (0 <= point[0] < 720 and 0 <= point[1] < 1280):
        raise StorySubmitError("确认控件中心越界")
    return point


@dataclass(frozen=True)
class ConfirmMatch:
    """一张确认帧上匹配到的控件；坐标、摘要与选中态只来自这一帧。"""
    frame: str
    sha256: str
    ok_box: tuple
    point: tuple
    novoice_box: tuple | None
    novoice_selected: str

    def validate(self):
        for value in (self.frame, self.sha256):
            if type(value) is not str or not value.strip():
                raise StorySubmitError("确认帧身份未核实")
        if len(self.sha256) != 64:
            raise StorySubmitError("确认帧摘要未核实")
        if type(self.ok_box) is not tuple or control_point(self.ok_box) != self.point:
            raise StorySubmitError("确认控件位置与摘要不一致")
        if self.novoice_box is not None and type(self.novoice_box) is not tuple:
            raise StorySubmitError("无语音控件位置未核实")
        if self.novoice_selected not in (NOVOICE_SELECTED, VOICE_SELECTED,
                                         SELECTION_UNKNOWN):
            raise StorySubmitError("无语音选中态未核实")
        return self


def match_confirmation(ocr_saved_frame, frame, *, require_novoice=True,
                       require_novoice_selected=False):
    """读取一张保存帧的确认页身份、唯一 OK 控件、無語音控件与选中态。"""
    if not callable(ocr_saved_frame):
        raise StorySubmitError("缺少保存帧OCR读取器")
    listing = read_story_page(frame, ocr_saved_frame=ocr_saved_frame)
    if listing.page != CONFIRM_PAGE:
        raise StorySubmitError(f"非故事播放确认弹窗({listing.page})，禁止派发确认")
    roi = PLAYER_REGIONS["confirm_novoice"]
    blocks = [b for b in ocr_saved_frame(frame, roi, scale=4) if b.get("text", "").strip()]
    novoice = None
    if blocks:
        if len(blocks) != 1 or line_text(blocks, roi) != NOVOICE_TEXT:
            raise StorySubmitError("无语音控件缺失或不唯一，禁止派发确认")
        novoice = _box_or_error(blocks[0].get("box"), roi)
    elif require_novoice:
        raise StorySubmitError("无语音控件缺失，禁止派发确认")
    ok_box = unique_ok_box(ocr_saved_frame, frame)
    selected = voice_selection(frame)
    if require_novoice_selected and selected != NOVOICE_SELECTED:
        raise StorySubmitError("無語音未处于已选中态，禁止派发确认")
    return ConfirmMatch(frame=str(frame), sha256=frame_digest(frame), ok_box=ok_box,
                        point=control_point(ok_box), novoice_box=novoice,
                        novoice_selected=selected).validate()


def ok_action(match):
    """把已核确认帧的唯一 OK 控件变成原生点击动作：坐标只来自这一帧。"""
    if type(match) is not ConfirmMatch:
        raise StorySubmitError("确认控件匹配结果未核实")
    match.validate()
    return dict(key=OK_ACTION_KEY, kind="click", args=list(match.point),
                frame=match.frame, sha256=match.sha256)


class OKFinalCheck:
    """P6 最终 OK 的受限原生复核：只认切换后新帧的唯一 OK 框，且只返回字面 True。

    正式 Engine 在调用复核之前就从动作参数冻结原生坐标，复核返回值不参与取点；
    所以新按钮框只能随 `ok_action` 进动作参数，复核再从这里重读同一帧的唯一 OK 框
    核对。旧框、错话帧、付款帧与已用过的票据都拿不到 True。
    """

    def __init__(self, *, match, ocr_saved_frame, free_evidence, deadline=None,
                 guard=None, now=time.time, digest=frame_digest,
                 require_novoice_selected=True):
        if type(match) is not ConfirmMatch:
            raise StorySubmitError("确认控件匹配结果未核实")
        match.validate()
        if not callable(ocr_saved_frame):
            raise StorySubmitError("缺少保存帧OCR读取器")
        if not callable(free_evidence):
            raise StorySubmitError("缺少免费及无消费证据读取器")
        if deadline is not None and (type(deadline) not in (int, float)
                                     or not math.isfinite(deadline)):
            raise StorySubmitError("确认证据时限未核实")
        if guard is not None and not callable(guard):
            raise StorySubmitError("缺少派发前父许可读取器")
        if not callable(now):
            raise StorySubmitError("缺少派发时钟")
        if type(require_novoice_selected) is not bool:
            raise StorySubmitError("無語音选中态复核要求未核实")
        self.match = match
        self.ocr_saved_frame = ocr_saved_frame
        self.free_evidence = free_evidence
        self.deadline = deadline
        self.guard = guard
        self.now = now
        self.digest = digest
        self.require_novoice_selected = require_novoice_selected
        self._used = False

    @property
    def used(self):
        return self._used

    def action(self):
        """本次复核绑定的原生动作；坐标就是该帧唯一 OK 框的受控点。"""
        return ok_action(self.match)

    def _free_ok(self):
        """免费及无消费证据前置：不成立就不重读控件、不定坐标、不派发。"""
        if self.free_evidence() is not True:
            raise StorySubmitError("缺少免费及无消费证据，禁止派发确认")

    def _limits(self):
        """派发瞬间的时限与父许可：父许可沿用 raise-on-failure，显式非 True 也拒绝。"""
        if self.deadline is not None and self.now() >= self.deadline:
            raise StorySubmitError("确认证据已过期，禁止派发")
        if self.guard is not None:
            try:
                allowed = self.guard()
            except Exception as exc:
                raise StorySubmitError("派发前父许可核验失败，禁止派发确认") from exc
            if allowed is not None and allowed is not True:
                raise StorySubmitError("派发前父许可拒绝，禁止派发确认")

    def __call__(self, action, before_input=None):
        if self._used:
            raise StorySubmitError("OK 最终复核已经尝试，禁止重发")
        if before_input is not None:
            if not callable(before_input):
                raise StorySubmitError("最终复核父槽不是同进程受信函数")
            if before_input() is not True:
                raise StorySubmitError("最终复核父槽未通过，禁止派发确认")
        if (type(action) is not dict or action.get("key") != OK_ACTION_KEY
                or action.get("kind") != "click"):
            raise StorySubmitError("最终复核动作不是故事开播OK，禁止派发确认")
        self._free_ok()
        args = action.get("args")
        if (type(args) is not list or len(args) != 2
                or any(type(v) is not int for v in args)
                or tuple(args) != self.match.point):
            raise StorySubmitError("派发坐标不是新确认帧的唯一OK框，禁止派发确认")
        if (action.get("frame") != self.match.frame
                or action.get("sha256") != self.match.sha256):
            raise StorySubmitError("派发动作不属于本次已核确认帧")
        if self.digest(self.match.frame) != self.match.sha256:
            raise StorySubmitError("确认帧在匹配后已变化，禁止派发")
        # 派发瞬间从同一帧重读：画面、唯一 OK 框与选中态都必须仍是这一次取证的结论。
        again = match_confirmation(self.ocr_saved_frame, self.match.frame,
                                   require_novoice_selected=self.require_novoice_selected)
        if again.ok_box != self.match.ok_box or again.point != self.match.point:
            raise StorySubmitError("派发瞬间重读的OK框与已核新帧不符，禁止派发确认")
        self._limits()
        self._used = True
        return True


class ParentOKDispatch:
    """把 `OKFinalCheck` 接进父 Engine 受限会话：复核与原生点击在同一派发槽内。

    父 Engine 的 `_catalog_input` 先说清动作身份与坐标，再在原生线程的同一派发槽里调用
    `session.final_dispatch_check(action, before_input)`，复核返回值不参与取点；所以新帧
    唯一 OK 框只能随 `ok_action` 的 `args` 进派发，复核只从这里重读同帧比对并返回字面
    True。票据一次派发后不再重发，会话原本的合同在派发结束立即还原。

    会话必须由调用方在原任务同进程内提供（如 `CatalogSession` 子类，`validate_action`
    只放行 `story-open-ok`）。缺 `dispatch`/`_catalog_input`、动作不属于本次票据或复核
    不成立时一律报错，不降级为独立 IPC 点击。
    """

    def __init__(self, *, engine, session, wait=2.0):
        if not callable(getattr(engine, "_catalog_input", None)):
            raise StorySubmitError("缺少父Engine受限输入入口，禁止确认开播")
        if not callable(getattr(session, "dispatch", None)):
            raise StorySubmitError("父会话缺少受限原生派发合同，禁止确认开播")
        if not callable(getattr(session, "validate_action", None)):
            raise StorySubmitError("父会话缺少动作范围核验，禁止确认开播")
        if type(wait) not in (int, float) or not math.isfinite(wait) or wait < 0:
            raise StorySubmitError("确认派发动画间隔未核实")
        self.engine, self.session, self.wait = engine, session, wait
        self._bound = None
        self.receipts = []

    @property
    def bound(self):
        return self._bound is not None

    def bind(self, check):
        """一次派发票据：同一张 `OKFinalCheck` 只能绑定一次，禁止覆盖。"""
        if type(check) is not OKFinalCheck:
            raise StorySubmitError("最终OK复核不是受限原生票据")
        if self._bound is not None:
            raise StorySubmitError("最终OK复核已经绑定，禁止覆盖")
        self._bound = check
        return self

    def __call__(self, action):
        check = self._bound
        if check is None:
            raise StorySubmitError("最终OK复核未绑定，禁止派发确认")
        had = "final_dispatch_check" in vars(self.session)
        previous = vars(self.session).get("final_dispatch_check")
        # 父槽证明必须在本次调用期间保持不变；交给 OKFinalCheck 的 before_input 闸门，
        # 由它在原生 post 之前一刻再证一次。不传就永远是 None，闸门形同虚设。
        slot = parent_slot(self.engine, self.session,
                           owner=getattr(self.engine, "_catalog_owner", None),
                           monitor=getattr(self.engine, "_loading_monitor", None),
                           controller=self.engine.ctrl)

        def final(dispatched, before_input):
            # 只认本次已核动作：坐标冻结由父 Engine 完成，复核不参与取点。
            if dispatched is not action:
                raise StorySubmitError("最终复核动作不是本次已核确认OK，禁止派发确认")
            return check(dispatched, before_input)

        self.session.final_dispatch_check = final
        try:
            result = self.engine._catalog_input(self.session, action,
                                                before_input=slot, wait=self.wait)
        finally:
            if had:
                self.session.final_dispatch_check = previous
            else:
                vars(self.session).pop("final_dispatch_check", None)
        if result is not True:
            raise StorySubmitError("最终原生派发未返回字面True，禁止确认开播")
        self.receipts.append(dict(key=action.get("key"), frame=action.get("frame"),
                                  sha256=action.get("sha256"),
                                  args=list(action.get("args") or ()), native=True))
        return True


class ControlDispatch:
    """一次派发的确认控件票据；控件位置只能来自 arm 时匹配到的那一帧。"""

    def __init__(self, *, nav, free_evidence, sleep=time.sleep, digest=frame_digest,
                 deadline=None, guard=None, now=time.time, native=None):
        if not callable(free_evidence):
            raise StorySubmitError("缺少免费及无消费证据读取器")
        if deadline is not None and (type(deadline) not in (int, float)
                                     or not math.isfinite(deadline)):
            raise StorySubmitError("确认证据时限未核实")
        if guard is not None and not callable(guard):
            raise StorySubmitError("缺少派发前父许可读取器")
        if not callable(now):
            raise StorySubmitError("缺少派发时钟")
        if native is not None and not callable(native):
            raise StorySubmitError("受限原生派发入口不是同进程受信函数")
        self.nav = nav
        self.free_evidence = free_evidence
        self.sleep = sleep
        self.digest = digest
        self.deadline = deadline
        self.guard = guard
        self.now = now
        self.native = native
        self._armed = None
        self._attempted = False
        self.receipts = []

    @property
    def attempted(self):
        return self._attempted

    def _limits(self):
        """派发当时的时限与父许可；父许可沿用 raise-on-failure 合同，显式非 True 也拒绝。"""
        if self.deadline is not None and self.now() >= self.deadline:
            raise StorySubmitError("确认证据已过期，禁止派发")
        if self.guard is not None:
            try:
                allowed = self.guard()
            except Exception as exc:
                raise StorySubmitError("派发前父许可核验失败，禁止派发确认") from exc
            if allowed is not None and allowed is not True:
                raise StorySubmitError("派发前父许可拒绝，禁止派发确认")

    def arm(self, match):
        # 免费证据前置：先核，再谈控件与坐标。
        if self.free_evidence() is not True:
            raise StorySubmitError("缺少免费及无消费证据，禁止派发确认")
        if type(match) is not ConfirmMatch:
            raise StorySubmitError("确认控件匹配结果未核实")
        match.validate()
        if self._attempted:
            raise StorySubmitError("确认已经派发，禁止重发")
        if self._armed is not None:
            raise StorySubmitError("已有待派发的确认控件，禁止覆盖")
        if self.digest(match.frame) != match.sha256:
            raise StorySubmitError("确认帧在匹配后已变化，禁止派发")
        self._limits()
        self._armed = match
        return match

    def dispatch(self, match, *, why="", wait=2.0):
        if self._armed is None or match is not self._armed:
            raise StorySubmitError("派发控件不属于本次已核确认帧")
        self._armed = None
        self._attempted = True
        if self.free_evidence() is not True:
            raise StorySubmitError("缺少免费及无消费证据，禁止派发确认")
        if self.digest(match.frame) != match.sha256:
            raise StorySubmitError("派发前确认帧已变化，禁止派发")
        # 派发瞬间重查时限与父许可：OCR 与取帧都可能把票据拖过有效期。
        self._limits()
        point = control_point(match.ok_box)
        if point != match.point:
            raise StorySubmitError("派发点与最新确认帧控件不一致")
        self.receipts.append(dict(frame=match.frame, sha256=match.sha256,
                                  box=list(match.ok_box), point=list(point),
                                  native=self.native is not None))
        if self.native is None:
            try:
                self.nav.tap_box({"box": list(match.ok_box), "text": OK_TEXT}, why, wait=wait)
            except StorySubmitError:
                raise
            except Exception as exc:
                # 回执未知：保留已尝试状态，不重发。
                raise StorySubmitError("OK 派发回执未知，保留开播意图") from exc
            return
        # 受限原生会话：坐标随动作参数进派发，复核只返回字面 True 并与该帧比对。
        try:
            result = self.native(ok_action(match))
        except StorySubmitError:
            raise
        except Exception as exc:
            # 原生派发未完成：保留已尝试状态，不重发；原因留在链式异常里。
            raise StorySubmitError(f"OK 原生派发未完成，保留开播意图：{exc}") from exc
        if result is not True:
            raise StorySubmitError("最终原生派发未返回字面True，禁止确认开播")
