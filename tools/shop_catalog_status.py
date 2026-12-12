"""配置展示用历史审计摘要；未知失效不阻塞商品配置，不提供购买许可。"""
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path

SHOPS = ("friend", "trainer", "clover", "rainbow", "gold", "silver")
REPORT = Path(__file__).with_name("shop_catalog_audit-resolved.json")
GAPS = {
    "current_stock_unknown": "当前库存未核",
    "execution_period_unknown": "刷新周期未核",
    "execution_currency_unknown": "执行币种未核",
    "sku_completeness_unproven": "商品覆盖未完整",
    "continuous_traversal_unknown": "连续目录覆盖未核",
    "original_rows_unresolved": "原商品行待补",
    "historical_resolution_binding_unknown": "旧补读身份绑定待核",
    "candidate_sku_mapping_unknown": "商品ID对应待核",
    "quantity_per_unit_unknown": "每份数量待核",
    "source_integrity_failed": "来源完整性异常",
}

def unknown(reason):
    return {shop: dict(status="unknown", summary="目录审计状态未知", details=reason,
                       generated_at=None, source_updated_at=None, source_time_kind="file_mtime",
                       can_submit=False) for shop in SHOPS}

def summarize_report(report, *, stat_source, catalog_path, catalog_sha, now=None):
    """只核来源文件元数据和当前目录JSON哈希；不是当前商品/库存现场核验。"""
    fallback = unknown("审计报告缺失、失效或来源变化；商品数量配置仍可编辑。")
    try:
        if (report.get("schema") != "shop_catalog_audit/1"
                or report.get("can_submit") is not False
                or report.get("catalog_complete") is not False
                or report.get("errors") != []
                or set(report["shops"]) != set(SHOPS)
                or report.get("source_time_kind") != "file_mtime"):
            return fallback
        moment = now or datetime.now(timezone.utc)
        for field in ("generated_at", "source_updated_at"):
            stamp = datetime.fromisoformat(report[field])
            if stamp.tzinfo is None or stamp.utcoffset() is None or stamp > moment:
                return fallback
        fingerprints, stats = report["source_fingerprints"], report["source_stats"]
        if not stats or set(stats) != set(fingerprints):
            return fallback
        if fingerprints.get(str(catalog_path)) != catalog_sha:
            return fallback
        for path, expected in stats.items():
            if (set(expected) != {"size", "mtime_ns"}
                    or any(type(expected[k]) is not int or expected[k] < 0 for k in expected)
                    or stat_source(path) != expected):
                return fallback
        result = {}
        for shop, row in report["shops"].items():
            if (row.get("can_submit") is not False or row.get("catalog_complete") is not False
                    or row.get("errors") != [] or row.get("row_partition_verified") is not True
                    or not isinstance(row.get("gaps"), list)
                    or not row["gaps"] or any(x not in GAPS for x in row["gaps"])):
                return fallback
            pending = row["unresolved_rows"]
            binding = row["historical_resolution_binding_unknown"]
            if not isinstance(pending, list) or not isinstance(binding, list):
                return fallback
            result[shop] = dict(status="incomplete", summary="目录尚未完整",
                details="；".join(GAPS[x] for x in row["gaps"]),
                pending_rows=len(pending), historical_binding_unknown=len(binding),
                generated_at=report["generated_at"], source_updated_at=report["source_updated_at"],
                source_time_kind="file_mtime", can_submit=False)
        return result
    except (KeyError, TypeError, ValueError, AttributeError, OSError, OverflowError):
        return fallback

def read_catalog_integrity(catalog_path, catalog_bytes, *, report_path=REPORT):
    root = Path(__file__).resolve().parents[1]
    def stat_source(path):
        target = Path(path).resolve()
        if not target.is_relative_to(root):
            raise ValueError("audit source outside workspace")
        info = target.stat()
        return dict(size=info.st_size, mtime_ns=info.st_mtime_ns)
    try:
        report = json.loads(Path(report_path).read_text(encoding="utf8"))
    except (OSError, ValueError, UnicodeError):
        return unknown("审计报告不可用；商品数量配置仍可编辑。")
    return summarize_report(report, stat_source=stat_source,
        catalog_path=Path(catalog_path).resolve(), catalog_sha=sha256(catalog_bytes).hexdigest())
