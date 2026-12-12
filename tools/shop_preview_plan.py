"""调度侧只读识别 / 作业绑定 / 占位作业号发布（state/shop.sqlite3 口径）。

与上一轮候选的差别：账本根不再自造 `state/<root>/shop-ledger.sqlite3`，
而是复用现有持久请求与付款入口使用的 **`state/shop.sqlite3`**（`shop_route.select_state_request`
同一口径）。识别、绑定、计划的字段全部由账本自己算出来，不产生新身份。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

# 意图根判据：`ledger_anchor` 与本模块同目录随包提供（候选内实体文件），
# 不再从任何旧隔离目录借路径。

STATUS_NEEDS = "needs_preview"
STATUS_PLANNED = "already_planned"
STATUS_NONE = "no_pending"
STATUS_REPLAN = "replan_refused"
TASK_ID = "monthly_shop"
STATE_LEDGER = "shop.sqlite3"
# 账本根名不是路径：只允许这一个固定标签，由 Worker 侧映射到 state/shop.sqlite3。
LEDGER_LABEL = "shop"


class PreviewPlanError(RuntimeError):
    pass


def _ledger(state_dir):
    from shop_ledger import ShopLedger

    state_dir = Path(state_dir)
    if state_dir.name != "state":
        raise PreviewPlanError("状态目录口径不符")
    path = state_dir / STATE_LEDGER
    if not path.is_file():
        return None, path
    return ShopLedger(path), path


def inspect(state_dir):
    """只读：唯一账本、唯一持久准备请求、是否已有计划。不建根、不写账本。"""
    from shop_preview_worker import prepare_signature

    ledger, path = _ledger(state_dir)
    if ledger is None:
        return {"status": STATUS_NONE, "root_name": None, "ledger_path": str(path)}
    request = ledger.load_prepare_request()
    rows = ledger.snapshot()
    if request is None:
        if any(o.state != "completed" for o in rows):
            raise PreviewPlanError("账本有未决操作但没有原准备请求")
        return {"status": STATUS_NONE, "root_name": LEDGER_LABEL}
    existing = next((o for o in rows if o.operation_id == request.operation_id), None)
    if existing is not None:
        return {"status": STATUS_PLANNED, "root_name": LEDGER_LABEL,
                "operation_id": request.operation_id,
                "plan_sha256": hashlib.sha256(existing.payload.encode("utf8")).hexdigest()}
    if any(o.state != "completed" for o in rows):
        raise PreviewPlanError("账本已有其他未决操作")
    # 原未决意图（有 preview-intent 但没有计划）→ 只允许观察后继，禁止再次派发。
    # 同一意图根：导入失败即硬失败，任何情况下都不跳过判据。
    import ledger_anchor as anchors
    root = anchors.VerifiedLedgerRoot(ledger, request)
    if Path(root.preview_intent_path).exists():
        return {"status": STATUS_REPLAN, "root_name": LEDGER_LABEL,
                "operation_id": request.operation_id,
                "intent_root": str(root.path),
                "intent_path": str(root.preview_intent_path)}
    return {"status": STATUS_NEEDS, "root_name": LEDGER_LABEL,
            "operation_id": request.operation_id,
            "ledger_id": request.ledger_id,
            "request_sha256": prepare_signature(request),
            "month": request.month, "shop": request.shop,
            "product": request.product, "quantity": request.quantity,
            "history_sha256": request.history_sha256}


def binding(seen, *, state_dir, game_day):
    """把只读识别结果固定成受信预览的作业绑定。

    游戏日由调度侧自己的 `_game_day(_now())` 口径给出（hour=5，与排期同源），
    不接受调用方自报；根名只允许固定账本标签，避免任意路径被接收。
    """
    if type(seen) is not dict or seen.get("status") != STATUS_NEEDS:
        raise PreviewPlanError("只有 needs_preview 才生成作业绑定")
    if Path(state_dir).name != "state":
        raise PreviewPlanError("状态目录口径不符")
    if type(game_day) is not str or len(game_day) != 10:
        raise PreviewPlanError("缺调度侧现有游戏日")
    if seen.get("root_name") != LEDGER_LABEL:
        raise PreviewPlanError("账本根名不是受信账本标签")
    return {"ledger_id": seen["ledger_id"], "request_sha256": seen["request_sha256"],
            "root_name": LEDGER_LABEL, "operation_id": seen["operation_id"],
            "expected_game_day": game_day, "status": "dispatched"}


def publish_placeholder(config_path, task, *, job_id):
    """入队前把**实际作业号**写进落盘配置；调用方必须已持有同一把调度锁。"""
    config_path = Path(config_path)
    raw = json.loads(config_path.read_text(encoding="utf8"))
    tasks = raw.get("tasks")
    if type(tasks) is not list:
        raise PreviewPlanError("调度配置结构不可核验")
    rows = [t for t in tasks if type(t) is dict and t.get("id") == TASK_ID]
    if len(rows) != 1:
        raise PreviewPlanError("调度配置缺该任务或重复")
    entry = rows[0]
    if entry.get("enabled") is not True or entry.get("inflight") is not True:
        raise PreviewPlanError("占位尚未落盘或任务已停用")
    if entry.get("job_id"):
        raise PreviewPlanError("该任务已有未收尾作业号")
    entry["job_id"] = job_id
    tmp = config_path.with_name(config_path.name + ".tmp-preview")
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf8")
    os.replace(tmp, config_path)
    return job_id
