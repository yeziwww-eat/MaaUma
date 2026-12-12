"""六店静态选择目录与显式本地历史来源；均不提供付款许可。"""

_LIVE338 = "_research/feature-evidence/live338/"
_LIVE299 = "_research/feature-evidence/live299/"
_FRIEND = (_LIVE338 + "friend_p1.png",) + tuple(
    _LIVE338 + f"friend_scroll_{index}.png" for index in range(1, 7)
)
_TRAINER = _LIVE338 + "trainer_medal_p1.png"
_CLOVER = _LIVE338 + "clover_p1.png"
_RAINBOW = _LIVE299 + "rainbow-products.png"
_GOLD = _LIVE299 + "gold-products.png"
_SILVER = _LIVE299 + "silver-products.png"

_CHARACTER_TICKET = ("character_gacha_ticket", "培育賽馬娘轉蛋券", "ticket", 1)
_SUPPORT_TICKET = ("support_gacha_ticket", "支援卡片轉蛋券", "ticket", 1)

CLOVER_SHOE_SKU = "shoes_sprint"
_CLOVER_SHOE_PLANNING_ITEM = {
    "id": CLOVER_SHOE_SKU,
    "title": "短距離運動鞋",
    "category": "training_material",
    "quantity_per_unit": None,
}


def get_clover_shoe_planning_item(shop, product):
    """计划内部识别用。公开选择目录仍使用原58项静态定义。"""
    if (shop, product) == ("clover", CLOVER_SHOE_SKU):
        return _CLOVER_SHOE_PLANNING_ITEM.copy()
    return None

# (店铺键, 标题, 目录完整性, 证据, 覆盖说明, 商品)
# 商品为 (id, title, category, quantity_per_unit, evidence_path)。数量未知为 None。
SHOP_CATALOG = (
    (
        "friend", "好友Pt兌換", False, _FRIEND,
        "已见列表底部，滚动帧之间仍有未覆盖的条目。",
        (
            ("support_winning_dream", "[WINNING DREAM] 無聲鈴鹿", "support_card", None, _FRIEND[0]),
            ("support_special_dreamers", "[SPECIAL DREAMERS!!] 里見光鑽", "support_card", None, _FRIEND[0]),
            ("support_u_and_me", "[U & Me] 美浦波旁", "support_card", None, _FRIEND[0]),
            ("support_unyielding_resolve", "[Unyielding resolve]", "support_card", None, _FRIEND[0]),
            ("support_balliamo", "[Balliamo?] 貴婦人", "support_card", None, _FRIEND[1]),
            ("support_meisho_doto_school", "[致我學堂，滿懷愛意] 迷人景致", "support_card", None, _FRIEND[1]),
            ("follow_slot_expansion", "追蹤欄位增加", "account_upgrade", 1, _FRIEND[1]),
            ("hint_book_advanced", "靈感專業書籍", "hint_book", 1, _FRIEND[2]),
            ("rare_hint_book", "稀有靈感書籍", "hint_book", 1, _FRIEND[2]),
            ("rare_hint_book_advanced", "稀有靈感專業書籍", "hint_book", 1, _FRIEND[2]),
            ("support_points", "支援Pt", "currency_item", None, _FRIEND[2]),
            ("shoes_sprint", "短距離運動鞋", "training_material", 1, _FRIEND[3]),
            ("shoes_mile", "一哩運動鞋", "training_material", 1, _FRIEND[3]),
            ("shoes_medium", "中距離運動鞋", "training_material", 1, _FRIEND[3]),
            ("shoes_dirt", "沙地運動鞋", "training_material", 1, _FRIEND[4]),
            ("banner_february_stakes", "二月S優勝錦旗", "winner_banner", 1, _FRIEND[4]),
            ("banner_takamatsunomiya_kinen", "高松宮紀念優勝錦旗", "winner_banner", 1, _FRIEND[4]),
            ("banner_yasuda_kinen", "安田紀念優勝錦旗", "winner_banner", 1, _FRIEND[5]),
            ("banner_mile_championship", "一哩CS優勝錦旗", "winner_banner", 1, _FRIEND[5]),
            ("banner_tokyo_daishoten", "東京大賞典優勝錦旗", "winner_banner", 1, _FRIEND[5]),
            ("banner_kashiwa_kinen", "柏紀念優勝錦旗", "winner_banner", None, _FRIEND[5]),
            (*_CHARACTER_TICKET, _FRIEND[6]),
            (*_SUPPORT_TICKET, _FRIEND[6]),
            ("support_haru_urara_holiday", "[烏菈菈～的假日] 春烏菈菈", "support_card", None, _FRIEND[6]),
        ),
    ),
    (
        "trainer", "訓練員獎章兌換", False, (_TRAINER,),
        "只有首屏，主線解鎖提示遮擋了部分商品資訊。",
        (
            ("support_dreams_come_true", "[夢想真的會實現！]", "support_card", None, _TRAINER),
            ("support_two_pieces", "[Two Pieces]", "support_card", None, _TRAINER),
        ),
    ),
    (
        "clover", "四葉草兌換", False, (_CLOVER,), "只有首屏，尚未取證列表底部。",
        (
            (*_CHARACTER_TICKET, _CLOVER),
            (*_SUPPORT_TICKET, _CLOVER),
            ("coins", "金幣", "currency_item", 5000, _CLOVER),
            ("alarm_clock", "鬧鐘", "consumable_item", 1, _CLOVER),
        ),
    ),
    (
        "rainbow", "彩虹蹄鐵", False, (_RAINBOW,), "只有首屏，尚未取證列表底部。",
        (
            (*_CHARACTER_TICKET, _RAINBOW),
            (*_SUPPORT_TICKET, _RAINBOW),
            ("hint_book", "靈感書籍", "hint_book", None, _RAINBOW),
        ),
    ),
    (
        "gold", "黃金蹄鐵", False, (_GOLD,), "只有首屏，尚未取證列表底部。",
        (
            (*_CHARACTER_TICKET, _GOLD),
            ("hint_book", "靈感書籍", "hint_book", 1, _GOLD),
            ("hint_book_advanced", "靈感專業書籍", "hint_book", None, _GOLD),
        ),
    ),
    (
        "silver", "白銀蹄鐵", False, (_SILVER,), "只有首屏，尚未取證列表底部。",
        (
            (*_CHARACTER_TICKET, _SILVER),
            ("hint_book", "靈感書籍", "hint_book", 1, _SILVER),
            ("hint_book_advanced", "靈感專業書籍", "hint_book", None, _SILVER),
        ),
    ),
)


def _legacy_shop_catalog():
    """保留旧商品ID映射，原白名单由配置页继续显示。"""
    return {
        shop: {
            "title": title,
            "items": [
                {
                    "id": product_id,
                    "title": item_title,
                    "category": category,
                    "quantity_per_unit": quantity,
                    "evidence": [path],
                }
                for product_id, item_title, category, quantity, path in items
            ],
            "complete": catalog_complete,
            "catalog_complete": catalog_complete,
            "coverage_note": coverage_note,
            "evidence": list(evidence),
        }
        for shop, title, catalog_complete, evidence, coverage_note, items in SHOP_CATALOG
    }


def read_local_shop_catalog(source_path):
    """显式只读旧源，保留原字段供本地审计/旧源兼容；含私有引用，不作API导出。"""
    import json
    from pathlib import Path
    catalog_path = Path(source_path)
    catalog_bytes = catalog_path.read_bytes()
    data = json.loads(catalog_bytes.decode("utf8"))
    try:
        from .shop_catalog_status import read_catalog_integrity
    except ImportError:
        from shop_catalog_status import read_catalog_integrity
    integrity = read_catalog_integrity(catalog_path, catalog_bytes)
    if data.get("schema_version") != 1 or data.get("display_only") is not True:
        raise ValueError("商品显示目录格式无效")
    catalogs = data["shops"]
    legacy = _legacy_shop_catalog()
    for shop, catalog in catalogs.items():
        catalog["integrity"] = integrity[shop]
        excluded_categories = {"support_card", "training_material", "winner_banner"}
        excluded = {x["id"] for x in legacy[shop]["items"] if x["category"] in excluded_categories}
        excluded.update(x["id"] for x in catalog["items"] if x["category"] in excluded_categories)
        catalog["excluded_item_ids"] = sorted(excluded)
        catalog["items"] = [x for x in catalog["items"] if x["id"] not in excluded]
    return catalogs


def _static_shop_catalog():
    """只从随源码分发的定义构造独立副本，不探测本机目录或历史审计。"""
    from copy import deepcopy
    import re
    try:
        from .shop_catalog_definitions import DEFINITIONS
        from .shop_catalog_status import SHOPS, unknown
    except ImportError:
        from shop_catalog_definitions import DEFINITIONS
        from shop_catalog_status import SHOPS, unknown
    catalogs = deepcopy(DEFINITIONS)
    if set(catalogs) != set(SHOPS):
        raise ValueError("静态目录店铺集合无效")
    integrity = unknown("未加载本地历史审计；付款前须新现场核实店铺、币种、价格、数量、余额和周期。")
    categories = {"ticket", "crystal_fragment", "goddess_statue", "hint_book",
                  "currency_item", "consumable_item", "account_upgrade", "recovery_item"}
    for shop, catalog in catalogs.items():
        ids = set()
        if (set(catalog) != {"title", "items", "excluded_item_ids"}
                or type(catalog["title"]) is not str or not catalog["title"]
                or type(catalog["items"]) is not list
                or type(catalog["excluded_item_ids"]) is not list
                or any(type(x) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", x)
                       for x in catalog["excluded_item_ids"])
                or len(set(catalog["excluded_item_ids"])) != len(catalog["excluded_item_ids"])):
            raise ValueError("静态店铺定义无效")
        for item in catalog["items"]:
            if (set(item) != {"id", "title", "category", "quantity_per_unit"}
                    or type(item["id"]) is not str
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", item["id"])
                    or item["id"] in ids or item["id"] in catalog["excluded_item_ids"]
                    or type(item["title"]) is not str or not item["title"]
                    or item["category"] not in categories
                    or (item["quantity_per_unit"] is not None and
                        (type(item["quantity_per_unit"]) is not int or item["quantity_per_unit"] <= 0))):
                raise ValueError("静态商品定义无效")
            ids.add(item["id"])
            item.update(evidence=[], historical_observations=[], display_only=True, can_submit=False)
        catalog.update(complete=False, catalog_complete=False, display_only=True, can_submit=False,
            coverage_note="静态候选商品，覆盖未完整；价格和额度仅可作历史观察，付款前须重新核实。",
            evidence=[], integrity=integrity[shop])
    return catalogs


def _historical_values(observations):
    """只导出有类型约束的历史数值；路径、SHA、账号、运行字段均不穿透。"""
    if type(observations) is not list:
        raise ValueError("历史观察须为列表")
    result = []
    for row in observations:
        if type(row) is not dict:
            raise ValueError("历史观察无效")
        price, verified = row.get("unit_price"), row.get("price_verified")
        kind, limit = row.get("limit_kind"), row.get("limit_value")
        if (type(verified) is not bool
                or (price is not None and (type(price) is not int or price <= 0))
                or (verified and price is None)
                or kind not in ("monthly_remaining", "per_exchange_max", "remaining_unspecified", "sold_out", "unknown")
                or (limit is not None and (type(limit) is not int or limit < 0))):
            raise ValueError("历史数值未核实")
        result.append(dict(unit_price=price, price_verified=verified,
            limit_kind=kind, limit_value=limit, observation_kind="historical",
            current_period_verified=False, can_submit=False))
    return result


def get_shop_catalog(*, observation_source=None):
    """API用独立副本；默认仅静态选择，可显式叠加同定义的本地历史数值。

    本地缺失/损坏/身份不一致仍显示静态选择并保持审计unknown。
    不从文件时间或运行日期推断观察月份，不生成ExchangeConfirmation或付款许可。
    旧源原字段需要由本地审计显式调用read_local_shop_catalog，禁止用于公开导出。
    """
    catalogs = _static_shop_catalog()
    if observation_source is None:
        return catalogs
    try:
        local = read_local_shop_catalog(observation_source)
        if set(local) != set(catalogs):
            raise ValueError("本地店铺集合变化")
        histories = {}
        for shop, catalog in catalogs.items():
            old = local[shop]
            fields = ("id", "title", "category", "quantity_per_unit")
            if (old["title"] != catalog["title"]
                    or old["excluded_item_ids"] != catalog["excluded_item_ids"]
                    or [[item[k] for k in fields] for item in old["items"]] !=
                       [[item[k] for k in fields] for item in catalog["items"]]):
                raise ValueError("本地商品定义与静态目录不一致")
            histories[shop] = [_historical_values(item["historical_observations"])
                               for item in old["items"]]
    except (OSError, ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        return catalogs
    for shop, catalog in catalogs.items():
        for item, observations in zip(catalog["items"], histories[shop]):
            item["historical_observations"] = observations
        # read_catalog_integrity仅生成受约束的历史摘要，不输出来源路径，也不提供消费许可。
        catalog["integrity"] = local[shop]["integrity"]
    return catalogs
