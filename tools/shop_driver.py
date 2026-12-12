"""月度商店单步驱动；仅注入证据，不导航、不初始化账本、不自动重付。"""
import json
from dataclasses import dataclass

try:
    from .monthly_shop import plan_exchange
    from .shop_ledger import ShopOperation
    from .shop_submit import ShopSubmitter, ShopSubmitError, ExchangeConfirmation
except ImportError:
    from monthly_shop import plan_exchange
    from shop_ledger import ShopOperation
    from shop_submit import ShopSubmitter, ShopSubmitError, ExchangeConfirmation


@dataclass(frozen=True)
class ShopAdapters:
    read_confirmation: object = None
    click_once: object = None
    read_receipt: object = None


@dataclass(frozen=True)
class ShopStep:
    state: str
    operation: ShopOperation | None
    reason: str = ""


class ShopDriver:
    def __init__(self,ledger,*,read_settings,clock=None):
        self.ledger=ledger
        self.submitter=ShopSubmitter(ledger,read_settings=read_settings,clock=clock)

    def snapshot(self):
        return self.ledger.snapshot()

    def prepare_once(self,expected,*,operation_id,read_offer,ledger_identity=None):
        """当前周期新帧核实后CAS保存一项计划；数量由调用方明确选择，不默认补买。"""
        if type(expected) is not tuple or not callable(read_offer):
            raise ShopSubmitError("缺少预期完整商店快照或只读商品证据")
        try:
            if self.snapshot()!=expected:
                raise ShopSubmitError("商店原快照已变化")
            if any(op.state!="completed" for op in expected):
                raise ShopSubmitError("已有未决兑换，先处理原局")
            # Reusing an old operation id must never turn preparation into a new payment.
            if any(op.operation_id==operation_id for op in expected):
                raise ShopSubmitError("原兑换标识已存在，不重新准备")
            started=self.submitter._now()
            proof=read_offer(expected)
            clover = None
            if type(proof) is ExchangeConfirmation:
                if (proof.period_current is not True or proof.serial_owner_confirmed is not True
                        or type(proof.quantity) is not int or type(proof.total_price) is not int):
                    raise ShopSubmitError("商品、数量、周期或设备归属未核实")
                self.submitter._fresh_confirmation(proof, started)
                if proof.current_month != proof.observation.month:
                    raise ShopSubmitError("现场实际周期不一致")
            else:
                if __package__:
                    from .shop_clover_plan import CloverPlanBinding
                else:
                    from shop_clover_plan import CloverPlanBinding

                if type(proof) is not CloverPlanBinding:
                    raise ShopSubmitError("商品、数量、周期或设备归属未核实")
                clover = proof

            def check_fresh():
                if clover is None:
                    self.submitter._fresh_confirmation(proof, started)
                else:
                    clover.check()

            def current_plan():
                settings=self.submitter.read_settings()
                if type(settings) is not dict or "monthly_shop" not in settings:
                    raise ShopSubmitError("当前商店设置缺失")
                return plan_exchange({"monthly_shop":settings["monthly_shop"]},
                                     proof.observation,proof.quantity)
            plan=current_plan()
            if self.snapshot()!=expected:
                raise ShopSubmitError("商品读取期间账本变化")
            check_fresh()
            if plan is None:
                return ShopStep("not_planned",None,"白名单、开关、余额或限额未满足；未创建付款")
            if proof.total_price!=plan["total_price"]:
                raise ShopSubmitError("现场总价与计划不符")
            if current_plan()!=plan:
                raise ShopSubmitError("落盘前白名单或设置变化")
            check_fresh()
            identity_args={} if ledger_identity is None else {"expected_identity":ledger_identity}
            if clover is None:
                write_check = self.submitter._confirmation_write_check(proof, started)
            else:
                def write_check():
                    if current_plan() != plan:
                        raise ShopSubmitError("鞋计划落盘期间白名单或份数变化")

                identity_args["clover_binding"] = clover
            op=self.ledger.prepare(operation_id,plan,expected=expected,write_check=write_check,**identity_args)
            if self.snapshot()!=expected+(op,):
                raise ShopSubmitError("准备落盘后完整快照读回不符")
            return ShopStep("prepared",op)
        except Exception as exc:
            raise ShopSubmitError("兑换准备未核实，先读原账本；不派发付款") from exc

    def advance_once(self,expected,*,adapters):
        """一个原操作推进一阶段；读取回调不得隐藏导航/付款输入，调用方持排他锁。"""
        if type(expected) is not ShopOperation or type(adapters) is not ShopAdapters:
            raise ShopSubmitError("缺少原兑换记录或明确适配器")
        try:
            rows=self.snapshot()
            if next((r for r in rows if r.operation_id==expected.operation_id),None)!=expected:
                raise ShopSubmitError("原兑换记录已变化")
            if expected.state=="completed":
                return ShopStep("completed",expected)
            if expected.state=="prepared":
                op=self.submitter.submit_once(expected,read_confirmation=adapters.read_confirmation,
                                               click_once=adapters.click_once)
            elif expected.state=="submitting":
                op=self.submitter.reconcile(expected,read_receipt=adapters.read_receipt)
            else:
                raise ShopSubmitError("未知兑换阶段")
            if next((r for r in self.snapshot() if r.operation_id==op.operation_id),None)!=op:
                raise ShopSubmitError("兑换单步读回不符")
            return ShopStep(op.state,op)
        except Exception as exc:
            raise ShopSubmitError("兑换单步未核实；保留原付款记录，禁止自动重付") from exc

    def submit_isolated_once(self, request, *, read_confirmation, click_once):
        """Bind one explicit, non-monthly device test to its durable original request."""
        if (request.shop, request.quantity) != ("friend", 1):
            raise ShopSubmitError("隔离入口仅授权好友店一份")
        if self.isolated_payment(request) is not None:
            raise ShopSubmitError("已有隔离付款意图，只能核对原交易")
        started = self.submitter._now()
        proof = read_confirmation()
        self.submitter._fresh(proof.observed_at, started, proof.valid_until)
        payload = proof.payload
        quote = payload["quote"]
        if ((quote["shop"], quote["product"], quote["quantity"]) !=
                (request.shop, request.product, request.quantity)):
            raise ShopSubmitError("隔离确认页不符原请求")
        with self.ledger._transaction() as (db, rows):
            if rows or self.ledger._stored_request(db, rows) != request:
                raise ShopSubmitError("原隔离账本、请求或月度历史已变化")
            db.execute("""CREATE TABLE friend_purchase_intent (
                operation_id TEXT PRIMARY KEY, payload TEXT NOT NULL, receipt TEXT)""")
            db.execute("INSERT INTO friend_purchase_intent VALUES (?, ?, NULL)",
                       (request.operation_id, json.dumps(payload, ensure_ascii=False, sort_keys=True)))
        if self.isolated_payment(request) != (payload, None):
            raise ShopSubmitError("隔离付款意图读回不符")
        self.submitter._fresh(proof.observed_at, started, proof.valid_until)
        click_once(proof)

    def isolated_payment(self, request, *, receipt=None, expected_payload=None):
        """Read or complete the original isolated intent without allowing another click."""
        with self.ledger._transaction() as (db, rows):
            if rows or self.ledger._stored_request(db, rows) != request:
                raise ShopSubmitError("原隔离账本、请求或月度历史已变化")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='friend_purchase_intent'").fetchone():
                if receipt is not None:
                    raise ShopSubmitError("缺少原隔离付款意图")
                return None
            records = db.execute("SELECT * FROM friend_purchase_intent").fetchall()
            if len(records) != 1 or records[0]["operation_id"] != request.operation_id:
                raise ShopSubmitError("隔离付款意图缺失或不符原请求")
            record = records[0]
            payload = json.loads(record["payload"])
            stored_receipt = json.loads(record["receipt"]) if record["receipt"] is not None else None
            if receipt is None:
                return payload, stored_receipt
            if stored_receipt is not None or payload != expected_payload:
                raise ShopSubmitError("隔离付款完成记录CAS冲突")
            quote = payload["quote"]
            if (receipt["balance"] != quote["balance_after"] or
                    receipt["held"] != quote["held_after"]):
                raise ShopSubmitError("原交易实际余额或持有数不符")
            db.execute("UPDATE friend_purchase_intent SET receipt=? WHERE operation_id=?",
                       (json.dumps(receipt, ensure_ascii=False, sort_keys=True), request.operation_id))
            return payload, receipt

