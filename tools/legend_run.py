"""每日传奇流程编排；注入证据适配器，真实设备入口仍关闭。"""
import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
import os

ROOT = Path(__file__).resolve().parents[1]
# 原局证据源：默认随部署根（生产语义不变）；同一设备/迁移场景必须用 LEGEND_PENDING_ROOT
# 显式传入真实工作区根，使 live398 未决证据可读可复核，不得依赖调用方 cwd 偶然指对。
PENDING_ROOT = Path(os.environ.get("LEGEND_PENDING_ROOT") or ROOT)
PENDING_DIRECTORIES = (PENDING_ROOT / "_research/feature-evidence/live398/automatic-race-after-modal",)
if os.environ.get("P6_LEGEND_PROVENANCE"):
    # 子进程溯源标记（默认关闭，纯打印，不改变任何分支）：证明被调用的是本包自己的子入口。
    print(f"LEGEND_RUN_PROVENANCE={Path(__file__).resolve()}", flush=True)

try:
    from .daily_race_plan import NeedsReview, game_day, LegendCard, choose_legend
    from .legend_driver import LegendDriver, LegendAdapters
    from .feature_runtime import is_unverified_feature
    from .legend_outcome import legend_exit_code
except ImportError:
    from daily_race_plan import NeedsReview, game_day, LegendCard, choose_legend
    from legend_driver import LegendDriver, LegendAdapters
    from feature_runtime import is_unverified_feature
    from legend_outcome import legend_exit_code


def run_legend(store, *, adapters, read_settings, clock=None, max_steps=4):
    """调用方持排他锁；最多完成一个原局，不自动重试或初始化账本。

    完整目录和已选目标必须由真实适配器证明；当前可见文字观察不满足此协议。
    原提交意图只核扣，已核扣原局只核果；终态返回，不循环到下一局。
    """
    if type(adapters) is not LegendAdapters:
        raise NeedsReview("传奇流程缺少明确的证据适配器集合")
    if type(max_steps) is not int or not 1 <= max_steps <= 4:
        raise NeedsReview("传奇流程阶段预算必须为1至4")
    clock = clock or (lambda: datetime.now(timezone.utc))
    driver = LegendDriver(store,read_settings=read_settings,clock=clock)
    # Validate the clock even when an already-completed record can return immediately.
    now=driver.submitter._now()
    today=game_day(now)
    snapshot=driver.snapshot()
    record=snapshot.latest
    if record is not None and record.run.day>today:
        raise NeedsReview("传奇流程时钟早于原记录")
    if record is not None and record.run.phase=="completed" and record.run.day==today:
        return {"status":"completed","game_day":record.run.day}
    for _ in range(max_steps):
        if record is None or record.run.phase in ("completed","cancelled"):
            step=driver.prepare_once(snapshot,read_catalog=adapters.read_catalog)
            if step.phase!="prepared":
                return {"status":step.phase,"game_day":today,"reason":step.reason}
        else:
            step=driver.advance_once(record,adapters=adapters)
        record=step.record
        if record is None:
            raise NeedsReview("传奇阶段缺失原局，不猜测恢复")
        if step.phase=="completed":
            return {"status":"completed","game_day":record.run.day}
        snapshot=driver.snapshot()
        if snapshot.latest!=record:
            raise NeedsReview("传奇流程阶段切换前原局已变化")
    raise NeedsReview("传奇阶段预算耗尽；保留原局，不自动重试")


def run_legend_script(store, *, adapters, read_settings, clock=None, max_steps=4, emit=print):
    """Injected script boundary; emit an explicit outcome, never translate review into rc0."""
    result=run_legend(store,adapters=adapters,read_settings=read_settings,
                      clock=clock,max_steps=max_steps)
    code=legend_exit_code(result)
    emit(json.dumps(result,ensure_ascii=False))
    return code


def name_request_rc(result):
    # A selected detail is not a race completion.
    return 11 if result["status"] == "not_found" else 2


def run_name_request(path, digest, *, name_parent=None, select=False,
                     name_navigation=None, reader=None):
    """正式 CLI 和同进程父 Engine 共用姓名入口和结果语义。"""
    from legend_name_run import run_named_legend
    from legend_store import LegendStore
    from legend_saved_ocr import SavedCatalogOCR
    from daily_device_source import read_device_source
    from task_input_gate import wait_ready

    root = ROOT
    if reader is None:
        local = None

        def reader():
            nonlocal local
            if local is None:
                local = SavedCatalogOCR(root / "MaaUma/assets/resource")
            return local

    def read(frame, roi, *, scale):
        return reader().ocr_saved_frame(frame, roi, scale=scale)

    def recognize(image, *, only_rec):
        return reader().recognize_image(image, only_rec=only_rec)

    def settings():
        return json.loads((root / "tools/webui/scheduler.json").read_text(encoding="utf8"))["settings"]

    selection = {}
    if name_parent is not None:
        selection = dict(select=True, parent=name_parent)
    elif select:
        if name_navigation is None:
            from types import SimpleNamespace
            import nav_lib
            name_navigation = SimpleNamespace(shot=nav_lib.shot)
        selection = dict(select=True, nav=name_navigation)
    return run_named_legend(path, expected_sha256=digest,
        store=LegendStore(root / "tools/webui/state/legend.sqlite3"),
        pending_directories=PENDING_DIRECTORIES, guard=lambda: not is_unverified_feature("daily_legend"),
        wait_ready=wait_ready, read_settings=settings, read_current_source=read_device_source,
        ocr_saved_frame=read, recognize_image=recognize, **selection)


SEQUENCE_CURSOR="sequence-cursor.json"
SEQUENCE_CURSOR_SCHEMA="legend_sequence_cursor/1"


def _read_sequence_cursor(path,today):
    """读原顺序游标；未来游戏日的游标不能沿用。缺文件表示首次从首项开始。"""
    if not path.exists():return None
    state=json.loads(path.read_text(encoding="utf8"))
    digest=state.get("layout_digest")
    if (state.get("schema")!=SEQUENCE_CURSOR_SCHEMA
            or type(state.get("last_key")) is not str or not state["last_key"]
            or type(state.get("day")) is not str or not state["day"]
            or type(digest) is not str or len(digest)!=64
            or any(c not in "0123456789abcdef" for c in digest)):
        raise NeedsReview("顺序游标结构不符，需重新核对")
    if state["day"]>today:raise NeedsReview("顺序游标来自未来游戏日")
    return state


def _write_sequence_cursor(path,today,target,digest):
    path.write_text(json.dumps(dict(schema=SEQUENCE_CURSOR_SCHEMA,day=today,
        last_key=target,layout_digest=digest),ensure_ascii=False,indent=2),encoding="utf8")


def _advance_sequence_cursor(directory,today):
    """只按已完成的原顺序选择推进游标；非顺序选择不动游标。"""
    journal=directory/"selection.json"
    if not journal.exists():return
    state=json.loads(journal.read_text(encoding="utf8"))
    sequence=state.get("sequence")
    if state.get("target_mode")!="sequence" or type(sequence) is not dict:return
    _write_sequence_cursor(directory/SEQUENCE_CURSOR,today,state["target"],
        sequence["layout_digest"])


def _sequence_cards(nav,frame):
    """同帧核对排序控件与完整卡框，返回顺序列表、列表身份和卡框索引。

    未取到姓名的卡不是目标，其余位置保留；身份重复交给 choose_legend 判。
    """
    from legend_catalog_navigate import read_legend_card_names_saved
    from legend_catalog_ocr import read_legend_catalog_controls
    from legend_plan import _layout
    try:
        read_legend_catalog_controls(frame,ocr_saved_frame=nav.ocr_saved_frame)
        observed=read_legend_card_names_saved(frame,ocr_saved_frame=nav.ocr_saved_frame)["cards"]
    except ValueError as exc:
        raise NeedsReview("传奇列表控件或姓名未核实，不能顺序选人") from exc
    cards=tuple(LegendCard(card["name"],card["name"],0,card["row"],card["column"],False)
                for card in observed if card["name"])
    if not cards:raise NeedsReview("传奇首屏完整卡姓名全未核实，不能顺序选人")
    ordered,digest=_layout(cards,True)
    boxes={(card["row"],card["column"]):card["box"] for card in observed}
    return ordered,digest,boxes


def run_sequence_legend(nav,directory,*,guard,wait_ready,restart_home,today,clock=None):
    """顺序选对手：首屏目录取游标之后的目标，再交既有单票比赛链。

    语义取离线 legend_plan/choose_legend：每行从左到右、再下一行、末尾回到首项。
    游标只在完成一局后推进。首屏没有原游标目标、或列表身份变化一律抛，不猜位置。
    """
    from legend_selected_run import run_selected_legend
    from legend_return_select import read_selected_name_detail
    from task_click_chain import _write_journal
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    journal=directory/"selection.json"
    state=None
    if journal.exists():
        state=json.loads(journal.read_text(encoding="utf8"))
        if state.get("target_mode")!="sequence":
            raise NeedsReview("同日本目录已有非顺序选择，不混用选择方式")
        if state["status"]=="error":raise NeedsReview(state.get("error") or "原顺序选择未决，不重放")
    if state is None:
        from legend_catalog_navigate import LegendCatalogNavigation
        if guard() is False:raise NeedsReview("传奇执行门禁拒绝")
        route=LegendCatalogNavigation(nav,directory/"entry",clock=clock)
        for _ in range(8):
            step=route.advance_once()
            if step in ("catalog_ready","exhausted"):break
            time.sleep(1)
        else:raise NeedsReview("传奇入口未到已核列表，不重复入口")
        if step=="exhausted":return {"status":"exhausted","tickets_after":0}
        if guard() is False:raise NeedsReview("传奇执行门禁拒绝")
        wait_ready()
        source=route.observation["evidence"]
        ordered,digest,boxes=_sequence_cards(nav,source)
        cursor=_read_sequence_cursor(directory/SEQUENCE_CURSOR,today)
        if cursor is not None and cursor["layout_digest"]!=digest:
            raise NeedsReview("传奇首屏列表身份变化，需重新核对顺序游标")
        choice=choose_legend(list(ordered),"sequence",
            last_key=cursor["last_key"] if cursor is not None else None,scan_complete=True)
        if choice.status!="selected":
            raise NeedsReview("顺序选择未给出目标："+(choice.reason or choice.status))
        x,y,w,h=boxes[(choice.card.row,choice.card.column)]
        state=dict(schema="legend_new_select/1",target_mode="sequence",status="intent",
            target=choice.card.name,source=source,point=[x+w/2,y+h/2],failures=0,
            sequence=dict(layout_digest=digest,cursor_before=cursor,visible_cards=len(ordered),
                last_key=cursor["last_key"] if cursor is not None else None))
        _write_journal(journal,state)
        if guard() is False:raise NeedsReview("传奇执行门禁拒绝")
        wait_ready();nav.tap(x+w/2,y+h/2,wait=4)
    if state["status"]=="intent":
        while state["failures"]<3:
            if guard() is False:raise NeedsReview("传奇执行门禁拒绝")
            wait_ready();frame=str(directory/("detail-"+uuid4().hex+".png"))
            if nav.shot(frame) is not True:raise NeedsReview("传奇顺序详情截图失败")
            try:
                detail=read_selected_name_detail(frame,target_name=state["target"],
                    ocr_saved_frame=nav.ocr_saved_frame)
            except ValueError:
                state["failures"]+=1;_write_journal(journal,state)
                if state["failures"]<3:time.sleep(2)
                continue
            if guard() is False:raise NeedsReview("传奇执行门禁拒绝")
            state.update(status="completed",selected_frame=frame,tickets_before=1,new_verified=None,
                race_summary=detail["detail"]["race_summary"])
            _write_journal(journal,state)
            break
        else:
            state.update(status="error",error="顺序目标详情三次未核实")
            _write_journal(journal,state)
            raise NeedsReview(state["error"])
    result=run_selected_legend(nav,directory/"race",selection=state,guard=guard,
        wait_ready=wait_ready,restart_home=restart_home)
    _advance_sequence_cursor(directory,today)
    return result


def main(argv=None, *, name_navigation=None, name_parent=None):
    """解析正式入口；同进程父任务可传入自有的姓名选择导航能力。"""
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine-owned",action="store_true",
                        help="预留串行引擎父进程持锁入口；当前未开放")
    parser.add_argument("--new-run-dir", help="本游戏日的持久化目录（顺序与NEW共用同一布局）")
    parser.add_argument("--name-request", help="指定姓名原请求；默认仅保存帧观察交接")
    parser.add_argument("--select-name", action="store_true",
                        help="执行或续接姓名单次选择；新点击要求同进程父Engine导航")
    parser.add_argument("--name-request-sha256", help="父Engine持有的原姓名请求摘要")
    args=parser.parse_args(argv)
    if is_unverified_feature("daily_legend"):
        raise NeedsReview("每日传奇尚未完成自动实机验收，执行门禁未开放")
    import os
    if not args.engine_owned:
        raise NeedsReview("传奇实机入口必须由唯一父Engine监督")
    if name_parent is not None:
        if not args.select_name or name_navigation is not None:
            raise NeedsReview("同进程父许可只能用于原指定姓名选择")
    elif (not os.environ.get("MAAUMA_LOADING_URL") or not os.environ.get("MAAUMA_LOADING_KEY")
            or os.environ.get("MAAUMA_LOADING_PARENT_RECOVERY") != "1"):
        raise NeedsReview("传奇实机入口必须由唯一父Engine监督")
    from daily_race_settings import normalize_daily_settings
    from task_input_gate import wait_ready, request_checkpoint_recovery
    root=ROOT
    if args.name_request or args.name_request_sha256 or args.select_name:
        if not args.name_request or not args.name_request_sha256 or args.new_run_dir:
            raise NeedsReview("指定姓名必须同时给出原请求及摘要，不能混用持久化目录")
        result = run_name_request(args.name_request, args.name_request_sha256,
                                  name_parent=name_parent, select=args.select_name,
                                  name_navigation=name_navigation)
        print(json.dumps(result,ensure_ascii=False),flush=True)
        return name_request_rc(result)
    from legend_new_run import run_new_legend
    from legend_pending_admission import require_no_pending_original
    require_no_pending_original(PENDING_DIRECTORIES)
    import nav_lib
    today=game_day(datetime.now(timezone.utc))
    # 对手选择方式在第一次门禁时钉死：中途改设置即判变化，不让同一次运行换分支。
    mode=None
    def guard():
        nonlocal mode
        config=json.loads((root/"tools/webui/scheduler.json").read_text(encoding="utf8"))["settings"]
        fields=normalize_daily_settings({"daily_legend":config.get("daily_legend",{})})["daily_legend"]
        if mode is None:
            if fields["mode"] not in ("new","sequence"):
                raise NeedsReview("此实机链只接受顺序或仅NEW对手；其他模式尚未验收")
            mode=fields["mode"]
        if (fields["enabled"] is not True or fields["mode"]!=mode
                or fields["character_mode"]!="sequence"):
            raise NeedsReview("此实机链要求启用的对手方式与顺序选人不变；其他模式尚未验收")
        if game_day(datetime.now(timezone.utc))!=today:raise NeedsReview("传奇运行已跨游戏日")
        wait_ready()
    guard()
    directory=Path(args.new_run_dir) if args.new_run_dir else root/"tools/webui/state/legend_new"/today
    if mode=="sequence":
        result=run_sequence_legend(nav_lib,directory,guard=guard,wait_ready=wait_ready,
            restart_home=request_checkpoint_recovery,today=today)
    else:
        result=run_new_legend(nav_lib,directory,guard=guard,wait_ready=wait_ready,
            restart_home=request_checkpoint_recovery)
    print(json.dumps(result,ensure_ascii=False),flush=True)
    return 0 if result.get("status") in ("completed","exhausted") else 2



def cli(argv=None, *, name_parent=None):
    try:
        return main(argv, name_parent=name_parent)
    except NeedsReview as exc:
        print(str(exc), flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(cli())
