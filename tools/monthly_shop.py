"""月度商店离线设置与兑换核验；不操作游戏，不默认任何货币/价格。"""
from copy import deepcopy
from dataclasses import dataclass
import re

SHOPS = ('friend', 'trainer', 'clover', 'rainbow', 'gold', 'silver')


def shop_settings_defaults():
    return {'monthly_shop': {'enabled': False, 'shops': {
        shop: {'enabled': False, 'items': [], 'quantities': {}} for shop in SHOPS}}}


def merge_shop_settings(base, patch):
    out = shop_settings_defaults()
    for source in (base, patch):
        if type(source) is not dict or any(k != 'monthly_shop' for k in source):
            raise ValueError('monthly_shop: 必须是对象且仅含商店设置')
        fields = source.get('monthly_shop', {})
        if type(fields) is not dict or set(fields) - {'enabled', 'shops'}:
            raise ValueError('monthly_shop: 未知字段')
        if 'enabled' in fields:
            if type(fields['enabled']) is not bool:
                raise ValueError('monthly_shop.enabled: 必须布尔值')
            out['monthly_shop']['enabled'] = fields['enabled']
        shops = fields.get('shops', {})
        if type(shops) is not dict or set(shops) - set(SHOPS):
            raise ValueError('monthly_shop.shops: 未知商店')
        for shop, value in shops.items():
            if type(value) is not dict or set(value) - {'enabled', 'items', 'quantities'}:
                raise ValueError('monthly_shop.shops: 未知字段')
            if 'enabled' in value:
                if type(value['enabled']) is not bool:
                    raise ValueError('商店开关必须为布尔值')
                out['monthly_shop']['shops'][shop]['enabled'] = value['enabled']
            if 'items' in value:
                items = value['items']
                if (type(items) is not list or len(items) > 50
                        or any(type(x) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', x) for x in items)
                        or len(set(items)) != len(items)):
                    raise ValueError('白名单必须为唯一的稳定商品ID列表')
                out['monthly_shop']['shops'][shop]['items'] = list(items)
            if 'quantities' in value:
                quantities = value['quantities']
                if (type(quantities) is not dict or len(quantities) > 50
                        or any(type(k) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', k)
                               or type(v) is not int or not 0 <= v <= 9999
                               for k, v in quantities.items())):
                    raise ValueError('商品数量必须为稳定商品ID对应的0至9999整数份数')
                out['monthly_shop']['shops'][shop]['quantities'].update(quantities)
                if len(out['monthly_shop']['shops'][shop]['quantities']) > 50:
                    raise ValueError('单店数量配置不得超过50项')
    return deepcopy(out)


@dataclass(frozen=True)
class ExchangeObservation:
    month: str
    shop: str
    product: str
    category: str
    currency: str
    unit_price: int
    balance: int
    monthly_limit: int | None
    remaining: int | None
    confirmed: bool
    evidence: str
    limit_kind: str = "monthly_remaining"
    exchange_limit: int | None = None
    clover_preview: dict | None = None


def plan_exchange(settings, observation: ExchangeObservation, quantity: int):
    """只接受已核实的非宝石专用商店币；缺项/变化由调用方停止核对。"""
    config = merge_shop_settings({}, settings)['monthly_shop']
    o = observation
    if not isinstance(o, ExchangeObservation):
        raise ValueError('商品观察无效')
    try:
        from .shop_catalog import CLOVER_SHOE_SKU, get_clover_shoe_planning_item, get_shop_catalog
    except ImportError:
        from shop_catalog import CLOVER_SHOE_SKU, get_clover_shoe_planning_item, get_shop_catalog
    shoe = get_clover_shoe_planning_item(o.shop, o.product)
    legacy_categories = ('ticket', 'crystal_fragment', 'goddess_statue', 'hint_book',
                         'currency_item', 'consumable_item', 'account_upgrade', 'recovery_item')
    if (o.confirmed is not True or type(o.evidence) is not str or not o.evidence.strip()
            or type(o.month) is not str or not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', o.month)
            or o.shop not in SHOPS
            or (o.category != shoe['category'] if shoe else o.category not in legacy_categories)
            or o.currency != o.shop + '_token'
            or any(type(v) is not int or v < 0 for v in (o.unit_price, o.balance))
            or o.unit_price == 0
            or type(quantity) is not int or quantity <= 0):
        raise ValueError('商店/币种/价格/限额/数量尚未核实')
    if o.limit_kind == 'monthly_remaining':
        if (any(type(v) is not int or v < 0 for v in (o.monthly_limit, o.remaining))
                or o.monthly_limit == 0 or o.remaining > o.monthly_limit
                or o.exchange_limit is not None):
            raise ValueError('月额度、余量或限额类型尚未核实')
        available = o.remaining
    elif o.limit_kind == 'per_exchange_max':
        if (o.monthly_limit is not None or o.remaining is not None
                or type(o.exchange_limit) is not int or o.exchange_limit <= 0):
            raise ValueError('单次上限不得混用月额度或月余量')
        available = o.exchange_limit
    else:
        raise ValueError('未知限额类型，不推断刷新规则')
    shop = config['shops'][o.shop]
    if shoe:
        if not config['enabled'] or not shop['enabled'] or o.product not in shop['items']:
            return None
        if shop['quantities'].get(o.product, 0) != quantity:
            return None
        if quantity != 1:
            raise ValueError('四叶草鞋每份发放量及本次完整目录只核单份')
        if o.clover_preview is None or o.limit_kind != 'per_exchange_max':
            raise ValueError('四叶草鞋单份原预览或此限额类型尚未取证')
        if __package__:
            from .shop_clover_plan import validate_preview
        else:
            from shop_clover_plan import validate_preview

        validate_preview(o.clover_preview, o, quantity)
    else:
        if o.clover_preview is not None:
            raise ValueError('鞋预览只属于原四叶草鞋计划')
        if o.product == CLOVER_SHOE_SKU and o.shop != 'friend':
            raise ValueError('短距離運動鞋未在此店铺的计划目录核实')
        catalog = get_shop_catalog()[o.shop]
        if o.product in catalog['excluded_item_ids']:
            return None
        rows = [x for x in catalog['items'] if x['id'] == o.product]
        if len(rows) > 1 or (rows and rows[0]['category'] != o.category):
            raise ValueError('商品类别与已核目录不符')
        if not rows and o.category not in ('ticket', 'crystal_fragment', 'goddess_statue'):
            raise ValueError('新增商品类别必须绑定已核目录ID')
        if o.limit_kind == 'per_exchange_max' and not rows:
            raise ValueError('单次上限商品必须绑定已核目录ID')
    if not config['enabled'] or not shop['enabled'] or o.product not in shop['items']:
        return None
    quantities = shop['quantities']
    if quantities and quantities.get(o.product, 0) != quantity:
        return None
    if quantity > available or quantity * o.unit_price > o.balance:
        return None
    plan = {'month': o.month, 'shop': o.shop, 'product': o.product, 'quantity': quantity,
            'currency': o.currency, 'total_price': quantity * o.unit_price,
            'balance_before': o.balance, 'remaining_before': o.remaining,
            'unit_price': o.unit_price, 'monthly_limit': o.monthly_limit, 'category': o.category,
            'evidence': o.evidence, 'can_submit': False}
    if o.limit_kind == 'per_exchange_max':
        plan.update(limit_kind=o.limit_kind, exchange_limit=o.exchange_limit)
    if shoe:
        plan['clover_preview'] = deepcopy(o.clover_preview)
    return plan
