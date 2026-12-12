"""剧情实机播放/菜单/跳过/领奖适配器：对接 StoryActionSubmitter 与 StoryDriver。

安全约束：
1. 每次点击必须持有 DeviceLease 且通过 require_paused_idle 检查；
2. 禁止在动作回调内自动重试，一次输入最多对应一个已落盘 intent；
3. 开播必须先在故事确认窗显式确认无语音/无消费字段；無語音已由原确认帧证明选中时
   复用该帧与其 OK 框，需要切换时新帧必须与原帧画面绑定一致且自证無語音已选中，
   否则停在 OK 之前；
4. 跳过两阶段（打开右下角菜单 -> 核实菜单+跳过按钮并点击）均有独立前/后截图核对；
5. 给了父 Engine 受限会话时，OK 只走 `ok_action`+`OKFinalCheck` 的同一派发槽；
   会话拒绝或复核不成立就停在派发前，不降级成独立 IPC，也不重发。
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time
import uuid

try:
    from .story_action_submit import (
        StoryActionConfirmation,
        StoryActionResult,
        StoryExecutionCompletion,
        StoryPlanEvidence,
    )
    from .story_catalog_ocr import REGIONS, line_text, read_story_page
    from .story_player_ocr import (
        PLAYER_MENU_BUTTON_BOX,
        PLAYER_REGIONS,
        read_story_player_page,
    )
    from .story_queue import StoryActionSpec
    from .story_race_status import RESULT_PAGE
    from .story_submit import StoryOpenConfirmation, StorySubmitError
    from .story_confirm_dispatch import (
        ControlDispatch,
        NOVOICE_SELECTED,
        OKFinalCheck,
        frame_digest,
        match_confirmation,
        verify_binding,
    )
    from .task_input_gate import wait_ready as wait_task_ready
except ImportError:
    from story_action_submit import (
        StoryActionConfirmation,
        StoryActionResult,
        StoryExecutionCompletion,
        StoryPlanEvidence,
    )
    from story_catalog_ocr import REGIONS, line_text, read_story_page
    from story_player_ocr import (
        PLAYER_MENU_BUTTON_BOX,
        PLAYER_REGIONS,
        read_story_player_page,
    )
    from story_queue import StoryActionSpec
    from story_race_status import RESULT_PAGE
    from story_submit import StoryOpenConfirmation, StorySubmitError
    from story_confirm_dispatch import (
        ControlDispatch,
        NOVOICE_SELECTED,
        OKFinalCheck,
        frame_digest,
        match_confirmation,
        verify_binding,
    )
    from task_input_gate import wait_ready as wait_task_ready


def _now():
    return datetime.now(timezone.utc)


# 主线赛果页头部「競賽結束」大字。ROI 照 nav/build_templates.py 对该标题字的已取证裁剪框
# （arena_race_end.png ← (155,30,520,88)）；主线赛果页本身还没实机帧，ROI 未实机取证。
RESULT_TITLE_ROI = (155, 30, 520, 88)
RESULT_TITLE = "競賽結束"
RESULT_FRAME_ATTEMPTS = 8


def read_race_result_page(frame, *, ocr_saved_frame):
    """赛果页判据：只认头部标题字；读不出或旁页残留一律 unknown，不猜。"""
    try:
        title = line_text(ocr_saved_frame(frame, RESULT_TITLE_ROI, scale=2), RESULT_TITLE_ROI)
    except ValueError:
        # 非赛果页的这条横带可能压插图或低分噪声；与播放器判据同样归 unknown。
        return "unknown"
    return RESULT_PAGE if title == RESULT_TITLE else "unknown"


class StoryLiveAdapter:
    """将 StoryDriver 单步接口绑定到实机截图/OCR/单次点击。"""

    def _ensure_device_ready(self):
        wait_task_ready()
        if self._guard is not None:
            self._guard()

    def __init__(self, nav, directory, *, queue=None, guard=None, open_guard=None,
                 serial_owner=True, sleep=time.sleep, include_continuation_exit=False,
                 free_evidence=None, restricted=None):
        if restricted is not None and (not callable(restricted)
                                       or not callable(getattr(restricted, "bind", None))):
            raise StorySubmitError("受限原生最终复核入口不是同进程受信票据")
        self.include_continuation_exit = include_continuation_exit
        self.nav = nav
        self.directory = Path(directory)
        self.queue = queue
        self._guard = guard
        self._open_guard = open_guard
        self._free_evidence = free_evidence
        self._restricted = restricted
        self.serial_owner = serial_owner
        self.sleep = sleep
        self._last_reward_amount = None
        self._open_evidence = None

    def _shot(self, tag):
        self._ensure_device_ready()
        self.directory.mkdir(parents=True, exist_ok=True)
        path = str(self.directory / f"{tag}_{uuid.uuid4().hex[:10]}.png")
        if self.nav.shot(path) is not True or not Path(path).is_file():
            raise StorySubmitError("剧情现场截图失败，保留原任务")
        return path

    def _named_frame(self, directory, prefix):
        """赛果帧/返回帧按 RESULT_FRAME、RETURN_FRAME 的严格命名落在原执行目录。"""
        self._ensure_device_ready()
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        path = str(directory / (prefix + uuid.uuid4().hex + ".png"))
        if self.nav.shot(path) is not True or not Path(path).is_file():
            raise StorySubmitError("赛果现场截图失败，保留原任务")
        return path

    def read_page(self, frame):
        """赛果帧与返回帧共用的页身份：先认赛果页，再交播放器判据认返回帧。"""
        page = read_race_result_page(frame, ocr_saved_frame=self.nav.ocr_saved_frame)
        if page == RESULT_PAGE:
            return page
        return read_story_player_page(frame, ocr_saved_frame=self.nav.ocr_saved_frame).page

    def land_race_result(self, directory):
        """落一张赛果帧；当前屏读不出赛果页即返回 None（本次仍待比赛），不兜底。"""
        frame = self._named_frame(directory, "race-result-")
        if self.read_page(frame) != RESULT_PAGE:
            return None
        return frame

    def land_return(self, directory, expected):
        """等返回帧落到 expected 页；预算内只在页未到时重拍，不重发任何输入。"""
        for _ in range(RESULT_FRAME_ATTEMPTS):
            frame = self._named_frame(directory, "return-")
            page = self.read_page(frame)
            if page == expected:
                return frame
            self.sleep(1)
        raise StorySubmitError(f"赛果后返回帧未到{expected}({page})，保留原任务")

    def _free_checked(self, active, proof):
        """免费及无消费证据前置：不成立则不取新控件、不定坐标、不派发。"""
        if self._free_evidence is None:
            return proof.free is True and proof.no_spend_confirmed is True
        try:
            allowed = self._free_evidence(active, proof)
        except Exception as exc:
            raise StorySubmitError("免费及无消费证据核验失败，禁止开播") from exc
        return allowed is True

    def read_open(self, job):
        """仅检查确认弹窗身份、唯一無語音/OK控件及無語音选中态；免费/未读/无消费由上层核实注入。"""
        frame = self._shot("story_open_confirm")
        match = match_confirmation(self.nav.ocr_saved_frame, frame)
        if self._open_guard is not None:
            try:
                allowed = self._open_guard(job, frame)
            except Exception as exc:
                raise StorySubmitError("开播额外核验失败，禁止开播") from exc
            if allowed is not True:
                raise StorySubmitError("开播额外核验未通过，禁止开播")
        # 原确认帧摘要与無語音选中态随证据留存，防止开播时被相邻话的同布局帧替换。
        self._open_evidence = (str(frame), frame_digest(frame), match.novoice_selected)
        now = _now()
        return StoryOpenConfirmation(
            kind=job.kind, target=job.target, revision=job.revision,
            confirmed=True, free=True, unlocked=True, unread=True,
            no_spend_confirmed=True, skip_available=True, rewards_supported=True,
            serial_owner_confirmed=self.serial_owner, evidence=frame,
            observed_at=now, valid_until=now + timedelta(seconds=20),
        )

    def open_once(self, active, proof):
        """先核免费证据/时限/原帧绑定，再复用或补齐無語音选中态，最后派发已绑定 OK 控件。"""
        self._ensure_device_ready()
        free_ok = self._free_checked(active, proof)
        if free_ok is not True:
            raise StorySubmitError("缺少免费及无消费证据，禁止确认开播")
        if _now() >= proof.valid_until:
            raise StorySubmitError("开播证据已过期，禁止派发")
        if self._open_evidence is None:
            raise StorySubmitError("缺少开播原确认帧摘要，禁止确认开播")
        evidence, evidence_sha, proven_selection = self._open_evidence
        if (str(proof.evidence) != evidence
                or frame_digest(proof.evidence) != evidence_sha):
            raise StorySubmitError("开播原确认帧已变化或不属于本次现场")
        # 原确认帧先自证页身份、唯一無語音与OK；选中态只从该帧像素读取。
        proven = match_confirmation(self.nav.ocr_saved_frame, evidence)
        if proven.novoice_selected != proven_selection:
            raise StorySubmitError("开播原确认帧选中态读回不一致，禁止确认开播")
        if proven.novoice_selected == NOVOICE_SELECTED:
            # 已证选中态与已绑定画面一起复用：不重复点选無語音，也不引入切换后的新坐标。
            match = proven
        else:
            if proven.novoice_box is None:
                raise StorySubmitError("无语音控件缺失，禁止开播")
            self.nav.tap_box({"box": list(proven.novoice_box), "text": "無語音"},
                             f"选择无语音({active.target})", wait=0.5)
            try:
                self._ensure_device_ready()
            except Exception as exc:
                raise StorySubmitError("设备未就绪，禁止确认开播") from exc
            if _now() >= proof.valid_until:
                raise StorySubmitError("开播证据已过期，禁止确认开播")
            # 切换后的新帧必须自证同一确认画面且無語音已选中；缺任一项就停在OK之前。
            frame = self._shot("story_before_open_ok")
            if (Path(frame).resolve() == Path(evidence).resolve()
                    or frame_digest(frame) == evidence_sha):
                raise StorySubmitError("无语音切换后确认帧陈旧或重用，禁止确认开播")
            verify_binding(evidence, frame)
            match = match_confirmation(self.nav.ocr_saved_frame, frame,
                                       require_novoice_selected=True)
        if _now() >= proof.valid_until:
            raise StorySubmitError("开播证据已过期，禁止确认开播")

        def free_now():
            return free_ok is True and self._free_checked(active, proof) is True

        # 派发前由 ControlDispatch 再核时限、父 guard 与重新求值的免费证据；给出父 Engine
        # 受限会话时，同一次派发槽里由 OKFinalCheck 从同一新帧重读唯一 OK 框并只返回字面
        # True（新框随动作参数进派发），会话拒绝或复核不成立就不再派发，也不退回独立 IPC。
        native = None
        if self._restricted is not None:
            check = OKFinalCheck(
                match=match, ocr_saved_frame=self.nav.ocr_saved_frame,
                free_evidence=free_now, deadline=proof.valid_until.timestamp(),
                guard=self._guard)
            native = self._restricted.bind(check)
        dispatch = ControlDispatch(
            nav=self.nav,
            free_evidence=free_now,
            deadline=proof.valid_until.timestamp(), guard=self._guard, native=native)
        dispatch.arm(match)
        dispatch.dispatch(match, why=f"确认免费开播({active.target})", wait=2.5)

    def read_plan(self, job):
        loading_roi = (375, 1200, 280, 65)
        for _ in range(8):
            frame = self._shot("story_plan")
            listing = read_story_player_page(frame, ocr_saved_frame=self.nav.ocr_saved_frame)
            if listing.page == "story_playing":
                break
            loading = self.nav.ocr_saved_frame(frame, loading_roi, scale=4)
            if line_text(loading, loading_roi) != "NowLoading":
                raise StorySubmitError(f"剧情尚未进入播放界面({listing.page})，禁止生成跳过计划")
            self.sleep(1)
        else:
            raise StorySubmitError("剧情加载观察预算耗尽，保留原开播意图，不重发输入")
        now = _now()
        return StoryPlanEvidence(
            kind=job.kind, target=job.target, revision=job.revision,
            job_id=job.id, job_token=job.token,
            confirmed=True, original_execution_confirmed=True,
            free=True, unlocked=True, no_spend_confirmed=True,
            serial_owner_confirmed=self.serial_owner, evidence=frame,
            observed_at=now, valid_until=now + timedelta(seconds=20),
            specs=(
                StoryActionSpec("skip", "player_menu"),
                StoryActionSpec("skip", "menu_skip_button"),
                StoryActionSpec("reward", "reward_close_button"),
            ),
            flow_complete=True,
        )

    def read_followup(self, job):
        frame = self._shot("story_followup")
        listing = read_story_player_page(frame, ocr_saved_frame=self.nav.ocr_saved_frame)
        if self._is_catalog_list(frame):
            return None
        if listing.page != "story_continue_confirm":
            raise StorySubmitError(f"领奖后既非目录也非续播确认({listing.page})，保留原任务")
        now = _now()
        return StoryPlanEvidence(
            kind=job.kind, target=job.target, revision=job.revision,
            job_id=job.id, job_token=job.token,
            confirmed=True, original_execution_confirmed=True,
            free=True, unlocked=True, no_spend_confirmed=True,
            serial_owner_confirmed=self.serial_owner, evidence=frame,
            observed_at=now, valid_until=now + timedelta(seconds=20),
            specs=(StoryActionSpec("reward", "continue_cancel_button"),),
            flow_complete=True,
        )

    def read_confirmation(self, job, action):
        frame = self._shot(f"story_step{action.ordinal}_confirm")
        listing = read_story_player_page(frame, ocr_saved_frame=self.nav.ocr_saved_frame)
        if action.control == "player_menu":
            if listing.page != "story_playing":
                raise StorySubmitError(f"菜单尚未待点({listing.page})")
        elif action.control == "menu_skip_button":
            if listing.page != "story_player_menu" or listing.skip_box is None:
                raise StorySubmitError(f"播放器菜单跳过按钮未就绪({listing.page})")
        elif action.control == "reward_close_button":
            if listing.page != "story_reward_receipt":
                raise StorySubmitError(f"领取完毕弹窗未就绪({listing.page})")
            self._last_reward_amount = listing.reward_amount
        elif action.control == "continue_cancel_button":
            if listing.page != "story_continue_confirm":
                raise StorySubmitError(f"连续播放取消尚未就绪({listing.page})")
        else:
            raise StorySubmitError("未知剧情动作控制")
        now = _now()
        return StoryActionConfirmation(
            kind=job.kind, target=job.target, revision=job.revision,
            job_id=job.id, job_token=job.token,
            confirmed=True, original_execution_confirmed=True,
            free=True, unlocked=True, no_spend_confirmed=True,
            serial_owner_confirmed=self.serial_owner, evidence=frame,
            observed_at=now, valid_until=now + timedelta(seconds=20),
            ordinal=action.ordinal, action_kind=action.kind,
            control=action.control, action_token=action.token,
            control_available=True, not_applied=True,
        )

    def click_once(self, job, action, proof):
        self._ensure_device_ready()
        if _now() >= proof.valid_until:
            raise StorySubmitError("单步确认证据已过期，禁止点击")
        if action.control == "player_menu":
            self.nav.tap_box({"box": PLAYER_MENU_BUTTON_BOX, "text": "菜單"},
                             f"打开剧情右下角菜单({job.target})", wait=1.5)
        elif action.control == "menu_skip_button":
            listing = read_story_player_page(
                proof.evidence, ocr_saved_frame=self.nav.ocr_saved_frame)
            if listing.page != "story_player_menu" or listing.skip_box is None:
                raise StorySubmitError("跳过按钮原帧复核失败")
            self.nav.tap_box({"box": list(listing.skip_box), "text": "跳過"},
                             f"点击剧情跳过({job.target})", wait=2.0)
        elif action.control == "reward_close_button":
            closes = self.nav.ocr_saved_frame(
                proof.evidence, PLAYER_REGIONS["reward_close"], scale=4)
            hits = [b for b in closes if b.get("text", "").strip() == "關閉"
                    and b.get("score", 0) >= 0.9]
            if len(hits) != 1:
                raise StorySubmitError("领取完毕关闭按钮未核实")
            self.nav.tap_box(hits[0], f"关闭领取完毕({job.target})", wait=2.0)
        elif action.control == "continue_cancel_button":
            listing = read_story_player_page(proof.evidence, ocr_saved_frame=self.nav.ocr_saved_frame)
            if listing.page != "story_continue_confirm":
                raise StorySubmitError("连续播放原帧未核实")
            roi = PLAYER_REGIONS["continue_cancel"]
            blocks = self.nav.ocr_saved_frame(proof.evidence, roi, scale=4)
            if line_text(blocks, roi) != "取消" or len(blocks) != 1:
                raise StorySubmitError("连续播放取消控件未核实")
            self.nav.tap_box(blocks[0], "取消连续播放回到原目录", wait=4.0)
        else:
            raise StorySubmitError("未知剧情点击控制")

    def _is_catalog_list(self, frame):
        player_page = read_story_player_page(
            frame, ocr_saved_frame=self.nav.ocr_saved_frame).page
        if player_page in ("story_playing", "story_player_menu",
                           "story_reward_receipt", "story_continue_confirm"):
            return False
        page = read_story_page(frame, ocr_saved_frame=self.nav.ocr_saved_frame).page
        if page == "story_chapter1_episodes":
            return True
        if page == "story_play_confirm":
            return False
        top_roi = (10, 5, 220, 55)
        bookmark_roi = (560, 1055, 130, 55)
        top_blocks = [b for b in self.nav.ocr_saved_frame(frame, top_roi, scale=3)
                      if b.get("text", "").strip()]
        back_blocks = self.nav.ocr_saved_frame(frame, REGIONS["back"], scale=4)
        bookmarks = [b for b in self.nav.ocr_saved_frame(frame, bookmark_roi, scale=3)
                     if b.get("text", "").strip()]
        try:
            return (len(top_blocks) == 1 and bool(line_text(top_blocks, top_roi))
                    and line_text(back_blocks, REGIONS["back"]) == "返回"
                    and len(bookmarks) == 1
                    and line_text(bookmarks, bookmark_roi) == "書籤設定")
        except ValueError:
            return False

    def read_result(self, job, action):
        frame = self._shot(f"story_step{action.ordinal}_result")
        listing = read_story_player_page(frame, ocr_saved_frame=self.nav.ocr_saved_frame)
        if action.control == "player_menu":
            ok = listing.page == "story_player_menu"
        elif action.control == "menu_skip_button":
            ok = listing.page == "story_reward_receipt"
            if ok:
                self._last_reward_amount = listing.reward_amount
        elif action.control == "reward_close_button":
            ok = listing.page == "story_continue_confirm" or self._is_catalog_list(frame)
        elif action.control == "continue_cancel_button":
            ok = self._is_catalog_list(frame)
        else:
            ok = False
        if not ok:
            raise StorySubmitError(f"单步动作({action.control})结果尚未核实({listing.page})")
        now = _now()
        return StoryActionResult(
            kind=job.kind, target=job.target, revision=job.revision,
            job_id=job.id, job_token=job.token,
            confirmed=True, original_execution_confirmed=True,
            free=True, unlocked=True, no_spend_confirmed=True,
            serial_owner_confirmed=self.serial_owner, evidence=frame,
            observed_at=now, valid_until=now + timedelta(seconds=20),
            ordinal=action.ordinal, action_kind=action.kind,
            control=action.control, action_token=action.token,
            applied=True, result_chain_confirmed=True,
        )

    def cancel_continue_once(self):
        """在确认连续播放弹窗停留时，独立的非重复取消退出路径（不影响原账本跳过+领奖链）。"""
        frame = self._shot("story_cancel_continue")
        listing = read_story_player_page(frame, ocr_saved_frame=self.nav.ocr_saved_frame)
        if listing.page != "story_continue_confirm":
            return False
        cancels = self.nav.ocr_saved_frame(frame, PLAYER_REGIONS["continue_cancel"], scale=4)
        hits = [b for b in cancels if b.get("text", "").strip() == "取消"
                and b.get("score", 0) >= 0.9]
        if len(hits) != 1:
            raise StorySubmitError("连续播放取消按钮未核实")
        self.nav.tap_box(hits[0], "取消连续播放回到目录", wait=1.5)
        return True

    def read_completion(self, job, *, actions=None):
        """纯只读完成核验；绝不点击设备。"""
        frame = self._shot("story_completion")
        listing = read_story_player_page(frame, ocr_saved_frame=self.nav.ocr_saved_frame)
        if listing.page == "story_continue_confirm":
            raise StorySubmitError("仍停留在连续播放确认弹窗，需先取消确认再只读归档")
        if not self._is_catalog_list(frame):
            raise StorySubmitError("未回到故事列表，不能归档剧情完成")
        if actions is None and self.queue is not None:
            actions = self.queue.actions(job)
        actions = tuple(actions or ())
        now = _now()
        return StoryExecutionCompletion(
            kind=job.kind, target=job.target, revision=job.revision,
            job_id=job.id, job_token=job.token,
            confirmed=True, original_execution_confirmed=True,
            free=True, unlocked=True, no_spend_confirmed=True,
            serial_owner_confirmed=self.serial_owner, evidence=frame,
            observed_at=now, valid_until=now + timedelta(seconds=20),
            completed=True, skipped=True, rewards_claimed=True,
            action_tokens=tuple(a.token for a in actions),
            action_results=tuple(a.result for a in actions),
        )
