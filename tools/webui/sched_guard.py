"""资源守卫：红线判定、资源账本读取、TP/RP 补充请求与准入。"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_WEB_DIR = str(_Path(__file__).resolve().parent)
if _WEB_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_DIR)

from datetime import timedelta
from sched_env import now
import json, re, sys, time
from sched_timeline import _fmt, _num

# ---------------------------------------------------------------- 资源红线（2026-11-01 用户更新）
# 允许脚本自己花：TP、RP、金币
# 绝对不许碰：宝石（抽卡资源）
# 必须先问用户：用道具恢复 TP/RP
SPEND_ALLOWED = {"tp", "rp", "coin"}
SPEND_FORBIDDEN = {"gem", "jewel"}
SPEND_ASK = {"recovery_item"}

# refill.py 自证行：RESULT ok=True kind=tp before=8 after=11 spent_items=3 spent_gem=0
# before/after 是脚本自己前后读屏的实测值，用来记账（要求点数可能少于实得）。
_REFILL_RESULT_RE = re.compile(
    r"RESULT ok=(True|False) kind=(tp|rp) before=(\S+) after=(\S+)")

def _metrics(scheduler, paths) -> dict:
    """当前资源（TP/RP 由账本推算，金币/宝石来自最近一次 OCR 缓存）。"""
    try:
        if hasattr(scheduler.engine, "ledger") and hasattr(scheduler.engine, "cached_metrics"):
            m = dict(scheduler.engine.cached_metrics() or {})
            m.update(scheduler.engine.ledger())
            return m
        if hasattr(scheduler.engine, "cached_metrics"):
            return scheduler.engine.cached_metrics() or {}
    except Exception:
        pass
    return {}

def _consume(scheduler, paths, tp: int = 0, rp: int = 0, why: str = "") -> None:
    """自己的动作造成的资源消耗，立刻记账（之后按固定速率自动回补）。"""
    if not hasattr(scheduler.engine, "ledger_consume"):
        raise RuntimeError("资源账本不可用，不能安全继续")
    try:
        scheduler.engine.ledger_consume(tp=tp, rp=rp, why=why)
    except Exception as exc:
        scheduler._log(f"记账失败，停止调度等待校准：{exc}", "error")
        raise

def _resource_cur(scheduler, paths, key: str) -> int | None:
    """读账本里的当前值。

    账本给的是**整数**（如 57），以前这里按 "57/100" 去 split("/")，
    永远拿不到值 → 返回 None → 「资源够不够」这一关直接形同虚设。
    两种格式都兼容，避免以后又改回去踩坑。
    """
    metrics = scheduler._metrics()
    if metrics.get("uncalibrated"):
        return None
    raw = metrics.get(key)
    if isinstance(raw, bool):          # bool 是 int 子类，先挡掉
        return None
    if isinstance(raw, (int, float)):
        return int(raw)
    txt = str(raw or "").strip()
    if not txt:
        return None
    txt = txt.split("/")[0].strip()
    try:
        return int(txt)
    except ValueError:
        return None

def _rp_cur(scheduler, paths) -> int | None:
    return scheduler._resource_cur("rp")

def _tp_cur(scheduler, paths) -> int | None:
    return scheduler._resource_cur("tp")

def _refill_cfg(scheduler, paths) -> dict:
    """读补充策略，并做一次安全降级。

    宝石是用户设的红线例外：即使设置里选了 gem，只要 `refill_allow_gem`
    没打开，就降级为 wait。这样"模式留着但开关关了"不会变成一条花钱的后门。
    """
    mode = str(scheduler.settings.get("refill_mode") or "wait").strip().lower()
    allow_gem = bool(scheduler.settings.get("refill_allow_gem"))
    if mode == "gem" and not allow_gem:
        mode = "wait"
    if mode not in ("wait", "item", "gem"):
        mode = "wait"
    return {
        "mode": mode,
        "points": max(1, min(20, int(_num(scheduler.settings.get("refill_points")) or 1))),

        "allow_gem": allow_gem,
    }

def refill_requests(scheduler, paths) -> list[dict]:
    """待确认的补充请求（给助手在对话里转达给用户；无人值守时不影响跑批）。"""
    with scheduler.lock:
        return [dict(r) for r in (scheduler.config.get("refill_requests") or [])]

def clear_refill_requests(scheduler, paths) -> int:
    n = len(scheduler.config.get("refill_requests") or [])
    with scheduler.lock:
        scheduler.config["refill_requests"] = []
        scheduler.config["pending_refill"] = None
        scheduler._save_config()
    return n

def pending_refill(scheduler, paths) -> dict | None:
    with scheduler.lock:
        return dict(scheduler.config.get("pending_refill") or {}) or None

def _request_refill(scheduler, paths, kind: str, need: int, cur: int,
                    task: dict, cfg: dict) -> None:
    """资源不足且策略是道具/宝石：登记一条待确认请求，等用户点「允许」。

    早期这里只写日志、只排期，从不落 `pending_refill` —— 于是
    `approve_refill()` 永远答「没有待确认的补充请求」，整条「道具/宝石补充」
    的路是断的：设置里选 item 和选 wait 完全等价。授权语义仍是逐次确认
    （道具/宝石没有常驻授权），所以这里只登记、不动资源；用户点了「允许」
    才真去跑脚本。
    """
    points = int(cfg["points"])
    req = {
        "kind": kind, "need": need, "cur": cur, "points": points,
        "mode": cfg["mode"], "task": task["id"], "at": _fmt(now()),
    }
    with scheduler.lock:
        scheduler.config["pending_refill"] = req
        rows = [dict(r) for r in (scheduler.config.get("refill_requests") or [])]
        rows.append(req)
        scheduler.config["refill_requests"] = rows[-20:]   # 只留最近 20 条给界面
        scheduler._save_config()
    label = "宝石" if cfg["mode"] == "gem" else "道具"
    scheduler._log(f"🔔 「{task['label']}」{kind.upper()} 不足（{cur}/{need}）："
              f"建议用{label}补 {points} 点，等你在页面上点「允许」", "warn")
    # 同时按自然恢复排一次：没人值守也不会卡在这儿
    interval = float(scheduler.settings.get(f"{kind}_recover_minutes")
                     or (10 if kind == "tp" else 120))
    when = now() + timedelta(minutes=interval * max(0, need - cur))
    with scheduler.lock:
        task["next_run"] = _fmt(when)
        scheduler._save_config()
    scheduler._log(f"⏸ 未确认前按等待处理，排到 {when.strftime('%m-%d %H:%M')} 再看", "warn")

def _run_refill(scheduler, paths, kind: str, points: int, mode: str) -> bool:
    """调 tools/refill.py 真去补资源；成功则按**实测增量**校正账本。"""
    # 注意：不要自己塞 sys.executable —— Engine.run_script 内部已经拼成
    #   [python, "-u", *argv]
    # 传解释器进去会变成「拿 python.exe 当脚本跑」，直接
    #   SyntaxError: Non-UTF-8 code starting with ''
    # 2026-11-01 踩过：补充永远失败，日志只看得到一句语法错误。
    argv = [str(paths.root / "tools" / "refill.py"),
            "--kind", kind, "--points", str(points), "--mode", mode]
    if mode == "gem":
        if not scheduler.settings.get("refill_allow_gem"):
            scheduler._log("🚫 宝石补充未开启（refill_allow_gem=False），拒绝执行", "warn")
            return False
        argv.append("--allow-gem")
    if not hasattr(scheduler.engine, "run_script"):
        scheduler._log("⚠️ 引擎不支持跑脚本，无法补充", "warn")
        return False
    scheduler._log(f"🔧 开始用{'宝石' if mode == 'gem' else '道具'}补充 {points} 点 {kind.upper()}…")
    rc = scheduler.engine.run_script(argv, timeout=300)
    if rc == 0:
        gained = scheduler._refill_gained(kind)
        scheduler._recalibrate_after_refill(kind, points, gained)
        scheduler._log(f"✅ 已补充 {kind.upper()}"
                  + (f"（实测 +{gained} 点）" if gained else f"（要求 {points} 点）"))
        return True
    scheduler._log(f"❌ 补充 {kind.upper()} 失败（退出码 {rc}），改为等待自然恢复", "warn")
    return False

def _refill_gained(scheduler, paths, kind: str) -> int | None:
    """从引擎保留的 refill.py RESULT 行取实测增量。

    脚本自己会前后各读一次屏再自证 `after - before >= points`，这一行就是
    唯一的「实得」来源；引擎 `_run_script_process` 在跑完后保留它。
    取不到（旧引擎、被中断、脚本异常退出）就返回 None —— 绝不当成 0。
    """
    line = getattr(scheduler.engine, "_script_refill_result", None)
    if type(line) is not str:
        return None
    m = _REFILL_RESULT_RE.match(line)
    if m is None or m[1] != "True" or m[2] != kind:
        return None
    before, after = _num(m[3]), _num(m[4])
    if before is None or after is None:
        return None
    gained = int(after - before)
    return gained if gained > 0 else None

def _recalibrate_after_refill(scheduler, paths, kind: str, points: int, gained: int | None = None) -> None:
    """补充成功后校正账本。

    为什么不直接 `ledger_add(points)`：一个 TP 回复药可能一次 +10/+20 点，
    按"要求几点"记账会**少记**，之后排期全错。所以优先重新读一次屏幕上的
    真实数值（引擎自带 `_read_tp_rp_once`）；读不到就用脚本自证的实测增量；
    两者都没有才退回按点数记，并且日志里说清那是「要求值不是实得」。
    """
    try:
        # 补完之后人通常还停在补充面板上，直接读屏只会读到"面板里的数字"或干脆失败
        # （实测就出现过"读屏校准失败，退回按点数记账"）。所以先回主页再读。
        try:
            if hasattr(scheduler.engine, "ensure_game"):
                scheduler.engine.ensure_game(need_home=True)
        except Exception:
            pass
        reader = getattr(scheduler.engine, "_read_tp_rp_once", None)
        calib = getattr(scheduler.engine, "ledger_calibrate", None)
        if reader is not None and calib is not None:
            tp, rp = reader()
            value = tp if kind == "tp" else rp
            if value is not None:
                calib(**{kind: value})
                scheduler._log(f"📒 补充后已重新读屏校准：{kind.upper()} = {value}")
                return
            scheduler._log("⚠️ 补充成功但读屏校准失败，退回记账", "warn")
    except Exception as exc:
        scheduler._log(f"⚠️ 补充后校准异常：{exc}（退回记账）", "warn")
    if gained:
        record, why = gained, f"补充 {kind.upper()}（脚本实测增量）"
    else:
        record, why = points, f"补充 {kind.upper()}（要求值，未取得实得）"
    try:
        if hasattr(scheduler.engine, "ledger_add"):
            scheduler.engine.ledger_add(**{kind: record}, why=why)
            scheduler._log(f"📒 按 {record} 点记账（{why}）")
    except Exception as exc:
        scheduler._log(f"⚠️ 补充成功但记账失败：{exc}", "warn")

def approve_refill(scheduler, paths) -> dict:
    """用户点了「允许」：真的去补。"""
    req = scheduler.pending_refill()
    if not req:
        return {"ok": False, "error": "没有待确认的补充请求"}
    with scheduler.lock:
        scheduler.config["pending_refill"] = None
        scheduler._save_config()
    ok = scheduler._run_refill(req["kind"], int(req["points"]), req["mode"])
    if ok:
        t = scheduler.task(req.get("task") or "train")
        if t:
            with scheduler.lock:
                t["next_run"] = _fmt(now() + timedelta(seconds=20))
                t["user_armed"] = True    # 用户点了「允许」：继续跑就是点名
                scheduler._save_config()
    return {"ok": ok, "kind": req["kind"], "points": req["points"], "mode": req["mode"]}

def reject_refill(scheduler, paths) -> dict:
    """用户点了「拒绝」：放弃补充，改等自然恢复。"""
    req = scheduler.pending_refill()
    with scheduler.lock:
        scheduler.config["pending_refill"] = None
        scheduler._save_config()
    if req:
        scheduler._log(f"⏸ 已拒绝用{'宝石' if req.get('mode') == 'gem' else '道具'}"
                  f"补充 {req['kind'].upper()}，改为等自然恢复")
    return {"ok": True}

def _resource_ok(scheduler, paths, kind: str, need: int, task: dict) -> bool:
    """资源是否够跑这一轮；不够就按恢复时间重排，并记一条日志。

    TP/RP 都是账本推算值（启动时读一次 + 之后按固定速率回补），
    所以「还要等多久」可以直接算出来，不需要读屏。
    """
    cur = scheduler._tp_cur() if kind == "tp" else scheduler._rp_cur()
    if cur is None:
        # 账本还读不出来（没校准 / 文件坏）→ **不放行**。
        # 这条门槛的意义就是「不确定的时候不要花」，以前这里 return True
        # 是 fail-open，等于账簿坏了反而随便花。
        with scheduler.lock:
            task["next_run"] = _fmt(now() + timedelta(minutes=10))
            scheduler._save_config()
        scheduler._log(
            f"⏸ 「{task['label']}」资源账本还没校准，先不动（10 分钟后再看）。"
            f"请在设置里校准一次 TP/RP",
            "warn",
        )
        return False
    if cur >= need:
        return True

    # ---- 不够：按「资源不足时怎么办」的设置走 ----
    cfg = scheduler._refill_cfg()
    if kind == "tp" and scheduler._train_mode() == "unlimited":
        cfg = {**cfg, "mode": "wait"}
    if cfg["mode"] in ("item", "gem"):
        scheduler._request_refill(kind, need, cur, task, cfg)
        return False
    interval = float(scheduler.settings.get(f"{kind}_recover_minutes") or (10 if kind == "tp" else 120))
    lack = need - cur
    first = scheduler._metrics().get(f"{kind}_next_in")
    if (not isinstance(first, bool) and isinstance(first, (int, float))
            and 0 <= first <= interval * 60):
        seconds = first + (lack - 1) * interval * 60 + 90
    else:
        seconds = interval * lack * 60 + 90
    when = now() + timedelta(seconds=seconds)
    with scheduler.lock:
        task["next_run"] = _fmt(when)
        scheduler._save_config()
    scheduler._log(
        f"⏸ 「{task['label']}」需要 {need} {kind.upper()}，当前只有 {cur}，"
        f"已排到 {when.strftime('%m-%d %H:%M')} 再试",
        "warn",
    )
    return False

def _may_spend(scheduler, paths, task: dict) -> bool:
    """这个任务要花的资源，按当前红线允不允许自动花。

    育成花 TP、竞技场花 RP —— 都在允许清单里，红线上放行；但还要用户
    「点过名」（`user_armed`）才自动花：勾选任务、立即运行、指定排期都会
    置位，取消勾选与停止会撤销，且该标记随配置跨重启保留。
    所以这里不能只比清单 —— 只比清单会让下面的「本次会话未确认」分支
    变成恒不执行的死代码。
    宝石相关的一律 False。
    """
    resource = {"train": "tp", "arena": "rp"}.get(task["id"])
    if resource is None:
        return True
    if resource in SPEND_FORBIDDEN or resource not in SPEND_ALLOWED:
        return False
    return task.get("user_armed") is True

def _apply_rp_dialog_calibration(scheduler, paths, tid: str) -> None:
    """脚本里出现过「RP不足」弹窗 → 把账本 RP 校准成 0。

    弹窗是硬证据：游戏只有真的 RP=0 才会弹它。按用户 2026-11-01 的要求，
    出现即校准，比等推算漂移可靠。
    """
    f = paths.root / "_debug" / "rp_calibrate.json"
    try:
        if not f.exists():
            return
        import json as _json
        data = _json.loads(f.read_text(encoding="utf-8") or "{}")
        f.unlink(missing_ok=True)
        stamp = _num(data.get("at")) if isinstance(data, dict) else None
        started = scheduler.current_started.timestamp() if scheduler.current_started else None
        if (tid != "arena" or stamp is None or started is None or
                not started <= stamp <= time.time() + 5 or data.get("rp") != 0):
            scheduler._log("⚠️ 忽略过期或不匹配的 RP 不足证据", "warn")
            return
        calib = getattr(scheduler.engine, "ledger_calibrate", None)
        if calib is not None:
            calib(rp=0)
            scheduler._log("📒 见到「RP不足」弹窗 → 账本 RP 已校准为 0")
    except Exception as exc:
        scheduler._log(f"⚠️ RP 弹窗校准失败：{exc}", "warn")
