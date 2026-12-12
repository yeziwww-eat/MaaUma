"""六店正式入口：把 ShopLiveAdapter 的五个注入点接到真实来源。

为什么单独成文件：`tools/shop_run.py` 的三个正式入口都要调用方自备
`verify_period` / `verify_currency` / `verify_capture` / `verify_dispatch` /
`guard`，而正式树里没有一处提供它们，因此六店在正式代码里一律停在「缺回调」。
本模块把「来源」和「会话记录」两侧补齐：

- 来源：`shop_entry_callbacks.ShopEntrySources` 管周期／专用币／确认／收据。
- 记录：`ShopEntryJournal` 管本次会话的新帧摘要、采集时刻与派发记录，向
  `verify_capture` / `verify_dispatch` 提供真实条目，绝不补造时间或摘要。

三条既有约束不变：
- 生产门禁仍是 `feature_runtime.is_unverified_feature('monthly_shop')`；本模块
  不打开它，任何触达设备或账本的动作仍在门禁后拒绝。
- 只接受账本里已存在的原操作 ID 与计划摘要；不新建、不随机生成、不重试。
- 账本写入仍走 `ShopLedger` 的 CAS；本模块不写账本、不点按钮、不导航。

本版修正的原契约漏洞（只见于 `_delivery/shop-entry-contract-20261209`）：
`ShopRequest` 只有 `ledger_id` / `operation_id` / `plan_sha256` 三个字段，没有
`shop` / `product`。旧版入口从 `request.shop` / `request.product` 取值，因此正式
入口一构造就 `AttributeError`，而归档回放绕过了入口直接调 `reconcile_*`，把这条
漏洞挡住了。现在规范身份只从 `verify_shop_request(ledger, request).plan` 取；
会话记录按 `ledger_id + operation_id + plan_sha256` 三元组严格绑定，身份不符／
重复派发／缺派发回执一律保持未决。
"""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re

try:
    from .feature_runtime import is_unverified_feature
    from .shop_driver import ShopAdapters, ShopDriver
    from .shop_entry_callbacks import (ShopEntrySources, ShopEntryUnavailable,
                                       capabilities, period_rule)
    from .shop_live_adapters import ShopLiveAdapter
    from .shop_native_confirmation import NativeShopCapture
    from .shop_native_receipt import NativeShopDispatch
    from .shop_route import ShopRequest, verify_shop_request
    from .shop_run import (reconcile_clover_coins_request, reconcile_native_shop_request,
                           run_shop)
    from .shop_submit import ShopSubmitError
except ImportError:
    from feature_runtime import is_unverified_feature
    from shop_driver import ShopAdapters, ShopDriver
    from shop_entry_callbacks import (ShopEntrySources, ShopEntryUnavailable,
                                       capabilities, period_rule)
    from shop_live_adapters import ShopLiveAdapter
    from shop_native_confirmation import NativeShopCapture
    from shop_native_receipt import NativeShopDispatch
    from shop_route import ShopRequest, verify_shop_request
    from shop_run import (reconcile_clover_coins_request, reconcile_native_shop_request,
                          run_shop)
    from shop_submit import ShopSubmitError

NATIVE = ("friend", "trainer")
CLOVER_COINS = ("clover", "coins")
IDENTITY = ("ledger_id", "operation_id", "plan_sha256")


def _aware(value):
    if type(value) is not datetime or value.utcoffset() is None:
        raise ShopSubmitError("会话记录时间必须包含时区")
    return value


def _identity(request):
    """会话记录的身份三元组：账本身份 + 原操作 ID + 原计划摘要。

    `ShopRequest` 只有这三项，商店与商品不在请求里（旧版从这里取值即崩）。
    三项必须同时给出：只按计划摘要绑定会让「同一计划摘要、不同账本或操作」的
    记录互相顶替，那正是要排除的错身份。
    """
    if type(request) is not ShopRequest:
        raise ShopSubmitError("会话记录缺少原请求：账本身份、操作 ID 与计划摘要无法绑定")
    ledger_id, operation_id, plan_sha256 = (request.ledger_id, request.operation_id,
                                            request.plan_sha256)
    if (type(ledger_id) is not str or re.fullmatch(r"[a-f0-9]{32}", ledger_id) is None
            or type(operation_id) is not str or not operation_id.strip()
            or type(plan_sha256) is not str or re.fullmatch(r"[a-f0-9]{64}", plan_sha256) is None):
        raise ShopSubmitError("会话记录缺少完整的账本身份、操作 ID 或计划摘要")
    return (ledger_id, operation_id, plan_sha256)


class ShopEntryJournal:
    """本次会话的只读证据日志（JSONL，append-only）。

    只记录调用方给出的真实事实：帧路径、帧摘要、采集时刻、派发时刻；每条记录
    同时带上 `ledger_id` / `operation_id` / `plan_sha256`。读回时重新核一次磁盘
    摘要，记录与当前文件不符即拒绝——不把旧帧当成本次现场帧。
    """

    def __init__(self, path, *, clock=None):
        self.path = Path(path)
        self.clock = clock if clock is not None else (lambda: datetime.now(timezone.utc))

    # -------------------------------------------------------------- 写入
    def _append(self, row):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        return row

    def record_frame(self, frame, *, request, captured_at=None):
        """记录一张刚保存的新帧；摘要当场从磁盘算，不接受调用方传入的摘要。"""
        path = Path(frame)
        at = _aware(captured_at if captured_at is not None else self.clock())
        if not path.is_file():
            raise ShopSubmitError("会话记录不接受尚未落盘的帧")
        ledger_id, operation_id, plan_sha256 = _identity(request)
        return self._append(dict(event="frame", path=str(path),
                                 sha256=sha256(path.read_bytes()).hexdigest(),
                                 captured_at=at.isoformat(), ledger_id=ledger_id,
                                 operation_id=operation_id, plan_sha256=plan_sha256))

    def record_confirmation(self, request, frame, *, at=None):
        """记录「本帧是原计划的最终确认帧」；不判断对错，判断由解析器做。"""
        row = self.record_frame(frame, captured_at=at, request=request)
        ledger_id, operation_id, plan_sha256 = _identity(request)
        return self._append(dict(event="payment_confirmation_verified",
                                 ledger_id=ledger_id, operation_id=operation_id,
                                 plan_sha256=plan_sha256, path=row["path"],
                                 sha256=row["sha256"], at=row["captured_at"]))

    def record_dispatch(self, request, *, at=None, unconfirmed=False):
        """记录一次已送达的按钮派发；调用方须在输入返回或抛「结果未知」后立刻写。

        派发必须能归属到唯一原请求，因此这里要求完整三元组：缺任何一项都拒绝
        记录，而不是退回「按计划摘要猜」。重复派发会原样追加（已发生的事实不能
        丢），由读取侧按多条记录判为未决。

        `unconfirmed=True` 表示点击可能已到设备但回执不明（`nav_lib.TapResultUnknown`）。
        这种派发与已确认派发一样必须落盘——否则钱已经出去、`journal.dispatch()`
        却因缺 `payment_dispatched` 永远读不成；标记只影响读取侧怎么报，不减少
        任何防重判据（两种都算「已派发」，都不许再次提交）。
        """
        if type(unconfirmed) is not bool:
            raise ShopSubmitError("派发记录须明确写出派发回执是否未知")
        ledger_id, operation_id, plan_sha256 = _identity(request)
        stamp = _aware(at if at is not None else self.clock())
        return self._append(dict(event="payment_dispatched", ledger_id=ledger_id,
                                 operation_id=operation_id, plan_sha256=plan_sha256,
                                 at=stamp.isoformat(), unconfirmed=unconfirmed))

    # -------------------------------------------------------------- 读取
    def records(self):
        if not self.path.is_file():
            return []
        rows = []
        for line in self.path.read_text(encoding="utf8").splitlines():
            if line.strip():
                row = json.loads(line)
                if type(row) is not dict or type(row.get("event")) is not str:
                    raise ShopSubmitError("会话记录结构非法")
                rows.append(row)
        return rows

    def _latest(self, event, request, *, path=None, unique=False):
        want = _identity(request)
        rows = self.records()
        same_event = [row for row in rows
                      if row["event"] == event
                      and (path is None or row.get("path") == path)]
        hits = [row for row in same_event
                if tuple(row.get(field) for field in IDENTITY) == want]
        if not hits:
            if same_event:
                # 同名事件存在但身份不同：这是错身份，不是缺记录。
                raise ShopSubmitError(
                    f"本次会话的 {event} 记录属于其他账本/操作/计划身份，保持未决")
            raise ShopSubmitError(f"本次会话缺少 {event} 记录，不补造")
        if len(hits) > 1:
            if unique:
                # 派发只能有一次：两条记录就是两次点击，不选其中一条。
                raise ShopSubmitError(
                    f"本次会话同一原请求存在多条 {event} 记录，无法唯一确定，保持未决")
            # 同一帧被重复登记（例如 shot 记一次、确认再记一次）只允许内容一致。
            if len({(row.get("path"), row.get("sha256")) for row in hits}) > 1:
                raise ShopSubmitError(
                    f"本次会话同一原请求的 {event} 记录内容互相矛盾，保持未决")
        return hits[-1]

    def capture(self, frame, request):
        """verify_capture：只认本次记录的帧，摘要不符即拒。"""
        path = str(Path(frame))
        row = self._latest("frame", request, path=path)
        if sha256(Path(path).read_bytes()).hexdigest() != row["sha256"]:
            raise ShopSubmitError("确认帧在记录之后被改写")
        return NativeShopCapture(request, path, row["sha256"],
                                 _aware(datetime.fromisoformat(row["captured_at"])))

    @staticmethod
    def _dispatched_unconfirmed(row):
        """派发记录里的回执标记；旧记录（无该字段）按「已确认」读。"""
        value = row.get("unconfirmed", False)
        if type(value) is not bool:
            raise ShopSubmitError("派发记录的回执标记非法，保持未决")
        return value

    def dispatch_state(self, request):
        """本次会话该原请求的派发状态：none / confirmed / unconfirmed。

        `dispatch()` 还要求确认记录与本次收据帧齐全；这里只回答「派发到底有没有
        落盘、当时回执明不明」，供复位判定与 CLI 提示用。错身份仍报错（不是缺
        记录），多条派发仍报错（两次点击不能挑一条）。
        """
        want = _identity(request)
        same = [row for row in self.records() if row["event"] == "payment_dispatched"]
        hits = [row for row in same
                if tuple(row.get(field) for field in IDENTITY) == want]
        if not hits:
            if same:
                raise ShopSubmitError(
                    "本次会话的 payment_dispatched 记录属于其他账本/操作/计划身份，保持未决")
            return "none"
        if len(hits) > 1:
            raise ShopSubmitError(
                "本次会话同一原请求存在多条 payment_dispatched 记录，无法唯一确定，保持未决")
        return "unconfirmed" if self._dispatched_unconfirmed(hits[-1]) else "confirmed"

    def dispatch(self, frame, request):
        """verify_dispatch：原确认、派发与本次收据帧必须属于同一原请求。"""
        receipt = self.capture(frame, request)
        confirmed = self._latest("payment_confirmation_verified", request)
        dispatched = self._latest("payment_dispatched", request, unique=True)
        return NativeShopDispatch(
            request, confirmed["path"], confirmed["sha256"],
            _aware(datetime.fromisoformat(confirmed["at"])),
            _aware(datetime.fromisoformat(dispatched["at"])),
            receipt.captured_at, receipt.frame_sha256,
            unconfirmed=self._dispatched_unconfirmed(dispatched))


class ShopEntry:
    """一个原操作的正式入口；只读来源齐全时才允许推进。

    规范身份（商店 / 商品 / 月份）只来自账本里的原计划：
    `verify_shop_request(ledger, request).plan`。`request` 本身只有账本身份、
    操作 ID 与计划摘要三项，不携带商店或商品；任何从请求对象上取商店/商品的
    写法都必须在构造期失败，而不是在动作期才 AttributeError。
    """

    def __init__(self, ledger, request, *, nav, directory, read_settings, journal,
                 guard, serial_owner, clock=None, asset_root=None):
        if type(journal) is not ShopEntryJournal:
            raise ShopSubmitError("缺少本次会话的正式记录")
        self.ledger = ledger
        self.request = request
        self.nav = nav
        self.directory = Path(directory)
        self.read_settings = read_settings
        self.journal = journal
        self.guard = guard
        self.serial_owner = serial_owner
        self.clock = clock if clock is not None else (lambda: datetime.now(timezone.utc))
        op = self.operation()
        plan = op.plan
        self.shop = plan["shop"]
        self.product = plan["product"]
        self.month = plan["month"]
        self.sources = ShopEntrySources(
            shop=self.shop, product=self.product, request=request,
            read=nav.ocr_saved_frame, clock=self.clock,
            dispatch_provider=self.journal.dispatch,
            capture_provider=self.journal.capture, asset_root=asset_root)

    # ---------------------------------------------------------------- 组成
    def live(self, *, verify_monthly_limit=None):
        """四回调齐全的 ShopLiveAdapter；缺哪个回调由 sources 自己点名报缺。

        `verify_monthly_limit` 只在按月扣减的计划上是必须的：帧上只有「本月還剩 N 次」，
        额度靠同帧独立读数（与 `shop_run.submit_native_shop_request_once` 同一注入点、
        同一语义）。缺省用 sources 自己的读数，单次上限计划则不需要。
        """
        modal = (self.sources.verify_modal if verify_monthly_limit is None else
                 lambda frame, op: self.sources.verify_modal(
                     frame, op, verify_monthly_limit))
        return ShopLiveAdapter(
            self.nav, self.directory, guard=self.guard, serial_owner=self.serial_owner,
            clock=self.clock, verify_period=self.sources.verify_period,
            verify_currency=self.sources.verify_currency,
            verify_modal=modal,
            verify_receipt=self.sources.verify_receipt)

    def adapters(self):
        live = self.live()
        return ShopAdapters(live.read_confirmation, live.click_once, live.read_receipt)

    def operation(self):
        """原操作；身份只从账本计划取，不读 request.shop / request.product。"""
        return verify_shop_request(self.ledger, self.request)

    def _monthly_limit_source(self, op):
        """首次派发前的额度来源判据：按月扣减的计划必须先有可调用的月总额度来源。

        与 `shop_run` 同一判据（缺来源即抛，早于任何设备读取）；单次上限计划返回
        None，确认帧不读额度。
        """
        if op.plan.get("limit_kind", "monthly_remaining") != "monthly_remaining":
            return None
        source = self.sources.verify_monthly_limit
        if not callable(source):
            raise ShopSubmitError("按月扣减的首次派发缺少月总额度来源")
        return source

    # ---------------------------------------------------------------- 动作
    def submit_once(self):
        """已准备 → 正提交：确认帧由 sources.verify_modal 读，派发只一次。"""
        op = self.operation()
        if op.state != "prepared":
            raise ShopSubmitError("首次派发只推进已准备的原操作")
        live = self.live(verify_monthly_limit=self._monthly_limit_source(op))
        driver = ShopDriver(self.ledger, read_settings=self.read_settings, clock=self.clock)
        return driver.advance_once(
            op, adapters=ShopAdapters(live.read_confirmation, live.click_once))

    def run(self, *, max_steps=3):
        """显式入口的完整单操作编排（准备→派发→核账）；不自动扫描六店。

        准备阶段目前在 `verify_currency` 处以 `evidenced_offer_frame` 停下：列表/
        预览帧的专用币与限额重读还没有取证布局。补齐那一项后本条就是完整通路。
        """
        live = self.live(verify_monthly_limit=self._monthly_limit_source(self.operation()))
        return run_shop(self.ledger, operation_id=self.request.operation_id,
                        adapters=ShopAdapters(live.read_confirmation, live.click_once,
                                              live.read_receipt),
                        read_settings=self.read_settings, read_offer=live.read_offer,
                        clock=self.clock, max_steps=max_steps)

    def reconcile(self):
        """只核已有未决付款；不读确认页、不派发、不重试。

        每次动作前按同一账本重核原操作：身份三元组与账本原计划必须仍与构造期
        一致，商店/商品从计划取而不是从请求取。
        """
        op = self.operation()
        plan = op.plan
        if (plan["shop"], plan["product"]) != (self.shop, self.product):
            raise ShopSubmitError("账本原计划的商店或商品与入口绑定不符，保持未决")
        pair = (self.shop, self.product)
        if pair == CLOVER_COINS:
            return reconcile_clover_coins_request(
                self.ledger, self.request, nav=self.nav, directory=self.directory,
                read_settings=self.read_settings,
                verify_period=self.sources.verify_period,
                verify_currency=self.sources.verify_currency,
                guard=self.guard, serial_owner=self.serial_owner, clock=self.clock)
        if pair[0] in NATIVE:
            return reconcile_native_shop_request(
                self.ledger, self.request, nav=self.nav, directory=self.directory,
                read_settings=self.read_settings,
                verify_period=self.sources.verify_period,
                verify_currency=self.sources.verify_currency,
                verify_dispatch=self.journal.dispatch,
                guard=self.guard, serial_owner=self.serial_owner, clock=self.clock)
        raise ShopEntryUnavailable(pair[0], pair[1], ("evidenced_receipt",),
                                   "该店没有已取证的核账布局")

    def status(self):
        """本操作的入口状态：只报缺什么，不改账本。"""
        rows = {row["shop"]: row for row in capabilities()}
        row = dict(rows[self.shop])
        op = self.operation()
        row.update(ledger_id=self.request.ledger_id,
                   operation_id=self.request.operation_id,
                   plan_sha256=self.request.plan_sha256,
                   product=self.product,
                   month=op.plan["month"],
                   state=op.state,
                   period=period_rule(self.shop))
        return row


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capabilities", action="store_true",
                        help="只输出六店可执行面；不读设备、不读账本")
    parser.add_argument("--ledger")
    parser.add_argument("--operation-id")
    parser.add_argument("--plan-sha256")
    parser.add_argument("--journal")
    args = parser.parse_args(argv)
    if args.capabilities:
        # 纯静态报告：不触达设备与账本，因此不受执行门禁约束。
        print(json.dumps(capabilities(), ensure_ascii=False, indent=2))
        return 0
    if is_unverified_feature("monthly_shop"):
        raise ShopSubmitError("月度商店尚未完成自动实机验收，执行门禁未开放")
    raise ShopSubmitError("正式执行入口仍缺同一 Engine 会话；本模块只提供来源与记录")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ShopSubmitError as exc:
        print(str(exc), flush=True)
        raise SystemExit(2)
