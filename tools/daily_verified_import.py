"""D8 已验结果只读接线：不同 instance 绝不伪装成同一 CAS 操作。

固定白名单来源；前端不接收路径。单文件侧车原子发布，旧账本/标记不改。
后继批次沿用目标账本身份及 CAS，并绑定只读侧车的摘要。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from datetime import datetime, timezone
import uuid

try:
    from .daily_batch_plan import DailyBatchJournal, STATE_FILENAME, MAX_JOURNAL_BYTES
    from .daily_race_plan import NeedsReview, game_day
except ImportError:
    from daily_batch_plan import DailyBatchJournal, STATE_FILENAME, MAX_JOURNAL_BYTES
    from daily_race_plan import NeedsReview, game_day

ROOT = Path(__file__).resolve().parents[1]
SOURCE_ID = "daily-current-20261207-05"
SESSION_SOURCE_ID = "9f1295a166dc4410bb60e9415429f448"
SOURCE_DIR = "_debug/catalog-navigation/" + SOURCE_ID
EVIDENCE_ROOT = "_debug"
SOURCE_INSTANCE = "c7483cd1b89541dab2eaa2636c5c3837"
SOURCE_OPERATION = "503708a4392b42bea8842363753aa840"
SIDECAR_SUFFIX = ".verified-result.json"
MAX_SIDECAR_BYTES = 600000
# 摘要来自已批准最终报告/原账本；不从待导入的 manifest 自报值建立信任。
SOURCE_HASHES = {
    SOURCE_DIR + "/request.json": "22bdace2d56868c3cdccef2367c7d779522c618f440c43ad91019216b611ae98",
    SOURCE_DIR + "/summary.json": "136651a74bd777d77572cfb7069da3f26ad3394ba2ab5e18b9cc49d15a0c9668",
    SOURCE_DIR + "/stop-analysis.json": "69ed4b7a5bcdf86cd96618db4fbd7b7ed2cf50af0a4ed7f13a5c85114b1ee813",
    "_debug/catalog-navigation/original-settle-20261207-07/summary.json": "14422e3c67219d4ce6317a41bf09b3cba37c91ee12d4f2a56cf8b497ccfec1bf",
    SOURCE_DIR + "/live/daily.json": "4d75a2956db89db284267c76844ed491ff995ec8d3b00ce5acda06938e021285",
    SOURCE_DIR + "/live/daily.json.initialized": "d603e0adafe2efb06fafc75368703129a9fff90d4070f153229cd030924d4db1",
    SOURCE_DIR + "/REPORT.md": "1f0e9d43c8c9bdebe22c42bc7d665f3bfbca53c7116424c726847d0e976131ff",
    SOURCE_DIR + "/repeat-zero-input.json": "dfc93b3090d7c3c9a183808bdb27649b2161dedd7db6418c843fc4ea29760e58",
    SOURCE_DIR + "/live/execution/settle_28950ac561e346bd8de8c27d5b0082ac.png": "3b0e14d445609914676220b80397561fdf748bfce9328fc5a89d9ac5d53e4546",
    SOURCE_DIR + "/live/execution/settle_6c766d088c4249b19198bec35fe3844e.png": "1b8faa6f699ee0ea13cdaa73cdecc253f30316b55f1cadf403a60d9f6ed7121a",
}
SOURCE_LIMIT = 8388608


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def sidecar(path):
    return Path(path).with_name(Path(path).name + SIDECAR_SUFFIX)


def present(path):
    # 悬空链接也视为存在；不能借链接缺失绕过只读屏障。
    return os.path.lexists(path)


def root_relative(path):
    """把凭证里烘焙的路径换成相对 ROOT 的 posix 尾巴。

    凭证记录的是产生时那棵树的绝对路径，交付换盘符或换目录后前缀必然变化；
    两侧统一从树内固定的证据目录起算才可比，也才能再拼回本树 ROOT。
    """
    posix = "/" + Path(path).as_posix().lstrip("/")
    cut = posix.rfind("/" + EVIDENCE_ROOT + "/")
    if cut < 0:
        raise NeedsReview("路径不在证据目录下，无法按 ROOT 归一")
    return posix[cut + 1:]


def checked_bytes(path, limit):
    path = Path(path).absolute()
    for part in (path, *path.parents):
        if part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction()):
            raise NeedsReview("来源或目标含链接，禁止间接读取")
    before = path.stat()
    if not path.is_file() or before.st_size > limit:
        raise NeedsReview("文件类型或大小不符合接入协议")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    after = path.stat()
    signature = lambda stat: (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
    if len(raw) > limit or signature(before) != signature(after):
        raise NeedsReview("文件读取期间变化")
    return raw


def checked_source_files(hashes):
    contents = {}
    for relative, digest in hashes.items():
        raw = checked_bytes(ROOT / relative, SOURCE_LIMIT)
        if sha(raw) != digest:
            raise NeedsReview("白名单来源变更，需重新审阅原结果")
        contents[relative] = raw
    return contents


def source_snapshot():
    contents = checked_source_files(SOURCE_HASHES)
    path = ROOT / SOURCE_DIR / "live/daily.json"
    if present(sidecar(path)):
        raise NeedsReview("来源不允许再次引用接入侧车")
    journal = DailyBatchJournal(path)
    run = journal._load_native()
    if (run is None or journal._identity() != SOURCE_INSTANCE
            or run.operation_id != SOURCE_OPERATION or run.day != "2026-12-07"
            or run.phase != "completed" or run.summary_count != 3
            or run.tickets_after != 0 or run.race != "moonlight"
            or run.difficulty != "extreme"):
        raise NeedsReview("已验原请求身份或完成语义不符")
    request = json.loads(contents[SOURCE_DIR + "/request.json"])
    repeat = json.loads(contents[SOURCE_DIR + "/repeat-zero-input.json"])
    if (request.get("request_id") != run.operation_id or request.get("day") != run.day
            or request.get("race") != run.race or request.get("difficulty") != run.difficulty
            or repeat.get("request_id") != run.operation_id
            or repeat.get("result") != {"status": "completed", "game_day": run.day}
            or type(repeat.get("inputs")) is not int or repeat["inputs"] != 0
            or repeat.get("device_imported") is not False):
        raise NeedsReview("原请求、完成账本与零输入回执身份不一致")
    # 凭证路径只做比较，绝不把 JSON 内任意路径当成可读文件。
    # 两侧都归一到相对 ROOT 的尾巴，因此换了盘符或目录也仍逐项强绑。
    expected_summary = root_relative(ROOT / SOURCE_DIR / "live/execution/settle_6c766d088c4249b19198bec35fe3844e.png")
    expected_debit = root_relative(ROOT / SOURCE_DIR / "live/execution/settle_28950ac561e346bd8de8c27d5b0082ac.png")
    if (root_relative(run.summary_evidence) != expected_summary
            or root_relative(run.debit_evidence) != expected_debit
            or run.summary_id != SOURCE_HASHES[expected_summary]):
        raise NeedsReview("原汇总或扣票帧绑定不符")
    # Journal 解析后再次核字节，避免在两次读取之间换入另一份合法记录。
    for relative, raw in contents.items():
        if checked_bytes(ROOT / relative, SOURCE_LIMIT) != raw:
            raise NeedsReview("来源在核对期间变化")
    return run, contents


def envelope(journal, *, allow_lock=False, archive=None, digest=None):
    source, contents = source_snapshot()
    journal._check_idle(allow_lock)
    marker = checked_bytes(journal.marker, 64)
    identity = journal._identity()
    raw = checked_bytes(journal.path, MAX_JOURNAL_BYTES)
    current, linked = journal._decode_record(raw, identity, sidecar_digest=digest)
    if (checked_bytes(journal.path, MAX_JOURNAL_BYTES) != raw
            or checked_bytes(journal.marker, 64) != marker
            or marker != (identity + "\n").encode("ascii")):
        raise NeedsReview("目标账本读取不一致")
    previous = current
    if linked:
        history = archive.get("history") if type(archive) is dict else None
        if type(history) is not dict or type(history.get("journal_utf8")) is not str:
            raise NeedsReview("后继批次缺少原账本历史")
        raw = history["journal_utf8"].encode("utf8")
        if len(raw) > MAX_JOURNAL_BYTES:
            raise NeedsReview("原账本历史超过上限")
        previous, _ = journal._decode_record(raw, identity)
        if current.day <= source.day or current.operation_id in (source.operation_id, previous.operation_id):
            raise NeedsReview("后继日期或请求身份与已验历史冲突")
    if previous.phase not in ("completed", "cancelled"):
        raise NeedsReview("旧账本存在未决，禁止替换展示或核销")
    if previous.phase == "completed" and previous.debit_evidence is None:
        raise NeedsReview("旧完成缺扣票证据，不能掩盖")
    if previous.day >= source.day:
        raise NeedsReview("目标不是更早的已终结历史，不能替换")
    value = {
        "schema_version": 1,
        "mode": "verified_result_read_only",
        "source_id": SOURCE_ID,
        "source_instance_id": SOURCE_INSTANCE,
        "source_operation_id": SOURCE_OPERATION,
        "source_sha256": SOURCE_HASHES,
        "source_journal_utf8": contents[SOURCE_DIR + "/live/daily.json"].decode("utf8"),
        "source_marker_ascii": contents[SOURCE_DIR + "/live/daily.json.initialized"].decode("ascii"),
        "history": {
            "journal_sha256": sha(raw), "marker_sha256": sha(marker),
            "journal_utf8": raw.decode("utf8"), "marker_ascii": marker.decode("ascii"),
            "instance_id": marker.decode("ascii").strip(),
            "operation_id": previous.operation_id,
        },
        "device_action": False,
    }
    return current if linked else source, source, value


def connection_snapshot(journal, *, allow_lock=False):
    path = sidecar(journal.path)
    raw = checked_bytes(path, MAX_SIDECAR_BYTES)
    try:
        value = json.loads(raw.decode("utf8"), object_pairs_hook=DailyBatchJournal._object)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise NeedsReview("接入侧车无法解析，保留现场") from exc
    digest = sha(raw)
    current, source, expected = envelope(journal, allow_lock=allow_lock, archive=value, digest=digest)
    # Python 的 True == 1；协议须区分 JSON 类型，不能仅比较 dict 相等。
    canonical = lambda obj: json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False)
    if canonical(value) != canonical(expected) or checked_bytes(path, MAX_SIDECAR_BYTES) != raw:
        raise NeedsReview("接入侧车、来源或原历史不符，禁止回退成旧完成")
    return current, source, expected, digest


def read_projection(journal, *, allow_lock=False):
    return connection_snapshot(journal, allow_lock=allow_lock)[0]


def session_importer():
    try:
        from . import daily_two_batch_import
    except ImportError:
        import daily_two_batch_import
    return daily_two_batch_import


def plan(state_root, *, source_id=SOURCE_ID, now=None):
    if source_id != SOURCE_ID and source_id in session_importer().registered_sources():
        return session_importer().plan(state_root, source_id=source_id, now=now)
    if source_id != SOURCE_ID:
        raise NeedsReview("来源不在白名单")
    journal = DailyBatchJournal(Path(state_root) / STATE_FILENAME)
    connected = present(sidecar(journal.path))
    if connected:
        _, run, value, _ = connection_snapshot(journal)
    else:
        if session_importer().exists(journal.path):
            raise NeedsReview("已有双批归档，禁止补写会改变目标摘要的单批侧车")
        _, run, value = envelope(journal)
    sampled = now if now is not None else datetime.now(timezone.utc)
    if sampled.tzinfo is None:
        raise NeedsReview("接入时间必须有时区")
    relation = "current" if run.day == game_day(sampled) else "past" if run.day < game_day(sampled) else "future"
    if relation == "future":
        raise NeedsReview("来源游戏日在未来，保留原记录")
    return {
        "status": "already_connected" if connected else "ready",
        "source_id": SOURCE_ID, "source_instance_id": SOURCE_INSTANCE,
        "source_operation_id": run.operation_id, "game_day": run.day,
        "relation": relation, "target": str(journal.path),
        "target_instance_id": value["history"]["instance_id"],
        "target_operation_id": value["history"]["operation_id"],
        "target_sha256": value["history"]["journal_sha256"],
        "target_marker_sha256": value["history"]["marker_sha256"],
        "source_sha256": dict(SOURCE_HASHES),
        "migration": "read_only_sidecar; native CAS replacement rejected",
        "history": "original journal and marker bytes retained in immutable sidecar",
        "device_action": False, "writes": 0,
    }


def connect(state_root, *, expected_target_sha256, expected_marker_sha256, source_id=SOURCE_ID,
             expected_legacy_sha256=None, expected_previous_sha256="absent", now=None):
    """只由离线 CLI 调用；既有结果复调在加锁前返回，真正零写。"""
    if source_id != SOURCE_ID and source_id in session_importer().registered_sources():
        return session_importer().connect(state_root, source_id=source_id,
                                          expected_target_sha256=expected_target_sha256,
                                          expected_marker_sha256=expected_marker_sha256,
                                          expected_legacy_sha256=expected_legacy_sha256,
                                          expected_previous_sha256=expected_previous_sha256, now=now)
    report = plan(state_root, source_id=source_id, now=now)
    if (report["target_sha256"] != expected_target_sha256
            or report["target_marker_sha256"] != expected_marker_sha256):
        raise NeedsReview("目标摘要与已审阅计划不符")
    if report["status"] == "already_connected":
        return report
    journal = DailyBatchJournal(Path(state_root) / STATE_FILENAME)
    destination = sidecar(journal.path)
    fd = None
    temp = journal.path.with_name(journal.path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        fd = os.open(journal.lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        if session_importer().exists(journal.path):
            raise NeedsReview("已有双批归档，禁止补写会改变目标摘要的单批侧车")
        _, source, value = envelope(journal, allow_lock=True)
        if (value["history"]["journal_sha256"] != expected_target_sha256
                or value["history"]["marker_sha256"] != expected_marker_sha256):
            raise NeedsReview("加锁后目标变化，拒绝发布")
        if present(destination):
            raise NeedsReview("接线并发冲突，重新只读核验")
        raw = json.dumps(value, ensure_ascii=False, indent=2).encode("utf8")
        if len(raw) > MAX_SIDECAR_BYTES:
            raise NeedsReview("接线文件超过上限")
        with temp.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        # temp 会触发原 Journal 残留闸；核对使用本次已取得的原字节及来源。
        source_snapshot()
        if (sha(checked_bytes(journal.path, MAX_JOURNAL_BYTES)) != expected_target_sha256
                or sha(checked_bytes(journal.marker, 64)) != expected_marker_sha256):
            raise NeedsReview("发布前目标变化")
        sampled = now if now is not None else datetime.now(timezone.utc)
        if source.day > game_day(sampled):
            raise NeedsReview("发布前游戏日倒退")
        # 单文件原子、不可覆盖发布。失败不碰旧两文件；崩溃残 temp/lock 强制待复核。
        if session_importer().exists(journal.path):
            raise NeedsReview("发布前发现双批归档，拒绝改变目标摘要")
        os.link(temp, destination)
        temp.unlink()
        read_projection(journal, allow_lock=True)
        return dict(report, status="connected", writes=1)
    except (OSError, ValueError, UnicodeError) as exc:
        raise NeedsReview("接线未确认；先只读核验，禁止根据异常自动回滚或重复发布") from exc
    finally:
        if fd is not None:
            temp.unlink(missing_ok=True)
            os.close(fd)
            journal.lock.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    normal_sources = session_importer().NORMAL_SOURCES
    parser.add_argument("--source", choices=[SOURCE_ID, *normal_sources], required=True)
    parser.add_argument("--state-root", type=Path, default=ROOT / "tools/webui/state")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expected-target-sha256")
    parser.add_argument("--expected-marker-sha256")
    parser.add_argument("--expected-legacy-sha256", help="双批归档计划中的旧侧车摘要或 absent")
    parser.add_argument("--expected-previous-sha256", default="absent", help="计划中的前一份双批侧车摘要或 absent")
    args = parser.parse_args()
    try:
        if args.apply:
            if not args.expected_target_sha256 or not args.expected_marker_sha256:
                parser.error("--apply requires both reviewed target hashes")
            if args.source in normal_sources and not args.expected_legacy_sha256:
                parser.error("session --apply requires --expected-legacy-sha256 from the reviewed plan")
            result = connect(args.state_root, source_id=args.source,
                             expected_target_sha256=args.expected_target_sha256,
                             expected_marker_sha256=args.expected_marker_sha256,
                             expected_legacy_sha256=args.expected_legacy_sha256,
                             expected_previous_sha256=args.expected_previous_sha256)
        else:
            result = plan(args.state_root, source_id=args.source)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, UnicodeError, TypeError, KeyError, RecursionError, OverflowError) as exc:
        print(json.dumps({"status": "needs_review", "reason": str(exc),
                          "commit_state": "unconfirmed_read_before_retry", "device_action": False}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
