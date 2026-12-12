"""已取证月光赏EXTREME路线；逐步导航到最终确认，不自动创建/提交批次。

调用方在整个导航和提交期间持DeviceLease。导航上下文与原请求持久绑定：
重启仅核原期望后继；部分输入停在旧页时保守停手，不重发点击。
CLI只导航，不调用click_final_once，不消费票券。
"""
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import time
import uuid

try:
    from .daily_race_entry_ocr import read_race_hub_entry, read_daily_hub_entry, read_moonlight_entry
    from .daily_race_vision import identify
    from .daily_date_notice import stop_for_date_notice
    from .daily_home_identity import identify_home
    from .daily_home_start import verify_home_start
    from .daily_race_content import read_batch_mode
    from .daily_race_probe import (CONTENT_REGIONS, read_daily_hub_tickets, require_paused_idle,
                                   scaled_roi_reader)
    from .daily_race_plan import (FIRST_CARD_POINT, SELECTION_DECIDE_POINT, NeedsReview, game_day)
    from .daily_batch_submit import DailyEntryEvidence
    from .daily_final_confirmation import read_final_evidence
    from .daily_race_control_ocr import read_control
except ImportError:
    from daily_race_entry_ocr import read_race_hub_entry, read_daily_hub_entry, read_moonlight_entry
    from daily_race_vision import identify
    from daily_date_notice import stop_for_date_notice
    from daily_home_identity import identify_home
    from daily_home_start import verify_home_start
    from daily_race_content import read_batch_mode
    from daily_race_probe import (CONTENT_REGIONS, read_daily_hub_tickets, require_paused_idle,
                                  scaled_roi_reader)
    from daily_race_plan import (FIRST_CARD_POINT, SELECTION_DECIDE_POINT, NeedsReview, game_day)
    from daily_batch_submit import DailyEntryEvidence
    from daily_final_confirmation import read_final_evidence
    from daily_race_control_ocr import read_control


try:
    from .daily_difficulty_catalog import validate_catalog, require_available
    from .daily_race_settle import require_supported_layout
    from .daily_normal_layout import normal_cost, read_normal_confirmation
    from .daily_batch_submit import DailyFinalEvidence
except ImportError:
    from daily_difficulty_catalog import validate_catalog, require_available
    from daily_race_settle import require_supported_layout
    from daily_normal_layout import normal_cost, read_normal_confirmation
    from daily_batch_submit import DailyFinalEvidence

ROOT = Path(__file__).resolve().parents[1]
NORMAL_STEPS = ("normal_scrolled", "normal_entry", "normal_selection", "normal_quantity_2", "normal_quantity_1")


class DailyRaceNavigation:
    def __init__(self, nav, directory, *, clock=None, difficulty=None, difficulty_catalog=None, request_identity=None, selection_handoff=None, recovery_guard=lambda: True, expected_tickets=None):
        self.recovery_guard = recovery_guard
        self.expected_tickets = expected_tickets
        self.confirmation_digest = None
        self.selection_handoff = selection_handoff
        self.difficulty = difficulty
        self.catalog = difficulty_catalog
        self.request_identity = request_identity
        self.runner_verified = False
        self.selection_intent = False
        self.nav = nav
        self.directory = Path(directory)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.day = game_day(self.clock())
        self.expected_page = None
        self.tickets = None
        self.ready = False
        self.exhausted = False
        self.date_interrupted = False
        self.journal = self.directory / "navigation.json"
        if self.journal.exists():
            try:
                state = json.loads(self.journal.read_text(encoding="utf8"))
                if (state["schema"], state["identity"], state["day"], state["difficulty"]) != (
                        "daily-navigation/1", request_identity, self.day, difficulty):
                    raise ValueError("identity")
                self.expected_page = state["expected_page"]
                self.tickets = state["tickets"]
                self.runner_verified = state["runner_verified"]
                self.selection_intent = state["selection_intent"]
                if self.expected_page not in ("race_hub","daily_hub","daily_events","daily_difficulties","daily_entry","daily_selection","daily_batch_confirm") + (NORMAL_STEPS if difficulty == "normal" else ()):
                    raise ValueError("page")
                if self.tickets is not None and (type(self.tickets) is not int or not 0 <= self.tickets <= 3):
                    raise ValueError("tickets")
                if type(self.runner_verified) is not bool or type(self.selection_intent) is not bool:
                    raise ValueError("runner")
            except (ValueError,KeyError,TypeError) as exc:
                raise NeedsReview("原导航日志不符，不重建或重放") from exc

        handoff_file = self.directory / "selection-handoff.json"
        if handoff_file.exists():
            if (selection_handoff is None or not self.journal.exists()
                or json.loads(handoff_file.read_text(encoding="utf8")) != selection_handoff.binding()):
                raise NeedsReview("原候选交接缺状态或身份不符，不重建")
        elif selection_handoff is not None and self.journal.exists():
            raise NeedsReview("不能将新交接附到已有导航")

    def _expect(self, page):
        try:
            from .task_click_chain import _write_journal
        except ImportError:
            from task_click_chain import _write_journal
        self.expected_page = page
        self.directory.mkdir(parents=True, exist_ok=True)
        _write_journal(self.journal, dict(schema="daily-navigation/1", identity=self.request_identity,
            day=self.day, difficulty=self.difficulty, expected_page=page,
            tickets=self.tickets, runner_verified=self.runner_verified, selection_intent=self.selection_intent))

    def _capture(self, *, filename=None):
        try:
            from .task_input_gate import wait_ready
        except ImportError:
            from task_input_gate import wait_ready
        wait_ready()
        self.directory.mkdir(parents=True, exist_ok=True)
        frame = self.directory / (filename or ("navigate_" + uuid.uuid4().hex + ".png"))
        observed = self.clock()
        if game_day(observed) != self.day:
            raise NeedsReview("导航已跨游戏日，重新核实入口")
        if self.nav.shot(str(frame)) is not True:
            raise NeedsReview("截图失败，保留当前页面")
        return str(frame), observed

    def _resume_directory(self):
        """只导航到原先已登记的目录检查点；不重进选人、不触及参赛。"""
        from connection_recovery import REVIEW_RC
        target = self.expected_page
        if self.difficulty == "normal":
            raise SystemExit(REVIEW_RC)
        if target is None and self.selection_handoff is None:
            return
        if (target not in ("race_hub", "daily_hub", "daily_events", "daily_difficulties")
                or self.selection_intent or self.selection_handoff is not None):
            raise SystemExit(REVIEW_RC)
        original = self.journal.read_bytes()
        request = self.directory.parent / "request.json"
        binding = request.read_bytes()
        state, req = json.loads(original), json.loads(binding)
        if ((state["identity"], state["expected_page"], state["day"], state["difficulty"],
             state["selection_intent"], state["tickets"]) !=
            (self.request_identity, target, self.day, self.difficulty, False, self.tickets)
            or (req["schema"], req["operation_id"], req["race"], req["day"], req["difficulty"]) !=
            ("daily-navigation-request/1", self.request_identity.removeprefix("daily:"),
             "moonlight", self.day, self.difficulty)):
            raise SystemExit(REVIEW_RC)

        def check():
            if (not self.recovery_guard() or self.date_interrupted or game_day(self.clock()) != self.day
                    or self.journal.read_bytes() != original or request.read_bytes() != binding):
                raise SystemExit(REVIEW_RC)

        frame, _ = self._capture()
        if not verify_home_start(frame, self.nav.ocr_saved_frame):
            raise SystemExit(REVIEW_RC)
        check()
        self.nav.tap(541, 1227, wait=2)
        if target != "race_hub":
            check()
            self.nav.tap(201, 1082, wait=2)
        if target in ("daily_events", "daily_difficulties"):
            frame, _ = self._capture()
            block = read_daily_hub_entry(frame, ocr_saved_frame=self.nav.ocr_saved_frame)
            # 续核也只认同一新帧的 1×/2×/3× 一致结果，退回单尺度 3× 会重演 12-09 误读。
            tickets = read_daily_hub_tickets(frame, self.nav.ocr_saved_frame)
            if self.tickets is not None and tickets != self.tickets:
                raise SystemExit(REVIEW_RC)
            check()
            self.nav.tap_box(block, why="每日竞赛OCR入口", wait=2)
        if target == "daily_difficulties":
            frame, _ = self._capture()
            block = read_moonlight_entry(frame, ocr_saved_frame=self.nav.ocr_saved_frame)
            check()
            self.nav.tap_box(block, why="月光赏OCR入口", wait=2)
        check()
        frame, _ = self._capture()
        if identify(frame)["sid"] != target:
            raise SystemExit(REVIEW_RC)
        check()

    def _home_to_daily_hub(self, initial_frame=None):
        """live285首页坐标与live316入口框；中途不按按钮逐次OCR。"""
        try:
            from .task_click_chain import run_click_chain
            from .task_input_gate import wait_ready
            from .task_loading_monitor import GameCheckpointFailed
        except ImportError:
            from task_click_chain import run_click_chain
            from task_input_gate import wait_ready
            from task_loading_monitor import GameCheckpointFailed
        if not self.request_identity:
            raise NeedsReview("首页固定段缺少原请求身份")
        journal = self.directory / "home-to-daily-hub.json"
        first = [initial_frame]
        def start():
            frame = first.pop() if first else None
            if frame is None:
                frame, _ = self._capture()
            return verify_home_start(frame, self.nav.ocr_saved_frame)
        def checkpoint(_):
            frame, _ = self._capture()
            page = identify(frame)["sid"]
            if page == "date_changed":
                self.date_interrupted = True
                stop_for_date_notice(frame, ocr_saved_frame=self.nav.ocr_saved_frame)
            if page != "daily_hub":
                return False
            try:
                read_daily_hub_entry(frame, ocr_saved_frame=self.nav.ocr_saved_frame)
                tickets = read_daily_hub_tickets(frame, self.nav.ocr_saved_frame)
            except (ValueError, NeedsReview):
                return False
            self.tickets = tickets
            self._expect("daily_hub")
            return True
        def failed():
            raise GameCheckpointFailed("每日首页固定段三次检查未达，交父Engine恢复")
        # 先锁定后继。即使链日志尚未保存即退出，也不回首页重发。
        self._expect("daily_hub")
        result = run_click_chain(self.nav, task_id=self.request_identity + ":home-entry",
            start_check=start,
            segments=[("home-race-daily", [(541,1227,2),(201,1082,2)], "daily-hub-tickets")],
            checkpoint=checkpoint, recover=lambda *_: time.sleep(1), restart_home=failed,
            journal=journal, guard=lambda: not self.date_interrupted and game_day(self.clock()) == self.day,
            wait_ready=wait_ready, after_relogin=self._resume_directory)
        if result["status"] != "completed":
            failed()
        return "daily_hub"

    def advance_once(self):
        """逐页导航；选人使用固定段，消费确认页仅报告ready。"""
        if self.date_interrupted:
            raise NeedsReview("日切后原导航已终止，必须重新核实入口")
        if self.exhausted:
            return "exhausted"
        if self.ready:
            return "ready"
        try:
            self.catalog = validate_catalog(self.catalog, race="moonlight")
            require_available(self.catalog, self.difficulty)
        except ValueError as exc:
            raise NeedsReview("缺少用户明确选择或实际难度目录") from exc
        if self.difficulty not in ("extreme", "normal"):
            raise NeedsReview("所选难度尚无导航和结算实机证据")
        entry_chain = self.directory / "home-to-daily-hub.json"
        if self.expected_page == "daily_hub" and entry_chain.exists():
            state = json.loads(entry_chain.read_text(encoding="utf8"))
            if state.get("status") != "completed":
                return self._home_to_daily_hub()
        frame, observed = self._capture()
        page = identify(frame)["sid"]
        if page == "date_changed":
            self.date_interrupted = True
            self.tickets = None
            self.ready = False
            stop_for_date_notice(frame,ocr_saved_frame=self.nav.ocr_saved_frame)
        if self.difficulty == "normal" and (
                self.expected_page in NORMAL_STEPS
                or (self.expected_page, page) in (("daily_difficulties", "daily_difficulties"),
                                                  ("daily_batch_confirm", "daily_batch_confirm"))):
            return self._advance_normal(frame, observed)
        if self.selection_handoff is not None:
            if self.expected_page is None and page != "daily_selection":
                raise NeedsReview("交接起点必须是已筛选候选页，不返回重导航")
            if self.expected_page is not None and page != self.expected_page:
                raise NeedsReview("候选交接未到原预期页面，保留现场")
        if page == "unknown":
            from connection_recovery import child_frame_checkpoint
            if child_frame_checkpoint(frame, lambda: self.recovery_guard() and not self.date_interrupted and game_day(self.clock()) == self.day):
                self._resume_directory()
                return "waiting"
            if self.expected_page is None and identify_home(frame)["sid"] == "home":
                return self._home_to_daily_hub(frame)
            return "waiting"
        if self.expected_page is None:
            if self.selection_handoff is not None:
                blocks=self.nav.ocr_saved_frame(frame,(0,0,720,1280),scale=1)
                self.selection_handoff.verify_candidate(frame,blocks,observed,self.clock())
                try:
                    from .task_click_chain import _write_journal
                except ImportError:
                    from task_click_chain import _write_journal
                _write_journal(self.directory/"selection-handoff.json",self.selection_handoff.binding())
                self.tickets=3  # 仅交接预期；最终扣票弹窗仍须独立证实3票/免费。
                self._expect("daily_selection")
            elif page not in ("race_hub", "daily_hub"):
                raise NeedsReview("缺少原导航上下文，请从竞赛大厅或每日挑战入口开始")
        elif page != self.expected_page:
            raise NeedsReview("导航未到预期页面，保留现场；不重放上一点击")

        read_roi = scaled_roi_reader(self.nav.ocr_saved_frame)
        if page == "race_hub":
            try:
                block = read_race_hub_entry(frame,ocr_saved_frame=self.nav.ocr_saved_frame)
            except ValueError as exc:
                raise NeedsReview("竞赛大厅每日挑战文字未核实，不点击") from exc
            self._expect("daily_hub")
            self.nav.tap_box(block,why="每日挑战OCR入口",wait=2)
            return "daily_hub"
        elif page == "daily_hub":
            try:
                block = read_daily_hub_entry(frame,ocr_saved_frame=self.nav.ocr_saved_frame)
            except ValueError as exc:
                raise NeedsReview("每日挑战三处页面文字或竞赛入口未核实，不读票或点击") from exc
            # 整链统一：同一大厅帧 1×/2×/3× 全取后表决，12-09 真帧 3× 误读 "213" 即在此失配。
            self.tickets = read_daily_hub_tickets(frame, self.nav.ocr_saved_frame)
            if self.expected_tickets is not None and self.tickets != self.expected_tickets:
                raise NeedsReview("新大厅实读票数与原 NORMAL 批次扣票凭证不连续")
            if self.tickets == 0:
                self.exhausted = True
                return "exhausted"
            if self.difficulty == "normal":
                require_supported_layout("moonlight", self.difficulty, self.tickets,
                                         target_count=normal_cost(self.tickets))
                return self._normal_input(observed, "daily_events", self.nav.tap_box,
                                          block, why="每日竞赛OCR入口", wait=2)
            require_supported_layout("moonlight", self.difficulty, self.tickets)
            self._expect("daily_events")
            self.nav.tap_box(block,why="每日竞赛OCR入口",wait=2)
            return "daily_events"
        elif page == "daily_events":
            try:
                block = read_moonlight_entry(frame,ocr_saved_frame=self.nav.ocr_saved_frame)
            except ValueError as exc:
                raise NeedsReview("每日赛事目录或月光赏文字未核实，不点击") from exc
            if self.difficulty == "normal":
                return self._normal_input(observed, "daily_difficulties", self.nav.tap_box,
                                          block, why="月光赏OCR入口", wait=2)
            self._expect("daily_difficulties")
            self.nav.tap_box(block,why="月光赏OCR入口",wait=2)
            return "daily_difficulties"
        elif page == "daily_difficulties":
            # 页面身份证据含EXTREME可用彩色锚点；旧目录available不能代替本次新帧。
            next_page, control = "daily_entry", self.difficulty
        elif page == "daily_entry":
            if read_batch_mode(read_roi(frame, CONTENT_REGIONS["daily_entry"])) is not True:
                raise NeedsReview("一并参赛未开启，保留现场")
            next_page, control = "daily_selection", "entry"
        elif page == "daily_selection":
            if not self.request_identity:
                raise NeedsReview("缺少原导航身份，不能筛选或选人")
            try:
                from .race_character_filter import filter_race_characters, verify_first_candidate, read_race_requirements
                from .task_input_gate import wait_ready
            except ImportError:
                from race_character_filter import filter_race_characters, verify_first_candidate, read_race_requirements
                from task_input_gate import wait_ready
            def candidates(p, blocks):
                return identify(p)["sid"] == "daily_selection" and verify_first_candidate(p, blocks)
            if self.selection_handoff is None:
                result = filter_race_characters(self.nav, self.directory / "runner-filter",
                    request_identity=self.request_identity, guard=lambda: game_day(self.clock()) == self.day,
                    wait_ready=wait_ready, verify_candidates=candidates)
            else:
                result = None  # 交接不伪造筛选完成状态；下方重新核赛事和候选。

            # 原筛选完成记录只证明原请求；每次都用新帧核候选和当前赛事。
            frame, observed = self._capture()
            blocks = self.nav.ocr_saved_frame(frame, (0,0,720,1280), scale=1)
            if ((self.selection_handoff is None and result.get("candidates_verified") is not True)
                    or not candidates(frame, blocks)):
                raise NeedsReview("筛选后候选或赛事未核实")
            def verify_race(p, current_blocks, at):
                if self.selection_handoff is not None:
                    self.selection_handoff.verify_candidate(p,current_blocks,at,self.clock())
                elif (identify(p)["sid"] != "daily_selection"
                        or read_race_requirements(current_blocks) != result.get("requirements")):
                    raise NeedsReview("当前候选赛事与原筛选不符，不选人或决定")
            # 完成回执不能证明后来新帧仍属原赛事；未知读取也必须在首卡输入前停止。
            verify_race(frame, blocks, observed)
            # 保留原固定段与未决意图；决定前另核赛事，防止首卡后切到其他赛事。
            try:
                from .task_click_chain import run_click_chain
                from .task_loading_monitor import GameCheckpointFailed
            except ImportError:
                from task_click_chain import run_click_chain
                from task_loading_monitor import GameCheckpointFailed
            self.selection_intent = True
            self._expect("daily_batch_confirm")
            def checkpoint(_):
                p, at = self._capture()
                if identify(p)["sid"] != "daily_batch_confirm":
                    return False
                self._confirmation(p, at)
                self.runner_verified = True
                self._expect("daily_batch_confirm")
                return True
            def failed():
                raise GameCheckpointFailed("每日选人检查点三次未达")
            def selection_guard():
                if self.selection_handoff is not None:
                    self.selection_handoff.require_ready()
                    if not observed <= self.clock() < observed + timedelta(seconds=30):
                        raise NeedsReview("候选新帧已过期，不派发选择")
                return game_day(self.clock()) == self.day
            navigation = self
            class CheckedSelectionNavigation:
                def tap(self, x, y, wait):
                    if (x,y) == SELECTION_DECIDE_POINT:
                        p, at = navigation._capture()
                        current_blocks = navigation.nav.ocr_saved_frame(p, (0,0,720,1280), scale=1)
                        verify_race(p, current_blocks, at)
                        if not selection_guard():
                            raise NeedsReview("决定前导航已跨游戏日")
                    return navigation.nav.tap(x,y,wait=wait)
            run_click_chain(CheckedSelectionNavigation(), task_id=self.request_identity, start_check=lambda: True,
                segments=[("first-runner-and-decide",[(*FIRST_CARD_POINT,2),(*SELECTION_DECIDE_POINT,2)],"final-confirmation")],
                checkpoint=checkpoint, recover=lambda *_: time.sleep(1), restart_home=failed,
                journal=self.directory / "selection-chain.json",
                guard=selection_guard, wait_ready=wait_ready)
            return "daily_batch_confirm"
        elif page == "daily_batch_confirm":
            if not self.selection_intent:
                raise NeedsReview("缺少原选人段意图，不能认领确认页")
            if self.selection_handoff is not None and not self.runner_verified:
                raise NeedsReview("候选交接缺少原选人确认检查点，保留未决输入")
            self._confirmation(frame, observed)
            self.runner_verified = True
            self._expect("daily_batch_confirm")
            self.ready = True
            return "ready"
        else:
            raise NeedsReview("不支持的每日竞赛导航页面")

        block = read_control(frame, control, ocr_saved_frame=self.nav.ocr_saved_frame)
        if not observed <= self.clock() < observed + timedelta(seconds=30) or game_day(self.clock()) != self.day:
            raise NeedsReview("导航控制读取超时或跨日，不点击")
        # 先推进期待页面：输入异常后旧页面也不能触发重复点击。
        self._expect(next_page)
        self.nav.tap_box(block, why="每日竞赛OCR控制:" + control, wait=2)
        return next_page

    def _require_normal_frame(self, observed):
        now = self.clock()
        if (not observed <= now < observed + timedelta(seconds=30)
                or game_day(now) != self.day or not self.recovery_guard()):
            raise NeedsReview("NORMAL 导航帧过期、跨日或原请求变化")

    def _normal_input(self, observed, next_page, action, *args, **kwargs):
        self._require_normal_frame(observed)
        self._expect(next_page)
        self._require_normal_frame(observed)
        if action(*args, **kwargs) is False:
            raise NeedsReview("NORMAL 导航输入回执未知，保留原意图")
        return next_page

    def _advance_normal(self, frame, observed):
        from daily_catalog_checkpoint import locate_difficulty_card, read_normal_entry
        from daily_normal_preview import verify_minus

        read = self.nav.ocr_saved_frame
        step = self.expected_page
        require_supported_layout("moonlight", "normal", self.tickets, target_count=normal_cost(self.tickets))
        if step in ("daily_difficulties", "normal_scrolled"):
            layout, block = locate_difficulty_card(frame, "NORMAL", read)
            if step == "daily_difficulties" and layout == "moonlight_top":
                return self._normal_input(observed, "normal_scrolled", self.nav.swipe,
                                          650, 970, 650, 650, 600)
            if layout != "moonlight_bottom" or block is None:
                raise NeedsReview("滚动后未核实 NORMAL 卡片")
            return self._normal_input(observed, "normal_entry", self.nav.tap_box,
                                      block, why="NORMAL 难度原框", wait=2)
        if step == "normal_entry":
            _, block = read_normal_entry(frame, read)
            return self._normal_input(observed, "normal_selection", self.nav.tap_box,
                                      block, why="NORMAL 详情参赛入口", wait=2)
        if step == "normal_selection":
            return self._select_normal_runner()
        if not self.selection_intent or not self.runner_verified:
            raise NeedsReview("NORMAL 确认缺少原候选和决定回执")
        selected = {"normal_quantity_2": 2, "normal_quantity_1": 1}.get(step, self.tickets)
        read_normal_confirmation(frame, read, self.tickets, selected=selected)
        self._require_normal_frame(observed)
        if selected == normal_cost(self.tickets):
            self.ready = True
            return "ready"
        verify_minus(frame)
        return self._normal_input(observed, f"normal_quantity_{selected - 1}",
                                  self.nav.tap, 197, 648, wait=2)

    def _select_normal_runner(self):
        from daily_normal_preview import (REQUIREMENTS, filter_tab, first_card_selected, list_scroll_top,
                                          race_requirements, selected_aptitude, selection_page)
        from race_character_filter import filter_race_characters, verify_first_candidate
        from task_click_chain import run_click_chain, _write_journal
        from task_input_gate import wait_ready

        if not self.request_identity:
            raise NeedsReview("NORMAL 选人缺少原请求身份")
        read = self.nav.ocr_saved_frame

        def guard():
            return game_day(self.clock()) == self.day and self.recovery_guard()

        def candidate(frame, blocks):
            return selection_page(read, frame, blocks) and verify_first_candidate(frame, blocks)

        filtered = filter_race_characters(self.nav, self.directory / "runner-filter",
            request_identity=self.request_identity, guard=guard, wait_ready=wait_ready,
            verify_start=lambda frame, blocks: selection_page(read, frame, blocks),
            verify_filter_tab=lambda frame, blocks: filter_tab(read, frame),
            read_requirements=lambda frame: race_requirements(read, frame),
            expected_requirements=REQUIREMENTS, verify_candidates=candidate)
        if filtered.get("candidates_verified") is not True:
            raise NeedsReview("NORMAL 已筛候选未核实")

        def capture_candidate():
            frame, observed = self._capture()
            blocks = read(frame, (0, 0, 720, 1280), scale=1)
            if not candidate(frame, blocks):
                raise NeedsReview("NORMAL 候选新帧未核实")
            return frame, observed

        for index in range(4):
            frame, observed = capture_candidate()
            if list_scroll_top(frame):
                break
            intent = self.directory / f"normal-candidate-scroll-{index + 1}.json"
            if index == 3 or intent.exists():
                raise NeedsReview("NORMAL 列表顶部未核实，保留原滚动意图")
            self._require_normal_frame(observed)
            _write_journal(intent, {"identity": self.request_identity, "frame": frame})
            self._require_normal_frame(observed)
            if self.nav.swipe(640, 680, 640, 874, 400) is False:
                raise NeedsReview("NORMAL 列表滚动回执未知")

        self.selection_intent = True
        self._expect("daily_batch_confirm")
        route = self

        class CheckedSelection:
            def tap(self, x, y, wait):
                frame, observed = capture_candidate()
                if not list_scroll_top(frame):
                    raise NeedsReview("NORMAL 选人时列表顶部未核实")
                if (x, y) == SELECTION_DECIDE_POINT:
                    if not first_card_selected(frame):
                        raise NeedsReview("NORMAL 首卡选中状态未核实")
                    selected_aptitude(read, frame)
                route._require_normal_frame(observed)
                return route.nav.tap(x, y, wait=wait)

        def checkpoint(_):
            frame, observed = self._capture()
            if identify(frame)["sid"] != "daily_batch_confirm":
                return False
            read_normal_confirmation(frame, read, self.tickets, selected=self.tickets)
            self._require_normal_frame(observed)
            return True

        def failed():
            raise NeedsReview("NORMAL 决定后的最终确认未核实")

        result = run_click_chain(CheckedSelection(), task_id=self.request_identity,
            start_check=lambda: True,
            segments=[("first-runner-and-decide", [(*FIRST_CARD_POINT, 2), (*SELECTION_DECIDE_POINT, 2)], "final-confirmation")],
            checkpoint=checkpoint, recover=lambda *_: time.sleep(1), restart_home=failed,
            journal=self.directory / "selection-chain.json", guard=guard, wait_ready=wait_ready)
        if result["status"] != "completed":
            failed()
        self.runner_verified = True
        self._expect("daily_batch_confirm")
        return "daily_batch_confirm"

    def _confirmation(self, frame, observed):
        local = observed.astimezone(timezone(timedelta(hours=8)))
        refresh = local.replace(hour=5, minute=0, second=0, microsecond=0)
        if local >= refresh:
            refresh += timedelta(days=1)
        entry = DailyEntryEvidence(
            self.day, "moonlight", self.difficulty, tuple(v["id"] for v in self.catalog["options"] if v["available"]), True,
            self.tickets, True, True, True, True, True, frame, observed,
            min(observed + timedelta(seconds=30), refresh), self.catalog)
        if self.difficulty == "normal":
            values = read_normal_confirmation(frame, self.nav.ocr_saved_frame, self.tickets,
                                              selected=normal_cost(self.tickets))
            return DailyFinalEvidence(entry, values.selected, values.selected_max, values.after,
                                      values.cost, True, self.runner_verified)
        return read_final_evidence(frame, entry=entry, runner_confirmed=self.runner_verified,
                                   ocr_saved_frame=self.nav.ocr_saved_frame)

    def read_confirmation(self, run):
        """供DailyBatchAdapters.read_confirmation使用；无导航输入。"""
        if self.date_interrupted or not self.ready:
            raise NeedsReview("原导航尚未到最终确认")
        if run is not None and (run.day, run.race, run.difficulty) != (self.day, "moonlight", self.difficulty):
            raise NeedsReview("原批次与导航身份不符")
        frame, observed = self._capture()
        if self.difficulty != "normal":
            return self._confirmation(frame, observed)
        from hashlib import sha256
        digest = sha256(Path(frame).read_bytes()).hexdigest()
        proof = self._confirmation(frame, observed)
        if sha256(Path(frame).read_bytes()).hexdigest() != digest:
            raise NeedsReview("NORMAL 最终确认帧在读取期间变化")
        self.confirmation_digest = (frame, digest)
        return proof

    def verify_entry(self, run):
        """供prepare_once使用，同样重新捕获最终确认，不沿用旧帧。"""
        return self.read_confirmation(run).entry

    def click_final_once(self, run, proof):
        """仅由已有提交器在落盘意图后调用；无内部重试。"""
        if self.date_interrupted:
            raise NeedsReview("日切后原提交凭证不可继续使用")
        now = self.clock()
        if now >= proof.entry.valid_until or game_day(now) != self.day:
            raise NeedsReview("最终确认已超时或跨日")
        block = read_control(proof.entry.evidence, "submit", ocr_saved_frame=self.nav.ocr_saved_frame)
        if self.difficulty == "normal":
            from hashlib import sha256
            frame = proof.entry.evidence
            if self.confirmation_digest != (frame, sha256(Path(frame).read_bytes()).hexdigest()):
                raise NeedsReview("NORMAL 最终确认原帧变化，不输入")
        now = self.clock()
        if now >= proof.entry.valid_until or game_day(now) != self.day:
            raise NeedsReview("最终控制读取后超时或跨日，不输入")
        if self.nav.tap_box(block, why="原批次最终参赛OCR控制", wait=2,
                            input_window=(proof.entry.observed_at.timestamp(),
                                          proof.entry.valid_until.timestamp())) is False:
            raise NeedsReview("最终参赛投递未确认，保留原提交意图")


def observe_normal_detail(nav):
    """从月光难度目录出发，只返回选中后的首张业务帧。"""
    from bounded_catalog_session import sha
    from daily_catalog_checkpoint import locate_difficulty_card, read_normal_identity

    intent = nav.request_path.parent / "normal-select-intent.json"
    if intent.exists():
        raise NeedsReview("原 NORMAL 点选已有意图，保留现场")
    for index in range(3):
        frame = nav.directory / f"catalog-{index}.png"
        if nav.shot(frame) is not True:
            raise NeedsReview("目录截图失败")
        digest = sha(frame)
        page, block = locate_difficulty_card(frame, "NORMAL", nav.ocr_saved_frame)
        if sha(frame) != digest:
            raise NeedsReview("目录帧在识别期间变化")
        if page == "moonlight_bottom" and block is not None:
            break
        if page != "moonlight_top" or block is not None or index == 2:
            raise NeedsReview("目录观察已达边界，未定位 NORMAL")
        if nav.normal_input(f"scroll-{index+1}", 650, 970, 650, 650, 600) is not True:
            raise NeedsReview("目录滚动回执未知")
    source = dict(request_id=nav.request["operation_id"], frame=str(frame),
                  frame_sha256=digest, page=page, block=block)
    with intent.open("x", encoding="utf8") as f:
        json.dump(source, f, ensure_ascii=False)
    x, y, w, h = block["box"]
    if nav.normal_input("normal-detail", round(x+w/2), round(y+h/2)) is not True:
        raise NeedsReview("NORMAL 点选回执未知")
    detail = nav.directory / "selected-detail.png"
    if nav.shot(detail) is not True:
        raise NeedsReview("NORMAL 点选后的截图失败")
    digest = sha(detail)
    result = dict(status="needs_review", selection=source, frame=str(detail),
                  frame_sha256=digest, can_submit=False)
    try:
        evidence = read_normal_identity(detail, nav.ocr_saved_frame)
        if sha(detail) != digest:
            raise NeedsReview("详情帧在识别期间变化")
        nav.revalidate_dispatch()
        result.update(status="observed", race="moonlight", difficulty="normal", blocks=evidence)
    except ValueError as exc:
        result["reason"] = str(exc)
    return result


def observe_normal_successor(nav):
    """从已核实的详情续一次入口。首张后继只作补证，不取得候选操作权限。"""
    from bounded_catalog_session import sha
    from daily_catalog_checkpoint import read_normal_entry

    detail = nav.directory / "current-detail.png"
    result = dict(status="needs_review", can_submit=False, request_id=nav.request["operation_id"])
    if nav.shot(detail) is not True:
        raise NeedsReview("NORMAL 详情新帧获取失败")
    result.update(frame=str(detail), frame_sha256=sha(detail))
    try:
        identity, block = read_normal_entry(detail, nav.ocr_saved_frame)
        nav.revalidate_dispatch()
        result.update(race="moonlight", difficulty="normal", batch_mode=True, blocks=identity)
        x, y, w, h = block["box"]
        if nav.normal_input("normal-entry", round(x+w/2), round(y+h/2)) is not True:
            raise NeedsReview("详情入口回执未知")
        successor = nav.directory / "entry-successor.png"
        if nav.shot(successor) is not True:
            raise NeedsReview("详情入口后继截图失败")
        result.update(successor_frame=str(successor), successor_sha256=sha(successor),
                      reason="待核 NORMAL 候选实图及赛事条件，已停在入口后首帧")
        result["successor_blocks"] = nav.ocr_saved_frame(successor, (0,0,720,1280), scale=1)
    except (OSError, RuntimeError, ValueError) as exc:
        result["reason"] = str(exc)
    return result


def run_normal_detail(catalog_path, *, successor_report=None, preview=False, preview_resume=None):
    from bounded_daily_session import NormalDetailRequest, NormalSuccessorRequest
    from daily_normal_preview import NormalPreviewRequest, run_preview
    from daily_difficulty_catalog import load_catalog, require_available
    from daily_race_run import navigation_request
    from device import PKG, load_runtime_config

    root = ROOT
    catalog_path = catalog_path.resolve()
    catalog = load_catalog("moonlight", catalog_path)
    require_available(catalog, "normal")
    config = load_runtime_config()
    today = game_day(datetime.now(timezone.utc))
    def guard():
        if game_day(datetime.now(timezone.utc)) != today or load_runtime_config() != config:
            raise NeedsReview("游戏日或设备配置变化")
        if (config.instance_index, PKG) != (catalog["source"]["instance"], catalog["source"]["package"]):
            raise NeedsReview("设备与目录来源不符")
        sched = json.loads((root / "tools/webui/scheduler.json").read_text(encoding="utf8"))
        if sched.get("scheduler_enabled") is not False:
            raise NeedsReview("需先暂停调度")
    guard()
    history = root / "_debug/daily-normal-detail"
    if preview_resume is not None:
        original = preview_resume.resolve()
        route = original.parent.parent
        if not route.is_relative_to(root / "_debug/daily-normal-preview"):
            raise NeedsReview("续接文件不属于每日 NORMAL 预览目录")
        request = NormalPreviewRequest(route.parent / "request.json", catalog_path, previous=original)
        task = lambda nav: run_preview(nav, previous=request.previous)
    elif successor_report is None:
        if preview:
            history = root / "_debug" / "daily-normal-preview" / uuid.uuid4().hex
        route, _, _ = navigation_request(history, today,
            {"race":"moonlight", "difficulty":"normal"}, None, difficulty_catalog=catalog)
        request_class = NormalPreviewRequest if preview else NormalDetailRequest
        request = request_class(route.parent / "request.json", catalog_path)
        task = run_preview if preview else observe_normal_detail
    else:
        request = NormalSuccessorRequest(history / today / "request.json", catalog_path, successor_report)
        route = request.path.parent / request.read()["operation_id"]
        task = observe_normal_successor
    request.read()
    from webui.server import ENGINE
    directory = route / uuid.uuid4().hex
    directory.mkdir(parents=True, exist_ok=False)
    try:
        result = ENGINE.run_catalog_task(directory, task, guard, daily_request=request)
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        result = dict(status="needs_review", reason=str(exc), can_submit=False)
    result["evidence_dir"] = str(directory)
    (directory / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--normal-preview", action="store_true", help="从主页进入月光賞 NORMAL，核对最终确认弹窗")
    modes.add_argument("--normal-preview-resume", type=Path, metavar="RESULT",
                       help="从已核候选阶段续同一 NORMAL 预览")
    modes.add_argument("--normal-detail", action="store_true", help="从月光难度目录选择 NORMAL，停在详情")
    modes.add_argument("--normal-successor", type=Path, metavar="DETAIL_RESULT",
                       help="续已核 NORMAL 详情回执，观察入口后首帧即停")
    parser.add_argument("--catalog", type=Path, help="本次导航绑定的有效月光目录")
    parser.add_argument("--navigate", action="store_true",
                        help="已授权导航验证；停在最终确认，不提交")
    args = parser.parse_args(argv)
    if args.normal_detail or args.normal_successor or args.normal_preview or args.normal_preview_resume:
        if args.navigate or not args.catalog:
            parser.error("NORMAL 观察模式须配合 --catalog 单独使用")
        try:
            if args.normal_preview:
                result = run_normal_detail(args.catalog, preview=True)
            elif args.normal_preview_resume:
                result = run_normal_detail(args.catalog, preview_resume=args.normal_preview_resume)
            elif args.normal_successor:
                result = run_normal_detail(args.catalog, successor_report=args.normal_successor)
            else:
                result = run_normal_detail(args.catalog)
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            result = dict(status="needs_review", reason=str(exc), can_submit=False)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["status"] == "observed" else 2
    if args.catalog:
        parser.error("--catalog 须配合 NORMAL 观察模式")
    if not args.navigate:
        parser.print_help()
        return 0
    raise NeedsReview("独立导航入口已停用；请通过父Engine加载哨兵并传明确难度、目录与原请求身份")


if __name__ == "__main__":
    raise SystemExit(main())
