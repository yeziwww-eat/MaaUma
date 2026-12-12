"""每日竞赛/传奇设置协议；不导入调度器或设备库。

已接入scheduler。规范化/合并为纯函数；新选择校验只读已审核目录，须在锁内、写盘之前：
1. DEFAULT_SETTINGS 合入 daily_settings_defaults()；加载配置时提取这两个键，
   调用 normalize_daily_settings()，无效配置报告错误并停用新任务，不能静默猜值。
2. update_settings 中先提取旧设置和 patch 的 daily_race/daily_legend，调用
   merge_daily_settings(old_subset, patch_subset)，成功后再与原有设置一起原子落盘。
   本模块只接受这两个根键；不要把整个 scheduler 设置对象传入。
3. /api/settings 回传已落盘设置；校验异常应返回明确的 4xx，不能报保存成功。
4. 设置 enabled 不代表运行授权；目标识别、05:00日界、次数/票券、消费确认、
   中断防重与串行调度须另行接入并验证。此协议不设置次数、票券或资源消耗默认值。

sequence 按页面每行从左到右、再下一行，末尾回到首项；同日仍只执行一次。
new 仅选择左上角 NEW；无 NEW 跳过。name 精确指定，未找到报告，不替换。
这些是后续执行器约定，本模块不选择目标、不推进进度。
"""

try:
    from .daily_difficulty_catalog import load_catalog, require_available, normalize_difficulty
except ImportError:
    from daily_difficulty_catalog import load_catalog, require_available, normalize_difficulty

__all__ = ["DailySettingsError", "daily_settings_defaults", "normalize_daily_settings",
           "merge_daily_settings", "validate_daily_selection"]


class DailySettingsError(ValueError):
    """带字段路径的配置错误；调用方应拒绝整次新设置更新。"""


def daily_settings_defaults():
    """赛事默认按用户确认设置，传奇对手和两类参赛角色均待选。"""
    return {
        "daily_race": {
            "enabled": False, "race": "moonlight", "difficulty": "",
            "character_mode": "", "character_name": "",
        },
        "daily_legend": {
            "enabled": False, "mode": "", "name": "",
            "character_mode": "", "character_name": "",
        },
    }


def _object(value, keys, path):
    # JSON 的数组/null/数字不能当字典，否则错误输入可能被转成默认启用配置。
    if type(value) is not dict:
        raise DailySettingsError(f"{path}: 必须是对象")
    if any(type(key) is not str or key not in keys for key in value):
        raise DailySettingsError(f"{path}: 包含未知字段")


def _text(value, path):
    if type(value) is not str:
        raise DailySettingsError(f"{path}: 必须是字符串")
    if any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
        raise DailySettingsError(f"{path}: 不允许控制字符")
    value = value.strip()
    if len(value) > 100:
        raise DailySettingsError(f"{path}: 最长100字符")
    return value


def _validate_partial(value):
    defaults = daily_settings_defaults()
    _object(value, defaults, "settings")
    out = {}
    for section, fields in value.items():
        _object(fields, defaults[section], section)
        out[section] = {}
        for key, raw in fields.items():
            path = f"{section}.{key}"
            if key == "enabled":
                if type(raw) is not bool:
                    raise DailySettingsError(f"{path}: 必须是布尔值")
                out[section][key] = raw
                continue
            text = _text(raw, path)
            if key == "race" and text not in ("", "moonlight", "jupiter"):
                raise DailySettingsError(f"{path}: 仅支持空值/moonlight/jupiter")
            if key in ("mode", "character_mode") and text not in ("", "sequence", "name", "new"):
                raise DailySettingsError(f"{path}: 仅支持空值/sequence/name/new")
            out[section][key] = text
    return out


def normalize_daily_settings(value):
    """规范化两个设置区域；缺省键补安全默认，显式 null/错误类型/未知键拒绝。

    difficulty: 默认待选择。旧highest仅保留用于无损读取，不再代表执行策略。
    新保存时由validate_daily_selection依据完整目录校验，不猜难度列表。
    传奇对手的 mode 非 name 时仍保留 name，启用时校验对手选择。
    参赛角色的 character_mode 为空表示未设置，不得推断角色。
    """
    out = daily_settings_defaults()
    for section, fields in _validate_partial(value).items():
        out[section].update(fields)
    for section, fields in out.items():
        if fields["character_mode"] == "name":
            if not fields["character_name"]:
                raise DailySettingsError(f"{section}.character_name: 指定角色时必须填写名字")
        elif fields["character_name"]:
            raise DailySettingsError(f"{section}.character_name: 仅指定角色模式可填写名字")
    race, legend = out["daily_race"], out["daily_legend"]
    if race["enabled"] and (not race["race"] or not race["difficulty"]):
        raise DailySettingsError("daily_race: 启用前必须配置赛事和难度")
    if legend["enabled"] and not legend["mode"]:
        raise DailySettingsError("daily_legend.mode: 启用前必须选择模式")
    if legend["enabled"] and legend["mode"] == "name" and not legend["name"]:
        raise DailySettingsError("daily_legend.name: 指定模式启用前必须填写名字")
    return out


def merge_daily_settings(base, patch):
    """验证基线与嵌套差量后合并，最终整体校验；不修改任何输入。

    基线是已保存配置，须先完整有效；patch 可只含一个叶字段。
    出错时调用方不得部分落盘，也不得把错误字段静默忽略。
    """
    out = normalize_daily_settings(base)
    for section, fields in _validate_partial(patch).items():
        out[section].update(fields)
    return normalize_daily_settings(out)


def validate_daily_selection(settings, patch, *, catalog_reader=None):
    """只校验新选择/启用；读旧设置和修改其他项目不迁移原highest。"""
    fields = patch.get("daily_race")
    if not fields:
        return
    config = settings["daily_race"]
    changed_selection = bool({"race", "difficulty"} & fields.keys())
    enabling = fields.get("enabled") is True
    if not changed_selection and not enabling:
        return
    # 停用并清空是有效操作，不要求存在目录；其他非空选择必须在真实目录中。
    if not config["difficulty"] and not config["enabled"]:
        return
    if not normalize_difficulty(config["difficulty"]):
        raise DailySettingsError("daily_race.difficulty: 旧最高难度策略已取消，请选择实际难度")
    try:
        catalog = (catalog_reader or load_catalog)(config["race"])
        option = require_available(catalog, config["difficulty"])
        if option["id"] != config["difficulty"]:
            raise DailySettingsError("daily_race.difficulty: 请保存目录中的规范选项")
    except ValueError as exc:
        raise DailySettingsError(str(exc)) from exc
