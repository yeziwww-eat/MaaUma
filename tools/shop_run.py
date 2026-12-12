"""月度商店单操作有界编排与正式 CLI：只推进账本里已有的原请求。

CLI 只做两件事：对唯一未决原请求支付一次（submit），或只核对它的付款凭证
（reconcile）。不导航、不选择商品/数量、不新建请求、不自动重试；四道闸、
设备租约与暂停空闲判定都不在本模块的编排里绕过。
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

try:
    from . import nav_lib
    from .shop_driver import ShopDriver, ShopAdapters
    from .shop_ledger import ShopLedger, _text
    from .shop_submit import ShopSubmitError
    from .feature_runtime import is_unverified_feature
except ImportError:
    import nav_lib
    from shop_driver import ShopDriver, ShopAdapters
    from shop_ledger import ShopLedger, _text
    from shop_submit import ShopSubmitError
    from feature_runtime import is_unverified_feature

ROOT = Path(__file__).resolve().parents[1]
# 帧与会话记录要跨进程复用：reconcile 读的正是 submit 那次进程写下的派发记录。
EVIDENCE = ROOT / "_research/feature-evidence/shop_execution"


class _JournalNav:
    """记录型 nav：把真实输入紧接写入本次会话记录（契约见 ShopEntryJournal）。

    帧必须在 shot 成功返回后立刻记账，派发必须在 tap_box 返回非 False **或**抛
    `TapResultUnknown` 后立刻记账，中间不得插入其他动作；否则 verify_capture /
    verify_dispatch 会认不到本次现场。明确失败（点击没发生）则不记派发。

    「本帧是原计划的最终确认帧」只在派发前记一次：一次提交会读两次确认帧（CAS 前
    后各一次），而 verify_dispatch 要求确认记录唯一，所以不能按 verify_capture 逐帧
    记。派发时最后一次读到的帧正是适配器已复核摘要、即将按下按钮的那一帧。
    """

    def __init__(self, raw, journal, request):
        self._raw, self._journal, self._request = raw, journal, request
        self._last_frame = None

    def shot(self, path):
        result = self._raw.shot(path)
        if result is True:
            self._journal.record_frame(path, request=self._request)
            self._last_frame = path
        return result

    def tap_box(self, box, why, *, wait=0):
        if self._last_frame is None:
            raise ShopSubmitError("派发前没有本次确认帧，无法记录派发归属")
        # 先记确认帧（已在适配器内复核过摘要），输入返回后立刻只补派发记录。
        self._journal.record_confirmation(self._request, self._last_frame)
        try:
            result = self._raw.tap_box(box, why, wait=wait)
        except nav_lib.TapResultUnknown:
            # 「结果未知」正是最需要落派发记录的分支：点击可能已经到设备，钱可能
            # 已经出去。不记就得永远卡在「缺少 payment_dispatched，不补造」，连
            # reconcile 都读不成。标记为未确认派发后照旧抛出（成功语义不能变）。
            self._journal.record_dispatch(self._request, unconfirmed=True)
            raise
        if result is not False:
            self._journal.record_dispatch(self._request)
        return result

    def ocr_saved_frame(self, frame, roi, *, scale=1):
        return self._raw.ocr_saved_frame(frame, roi, scale=scale)


def reset_dispatchless_submit(ledger, request, op, *, journal):
    """submitting 且会话记录里没有派发时，受控复位 prepared 一次（只一次，不循环）。

    判据：有 `payment_dispatched` 就是「点击可能已送达、钱可能已出去」，复位会让
    下一次提交再点一次，因此保持 submitting 交给 reconcile；没有派发记录才说明
    上次失败发生在点击之前，复位回 prepared 才安全。两道 CAS 与事务内复证都在
    `ledger.reset_submit` 里，这里只负责「复位真的落盘」的读回。
    """
    if op.state != "submitting":
        return op
    if journal.dispatch_state(request) != "none":
        return op

    def require_no_dispatch():
        if journal.dispatch_state(request) != "none":
            raise ShopSubmitError("复位事务内出现了派发记录，保留 submitting")

    reset = ledger.reset_submit(op, require_no_dispatch=require_no_dispatch)
    if reset.state != "prepared" or reset.operation_id != op.operation_id:
        raise ShopSubmitError("复位返回阶段不符，保留原账本")
    try:
        from .shop_route import verify_shop_request
    except ImportError:
        from shop_route import verify_shop_request
    stored = verify_shop_request(ledger, request)   # 不拿返回值当已生效，按原请求重读
    if stored != reset:
        raise ShopSubmitError("复位读回不符，保留原账本")
    return stored


def run_shop(ledger, *, operation_id, adapters, read_settings, read_offer=None,
             clock=None, max_steps=3):
    """调用方持排他锁；原操作ID须由持久化调用方提供，禁止随机生成新ID重试。

    不选择商品/数量，不自动扫描六店。read_offer只读、明确数量且符合确认协议；
    已有同ID操作不再读取新商品，其他ID未决直接拒绝，不收养或绕过。
    """
    _text(operation_id)
    if type(adapters) is not ShopAdapters:
        raise ShopSubmitError("缺少明确的商店适配器集合")
    if type(max_steps) is not int or not 1 <= max_steps <= 3:
        raise ShopSubmitError("商店阶段预算必须为1至3")
    driver=ShopDriver(ledger,read_settings=read_settings,clock=clock)
    driver.submitter._now()
    snapshot=driver.snapshot()
    if any(op.operation_id!=operation_id and op.state!="completed" for op in snapshot):
        raise ShopSubmitError("存在其他原付款未决，不收养或创建新兑换")
    op=next((row for row in snapshot if row.operation_id==operation_id),None)
    if op is not None and op.state=="completed":
        return {"status":"completed","operation_id":operation_id}
    for _ in range(max_steps):
        if driver.snapshot()!=snapshot:
            raise ShopSubmitError("商店流程完整快照已变化，不派发")
        if op is None:
            step=driver.prepare_once(snapshot,operation_id=operation_id,read_offer=read_offer)
            if step.state=="not_planned":
                return {"status":"not_planned","operation_id":operation_id,"reason":step.reason}
            expected_state="prepared"
        else:
            expected_state={"prepared":"submitting","submitting":"completed"}.get(op.state)
            if expected_state is None:
                raise ShopSubmitError("未知商店原阶段")
            step=driver.advance_once(op,adapters=adapters)
        if (step.operation is None or step.operation.operation_id!=operation_id
                or step.state!=expected_state or step.operation.state!=expected_state):
            raise ShopSubmitError("商店单步返回不符，保留原付款")
        before=snapshot
        snapshot=driver.snapshot()
        expected=(before+(step.operation,) if op is None else
                  tuple(step.operation if row.operation_id==operation_id else row for row in before))
        if snapshot!=expected:
            raise ShopSubmitError("商店阶段读回完整快照不符，禁止继续")
        op=step.operation
        if op.state=="completed":
            return {"status":"completed","operation_id":operation_id}
    raise ShopSubmitError("商店阶段预算耗尽；先读原账本，不自动重付")


def reconcile_clover_coins_request(ledger, request, *, nav, directory, read_settings,
                                   verify_period, verify_currency, guard, serial_owner,
                                   clock=None):
    """只接原 submitting 的真实列表核账；无付款/导航/初始化路径。

    调用方继续持唯一设备锁与加载监督。周期/租约及店铺专用币核验必须来自
    独立现场证据，不能把原计划月份、系统日期或不变的单次上限当作该证明。
    """
    try:
        from .shop_route import verify_shop_request, run_shop_request
        from .shop_live_adapters import ShopLiveAdapter
        from .shop_clover_receipt import require_clover_coins_pending, read_clover_coins_receipt
    except ImportError:
        from shop_route import verify_shop_request, run_shop_request
        from shop_live_adapters import ShopLiveAdapter
        from shop_clover_receipt import require_clover_coins_pending, read_clover_coins_receipt
    op = verify_shop_request(ledger, request)
    if op.state == "completed":
        return {"status": "completed", "operation_id": op.operation_id}
    require_clover_coins_pending(op)
    if (not all(callable(cb) for cb in (verify_period, verify_currency, guard))
            or (serial_owner is not True and not callable(serial_owner))):
        raise ShopSubmitError("原付款核账缺少独立周期、币种、门禁或串行归属来源")

    def receipt(frame, expected):
        if verify_shop_request(ledger, request) != expected or expected != op:
            raise ShopSubmitError("核账期间原请求或付款记录变化")
        return read_clover_coins_receipt(frame, expected, ocr_saved_frame=nav.ocr_saved_frame)

    live = ShopLiveAdapter(nav, directory, guard=guard, serial_owner=serial_owner,
                           clock=clock, verify_period=verify_period,
                           verify_currency=verify_currency, verify_receipt=receipt)
    return run_shop_request(ledger, request, adapters=ShopAdapters(read_receipt=live.read_receipt),
                            read_settings=read_settings, clock=clock, max_steps=1)


def reconcile_native_shop_request(ledger, request, *, nav, directory, read_settings,
                                  verify_period, verify_currency, verify_dispatch, guard,
                                  serial_owner, clock=None):
    """核对两件已取证商品的原生收据。verify_dispatch(frame, request) 读取原派发与本次截图记录。"""
    try:
        from .shop_route import verify_shop_request, run_shop_request
        from .shop_live_adapters import ShopLiveAdapter
        from .shop_native_receipt import require_native_shop_pending, read_native_shop_receipt
    except ImportError:
        from shop_route import verify_shop_request, run_shop_request
        from shop_live_adapters import ShopLiveAdapter
        from shop_native_receipt import require_native_shop_pending, read_native_shop_receipt
    op = verify_shop_request(ledger, request)
    if op.state == "completed":
        return {"status": "completed", "operation_id": op.operation_id}
    require_native_shop_pending(op)
    if (not all(callable(cb) for cb in (verify_period, verify_currency, verify_dispatch, guard))
            or (serial_owner is not True and not callable(serial_owner))):
        raise ShopSubmitError("原生收据缺少独立周期、币种、派发、门禁或串行归属来源")

    def receipt(frame, expected):
        if verify_shop_request(ledger, request) != expected or expected != op:
            raise ShopSubmitError("核账期间原请求或付款记录变化")
        return read_native_shop_receipt(frame, expected, request, verify_dispatch(frame, request),
                                        ocr_saved_frame=nav.ocr_saved_frame)

    live = ShopLiveAdapter(nav, directory, guard=guard, serial_owner=serial_owner,
                           clock=clock, verify_period=verify_period,
                           verify_currency=verify_currency, verify_receipt=receipt)
    return run_shop_request(ledger, request, adapters=ShopAdapters(read_receipt=live.read_receipt),
                            read_settings=read_settings, clock=clock, max_steps=1)


def submit_native_shop_request_once(ledger, request, *, nav, directory, read_settings,
                                    verify_period, verify_currency, verify_capture, verify_dispatch, guard,
                                    serial_owner, verify_monthly_limit=None, clock=None):
    """已有 prepared 计划推进至 submitting，仅复用原写前意图及单次派发。

    verify_capture(frame, request) 返回实际截图记录。训练员计划还需独立的
    月总额度来源 verify_monthly_limit(frame, request)，返回已核实正整数。
    verify_period 的到期时间不得晚于实际商店周期或排他租约的到期时间。
    调用方持排他租约并提供无重试的 nav.tap_box。返回仅表示已到派发边界。
    """
    if __package__:
        from .shop_route import verify_shop_request
        from .shop_live_adapters import ShopLiveAdapter
        from .shop_native_confirmation import require_native_shop_confirmation, read_native_shop_confirmation
        from .shop_native_receipt import read_native_shop_receipt
    else:
        from shop_route import verify_shop_request
        from shop_live_adapters import ShopLiveAdapter
        from shop_native_confirmation import require_native_shop_confirmation, read_native_shop_confirmation
        from shop_native_receipt import read_native_shop_receipt

    op = verify_shop_request(ledger, request)
    if op.state != "prepared":
        raise ShopSubmitError("原生最终确认只推进已准备的原操作")
    plan = require_native_shop_confirmation(op)
    monthly = plan.get("limit_kind", "monthly_remaining") == "monthly_remaining"
    if (not all(callable(cb) for cb in (verify_period, verify_currency, verify_capture, verify_dispatch, guard,
                                       getattr(nav, "shot", None), getattr(nav, "ocr_saved_frame", None),
                                       getattr(nav, "tap_box", None)))
            or (serial_owner is not True and not callable(serial_owner))
            or (monthly and not callable(verify_monthly_limit))):
        raise ShopSubmitError("最终确认缺少截图、周期、专用币、额度、门禁或串行归属来源")

    def require_original(expected):
        if (verify_shop_request(ledger, request) != expected
                or expected.operation_id != op.operation_id or expected.payload != op.payload):
            raise ShopSubmitError("最终确认或派发期间原请求变化")

    def modal(frame, expected):
        require_original(expected)
        data = read_native_shop_confirmation(
            frame, expected, request, verify_capture(frame, request), ocr_saved_frame=nav.ocr_saved_frame)
        if monthly:
            limit = verify_monthly_limit(frame, request)
            if type(limit) is not int or limit <= 0 or limit != plan["monthly_limit"]:
                raise ShopSubmitError("独立来源未核实原计划的月总额度")
            data["monthly_limit"] = limit
        return data

    def receipt(frame, expected):
        require_original(expected)
        return read_native_shop_receipt(frame, expected, request, verify_dispatch(frame, request),
                                        ocr_saved_frame=nav.ocr_saved_frame)

    live = ShopLiveAdapter(nav, directory, guard=guard, serial_owner=serial_owner,
                           clock=clock, verify_period=verify_period, verify_currency=verify_currency,
                           verify_modal=modal, verify_receipt=receipt)

    def click_once(pending, proof):
        require_original(pending)
        live.click_once(pending, proof)

    driver = ShopDriver(ledger, read_settings=read_settings, clock=clock)
    return driver.advance_once(op, adapters=ShopAdapters(live.read_confirmation, click_once))


def _report_unconfirmed_dispatch(journal, request):
    """结果未知时派发记录已经落盘：把下一动作明确交给 reconcile。

    调用点在 `except` 里，本身不改异常；若记录侧读不出来（多条/错身份），让那条
    更具体的错误带着原 traceback 上浮，不在这里吞。
    """
    if journal.dispatch_state(request) == "unconfirmed":
        print(json.dumps({"status": "dispatch_unconfirmed", "operation_id": request.operation_id,
                          "next_mode": "reconcile"}, ensure_ascii=False), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("submit", "reconcile"), default="submit",
                        help="submit：对已准备原请求支付一次（默认）；reconcile：只核未决付款")
    parser.add_argument("--engine-owned", action="store_true",
                        help="仅引擎子进程使用，父引擎持有设备锁")
    parser.add_argument("--ledger-id", help="引擎绑定的账本身份；省略时按账本唯一未决取")
    parser.add_argument("--operation-id", help="引擎绑定的原操作ID；省略时按账本唯一未决取")
    parser.add_argument("--plan-sha256", help="引擎绑定的原计划摘要；省略时按账本唯一未决取")
    args = parser.parse_args(argv)
    # 特征门禁先于租约、先于任何账本或设备读取（与 daily_race_run 同序）。
    if is_unverified_feature("monthly_shop"):
        raise ShopSubmitError("月度商店尚未完成自动实机验收，执行门禁未开放")
    try:
        from .device_lease import DeviceLease
        from .daily_race_probe import require_paused_idle
        from .webui.run_via_api import call
        from .shop_entry import ShopEntryJournal
        from .shop_entry_callbacks import ShopEntrySources
        from .shop_live_adapters import read_monthly_total
        from .shop_route import ShopRequest, select_shop_request, verify_shop_request
    except ImportError:
        from device_lease import DeviceLease
        from daily_race_probe import require_paused_idle
        from webui.run_via_api import call
        from shop_entry import ShopEntryJournal
        from shop_entry_callbacks import ShopEntrySources
        from shop_live_adapters import read_monthly_total
        from shop_route import ShopRequest, select_shop_request, verify_shop_request

    ledger = ShopLedger(ROOT / "tools/webui/state" / "shop.sqlite3")
    if not ledger.path.is_file() or not ledger.marker.is_file():
        raise ShopSubmitError("商店适配器尚未接入原账本：账本或初始化标记缺失：%s" % ledger.path)
    request = select_shop_request(ledger)
    if request is None:
        raise ShopSubmitError("没有已准备的商店请求：账本 %s 没有任何未决操作，实际状态为"
                              "全部 completed 或空账本" % ledger.path)
    if (args.ledger_id, args.operation_id, args.plan_sha256) != (None, None, None):
        bound = ShopRequest(args.ledger_id, args.operation_id, args.plan_sha256).validate()
        if bound != request:
            raise ShopSubmitError("绑定请求与账本唯一未决原请求不符：账本 %s 实际未决为 %s"
                                  % (ledger.path, request.operation_id))
    op = verify_shop_request(ledger, request)
    clock = lambda: datetime.now(timezone.utc)  # noqa: E731 - 与既有回调约定一致
    journal = ShopEntryJournal(EVIDENCE / "journal.jsonl", clock=clock)
    nav = _JournalNav(nav_lib, journal, request)
    if args.mode == "submit":
        # submitting 却一次都没点（begin_submit 之后失败）没有出口：账本没有
        # submitting→prepared，--mode reconcile 又读不到收据。这里复位一次并继续
        # 本次提交；有派发记录则保持 submitting，下面按「需要 prepared」停下。
        op = reset_dispatchless_submit(ledger, request, op, journal=journal)
    need = {"submit": "prepared", "reconcile": "submitting"}[args.mode]
    if op.state != need:
        hint = ""
        if args.mode == "submit" and journal.dispatch_state(request) != "none":
            hint = "（会话记录已有派发，钱可能已出去：改用 --mode reconcile 收口）"
        raise ShopSubmitError("原操作状态不允许 --mode %s：账本 %s 的操作 %s 实际状态为 %s，需要 %s%s"
                              % (args.mode, ledger.path, op.operation_id, op.state, need, hint))

    sources = ShopEntrySources(shop=op.plan["shop"], product=op.plan["product"], request=request,
                               read=nav.ocr_saved_frame, clock=clock,
                               dispatch_provider=journal.dispatch, capture_provider=journal.capture)

    def read_settings():
        return json.loads((ROOT / "tools/webui/scheduler.json").read_text(encoding="utf8"))["settings"]

    def verify_capture(frame, request_for_frame):
        # 先落记录再取回凭证：journal.capture 只认本次刚记下的帧。
        journal.record_frame(frame, request=request_for_frame)
        return journal.capture(frame, request_for_frame)

    def verify_monthly_limit(frame, request_for_frame):
        # 月总额度只有计划里有，帧上要独立再读一遍；读不到由 read_monthly_total 点名抛。
        return read_monthly_total(frame, ocr_saved_frame=nav.ocr_saved_frame,
                                  shop=op.plan["shop"], product=op.plan["product"])

    def guard():
        # 引擎子进程的口令由父引擎在入口前判定；独立入口每次读取前重判「已暂停且空闲」。
        if not args.engine_owned:
            require_paused_idle(call("/api/state"))
        return True

    def execute():
        if args.mode == "reconcile":
            return reconcile_native_shop_request(
                ledger, request, nav=nav, directory=EVIDENCE, read_settings=read_settings,
                verify_period=sources.verify_period, verify_currency=sources.verify_currency,
                verify_dispatch=journal.dispatch, guard=guard, serial_owner=True, clock=clock)
        return submit_native_shop_request_once(
            ledger, request, nav=nav, directory=EVIDENCE, read_settings=read_settings,
            verify_period=sources.verify_period, verify_currency=sources.verify_currency,
            verify_capture=verify_capture, verify_dispatch=journal.dispatch, guard=guard,
            serial_owner=True, verify_monthly_limit=verify_monthly_limit, clock=clock)

    def execute_reported():
        """执行并把「结果未知的派发」报给 owner（异常照旧抛出，不改语义）。"""
        try:
            return execute()
        except ShopSubmitError:
            _report_unconfirmed_dispatch(journal, request)
            raise

    # 与 daily_race_run 同形：先取租约，再判暂停空闲，最后执行。
    if args.engine_owned:
        step = execute_reported()
    else:
        with DeviceLease():
            require_paused_idle(call("/api/state"))
            step = execute_reported()
    if args.mode == "reconcile":
        print(json.dumps(step, ensure_ascii=False), flush=True)
        return 0
    # 提交只到派发边界：submitting 是正提交，下一次用 --mode reconcile 收口。
    if step.operation is None or step.state != "submitting":
        raise ShopSubmitError("原请求未到达派发边界：返回阶段为 %s" % step.state)
    print(json.dumps({"status": step.state, "operation_id": step.operation.operation_id,
                      "next_mode": "reconcile"}, ensure_ascii=False), flush=True)
    return 0


if __name__=="__main__":
    try:
        raise SystemExit(main())
    except ShopSubmitError as exc:
        print(str(exc),flush=True)
        raise SystemExit(2)
