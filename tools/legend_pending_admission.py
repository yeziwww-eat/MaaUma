"""原局未决准入（p6×legend 晚班候选 2026-12-09 18:05；组合树 2026-12-09 18:41 加固）。

判据复用 `legend_name_run._pending`（与姓名入口、目录登记、目录提供者同源），不复制规则；
本模块只负责把「证据源是否存在」与「原局是否存在且未决」分成两种**不同**结论：

  ``pending``         目录在、证据在、且未决或不可读  → 抛 `PendingOriginal`（fail-closed）
  ``no_pending``      目录在、证据在、且已完成        → 放行（附证据摘要，可复核）
  ``source_missing``  目录整体不存在                  → 放行，但**不得**表述为「原局已结束」：
                      只表示「本运行根没有可证明原局存在的证据源」（空白发行包/精简树）。

为什么必须分三态（上一轮合并候选的缺陷）：
上一轮把「目录不存在」直接归一成「无原局可挤占」，于是只要运行根的采样错误（例如影子副本的
`parents[1]` 指到隔离目录），同一台设备上真实存在的 live398 未决原局就会被误判成「不存在」，
NEW 传奇被放行去挤占原局。三态把该情形单列为 `source_missing`：调用方必须把它当「未知」记日志，
而同一设备/迁移场景必须显式传入可验证的原局证据源（`legend_run.LEGEND_PENDING_ROOT`），
使真实 live398 证据可读并被 `pending` 拦住。

同设备绑定（本组合树加固）：
只要 `LEGEND_PENDING_ROOT` 被显式设置（或调用方显式传入 ``explicit_root``），本次判定就是
**同设备/同证据源**语义。此时证据源缺失、路径是文件、是断链、或证据源不可读，一律
按未决拒绝（``PendingOriginal``），不再回落到 ``source_missing`` 放行 —— 「原证据缺失」
不等于「原局已结束」。只有**没有**显式证据源时（空白发行包默认）才允许 ``source_missing``
放行，并照旧显式告警；那条路径上 ``legend_run`` 的执行门禁本身仍是关闭的（rc=2）。
"""
import os
from hashlib import sha256
from pathlib import Path

from daily_race_plan import NeedsReview
from legend_name_run import _pending as pending_evidence

MESSAGE = "原传奇赛事未决；NEW模式不能挤掉原局"
EXPLICIT_MESSAGE = "同设备原局证据源不可用；NEW模式不能挤掉原局"

VERDICT_PENDING = "pending"
VERDICT_NO_PENDING = "no_pending"
VERDICT_SOURCE_MISSING = "source_missing"

# source_missing 的固定说明：放行不等于结案，未决身份仍须由同一设备的证据源复核。
SOURCE_MISSING_NOTE = "原局证据源不存在：无法确认原局已结束（≠已结束）"

# 路径分类（显式证据源下全部拒派，只有 dir 才继续做证据判定）
KIND_DIR = "dir"
KIND_MISSING = "missing"
KIND_WRONG_TYPE = "wrong_type"
KIND_BROKEN_LINK = "broken_link"
KIND_UNREADABLE = "unreadable"


class PendingOriginal(NeedsReview):
    """原局证据可读且未决，或同设备证据源不可用：拒绝派发，保留原局与现场。"""

    verdict = VERDICT_PENDING

    def __init__(self, message, *, evidence=None, directories=(), rejected=()):
        super().__init__(message)
        self.evidence = dict(evidence or {})
        self.directories = tuple(str(Path(item)) for item in directories)
        self.rejected = tuple(rejected)


def explicit_evidence_root():
    """显式原局证据源根；未设置即「空白发行包」语义（不推断，不猜 cwd）。"""
    raw = (os.environ.get("LEGEND_PENDING_ROOT") or "").strip()
    return Path(raw) if raw else None


def classify(path):
    """把一条候选证据路径分成 dir / missing / wrong_type / broken_link / unreadable。"""
    path = Path(path)
    try:
        if not os.path.lexists(path):
            return KIND_MISSING, "路径不存在"
        if path.is_symlink() and not path.exists():
            return KIND_BROKEN_LINK, "断链"
        if not path.is_dir():
            return KIND_WRONG_TYPE, "不是目录"
        os.listdir(path)
    except OSError as exc:
        return KIND_UNREADABLE, f"{exc.__class__.__name__}: {exc}"
    return KIND_DIR, ""


def _digests(directories):
    """只读摘要：证明「看的是哪份证据」，不参与判定。"""
    digests = {}
    for directory in directories:
        for filename in ("race.json", "chain.json"):
            path = Path(directory) / filename
            try:
                digests[str(path)] = sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
    return digests


def require_no_pending_original(pending_directories, *, explicit_root=None):
    """返回三态判定；未决或同设备证据源不可用时抛 `PendingOriginal`，不做任何设备动作。"""
    bound = explicit_evidence_root() if explicit_root is None else Path(explicit_root)
    explicit = bound is not None

    directories = []
    rejected = []
    for item in pending_directories or ():
        path = Path(item)
        kind, detail = classify(path)
        if kind == KIND_DIR:
            directories.append(path)
        else:
            rejected.append({"path": str(path), "kind": kind, "detail": detail})

    if explicit and rejected:
        # 同设备：原证据缺失/错类型/断链/不可读 —— 都是「无法确认原局已结束」，不是「已结束」。
        raise PendingOriginal(
            f"{EXPLICIT_MESSAGE}（{'、'.join(sorted({item['kind'] for item in rejected}))}："
            f"{rejected[0]['path']}）",
            directories=directories, rejected=rejected)

    if explicit and not directories:
        # 显式绑定了同设备证据源却一条可核目录都没拿到（含「证据源本身不可用」）：
        # 这仍是「无法确认原局已结束」，不是「原局已结束」。
        raise PendingOriginal(f"{EXPLICIT_MESSAGE}（证据源未给出可核目录：{bound}）",
                              rejected=rejected)

    if not directories:
        # 证据源整体不存在：空白发行包/精简树。放行，但只承认「源缺失」。
        return {
            "verdict": VERDICT_SOURCE_MISSING,
            "directories": [],
            "missing": [item["path"] for item in rejected],
            "rejected": rejected,
            "explicit_root": None,
            "note": SOURCE_MISSING_NOTE,
        }

    evidence = _digests(directories)
    try:
        verified = pending_evidence(tuple(directories))
    except NeedsReview as exc:
        raise PendingOriginal(f"{MESSAGE}（{exc}）", evidence=evidence,
                              directories=directories, rejected=rejected) from exc
    except OSError as exc:
        # 目录在、证据读不了：仍按未决拒绝，不得当成「无原局」放行。
        raise PendingOriginal(f"{MESSAGE}（原局证据不可读：{exc}）", evidence=evidence,
                              directories=directories, rejected=rejected) from exc
    return {
        "verdict": VERDICT_NO_PENDING,
        "directories": [str(path) for path in directories],
        "missing": [item["path"] for item in rejected],
        "rejected": rejected,
        "explicit_root": (str(bound) if explicit else None),
        "evidence": dict(verified, digests=evidence),
    }
