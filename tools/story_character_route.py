"""角色批次持久请求与CAS；与旧逐话队列分离，不自动创建/迁移/重播。"""
from contextlib import contextmanager
from dataclasses import dataclass, asdict, replace
from pathlib import Path
import hashlib
import json
import re
import sqlite3
import uuid

try:
    from .story_queue import StoryQueue
    from .story_route import _identity
    from .story_submit import StorySubmitError
except ImportError:
    from story_queue import StoryQueue
    from story_route import _identity
    from story_submit import StorySubmitError

DB_NAME = "story_character_requests.sqlite3"
REGISTRY_PATH = "tools/story_character_protection_registry.json"


def _digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode("utf8")).hexdigest()


def _file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _bounded_file(project, raw):
    if type(raw) is not str or not raw.strip():
        raise StorySubmitError("保护证据路径非法")
    project=Path(project).resolve()
    candidate=Path(raw)
    if not candidate.is_absolute():
        candidate=project/candidate
    if any(part==".." for part in candidate.parts) or candidate.is_symlink():
        raise StorySubmitError("保护证据不允许路径跳转")
    resolved=candidate.resolve(strict=True)
    if not resolved.is_relative_to(project) or not resolved.is_file():
        raise StorySubmitError("保护证据须为项目内文件")
    if any(p.is_symlink() for p in candidate.parents if p!=project):
        raise StorySubmitError("保护证据不允许链接目录")
    return resolved


def _queue_snapshot(root):
    queue=StoryQueue(Path(root)/"story.sqlite3")
    jobs=queue.snapshot()
    return dict(queue_id=_identity(queue),snapshot_sha256=_digest([asdict(j) for j in jobs])),jobs


def validate_manifest(project, root, manifest):
    """只读；受控登记决定必须保护的全集，调用者不能漏列旧请求。"""
    if (type(manifest) is not dict or set(manifest)!={"schema","registry_sha256","legacy_queue","protected","max_characters","max_entries"}
            or manifest["schema"]!="character_request_manifest/1"):
        raise StorySubmitError("角色批次保护清单字段不符")
    if type(manifest["max_characters"]) is not int or not 1<=manifest["max_characters"]<=20:
        raise StorySubmitError("角色批次预算非法")
    if type(manifest["max_entries"]) is not int or not 1<=manifest["max_entries"]<=60:
        raise StorySubmitError("角色入口预算非法")
    try:
        registry_path=_bounded_file(project,REGISTRY_PATH)
        registry=json.loads(registry_path.read_text(encoding="utf8"))
    except (OSError,ValueError) as exc:
        raise StorySubmitError("可信历史保护登记缺失或损坏") from exc
    if (registry.get("schema")!="character_protection_registry/1"
            or registry.get("coverage_complete") is not True or registry.get("unresolved_sources")):
        raise StorySubmitError("可信历史保护登记尚有未覆盖来源，禁止创建或运行新角色请求")
    if manifest["registry_sha256"]!=_file_hash(registry_path):
        raise StorySubmitError("可信历史保护登记摘要变化")
    required=registry.get("entries")
    if type(required) is not list or not required or manifest["protected"]!=required:
        raise StorySubmitError("保护清单必须与可信历史登记全集一致，禁止省略旧未决")
    snapshot,jobs=_queue_snapshot(root)
    if manifest["legacy_queue"]!=snapshot:
        raise StorySubmitError("旧剧情队列身份或快照已变化")
    if any(j.state!="completed" for j in jobs):
        raise StorySubmitError("旧剧情有原待办或未决，保留旧路由，不新建角色批次")
    protected=manifest["protected"]
    if type(protected) is not list or not protected or len(protected)>1000:
        raise StorySubmitError("必须提供有界原角色证据清单")
    paths=set()
    for item in protected:
        if type(item) is not dict or set(item)!={"path","sha256","identity"}:
            raise StorySubmitError("原角色保护记录字段不符")
        path=_bounded_file(project,item["path"])
        if str(path) in paths or _file_hash(path)!=item["sha256"]:
            raise StorySubmitError("原角色保护证据重复或已变化")
        paths.add(str(path))
        registered=item["identity"]
        if type(registered) is dict and registered.get("schema")=="story_queue/3":
            marker=_bounded_file(project,str(path)+".initialized")
            with sqlite3.connect(path.as_uri()+"?mode=ro",uri=True) as db:
                db.row_factory=sqlite3.Row
                jobs=[dict(r) for r in db.execute("SELECT * FROM jobs ORDER BY rowid")]
                ids=[r[0] for r in db.execute("SELECT value FROM identity")]
                actions=[dict(r) for r in db.execute("SELECT * FROM actions")]
            if (ids!=[registered.get("queue_id")] or marker.read_text(encoding="utf8").strip()!=ids[0]
                    or _digest(jobs)!=registered.get("snapshot_sha256")
                    or any(j["state"]!="completed" for j in jobs)
                    or any(a["state"]!="verified" for a in actions)):
                raise StorySubmitError("受保护逐话队列身份变化或有原未决")
            names=registered.get("characters")
            if type(names) is not list or any(type(n) is not str or not n.strip() for n in names):
                raise StorySubmitError("登记中的逐话角色映射无效")
            continue
        proof=json.loads(path.read_text(encoding="utf8"))
        if type(registered) is dict and set(registered)=={"kind","target"}:
            if (any(proof.get(k)!=v for k,v in registered.items()) or proof.get("status")!="completed"
                    or proof.get("completion_verified") is not True):
                raise StorySubmitError("受保护手工故事原请求未决或身份变化")
            continue
        identity=proof.get("identity")
        if identity!=item["identity"] or type(identity) is not dict or identity.get("schema")!="character_chain/1":
            raise StorySubmitError("原角色保护身份不符")
        if (not isinstance(identity.get("character"),str) or not identity["character"].strip()
                or not isinstance(identity.get("run_id"),str) or not identity["run_id"].strip()
                or proof.get("status")!="completed" or proof.get("read_all_unlocked") is not True
                or proof.get("completed_for_run")!=identity["run_id"]):
            raise StorySubmitError("原角色尚未核实结束，不新建角色批次")
    return manifest


@dataclass(frozen=True)
class CharacterStoryRequest:
    store_id: str
    run_id: str
    content_sha256: str
    revision: int
    token: str

    def validate(self):
        for name,size in (("store_id",32),("run_id",32),("content_sha256",64),("token",32)):
            if type(getattr(self,name)) is not str or re.fullmatch("[a-f0-9]{%d}"%size,getattr(self,name)) is None:
                raise StorySubmitError("角色持久请求身份非法")
        if type(self.revision) is not int or self.revision not in (1,2):
            raise StorySubmitError("角色请求版本非法")
        return self

    def argv(self):
        self.validate()
        return ["--engine-owned","--character-binding",json.dumps(asdict(self),separators=(",",":"))]


@contextmanager
def _db(root):
    path=Path(root)/DB_NAME
    marker=path.with_suffix(".initialized")
    if not path.is_file() or not marker.is_file():
        raise StorySubmitError("角色请求存储或标记缺失，禁止重建")
    identity=marker.read_text(encoding="utf8").strip()
    db=sqlite3.connect(path.resolve().as_uri()+"?mode=rw",uri=True,timeout=2,isolation_level=None)
    db.row_factory=sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE")
        row=db.execute("SELECT * FROM request").fetchall()
        if len(row)!=1 or row[0]["store_id"]!=identity or db.execute("PRAGMA user_version").fetchone()[0]!=1:
            raise StorySubmitError("角色请求存储身份不符")
        yield db,dict(row[0])
        db.execute("COMMIT")
    except Exception:
        if db.in_transaction:db.execute("ROLLBACK")
        raise
    finally:
        db.close()


def create_character_state_request(project,root,manifest):
    """仅显式CLI保存调用；不存在才建，任何已有/损坏/partial请求都不覆盖。"""
    project,root=Path(project).resolve(),Path(root).resolve()
    if not root.is_relative_to(project):
        raise StorySubmitError("角色状态目录须在项目内")
    validate_manifest(project,root,manifest)
    path=root/DB_NAME
    marker=path.with_suffix(".initialized")
    if path.exists() or marker.exists():
        raise StorySubmitError("原角色请求已存在，禁止另建覆盖")
    run_id,store_id,token=uuid.uuid4().hex,uuid.uuid4().hex,uuid.uuid4().hex
    excluded=set()
    for item in manifest["protected"]:
        identity=item["identity"]
        if identity.get("schema")=="character_chain/1":
            excluded.add(identity["character"])
        else:
            excluded.update(identity.get("characters",[]))
    payload=dict(run_id=run_id,excluded=sorted(excluded),completed={},max_characters=manifest["max_characters"],max_entries=manifest["max_entries"])
    content=dict(payload=payload,manifest=manifest)
    request=CharacterStoryRequest(store_id,run_id,_digest(content),1,token).validate()
    # 排他标记先落盘；创建中断留下标记拒绝重建，而不是放行新run。
    with marker.open("x",encoding="utf8") as f:
        import os
        f.write(store_id);f.flush();os.fsync(f.fileno())
    with path.open("xb"):
        pass
    db=sqlite3.connect(path)
    try:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("CREATE TABLE request(store_id TEXT, run_id TEXT, content_sha256 TEXT, revision INTEGER, token TEXT, state TEXT, content TEXT, result_sha256 TEXT)")
        db.execute("INSERT INTO request VALUES(?,?,?,?,?,?,?,NULL)",(store_id,run_id,request.content_sha256,1,token,"pending",json.dumps(content,ensure_ascii=False)))
        db.execute("PRAGMA user_version=1")
        db.commit()
    finally:db.close()
    return request


def _request(row):
    return CharacterStoryRequest(**{k:row[k] for k in ("store_id","run_id","content_sha256","revision","token")}).validate()


def select_character_state_request(root):
    path=Path(root)/DB_NAME
    if not path.exists() and not path.with_suffix(".initialized").exists():
        return None
    with _db(root) as (_,row):
        if row["state"]=="partial":
            raise StorySubmitError("原角色批次已部分完成，必须保留原绑定，不能当作空任务")
        if row["state"] not in ("pending","running"):
            raise StorySubmitError("角色请求阶段未知")
        return _request(row)


def _checked(row,request):
    request.validate()
    if any(row[k]!=v for k,v in asdict(request).items()):
        raise StorySubmitError("原角色请求已变化，CAS拒绝")
    content=json.loads(row["content"])
    if _digest(content)!=request.content_sha256 or content["payload"]["run_id"]!=request.run_id:
        raise StorySubmitError("原角色请求内容摘要不符")
    return content


def verify_character_state_request(project,root,request,*,running=False):
    if type(request) is not CharacterStoryRequest:
        raise StorySubmitError("缺少角色持久请求")
    with _db(root) as (_,row):
        content=_checked(row,request)
        if row["state"] not in (("running",) if running else ("pending","running")):
            raise StorySubmitError("角色原请求阶段不允许执行")
    validate_manifest(project,root,content["manifest"])
    return content["payload"]


def claim_character_state_request(project,root,request):
    verify_character_state_request(project,root,request)
    with _db(root) as (db,row):
        _checked(row,request)
        if row["state"]!="pending":
            raise StorySubmitError("角色请求已经派发，禁止再次入队")
        changed=db.execute("UPDATE request SET revision=revision+1,state='running' WHERE revision=? AND state='pending'",(request.revision,)).rowcount
        if changed!=1:raise StorySubmitError("角色请求CAS失败")
    return replace(request,revision=request.revision+1)


def character_run_directory(root,request):
    request.validate()
    return Path(root)/"story-character-runs"/request.run_id


def _validate_return_order(after, original, run_id, row):
    """核存档原图与位置摘要；不重新OCR或访问设备。"""
    try:
        from .story_character_screen import character_order_portraits
    except ImportError:
        from story_character_screen import character_order_portraits
    if (type(after) is not dict or after.get("run_id")!=run_id
            or type(after.get("row")) is not int or after["row"]!=row
            or after.get("at_top") is not True or after.get("stable") is not True
            or after.get("confirmed") is not True or after.get("sort")!="new"
            or after.get("original_frame")!=original["frame"]
            or after.get("original_frame_sha256")!=original["frame_sha256"]
            or after.get("portraits")!=original["portraits"]):
        raise StorySubmitError("角色返回排序凭证身份或原图绑定不符")
    try:
        frame=Path(after["frame"])
        if (_file_hash(frame)!=after["frame_sha256"]
                or character_order_portraits(frame)!=original["portraits"]):
            raise StorySubmitError("角色返回排序原图或肖像摘要变化")
    except (KeyError,TypeError,OSError,ValueError) as exc:
        raise StorySubmitError("角色返回排序原图无法读取") from exc


def _partial_evidence(root,request,payload,*,previous_batch=None):
    directory=character_run_directory(root,request)
    batch_path=directory/("batch.json" if previous_batch is None else "continuation.json")
    batch=json.loads(batch_path.read_text(encoding="utf8"))
    identity=dict(schema="character_batch/2",order="new",run_id=request.run_id,
                  excluded=sorted(payload["excluded"]),seed_completed=sorted(payload["completed"]),
                  max_characters=payload["max_characters"],max_entries=payload["max_entries"])
    if (batch.get("identity")!=identity or batch.get("phase")!="stopped" or batch.get("status")!="partial"
            or batch.get("traversal_complete") is not False or batch.get("reason") not in ("budget_reached","visible_rows_exhausted")):
        raise StorySubmitError("角色原批次未核实部分完成")
    completed=batch.get("completed")
    if type(completed) is not dict or batch.get("new_completed")!=len(completed):
        raise StorySubmitError("角色完成凭证数量不符")
    history=batch.get("history")
    if (type(history) is not list or type(batch.get("ordinal")) is not int
            or batch["ordinal"]!=len(history) or batch.get("row")!=len(history)+1
            or not 1<=len(history)<=3):
        raise StorySubmitError("角色原批次行进记录不符")
    if previous_batch is None:
        if len(history)>payload["max_entries"] or len(completed)>payload["max_characters"]:
            raise StorySubmitError("角色原批次超过预算")
        if (batch["reason"]=="budget_reached" and len(completed)<payload["max_characters"]
                and len(history)<payload["max_entries"]):
            raise StorySubmitError("角色批次未到预算边界")
        if batch["reason"]=="visible_rows_exhausted" and len(history)!=3:
            raise StorySubmitError("可见行未核实结束")
    elif (batch.get("continued_from") != previous_batch["ordinal"]
            or len(history) != previous_batch["ordinal"]+1
            or history[:-1] != previous_batch["history"]
            or batch.get("order_proof") != previous_batch["order_proof"]
            or (batch["reason"]=="visible_rows_exhausted") != (len(history)==3)
            or any(completed.get(name) != path for name, path in previous_batch["completed"].items())):
        raise StorySubmitError("续角没有接在原批次行号与同任务账本之后")
    try:
        from .story_character_entry import _validate_character_order_proof, validate_character_entry_source
    except ImportError:
        from story_character_entry import _validate_character_order_proof, validate_character_entry_source
    original=batch.get("order_proof")
    _validate_character_order_proof(original,request.run_id)
    completed_history=[]
    known=set(payload["excluded"])
    for ordinal,item in enumerate(history):
        after=item.get("order_after",{})
        if (item.get("row")!=ordinal+1 or type(item.get("skipped")) is not bool
                or after.get("run_id")!=request.run_id or after.get("stable") is not True
                or after.get("confirmed") is not True or after.get("sort")!="new"):
            raise StorySubmitError("角色返回列表顺序未核实")
        _validate_return_order(after,original,request.run_id,ordinal+1)
        back=json.loads((directory/f"character-{ordinal:03}"/"back.json").read_text(encoding="utf8"))
        if back.get("status")!="completed" or back.get("task_id")!="character-back-"+f"character-{ordinal:03}":
            raise StorySubmitError("角色返回链未完成")
        name=item.get("character")
        if type(name) is not str or not name.strip() or item["skipped"] != (name in known):
            raise StorySubmitError("角色跳过记录与同任务账本不符")
        if previous_batch is not None and ordinal == previous_batch["ordinal"]:
            entry_path = directory/f"character-{ordinal:03}"/"entry.json"
            entry = json.loads(entry_path.read_text(encoding="utf8"))
            validate_character_entry_source(entry, run_id=request.run_id, row=ordinal+1,
                                            original_order=original, excluded=known)
            expected = ("skipped", "character_skipped") if item["skipped"] else ("completed", "catalog_bottom")
            result = entry.get("result", {})
            if (entry.get("status"), result.get("page")) != expected or result.get("character") != name:
                raise StorySubmitError("续角入口回执与行进记录不符")
        if not item["skipped"]:
            if Path(completed.get(name, "")).resolve() != (directory/f"character-{ordinal:03}"/"story.json").resolve():
                raise StorySubmitError("角色完成凭证未绑定当前行")
            completed_history.append(name)
            known.add(name)
    if set(completed_history)!=set(completed) or len(completed_history)!=len(completed):
        raise StorySubmitError("角色完成名单与历史不符")
    for name,raw in completed.items():
        path=Path(raw).resolve()
        if not path.is_relative_to(directory.resolve()):
            raise StorySubmitError("角色完成凭证越出原run")
        proof=json.loads(path.read_text(encoding="utf8"))
        if (proof.get("identity")!=dict(schema="character_chain/1",character=name,run_id=request.run_id)
                or proof.get("status")!="completed" or proof.get("read_all_unlocked") is not True
                or proof.get("completed_for_run")!=request.run_id):
            raise StorySubmitError("角色完成凭证不属于原run")
    return batch,_file_hash(batch_path)


def run_character_state_request(project,root,request,*,execute):
    payload=verify_character_state_request(project,root,request,running=True)
    def guard():
        verify_character_state_request(project,root,request,running=True)
    result=execute(payload,character_run_directory(root,request),guard)
    batch,digest=_partial_evidence(root,request,payload)
    if result!=batch:
        raise StorySubmitError("角色返回值与原批次落盘结果不符")
    guard()
    with _db(root) as (db,row):
        _checked(row,request)
        if row["state"]!="running":raise StorySubmitError("原角色阶段已变化")
        if db.execute("UPDATE request SET revision=revision+1,state='partial',result_sha256=? WHERE revision=? AND state='running'",(digest,request.revision)).rowcount!=1:
            raise StorySubmitError("角色结果CAS失败")
    return dict(status="partial",run_id=request.run_id)


def _verified_partial(project,root,request):
    request.validate()
    with _db(root) as (_,row):
        if (row["state"]!="partial" or row["revision"]!=request.revision+1
                or any(row[k]!=getattr(request,k) for k in ("store_id","run_id","content_sha256","token"))):
            raise StorySubmitError("角色原请求尚未独立核实")
        content=json.loads(row["content"])
        if _digest(content)!=request.content_sha256:raise StorySubmitError("角色原内容变化")
    validate_manifest(project,root,content["manifest"])
    batch,digest=_partial_evidence(root,request,content["payload"])
    if digest!=row["result_sha256"]:raise StorySubmitError("角色原结果变化")
    return content["payload"], batch, digest


def character_state_outcome(project,root,request):
    _verified_partial(project,root,request)
    return dict(status="partial",run_id=request.run_id)


def _next_character_row(previous):
    if previous["reason"] == "budget_reached" and previous["row"] in (2, 3):
        return previous["row"]
    return None


def character_continuation_row(project, root, request):
    """Only a verified partial with no prior continuation artifacts can be auto-dispatched."""
    _, previous, _ = _verified_partial(project, root, request)
    if _next_character_row(previous) is not None and not _continuation_started(root, request, previous):
        return previous["row"]
    return None


def _continuation_started(root, request, previous):
    directory = character_run_directory(root, request)
    for path in (directory / "continuation.json", directory / "continuation.lock",
                 directory / f"character-{previous['ordinal']:03}"):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        return True
    return False


def claim_character_continuation(project, root, request):
    """Reserve the single automatic dispatch without changing the original partial receipt."""
    _, previous, digest = _verified_partial(project, root, request)
    if _next_character_row(previous) is None:
        raise StorySubmitError("原批次没有可自动派发的续角行")
    with _db(root) as (db, row):
        if (row["state"] != "partial" or row["revision"] != request.revision + 1
                or row["result_sha256"] != digest
                or any(row[key] != getattr(request, key) for key in ("store_id", "run_id", "content_sha256", "token"))
                or _digest(json.loads(row["content"])) != request.content_sha256):
            raise StorySubmitError("原角色续角状态已变化")
        db.execute("CREATE TABLE IF NOT EXISTS scheduler_continuation "
                   "(slot INTEGER PRIMARY KEY CHECK(slot=1), run_id TEXT NOT NULL)")
        if db.execute("SELECT 1 FROM scheduler_continuation WHERE slot=1").fetchone() is not None:
            return False
        if _continuation_started(root, request, previous):
            raise StorySubmitError("原续角已有操作记录，保留待核")
        db.execute("INSERT INTO scheduler_continuation VALUES(1, ?)", (request.run_id,))
        return True


def character_continuation_outcome(project, root, request):
    payload, previous, _ = _verified_partial(project, root, request)
    row = _next_character_row(previous)
    if row is None:
        raise StorySubmitError("原批次没有可核实的续角行")
    _partial_evidence(root, request, payload, previous_batch=previous)
    return dict(status="partial", run_id=request.run_id, continued_row=row)


def continue_character_state_request(project,root,request,*,execute):
    """显式接续一次同一原请求，保留已发布的 partial 及其回执。"""
    try:
        from .device_lease import DeviceLease, DeviceBusy
    except ImportError:
        from device_lease import DeviceLease, DeviceBusy

    payload, previous, digest = _verified_partial(project,root,request)
    if _next_character_row(previous) is None:
        raise StorySubmitError("原批次没有已锚定的下一完整角色行，须核实当前列表")
    directory = character_run_directory(root, request)

    def guard():
        with _db(root) as (_, row):
            if (row["state"] != "partial" or row["revision"] != request.revision+1
                    or row["result_sha256"] != digest or row["content_sha256"] != request.content_sha256
                    or any(row[key] != getattr(request, key) for key in ("store_id","run_id","token"))):
                raise StorySubmitError("原角色续角绑定已变化")
            content = json.loads(row["content"])
        if _digest(content) != request.content_sha256 or _file_hash(directory/"batch.json") != digest:
            raise StorySubmitError("原角色续角内容或批次回执变化")
        validate_manifest(project,root,content["manifest"])

    try:
        with DeviceLease(directory/"continuation.lock"):
            guard()
            continuation_path = directory/"continuation.json"
            try:
                continuation = json.loads(continuation_path.read_text(encoding="utf8"))
            except FileNotFoundError:
                continuation = {}
            if continuation.get("phase") == "stopped":
                _partial_evidence(root,request,payload,previous_batch=previous)
            else:
                result = execute(payload,directory,guard,previous_batch=previous)
                guard()
                batch,_ = _partial_evidence(root,request,payload,previous_batch=previous)
                if result != batch:
                    raise StorySubmitError("续角返回值与落盘结果不符")
    except DeviceBusy as exc:
        raise StorySubmitError("原角色续角正在执行，保留原任务") from exc
    return dict(status="partial",run_id=request.run_id,continued_row=previous["row"])
