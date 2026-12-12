"""新功能能力目录；只有已完成验证的适配器才能进入设备队列。

`FEATURES` 登记全部新功能及其缺口；`VERIFIED` 只登记已完成实机验收、可以放行的 id。
配置启用仅表示用户意愿，不构成设备动作许可；完成实机验收后把 id 挪进 `VERIFIED`。
"""
from copy import deepcopy

FEATURES = {
    "daily_race": ("每日竞赛", "daily_race", "已接导航/提交/赛后脚本及调度路由；完整自动实机验收待完成"),
    "daily_legend": ("每日传奇竞赛", "daily_legend", "已接离线阶段编排及调度路由；真实目录/目标/赛果适配和实机验收待完成"),
    "monthly_shop": ("月度商店", "monthly_shop", "逐店兑换白名单、币种和价格待确认"),
    "nationwide_tour": ("全国巡演", "nationwide_tour", "场地、人数、并发、轮换及实际时长待确认"),
    "story": ("剧情", "story", "免费解锁、跳过、领奖及完成标记待验证"),
}

# 已完成实机验收的功能；未列入者仍按"适配未验证"拦截设备动作。
# 完成实机验收后把 id 挪进来，并同步更新 reason。
VERIFIED = {"daily_race"}


def feature_status(settings, *, state_root=None, story_task=None):
    if state_root is not None:
        try:
            from .feature_state import read_feature_state
        except ImportError:
            from feature_state import read_feature_state
    rows = []
    for tid, (label, key, reason) in FEATURES.items():
        config = settings.get(key, {})
        configured_enabled = isinstance(config, dict) and config.get("enabled") is True
        verified = tid in VERIFIED
        rows.append({"id": tid, "label": label, "configured_enabled": configured_enabled,
                     "runnable": configured_enabled if verified else False,
                     "state": "ready" if verified else "adapter_pending", "reason": reason})
        if state_root is not None:
            if tid == 'story':
                rows[-1]['runtime'] = read_feature_state(state_root, tid, story_task=story_task)
            else:
                rows[-1]['runtime'] = read_feature_state(state_root, tid)
    return deepcopy(rows)


def feature_task_definitions():
    """只登记结构，不提供引擎entries；不能由旧配置注入设备管线。"""
    return [{"id": tid, "label": label,
             "help": reason + ('；已验证，配置启用后按调度执行' if tid in VERIFIED
                               else '；适配未验证，暂不执行'),
             "entries": [], "calls": [], "enabled": False, "timeout": 600,
             "max_retries": 0, "require_match": True, "delay_after_success_minutes": 0,
             "runner_kind": "feature"}
            for tid, (label, _, reason) in FEATURES.items()]


def is_unverified_feature(tid):
    return tid in FEATURES and tid not in VERIFIED
