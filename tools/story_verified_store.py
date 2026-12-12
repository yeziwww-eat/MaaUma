"""独立保存显式核实的剧情目标，并在读取时复核原队列请求。"""
from dataclasses import asdict
import json
from pathlib import Path
import re

try:
    from .story_live_binding import VerifiedStoryTarget
    from .story_route import StoryRequest, verify_story_request
    from .story_submit import StorySubmitError
    from .task_click_chain import write_json_atomic
except ImportError:
    from story_live_binding import VerifiedStoryTarget
    from story_route import StoryRequest, verify_story_request
    from story_submit import StorySubmitError
    from task_click_chain import write_json_atomic


class StoryVerifiedStoreError(StorySubmitError):
    pass


def verified_story_target_path(queue, request):
    if type(request) is not StoryRequest:
        raise StoryVerifiedStoreError("缺少原剧情请求")
    if type(request.job_id) is not str or re.fullmatch(r"[A-Za-z0-9_-]+", request.job_id) is None:
        raise StoryVerifiedStoreError("剧情目标路径的 job_id 必须是非空 ASCII 字母、数字、- 或 _")
    request.validate()
    path = queue.path.parent / "story-targets" / f"{request.job_id}.json"
    try:
        if path.resolve() != queue.path.parent.resolve() / "story-targets" / path.name:
            raise StoryVerifiedStoreError(f"剧情目标 JSON 路径不能重定向：{path}")
    except (OSError, RuntimeError) as exc:
        raise StoryVerifiedStoreError(f"剧情目标 JSON 路径无法解析：{path}") from exc
    return path


def bind_verified_story_target(queue, request, target, *, verify=True):
    path = verified_story_target_path(queue, request)
    if not queue.path.is_file() or not queue.marker.is_file():
        raise StoryVerifiedStoreError(f"剧情队列或初始化标记缺失：{queue.path}")
    try:
        path.parent.mkdir(exist_ok=True)
    except OSError as exc:
        raise StoryVerifiedStoreError(f"无法创建剧情目标 JSON 目录：{path.parent}") from exc
    save_verified_story_target(path, queue, request, target, verify=verify)
    return path


def _store_path(path, queue):
    try:
        path = Path(path).resolve()
        database = queue.path.resolve()
        protected = (database, queue.marker.resolve(), *(
            database.with_name(database.name + suffix).resolve()
            for suffix in ("-journal", "-wal", "-shm")
        ))
        if path in protected or (path.exists() and any(
                entry.exists() and path.samefile(entry) for entry in protected)):
            raise StoryVerifiedStoreError("剧情目标必须存入独立 JSON 文件，不能使用队列文件")
        return path
    except (OSError, RuntimeError, TypeError) as exc:
        raise StoryVerifiedStoreError(f"剧情目标 JSON 路径无效或无法访问：{path!s}") from exc


def _verify_target(queue, request, target):
    if type(target) is not VerifiedStoryTarget:
        raise StoryVerifiedStoreError("缺少显式已核实剧情目标")
    target.validate()
    try:
        # 队列事务入口会 mkdir，先拒绝缺失队列，避免核验创建目录。
        if not queue.path.is_file() or not queue.marker.is_file():
            raise StoryVerifiedStoreError("剧情队列或初始化标记缺失")
        job, _ = verify_story_request(queue, request)
    except OSError as exc:
        raise StoryVerifiedStoreError(f"无法访问原剧情队列：{queue.path}") from exc
    if (target.job_id, target.kind, target.target, target.revision) != (
            job.id, job.kind, job.target, job.revision):
        raise StoryVerifiedStoreError("已核实目标与原剧情任务的 job_id、kind、target 或 revision 不符")


def _unique_keys(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise StoryVerifiedStoreError(f"剧情目标 JSON 字段重复：{key}")
        value[key] = item
    return value


def save_verified_story_target(path, queue, request, target, *, verify=True):
    path = _store_path(path, queue)
    # verify=False 只给「先入队、后绑目标」的开放提示用：那时本待办通常还不是队首
    # （原任务仍挂着别的未决剧情），而 verify_story_request 会按队首规则拒绝。
    if verify:
        _verify_target(queue, request, target)
    document = {"request": asdict(request), "target": asdict(target)}
    try:
        write_json_atomic(path, document)
    except OSError as exc:
        raise StoryVerifiedStoreError(f"无法原子保存剧情目标 JSON：{path}") from exc


def load_verified_story_target(path, queue, request, *, verify=True):
    path = _store_path(path, queue)
    try:
        with path.open(encoding="utf-8") as handle:
            document = json.load(handle, object_pairs_hook=_unique_keys)
    except FileNotFoundError as exc:
        raise StoryVerifiedStoreError(f"剧情目标 JSON 文件缺失：{path}") from exc
    except OSError as exc:
        raise StoryVerifiedStoreError(f"无法读取剧情目标 JSON：{path}") from exc
    except StoryVerifiedStoreError:
        raise
    except (ValueError, RecursionError) as exc:
        raise StoryVerifiedStoreError(f"剧情目标文件须为有效的 UTF-8 JSON：{path}") from exc
    if type(document) is not dict or set(document) != {"request", "target"}:
        raise StoryVerifiedStoreError("剧情目标 JSON 必须包含 request 和 target 两个字段")
    try:
        saved_request = StoryRequest(**document["request"]).validate()
        target = VerifiedStoryTarget(**document["target"])
    except TypeError as exc:
        raise StoryVerifiedStoreError(f"剧情目标 JSON 的 request 或 target 字段不符：{exc}") from exc
    if saved_request != request:
        raise StoryVerifiedStoreError("剧情目标 JSON 与调用方的 queue_id、job_id 或 content_sha256 不符")
    if not verify:
        # 原请求已逐字段全等（含 content_sha256）；身份仍由调用方与本次证据比对。
        return target
    _verify_target(queue, request, target)
    return target
