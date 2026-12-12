"""持久准备请求的受信预览：作为父 Engine Worker 的作业体运行。

本模块不是入口脚本：它由 `Engine._worker_loop` 在原作业内直接调用，
因此**不新建 Engine、不再取得设备租约、不重开控制器**。
租约、加载监控与控制器全部来自该作业自己（`_worker_loop` 的 `DeviceLease().acquire()`）。

判据顺序（全部只读，任一不成立即停，零设备动作）：
  1. 原父 Worker 许可：同一租约对象、同一线程、未停止、无脚本在跑、无目录会话；
  2. 落盘 inflight：`scheduler.json` 里 `monthly_shop` 的 `inflight` 与 `job_id` 等于本次作业号；
  3. 实时门禁 + 同源调度许可：`gate("monthly_shop")` 为假、`scheduler_permit()` 为真；
  4. 稳定原请求：账本 `prepare_request` 规范化摘要等于作业绑定里的 `request_sha256`；
  5. 唯一计划：账本已有该操作号时只读回，不再采帧。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from pathlib import Path

STATUS_DISPATCHED = "dispatched"
BINDING_FIELDS = ("ledger_id", "request_sha256", "root_name", "operation_id",
                  "expected_game_day", "status")
TASK_ID = "monthly_shop"
# 账本根名不是路径：只认这一个固定标签，映射到 state/shop.sqlite3。
LEDGER_LABEL = "shop"


class PreviewRefused(RuntimeError):
    """受信预览在任何设备动作之前拒绝。"""


def preview_binding(value):
    """作业绑定必须是账本侧算出来的原请求身份，调用方不能自报。"""
    if (type(value) is not dict or set(value) != set(BINDING_FIELDS)
            or value.get("status") != STATUS_DISPATCHED
            or re.fullmatch(r"[a-f0-9]{32}", str(value.get("ledger_id"))) is None
            or re.fullmatch(r"[0-9a-f]{64}", str(value.get("request_sha256"))) is None
            or value.get("root_name") != LEDGER_LABEL
            or re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value.get("expected_game_day"))) is None
            or type(value.get("operation_id")) is not str or not value["operation_id"].strip()):
        raise PreviewRefused("缺少有效的原持久准备请求绑定")
    return dict(value)


def prepare_signature(request):
    """规范化原请求摘要：与账本落盘 payload 同一序列化口径。"""
    from dataclasses import asdict
    return hashlib.sha256(json.dumps(asdict(request), ensure_ascii=False,
                                     sort_keys=True).encode("utf8")).hexdigest()


def scheduler_task(config_path, task_id=TASK_ID):
    """只读落盘的 scheduler.json，取该任务的 inflight / job_id。"""
    raw = json.loads(Path(config_path).read_text(encoding="utf8"))
    tasks = raw.get("tasks")
    if type(tasks) is not list:
        raise PreviewRefused("调度配置结构不可核验")
    rows = [t for t in tasks if type(t) is dict and t.get("id") == task_id]
    if len(rows) != 1:
        raise PreviewRefused("调度配置缺该任务或重复")
    task = rows[0]
    return {"task": task_id, "inflight": task.get("inflight") is True,
            "job_id": task.get("job_id") or "", "enabled": task.get("enabled") is True}


def ledger_path_for(state_dir, root_name):
    """固定标签 → 现有单文件账本；拒绝任何非标签取值，任意路径不被接收。"""
    if root_name != LEDGER_LABEL:
        raise PreviewRefused("账本根名不是受信账本标签")
    return Path(state_dir) / "shop.sqlite3"


def run_preview_job(engine, job, *, lease, gate, state_dir, config_path, hooks=None):
    """同一 Worker 作业内的受信预览；任何拒绝都在采帧之前发生。"""
    binding = job["shop_preview"]
    owner = threading.get_ident()
    receipt = dict(job_id=job["id"], status="needs_review",
                   ledger_id=binding["ledger_id"],
                   request_sha256=binding["request_sha256"],
                   operation_id=binding["operation_id"],
                   payments=0, can_submit=False, frames=0, inputs=0,
                   lease_acquired=0, lease_reused=0)

    def owns():
        return (not gate("monthly_shop")
                and not engine.stop_flag.is_set()
                and engine._device_lease is lease
                and getattr(lease, "_file", None) is not None
                and threading.get_ident() == owner
                and not engine._script_running()
                and getattr(engine, "_catalog_session", None) is None
                and callable(job.get("scheduler_permit"))
                and job["scheduler_permit"]() is True)

    try:
        if not owns():
            raise PreviewRefused("受信预览缺少原父 Worker 许可")
        receipt["lease_reused"] = 1
        state = scheduler_task(config_path)
        if (state["inflight"] is not True or state["job_id"] != job["id"]
                or state["task"] != TASK_ID):
            raise PreviewRefused("落盘 inflight 与本次作业号或任务不符")
        if not owns():
            raise PreviewRefused("调度许可在 inflight 核对后已撤销")
        from shop_ledger import ShopLedger

        ledger = ShopLedger(ledger_path_for(state_dir, binding["root_name"]))
        request = ledger.load_prepare_request()
        if request is None:
            raise PreviewRefused("账本没有持久准备请求")
        if (request.ledger_id != binding["ledger_id"]
                or request.operation_id != binding["operation_id"]
                or prepare_signature(request) != binding["request_sha256"]):
            raise PreviewRefused("账本原请求与作业绑定不符")
        if request.month != binding["expected_game_day"][:7]:
            raise PreviewRefused("原请求游戏月与本次作业游戏日不符")
        rows = ledger.snapshot()
        existing = next((o for o in rows if o.operation_id == request.operation_id), None)
        if existing is not None:
            receipt.update(status="already_planned", prepare_calls=0, submit_calls=0,
                           plan_sha256=hashlib.sha256(existing.payload.encode("utf8")).hexdigest())
            return receipt
        if any(o.state != "completed" for o in rows):
            raise PreviewRefused("账本已有未决操作，禁止再写计划")
        # 与调度侧同一算法、同一根：原未决意图仍存在时，Worker 自己在采帧前拒绝。
        import ledger_anchor as anchors
        root = anchors.VerifiedLedgerRoot(ledger, request)
        if Path(root.preview_intent_path).exists():
            receipt["intent_root"] = str(root.path)
            raise PreviewRefused("原未决意图仍存在，禁止采帧")
        receipt["intent_check"] = "clear"
        hooks = hooks or {}
        # 复用既有 `shop_prepare.prepare_shop_request`：预览体只调用它一次，落盘由该函数
        # 自己的 CAS 链（`ShopDriver.prepare_once` → `ShopLedger.prepare`）完成。
        # 本函数不提交、不付款；它拿回的 `ShopRequest` 只是**显式**付款入口的交接对象，
        # 自动预览与显式请求在此分开（回执只带摘要，不带任何可提交动作）。
        from shop_route import ShopRequest, verify_shop_request

        factory = hooks.get("prepare_factory")
        if not callable(factory):
            # 未接入正式驱动的部署：拒绝而非降级（故意的停点）。
            raise PreviewRefused("正式预览驱动体尚未接入父 Worker 许可")
        session = factory(binding, owns, request)
        try:
            routed = session.run()
            for name in ("frames", "inputs", "prepare_calls", "submit_calls"):
                if type(getattr(session, name, None)) is not int:
                    raise PreviewRefused("预览体未给出可核的调用计数")
            receipt.update(frames=session.frames, inputs=session.inputs,
                           prepare_calls=session.prepare_calls,
                           submit_calls=session.submit_calls)
        finally:
            session.close()
        if not owns():
            raise PreviewRefused("准备落盘后原父许可已撤销")
        rows_after = ledger.snapshot()
        if len(rows_after) != len(rows) + 1:
            raise PreviewRefused("账本写入不是唯一计划")
        written = rows_after[-1]
        if written.state != "prepared" or written.operation_id != request.operation_id:
            raise PreviewRefused("账本写入不是原请求的唯一已准备计划")
        plan_sha = hashlib.sha256(written.payload.encode("utf8")).hexdigest()
        if (type(routed) is not ShopRequest or routed.operation_id != request.operation_id
                or routed.ledger_id != request.ledger_id or routed.plan_sha256 != plan_sha):
            raise PreviewRefused("显式 ShopRequest 与落盘计划不符")
        verify_shop_request(ledger, routed)
        if session.prepare_calls != 1 or session.submit_calls != 0:
            raise PreviewRefused("预览体不是一次准备且零提交")
        receipt.update(status="prepared", quantity=request.quantity, shop=request.shop,
                       product=request.product, month=request.month,
                       plan_sha256=plan_sha, shop_request_sha256=routed.plan_sha256)
        return receipt
    except PreviewRefused as exc:
        receipt.update(status="needs_review", reason=str(exc))
        return receipt
    except Exception as exc:  # 账本/替身故障不得变成「已准备」
        receipt.update(status="needs_review", reason=f"{type(exc).__name__}: {exc}")
        return receipt
