"""六店正式入口回调：周期、专用币、确认与收据的真实来源。

为什么单独成文件：`shop_live_adapters.ShopLiveAdapter` 把「现场周期／专用币／
月总额度／确认弹窗／结果弹窗」五项都留成注入点，`shop_run` 的三个正式入口
（`submit_native_shop_request_once`、`reconcile_native_shop_request`、
`reconcile_clover_coins_request`）也要求调用方自备 `verify_period` /
`verify_currency` / `verify_capture` / `verify_dispatch` / `guard`。此前这些
注入点只存在于 `_debug` 下的一次性脚本与 `_research` 里的探针，正式树没有
任何一处能把它们接起来，于是六店在正式代码里一律卡在「缺回调」上。本模块把
已经取过证的那部分——官方重置时刻、随包币种校准补丁、原生确认／收据布局、
四叶草金币列表——接成正式回调，并把尚未取证的每一项变成本模块唯一允许的
出口：一条点名缺口的中文错误。

四条铁律：

1. 不造证据。周期只能来自「有官方公告时刻记载」的店；专用币只能来自已复核
   的像素补丁或同帧消费原文；限额只能来自同帧重新 OCR 的兑换次数文字。任何
   一项缺失就抛 `ShopEntryUnavailable`，绝不返回构造出来的 True 或默认月份。
2. 每个回调的 scope 是「本店本商品」。`verify_currency` 在帧上重读的数字必须
   与解析器给出的原值相同；不相同即失败，不用计划值顶替。
3. 只读已归档原帧与随包资产。没有设备控制器、没有 ADB、没有任何输入方法。
4. 与既有受信解析器同源：确认／收据走 `shop_native_confirmation` /
   `shop_native_receipt`，金币核账走 `shop_clover_receipt`，弹窗布局 ROI 与
   图标摘要都从这些模块 import，不在这里抄第二份坐标。
"""
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path

try:
    from .monthly_shop import SHOPS
    from .monthly_shop_ocr import _text, _valid_box, read_limit
    from .shop_catalog_rows import read_catalog_rows
    from .shop_clover_receipt import BODY as CLOVER_BODY
    from .shop_clover_receipt import read_clover_coins_receipt, require_clover_coins_pending
    from .shop_live_adapters import read_monthly_total
    from .shop_native_confirmation import (_CURRENCY_ROI, _ICON_SHA256, _PRODUCT_ROI,
                                           read_native_shop_confirmation,
                                           require_native_shop_confirmation)
    from .shop_native_receipt import (_CONFIRMATION, _PRODUCTS, _RECEIPT, _field,
                                      _read_blocks, read_native_shop_receipt,
                                      require_native_shop_pending)
    from .shop_quantity_preview import VERIFIED_COST_TEXT
    from .shop_submit import ShopSubmitError
    from .trainer_shop_period import trainer_shop_period
except ImportError:
    from monthly_shop import SHOPS
    from monthly_shop_ocr import _text, _valid_box, read_limit
    from shop_catalog_rows import read_catalog_rows
    from shop_clover_receipt import BODY as CLOVER_BODY
    from shop_clover_receipt import read_clover_coins_receipt, require_clover_coins_pending
    from shop_live_adapters import read_monthly_total
    from shop_native_confirmation import (_CURRENCY_ROI, _ICON_SHA256, _PRODUCT_ROI,
                                          read_native_shop_confirmation,
                                          require_native_shop_confirmation)
    from shop_native_receipt import (_CONFIRMATION, _PRODUCTS, _RECEIPT, _field,
                                     _read_blocks, read_native_shop_receipt,
                                     require_native_shop_pending)
    from shop_quantity_preview import VERIFIED_COST_TEXT
    from shop_submit import ShopSubmitError
    from trainer_shop_period import trainer_shop_period

def _repo_root(start):
    """向上找唯一含随包商店资产的根；找不到就报错，不猜默认路径。"""
    for base in (start, *start.parents):
        if (base / "MaaUma" / "assets" / "templates").is_dir():
            return base
    raise ShopSubmitError("找不到随包商店资产目录 MaaUma/assets/templates")


ROOT = _repo_root(Path(__file__).resolve().parent)
ASSET_ROOT = ROOT / "MaaUma/assets/templates"
DIALOG_SHOPS = ("friend", "trainer")

# ------------------------------------------------------------ 周期（重置时刻）
# 只有「额度归属月份」需要这条规则。单次上限商品不按月扣减，但兼容契约仍要求
# 周期身份，因此同样按店登记，而不是按商品放开。
PERIOD_RULES = {
    "trainer": dict(
        implemented=True,
        rule="每月 1 日 12:00 重置，首次为 2026-02-03 12:00（北京时间）；重置时刻归入新周期。"
             "主线开放支援卡的额度不随重置，属商品级例外，不得套用本规则",
        citation="https://uma.komoejoy.com/news/detail/?id=d19f814819a345a68fa57a7547898fd6",
    ),
    "friend": dict(
        implemented=False,
        rule="官方公告只给出 500 PT／每月 40 次，未列每月重置时刻",
        citation="https://uma.komoejoy.com/news/detail/?id=f1dc2da75bb14b5d82fd9bc6542d65ca",
    ),
    "clover": dict(
        implemented=False,
        rule="官方公告只记载闹钟兑换次数改为无限，金币实帧为单次上限；未列重置时刻",
        citation="https://uma.komoejoy.com/news/detail/?id=872f8dfde65e4261a0438b3907a45f26",
    ),
    "rainbow": dict(implemented=False,
                    rule="蹄铁公告的 7 月 3 日 12:00 是商品阵容更新，不是额度重置时刻",
                    citation="https://uma.komoejoy.com/news/detail/?id=85cc59ae3e454402a5cd8941f8822177"),
    "gold": dict(implemented=False,
                 rule="蹄铁公告的 7 月 3 日 12:00 是商品阵容更新，不是额度重置时刻",
                 citation="https://uma.komoejoy.com/news/detail/?id=85cc59ae3e454402a5cd8941f8822177"),
    "silver": dict(implemented=False,
                   rule="蹄铁公告的 7 月 3 日 12:00 是商品阵容更新，不是额度重置时刻",
                   citation="https://uma.komoejoy.com/news/detail/?id=85cc59ae3e454402a5cd8941f8822177"),
}

# --------------------------------------------- 列表顶栏专用币图标（随包校准补丁）
# 每店的 box 与阈值都取自该店自己的取证帧，不能用一店的盒子推另一店：四叶草是
# xyxy（487,9)-(530,42)=43×33，三蹄铁是 xyxy（485,10)-(516,40)=31×30。两店弹窗
# 另有像素摘要绑定（见 `_ICON_SHA256`），这里只覆盖「列表/报价帧」这只眼睛。
TOPBAR_ICON = {
    "clover": dict(box=(487, 9, 530, 42), asset="shop_clover_currency/clover_icon.png",
                   sha256="ef682dcf512f7b2ac78dd42ec43b0bf402b3862afe243d4106c035c251c3cdc5",
                   max_score=8.0, min_margin=0.0,
                   source="_research/feature-evidence/live347/clover-p0-c751d724aa.png"),
    "rainbow": dict(box=(485, 10, 516, 40), asset="shop_hoof_currency/rainbow_icon.png",
                    sha256="08c9796c0a2056bf904547fbd74a43c1593e8ee981fd6b4403728d593d85a937",
                    max_score=4.0, min_margin=6.0,
                    source="_research/feature-evidence/live373/rainbow/004-top.png"),
    "gold": dict(box=(485, 10, 516, 40), asset="shop_hoof_currency/gold_icon.png",
                 sha256="217638c400631271b95ef8c1cadfc96ed1ee66cf235e11bde5d071773baa2ab3",
                 max_score=4.0, min_margin=6.0,
                 source="_research/feature-evidence/live374/gold/004-top.png"),
    "silver": dict(box=(485, 10, 516, 40), asset="shop_hoof_currency/silver_icon.png",
                   sha256="f9b2120f5736b6d1cca51209a4dae797e4772b5445e468dedf73523b85311d72",
                   max_score=4.0, min_margin=6.0,
                   source="_research/feature-evidence/live375/silver-bound/004-top.png"),
}


class ShopEntryUnavailable(ShopSubmitError):
    """正式入口缺一项已取证来源。`missing` 是机器可读的缺口名，不参与重试。"""

    def __init__(self, shop, product, means, detail=None):
        self.shop = shop
        self.product = product
        self.missing = tuple(means)
        self.detail = detail
        text = "商店正式入口缺少已取证来源：" + "、".join(self.missing)
        if detail:
            text = f"{text}（{detail}）"
        super().__init__(text)


def _rgb_patch(image, roi):
    x, y, w, h = roi
    return image[y:y + h, x:x + w].astype("uint8").tobytes()


def _load_image(frame):
    import numpy as np
    from PIL import Image

    with Image.open(frame) as image:
        if image.format != "PNG" or image.size != (720, 1280):
            raise ShopSubmitError("正式入口只接受 720×1280 原始 PNG")
        return np.asarray(image.convert("RGB"), dtype=np.int16)


def load_topbar_icon(shop, *, asset_root=None):
    """解码随包校准补丁：核摘要与顶点尺寸，再解同一份字节（不二次读盘）。"""
    spec = TOPBAR_ICON.get(shop)
    if spec is None:
        return None
    from io import BytesIO

    import numpy as np
    from PIL import Image

    root = Path(asset_root) if asset_root is not None else ASSET_ROOT
    raw = (root / spec["asset"]).read_bytes()
    if sha256(raw).hexdigest() != spec["sha256"]:
        raise ShopSubmitError(f"币种校准资产摘要变化：{shop}")
    x1, y1, x2, y2 = spec["box"]
    with Image.open(BytesIO(raw)) as image:
        if image.size != (x2 - x1, y2 - y1):
            raise ShopSubmitError(f"币种校准资产尺寸不符：{shop}")
        return np.asarray(image.convert("RGB"), dtype=np.int16)


def topbar_icon_scores(frame, *, asset_root=None):
    """本帧顶栏补丁对四店校准补丁的平均绝对差；只读，不点击。"""
    image = _load_image(frame)
    scores = {}
    for shop, spec in TOPBAR_ICON.items():
        reference = load_topbar_icon(shop, asset_root=asset_root)
        x1, y1, x2, y2 = spec["box"]
        actual = image[y1:y2, x1:x2]
        if actual.shape != reference.shape:
            raise ShopSubmitError(f"顶栏补丁与资产形状不符：{shop}")
        scores[shop] = float(abs(actual - reference).mean())
    return scores


def verified_topbar_currency(frame, shop, *, asset_root=None):
    """核对本帧顶栏专用币就是该店，并给出与次优店的分差。"""
    spec = TOPBAR_ICON.get(shop)
    if spec is None:
        raise ShopSubmitError(f"该店没有顶栏币种校准资产：{shop}")
    scores = topbar_icon_scores(frame, asset_root=asset_root)
    best_other = min((k for k in scores if k != shop), key=lambda k: scores[k])
    if scores[shop] > spec["max_score"]:
        raise ShopSubmitError(f"顶栏专用币不是 {shop}：{scores}")
    if scores[best_other] - scores[shop] < spec["min_margin"]:
        raise ShopSubmitError(f"顶栏专用币未与 {shop} 唯一绑定：{scores}")
    return scores


@dataclass(frozen=True)
class ShopEntrySources:
    """一个原操作的全部正式来源；任何一项缺失都只报缺口，不降级。

    `read` 是 `nav.ocr_saved_frame` 形态的只读 OCR。`dispatch_provider` /
    `capture_provider` 由入口从本次会话日志里取回真实记录（见 `shop_entry`），
    本类不生成时间戳、不生成摘要。
    """

    shop: str
    product: str
    request: object
    read: object
    clock: object
    op: object = None
    dispatch_provider: object = None
    capture_provider: object = None
    asset_root: Path | None = None

    def __post_init__(self):
        if self.shop not in SHOPS:
            raise ShopSubmitError("未知商店")
        if type(self.product) is not str or not self.product:
            raise ShopSubmitError("缺少原商品")
        if not callable(self.read):
            raise ShopSubmitError("缺少保存帧只读 OCR")
        if not callable(self.clock):
            raise ShopSubmitError("缺少可调用时钟")

    # ------------------------------------------------------------------ 周期
    def verify_period(self, frame, observation):
        """(month, True, expiry)；期源必须来自本店已记载的重置时刻。"""
        rule = PERIOD_RULES[self.shop]
        if rule.get("implemented") is not True:
            raise ShopEntryUnavailable(self.shop, self.product, ("period_reset_time",),
                                       rule["rule"])
        if self.shop != "trainer":
            raise ShopEntryUnavailable(self.shop, self.product, ("period_reset_time",))
        data = observation if isinstance(observation, dict) else {}
        at = data.get("captured_at")
        at = self._aware(at) if at is not None else self._aware(self.clock())
        month, expiry = trainer_shop_period(at)
        if data.get("month") is not None and data["month"] != month:
            raise ShopSubmitError(f"现场商店周期为 {month}，与原计划月份不符")
        return month, True, expiry

    def verify_monthly_limit(self, frame, request):
        """月总额度：帧上只有「本月還剩 N 次」，总额度必须同帧独立读一次。

        与 `shop_run` 的 verify_monthly_limit 同一读数（`read_monthly_total`）：读不到
        由它点名抛 `monthly_total`，无默认值。`request` 只为与驱动侧同形，额度本身
        不取计划值。
        """
        return read_monthly_total(frame, ocr_saved_frame=self.read,
                                  shop=self.shop, product=self.product)

    # ---------------------------------------------------------------- 专用币
    def verify_currency(self, frame, data, shop, product):
        """(currency, True, limit)；limit 是同帧重读的月余量或单次上限原值。"""
        if shop != self.shop or product != self.product:
            raise ShopSubmitError("专用币核实收到非本操作的商品")
        if data.get("currency") != f"{shop}_token":
            raise ShopSubmitError("弹窗专用币与原计划不符")
        kind = data.get("kind")
        limit_kind = data.get("limit_kind", "monthly_remaining")
        if shop in DIALOG_SHOPS:
            self._bind_dialog_currency(frame, kind)
            limit = self._reread_dialog_limit(frame, kind, limit_kind, data)
        elif shop == "clover":
            verified_topbar_currency(frame, "clover", asset_root=self.asset_root)
            limit = self._reread_clover_limit(frame, limit_kind, data)
        else:
            verified_topbar_currency(frame, shop, asset_root=self.asset_root)
            raise ShopEntryUnavailable(shop, product, ("evidenced_dialog_layout",),
                                       "蹄铁店没有已取证的兑换弹窗布局，无法重读同帧限额")
        return f"{shop}_token", True, limit

    def _bind_dialog_currency(self, frame, kind):
        """弹窗专用币：消费原文 + 已复核图标像素摘要，两项都要成立。"""
        spec = _PRODUCTS.get((self.shop, self.product))
        if spec is None:
            raise ShopEntryUnavailable(self.shop, self.product,
                                       ("evidenced_dialog_cost_text",))
        cost_text = spec[3]
        if VERIFIED_COST_TEXT.get(cost_text) != (self.shop, f"{self.shop}_token"):
            raise ShopSubmitError("消费原文与店/币的既有映射不符")
        if kind == "confirmation":
            blocks = _read_blocks(self.read, frame, _CONFIRMATION["full"], 2)
            text = _text(" ".join(block["text"] for block in blocks))
            if text.count("確定要使用") != 1 or _text(cost_text) not in text:
                raise ShopSubmitError("确认帧消费原文与本店专用币不符")
            image = _load_image(frame)
            actual = tuple(sha256(_rgb_patch(image, roi)).hexdigest()
                           for roi in (_CURRENCY_ROI, _PRODUCT_ROI))
            if actual != _ICON_SHA256[(self.shop, self.product)]:
                raise ShopSubmitError("确认帧商品或专用币图标与已复核摘要不符")
            return
        if kind == "receipt":
            # 收据页没有消费原文，改在原派发确认帧上重读同一布局的消费原文。
            if not callable(self.dispatch_provider):
                raise ShopSubmitError("缺少本次派发记录来源")
            dispatch = self.dispatch_provider(frame, self.request)
            quoted = _field(self.read, dispatch.confirmation_frame, _CONFIRMATION["cost"], 4)
            if _text(quoted["text"]) != _text(cost_text):
                raise ShopSubmitError("原派发确认帧消费原文与本店专用币不符")
            return
        raise ShopEntryUnavailable(self.shop, self.product, ("evidenced_offer_frame",),
                                   "列表／预览帧的专用币与限额重读尚未接入")

    def _reread_dialog_limit(self, frame, kind, limit_kind, data):
        layout = _CONFIRMATION if kind == "confirmation" else _RECEIPT
        scale = 4 if kind == "confirmation" else 3
        if limit_kind == "per_exchange_max":
            got = read_limit([_field(self.read, frame, layout["cap"], scale)])
            if got != ("per_exchange_max", data.get("exchange_limit")):
                raise ShopSubmitError("同帧重读的单次上限与原解析值不符")
            return got[1]
        key = "remaining_before" if kind == "confirmation" else "remaining_after"
        expected = data.get("remaining") if kind == "confirmation" else data.get("remaining_after")
        got = read_limit([_field(self.read, frame, layout[key], scale)])
        if got[0] != "monthly_remaining" or type(expected) is not int or got[1] != expected:
            raise ShopSubmitError("同帧重读的月余量与原解析值不符")
        return got[1]

    def _reread_clover_limit(self, frame, limit_kind, data):
        """四叶草金币：列表行由既有受信行列读取器重读单次上限。"""
        raw = self.read(str(frame), CLOVER_BODY, scale=3)
        if (type(raw) not in (tuple, list)
                or any(type(b) is not dict or type(b.get("text")) is not str
                       or (b["text"].strip() and not _valid_box(b, CLOVER_BODY)) for b in raw)):
            raise ShopSubmitError("商品行 OCR 结构或边界非法")
        rows = read_catalog_rows(raw).rows
        hits = [row for row in rows if row.title_text and _text(row.title_text) == "金幣"]
        if len(hits) != 1:
            raise ShopSubmitError("金币实际列表行缺失或重复")
        row = hits[0]
        if (limit_kind != "per_exchange_max" or not row.price_verified
                or row.limit_kind != "per_exchange_max"
                or type(row.limit_value) is not int
                or row.limit_value != data.get("exchange_limit")):
            raise ShopSubmitError("同帧重读的金币单次上限与原解析值不符")
        return row.limit_value

    # ---------------------------------------------------------------- 确认帧
    def verify_modal(self, frame, op, verify_monthly_limit=None):
        """确认帧照常读；按月扣减的额度另由 verify_monthly_limit 在同帧上承担。

        `verify_monthly_limit(frame, request)` 与 `shop_run` 的注入点同一语义，缺省用
        本类自己的同帧读数。帧上只有「本月還剩 N 次」，缺额度来源就派发等于把计划值
        当成现场证据，所以在读帧之前先判来源。
        """
        if self.shop not in DIALOG_SHOPS:
            if self.shop == "clover":
                raise ShopEntryUnavailable(self.shop, self.product,
                                           ("evidenced_submit_button",),
                                           "只有「確認兌換」预览与取消证据，没有兑换按钮证据")
            raise ShopEntryUnavailable(self.shop, self.product, ("evidenced_dialog_layout",))
        plan = require_native_shop_confirmation(op)
        monthly = plan.get("limit_kind", "monthly_remaining") == "monthly_remaining"
        limit_source = (self.verify_monthly_limit if verify_monthly_limit is None
                        else verify_monthly_limit)
        if monthly and not callable(limit_source):
            raise ShopSubmitError("按月扣减的最终确认缺少月总额度来源")
        if not callable(self.capture_provider):
            raise ShopSubmitError("缺少本次确认帧的截图记录来源")
        capture = self.capture_provider(frame, self.request)
        data = read_native_shop_confirmation(frame, op, self.request, capture,
                                             ocr_saved_frame=self.read)
        if monthly:
            limit = limit_source(frame, self.request)
            if type(limit) is not int or limit <= 0 or limit != plan["monthly_limit"]:
                raise ShopSubmitError("独立来源未核实原计划的月总额度")
            data["monthly_limit"] = limit
        return data

    # ---------------------------------------------------------------- 收据帧
    def verify_receipt(self, frame, op):
        if self.shop in DIALOG_SHOPS:
            require_native_shop_pending(op)
            if not callable(self.dispatch_provider):
                raise ShopSubmitError("缺少本次派发记录来源")
            dispatch = self.dispatch_provider(frame, self.request)
            return read_native_shop_receipt(frame, op, self.request, dispatch,
                                            ocr_saved_frame=self.read)
        if self.shop == "clover" and self.product == "coins":
            require_clover_coins_pending(op)
            return read_clover_coins_receipt(frame, op, ocr_saved_frame=self.read)
        raise ShopEntryUnavailable(self.shop, self.product, ("evidenced_receipt",),
                                   "该店没有已取证的结果弹窗或列表核账布局")

    @staticmethod
    def _aware(value):
        if type(value) is not datetime or value.utcoffset() is None:
            raise ShopSubmitError("证据时间必须包含时区")
        return value


def period_rule(shop):
    if shop not in PERIOD_RULES:
        raise ShopSubmitError("未知商店周期")
    return dict(PERIOD_RULES[shop])


def capabilities():
    """六店可执行面：只按「有没有已取证来源」判定，不看配置开关。"""
    rows = []
    for shop in SHOPS:
        period = PERIOD_RULES[shop]
        if shop in DIALOG_SHOPS:
            modal, receipt = "native_dialog", "native_receipt"
            currency = "dialog_cost_text+icon_sha256"
        elif shop == "clover":
            modal, receipt = None, "list_balance"
            currency = "topbar_icon_asset"
        else:
            modal, receipt = None, None
            currency = "topbar_icon_asset"
        missing = []
        if period.get("implemented") is not True:
            missing.append("period_reset_time")
        if modal is None:
            missing.append("evidenced_submit_button" if shop == "clover"
                           else "evidenced_dialog_layout")
        if receipt is None:
            missing.append("evidenced_receipt")
        if shop == "trainer":
            missing.append("monthly_total")
        rows.append(dict(
            shop=shop,
            period=period["rule"],
            period_citation=period["citation"],
            period_implemented=period.get("implemented") is True,
            currency=currency,
            confirmation=modal,
            receipt=receipt,
            missing=missing,
            # 首次派发与核账分开报：核账不需要月总额度。
            can_submit=not missing,
            can_reconcile=not [m for m in missing if m != "monthly_total"],
        ))
    return rows
