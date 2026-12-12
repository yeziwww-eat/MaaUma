"""C11/C12 只读发布检查：不导入业务模块、不创建包、不写配置或报告。
路径和类别足够定位问题；绝不输出匹配原文，避免审计日志再次泄露凭据。
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import sys

# docs/ 已回到工作区：示例配置作常量既供 permitted() 放行，也进 CORE 强硬要求，
# 免得 README §4 的 Copy-Item 步骤与 §文档索引再指向不存在的文件。
DEVICE_EXAMPLE = "docs/device-config-prepare-20261207/device-config.example.json"
CORE = (
    "README.md", "tools/device.py", "tools/device_config.py",
    "tools/power.py", "tools/shop_catalog_definitions.py",
    "tools/webui/scheduler.py", "tools/webui/server.py",
    "tools/webui/index.html", "tools/webui/launcher.py",
    "MaaUma/assets/agent/main.py", "MaaUma/assets/interface.json",
    "MaaUma/assets/resource/default_pipeline.json",
    DEVICE_EXAMPLE,
)
PRIVATE_PARTS = {
    ".git", ".dsh-presets", "_debug", "_shots", "_research", "_refill_selfcheck",
    "state", "logs", "screenshots", ".tmp_test", "__pycache__",
    "py_libs", "wheelhouse", ".venv", "venv", "node_modules", "site-packages",
}
LOCAL_CONFIG_NAMES = ("device.local.json", "config.local.json", "scheduler.json")
DATABASE_SUFFIXES = tuple(
    suffix + sidecar
    for suffix in (".db", ".sqlite", ".sqlite3")
    for sidecar in ("", "-journal", "-shm", "-wal")
)
RELEASE_SUPPORT_FILES = {
    "INSTALL.md", "PORTABLE.md", "THIRD_PARTY.md", "device-local.example.json",
    "requirements-observed.txt", "scheduler.example.json",
}
TEXT_SUFFIXES = {".py", ".cjs", ".js", ".mjs", ".html", ".json", ".md", ".txt", ".bat", ".vbs"}
MAX_BYTES = 32 * 1024 * 1024
PIPELINE_PREFIX = "MaaUma/assets/resource/pipeline/"
IMAGE_PREFIX = "MaaUma/assets/resource/image/"
RESOURCE_PREFIX = "MaaUma/assets/resource/"
OCR_ASSETS = ("model/ocr/det.onnx", "model/ocr/rec.onnx", "model/ocr/keys.txt")
RULES = (
    ("private-key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("credential-assignment", re.compile(
        r"""(?i)["']?(?:password|passwd|api[_-]?key|access[_-]?token|secret|webhook_url)["']?\s*[:=]\s*["'][^"'\s]{6,}["']""")),
    ("credential-url", re.compile(r"(?i)https?://[^\s/'\"]+:[^\s/'\"]+@")),
    ("token-literal", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|AKIA[A-Z0-9]{16})\b")),
    # 分段拼接只改源码写法：拼接结果与原单段字面量逐字节相同，且不再让本规则命中自身源码。
    ("personal-or-machine-path", re.compile(r"(?i)(?:[a-z]:[\\/](?:Users|MuMu|工作区|新建文件夹)|/" r"Users/|/home/" r"[^/\s]+/)")),
    ("private-evidence-reference", re.compile(r"(?i)(?:_research|_shots|_debug|py_libs)[/\\]")),
)
BLOCK_CATEGORIES = {
    "private-key", "credential-assignment", "credential-url", "token-literal",
    "personal-or-machine-path",
}


class Unsafe(ValueError):
    pass


def relpath(value):
    # Windows 别名、ADS、盘符和遍历在所有平台均拒绝，不能依赖当前系统解析。
    if not isinstance(value, str) or not value or len(value) > 400:
        raise Unsafe("invalid-path")
    if any(ord(c) < 32 for c in value) or any(c in value for c in "\\:*?<>|\""):
        raise Unsafe("invalid-path")
    parts = value.split("/")
    if value.startswith("/") or any(p in ("", ".", "..") or p.endswith((" ", ".")) for p in parts):
        raise Unsafe("invalid-path")
    for p in parts:
        if re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", p):
            raise Unsafe("invalid-path")
    return PurePosixPath(value)


def permitted(value):
    p = relpath(value)
    low = [x.casefold() for x in p.parts]
    if any(x in PRIVATE_PARTS for x in low):
        return False
    if any(x.startswith(("tmp", "story-live-test-")) for x in low):
        return False
    name = low[-1]
    if any(name == local or name.startswith(local + ".") for local in LOCAL_CONFIG_NAMES):
        return False
    if name.endswith(DATABASE_SUFFIXES) or p.suffix.casefold() in {
        ".bak", ".log", ".jsonl", ".pyc", ".zip", ".whl",
    }:
        return False
    if value in {"README.md", ".gitignore", "启动控制台.bat", "启动控制台.vbs",
                 "停止控制台.bat", "LICENSE", "THIRD_PARTY.md", DEVICE_EXAMPLE}:
        return True
    if p.parts[0] == "docs":
        # 二层是常驻文档；三层是单批次实机证据目录（docs/<批次>/），md 正文连同
        # 截图、日志样本和录屏一起走。只开这一层批次目录，不放开任意深度。
        if len(p.parts) == 2:
            return p.suffix == ".md"
        return len(p.parts) == 3 and p.suffix in {".md", ".txt", ".png", ".mp4"}
    if p.parts[0] == "tools":
        if len(p.parts) == 2:
            # tools/ 根只放源码；两份根级 JSON 是与源码同批审阅的数据登记，
            # 按固定名点名，不开整类 .json，免得临时导出混进来也算已审。
            return p.suffix in {".py", ".js", ".cjs", ".mjs"} or (
                p.suffix == ".json"
                and (p.name.startswith("shop_catalog")
                     or p.name == "story_character_protection_registry.json"))
        if p.parts[1] in {"nav", "webui"}:
            # .ico：/favicon.ico 是浏览器无条件来取的东西，网页静态资源跟着页面一起发，
            # 免掉控制台里那条与页面无关的 404（服务端只认这个文件名，不做目录列举）。
            if p.suffix in {".py", ".js", ".cjs", ".mjs", ".html", ".css", ".ico"}:
                return True
            # 上游 MIT 许可证原文随 vendor 分发；只认 LICENSE*/NOTICE* 前缀，不开整类 .txt。
            return (p.parts[2:3] == ("vendor",) and p.name.startswith(("LICENSE", "NOTICE"))
                    and p.suffix in {".txt", ".md"})
        if p.parts[1] == "release":
            # 整层都是发布侧材料：脚本、支持文档和 manifest 快照之外，还有检查器
            # 回执（json/txt）与人工报告。只认这几种后缀，图片等仍挡在外面。
            if len(p.parts) != 3:
                return False
            return (p.suffix in {".py", ".json", ".txt"} or p.name in RELEASE_SUPPORT_FILES
                    or p.name == "REPORT.md")
    if p.parts[:2] == ("MaaUma", "docs"):
        # 随包文档只放 md；与下面的 assets 分支分开点名，不借道别的后缀规则。
        return len(p.parts) == 3 and p.suffix == ".md"
    if p.parts[:3] == ("MaaUma", "assets", "agent"):
        return p.suffix in {".py", ".md"}
    if value == "MaaUma/assets/interface.json":
        return True
    if p.parts[:3] == ("MaaUma", "assets", "resource"):
        return p.suffix in {".json", ".png", ".onnx", ".txt"}
    if p.parts[:3] == ("MaaUma", "assets", "templates"):
        # 模板目录的素材来源声明；json/png 之外只放行 SOURCE.md，避免模板库混进杂项文本。
        return p.suffix in {".json", ".png"} or p.name == "SOURCE.md"
    return False


def no_links(path):
    # Junction 同样能跳到外部；逐祖先 lstat，不仅检查最后一层 symlink。
    for part in reversed((path, *path.parents)):
        s = part.lstat()
        if stat.S_ISLNK(s.st_mode) or getattr(s, "st_file_attributes", 0) & 0x400:
            raise Unsafe("link-or-reparse")


def safe_read(root, name):
    relpath(name)
    path = root.joinpath(*name.split("/"))
    no_links(path)
    s = path.lstat()
    if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:
        raise Unsafe("nonregular-or-hardlink")
    if s.st_size > MAX_BYTES:
        raise Unsafe("oversized-file")
    with path.open("rb") as handle:
        before = os.fstat(handle.fileno())
        if (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns) != (
            before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns
        ):
            raise Unsafe("changed-during-read")
        data = handle.read(MAX_BYTES + 1)
        after = os.fstat(handle.fileno())
    no_links(path)
    end = path.lstat()
    signature = lambda x: (x.st_dev, x.st_ino, x.st_size, x.st_mtime_ns, x.st_nlink)
    if len(data) > MAX_BYTES or signature(s) != signature(after) or signature(s) != signature(end):
        raise Unsafe("changed-during-read")
    return data


def decode(data):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def findings(name, data):
    out = []
    for line, text in enumerate(decode(data).splitlines(), 1):
        for category, pattern in RULES:
            if pattern.search(text):
                out.append({"path": name, "category": category, "line": line})
    return out


def classify_rejection_rules(name, data, raw_findings):
    """Attach evidence to this exact rejection rule; never suppress findings."""
    if name != "tools/release/check.py":
        return []
    source = decode(data)
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    pattern = dict(RULES)["personal-or-machine-path"].pattern
    matched_lines = {f["line"] for f in raw_findings
                     if f["category"] == "personal-or-machine-path"}
    classified = []
    for assignment in tree.body:
        if not (isinstance(assignment, ast.Assign)
                and len(assignment.targets) == 1
                and isinstance(assignment.targets[0], ast.Name)
                and assignment.targets[0].id == "RULES"
                and isinstance(assignment.value, ast.Tuple)):
            continue
        for entry in assignment.value.elts:
            if not (isinstance(entry, ast.Tuple) and len(entry.elts) == 2):
                continue
            category, call = entry.elts
            if not (isinstance(category, ast.Constant)
                    and category.value == "personal-or-machine-path"
                    and isinstance(call, ast.Call) and not call.keywords
                    and len(call.args) == 1 and isinstance(call.args[0], ast.Constant)
                    and call.args[0].value == pattern
                    and isinstance(call.func, ast.Attribute) and call.func.attr == "compile"
                    and isinstance(call.func.value, ast.Name) and call.func.value.id == "re"):
                continue
            # Same-line additional literals/code must not inherit the classification.
            if (entry.lineno != entry.end_lineno or entry.lineno not in matched_lines
                    or source.splitlines()[entry.lineno - 1].strip().rstrip(",")
                    != ast.get_source_segment(source, entry)):
                continue
            classified.append({
                "path": name, "line": entry.lineno,
                "category": "personal-or-machine-path",
                "classification": "required-rejection-rule",
                "evidence": "AST: RULES tuple / personal-or-machine-path / re.compile literal",
                "source_sha256": hashlib.sha256(data).hexdigest(),
                "raw_finding_retained": True, "blocking_unchanged": True,
            })
    return classified


def required_assets(pipelines, selected):
    """推导候选自带管线所需的素材，并报告候选未带的引用目标。

    文本规则看不见缺失的二进制，模板只在 recognition 里以文件名引用，
    OCR 只在节点类型里声明。解析方式与管线检查器一致：模板先按
    resource/image/ 解析，再按 resource/ 解析。按素材路径报告，不按引用点重复。
    """
    issues, reported, templates, ocr = [], set(), {}, False

    def report(path, category):
        if path not in reported:
            reported.add(path)
            issues.append({"path": path, "category": category, "line": 0})

    sites = 0
    for name in sorted(pipelines):
        try:
            data = json.loads(decode(pipelines[name]))
        except (ValueError, UnicodeError):
            report(name, "invalid-pipeline")
            continue
        if not isinstance(data, dict):
            report(name, "invalid-pipeline")
            continue
        for spec in data.values():
            if not isinstance(spec, dict):
                continue
            if isinstance(spec.get("recognition"), str) and spec["recognition"].casefold() == "ocr":
                ocr = True
            raw = spec.get("template")
            if raw is None:
                continue
            if isinstance(raw, str):
                items = [raw]
            elif isinstance(raw, list):
                items = raw
            else:
                report(name, "invalid-template-reference")
                continue
            for item in items:
                if not isinstance(item, str):
                    report(name, "invalid-template-reference")
                    continue
                rel = item.replace("\\", "/")
                while rel.startswith("./"):
                    rel = rel[2:]
                try:
                    relpath(rel)
                except Unsafe:
                    # 不输出原始引用值，避免把个人路径或可疑片段带进回执。
                    report(name, "invalid-template-reference")
                    continue
                sites += 1
                # 引用既可写 resource/image/ 相对名，也可带 image/ 前缀；报告统一到真实位置。
                canonical = rel[len("image/"):] if rel.startswith("image/") else rel
                templates[canonical] = templates.get(canonical, 0) + 1
                if not any(p in selected for p in (IMAGE_PREFIX + rel, RESOURCE_PREFIX + rel)):
                    report(IMAGE_PREFIX + canonical, "required-asset-not-allowed")
    if ocr:
        for rel in OCR_ASSETS:
            if RESOURCE_PREFIX + rel not in selected:
                report(RESOURCE_PREFIX + rel, "required-ocr-asset-not-allowed")
    summary = {
        "pipelines": sorted(pipelines),
        "template_reference_sites": sites,
        "required_images": sorted(templates),
        "ocr_required": ocr,
    }
    return issues, summary


def source_paths(root):
    # Recurse supported source packages, but never audit/evidence directories.
    # Release root scripts are source; its dated audit subdirectories are not.
    out = set()
    def unreadable(error):
        raise Unsafe("source-inventory-unreadable") from None

    for base in ("tools", "MaaUma/assets/agent"):
        start = root / base
        if not start.exists():
            continue
        no_links(start)
        for directory, dirs, files in os.walk(start, followlinks=False, onerror=unreadable):
            current = Path(directory)
            no_links(current)
            rel = current.relative_to(root)
            if rel.as_posix() == "tools":
                dirs[:] = [d for d in dirs if d in {"nav", "webui", "release"}]
            elif rel.as_posix() == "tools/release":
                dirs[:] = []
            else:
                dirs[:] = [d for d in dirs if d.casefold() not in PRIVATE_PARTS
                           and not d.casefold().startswith(("tmp", "story-live-test-"))]
            # Refuse a link before os.walk can silently skip it.
            for directory_name in dirs:
                no_links(current / directory_name)
            for f in files:
                if Path(f).suffix in {".py", ".js", ".cjs", ".mjs", ".html", ".css"}:
                    out.add((rel / f).as_posix())
    return out


def check(root, manifest_name="tools/release/manifest.json"):
    root = Path(os.path.abspath(root))
    no_links(root)
    manifest_data = safe_read(root, manifest_name)
    try:
        manifest = json.loads(decode(manifest_data))
    except (ValueError, UnicodeError):
        raise Unsafe("invalid-manifest") from None
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise Unsafe("invalid-manifest")
    allow = manifest.get("allow")
    if not isinstance(allow, list) or len(allow) > 10000:
        raise Unsafe("invalid-allowlist")
    seen = set()
    for name in allow:
        relpath(name)
        if name.casefold() in seen:
            raise Unsafe("duplicate-or-case-alias")
        seen.add(name.casefold())
        if not permitted(name):
            raise Unsafe("forbidden-allowlist-entry")
    selected = set(allow)
    reviewed = manifest.get("reviewed_sources", {})
    if (not isinstance(reviewed, dict) or any(
            name not in selected or not isinstance(digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            for name, digest in reviewed.items())):
        raise Unsafe("invalid-reviewed-sources")
    required = set(CORE) | source_paths(root)
    missing = sorted(required - selected)
    issues = [{"path": p, "category": "required-source-not-allowed", "line": 0} for p in missing]
    records = []
    classifications = []
    excluded = []
    pipeline_sources = {}
    for name in allow:
        try:
            data = safe_read(root, name)
            if name.startswith(PIPELINE_PREFIX) and name.endswith(".json"):
                pipeline_sources[name] = data
            if name in reviewed and hashlib.sha256(data).hexdigest() != reviewed[name]:
                issues.append({"path": name, "category": "reviewed-source-changed", "line": 0})
            suffix = PurePosixPath(name).suffix
            if suffix == ".png":
                if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
                    raise Unsafe("invalid-png-header")
                w, h = struct.unpack(">II", data[16:24])
                # 上限只用于拦“整帧/超大图”，不是“适合 NCC 的尺寸”。要留的余量来自
                # 钉死的判定裁剪：daily_normal_layout 的目录带是全宽 720x413 = 297,360 px，
                # 仍不到 720x1280 整帧(921,600)的三分之一，且裁剪几何被 sha 钉住不能缩。
                # docs/ 下的证据截图是控制台整窗抓的（1440x900 = 1,296,000 px），本就是
                # 整帧，按模板上限会全被拒；只给这一档放宽，模板仍走 1024/320000。
                ceiling, area = (1920, 2200000) if name.startswith("docs/") else (1024, 320000)
                if not w or not h or max(w, h) > ceiling or w * h > area:
                    raise Unsafe("full-frame-or-oversized-image")
            if suffix in TEXT_SUFFIXES or name == ".gitignore":
                raw_findings = findings(name, data)
                issues.extend(raw_findings)
                classifications.extend(classify_rejection_rules(name, data, raw_findings))
            if suffix == ".py":
                try:
                    ast.parse(decode(data), filename="<candidate>")
                except SyntaxError as error:
                    issues.append({"path": name, "category": "python-syntax", "line": error.lineno or 0})
            records.append({"path": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        except (OSError, UnicodeError, Unsafe) as error:
            category = str(error) if isinstance(error, Unsafe) else type(error).__name__
            issues.append({"path": name, "category": category, "line": 0})
            excluded.append(name)
    # 只读敏感扫描：不保存个人配置内容或摘要，不扫描整份个人日志/截图。
    private_checks = []
    for name in ("tools/webui/scheduler.json", "tools/webui/scheduler.json.bak"):
        if (root / name).exists():
            try:
                private_checks.extend(findings(name, safe_read(root, name)))
            except (OSError, UnicodeError, Unsafe):
                private_checks.append({"path": name, "category": "private-scan-unverified", "line": 0})
    asset_issues, asset_summary = required_assets(pipeline_sources, selected)
    issues.extend(asset_issues)
    blocking = [i for i in issues if i["category"] != "private-evidence-reference"]
    digest = hashlib.sha256(json.dumps(records, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return {
        "schema_version": 1,
        "manifest_sha256": hashlib.sha256(manifest_data).hexdigest(),
        "candidate_digest": digest,
        "candidate_files": records,
        "candidate_count": len(records),
        "rejected_candidates": excluded,
        "findings": issues,
        "finding_classifications": classifications,
        "required_assets": asset_summary,
        "private_scan_findings": private_checks,
        "structural_and_content_check_passed": not blocking,
        "release_ready": False,
        "unverified": [
            "git-history", "67-item-device-E2E", "clean-install-and-startup",
            "template-and-model-distribution-rights", "project-license-user-choice",
            "runtime-local-device-config-migration",
        ],
        "limits": [
            "Heuristic text scan is not proof of absence of secrets.",
            "PNG size checks do not establish privacy or redistribution rights.",
            "Static evidence references include documentation and optional branches.",
            "Read consistency checks are not a hostile concurrent-filesystem sandbox.",
            "Required assets are derived from shipped pipeline files only; script and descriptor references are out of scope.",
            "No package was created; no business modules were imported.",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).absolute().parents[2])
    parser.add_argument("--manifest", default="tools/release/manifest.json")
    args = parser.parse_args()
    try:
        result = check(args.root, args.manifest)
    except (Unsafe, OSError, ValueError, UnicodeError):
        # 非法路径本身也可能包含秘密，不把参数或异常正文回显到日志。
        print(json.dumps({"release_ready": False, "error": "unsafe-or-unreadable-input"}))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["structural_and_content_check_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
