"""主线赛果与同章同话返回帧的唯一写出侧；一次写、不覆盖、不接受调用者声明。

写出边界（每一项都由本模块自行求值；调用者只提供两帧路径与一个页面分类器）：

1. 身份：原请求/原任务/原首个未决动作取自调用方同一 SQLite 快照，并与
   `story-race-requests/<queue_id>-<request_id>` 锚点的 request.json、started.json 全等；
2. 来源：两帧必须在原赛事执行目录内、严格命名、非链接、1..16777216 字节；摘要由
   本模块自行计算，不复用调用者声明；且不得复用原选人帧，赛果帧与返回帧也不得相同；
   保存次序不得早于原选人完成（state 落盘），赛果帧不得晚于返回帧；来源、复用与
   保存次序全部成立之后才把帧交给分类器，不属本执行目录的路径不得先进入 OCR；
3. 原执行日志：story-race-selection.json 与 filter.json / selection-chain.json 由
   verify_selection_logs 复核；缺日志或日志倒退一律拒绝，写侧不重建任何决定；
4. 同话：chapter/episode 直接取原任务的 target/revision，不接受调用者声明；
5. 页身份：由注入分类器对本帧求值；没有分类器、或原控点没有可消费返回页即拒绝；
   分类之后、写盘之前由 verify_race_successor 重算两帧摘要，分类期间被改写的字节
   不能带着旧页身份写成已核赛果；
6. 一次写：story-race-result.json 独占创建，已存在即拒绝，不接管任何旧证据。

写入前先用消费侧同一判据自检，写后再逐字复核。本模块不点击设备、不核销原剧情
动作、不写队列账本；「原帧像素是否真是赛果页」仍需设备帧与真实分类器，写侧不能自证。
"""
import json
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

from daily_race_plan import NeedsReview
from legend_catalog_return import _claim
try:
    from .story_route import verify_story_request
    from .story_race_evidence import (frame_digest, selection_frame_digests,
                                      verify_selection_logs)
    # 复用只读投影同一套有界读取与链接纪律，不另写第二份证据读取器。
    from .story_race_status import (RETURN_FRAME, RETURN_PAGE_BY_CONTROL, RESULT_FRAME,
                                    RESULT_PAGE, SUCCESSOR_FILE, _plain_path, _read,
                                    verify_race_successor)
except ImportError:
    from story_route import verify_story_request
    from story_race_evidence import (frame_digest, selection_frame_digests,
                                     verify_selection_logs)
    from story_race_status import (RETURN_FRAME, RETURN_PAGE_BY_CONTROL, RESULT_FRAME,
                                   RESULT_PAGE, SUCCESSOR_FILE, _plain_path, _read,
                                   verify_race_successor)


def request_identity(queue_id,job,action):
    """与 run_main_race_selection / read_main_race_status 同一公式；只读，不重算哈希以外的证据。"""
    request=dict(queue_id=queue_id,job_id=job.id,content_sha256=sha256(
        json.dumps([job.kind,job.target,job.revision],ensure_ascii=False).encode("utf8")).hexdigest())
    return request,sha256(json.dumps(request,sort_keys=True).encode()+action.token.encode()).hexdigest()


def _saved_order(state_file,race_frame,return_frame):
    """只证明"原选人完成之后、赛果帧先于返回帧"的保存次序，不证明画面语义。"""
    def stamp(path,label):
        try:
            return Path(path).stat().st_mtime_ns
        except OSError as exc:
            raise NeedsReview(label+"不可读，禁止写出赛果回执") from exc
    if not stamp(state_file,"原选人完成状态")<=stamp(race_frame,"赛果帧")<=stamp(return_frame,"返回帧"):
        raise NeedsReview("赛果帧与返回帧保存次序早于原选人完成或彼此倒置")


def claim_race_result(queue,request,action,directory,*,race_frame,return_frame,read_page):
    """把本次原主线赛事的两帧写成一份回执；返回已落盘的同一份记录。

    read_page(frame)->页身份：由真实分类器给出，写侧不采信任何页面声明。
    """
    if not callable(read_page):
        raise NeedsReview("主线赛果写出缺少页面分类器，页身份不能由调用者声明")
    if type(race_frame) is not str or type(return_frame) is not str:
        raise NeedsReview("主线赛果只接受已保存帧的绝对路径")
    job,actions=verify_story_request(queue,request)
    head=next((a for a in actions if a.state!="verified"),None)
    if (job.kind!="main" or job.state!="active" or head is None or head!=action
            or action.state!="intent" or action.kind!="skip" or not action.token):
        raise NeedsReview("主线赛果只写给原任务的首个未决跳过动作")
    if action.control not in RETURN_PAGE_BY_CONTROL:
        raise NeedsReview("原控点没有可消费的返回页，拒绝写出赛果")
    directory=Path(directory).resolve()
    _plain_path(directory)
    request_data,request_id=request_identity(request.queue_id,job,action)
    identity="main:"+request_id
    anchor=queue.path.resolve().parent/"story-race-requests"/(request.queue_id+"-"+request_id)
    expected=dict(schema="story_race_request/1",request=request_data,job=asdict(job),
                  origin_action=asdict(action),directory=str(directory))
    try:
        bound=_read(anchor/"request.json")[0]
        started=_read(anchor/"started.json")[0]
    except (OSError,ValueError,TypeError) as exc:
        raise NeedsReview("原赛事请求锚点缺失或不可读，禁止写出赛果") from exc
    if bound!=expected or started!=expected:
        raise NeedsReview("原赛事锚点不属于本次原请求、原动作或本执行目录")
    state_file=directory/"story-race-selection.json"
    try:
        state,state_raw=_read(state_file)
    except (OSError,ValueError,TypeError) as exc:
        raise NeedsReview("原选人状态不可读，禁止写出赛果") from exc
    if state.get("identity")!=dict(schema="story_race_selection/1",request_identity=identity):
        raise NeedsReview("主线赛果不属于原选人请求")
    try:
        verify_selection_logs(directory,state,identity)
    except (OSError,ValueError,TypeError,KeyError) as exc:
        raise NeedsReview("原选人筛选或决定日志未核实，禁止写出赛果") from exc
    if state.get("status")!="completed":
        raise NeedsReview("原选人尚未完成，不能写出赛果回执")
    # 先把两帧的目录/命名/链接/大小核验并自行取摘要，再排除复用与保存次序倒置；
    # 只有这些都成立的帧才交给分类器，外部路径不会先进入 OCR。分类期间帧字节若
    # 被改写，下面的 verify_race_successor 会重算摘要并拒绝，旧字节的页身份不能
    # 记到新字节上。
    try:
        race_sha=frame_digest(directory,race_frame,RESULT_FRAME,"赛果帧")
        return_sha=frame_digest(directory,return_frame,RETURN_FRAME,"返回帧")
    except (OSError,ValueError,TypeError) as exc:
        raise NeedsReview("赛果帧或返回帧不属于原执行目录、为空或超出大小限制") from exc
    try:
        reused=selection_frame_digests(state)
    except (ValueError,TypeError,KeyError) as exc:
        raise NeedsReview("原选人帧摘要缺失，无法排除复用") from exc
    if race_sha in reused or return_sha in reused or race_sha==return_sha:
        raise NeedsReview("赛果帧或返回帧复用了原选人帧或彼此相同")
    _saved_order(state_file,race_frame,return_frame)
    race_page=read_page(race_frame)
    if race_page!=RESULT_PAGE:
        raise NeedsReview(f"赛果帧页身份不是{RESULT_PAGE}（{race_page}）")
    required=RETURN_PAGE_BY_CONTROL[action.control]
    return_page=read_page(return_frame)
    if return_page!=required:
        raise NeedsReview(f"返回帧页身份不是{required}（{return_page}），原动作无法消费")
    record=dict(schema="story_race_result/1",request_identity=identity,job=asdict(job),
                origin_action_token=action.token,requirements=state["requirements"],
                race=dict(frame=race_frame,sha256=race_sha,page=race_page))
    # "return" 是关键字，不能作关键字实参；仍是同一份记录字段。
    record["return"]=dict(frame=return_frame,sha256=return_sha,page=return_page,
                          chapter=job.target,episode=job.revision,
                          after_race_sha256=race_sha)
    # 写前自检：落盘的东西必须就是只读投影会判为 completed 的东西。
    try:
        verify_race_successor(directory,record,state,identity,job,action)
    except (OSError,ValueError,TypeError,KeyError) as exc:
        raise NeedsReview("待写出的主线赛果回执未通过消费侧判据") from exc
    # 分类期间原请求锚点或原选人状态若被改写，写前用同一有界读取再核对一次，
    # 不把过期身份落成回执；写后的逐字复核仍保留为最后一道。
    try:
        unchanged=(_read(state_file)[1]==state_raw
                   and _read(anchor/"request.json")[0]==expected
                   and _read(anchor/"started.json")[0]==expected)
    except (OSError,ValueError,TypeError) as exc:
        raise NeedsReview("原赛事请求锚点或原选人状态在分类期间不可读") from exc
    if not unchanged:
        raise NeedsReview("原赛事请求锚点或原选人状态在分类期间变化，禁止写出赛果")
    path=directory/SUCCESSOR_FILE
    try:
        _claim(path,record)
    except FileExistsError:
        raise NeedsReview("主线赛果回执已存在，禁止覆盖或接管") from None
    written=_read(path)[0]
    if written!=record or _read(state_file)[1]!=state_raw:
        raise NeedsReview("主线赛果写出期间原证据变化，回执需人工复核")
    return record
