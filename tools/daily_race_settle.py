"""月光赏EXTREME三票批次赛后适配；先存汇总，再关闭/取消特卖/返回核票。

由同一导航提交链交接原run，调用方全程持DeviceLease。无独立提交入口，
不从未知结果补猜新批次。中断后仅原result_saved凭证允许继续页面收尾。
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import time
from pathlib import Path
import uuid

try:
    from .daily_race_vision import identify
    from .daily_date_notice import stop_for_date_notice
    from .daily_race_content import _inside, _text
    from .daily_race_probe import read_daily_hub_tickets
    from .daily_race_plan import NeedsReview, game_day
    from .daily_batch_driver import DailyBatchDriver, DailyBatchAdapters
    from .daily_batch_reconcile import DailySummaryEvidence, DailyDebitEvidence
    from .daily_race_control_ocr import read_control
    from .daily_settlement_return import SEGMENTS, PLAN, journal_name, validate_binding, read_return
    from .daily_normal_layout import (normal_cost, read_normal_summary,
                                       read_normal_directory_back, verify_normal_post_submit)
    from .daily_post_submit_observation import read_connecting, MAX_OBSERVATIONS, MAX_ACTIVE_SECONDS
    from .nav_lib import TapResultUnknown
except ImportError:
    from daily_race_vision import identify
    from daily_date_notice import stop_for_date_notice
    from daily_race_content import _inside, _text
    from daily_race_probe import read_daily_hub_tickets
    from daily_race_plan import NeedsReview, game_day
    from daily_batch_driver import DailyBatchDriver, DailyBatchAdapters
    from daily_batch_reconcile import DailySummaryEvidence, DailyDebitEvidence
    from daily_race_control_ocr import read_control
    from daily_settlement_return import SEGMENTS, PLAN, journal_name, validate_binding, read_return
    from daily_normal_layout import (normal_cost, read_normal_summary,
                                       read_normal_directory_back, verify_normal_post_submit)
    from daily_post_submit_observation import read_connecting, MAX_OBSERVATIONS, MAX_ACTIVE_SECONDS
    from nav_lib import TapResultUnknown

REWARD_REGION = (28, 695, 658, 48)
REWARD_CELLS = ((28,695,150,743), (298,695,421,743), (565,695,686,743))

# 沿用已取证赛后分支；持久意图只允许观察原后继，不能重建对象后重发旧页输入。
CONTROL_SUCCESSORS = {
    "summary_close": ("daily_sale_offer", "daily_difficulties"),
    "sale_cancel": ("daily_difficulties",),
    "events_back": ("daily_hub",),
}
CONTROL_PAGES = {
    "summary_close": "daily_batch_summary",
    "sale_cancel": "daily_sale_offer",
    "events_back": "daily_events",
}

# 纯轮询帧在本 job 内复用同一个名字（只保"当前画面"），不再每轮新文件；名字仍属
# settle_<32hex>.png，一是与原 rc2 退出帧同形按 mtime 取回，二是本 job 与离去 job 不同名，
# 续核不会碰到既有路径、也不会改写原现场。汇总/扣票帧要留档，一律仍用唯一名。
PROBE_FRAME_RE = re.compile(r"settle_[0-9a-f]{32}\.png")
STALE_PROBE_SECONDS = 7 * 24 * 3600


def read_summary_count(blocks):
    """限定三票已取证布局；每个参赛报酬单元必须唯一读到5000，乘号可被OCR省略。"""
    for cell in REWARD_CELLS:
        values = [_text(b) for b in blocks if isinstance(b, dict) and _inside(b, cell)]
        if values not in (["X5000"], ["×5000"], ["5000"]):
            raise NeedsReview("三份参赛报酬未完整核实，保留汇总")
    return 3


def require_supported_layout(race, difficulty, tickets, *, target_count=None):
    expected = normal_cost(tickets) if difficulty == "normal" else None
    if difficulty == "extreme" and tickets == 3:
        expected = 3
    cost = tickets if target_count is None else target_count
    if (race != "moonlight" or type(tickets) is not int or expected is None
            or type(cost) is not int or cost != expected):
        raise NeedsReview("该难度或剩余票数尚无完整结算布局证据，不提交")

class DailyRaceSettlement:
    def __init__(self, nav, journal, directory, run, *, clock=None):
        self.nav = nav
        self.journal = journal
        self.directory = Path(directory)
        self.operation_id = run.operation_id
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.driver = DailyBatchDriver(journal, read_settings=lambda: {}, clock=self.clock)
        self.expected_pages = None
        self.date_interrupted = False
        self.instance_id = journal._identity()
        self.original_binding = (run.day, run.race, run.difficulty, run.batch, run.tickets_before)
        self.connecting_started = None
        self.connecting_count = 0
        # 本 job 的轮询帧名：一次定死，反复覆盖；续核的新 job 是新实例，自然换名。
        self.probe_frame = "settle_" + uuid.uuid4().hex + ".png"

    def _connecting_budget(self):
        # 使用父任务扣除加载暂停后的既有时钟；不与唯一1Hz哨兵竞争截图。
        try:
            from .task_input_gate import active_time
        except ImportError:
            from task_input_gate import active_time
        now = active_time()
        if self.connecting_started is not None and (
                not 0 <= now - self.connecting_started < MAX_ACTIVE_SECONDS
                or self.connecting_count >= MAX_OBSERVATIONS):
            raise NeedsReview("每日提交后Connecting观察超时，保留原批次")
        return now

    def _observe_connecting(self, run, frame, observed, page):
        try:
            from .task_input_gate import wait_ready
        except ImportError:
            from task_input_gate import wait_ready
        started = self._connecting_budget()
        if run.difficulty == "normal":
            verify_normal_post_submit(frame, self.nav.ocr_saved_frame, page, run.target_count)
        else:
            read_connecting(frame, page=page, run=run,
                            ocr_saved_frame=self.nav.ocr_saved_frame)
        wait_ready()
        now = self.clock()
        if (not observed <= now < observed + timedelta(seconds=30)
                or game_day(now) != run.day or self.journal.load() != run
                or self.journal._identity() != self.instance_id):
            raise NeedsReview("提交后观察过期、跨日或原批次变化，保留未决")
        if self.connecting_started is None:
            self.connecting_started = started
        self._connecting_budget()
        self.connecting_count += 1
        # 只交还原编排的sleep(1)与下一新帧；不写结果、不关闭、不重复submit。
        return "waiting"


    @staticmethod
    def _successors(run):
        if run.difficulty == "normal":
            return {**CONTROL_SUCCESSORS,
                    "summary_close": ("daily_sale_offer", "normal_return_directory"),
                    "sale_cancel": ("normal_return_directory",),
                    "difficulty_back": ("daily_events",)}
        return CONTROL_SUCCESSORS

    @staticmethod
    def _control_page(control):
        return "normal_return_directory" if control == "difficulty_back" else CONTROL_PAGES[control]

    def _control_binding(self, run):
        return {key: getattr(run, key) for key in (
            "operation_id", "day", "race", "difficulty", "batch", "tickets_before",
            "target_count", "summary_id", "summary_count")}

    def _control_path(self):
        return self.directory / ("settlement-controls-" + self.operation_id) / "intent.json"

    def _load_controls(self, run):
        try:
            with self._control_path().open("r", encoding="utf8") as file:
                raw = file.read(8193)
            if len(raw) > 8192:
                raise ValueError("oversized control journal")
            state = json.loads(raw)
            if type(state) is not dict:
                raise ValueError("control journal object")
            legacy = state.get("schema") == "daily-settlement-controls/1"
            keys = {"schema", "binding", "controls"} | (set() if legacy else {"return_chain"})
            if (set(state) != keys
                    or state["schema"] not in ("daily-settlement-controls/1", "daily-settlement-controls/2")
                    or state["binding"] != self._control_binding(run)
                    or run.phase != "result_saved"):
                raise ValueError("control identity")
            chain = state.get("return_chain")
            if chain is not None:
                if run.difficulty == "normal":
                    raise ValueError("NORMAL requires individual return checkpoints")
                validate_binding(chain, run.operation_id)
            controls = state["controls"]
            minimum = 0 if chain is not None else 1
            limit = 4 if run.difficulty == "normal" else 2
            if type(controls) is not list or not minimum <= len(controls) <= limit:
                raise ValueError("control history")
            if run.difficulty == "normal" and (legacy or not controls or controls[0] != "summary_close"):
                raise ValueError("NORMAL must close the original saved summary first")
            for index, control in enumerate(controls):
                if control not in self._successors(run) or control in controls[:index]:
                    raise ValueError("unknown control")
                if index and self._control_page(control) not in self._successors(run)[controls[index - 1]]:
                    raise ValueError("control successor")
            return state
        except FileNotFoundError as exc:
            if self._control_path().parent.exists():
                raise NeedsReview("原赛后输入意图丢失或初始化中断，不重建") from exc
            return None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise NeedsReview("原赛后输入意图不可核，不重建或重放") from exc

    def _save_control(self, run, control, previous):
        try:
            from .task_click_chain import _write_journal
        except ImportError:
            from task_click_chain import _write_journal
        if self._load_controls(run) != previous:
            raise NeedsReview("赛后输入意图已变化，不输入")
        state = dict(previous) if previous else dict(
            schema="daily-settlement-controls/2", binding=self._control_binding(run),
            controls=[], return_chain=None)
        if state.get("return_chain") is not None:
            raise NeedsReview("双返回已开始，不追加赛后输入")
        state["controls"] = state["controls"] + [control]
        if previous is None:
            # 独占创建目录作为已初始化标记；首次落盘中断或日志单独丢失不能变成新输入。
            self._control_path().parent.mkdir()
        _write_journal(self._control_path(), state)
        if self._load_controls(run) != state:
            raise NeedsReview("赛后输入意图未读回，不输入")

    def _bind_return(self, run, previous, binding):
        try:
            from .task_click_chain import _write_journal
        except ImportError:
            from task_click_chain import _write_journal
        if self._load_controls(run) != previous or self.journal.load() != run:
            raise NeedsReview("双返回绑定前原结算记录已变化")
        state = dict(schema="daily-settlement-controls/2", binding=self._control_binding(run),
                     controls=previous["controls"] if previous else [], return_chain=binding)
        if previous is None:
            self._control_path().parent.mkdir()
        # 先在原结算记录登记不可重放意图，再初始化链日志；中断后绝不凭缺文件重建。
        _write_journal(self._control_path(), state)
        if self._load_controls(run) != state:
            raise NeedsReview("双返回开始意图未读回，不输入")
        return state

    def _capture(self, *, evidence=False):
        try:
            from .task_input_gate import wait_ready
        except ImportError:
            from task_input_gate import wait_ready
        wait_ready()
        self.directory.mkdir(parents=True, exist_ok=True)
        if evidence:
            path = self.directory / ("settle_" + uuid.uuid4().hex + ".png")
        else:
            path = self.directory / self.probe_frame
            # 覆盖写前先删：续核把"截到新帧"定义为路径原本不存在，同名留着会被判成旧帧。
            path.unlink(missing_ok=True)
        observed = self.clock()
        if self.nav.shot(str(path)) is not True:
            raise NeedsReview("赛后截图失败，保留原批次")
        return str(path), observed

    def read_summary(self, run):
        # 汇总帧进 DailySummaryEvidence（账本记路径、summary_id 是它的摘要），必须留档。
        frame, observed = self._capture(evidence=True)
        if self.connecting_started is not None:
            self._connecting_budget()
        require_supported_layout(run.race, run.difficulty, run.tickets_before, target_count=run.target_count)
        if identify(frame)["sid"] != "daily_batch_summary":
            raise NeedsReview("不是完整月光赏参赛汇总")
        if run.difficulty == "normal":
            count = read_normal_summary(frame, self.nav.ocr_saved_frame, run.target_count)
        else:
            count = read_summary_count(self.nav.ocr_saved_frame(frame, REWARD_REGION, scale=2))
        summary_id = hashlib.sha256(Path(frame).read_bytes()).hexdigest()
        if self.connecting_started is not None:
            self._check_summary_permit()
        return DailySummaryEvidence(
            run.operation_id, run.day, run.race, run.difficulty, count, summary_id,
            True, True, True, True, frame, observed, observed + timedelta(seconds=30))

    def _check_summary_permit(self):
        try:
            from .task_input_gate import wait_ready
        except ImportError:
            from task_input_gate import wait_ready
        wait_ready()
        # 等待许可也会耗时，仍从首次 Connecting 计时。
        if self.connecting_started is not None:
            self._connecting_budget()

    def read_debit(self, run):
        # 扣票帧进 DailyDebitEvidence，且复核时要求与汇总帧不同、必须留档。
        frame, observed = self._capture(evidence=True)
        if identify(frame)["sid"] != "daily_hub":
            raise NeedsReview("未回到每日挑战入口")
        if run.difficulty == "normal":
            from daily_race_entry_ocr import read_daily_hub_entry
            controls = self._load_controls(run)
            if not controls or controls["controls"][-2:] != ["difficulty_back", "events_back"]:
                raise NeedsReview("NORMAL 缺少原目录与赛事返回意图")
            read_daily_hub_entry(frame, ocr_saved_frame=self.nav.ocr_saved_frame)
        tickets = read_daily_hub_tickets(frame, self.nav.ocr_saved_frame)
        return DailyDebitEvidence(
            run.operation_id, run.day, run.race, run.difficulty, run.batch,
            run.tickets_before, tickets, run.target_count, True, True, True, True,
            frame, observed, observed + timedelta(seconds=30))

    def _return_to_hub(self, run, initial_frame=None):
        """仅已保存结果可用；live285两处返回坐标，段末核零票。"""
        try:
            from .task_click_chain import run_click_chain, _write_journal
            from .task_input_gate import wait_ready
            from .task_loading_monitor import GameCheckpointFailed
            from .daily_race_entry_ocr import read_daily_hub_entry
        except ImportError:
            from task_click_chain import run_click_chain, _write_journal
            from task_input_gate import wait_ready
            from task_loading_monitor import GameCheckpointFailed
            from daily_race_entry_ocr import read_daily_hub_entry
        if run.phase != "result_saved":
            raise NeedsReview("结果未持久保存，不能运行返回段")
        self.directory.mkdir(parents=True, exist_ok=True)
        journal = self.directory / journal_name(run.operation_id)
        controls = self._load_controls(run)
        binding = controls.get("return_chain") if controls else None
        fresh = False
        if binding is None:
            if journal.exists():
                # 保留原日志身份，包括已完成链；旧未知日志只核原后继，不补造完成。
                binding = dict(journal=journal.name, task_id="daily-return:" + run.operation_id)
                read_return(journal, binding["task_id"])
            else:
                if controls and controls["schema"] == "daily-settlement-controls/1":
                    raise NeedsReview("旧结算记录没有返回链开始证据，不推断尚未执行")
                fresh = True
                binding = dict(journal=journal.name,
                               task_id="daily-return:" + run.operation_id + ":" + uuid.uuid4().hex)
            wait_ready()
            if game_day(self.clock()) != run.day or self.journal.load() != run:
                raise NeedsReview("双返回开始前已跨日或原批次变化")
            controls = self._bind_return(run, controls, binding)
            if fresh:
                _write_journal(journal, dict(task_id=binding["task_id"], plan=PLAN,
                                            status="new", attempts=0))
        read_return(journal, binding["task_id"], allow_new=fresh)
        def guard():
            nonlocal fresh
            if self._load_controls(run) != controls:
                raise NeedsReview("双返回原结算绑定已变化，不输入")
            state = read_return(journal, binding["task_id"], allow_new=fresh)
            if state["status"] != "new":
                fresh = False
            if (self.date_interrupted or game_day(self.clock()) != run.day
                    or self.journal.load() != run):
                raise NeedsReview("双返回期间已跨日或原批次变化，不输入")
            return True
        def ready():
            wait_ready()
            # 加载等待期间文件也可能丢失；共享链写下一意图之前必须再次核绑定。
            if guard() is False:
                raise NeedsReview("双返回加载等待后原批次变化")
        first = [initial_frame]
        def start():
            frame = first.pop() if first else None
            if frame is None:
                frame, _ = self._capture()
            try:
                read_control(frame, "difficulty_back", ocr_saved_frame=self.nav.ocr_saved_frame)
                return True
            except NeedsReview:
                return False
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
                # 双返回段的段末核票也走同一套多尺度严格读法：倍数不一致即未达检查点。
                tickets = read_daily_hub_tickets(frame, self.nav.ocr_saved_frame)
                return tickets == run.tickets_before - run.target_count
            except (ValueError, NeedsReview):
                return False
        def failed():
            raise GameCheckpointFailed("每日返回段三次检查未达，交父Engine恢复")
        self.expected_pages = ("daily_hub",)
        result = run_click_chain(self.nav, task_id=binding["task_id"],
            start_check=start, segments=SEGMENTS,
            checkpoint=checkpoint, recover=lambda *_: time.sleep(1), restart_home=failed,
            journal=journal, guard=guard, wait_ready=ready)
        if guard() is False:
            raise NeedsReview("双返回核验后原批次变化")
        if result["status"] != "completed":
            failed()
        return "daily_hub"

    def advance_once(self):
        """结果先存后导航；双返回为一段，读取适配器无点击，提交永不重放。"""
        if self.date_interrupted:
            raise NeedsReview("日切后原收尾已停止，保留批次待重新核实")
        run = self.journal.load()
        if (run is None or run.operation_id != self.operation_id
                or self.journal._identity() != self.instance_id
                or (run.day, run.race, run.difficulty, run.batch, run.tickets_before)
                != self.original_binding):
            raise NeedsReview("原批次不匹配")
        if run.phase == "completed":
            return "completed"
        if run.phase not in ("submitting", "submitted", "result_saved"):
            raise NeedsReview("不支持的赛后批次阶段")
        if run.batch is not True:
            raise NeedsReview("赛后批次须使用已核实的一并参赛")
        require_supported_layout(run.race, run.difficulty, run.tickets_before, target_count=run.target_count)
        successors = self._successors(run)
        if game_day(self.clock()) != run.day:
            raise NeedsReview("扣票未核实已跨日，保留原批次")
        if run.phase in ("submitting", "submitted") and self.connecting_started is not None:
            self._connecting_budget()
        controls = self._load_controls(run)
        if controls is not None and controls["controls"]:
            self.expected_pages = successors[controls["controls"][-1]]
        return_chain = self.directory / journal_name(run.operation_id)
        if run.phase == "result_saved" and (
                (controls and controls.get("return_chain") is not None) or return_chain.exists()):
            if run.difficulty == "normal":
                raise NeedsReview("NORMAL 不使用 EXTREME 返回链")
            # 原intent只检查后继，run_click_chain不会重放已登记的返回点击。
            self._return_to_hub(run)
            self.driver.advance_once(run, adapters=DailyBatchAdapters(read_debit=self.read_debit))
            return "completed"
        frame, observed = self._capture()
        if run.phase in ("submitting", "submitted") and self.connecting_started is not None:
            self._connecting_budget()
        page = identify(frame)["sid"]
        if page == "date_changed":
            self.date_interrupted = True
            stop_for_date_notice(frame,ocr_saved_frame=self.nav.ocr_saved_frame)
        normal_back = None
        if (run.difficulty == "normal" and self.expected_pages is not None
                and "normal_return_directory" in self.expected_pages
                and page in ("unknown", "daily_difficulties")):
            normal_back = read_normal_directory_back(frame, self.nav.ocr_saved_frame,
                                                     run.tickets_before - run.target_count)
            page = "normal_return_directory"
        if page == "unknown" and run.difficulty == "normal" and run.phase in ("submitting", "submitted"):
            return self._observe_connecting(run, frame, observed, page)
        if page == "unknown":
            from connection_recovery import child_frame_checkpoint, REVIEW_RC
            if child_frame_checkpoint(frame, lambda: self.journal.load() == run and game_day(self.clock()) == run.day):
                # 原批次只认自己的汇总或扣票后继。裸主页不能证明支付结果。
                frame, observed = self._capture()
                page = identify(frame)["sid"]
                if page not in ("daily_batch_summary", "daily_hub"):
                    raise SystemExit(REVIEW_RC)
        if self.expected_pages is not None and page not in self.expected_pages:
            raise NeedsReview("赛后未到预期页面，不重放上一点击")
        if run.phase in ("submitting", "submitted"):
            if page != "daily_batch_summary":
                return self._observe_connecting(run, frame, observed, page)
            self.driver.advance_once(run, adapters=DailyBatchAdapters(
                read_summary=self.read_summary, check_summary_permit=self._check_summary_permit))
            return "result_saved"
        if page == "daily_hub":
            if controls and controls["schema"] == "daily-settlement-controls/1":
                raise NeedsReview("旧结算缺少原返回链证据，不补记完成")
            self.driver.advance_once(run, adapters=DailyBatchAdapters(read_debit=self.read_debit))
            return "completed"
        if run.difficulty == "normal" and controls is None and page != "daily_batch_summary":
            raise NeedsReview("NORMAL 未从原汇总开始返回，保留现场")
        if page == "daily_batch_summary":
            if run.difficulty == "normal":
                read_normal_summary(frame, self.nav.ocr_saved_frame, run.target_count)
            control = "summary_close"
        elif page == "daily_sale_offer":
            control = "sale_cancel"
        elif page == "normal_return_directory":
            control = "difficulty_back"
        elif page == "daily_difficulties":
            return self._return_to_hub(run, frame)
        elif page == "daily_events":
            control = "events_back"
        else:
            raise NeedsReview("未知赛后页面，保留现场")
        next_pages = successors[control]
        block = normal_back if normal_back is not None else read_control(frame, control, ocr_saved_frame=self.nav.ocr_saved_frame)
        now = self.clock()
        if not observed <= now < observed + timedelta(seconds=30) or game_day(now) != run.day:
            raise NeedsReview("赛后控制读取超时、时钟倒退或跨日，不输入")
        if self.journal.load() != run:
            raise NeedsReview("赛后控制读取期间原批次变化，不输入")
        self._save_control(run, control, controls)
        self.expected_pages = next_pages
        # 刷盘和读回也可能跨日或超时；已登记的意图保留，绝不回退后重发。
        now = self.clock()
        if (not observed <= now < observed + timedelta(seconds=30)
                or game_day(now) != run.day or self.journal.load() != run):
            raise NeedsReview("赛后意图保存后现场已过期或原批次变化，不输入")
        try:
            self.nav.tap_box(block, why="每日赛后OCR控制:" + control, wait=2)
        except TapResultUnknown as exc:
            # tap_box 恒返回 None，回执不明只以异常表达；已登记意图保留，不重放。
            raise NeedsReview("赛后输入投递未确认，保留原意图不重放") from exc
        return next_pages[0]


def cleanup_probe_frames(root, *, stale_seconds=STALE_PROBE_SECONDS, now=None):
    """清理会话里过期且没有任何记录点名的赛后帧，返回 (已删, 仍留)。

    两道门槛都是保守的：会话账本尚未走到 completed 就整场不动（现场还在）；走到 completed
    的也只删"没被任何记录点名"的帧——证据帧账本里记着路径和摘要、completed-<op>.json 也抄了
    一份，所以没被点名才是纯轮询帧，再叠一个过期门槛。会话目录缺失按 0 处理，unlink 失败
    原样抛给调用方打印。
    """
    now = time.time() if now is None else now
    deleted = kept = 0
    for session in (Path(root) / "_debug" / "daily-normal-e2e").glob("*"):
        evidence = session / "evidence"
        ledger = session / "state" / "daily_race.json"
        if not evidence.is_dir() or (ledger.is_file()
                                     and json.loads(ledger.read_text(encoding="utf8"))["run"]["phase"]
                                     != "completed"):
            continue
        frames = [path for path in evidence.rglob("settle_*.png")
                  if path.is_file() and PROBE_FRAME_RE.fullmatch(path.name)]
        if not frames:
            continue
        referenced = "\n".join(path.read_text(encoding="utf8") for path in session.rglob("*.json")
                               if path.is_file() and path.stat().st_size <= 524288)
        for path in frames:
            if path.name in referenced or now - path.stat().st_mtime < stale_seconds:
                kept += 1
                continue
            path.unlink()
            deleted += 1
    return deleted, kept
