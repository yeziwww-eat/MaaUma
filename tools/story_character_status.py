"""独立角色请求的只读状态；不调用请求claim、保护清单许可或设备。"""
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import sqlite3
from PIL import Image
try:
    from .story_race_status import _plain_path, _read
except ImportError:
    from story_race_status import _plain_path, _read

DB_NAME="story_character_requests.sqlite3"

def _hex(value,size):
    return type(value) is str and re.fullmatch("[a-f0-9]{%d}"%size,value) is not None

def _stamp(path):
    stat=path.stat()
    return stat.st_dev,stat.st_ino,stat.st_size,stat.st_mtime_ns

def _continuation_status(db, directory, batch, run_id, task, read):
    """Project the scheduler receipt alongside the same run's original partial."""
    history = batch.get("history")
    row = batch.get("row")
    if (batch.get("reason") != "budget_reached" or type(row) is not int or row not in (2, 3)
            or batch.get("ordinal") != row - 1 or not isinstance(history, list) or len(history) != row - 1):
        return None
    held = dict(phase="needs_review", row=row)
    reserved = False
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scheduler_continuation'").fetchone():
        slots = db.execute("SELECT slot, run_id FROM scheduler_continuation LIMIT 2").fetchall()
        reserved = len(slots) == 1 and tuple(slots[0]) == (1, run_id)
        if not reserved:
            return held
    receipt_path = _plain_path(directory / "continuation.json")
    artifacts = [receipt_path, _plain_path(directory / "continuation.lock"),
                 _plain_path(directory / f"character-{row - 1:03d}")]
    started = any(path.exists() for path in artifacts)
    result = (task or {}).get("last_result")
    if (not isinstance(result, dict) or result.get("request_kind") != "character_batch"
            or result.get("run_id") != run_id):
        return held if reserved or started else None

    stage = result.get("continuation")
    partial = (result.get("status") == "partial" and result.get("ok") is False
               and result.get("all_stories_complete") is False
               and type(result.get("script_rc")) is int and result["script_rc"] == 10)
    if stage == "queued" and partial and not reserved and not started:
        if task.get("enabled") is True and task.get("runnable") is True and task.get("next_run"):
            return dict(phase="queued", row=row)
    if (stage == "verified" and partial and reserved and not task.get("next_run")
            and type(result.get("continued_row")) is int and result["continued_row"] == row):
        try:
            continuation = read(receipt_path)
        except (OSError, ValueError):
            return held
        continued_history = continuation.get("history")
        if (continuation.get("identity") == batch["identity"]
                and continuation.get("continued_from") == row - 1
                and continuation.get("phase") == "stopped" and continuation.get("status") == "partial"
                and continuation.get("traversal_complete") is False
                and continuation.get("ordinal") == row and continuation.get("row") == row + 1
                and isinstance(continued_history, list) and len(continued_history) == row
                and continued_history[:-1] == history and isinstance(continued_history[-1], dict)
                and continued_history[-1].get("row") == row):
            return dict(phase="partial_recorded", row=row)
    return held if stage is not None or reserved or started else None


def read_character_status(root, *, story_task=None):
    root=Path(root).absolute()
    path=root/DB_NAME;marker=path.with_suffix(".initialized")
    failed=dict(phase="needs_review",device_action=False)
    try:
        _plain_path(path);_plain_path(marker)
        if not path.exists() and not marker.exists():return None
        before=_stamp(path),_stamp(marker)
        if before[0][2]>16777216 or before[1][2]>64:raise ValueError("oversized store")
        for suffix in ("-wal","-shm","-journal"):
            if path.with_name(path.name+suffix).exists():raise ValueError("store busy")
        with path.open("rb") as f:header=f.read(100)
        if header[:16]!=b"SQLite format 3\x00" or header[18:20]!=b"\x01\x01":
            raise ValueError("unsupported journal")
        identity=marker.read_text(encoding="utf8").strip()
        evidence={}
        def read(file):
            value,raw=_read(file);evidence[file]=raw
            return value
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.05,isolation_level=None)) as db:
            db.row_factory=sqlite3.Row
            db.execute("PRAGMA query_only=ON");db.execute("BEGIN")
            if db.execute("PRAGMA user_version").fetchone()[0]!=1 or db.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                raise ValueError("unknown store schema")
            rows=db.execute("SELECT * FROM request LIMIT 2").fetchall()
            if len(rows)!=1:raise ValueError("ambiguous request")
            row=dict(rows[0])
            if (row["store_id"]!=identity or not all(_hex(row[k],n) for k,n in
                    (("store_id",32),("run_id",32),("token",32),("content_sha256",64)))
                    or type(row["revision"]) is not int
                    or (row["state"],row["revision"]) not in (("pending",1),("running",2),("partial",3))):
                raise ValueError("request identity mismatch")
            if len(row["content"])>262144:raise ValueError("oversized content")
            content=json.loads(row["content"])
            digest=sha256(json.dumps(content,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()
            if type(content) is not dict or set(content)!={"payload","manifest"} or digest!=row["content_sha256"]:
                raise ValueError("request content mismatch")
            payload=content["payload"]
            if (type(payload) is not dict or set(payload)!={"run_id","excluded","completed","max_characters","max_entries"}
                    or payload["run_id"]!=row["run_id"] or payload["completed"]!={}
                    or type(payload["excluded"]) is not list or len(payload["excluded"])>1000
                    or any(type(n) is not str or not n.strip() for n in payload["excluded"])
                    or len(set(payload["excluded"]))!=len(payload["excluded"])
                    or type(payload["max_characters"]) is not int or not 1<=payload["max_characters"]<=20
                    or type(payload["max_entries"]) is not int or not 1<=payload["max_entries"]<=60):
                raise ValueError("payload mismatch")
            directory=_plain_path(root/"story-character-runs"/row["run_id"])
            phase=row["state"]
            continuation = None
            if phase!="partial" and row["result_sha256"] is not None:raise ValueError("premature result")
            if phase=="pending":
                if directory.exists():raise ValueError("unclaimed run evidence")
            elif (directory/"batch.json").exists() or phase=="partial":
                batch=read(directory/"batch.json")
                expected=dict(schema="character_batch/2",order="new",run_id=row["run_id"],
                              excluded=sorted(payload["excluded"]),seed_completed=[],
                              max_characters=payload["max_characters"],max_entries=payload["max_entries"])
                if batch.get("identity")!=expected or batch.get("traversal_complete") is not False:
                    raise ValueError("batch identity mismatch")
                if phase=="partial":
                    if (not _hex(row["result_sha256"],64)
                            or sha256(evidence[directory/"batch.json"]).hexdigest()!=row["result_sha256"]
                            or batch.get("phase")!="stopped" or batch.get("status")!="partial"):
                        raise ValueError("partial record mismatch")
                    phase="partial_recorded"
                    continuation = _continuation_status(db, directory, batch, row["run_id"], story_task, read)
                elif batch.get("phase")=="playing":
                    name=batch.get("character");ordinal=batch.get("ordinal")
                    if (type(name) is not str or not name.strip() or batch.get("skip") is not False
                            or type(ordinal) is not int or not 0<=ordinal<payload["max_entries"]
                            or name in payload["excluded"] or type(batch.get("completed")) is not dict
                            or name in batch["completed"]):
                        raise ValueError("current character mismatch")
                    chain=read(directory/("character-%03d"%ordinal)/"story.json")
                    if chain.get("identity")!=dict(schema="character_chain/1",character=name,run_id=row["run_id"]):
                        raise ValueError("chain identity mismatch")
                    if chain.get("suspension") is not None:
                        hold=chain["suspension"]
                        if (chain.get("status") not in ("new","ready","intent") or type(hold) is not dict
                                or hold.get("reason")!="landscape_requires_concert_evidence"
                                or chain.get("read_all_unlocked") is True or "completed_for_run" in chain):
                            raise ValueError("inconsistent suspension")
                        seen=hold.get("observation")
                        if (type(seen) is not dict or seen.get("page")!="landscape_check"
                                or seen.get("concert_verified") is not False or seen.get("can_skip") is not False
                                or not _hex(seen.get("frame_sha256"),64) or type(seen.get("frame")) is not str):
                            raise ValueError("invalid landscape observation")
                        frame=_plain_path(seen["frame"])
                        if not frame.is_relative_to(directory):raise ValueError("foreign frame")
                        with frame.open("rb") as f:raw=f.read(16777217)
                        if len(raw)>16777216 or sha256(raw).hexdigest()!=seen["frame_sha256"]:
                            raise ValueError("landscape frame changed")
                        with Image.open(BytesIO(raw)) as im:
                            if im.width<=im.height or list(im.size)!=seen.get("size"):
                                raise ValueError("not landscape")
                        phase="landscape_hold"
                elif batch.get("phase") not in ("ordering","selecting","entering","returning","verifying_order","stopped"):
                    raise ValueError("unknown batch phase")
            for file,raw in evidence.items():
                if _read(file)[1]!=raw:raise ValueError("evidence changed")
            if before!=(_stamp(path),_stamp(marker)) or marker.read_text(encoding="utf8").strip()!=identity:
                raise ValueError("store changed")
            result = dict(phase=phase,device_action=False)
            if continuation is not None:
                result["continuation"] = continuation
            return result
    except (OSError,ValueError,TypeError,KeyError,UnicodeError,sqlite3.Error):
        return failed
