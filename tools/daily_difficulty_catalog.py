"""每日难度的已审核取证目录；只读，不从旧EXTREME路线推断其他选项。

complete由取证审核方确认全列表覆盖；消费者校验结构与原帧SHA，不据此推断覆盖。
本模块不创建目录、不判定执行适配。目录时间供展示/追溯；执行前仍须新帧
核对所选难度当前可用，不能将历史available视为即时授权。
"""
import hashlib
import json
import os
import re
import shutil
import unicodedata
from datetime import datetime, timedelta, timezone
from copy import deepcopy

try:
    from .daily_race_plan import game_day
except ImportError:
    from daily_race_plan import game_day
from pathlib import Path

SCHEMA = "daily_difficulty_catalog/1"
CATALOG_DIR = Path(__file__).resolve().parent / "webui" / "state" / "daily_difficulties"


class DifficultyCatalogError(ValueError):
    pass


def normalize_difficulty(value):
    if type(value) is not str:
        raise DifficultyCatalogError("daily_race.difficulty: 必须是字符串")
    if any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value) or len(value) > 100:
        raise DifficultyCatalogError("daily_race.difficulty: 文本无效")
    value = unicodedata.normalize("NFKC", value).strip().lower()
    value = re.sub(r"[\s-]+", "_", value)
    return "" if value == "highest" else value


normalize_difficulty_name = normalize_difficulty


def publication_expiry(observed_at):
    """本次缓存截止沿用现有game_day边界，不代表游戏解锁规则。"""
    observed = datetime.fromisoformat(observed_at)
    if observed.tzinfo is None or observed.utcoffset() is None:
        raise DifficultyCatalogError("daily_race: 难度取证时间必须含时区")
    day = datetime.fromisoformat(game_day(observed))
    return (day + timedelta(days=1, hours=5)).replace(
        tzinfo=timezone(timedelta(hours=8))).isoformat()


def validate_catalog(value, *, race=None, now=None):
    """校验完整目录结构；不把完整目录等同于已验证执行路线。"""
    if type(value) is not dict or value.get("schema") != SCHEMA:
        raise DifficultyCatalogError("daily_race: 难度目录格式无效")
    actual_race = value.get("race")
    if actual_race not in ("moonlight", "jupiter") or (race is not None and actual_race != race):
        raise DifficultyCatalogError("daily_race: 难度目录赛事不符")
    if value.get("complete") is not True:
        raise DifficultyCatalogError("daily_race: 难度目录尚未完整取证")
    try:
        observed = datetime.fromisoformat(value["observed_at"])
        current = now if now is not None else datetime.now(timezone.utc)
        if observed.tzinfo is None or observed.utcoffset() is None or current.tzinfo is None or observed > current:
            raise ValueError()
    except (ValueError, TypeError, KeyError):
        raise DifficultyCatalogError("daily_race: 难度取证时间无效") from None
    if "expires_at" in value:
        try:
            expiry = datetime.fromisoformat(value["expires_at"])
            if expiry.tzinfo is None or expiry.utcoffset() is None or expiry <= observed:
                raise ValueError()
        except (TypeError, ValueError):
            raise DifficultyCatalogError("daily_race: 目录缓存截止时间无效") from None
        if current >= expiry:
            raise DifficultyCatalogError("daily_race: 难度目录已过期，请刷新取证；原选择保留")
    source = value.get("source")
    if source is not None:
        if (type(source) is not dict or type(source.get("instance")) is not int
                or source["instance"] < 0 or type(source.get("package")) is not str
                or not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", source["package"])
                or source.get("current_device_verified") is not True
                or type(source.get("historical_account_verified")) is not bool
                or source.get("expiry_policy") != "next_game_day_boundary_cache_only"
                or type(source.get("records")) is not list or not source["records"]):
            raise DifficultyCatalogError("daily_race: 目录设备来源无效")
        if ("expires_at" not in value or
                expiry != datetime.fromisoformat(publication_expiry(value["observed_at"]))):
            raise DifficultyCatalogError("daily_race: 发布目录截止必须为下一游戏日边界")
        for record in source["records"]:
            if (type(record) is not dict or type(record.get("path")) is not str
                    or not record["path"].strip() or type(record.get("sha256")) is not str
                    or not re.fullmatch("[0-9a-f]{64}", record["sha256"])):
                raise DifficultyCatalogError("daily_race: 目录来源摘要无效")
    evidence = value.get("evidence")
    if type(evidence) is not list or not evidence:
        raise DifficultyCatalogError("daily_race: 缺少难度目录取证来源")
    sources = []
    for item in evidence:
        if (type(item) is not dict or type(item.get("frame")) is not str
                or not item["frame"].strip() or type(item.get("sha256")) is not str
                or not re.fullmatch("[0-9a-f]{64}", item["sha256"])):
            raise DifficultyCatalogError("daily_race: 难度目录来源无效")
        sources.append({"frame": item["frame"], "sha256": item["sha256"]})
    options = value.get("options")
    if type(options) is not list or not 1 <= len(options) <= 5:
        raise DifficultyCatalogError("daily_race: 实际难度必须为1～5项")
    result, seen = [], set()
    for option in options:
        if type(option) is not dict:
            raise DifficultyCatalogError("daily_race: 难度选项无效")
        identity = normalize_difficulty(option.get("id"))
        label = option.get("label")
        if (not identity or option["id"] != identity or identity in seen
                or type(label) is not str or not label.strip()
                or normalize_difficulty(label) != identity
                or type(option.get("available")) is not bool):
            raise DifficultyCatalogError("daily_race: 难度身份、标签或可用状态无效")
        seen.add(identity)
        result.append({"id": identity, "label": label.strip(), "available": option["available"]})
    catalog = {"schema": SCHEMA, "race": actual_race, "complete": True,
               "observed_at": value["observed_at"], "evidence": sources, "options": result}
    if "expires_at" in value:
        catalog["expires_at"] = value["expires_at"]
    if source is not None:
        catalog["source"] = deepcopy(source)
    return catalog


def catalog_digest(catalog):
    """与每日筛选交接使用同一规范 JSON 摘要，目录副本的缩进不影响身份。"""
    return hashlib.sha256(json.dumps(catalog, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def load_catalog(race, source=None, *, now=None):
    """只读指定或默认目录，并核对原帧摘要；不存在时不创建文件。"""
    if race not in ("moonlight", "jupiter"):
        raise DifficultyCatalogError("daily_race: 请先选择赛事")
    path = Path(source) if source is not None else CATALOG_DIR / (race + ".json")
    try:
        catalog = validate_catalog(json.loads(path.read_text(encoding="utf-8")), race=race, now=now)
        if source is None and ("expires_at" not in catalog or "source" not in catalog):
            raise DifficultyCatalogError("daily_race: 发布目录缺少有效期或设备来源，请重新取证")
        for record in catalog.get("source", {}).get("records", []):
            record_path = Path(record["path"])
            if not record_path.is_absolute():
                record_path = path.parent / record_path
            if hashlib.sha256(record_path.read_bytes()).hexdigest() != record["sha256"]:
                raise DifficultyCatalogError("daily_race: 目录来源文件摘要不符")
        for item in catalog["evidence"]:
            frame = Path(item["frame"])
            if not frame.is_absolute():
                frame = path.parent / frame
            if hashlib.sha256(frame.read_bytes()).hexdigest() != item["sha256"]:
                raise DifficultyCatalogError("daily_race: 难度目录原帧摘要不符")
        return catalog
    except DifficultyCatalogError:
        raise
    except (OSError, ValueError) as exc:
        raise DifficultyCatalogError("daily_race: 难度目录待取证或来源不可读") from exc


def publish(race, source_dir, *, stamp=None, now=None):
    """把一份校验通过的采集产物发布成 load_catalog 可读的生产目录。

    产物拷进 CATALOG_DIR/<stamp>/，帧与来源改写成 "<stamp>/..."——相对路径由
    load_catalog 按目录JSON所在处解析，因此 <race>.json 落在 CATALOG_DIR 根，
    默认读取与换戳刷新共用同一原子替换点。时刻仅供回放已归档的旧产物。
    """
    source_dir = Path(source_dir)
    raw = json.loads((source_dir / "catalog.json").read_text(encoding="utf-8"))
    catalog = validate_catalog(raw, race=race, now=now)
    if stamp is None:
        stamp = datetime.fromisoformat(catalog["observed_at"]).astimezone(
            timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M")
    elif type(stamp) is not str or not re.fullmatch("[0-9A-Za-z-]+", stamp):
        raise DifficultyCatalogError("daily_race: 发布目录名只能为字母、数字与连字符")
    if "source" not in catalog:
        raise DifficultyCatalogError("daily_race: 发布目录需要设备来源")
    target = CATALOG_DIR / stamp
    target.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source_dir / "live", target / "live", dirs_exist_ok=True)
    for name in ("review.json", "device.json", "catalog.json"):
        shutil.copyfile(source_dir / name, target / name)
    prefix = stamp + "/"
    catalog["evidence"] = [{"frame": prefix + item["frame"], "sha256": item["sha256"]}
                           for item in catalog["evidence"]]
    catalog["source"]["records"] = [{"path": prefix + record["path"], "sha256": record["sha256"]}
                                    for record in catalog["source"]["records"]]
    published = CATALOG_DIR / (race + ".json")
    stage = CATALOG_DIR / (race + ".pending.json")
    stage.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(stage, published)
    catalog = load_catalog(race, source=published, now=now)
    return {"status": "published", "race": race, "stamp": stamp, "evidence": str(target),
            "catalog": str(published), "catalog_sha256": catalog_digest(catalog)}


def require_available(catalog, difficulty, *, now=None):
    catalog = validate_catalog(catalog, now=now)
    identity = normalize_difficulty(difficulty)
    option = next((item for item in catalog["options"] if item["id"] == identity), None)
    if option is None or not option["available"]:
        raise DifficultyCatalogError("daily_race.difficulty: 请从实际可用难度中选择；不会自动替换")
    return dict(option)


def catalog_payload(race, source=None):
    """公开摘要不暴露本地证据路径；读取失败明确返回待取证。"""
    try:
        catalog = load_catalog(race, source)
        return {"status": "observed", "race": race, "complete": True,
                "observed_at": catalog["observed_at"], "options": catalog["options"],
                "expires_at": catalog.get("expires_at"),
                "reason": "选项已取证；执行前仍须核实当前设备和难度可用状态"}
    except DifficultyCatalogError as exc:
        return {"status": "unavailable", "race": race, "complete": False,
                "options": [], "reason": str(exc)}
