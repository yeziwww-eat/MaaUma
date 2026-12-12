"""育成结果留档：把每一局育成的结果落盘，供统计页和「官方内置 AI 到底行不行」的对比。

为什么单独一层
--------------
结算链（``train_settle.py``）只负责「把页面点过去」，它每屏只停 2~3 秒，没有地方
攒数据；统计页又需要按天、按评价分去聚合。两边都需要一个「只认 dict、不碰设备」的
中间层。所以本模块**不做 OCR、不发请求、不点屏幕、不消耗任何资源**，只干两件事：
进来一条 dict 就可靠地写进文件，要数据时给出排好序、聚好合的 dict。

存储格式：JSON 数组，不是 JSONL
-------------------------------
两种都能用，这里选数组，理由就是「必须原子写」这条硬要求：
数组可以**整份重写 + ``os.replace``**，于是任何时刻磁盘上要么是旧的完整文件、要么是
新的完整文件，不存在「半份」状态；JSONL 追加虽然 O(1)，但进程被 kill 会留下半行，
读的时候必须逐行容错，也就没法用 ``os.replace`` 保证「一次写入整体生效」。
育成一天最多几十局、一条记录不到 1 KB，整份重写完全够用，换来的是一份
**永远能 ``json.loads`` 的文件**。

记录 schema（稳定；新增字段只能追加，不改名不删）
--------------------------------------------------
=================  ==================  ================================================
字段                类型                含义
=================  ==================  ================================================
``ts``             str (ISO 8601)      入库时间，带本地时区偏移，如 ``2026-11-01T12:07:47+08:00``
``started_at``     str|None            「开始育成」的时刻（此时花 15 TP）
``settled_at``     str|None            「结算完成」的时刻
``duration_min``   float|None          整局耗时（分钟，1 位小数）；可由上面两个时刻推出
``ok``             bool                这一局是否正常走完结算（缺失按 False 存，见 ``_normalize``）
``fail_reason``    str|None            失败原因原文（如 ``timeout`` / ``stuck:unknown``）；成功局恒为 None
``uma_name``       str|None            赛马娘名，如 ``小栗帽``
``outfit``         str|None            称号/决胜服名，如 ``星光躍動``
``rank``           str|None            培育等级的规范形（大写字母，用于排序/展示）
``level``          str|None            「培育等級」OCR 原文（与 ``rank`` 同源，保留原文方便对账）
``score``          int|None            「評價分數」数字
``record``         str|None            战绩，统一成繁中写法，如 ``9戰9勝``
``fans``           int|None            「累計粉絲數」
``skill_pt``       int|None            「技能Pt」
``factors``        list[str]           因子条目原文（``[]`` = 没提取到，不等于「真的没有因子」）
``tp_spent``       int                 本局消耗的 TP（默认 15：开始一局固定 15 TP，是流程常数）
``script``         str|None            已确认的游戏内剧本名；未知时为 None
=================  ==================  ================================================

额外键会被**原样保留**（例如 ``calibrate_from_ocr`` 输出的 ``extracted_fields`` /
``coverage`` / ``notes``），这样「这一局的数据是从 OCR 里认出多少」这件事本身也能留档，
统计页可以据此判断可信度，而不必再跑一次识别。

关于红线（2026-11-01 用户更新）
-------------------------------
TP/RP/金币允许脚本自己花，宝石绝对禁止，用道具恢复 TP/RP 必须先问用户。
本模块只记录数据、不涉及任何消耗，所以这里没有任何「花钱」分支；``tp_spent`` 只是
账实核对用的数字。日志措辞上也只描述「记录了什么」，不出现旧版「一律不许花」的说法。

数据文件
--------
``<项目根>/_debug/runs.json``（``RUNS_FILE``）。测试或临时沙箱可以像
``test_train_fsm.py`` 那样直接改这个模块常量：``runs.RUNS_FILE = 别的路径``。
"""

from __future__ import annotations

import json
import os
import re
import statistics
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

__all__ = [
    "RUNS_FILE",
    "SCHEMA_FIELDS",
    "CONTENT_FIELDS",
    "record",
    "load",
    "stats",
    "calibrate_from_ocr",
]

# 项目根 = tools/ 的上一级。用 __file__ 推而不是写死盘符：这个仓库会被整体搬走。
ROOT = Path(__file__).resolve().parent.parent
RUNS_FILE = ROOT / "_debug" / "runs.json"

# 记录里「一定有」的键和类型标注用不上运行期检查，这里只作为文档/测试的单一事实来源。
SCHEMA_FIELDS = (
    "ts", "started_at", "settled_at", "duration_min", "ok", "fail_reason",
    "uma_name", "outfit", "rank", "level", "score", "record", "fans",
    "skill_pt", "factors", "tp_spent", "script",
)

# calibrate_from_ocr 会尝试提取的「内容字段」；coverage 的分母就是它。
CONTENT_FIELDS = (
    "uma_name", "outfit", "rank", "level", "score", "record", "fans",
    "skill_pt", "factors",
)

# 整份重写是「读-改-写」三步，两个线程同时进来会各读一份旧数据、后写的把先写的覆盖掉
# —— 丢的是真金白银跑出来的一局记录。threading 是标准库，不引入任何新依赖。
_WRITE_LOCK = threading.RLock()


@contextmanager
def _process_write_lock():
    """Serialize cooperating writers across processes; OS releases lock on crash."""
    lock_path = Path(str(RUNS_FILE) + '.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, 'a+b') as fh:
        if os.name == 'nt':
            import msvcrt
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b'\0')
                fh.flush()
            deadline = time.monotonic() + 30
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('等待育成留档锁超时')
                    time.sleep(0.05)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

_ISO_FMT = "%Y-%m-%dT%H:%M:%S"


# --------------------------------------------------------------------------- 小工具
def _warn(msg: str) -> None:
    """告警走 stdout，和项目里 scheduler / 状态机的习惯一致（日志被 web 端收集）。

    任何情况下都不许因为打印失败而中断记录流程。
    """
    try:
        print(f"[runs] {msg}", flush=True)
    except Exception:
        pass


def _now() -> str:
    """本地时区、秒级精度的 ISO 时间。带偏移量，跨时区/夏令时也不会错位。"""
    return datetime.now().astimezone().replace(microsecond=0).isoformat()


def _parse_iso(value) -> datetime | None:
    """尽力把各种形态的时间解析成 datetime；解析不了就 None（绝不返回「现在」来冒充）。"""
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    for fmt in (_ISO_FMT, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _epoch(value) -> float | None:
    """转成 Unix 秒。

    统一走 timestamp() 而不是直接相减：记录里可能混着带时区和不带时区的字符串
    （手工补录、旧版本数据），直接减会 TypeError。
    """
    dt = _parse_iso(value)
    if dt is None:
        return None
    try:
        return dt.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _as_iso(value) -> str | None:
    dt = _parse_iso(value)
    if dt is None:
        return None
    if dt.tzinfo is None:                      # 补录进来的裸时间按本地时区理解
        dt = dt.astimezone()
    return dt.replace(microsecond=0).isoformat()


_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")


def _clean_num(text: str) -> str:
    """数字块清洗：全角数字、千分位、OCR 往数字中间塞的空格。"""
    s = str(text or "").translate(_FULLWIDTH_DIGITS)
    s = re.sub(r"[\s　\u00a0]", "", s)
    return s.replace("，", ",").replace("、", ",")


def _to_int(value) -> int | None:
    """只认「整个字符串就是一个非负整数」的情况。

    这条限制是刻意的：``9戰9勝`` 里也有数字，如果宽松地取第一个数字，
    战绩就会被当成评价分写进统计。宁可返回 None，也不要写错数。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value >= 0 and value == value else None
    s = _clean_num(str(value)).rstrip("人")
    s = s.replace(",", "")
    if not re.fullmatch(r"\d{1,9}", s):
        return None
    return int(s)


def _first_int(text: str) -> int | None:
    """从「技能Pt 5086」这种「标签+数字」同块文本里取第一个数字。"""
    m = re.search(r"\d[\d,]*", _clean_num(text))
    return _to_int(m.group(0)) if m else None


def _mean(values: list[float]) -> float | None:
    """均值；空集合返回 None 而不是 0——0 会被统计页画成「评价 0 分」的假数据点。"""
    vals = [v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not vals:
        return None
    return round(statistics.fmean(vals), 1)


# --------------------------------------------------------------------------- 落盘
def _serialize(records: list[dict]) -> str:
    """先完整序列化再动磁盘。

    如果边拼边写，``json.dumps`` 在中途遇到不可序列化的值就会留下半截文件；
    先拿到整段字符串，序列化失败时磁盘上一个字节都没变。
    """
    return json.dumps(records, ensure_ascii=False, indent=2)


def _write_payload(fh, payload: str) -> None:
    """单独的写动作，测试会替换它来模拟「写到一半进程被杀」。"""
    fh.write(payload)


def _atomic_write(records: list[dict], path: Path | None = None) -> None:
    """tmp + ``os.replace`` 原子落盘（同 ``webui/scheduler.py::_save_config`` 的思路）。

    直接 ``write_text`` 覆盖的话，一次 taskkill /F 或断电就会留下半截 JSON，
    整个留档库读不出来 —— 那等于把跑了几十局的对比数据一次性作废。
    tmp 名字带 pid，避免两个进程/线程互相踩同一个临时文件。
    """
    target = Path(path or RUNS_FILE)
    payload = _serialize(records)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f"{target.name}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            _write_payload(fh, payload)
            fh.flush()
            os.fsync(fh.fileno())        # 先真正落到盘，再换名；否则崩溃后可能换上一份空文件
        os.replace(tmp, target)          # 同盘 rename，原子：要么旧文件，要么新文件
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _read_all(path: Path | None = None, *, strict: bool = False) -> list[dict]:
    """读出全部记录（文件顺序 = 写入顺序，最早的在前面）。

    读坏了不抛异常：留档库是「有比没有好」的旁路数据，不能因为它让整条育成链崩掉。
    """
    target = Path(path or RUNS_FILE)
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError) as exc:
        if strict:
            raise RuntimeError(f"无法读取留档 {target.name}，拒绝覆盖") from exc
        _warn(f"读取 {target.name} 失败（{exc}），按空库处理")
        return []
    if not raw.strip():
        if strict:
            raise RuntimeError(f"留档 {target.name} 为空，拒绝覆盖")
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        if strict:
            raise RuntimeError(f"留档 {target.name} JSON 损坏，拒绝覆盖") from exc
        # 原子写保证了「半份文件」不该出现，真出现多半是外部手改/同步工具截断
        _warn(f"{target.name} 不是合法 JSON（{exc}），本次按空库读取，文件先原样保留")
        return []
    if not isinstance(data, list):
        if strict:
            raise RuntimeError(f"留档 {target.name} 顶层不是数组，拒绝覆盖")
        _warn(f"{target.name} 顶层不是数组（是 {type(data).__name__}），按空库读取")
        return []
    if strict and any(not isinstance(r, dict) for r in data):
        raise RuntimeError(f"留档 {target.name} 包含非对象记录，拒绝覆盖")
    return [r for r in data if isinstance(r, dict)]


# --------------------------------------------------------------------------- 规范化
def _normalize(run: dict, now: str | None = None) -> dict:
    """把调用方给的「可能缺字段、类型还不对」的 dict 补成稳定 schema。

    这里补的默认值都是**流程事实**，不是对结果的猜测：
    - ``tp_spent=15``：开始一局固定花 15 TP；
    - ``script=None``：未识别实际剧本时不猜测；
    - ``ok=False``：缺 ok 说明这局没走完结算，算成功会污染成功率。
    内容字段（名字/评价分/因子…）缺就是 None，绝不填 0 或空字符串冒充。
    """
    run = dict(run or {})

    ts = _as_iso(run.get("ts")) or (now or _now())
    started = _as_iso(run.get("started_at"))
    settled = _as_iso(run.get("settled_at"))

    # 耗时优先用调用方给的；没给就从起止时刻推——但两端都得有，缺一端宁可 None
    duration = run.get("duration_min")
    if isinstance(duration, str):
        try:
            duration = float(_clean_num(duration).rstrip("分"))
        except ValueError:
            duration = None
    if duration is None and started and settled:
        a, b = _epoch(started), _epoch(settled)
        if a is not None and b is not None and b >= a:
            duration = round((b - a) / 60.0, 1)
    duration = round(float(duration), 1) if isinstance(duration, (int, float)) and not isinstance(duration, bool) else None

    ok = bool(run.get("ok", False))

    reason = run.get("fail_reason")
    reason = str(reason).strip() if isinstance(reason, str) else None
    if ok or not reason:
        # 成功局带原因会让「失败原因分布」失真（失败数会对不上），统一清掉
        reason = None

    factors: list[str] = []
    seen: set[str] = set()
    raw_factors = run.get("factors")
    if isinstance(raw_factors, (list, tuple)):
        for item in raw_factors:
            text = str(item).strip() if isinstance(item, str) else ""
            if not text:
                continue
            key = re.sub(r"\s+", "", text)
            if key in seen:              # OCR 会把同一个因子在两屏里各读一次
                continue
            seen.add(key)
            factors.append(text)

    try:
        raw_tp = run.get("tp_spent", 15)
        tp_spent = int(raw_tp) if raw_tp is not None else None
    except (TypeError, ValueError):
        tp_spent = None

    out = {
        "ts": ts,
        "started_at": started,
        "settled_at": settled,
        "duration_min": duration,
        "ok": ok,
        "fail_reason": reason,
        "uma_name": _opt_str(run.get("uma_name")),
        "outfit": _opt_str(run.get("outfit")),
        "rank": _opt_str(run.get("rank")),
        "level": _opt_str(run.get("level")),
        "score": _to_int(run.get("score")),
        "record": _opt_str(run.get("record")),
        "fans": _to_int(run.get("fans")),
        "skill_pt": _to_int(run.get("skill_pt")),
        "factors": factors,
        "tp_spent": tp_spent,
        "script": _opt_str(run.get("script")),
    }

    # 未知键原样保留：calibrate_from_ocr 的 extracted_fields / coverage 就靠这条路进档
    for key, value in run.items():
        if key not in out:
            out[key] = value
    return out


def _opt_str(value) -> str | None:
    """空字符串 / None 一律收敛成 None，别让 '' 混进统计（'' 会被当成「有名字」）。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# --------------------------------------------------------------------------- 公开 API
def record(run: dict) -> dict:
    """追加一条记录，返回实际写进文件的那份 dict（已规范化）。

    调用方可以只给 ``{"ok": True, "score": 18642, ...}``，其余字段由 ``_normalize`` 补齐；
    也可以直接把 ``calibrate_from_ocr`` 的返回值 ``update`` 进来，两者键名是同一套。
    """
    entry = _normalize(run)
    with _WRITE_LOCK, _process_write_lock():
        records = _read_all(strict=True)
        records.append(entry)
        _atomic_write(records)
    return entry


def load(limit: int = 20) -> list[dict]:
    """取最近 ``limit`` 条，新的在前。``limit<=0`` 返回空列表（不做「0=全部」的隐式约定）。"""
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        return []
    return _newest_first(_read_all())[:limit]


def snapshot(limit: int = 20, days: int = 7) -> tuple[list[dict], dict]:
    """Compute rows and stats from one archive read, avoiding mixed generations."""
    with _WRITE_LOCK:
        records = _read_all()
        rows = _newest_first(records)[:limit] if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else []
        return rows, stats(days, records=records)


def _newest_first(records: list[dict]) -> list[dict]:
    """按 ts 倒序；ts 解析不了的排最后。

    不直接 ``reversed(records)``：手工补录的记录 ts 会比它所在位置更早，
    倒序出来就不是「最近 N 条」了。ts 坏的也不能丢，排最后留着给人工看。
    """
    def key(pair):
        index, rec = pair
        epoch = _epoch(rec.get("ts"))
        return (1, epoch, index) if epoch is not None else (0, 0.0, index)

    return [rec for _, rec in sorted(enumerate(records), key=key, reverse=True)]


def stats(days: int = 7, *, records: list[dict] | None = None) -> dict:
    """聚合最近 ``days`` 天的记录。

    返回（键名稳定，统计页直接吃）::

        total            窗口内总次数
        ok / failed      成功 / 失败次数
        success_rate     成功率（0~1，1 位小数以外四舍五入到 3 位）；无记录为 None
        fail_reasons     {原因: 次数}，按次数降序
        failed_without_reason  失败但没记原因的局数（单独给，不塞进 fail_reasons 编个名字）
        avg_duration_min 平均耗时（分钟）
        avg_score        平均评价分
        avg_fans         平均粉丝数
        best             评价分最高的一局（整条记录）；没有可比记录为 None
        tp_spent_total   窗口内记录的 TP 消耗合计（账实核对用）
        all_time_total   文件里所有记录的总数（不受窗口限制）
        days / since     窗口参数起点（ISO）
        skipped_no_ts    ts 坏掉、无法归入窗口而被跳过的条数

    均值只对「这一项有值」的记录求平均：缺字段的局不能按 0 分参与，否则平均值会
    随着覆盖率变差而无理由地掉下去。
    """
    span = days if isinstance(days, int) and not isinstance(days, bool) and days > 0 else 7
    now = datetime.now().astimezone()
    since = now - timedelta(days=span)
    since_epoch = since.timestamp()

    everything = _read_all() if records is None else records
    window: list[dict] = []
    skipped = 0
    for rec in everything:
        epoch = _epoch(rec.get("ts"))
        if epoch is None:
            skipped += 1
            continue
        if since_epoch <= epoch <= now.timestamp():
            window.append(rec)

    ok_runs = [r for r in window if r.get("ok")]
    failed = [r for r in window if not r.get("ok")]

    reasons: dict[str, int] = {}
    for rec in failed:
        reason = rec.get("fail_reason")
        if isinstance(reason, str) and reason.strip():
            key = reason.strip()
            reasons[key] = reasons.get(key, 0) + 1

    total = len(window)
    scored = [r for r in window if _to_int(r.get("score")) is not None]
    best = None
    if scored:
        best = max(scored, key=lambda r: (_to_int(r.get("score")) or 0, _epoch(r.get("ts")) or 0.0))

    tp_total = 0
    tp_unknown = 0
    for rec in window:
        try:
            if rec.get("tp_spent") is None or rec.get("tp_spent_evidence") != "confirmed_start":
                raise ValueError("unverified TP consumption")
            tp_total += int(rec["tp_spent"])
        except (TypeError, ValueError):
            tp_unknown += 1

    # Calendar-day/month sums of successfully recorded per-run gains only.
    # Older runs lack this field, so these are observed subtotals, not game-wide totals.
    daily_gains, monthly_gains = [], []
    for rec in everything:
        epoch = _epoch(rec.get("settled_at") or rec.get("ts"))
        gain = rec.get("fans_gained")
        if not rec.get("ok") or epoch is None or isinstance(gain, bool) or not isinstance(gain, int) or gain < 0:
            continue
        if epoch > now.timestamp():
            continue  # Future-dated or misclocked records are not gains yet.
        local = datetime.fromtimestamp(epoch, now.tzinfo)
        if local.year == now.year and local.month == now.month:
            monthly_gains.append(gain)
            if local.date() == now.date():
                daily_gains.append(gain)

    return {
        "fans_gained_today": sum(daily_gains) if daily_gains else None,
        "fans_gained_month": sum(monthly_gains) if monthly_gains else None,
        "fans_gained_today_runs": len(daily_gains),
        "fans_gained_month_runs": len(monthly_gains),
        "days": span,
        "since": since.replace(microsecond=0).isoformat(),
        "total": total,
        "ok": len(ok_runs),
        "failed": len(failed),
        "success_rate": round(len(ok_runs) / total, 3) if total else None,
        "fail_reasons": dict(sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))),
        "failed_without_reason": sum(
            1 for r in failed if not (isinstance(r.get("fail_reason"), str) and r["fail_reason"].strip())
        ),
        "avg_duration_min": _mean([r.get("duration_min") for r in window]),
        "avg_score": _mean([_to_int(r.get("score")) for r in scored]),
        "avg_fans": _mean([_to_int(r.get("fans")) for r in window if _to_int(r.get("fans")) is not None]),
        "best": best,
        "tp_spent_total": tp_total,
        "tp_spent_unknown_count": tp_unknown,
        "all_time_total": len(everything),
        "skipped_no_ts": skipped,
    }


# --------------------------------------------------------------------------- OCR 校准
# 繁中服的文案里会混进简体字形（OCR 模型对「級/级」「戰/战」经常给两种写法，
# train_settle.py 里也已经为此写了「歷代評價分數 / 历代評價分數」双份判断）。
# 统一 fold 一遍再匹配标签，就不用给每个标签写两个变体。
_FOLD_MAP = str.maketrans({
    "级": "級", "价": "價", "战": "戰", "胜": "勝", "获": "獲", "丝": "絲",
    "练": "練", "养": "養", "详": "詳", "号": "號", "称": "稱", "数": "數",
    "结": "結", "评": "評", "历": "歷", "计": "計", "绩": "績",
})

_LABEL_SCORE = "評價分數"
_LABEL_LEVEL = "培育等級"
_LABEL_FANS = "累計粉絲數"

# 因子条目的前缀符号。◎○△ 是用户点名的三种，其余是游戏里同样会出现的等级符号。
_FACTOR_MARKS = "◎○●△▲☆★◇◆〇□■"

# 这些是**页面标签**，不是赛马娘名。真实界面里「培育賽馬娘」就贴在名字正上方，
# 距离比名字本身还近，不做黑名单就会把标签当名字抓走（实测踩过）。
_LABEL_BLACKLIST = {
    "培育赛馬娘", "培育賽馬娘", "培育赛马娘", "培育賽马娘", "賽馬娘", "赛馬娘",
    "自主訓練培育結果", "自主訓練培育履歴", "自主訓練培育履歷", "主題", "主题",
    "基礎能力", "基础能力", "資質", "资质", "戰績", "战绩", "獲得狀態", "获得状态",
    "獲得道具", "获得道具", "統計成績", "统计成绩",
    # 2026-11-01 实测：履历帧里这些标签被当成了马名（"腳質資質"）
    "腳質", "脚质", "腳質資質", "評價", "评价", "詳情", "详情", "點數", "点数",
    "技能Pt", "技能", "稱號", "称号", "因子", "繼承", "继承",
    # 腳質/距離/場地的取值也常被误认成马名
    "領頭", "领头", "前列", "居中", "後追", "后追", "逃跑", "差行", "先行",
    "草地", "泥地", "沙地", "短距離", "短距离", "一哩", "中距離", "中距离",
    "長距離", "长距离", "競賽", "竞赛",
}

_NAME_BRACKET = re.compile(r"^([^\[\]【】]{1,12})[\[【]([^\]】]{1,16})[\]】]$")
_OUTFIT_ONLY = re.compile(r"^[\[【]([^\]】]{1,16})[\]】]$")
_RECORD_PAT = re.compile(r"(\d{1,3})\s*[戰战戦]\s*(\d{1,3})\s*[勝胜]")
_SKILL_PT = re.compile(r"技能\s*[Pp][Tt]")
_LEVEL_VAL = re.compile(r"[SABCDEFG]{1,2}\+?")
_THOUSANDS_FANS = re.compile(r"\d{1,3}(?:,\d{3})+\s*人")


def _fold(text: str) -> str:
    """去掉所有空白再做简繁归一，用于标签/等级这类「只比字形」的匹配。"""
    return re.sub(r"[\s　\u00a0]+", "", str(text or "")).translate(_FOLD_MAP)


def _items(blocks: list[dict]) -> list[dict]:
    """把 OCR 块整理成内部结构，顺手扔掉结构不合法的块。

    提前过滤掉 box 坏掉的块，后面所有几何判断就不用到处判 None。
    """
    out: list[dict] = []
    for block in blocks or []:
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        box = block.get("box")
        if not isinstance(text, str) or not text.strip():
            continue
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            continue
        try:
            x, y, w, h = (float(v) for v in box)
        except (TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        out.append({
            "i": len(out),
            "text": text.strip(),
            "fold": _fold(text),
            "box": (x, y, w, h),
        })
    return out


def _find_label(items: list[dict], label: str) -> dict | None:
    """找标签块。同一标签可能被 OCR 拆成两块（「評價」+「分數」），
    所以既认「包含标签」的整块，也认「全屏文本里出现过」这种退化情况。
    """
    for item in items:
        if label in item["fold"]:
            return item
    return None


def _value_near(anchor: dict, items: list[dict], accept, used: set[int],
                max_gap: float = 150.0, max_dx: float = 340.0) -> dict | None:
    """在标签周围找「像这个字段」的块。

    游戏里数值基本排在标签正下方（等级页、报酬页都是居中竖排），所以优先取下方最近、
    水平对齐的那个；同排右侧（技能Pt 那种）靠 gap≈0 也能被覆盖。
    ``used`` 里的块已经被别的字段认领，不能重复消费——否则粉丝数会被当成评价分。
    """
    ax, ay, aw, ah = anchor["box"]
    acx = ax + aw / 2
    best = None
    best_key = None
    for item in items:
        if item["i"] == anchor["i"] or item["i"] in used:
            continue
        if not accept(item):
            continue
        bx, by, bw, bh = item["box"]
        bcx = bx + bw / 2
        gap = by - (ay + ah)                  # >0 = 在标签下方
        if gap < -ah * 1.2 or gap > max_gap:
            continue
        dx = abs(bcx - acx)
        if dx > max_dx:
            continue
        key = (0 if gap >= 0 else 1, abs(gap), dx)
        if best_key is None or key < best_key:
            best, best_key = item, key
    return best


def _accept_score(item: dict) -> bool:
    """评价分：纯数字（可带千分位），且不能带「人」——否则会把粉丝数当成评价分。"""
    s = _clean_num(item["text"])
    if s.endswith("人"):
        return False
    return bool(re.fullmatch(r"\d{1,7}|\d{1,3}(?:,\d{3}){1,2}", s))


def _accept_level(item: dict) -> bool:
    """培育等级：1~2 个大写字母（SS/S/A/B…），可带「+」。"""
    return bool(_LEVEL_VAL.fullmatch(item["fold"].upper()))


def _accept_fans(item: dict) -> bool:
    """粉丝数：数字，可带千分位和「人」后缀。"""
    return bool(re.fullmatch(r"\d[\d,]*人?", _clean_num(item["text"])))


def _accept_plain_int(item: dict) -> bool:
    return _to_int(item["text"]) is not None


def _inline_value(anchor: dict, label: str, accept) -> dict | None:
    """标签和数值被 OCR 揉进同一个块时（「培育等級SS」「評價分數18642」），取标签后面的尾巴。

    这类合块的召回率很依赖尾巴判定：尾巴必须**整体**通过 accept 才算数，
    所以「評價分數達到 12345 以上」这种句子不会被当成数值。
    """
    fold = anchor["fold"]
    pos = fold.find(label)
    if pos < 0:
        return None
    tail = fold[pos + len(label):].lstrip(":：")
    if not tail:
        return None
    probe = {"i": anchor["i"], "text": tail, "fold": tail, "box": anchor["box"]}
    return probe if accept(probe) else None


def calibrate_from_ocr(blocks: list[dict]) -> dict:
    """从一次结算过程的 OCR 文字块里尽力提取结构化字段。

    ``blocks`` 就是 ``nav_lib.ocr()`` 的返回：``[{"text": str, "box": [x, y, w, h], "score": float}, ...]``，
    可以是一次整屏、也可以把整条结算链几屏的块拼起来（本函数只按文字和相对位置判断，
    不要求同屏——同一个字段出现多次时取「第一个认出来的」）。

    返回的键与 ``record()`` 的 schema 同名，可直接 ``record({**base, **calibrate_from_ocr(blocks)})``。
    另附三个诊断键：

    - ``extracted_fields``：真正认出来的字段名（其余是 None，不是 0/''）；
    - ``coverage``：认出来的比例，``len(extracted_fields) / 9``；
    - ``notes``：可疑但被丢弃的观察结果（如「9戰10勝」胜场多于出赛场），便于人工复核。

    刻意不做的事：不猜名字（只认「名[称号]」这种可靠形态）、不按评价分反推等级、
    不给缺失字段填 0。缺就是 None —— 编造出来的平均分比没有平均分更糟。
    """
    items = _items(blocks)
    used: set[int] = set()
    notes: list[str] = []
    result: dict = {key: None for key in CONTENT_FIELDS}
    result["factors"] = []

    # ---- 赛马娘名 + 称号 ----
    name_item = None
    for item in items:
        m = _NAME_BRACKET.match(item["fold"])
        if m:
            result["uma_name"] = m.group(1).strip()
            result["outfit"] = m.group(2).strip()
            name_item = item
            break
    if name_item is None:
        # OCR 把「小栗帽」和「[星光躍動]」拆成两块时：方括号块是强特征，
        # 再往上/下找最近的一块纯文字当名字（要求在它正上方 80px 内，避免乱配）
        for item in items:
            m = _OUTFIT_ONLY.match(item["fold"])
            if not m:
                continue
            ix, iy, iw, ih = item["box"]
            icx = ix + iw / 2
            cands = []
            for other in items:
                if other["i"] == item["i"]:
                    continue
                ox, oy, ow, oh = other["box"]
                if not re.fullmatch(r"[\u4e00-\u9fff·・]{2,10}", other["fold"]):
                    continue
                if _fold(other["text"]) in _LABEL_BLACKLIST:
                    continue                       # 页面标签，不是名字
                vertical = iy - (oy + oh)          # 名字在称号上方时的间距
                # 名字可能在称号上方，也可能在下方（实测「小栗帽」就在 [星光躍動] 下面），
                # 所以两个方向都给窗口，靠距离排序取最近的。
                if -140 < vertical <= 90:
                    cands.append((abs(vertical), abs(ox + ow / 2 - icx), other))
            if cands:
                cands.sort(key=lambda t: (t[0], t[1]))
                result["uma_name"] = cands[0][2]["text"]
                result["outfit"] = m.group(1).strip()
                break

    # ---- 战绩（N戰N勝）：形态足够独特，全屏扫即可 ----
    for item in items:
        m = _RECORD_PAT.search(item["fold"])
        if not m:
            continue
        races, wins = int(m.group(1)), int(m.group(2))
        if wins > races:
            # 胜场多于出赛场是 OCR 误读（或把别处的数字拼进来了），宁可留空
            notes.append(f"战绩「{m.group(0)}」胜场多于出赛场，已忽略")
            continue
        result["record"] = f"{races}戰{wins}勝"
        used.add(item["i"])
        break

    # ---- 技能Pt ----
    skill_item = None
    for item in items:
        if _SKILL_PT.search(item["text"]):
            value = _first_int(item["text"])
            if value is not None:                  # 「技能Pt 5086」同块
                result["skill_pt"] = value
                skill_item = item
                used.add(item["i"])
                break
    if result["skill_pt"] is None:
        label = next((it for it in items if _SKILL_PT.search(it["text"])), None)
        if label is not None:                      # 「技能Pt」和数字分成两块
            value_item = _value_near(label, items, _accept_plain_int, used, max_gap=90, max_dx=220)
            if value_item is not None:
                result["skill_pt"] = _to_int(value_item["text"])
                used.add(value_item["i"])

    # ---- 粉丝数 ----
    fans_label = _find_label(items, _LABEL_FANS)
    if fans_label is not None:
        value_item = _inline_value(fans_label, _LABEL_FANS, _accept_fans) \
            or _value_near(fans_label, items, _accept_fans, used)
        if value_item is not None:
            result["fans"] = _to_int(value_item["text"])
            used.add(value_item["i"])
    if result["fans"] is None:
        # 没有标签时的兜底：只认带千分位且带「人」的形态（276,908人）。
        # 光秃秃的数字绝不猜——屏幕上到处都是数字。
        for item in items:
            if item["i"] in used:
                continue
            if _THOUSANDS_FANS.fullmatch(item["fold"]):
                result["fans"] = _to_int(item["text"])
                used.add(item["i"])
                break

    # ---- 评价分 ----
    score_label = _find_label(items, _LABEL_SCORE)
    if score_label is not None:
        value_item = _inline_value(score_label, _LABEL_SCORE, _accept_score) \
            or _value_near(score_label, items, _accept_score, used)
        if value_item is not None:
            result["score"] = _to_int(value_item["text"])
            used.add(value_item["i"])

    # ---- 培育等级 ----
    level_label = _find_label(items, _LABEL_LEVEL)
    if level_label is not None:
        value_item = _inline_value(level_label, _LABEL_LEVEL, _accept_level) \
            or _value_near(level_label, items, _accept_level, used, max_gap=120, max_dx=220)
        if value_item is not None:
            raw = value_item["text"].strip()
            result["level"] = raw
            result["rank"] = _fold(raw).upper()     # 规范形：全角/小写/空格都收掉，排序才稳定
            used.add(value_item["i"])

    # ---- 因子列表 ----
    factors: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = item["text"].strip()
        if not text or text[0] not in _FACTOR_MARKS:
            continue
        body = text.lstrip(_FACTOR_MARKS).strip()
        if not body:                                  # 孤零零一个符号，没有内容
            continue
        if not re.search(r"[\u4e00-\u9fff\u3040-\u30ff]", body):
            continue        # 「●···」「◎ ・」这类纯符号/省略号不是因子名（实测踩过）
        key = _fold(text)
        if key in seen:
            continue
        seen.add(key)
        factors.append(text)
    result["factors"] = factors

    extracted = [key for key in CONTENT_FIELDS if result.get(key) not in (None, [], "")]
    result["extracted_fields"] = extracted
    result["coverage"] = round(len(extracted) / len(CONTENT_FIELDS), 3)
    result["notes"] = notes
    return result


# --------------------------------------------------------------------------- 自检
def _selfcheck() -> None:
    """``python tools/runs.py`` 时跑一遍真实样例，方便手工确认提取逻辑没退化。"""
    sample = [
        {"text": "培育結束確認", "box": [200, 120, 320, 60], "score": 0.95},
        {"text": "小栗帽[星光躍動]", "box": [150, 240, 420, 48], "score": 0.97},
        {"text": "培育等級", "box": [300, 520, 120, 32], "score": 0.95},
        {"text": "SS", "box": [345, 568, 60, 44], "score": 0.93},
        {"text": "評價分數", "box": [300, 700, 120, 32], "score": 0.94},
        {"text": "18642", "box": [315, 748, 100, 40], "score": 0.92},
        {"text": "主要獲勝經歷", "box": [160, 900, 200, 30], "score": 0.90},
        {"text": "9戰9勝", "box": [160, 942, 120, 30], "score": 0.90},
        {"text": "累計粉絲數", "box": [300, 1020, 140, 30], "score": 0.90},
        {"text": "276,908人", "box": [300, 1062, 160, 34], "score": 0.90},
        {"text": "技能Pt 5086", "box": [60, 1180, 180, 28], "score": 0.90},
        {"text": "◎ 力量", "box": [60, 300, 120, 28], "score": 0.88},
        {"text": "○ 耐力", "box": [60, 342, 120, 28], "score": 0.88},
    ]
    got = calibrate_from_ocr(sample)
    for key in CONTENT_FIELDS:
        print(f"  {key:12s} = {got.get(key)!r}")
    print(f"  coverage     = {got['coverage']}  ({len(got['extracted_fields'])}/9)")
    print(f"  data file    = {RUNS_FILE}")


if __name__ == "__main__":
    _selfcheck()
