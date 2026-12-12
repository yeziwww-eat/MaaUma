"""One explicitly authorized friend-PT exchange, using the original isolated request."""
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bounded_catalog_session import ROOT, sha
from bounded_shop_preview_session import ShopPreviewSession, block_for, center
from connection_recovery import intent_path
from daily_home_start import verify_home_start
from device_lease import DeviceLease
from monthly_shop_ocr import _text, _valid_box
from shop_driver import ShopDriver
from shop_ledger import ShopLedger
from shop_product_selection import read_product_selection
from shop_quantity_preview import FRIEND_KEY, TRAINER_DRINK, read_quantity_preview
from story_dialogs import identify_dialog
from task_click_chain import _write_journal

BASE = ROOT / "_debug" / "shop-live-20261208-0030"
REQUEST = BASE / "isolated-purchase-requests" / "result.json"
BOOK = REQUEST.parent / "friend" / "shop.sqlite3"
RUN = BASE / "friend-purchase"
PAY = "pay-friend-once"
CURRENCY = "friend_token"
TITLE = "鑑賞室鑰匙"
BUTTON = (475, 885, 90, 65)
QUOTE_FIELDS = ("shop", "product", "title", "currency", "quantity", "unit_price",
                "total_price", "balance_before", "balance_after", "held_before", "held_after",
                "limit_kind", "limit_value", "quantity_per_unit", "remaining_after")


@dataclass(frozen=True)
class Confirmation:
    observed_at: datetime
    valid_until: datetime
    payload: dict
    point: list


class FriendPurchaseSession(ShopPreviewSession):
    def __init__(self, engine, directory, guard, request):
        if Path(request).resolve() != REQUEST or Path(directory).resolve() != RUN:
            raise ValueError("好友试购仅接受原隔离请求和固定证据目录")
        super().__init__(engine, directory, guard, BASE / "request.json")
        self.purchase_request_digest = sha(REQUEST)
        original = json.loads(REQUEST.read_bytes())
        if (original["payment_dispatches"] != 0 or original["request_sha256"] != self.request_sha
                or original["previews_sha256"] != sha(BASE / "verified-previews.json")):
            raise ValueError("原请求和零付款历史不符")
        friend = original["shops"]["friend"]
        self.driver = ShopDriver(ShopLedger(BOOK), read_settings=lambda: {})
        self.original = self.driver.ledger.load_prepare_request()
        if (self.original is None or vars(self.original) != friend["request"]
                or Path(friend["ledger"]).resolve() != BOOK or
                (self.original.operation_id, self.original.shop, self.original.product,
                 self.original.quantity) != ("20261208-two-shop-test-friend", *FRIEND_KEY, 1)):
            raise ValueError("好友试购身份不符原隔离账本")
        self.authorization_until = datetime.now(timezone.utc) + timedelta(minutes=4)
        self.selection = None
        self.payment = None
        self.actor = None

    def verify_target(self, frame, key, product):
        if key != PAY:
            if key.startswith("enter-") and key != "enter-friend":
                raise RuntimeError("本轮只进入好友店")
            target = "preview-friend" if key == "preview-holding" else key
            return super().verify_target(frame, target, product)
        if product != self.original.product or self.active_shop != "friend":
            raise RuntimeError("付款不符好友原商品")
        point, quote = self.read_quote(frame, self.selection, balance=319384)
        if quote != self.payment.payload["quote"]:
            raise RuntimeError("付款终检同帧核价发生变化")
        return point

    def read_quote(self, frame, selection, *, balance):
        preview = read_quantity_preview(frame, selection=selection, ocr_saved_frame=self.ocr_saved_frame)
        if ((preview.shop, preview.product) != FRIEND_KEY or preview.title != TITLE
                or preview.currency != CURRENCY or preview.quantity != 1
                or preview.unit_price != 500 or preview.total_price != 500
                or preview.balance_before != balance or preview.balance_after != balance - 500
                or preview.limit_kind != "per_exchange_max" or preview.limit_value != 9999
                or preview.remaining_after is not None):
            raise RuntimeError("好友店专用币、数量、单价、总价、余额或单次上限不符")
        box = block_for(self.ocr_saved_frame, frame, BUTTON, "兌換")
        return center(box), {key: getattr(preview, key) for key in QUOTE_FIELDS}

    def read_payment(self):
        self.guard()
        observed = datetime.now(timezone.utc)
        frame, self.payment_frame_at = self.frame("payment-confirmation")
        point, quote = self.read_quote(frame, self.selection, balance=319384)
        if (quote["held_before"], quote["held_after"]) != (0, 1):
            raise RuntimeError("当前好友商品持有数已变化")
        until = min(self.authorization_until, observed + timedelta(seconds=30))
        payload = dict(scope="isolated-friend-device-test", request_sha256=self.purchase_request_digest,
                       quote=quote, frame=str(frame), frame_sha256=sha(frame),
                       observed_at=observed.isoformat(), valid_until=until.isoformat())
        return Confirmation(observed, until, payload, point)

    def click_payment(self, proof):
        self.payment = proof
        if datetime.now(timezone.utc) >= proof.valid_until:
            raise RuntimeError("付款授权已过期")
        self.act(PAY, Path(proof.payload["frame"]), self.payment_frame_at, product=self.original.product)

    def require_payment(self, action):
        proof = self.payment
        now = datetime.now(timezone.utc)
        if (proof is None or not proof.observed_at <= now < proof.valid_until
                or action["args"] != proof.point or action["source_sha256"] != proof.payload["frame_sha256"]
                or sha(REQUEST) != self.purchase_request_digest or
                self.driver.isolated_payment(self.original) != (proof.payload, None)):
            raise RuntimeError("隔离付款授权、持久意图或原交易帧失效")

    def validate_action(self, action):
        if action["key"] == PAY:
            self.require_payment(action)
        super().validate_action(action)

    def final_dispatch_check(self, action, before_input):
        if action["key"] != PAY:
            return super().final_dispatch_check(action, before_input)
        self.require_payment(action)
        if (self.pending is None or self.pending[0] != action or before_input() is not True
                or self.foreground_state_for_home(self.home, address=self.address)["kind"] != "game"):
            raise RuntimeError("原生付款许可、前台或原动作未核实")
        self._verify_source(action)
        frame, observed = self.frame("dispatch-friend-payment")
        args = self.verify_target(frame, PAY, action["product"])
        if time.monotonic() - observed >= 30 or max(abs(a-b) for a,b in zip(args, action["args"])) > 2:
            raise RuntimeError("付款按钮在原生前的新帧发生变化")
        self._verify_source(action)
        self.require_payment(action)
        self.event("payment_confirmation_verified", frame=str(frame), sha256=sha(frame),
                   request_sha256=self.purchase_request_digest, operation_id=self.original.operation_id)
        if datetime.now(timezone.utc) >= self.payment.valid_until:
            raise RuntimeError("原生付款许可已过期")
        return True

    def read_friend_row(self, frame):
        self.verify_store_currency(frame, "friend")
        return read_product_selection(frame, shop="friend", product=self.original.product,
                                      ocr_saved_frame=self.ocr_saved_frame)


def read_events(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def enter_friend(nav):
    from preview import recover
    original = BASE / "trainer-preview"
    events = read_events(original / "events.jsonl")
    report = json.loads((BASE / "trainer-preview-result.json").read_bytes())
    seed = Path(report["after"]["frame"])
    if (events[-1]["event"] != "lease_released" or report["status"] != "preview_cancelled"
            or not any(e["event"] == "frame" and e["path"] == str(seed) and e["sha256"] == sha(seed)
                       for e in events)
            or not any(e["event"] == "native_input_receipt"
                       and e["action"]["key"] == "cancel-trainer" and e["succeeded"] for e in events)):
        raise RuntimeError("历史取消后的检查点未核实")
    pending = intent_path(nav.address)
    if pending.exists() and json.loads(pending.read_bytes()).get("phase") != "home":
        raise RuntimeError("标准连接意图待接续")
    frame, observed = nav.frame("initial")
    if identify_dialog(frame) == "connection_error":
        frame, observed = recover(nav, frame, observed)
    if verify_home_start(frame, nav.ocr_saved_frame):
        nav.act("home-shop", frame, observed)
        frame, observed = nav.frame("shop-categories")
    else:
        try:
            nav.category(frame)
        except ValueError:
            nav.verify_store_currency(frame, "trainer")
            trainer = read_product_selection(frame, shop=TRAINER_DRINK[0], product=TRAINER_DRINK[1],
                                             ocr_saved_frame=nav.ocr_saved_frame)
            fields = ("shop", "product", "title", "balance", "unit_price", "limit_kind", "limit_value")
            if any(getattr(trainer, name) != report["after"][name] for name in fields):
                raise RuntimeError("当前页不符已释放的训练员列表检查点")
            nav.active_shop = "trainer"
            nav.act("back-trainer", frame, observed)
            frame, observed = nav.frame("shop-categories")
    nav.act("enter-friend", frame, observed)
    for index in range(8):
        frame, observed = nav.frame(f"friend-list-{index}")
        try:
            selection = nav.read_friend_row(frame)
        except ValueError:
            if index == 7:
                raise
            nav.act(f"scroll-friend-{index}", frame, observed)
            continue
        if (selection.title, selection.unit_price, selection.balance,
                selection.limit_kind, selection.limit_value) != (TITLE, 500, 319384, "per_exchange_max", 9999):
            raise RuntimeError("好友商品身份、余额、单价或单次上限与原请求不符")
        nav.selection = selection
        nav.act("preview-friend", frame, observed, product=nav.original.product)
        return


def receipt_successor(nav, result):
    # First save the immediate output. Only a proved friend list supports
    # opening a follow-up holding check. Unknown success dialogs are preserved.
    for attempt in range(2):
        frame, observed = nav.frame(f"after-native-receipt-{attempt}")
        result["post_payment_frames"].append({"frame": str(frame), "sha256": sha(frame)})
        try:
            row = nav.read_friend_row(frame)
        except ValueError:
            result["post_payment_frames"][-1]["ocr"] = nav.ocr_saved_frame(frame, (0, 0, 720, 1280), scale=2)
            continue
        if row.balance != 318884:
            raise RuntimeError("同币种店铺回读未证实扣减 500")
        result["balance_after"] = row.balance
        nav.act("preview-holding", frame, observed, product=nav.original.product)
        holding, observed = nav.frame("independent-holding")
        _, quote = nav.read_quote(holding, row, balance=row.balance)
        result["holding_frame"] = str(holding)
        if quote["held_before"] != 1:
            raise RuntimeError("独立实帧未证实持有 1 把鑑賞室鑰匙")
        evidence = dict(balance=row.balance, balance_frame=str(frame), balance_sha256=sha(frame),
                        held=quote["held_before"], holding_frame=str(holding), holding_sha256=sha(holding))
        payload = nav.payment.payload
        nav.driver.isolated_payment(nav.original, receipt=evidence, expected_payload=payload)
        if nav.driver.isolated_payment(nav.original) != (payload, evidence):
            raise RuntimeError("独立收据落盘读回不符")
        result["receipt"] = evidence
        result["status"] = "completed"
        nav.act("cancel-friend", holding, observed)
        return
    raise RuntimeError("付款后的画面尚无已核后继，保留实图与未决意图")


def main():
    from observe import guard
    from webui import server

    guard()
    original = json.loads(REQUEST.read_bytes())["shops"]["friend"]
    ledger = ShopLedger(BOOK)
    driver = ShopDriver(ledger, read_settings=lambda: {})
    request = ledger.load_prepare_request()
    if request is None or vars(request) != original["request"] or driver.isolated_payment(request) is not None:
        raise RuntimeError("原请求不符或已有付款意图，禁止再次付款")
    RUN.mkdir()
    os.chdir(RUN)
    result = dict(status="starting", ledger=str(BOOK), operation_id=request.operation_id, post_payment_frames=[])

    def task(nav):
        if nav.driver.isolated_payment(nav.original) is not None:
            raise RuntimeError("已有原付款意图，禁止进入付款")
        enter_friend(nav)
        nav.driver.submit_isolated_once(nav.original, read_confirmation=nav.read_payment,
                                        click_once=nav.click_payment)
        result["status"] = "submitting"
        receipt_successor(nav, result)

    try:
        server.ENGINE.run_catalog_task(RUN, task, guard, friend_purchase_request=REQUEST)
    except Exception as exc:
        result["error"] = repr(exc)
        raise
    finally:
        log = RUN / "events.jsonl"
        events = read_events(log) if log.is_file() else []
        result["lease_released"] = bool(events and events[-1]["event"] == "lease_released")
        result["payments"] = [e for e in events if e["event"] in (
            "native_input_started", "native_input_receipt") and e["action"]["key"] == PAY]
        stored = driver.isolated_payment(request)
        result["status"] = ("completed" if stored[1] is not None else "submitting") if stored else "unpaid"
        if stored:
            result["payment_intent"] = stored[0]
        if result["lease_released"]:
            with DeviceLease():
                result["lease_reacquired_after_release"] = True
        _write_journal(RUN / "result.json", result)
        print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
