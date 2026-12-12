"""只读历史目录审计。结构一致不等于SKU完整、当前库存或付款许可。"""
import argparse
from copy import deepcopy
from datetime import datetime, timezone
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re
import unicodedata

SHOPS = ("friend", "trainer", "clover", "rainbow", "gold", "silver")
HEX = re.compile(r"[0-9a-f]{64}")

def title_key(value):
    return "".join(unicodedata.normalize("NFKC", value or "").split())

def source_row(shop, source):
    ref = source.get("row_ref")
    if ref is None:
        ref = f"{shop}/{source.get('frame_index')}/{source.get('row_index')}"
    return dict(row_ref=ref, sha256=source.get("sha256", source.get("frame_sha256")),
                frame=source.get("frame"))

def baseline_rows(shop, data):
    rows = []
    for group, key in (("grouped", "items"),
                       ("pending", "pending_rows" if "pending_rows" in data else "pending"),
                       ("excluded", "excluded_rows" if "excluded_rows" in data else "excluded")):
        for item in data.get(key, []):
            sources = [item["source"]] if "source" in item else item.get("sources", [])
            for source in sources:
                rows.append(dict(source_row(shop, source), classification=group))
    return rows

def validate_resolutions(manifest, display, baselines, originals, evidence, verify_frame):
    """只接受原行→固定补读条目→同店SKU的完整链；重复/错配整批拒绝。"""
    from shop_catalog_rows import read_catalog_rows
    if manifest.get("schema") != "shop_row_resolutions/1" or not isinstance(manifest.get("rows"), list):
        raise ValueError("resolution schema")
    accepted, seen = [], set()
    for resolution in manifest["rows"]:
        shop, ref = resolution["shop"], resolution["row_ref"]
        if shop not in SHOPS or ref in seen:
            raise ValueError("resolution duplicate or shop")
        seen.add(ref)
        match = re.fullmatch(re.escape(shop) + r"/([0-9]+)/([0-9]+)", ref)
        if not match:
            raise ValueError("resolution cross shop")
        fi, ri = map(int, match.groups())
        baseline = [r for r in baseline_rows(shop, baselines[shop]) if r["row_ref"] == ref]
        if len(baseline) != 1 or baseline[0]["classification"] != "pending":
            raise ValueError("resolution original pending row")
        baseline = baseline[0]
        if (baseline["sha256"] != resolution["original_sha256"]
                or verify_frame(baseline["frame"], baseline["sha256"]) is not True):
            raise ValueError("resolution original SHA")
        original = originals[shop][fi]
        raw = original["report"]["rows"][ri]
        if original["sha256"] != baseline["sha256"] or original["frame"] != baseline["frame"]:
            raise ValueError("resolution original frame")
        source = resolution["evidence"]
        package = evidence[source["path"]]
        if package["sha256"] != source["sha256"] or type(source["row_index"]) is not int or source["row_index"] < 0:
            raise ValueError("resolution evidence SHA/index")
        reread = package["document"]["rows"][source["row_index"]]
        origin = reread["original"]
        if (reread["row_ref"] != ref or reread["frame_sha256"] != baseline["sha256"]
                or reread.get("status") != "read" or origin["shop"] != shop
                or origin["frame_index"] != fi or origin["row_index"] != ri
                or origin["frame"] != baseline["frame"] or origin["frame_sha256"] != baseline["sha256"]
                or origin["raw"] != raw or source["roi"] != reread["roi"]):
            raise ValueError("resolution evidence identity")
        x,y,w,h = reread["roi"]
        names = reread["new_name_blocks"]
        if not names or not (0 <= x < x+w <= 720 and 0 <= y < y+h <= 1280):
            raise ValueError("resolution ROI")
        for block in names:
            bx,by,bw,bh = block["box"]
            if (block["score"] < .9 or bw <= 0 or bh <= 0
                    or not (x <= bx < bx+bw <= x+w and y <= by < by+bh <= y+h)):
                raise ValueError("resolution title confidence/ROI")
        parsed = read_catalog_rows([*names, raw["anchor_block"],
                                    *raw["price_blocks"], *raw["limit_blocks"]]).rows
        if len(parsed) != 1 or not parsed[0].title_verified or not parsed[0].price_verified:
            raise ValueError("resolution reparse")
        parsed = parsed[0]
        items = display["shops"][shop]["items"]
        targets = [i for i in items if i["id"] == resolution["sku"]]
        same_title = [i for i in items if title_key(i["title"]) == title_key(parsed.title_text)]
        if (len(targets) != 1 or same_title != targets or parsed.limit_kind == "unknown"
                or title_key(resolution["title"]) != title_key(parsed.title_text)):
            raise ValueError("resolution SKU/title")
        accepted.append(deepcopy(resolution))
    return accepted

def audit_catalog(display, candidates, baselines, coverage=None, verify_frame=None, resolutions=()):
    """注入数据/可选只读哈希验证器；不读取设备、不更改源、不签发complete或付款。"""
    coverage = coverage or {}
    result = dict(schema="shop_catalog_audit/1", can_submit=False, catalog_complete=False,
                  shops={}, errors=[])
    for name, mapping in (("display", display.get("shops", {})),
                          ("candidates", candidates.get("shops", {})), ("baseline", baselines)):
        if set(mapping) != set(SHOPS):
            result["errors"].append(f"{name}:six_shop_keys_mismatch")
    pending = candidates.get("remaining_pending_rows")
    if not isinstance(pending, list):
        result["errors"].append("remaining_pending_rows:unknown_schema")
        pending = []
    for shop in SHOPS:
        errors = []
        base = baselines.get(shop, {})
        rows = baseline_rows(shop, base)
        index = {}
        expected = set()
        for frame in base.get("frames", []):
            fi, count = frame.get("frame_index"), frame.get("row_count")
            if type(fi) is int and type(count) is int and count >= 0:
                expected.update(f"{shop}/{fi}/{ri}" for ri in range(count))
            else:
                errors.append("frame_row_count_unknown")
        frame_hashes = {frame.get("frame_index"): frame.get("sha256")
                        for frame in base.get("frames", [])}
        for row in rows:
            ref = row["row_ref"]
            match = re.fullmatch(re.escape(shop) + r"/([0-9]+)/([0-9]+)", ref)
            if not match:
                errors.append(f"cross_shop_or_invalid_ref:{ref}")
            if ref in index:
                errors.append(f"duplicate_row:{ref}")
            index[ref] = row
            digest = row["sha256"]
            if not isinstance(digest, str) or not HEX.fullmatch(digest):
                errors.append(f"missing_row_sha:{ref}")
            if match and frame_hashes.get(int(match[1])) != digest:
                errors.append(f"row_frame_sha_mismatch:{ref}")
            if verify_frame is not None and verify_frame(row["frame"], digest) is not True:
                errors.append(f"frame_hash_unverified:{ref}")
        if set(index) != expected or not expected:
            errors.append("row_partition_not_conserved")
        unresolved, seen = [], set()
        for item in pending:
            original = item.get("original", {})
            ref = item.get("row_ref", "")
            if original.get("shop") != shop and not ref.startswith(shop + "/"):
                continue
            digest = original.get("frame_sha256")
            if original.get("shop") != shop or not ref.startswith(shop + "/"):
                errors.append(f"pending_cross_shop:{ref}")
            if ref in seen:
                errors.append(f"duplicate_pending:{ref}")
            seen.add(ref)
            original_row = index.get(ref)
            if original_row is None or original_row["sha256"] != digest:
                errors.append(f"pending_origin_mismatch:{ref}")
            if original_row and original.get("frame") != original_row["frame"]:
                errors.append(f"pending_frame_mismatch:{ref}")
            unresolved.append(dict(row_ref=ref, sha256=digest, frame=original.get("frame"),
                                   status=item.get("status", "unknown")))
        # 老补读记录只给row_ref/title时，不能据此注销原SHA绑定的待补身份。
        transition_unknown = [dict(row_ref=r["row_ref"], sha256=r["sha256"], frame=r["frame"],
                                   reason="historical_resolution_binding_not_adapted")
                              for r in rows if r["classification"] == "pending"
                              and r["row_ref"] not in seen]
        resolved = [deepcopy(r) for r in resolutions if r["shop"] == shop]
        resolved_refs = {r["row_ref"] for r in resolved}
        unresolved = [r for r in unresolved if r["row_ref"] not in resolved_refs]
        transition_unknown = [r for r in transition_unknown if r["row_ref"] not in resolved_refs]
        catalog = display.get("shops", {}).get(shop, {})
        items = catalog.get("items", [])
        ids = Counter(x.get("id") for x in items)
        errors.extend(f"duplicate_or_missing_sku:{sku}" for sku, n in ids.items()
                      if n != 1 or not isinstance(sku, str) or not sku)
        by_title = {}
        for item in items:
            by_title.setdefault(title_key(item.get("title")), []).append(item)
        candidate_items = candidates.get("shops", {}).get(shop, [])
        identity_unknown = []
        for pos, item in enumerate(candidate_items):
            matches = by_title.get(title_key(item.get("title")), [])
            if len(matches) != 1:
                identity_unknown.append(dict(candidate_index=pos, title=item.get("title"),
                                             reason="no_unique_display_sku"))
        missing_units = [x.get("id") for x in items
                         if type(x.get("quantity_per_unit")) is not int or x["quantity_per_unit"] <= 0]
        history_missing = [x.get("id") for x in items if not any(
            o.get("price_verified") is True and type(o.get("unit_price")) is int
            and o["unit_price"] > 0 for o in x.get("historical_observations", []))]
        traversal = coverage.get(shop, dict(status="unknown"))
        gaps = ["current_stock_unknown", "execution_period_unknown",
                "execution_currency_unknown", "sku_completeness_unproven"]
        if traversal.get("status") != "historical_reported":
            gaps.append("continuous_traversal_unknown")
        if unresolved: gaps.append("original_rows_unresolved")
        if transition_unknown: gaps.append("historical_resolution_binding_unknown")
        if identity_unknown: gaps.append("candidate_sku_mapping_unknown")
        if missing_units: gaps.append("quantity_per_unit_unknown")
        if errors: gaps.append("source_integrity_failed")
        result["shops"][shop] = dict(
            original_rows=len(rows), classification_counts=dict(Counter(r["classification"] for r in rows)),
            row_partition_verified=not errors, original_rows_with_sha=rows,
            unresolved_rows=unresolved, historical_resolution_binding_unknown=transition_unknown,
            resolved_rows=resolved,
            candidate_count=len(candidate_items),
            display_item_count=len(items), candidate_identity_unknown=identity_unknown,
            missing_quantity_per_unit=missing_units, missing_historical_price=history_missing,
            traversal=traversal, current_stock="unknown", period="unknown", currency="unknown",
            gaps=gaps, errors=errors, catalog_complete=False, can_submit=False)
    return result

def bind_original_frames(baselines, originals):
    """旧A只有frame_ref，从原始逐帧报告补行数；不从待检分类反推总数。"""
    bound = deepcopy(baselines)
    errors = []
    for shop, data in bound.items():
        for frame in data.get("frames", []):
            fi = frame.get("frame_index")
            if fi is None:
                match = re.fullmatch(re.escape(shop) + r"/([0-9]+)", frame.get("frame_ref", ""))
                fi = int(match[1]) if match else None
            source = originals.get(shop, [])
            if type(fi) is not int or not 0 <= fi < len(source):
                errors.append(f"original_frame_unknown:{shop}:{fi}")
                continue
            raw = source[fi]
            raw_rows = raw.get("report", {}).get("rows")
            if (not isinstance(raw_rows, list) or frame.get("sha256") != raw.get("sha256")
                    or frame.get("frame") != raw.get("frame")
                    or "row_count" in frame and frame["row_count"] != len(raw_rows)):
                errors.append(f"original_frame_mismatch:{shop}:{fi}")
                continue
            frame.update(frame_index=fi, row_count=len(raw_rows))
    return bound, errors

def audit_workspace(root):
    root = Path(root).resolve()
    loaded, frame_cache = {}, {}
    def load(relative):
        path = root / relative
        raw = path.read_bytes()
        loaded[str(path)] = sha256(raw).hexdigest()
        return json.loads(raw)
    prefix = "_research/feature-evidence/"
    candidates = load(prefix + "live375/six-shop-candidates.json")
    display = load("tools/shop_catalog_data.json")
    baselines = {}
    for name in ("catalog_a", "catalog_b"):
        baselines.update(load(prefix + f"live367/{name}/catalog.json")["shops"])
    originals = load(prefix + "live347/full-candidate-rows.json")
    baselines, binding_errors = bind_original_frames(baselines, originals)
    coverage = {}
    tail = load(prefix + "live347/final-validation.json")
    for shop in SHOPS:
        coverage[shop] = dict(status="unknown", endpoint_observation=
            tail.get("shops", {}).get(shop, {}).get("end_observation", "unknown"),
            source=prefix + "live347/final-validation.json",
            note="文本滚动不变只证明历史终点观察，不证明连续覆盖或锁卡SKU")
    for shop, number in (("rainbow", 373), ("gold", 374), ("silver", 375)):
        relative = prefix + f"live{number}/final-validation.json"
        evidence = load(relative)
        links = evidence.get("links", [])
        claimed = (evidence.get(f"{shop}_source_traversal_complete") is True
                   or shop == "rainbow" and evidence.get("all_links_independently_recomputed") == len(links) > 0)
        coverage[shop] = dict(
            status="historical_reported" if claimed and links and all(
                x.get("verified") is True for x in links) else "unknown",
            source=relative, links=len(links), current_verified=False,
            note="仅引用历史侧证；未在本审计重新证明像素位移、首尾或当前目录")
    def verify(path, digest):
        if not path or not isinstance(digest, str):
            return False
        if path not in frame_cache:
            try:
                raw = Path(path).read_bytes()
                frame_cache[path] = sha256(raw).hexdigest()
                loaded[path] = frame_cache[path]
            except OSError:
                frame_cache[path] = None
        return frame_cache[path] == digest
    manifest = load("tools/shop_catalog_resolutions.json")
    evidence = {}
    for resolution in manifest.get("rows", []):
        relative = resolution["evidence"]["path"]
        if relative not in evidence:
            document = load(relative)
            evidence[relative] = dict(document=document,sha256=loaded[str(root / relative)])
    resolutions = validate_resolutions(manifest,display,baselines,originals,evidence,verify)
    report = audit_catalog(display, candidates, baselines, coverage, verify, resolutions)
    report["errors"].extend(binding_errors)
    candidate_path = str(root / (prefix + "live375/six-shop-candidates.json"))
    if display.get("source_sha256") != loaded[candidate_path]:
        report["errors"].append("display_candidate_source_sha_mismatch")
    def metadata(path):
        info = Path(path).stat()
        return dict(size=info.st_size, mtime_ns=info.st_mtime_ns)
    report["source_stats"] = {path: metadata(path) for path in loaded}
    # 元数据捕获后重核内容和元数据，防止给变化后的源绑定旧哈希。
    for path, digest in loaded.items():
        try:
            unchanged = (sha256(Path(path).read_bytes()).hexdigest() == digest
                         and metadata(path) == report["source_stats"][path])
        except OSError:
            unchanged = False
        if not unchanged:
            report["errors"].append("source_changed:" + path)
    report["generated_at"] = datetime.now(timezone.utc).isoformat()
    report["source_updated_at"] = datetime.fromtimestamp(max(
        value["mtime_ns"] for value in report["source_stats"].values()) / 1_000_000_000,
        timezone.utc).isoformat()
    report["source_time_kind"] = "file_mtime"
    report["source_fingerprints"] = loaded
    report["verified_frame_files"] = len(frame_cache)
    return report

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = audit_workspace(args.root)
    # exclusive create：不覆盖任何历史报告。
    with args.output.open("x", encoding="utf8") as output:
        json.dump(report, output, ensure_ascii=False, indent=2)
        output.write("\n")
    print(json.dumps({shop: dict(rows=r["original_rows"], pending=len(r["unresolved_rows"]),
        mapping_unknown=len(r["candidate_identity_unknown"]), traversal=r["traversal"]["status"],
        errors=r["errors"]) for shop, r in report["shops"].items()}, ensure_ascii=False))
    print(json.dumps(dict(errors=report["errors"], verified_frame_files=report["verified_frame_files"]), ensure_ascii=False))

if __name__ == "__main__":
    main()
