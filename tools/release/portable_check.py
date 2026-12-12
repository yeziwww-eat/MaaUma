"""明确源码清单的隔离发布回归；仅复制纯文本源码到自有临时目录。
不导出分发包，不安装依赖，不复制历史日志、配置、原图或模型。
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

# 独立脚本也支持 -I -S；只从同目录加载已有路径安全检查。
sys.path.insert(0, str(Path(__file__).absolute().parent))
import check

SOURCES = (
    "tools/feature_runtime.py",
    "tools/story_action_submit.py",
    "tools/story_character_route.py",
    "tools/story_driver.py",
    "tools/story_queue.py",
    "tools/story_route.py",
    "tools/story_run.py",
    "tools/story_settings.py",
    "tools/story_submit.py",
    "tools/release/test_portable_protection.py",
)


def run(root, manifest_name="tools/release/manifest.json"):
    root = Path(os.path.abspath(root))
    manifest_data = check.safe_read(root, manifest_name)
    manifest = json.loads(check.decode(manifest_data))
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise check.Unsafe("invalid-manifest")
    allowed = manifest.get("allow")
    if not isinstance(allowed, list):
        raise check.Unsafe("invalid-allowlist")
    seen = set()
    for name in allowed:
        check.relpath(name)
        if name.casefold() in seen or not check.permitted(name):
            raise check.Unsafe("unsafe-allowlist")
        seen.add(name.casefold())
    missing = sorted(set(SOURCES) - set(allowed))
    if missing:
        return dict(profile="story-protection-logic", contract_passed=False,
                    release_ready=False, error="profile-source-not-allowed", missing=missing)
    records, contents = [], {}
    for name in SOURCES:
        data = check.safe_read(root, name)
        contents[name] = data
        records.append(dict(path=name, bytes=len(data), sha256=hashlib.sha256(data).hexdigest()))
    # 不借用现有工作区及依赖目录；-I 忽略 PYTHONPATH，-S 禁止 site 注入。
    with tempfile.TemporaryDirectory(prefix="maa-portable-contract-") as temporary:
        staging = Path(temporary)
        for name, data in contents.items():
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(staging / SOURCES[-1])],
            cwd=staging, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60,
        )
        try:
            tests = json.loads(result.stdout)
        except (ValueError, TypeError):
            tests = {"passed": False, "error": "missing-test-result"}
        # 临时路径不写入持久审计；失败堆栈仍保留文件相对位置。
        diagnostics = result.stderr.replace(str(staging), "<isolated-root>")
        staged_after = sorted(p.relative_to(staging).as_posix() for p in staging.rglob("*") if p.is_file())
    changed = []
    for rec in records:
        try:
            if hashlib.sha256(check.safe_read(root, rec["path"])).hexdigest() != rec["sha256"]:
                changed.append(rec["path"])
        except (OSError, check.Unsafe):
            changed.append(rec["path"])
    passed = (result.returncode == 0 and tests.get("passed") is True
              and tests.get("skipped") == 0 and tests.get("tests_run", 0) > 0
              and not changed and staged_after == sorted(SOURCES))
    return dict(schema_version=1, profile="story-protection-logic",
        contract_passed=passed, release_ready=False,
        returncode=result.returncode, tests=tests, diagnostics=diagnostics,
        manifest_sha256=hashlib.sha256(manifest_data).hexdigest(),
        sources=records, changed_during_run=changed, remaining_staged_files=staged_after,
        isolation=["temporary-source-only", "python-isolated", "no-site-packages", "no-bytecode"],
        limits=["Logical journal fixtures are not game screenshot evidence.",
                "Original historical tests remain unchanged.",
                "This profile does not establish full installation, visual OCR, Git history, licenses or device E2E."])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).absolute().parents[2])
    parser.add_argument("--manifest", default="tools/release/manifest.json")
    args = parser.parse_args()
    try:
        result = run(args.root, args.manifest)
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
        print(json.dumps(dict(contract_passed=False, release_ready=False, error="unsafe-or-failed-isolation")))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["contract_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
