"""任务定义表与默认设置：默认值、任务定义、迁移与归一化（纯数据与纯函数）。"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_WEB_DIR = str(_Path(__file__).resolve().parent)
if _WEB_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_DIR)

from sched_env import is_unverified_feature
import json
from daily_race_settings import daily_settings_defaults, merge_daily_settings
from feature_runtime import feature_task_definitions
from monthly_shop import merge_shop_settings, shop_settings_defaults
from sched_timeline import _fmt, _norm_hhmm, _num, _parse
from story_character_route import CharacterStoryRequest
from story_route import StoryRequest
from story_settings import merge_story_settings, story_settings_defaults
from tour_route import TourRequest
from tour_settings import merge_tour_settings, tour_settings_defaults

# ---------------------------------------------------------------- 默认设置
DEFAULT_SETTINGS = {
    # 只保存设置；执行器尚未接入，缺省禁用且不猜赛事/难度/目标。
    **daily_settings_defaults(),
    **story_settings_defaults(),
    **shop_settings_defaults(),
    **tour_settings_defaults(),
    "arena_mode": "count",          # count=固定场次 | drain=打空 RP 并预约下一点 | daily=每天 N 场（05:00 复位）
    "arena_count": 1,               # 1..5，仅 count 模式生效
    "arena_resume_rp": 1,           # drain 模式：RP 恢复到几点才开始打（1..5）
    "arena_opponent": 1,            # 选第几个对手打（1..3，从上往下数）

    "arena_resume_at": "",          # "" 或 "HH:MM"；drain 模式下预约到当天该时刻（兜底）
    "train_script": "ura",          # 目前仅 URA 可用
    "train_mode": "daily",          # daily=每日育成 | once=单次育成
    "train_count": 3,               # 一轮育成几次（1..20）
    "settle_delay": 55,             # 分钟：育成开始后多久结算。实测两次都是 50 分钟时还"训练中"、
                                # 55 分钟时才结束（2026-11-01 17:09 / 18:14 两局），所以默认 55
    "refresh_hour": 5,              # 游戏数据每天 05:00 刷新；育成额度按此边界复位
    "idle_power": "keep",           # 空闲时释放资源：keep=留在原地 | quit_game=退出游戏 | quit_vm=退出模拟器
    "pre_goto_main": True,          # 每次执行前是否先「回到主页面」
    "tp_recover_minutes": 10,       # 每 1 点 TP 的固定恢复间隔（分钟），实测 10 分钟/点
    "rp_recover_minutes": 120,      # 每 1 点 RP 的固定恢复间隔（分钟），实测 2 小时/点

    # ---- 资源不足时怎么办（2026-11-01 用户新增需求）----
    # wait = 等自然恢复（内置计算，最省最安全，默认）
    # item = 用恢复道具补（用户要求：用道具必须先问，所以默认还要过确认闸）
    # gem  = 用宝石补（红线例外，必须 refill_allow_gem=True 才可能生效）
    "refill_mode": "wait",
    "refill_points": 1,             # 一次补多少点（1..20）
    "refill_allow_gem": False,      # 宝石补充的总开关，默认关；关着的时候 gem 模式自动降级为 wait
    # 「要不要补」由助手在测试耗尽资源时向用户请示；脚本自己不做询问，见 _request_refill
    "notify": {
        "enabled": False,
        "webhook_url": "",
        "email": {
            "enabled": False,
            "smtp_host": "",
            "smtp_port": 465,
            "ssl": True,
            "user": "",
            "password": "",
            "to": "",
        },
        "on_success": False,        # 完成一轮育成后推送
        "on_failure": True,         # 任务最终失败推送
        "on_daily": False,          # 每天资源汇总推送
        "daily_time": "23:00",
    },
}

TRAIN_SCRIPTS = [
    {"value": "ura", "label": "当前游戏内剧本（兼容旧设置）", "disabled": False},
    {"value": "other", "label": "其他剧本（待实测）", "disabled": True},
]

TRAIN_MODES = [
    {"value": "daily", "label": "每日育成"},
    {"value": "unlimited", "label": "无限育成（TP 不足等恢复）"},
    {"value": "once", "label": "单次育成"},
]

# 一次完整育成 = 开始（培育_一键，消耗 15 TP）→ 等 settle_delay 分钟 → 结算（培育_结算）
TRAIN_START_ENTRIES = ["培育_一键"]
TRAIN_SETTLE_ENTRIES = ["培育_结算"]
TRAIN_TP_COST = 15

# 任务顺序 / 默认定义。迁移时按这里的 id 保留，未知任务（如旧的 selftest）丢弃。
DEFAULT_TASK_DEFS = [
    {
        "id": "train",
        "label": "育成",
        "entries": TRAIN_START_ENTRIES,
        "help": "一次完整育成 = 开始 → 等 50 分钟 → 结算。按育成设置跑满次数："
                "每日育成到次数后等次日 05:00 再继续，单次育成跑完自动停用。每次费用以游戏正常TP确认框为准（关闭活动加倍）",
        "calls": [],
        "timeout": 1800,
        "max_retries": 1,
        "require_match": True,
        "delay_after_success_minutes": 0,
        # 状态机字段
        "phase": "start",           # start=待开始 | settle=等待结算
        "settle_due": None,         # 结算时间点
        "done_today": 0,            # 本轮已完成次数
        "quota_day": None,          # 本轮所属的「游戏日」（05:00 分界）
    },
    {
        "id": "arena",
        "label": "队伍竞技场",
        "entries": ["竞技场_单场"],
        "help": "按竞技场设置执行：固定场次连打，或打空 RP 后按恢复时间自动预约下一场。每场消耗 1 RP",
        "calls": [],
        "timeout": 600,
        "max_retries": 1,
        "require_match": True,
        "delay_after_success_minutes": 0,
    },
    {
        "id": "daily_reward",
        "label": "领取奖励",
        "entries": ["日常_领取礼物", "日常_领取任务奖励"],
        "help": "一次领完礼物盒 + 任務页（每日/主要/稱號/限定），每 24 小时自动再跑一次",
        "calls": [],
        "timeout": 420,
        "max_retries": 1,
        "require_match": False,
        "delay_after_success_minutes": 1440,
    },
    {
        "id": "goto_main",
        "label": "回到主页面",
        "entries": ["回到主页面"],
        "help": "从任意界面导航回主页面，用于清理界面状态。不消耗游戏资源",
        "calls": [],
        "timeout": 180,
        "max_retries": 1,
        "require_match": True,
        "delay_after_success_minutes": 0,
    },
]

DEFAULT_TASK_DEFS.extend(feature_task_definitions())
KNOWN_TASK_IDS = [t["id"] for t in DEFAULT_TASK_DEFS]
DAILY_REPORT_ID = "daily_report"
DAILY_REPORT_LABEL = "每日资源汇总"
DAILY_REPORT_HELP = "每日资源汇总推送"

# ---------------------------------------------------------------- 设置归一化
def _merge_dict(base: dict, patch) -> dict:
    """合并已知旧设置；每日竞赛/传奇必须严格校验，不能把损坏值猜成默认。"""
    out = json.loads(json.dumps(base))
    daily_keys = ("daily_race", "daily_legend")
    daily_base = {key: base[key] for key in daily_keys if key in base}
    daily_patch = {key: patch[key] for key in daily_keys if key in patch} if isinstance(patch, dict) else {}
    out.update(merge_daily_settings(daily_base, daily_patch))
    out.update(merge_tour_settings(
        {"nationwide_tour": base["nationwide_tour"]} if "nationwide_tour" in base else {},
        {"nationwide_tour": patch["nationwide_tour"]} if isinstance(patch, dict) and "nationwide_tour" in patch else {}))
    out.update(merge_shop_settings(
        {"monthly_shop": base["monthly_shop"]} if "monthly_shop" in base else {},
        {"monthly_shop": patch["monthly_shop"]} if isinstance(patch, dict) and "monthly_shop" in patch else {}))
    out.update(merge_story_settings(
        {"story": base["story"]} if "story" in base else {},
        {"story": patch["story"]} if isinstance(patch, dict) and "story" in patch else {}))
    if not isinstance(patch, dict):
        return out
    if str(patch.get("arena_mode")) in ("count", "drain", "daily"):
        out["arena_mode"] = str(patch["arena_mode"])
    if "arena_count" in patch:
        n = _num(patch.get("arena_count"))
        if n is not None:
            out["arena_count"] = max(1, min(5, int(n)))
    if "arena_opponent" in patch:
        n = _num(patch.get("arena_opponent"))
        if n is not None:
            out["arena_opponent"] = max(1, min(3, int(round(n))))
    if "arena_resume_rp" in patch:
        n = _num(patch.get("arena_resume_rp"))
        if n is not None:
            out["arena_resume_rp"] = max(1, min(5, int(n)))
    if "arena_resume_at" in patch:
        out["arena_resume_at"] = _norm_hhmm(patch.get("arena_resume_at")) or ""
    if "train_script" in patch:
        v = str(patch.get("train_script") or "").strip()
        if v in [s["value"] for s in TRAIN_SCRIPTS]:
            out["train_script"] = v
    if "train_mode" in patch:
        v = str(patch.get("train_mode") or "").strip()
        if v in ("daily", "once", "unlimited"):
            out["train_mode"] = v
    if "train_count" in patch:
        n = _num(patch.get("train_count"))
        if n is not None:
            out["train_count"] = max(1, min(20, int(n)))
    if "settle_delay" in patch:
        n = _num(patch.get("settle_delay"))
        if n is not None:
            out["settle_delay"] = max(1, min(240, int(round(n))))
    if "refresh_hour" in patch:
        n = _num(patch.get("refresh_hour"))
        if n is not None:
            out["refresh_hour"] = max(0, min(23, int(n)))
    if "idle_power" in patch:
        v = str(patch.get("idle_power") or "").strip()
        if v in ("keep", "quit_game", "quit_vm"):
            out["idle_power"] = v
    if "pre_goto_main" in patch:
        out["pre_goto_main"] = bool(patch.get("pre_goto_main"))
    for k in ("tp_recover_minutes", "rp_recover_minutes"):
        if k in patch:
            n = _num(patch.get(k))
            if n is not None and n > 0:
                out[k] = max(1, min(600, int(round(n))))

    # 资源补充策略
    if "refill_mode" in patch:
        v = str(patch.get("refill_mode") or "").strip().lower()
        if v in ("wait", "item", "gem"):
            out["refill_mode"] = v
    if "refill_points" in patch:
        n = _num(patch.get("refill_points"))
        if n is not None:
            out["refill_points"] = max(1, min(20, int(round(n))))
    for k in ("refill_allow_gem",):
        if k in patch:
            out[k] = bool(patch.get(k))
    # 安全联动：宝石总开关关掉时，不允许停留在 gem 模式（防止"开关关了但模式还留着"）
    if not out.get("refill_allow_gem") and out.get("refill_mode") == "gem":
        out["refill_mode"] = "wait"

    n_patch = patch.get("notify")
    if isinstance(n_patch, dict):
        nt = out["notify"]
        for k in ("enabled", "on_success", "on_failure", "on_daily"):
            if k in n_patch:
                nt[k] = bool(n_patch[k])
        if "webhook_url" in n_patch:
            nt["webhook_url"] = str(n_patch.get("webhook_url") or "").strip()
        if "daily_time" in n_patch:
            v = _norm_hhmm(n_patch.get("daily_time"))
            if v:
                nt["daily_time"] = v
        em_patch = n_patch.get("email")
        if isinstance(em_patch, dict):
            em = nt["email"]
            if "enabled" in em_patch:
                em["enabled"] = bool(em_patch["enabled"])
            for k in ("smtp_host", "user", "password", "to"):
                if k in em_patch:
                    em[k] = str(em_patch.get(k) or "").strip()
            if "smtp_port" in em_patch:
                n = _num(em_patch.get("smtp_port"))
                if n is not None:
                    em["smtp_port"] = max(1, min(65535, int(n)))
            if "ssl" in em_patch:
                em["ssl"] = bool(em_patch["ssl"])
    return out


def _normalize_task(raw, meta: dict) -> dict:
    """以默认定义打底，保留旧配置里合法的字段与运行状态。"""
    t = json.loads(json.dumps(meta))
    t.setdefault("enabled", True)
    t.setdefault("next_run", None)
    t.setdefault("last_result", None)
    t.setdefault("consecutive_failures", 0)
    t.setdefault("arena_remaining", 0)
    # user_armed：用户是否「授权」这个任务按计划自动消耗资源（TP/RP）。
    # 只有它为 True 时，育成/竞技场才会被调度器自动执行。
    #
    # 这里必须**持久化**（默认 False）。以前每次加载都强制置回 False，结果是：
    # 用户勾了「育成」、也跑过一次，但服务一重启授权就丢了 —— 第二天 05:00
    # 到点被判成「本次会话未确认」直接跳过，还把排期清掉，
    # 「每日育成」于是永远不会自动跑。勾选框本身就是用户的授权，不该每次重来。
    t["user_armed"] = False
    if not isinstance(raw, dict):
        return t
    # 标题始终以默认定义为准：旧版本把「1 场（1 RP）」这类会过期的信息写进了标题，
    # 现在标题只留名称，具体说明统一放 help，由界面显示在名称下方。
    if isinstance(raw.get("enabled"), bool):
        t["enabled"] = raw["enabled"]
    if isinstance(raw.get("user_armed"), bool):
        t["user_armed"] = raw["user_armed"]      # 授权状态要跨重启保留
    # 旧配置迁移，只补一次：本标记出现之前就勾着的消耗类任务，勾选本身就是
    # 当年的授权。条件收窄到「键缺失 + 显式 enabled=true + 消耗类」，所以
    # 全新种子的 enabled=false、以及用户显式撤销过的 False 都不会被改写。
    if "user_armed" not in raw and raw.get("enabled") is True and t["id"] in ("train", "arena"):
        t["user_armed"] = True
    if isinstance(raw.get("entries"), list):
        t["entries"] = [str(x) for x in raw["entries"] if isinstance(x, str) and x.strip()]
    if isinstance(raw.get("require_match"), bool):
        t["require_match"] = raw["require_match"]
    for k, lo, hi in (("timeout", 5, 7200), ("max_retries", 0, 10),
                      ("delay_after_success_minutes", 0, 100000)):
        if k in raw:
            n = _num(raw.get(k))
            if n is not None:
                t[k] = max(lo, min(hi, int(n)))
    if isinstance(raw.get("calls"), list):
        calls = []
        for c in raw["calls"]:
            if not isinstance(c, dict) or not c.get("task_id"):
                continue
            cid = str(c["task_id"])
            item = {"task_id": cid,
                    "delay_minutes": max(0.0, _num(c.get("delay_minutes")) or 0.0)}
            if isinstance(c.get("use_setting"), str):
                item["use_setting"] = c["use_setting"]
            calls.append(item)
        t["calls"] = calls
    # 育成 → 结算 的延迟由 settings.settle_delay 驱动（新版不再用 calls）
    if t["id"] == "train":
        t["calls"] = []
        if str(raw.get("phase")) in ("start", "settle"):
            t["phase"] = str(raw["phase"])
        t["settle_only"] = raw.get("settle_only") is True
        t["settle_due"] = _fmt(_parse(raw.get("settle_due")))
        t["started_at"] = _fmt(_parse(raw.get("started_at")))
        t["tp_start_confirmed"] = raw.get("tp_start_confirmed") is True
        if "train_settle_binding" in raw:
            t["train_settle_binding"] = raw["train_settle_binding"]
        t["tp_cost"] = raw.get("tp_cost") if raw.get("tp_cost") in (15, 30) else TRAIN_TP_COST
        dn = _num(raw.get("done_today"))
        if dn is not None:
            t["done_today"] = max(0, min(100, int(dn)))
        qd = raw.get("quota_day")
        t["quota_day"] = str(qd) if isinstance(qd, str) and len(qd) == 10 else None
    t["inflight"] = raw.get("inflight") is True
    nxt = _parse(raw.get("next_run"))
    t["next_run"] = _fmt(nxt)
    if isinstance(raw.get("last_result"), dict):
        t["last_result"] = raw["last_result"]
    cf = _num(raw.get("consecutive_failures"))
    if cf is not None:
        t["consecutive_failures"] = max(0, int(cf))
    ar = _num(raw.get("arena_remaining"))
    if ar is not None:
        t["arena_remaining"] = max(0, int(ar))
    if t["id"] == "story" and "story_followup" in raw:
        try:
            binding = raw["story_followup"]
            if type(binding) is not dict:
                raise ValueError("剧情衔接绑定非法")
            StoryRequest(**binding).validate()
            t["story_followup"] = dict(binding)
        except Exception:
            t["story_followup"] = {"invalid": True}
            t["inflight"] = True
            t["next_run"] = None
            t["last_result"] = {"ok": False, "status": "needs_review"}
    if t["id"] == "story" and "story_character_binding" in raw:
        try:
            binding = raw["story_character_binding"]
            CharacterStoryRequest(**binding).validate()
            t["story_character_binding"] = dict(binding)
        except Exception:
            t["story_character_binding"] = {"invalid": True}
            t["inflight"] = True
            t["next_run"] = None
            t["last_result"] = {"ok": False, "status": "needs_review"}
    if t["id"] == "daily_legend" and "legend_name_binding" in raw:
        # Preserve the original values, including a malformed binding, for review.
        t["legend_name_binding"] = raw["legend_name_binding"]
    if t["id"] == "daily_legend" and "legend_name_credential" in raw:
        # The credential is the server-side registration evidence; keep it as-is.
        t["legend_name_credential"] = raw["legend_name_credential"]
    if t["id"] == "nationwide_tour" and "tour_binding" in raw:
        try:
            binding = raw["tour_binding"]
            TourRequest(**binding).validate()
            t["tour_binding"] = dict(binding)
        except Exception:
            t["tour_binding"] = {"invalid": True}
            t["inflight"] = True
            t["next_run"] = None
            t["last_result"] = {"ok": False, "status": "needs_review"}
    if is_unverified_feature(t['id']):
        t['entries'] = []
        t['calls'] = []
        t['max_retries'] = 0
        t['delay_after_success_minutes'] = 0
    return t


def _normalize_config(raw) -> tuple[dict, bool]:
    """旧配置迁移 + 归一化。返回 (config, 是否发生了迁移)。"""
    migrated = False
    if not isinstance(raw, dict):
        raw = {}
        migrated = True
    if "settings" not in raw:
        migrated = True
    settings = _merge_dict(DEFAULT_SETTINGS, raw.get("settings"))
    # 旧版把结算延迟放在 train.calls[0].delay_minutes 里
    if "settings" not in raw:
        for rt in (raw.get("tasks") or []):
            if not isinstance(rt, dict) or rt.get("id") != "train":
                continue
            for c in (rt.get("calls") or []):
                if isinstance(c, dict) and c.get("task_id") == "settle":
                    n = _num(c.get("delay_minutes"))
                    if n is not None:
                        settings["settle_delay"] = max(1, min(240, int(round(n))))
                    break
    raw_tasks: dict[str, dict] = {}
    if isinstance(raw.get("tasks"), list):
        for rt in raw["tasks"]:
            if isinstance(rt, dict) and rt.get("id"):
                raw_tasks.setdefault(str(rt["id"]), rt)

    # 旧版任务合并迁移：
    #   领取礼物 + 领取任务奖励 → 领取奖励
    #   育成 + 育成结算         → 育成（两阶段状态机）
    if "daily_reward" not in raw_tasks and ("daily_gift" in raw_tasks or "daily_mission" in raw_tasks):
        migrated = True
        gift = raw_tasks.get("daily_gift") or {}
        mission = raw_tasks.get("daily_mission") or {}
        nxt = min([x for x in (_parse(gift.get("next_run")), _parse(mission.get("next_run"))) if x],
                  default=None)
        raw_tasks["daily_reward"] = {
            "enabled": bool(gift.get("enabled", True) or mission.get("enabled", True)),
            "next_run": _fmt(nxt),
        }
    if "settle" in raw_tasks:
        migrated = True
        settle = raw_tasks["settle"]
        train_raw = raw_tasks.setdefault("train", {})
        # 之前排了结算但没跑完 → 把育成恢复成「等结算」状态
        due = _parse(settle.get("next_run"))
        if due:
            train_raw["phase"] = "settle"
            train_raw["settle_due"] = _fmt(due)
            train_raw["next_run"] = _fmt(due)

    tasks = [_normalize_task(raw_tasks.get(meta["id"]), meta) for meta in DEFAULT_TASK_DEFS]
    for tid in raw_tasks:
        if tid not in KNOWN_TASK_IDS and tid != DAILY_REPORT_ID:
            migrated = True      # 旧任务（如 selftest / settle / daily_gift）被丢弃
    if "plan" in raw:
        migrated = True
    cfg = {"settings": settings, "tasks": tasks,
           "scheduler_enabled": raw.get("scheduler_enabled") is True,
           "train_tp_cost": raw.get("train_tp_cost") if raw.get("train_tp_cost") in (15, 30) else TRAIN_TP_COST,
           "daily_report_next": _fmt(_parse(raw.get("daily_report_next"))),
           "maintenance_until": _fmt(_parse(raw.get("maintenance_until"))),
           "crossday_restart_day": str(raw.get("crossday_restart_day") or ""),
           "crossday_restart_retry_at": _fmt(_parse(raw.get("crossday_restart_retry_at")))}
    return cfg, migrated
