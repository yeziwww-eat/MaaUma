"""Private launch binding for one formal Moonlight NORMAL test."""
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from secrets import compare_digest
from urllib.parse import urlsplit

try:
    from .daily_device_source import DailyDeviceNavigation
    from .daily_difficulty_catalog import catalog_digest, load_catalog, require_available
    from .daily_race_plan import NeedsReview, game_day
    from .device_config import validate_adb_address
    from .task_input_gate import TaskInputGateError, wait_ready
except ImportError:
    from daily_device_source import DailyDeviceNavigation
    from daily_difficulty_catalog import catalog_digest, load_catalog, require_available
    from daily_race_plan import NeedsReview, game_day
    from device_config import validate_adb_address
    from task_input_gate import TaskInputGateError, wait_ready

ROOT = Path(__file__).resolve().parents[1]
SESSIONS = ROOT / "_debug" / "daily-normal-e2e"
SCRIPT = ROOT / "tools" / "daily_race_run.py"
TASK = "daily_race"
RACE = "moonlight"                # 默认赛事：隔离会话与既有调用方仍只认月光赏
RACES = (RACE, "jupiter")          # 日赛目前可选的两项赛事，顺序即界面对外顺序
RACE_NAMES = {"moonlight": "月光赏", "jupiter": "木星赏"}
DIFFICULTY = "normal"
TICKET_PLAN = ((3, 1, 2), (2, 2, 0))
PACKAGE = "com.komoe.umamusumeofficial"


def current_day():
    return game_day(datetime.now(timezone.utc))


def local_path(path):
    """Fail closed on paths redirected to another directory or file."""
    if path.resolve() != path or any(
            part.is_symlink() or (part.exists() and
                                 getattr(part.lstat(), "st_file_attributes", 0) & 0x400)
            for part in (*path.parents, path)):
        raise NeedsReview("隔离路径不能使用符号链接或重解析点")
    return path


def checked_settings(settings):
    selected = settings[TASK]
    if (selected["enabled"] is not True or
            (selected["race"], selected["difficulty"]) != (RACE, DIFFICULTY)):
        raise NeedsReview("隔离设置与月光赏 NORMAL 原任务不符")
    return {TASK: selected}


@dataclass(frozen=True)
class DailyNormalScope:
    session: str
    day: str
    address: str
    catalog_file: str
    catalog_sha256: str
    device_sha256: str

    def launch_identity(self, job, resume=None, *, second=False, presubmit=False):
        binding = (self.session, self.day, self.address, self.catalog_file, self.catalog_sha256,
                   self.device_sha256, job, TASK, RACE, DIFFICULTY, TICKET_PLAN)
        if resume is not None:
            mode = "presubmit" if presubmit else "second" if second else "settle"
            binding += (mode, resume.original_job, resume.operation_id)
            if isinstance(resume, PresubmitSettlementIdentity):
                binding += ("presubmit-settle", resume.presubmit_job, resume.archive_sha256)
                if isinstance(resume, PresubmitSecondIdentity):
                    binding += ("presubmit-second", resume.settlement_job)
        return job + "." + hashlib.sha256(json.dumps(binding).encode("utf-8")).hexdigest()

    def check(self, *, require_current=True):
        if (not re.fullmatch(r"[0-9a-f]{32}", self.session)
                or (require_current and self.day != current_day())
                or validate_adb_address(self.address) != self.address
                or not re.fullmatch(r"[0-9a-f]{64}", self.catalog_sha256)):
            raise NeedsReview("隔离每日会话身份无效或已过期")
        if not self.directory.is_dir():
            raise NeedsReview("隔离每日会话目录不存在")
        if hashlib.sha256(self.device_file.read_bytes()).hexdigest() != self.device_sha256:
            raise NeedsReview("隔离设备配置内容已变化")

    @property
    def directory(self):
        if not re.fullmatch(r"[0-9a-f]{32}", self.session):
            raise NeedsReview("隔离每日会话 ID 无效")
        return local_path(SESSIONS / self.session)

    @property
    def settings_path(self):
        return local_path(self.directory / "scheduler.json")

    @property
    def state_dir(self):
        return local_path(self.directory / "state")

    @property
    def evidence_dir(self):
        return local_path(self.directory / "evidence")

    @property
    def device_file(self):
        return local_path(self.directory / "device.json")

    def read_settings(self):
        saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
        return checked_settings(saved["settings"])

    def read_catalog(self, race):
        self.check()
        if race not in RACES:
            raise NeedsReview(f"隔离会话赛事未知：{race!r}，期望 {'/'.join(RACES)}")
        catalog = checked_catalog(Path(self.catalog_file), self.day, race=race)
        if catalog_digest(catalog) != self.catalog_sha256:
            raise NeedsReview("隔离每日目录身份变化")
        return catalog


def checked_catalog(path, day, *, race=RACE, now=None):
    # race 默认月光赏：既有调用方（隔离会话、重放审核）都只取月光，位置参数保持不变。
    catalog = load_catalog(race, path, now=now)
    require_available(catalog, DIFFICULTY, now=now)
    source = catalog.get("source") or {}
    if ((source.get("instance"), source.get("package")) != (1, PACKAGE)
            or "expires_at" not in catalog
            or game_day(datetime.fromisoformat(catalog["observed_at"])) != day):
        raise NeedsReview(f"需要本游戏日实例 1 的{RACE_NAMES[race]} NORMAL 核验目录")
    return catalog


class DailyNormalNavigation(DailyDeviceNavigation):
    """Classify the isolated CLI's own captured frame before any business handling."""

    def shot(self, path):
        from connection_recovery import REVIEW_RC, UnresolvedConnection, return_button

        captured = self._nav.shot(path)
        if captured is True:
            try:
                button = return_button(path, self._nav.ocr_saved_frame)
            except UnresolvedConnection as exc:
                raise NeedsReview(str(exc)) from exc
            if button is not None:
                # Use the existing CLI exit protocol so nested business handlers
                # cannot turn a confirmed disconnect into an ordinary rc2.
                print("已核实連線錯誤，保留原每日请求与输入意图，交父 Engine 待核", flush=True)
                raise SystemExit(REVIEW_RC)
        return captured


@dataclass(frozen=True)
class ResumeIdentity:
    original_job: str
    operation_id: str

    def __post_init__(self):
        if (not re.fullmatch(r"[0-9a-f]{12}", self.original_job)
                or not re.fullmatch(r"[0-9a-f]{32}", self.operation_id)):
            raise NeedsReview("原作业或原操作号无效")


@dataclass(frozen=True)
class PresubmitSettlementIdentity(ResumeIdentity):
    presubmit_job: str
    archive_sha256: str | None = None

    def __post_init__(self):
        super().__post_init__()
        if (not re.fullmatch(r"[0-9a-f]{12}", self.presubmit_job)
                or self.presubmit_job == self.original_job
                or (self.archive_sha256 is not None
                    and not re.fullmatch(r"[0-9a-f]{64}", self.archive_sha256))):
            raise NeedsReview("首批提交作业或原档案摘要无效")


@dataclass(frozen=True, kw_only=True)
class PresubmitSecondIdentity(PresubmitSettlementIdentity):
    settlement_job: str

    def __post_init__(self):
        super().__post_init__()
        if (not re.fullmatch(r"[0-9a-f]{12}", self.settlement_job)
                or self.settlement_job in (self.original_job, self.presubmit_job)
                or self.archive_sha256 is None):
            raise NeedsReview("首批结算作业或原提交摘要无效")


def read_child_scope(*, resume=False, second=False, presubmit=False, settle_presubmit=False):
    """Read the one-launch credential from the parent's private standard input."""
    try:
        if sys.stdin.isatty():
            raise ValueError("missing private input")
        raw = sys.stdin.buffer.readline(16385)
        binding = json.loads(raw)
        mode = ("presubmit-settle" if settle_presubmit else "presubmit" if presubmit else
                "second" if second else "resume" if resume else None)
        keys = {"scope", "job", "proof", "url"} | ({mode} if mode else set())
        if len(raw) > 16384 or set(binding) != keys:
            raise ValueError("launch binding fields")
        scope = DailyNormalScope(**binding["scope"])
        scope.check()
        identity = PresubmitSettlementIdentity if settle_presubmit else ResumeIdentity
        if second and "presubmit_job" in binding[mode]:
            identity = PresubmitSecondIdentity
        original = identity(**binding[mode]) if mode else None
        if isinstance(original, PresubmitSettlementIdentity) and (
                original.archive_sha256 is None
                or binding["job"] in (original.presubmit_job, getattr(original, "settlement_job", None))):
            raise ValueError("missing original submission binding")
        job, proof, url = binding["job"], binding["proof"], binding["url"]
        parts = urlsplit(url)
        if (not re.fullmatch(r"[0-9a-f]{12}", job) or not re.fullmatch(r"[0-9a-f]{64}", proof)
                or (original is not None and job == original.original_job)
                or parts.scheme != "http" or parts.hostname != "127.0.0.1"
                or not parts.port or parts.netloc != f"127.0.0.1:{parts.port}"
                or parts.path != "/api/loading/permit" or parts.query or parts.fragment
                or (job, scope.address, url, "1") != tuple(os.environ.get(k) for k in
                     ("MAAUMA_CONNECTION_JOB", "MAAUMA_LOADING_ADDRESS", "MAAUMA_LOADING_URL",
                      "MAAUMA_LOADING_PARENT_RECOVERY"))):
            raise ValueError("launch binding mismatch")
        reply = wait_ready(daily_job=scope.launch_identity(
            job, original, second=second, presubmit=presubmit))
        if not isinstance(reply, dict) or not isinstance(reply.get("daily_proof"), str) or not compare_digest(reply["daily_proof"], proof):
            raise ValueError("missing live parent proof")
        return (scope, original) if mode else scope
    except (OSError, ValueError, TypeError, AttributeError, KeyError, TaskInputGateError) as exc:
        raise NeedsReview(f"每日隔离许可无效：{exc if isinstance(exc, (NeedsReview, TaskInputGateError)) else '启动身份、地址或父证明不符'}") from exc
