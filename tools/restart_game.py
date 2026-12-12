"""启动游戏并等到主页（游戏崩溃/闪退/没开时的恢复流程）。

用法:
  python tools/restart_game.py             # 启动 + 点过标题页 + 等主页
  python tools/restart_game.py --check     # 只体检：进程在不在

流程要点（都是实机踩出来的）：
  1. 进程不在 → monkey 拉起，等它起来；
  2. 标题页 / 点击画面 / 点任意处继续 → 点一下（繁中服启动后必须点一次才进游戏）；
  3. 下载 / Now Loading / 遊戲啟動中 → 只等，不点（乱点会打断加载）；
  4. 主页判定：TP资源栏 + 主页面独有入口（轉蛋 / 劇場 / 故事）；竞赛页的 TEAMRANK/選單不能单独算主页；
  5. 全程最多等 --timeout 秒，超时返回码 2。
"""

import argparse
from dataclasses import replace
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import nav_lib
from device import PKG, add_device_arguments, config_from_args, load_runtime_config, resolve_mumu_address
from device_config import DeviceConfigError
from game_maintenance import GameMaintenance, MAINTENANCE_RC, leave_maintenance
from task_input_gate import active_time

ROOT = Path(__file__).resolve().parents[1]


def adb(*args: str, config=None) -> str:
    cfg = load_runtime_config(config=config)
    if (not args or any(not isinstance(arg, str) or any(ord(c) < 32 for c in arg) for arg in args)
            or not args[0] or args[0].startswith("-")):
        raise DeviceConfigError("adb arguments: require command without target options")
    if args[:2] == ("shell", "input"):
        from task_input_gate import wait_ready
        wait_ready()
    address = resolve_mumu_address(config=cfg)
    result = subprocess.run([str(cfg.adb_executable), "-s", address, *args],
                            capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=60, shell=False)
    if args == ("shell", "pidof", PKG) and result.returncode == 1 and not result.stderr.strip():
        return ""
    result.check_returncode()
    return result.stdout.strip()


def alive(*, config=None) -> bool:
    return bool(adb("shell", "pidof", PKG, config=config))


def _run_ui(script, *args, timeout=None):
    result = subprocess.run([sys.executable, str(Path(__file__).with_name(script)), *args],
                            capture_output=True, text=True, encoding="utf-8", errors="replace",
                            timeout=timeout, env=nav_lib.env())
    if result.returncode == 2:
        raise DeviceConfigError(f"{script}: device configuration rejected")
    return result


def ocr_text() -> str:
    """保持原整屏 dump 的文本及坐标格式，供标题页判断使用。"""
    try:
        out = _run_ui("ocr_dump.py", timeout=90).stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""
    return "".join(out.upper().split())


def tap(x: int, y: int, wait: float = 2.0) -> None:
    from task_input_gate import wait_ready
    wait_ready()
    _run_ui("gui.py", "tap", str(x), str(y)).check_returncode()
    time.sleep(wait)


def at_home(text: str) -> bool:
    """Require home-only entry text plus the TP bar; TEAMRANK/menu also exist on race pages."""
    if "TP" not in text or "/100" not in text:
        return False
    return any(k in text for k in ("劇場", "剧场"))


def pending_home_card(blocks: list[dict]) -> bool:
    """主页育成卡挂着「培育結束前/確定因子前」= 待结算入口（不是结果页）。

    这种主页整屏文本里也含「培育結束」，以前会掉进下面的
    「疑似结算页但未能完整分类」判 rc2：结算预检直接放弃，那一局 15 TP 白挂。
    它其实是最正常的待结算状态——train_settle 自己会点卡片、读零倒计时、
    点「前往培育」进结果链，此处交棒才对。面板（含「自主訓練培育」）由上面的
    train_panel 分支先接，这里排除它。
    """
    t = "".join(str(b.get("text", "")) for b in blocks)
    if not any(k in t for k in ("培育結束前", "培育结束前", "確定因子前", "确定因子前")):
        return False
    if "自主訓練培育" in t:
        return False
    from train_start import home_training_button
    return home_training_button(blocks) is not None


def is_competition_page(text: str) -> bool:
    return ("自訂配對賽" in text or "隊伍競技場" in text
            or ("競賽活動" in text and "友誼賽" in text))


def is_loading(text: str) -> bool:
    # OCR dumps put coordinates between separate NOW / LOADING blocks and
    # may reverse their order. Both words still explicitly identify loading.
    return ("NOW" in text and "LOADING" in text) or any(k in text for k in (
        "NOWLOADING", "遊戲啟動中", "下載中", "連接中", "CONNECTING",
        "確認更新", "正在下載", "載入中",
    ))


def is_click_prompt(text: str) -> bool:
    return any(k in text for k in (
        "TOSTART", "TAP", "點擊畫面", "點擊繼續", "點擊", "開始遊戲", "開始",
        "CLICK", "TOUCH",
    ))


def is_spend_confirm(text: str) -> bool:
    """「將消耗 15TP 開始培育。確定要繼續嗎？」这类确认框。"""
    if "確定要繼續嗎" in text or "確定要花費" in text:
        return "消耗" in text or "花費" in text
    return False


def fg_is_game() -> bool:
    """前台窗口是不是游戏本体。"""
    import nav_lib
    return nav_lib.foreground_state()["kind"] == "game"


def wait_foreground_game(rounds: int = 8, interval: float = 1.0) -> bool:
    """轮询等游戏回到前台：每 interval 秒看一次，出现即返回 True。

    原来是 monkey 拉起后一律硬睡 8 秒 —— 游戏 2 秒就起来时白等 6 秒，
    没起来时也照样只等 8 秒。改成 1 秒一轮、总预算仍是 8 轮×1 秒。
    """
    for _ in range(rounds):
        time.sleep(interval)
        if fg_is_game():
            return True
    return False


def recover_foreground(*, config=None) -> None:
    """把前台抢回游戏；已明确在 Launcher 时直接启动指定游戏。"""
    import nav_lib
    state = nav_lib.foreground_state()
    if state["kind"] == "launcher":
        adb("shell", "monkey", "-p", PKG, "-c", "android.intent.category.LAUNCHER", "1", config=config)
        if not wait_foreground_game():
            print("⚠️ 8 秒内没回到前台，交给下一轮重试", flush=True)
        return
    adb("shell", "cmd", "statusbar", "collapse", config=config)
    time.sleep(1)
    adb("shell", "input", "keyevent", "KEYCODE_HOME", config=config)
    time.sleep(1.5)
    adb("shell", "monkey", "-p", PKG, "-c", "android.intent.category.LAUNCHER", "1", config=config)
    if not wait_foreground_game():
        print("⚠️ 8 秒内没回到前台，交给下一轮重试", flush=True)


def main(argv=None, *, config=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--preserve-settlement", action="store_true",
                    help="结算任务启动时保留游戏内结果页，交给结算状态机")
    ap.add_argument("--preserve-training-start", action="store_true",
                    help="育成开局时将已识别的剧本选择页交给开局脚本")
    ap.add_argument("--timeout", type=float, default=300.0)
    add_device_arguments(ap)
    args = ap.parse_args(argv)
    try:
        cfg = config_from_args(args, config=config)
        if args.check:
            running = alive(config=cfg)
            print("进程:", "运行中" if running else "不存在")
            return 0 if running else 1
        address = resolve_mumu_address(config=cfg)
        cfg = replace(cfg, adb_address=address)
        with nav_lib.configured_navigation(cfg):
            return _restart(args, cfg)
    except DeviceConfigError as exc:
        print(f"设备配置拒绝: {exc}")
        return 2
    except (OSError, subprocess.SubprocessError):
        print("设备操作失败")
        return 1


def _restart(args, config) -> int:
    if not alive(config=config):
        print("游戏未运行，启动中…", flush=True)
        adb("shell", "monkey", "-p", PKG, "-c", "android.intent.category.LAUNCHER", "1", config=config)
        # 等进程真正起来
        for _ in range(30):
            time.sleep(2)
            if alive(config=config):
                break
        else:
            print("❌ 拉起后进程仍未出现", flush=True)
            return 3
        print("进程已启动，等待画面…", flush=True)
    else:
        print("游戏进程已在，检查是否在主页…", flush=True)

    deadline = active_time() + args.timeout
    clicks = 0
    unknown_streak = 0
    last_report = 0.0
    fg_fixes = 0
    if args.preserve_settlement:
        # tools 目录只需补一次；原来在 while 体内每轮 insert，轮次多了 sys.path
        # 会被同一个路径反复撑长。
        sys.path.insert(0, str(ROOT / "tools"))
    while active_time() < deadline:
        import nav_lib
        foreground = nav_lib.foreground_state()
        if foreground["kind"] == "transition":
            time.sleep(.2)
            continue
        if foreground["kind"] != "game":
            fg_fixes += 1
            print(f"前台不是游戏（第 {fg_fixes} 次）→ 收起通知栏并重新拉起", flush=True)
            if fg_fixes > 3:
                print("❌ 连续抢不回前台，放弃", flush=True)
                return 4
            recover_foreground(config=config)
            continue
        text = ocr_text()
        now = time.time()

        # Loading illustrations can contain dialogue such as 辛苦了. Wait
        # before any page classification or navigation, within the deadline.
        if is_loading(text):
            unknown_streak = 0
            if now - last_report > 15:
                print("⏳ 加载中，等待…", flush=True)
                last_report = now
            time.sleep(4)
            continue

        from connection_recovery import idle_words, child_checkpoint, REVIEW_RC, child_has_pending
        if idle_words(text) or child_has_pending():
            if child_checkpoint():
                return 0
            if idle_words(text):
                return REVIEW_RC

        if at_home(text):
            print("✅ 已到主页", flush=True)
            return 0

        # OCR text dumps may miss 劇場; use the existing bounded home-card
        # classifier before treating 培育結束前 on the home card as a result page.
        try:
            import nav_lib
            from train_start import is_home_screen
            home_blocks = nav_lib.ocr()
            if leave_maintenance(home_blocks, nav_lib.tap_at):
                return MAINTENANCE_RC
            if is_home_screen(home_blocks):
                print('✅ 通过底部导航及培育卡识别主页', flush=True)
                return 0
        except DeviceConfigError:
            raise
        except Exception:
            pass

        if '研究量條提升' in text and '因子研究' in text:
            import nav_lib as _nl
            # 不起目录：TemporaryDirectory 建的目录在沙箱里是 0o700，不可写/不可删，
            # shot() 静默失败、退出时 rmtree 抛 PermissionError；帧直接落 %TEMP% 根，
            # uuid4 唯一名避让并发，finally 只 unlink。
            path = str(Path(tempfile.gettempdir()) / f'uma-research-{uuid.uuid4().hex}.png')
            try:
                if not _nl.shot(path):
                    return 2
                blocks = _nl.ocr_saved_frame(path, (0, 0, 720, 1280))
                button = _nl.research_increase_continue(blocks)
                if button is None:
                    print('⚠️ 因子研究提示未识别到唯一继续按钮，保留现场', flush=True)
                    return 2
                if args.preserve_settlement:
                    print('✅ 识别结算途中的因子研究提示，保留现场交给结算脚本', flush=True)
                    return 0
                _nl.tap_at(*_nl.center(button), '因子研究进度 → 继续', wait=3)
                continue
            finally:
                Path(path).unlink(missing_ok=True)

        if args.preserve_training_start:
            try:
                import nav_lib
                from train_start import classify
                blocks = nav_lib.ocr()
                state = classify(blocks)
                joined = "".join(str(b.get("text", "")) for b in blocks)
                normalized = joined.translate(str.maketrans('确认载入这份赛竞预约毕', '確認載入這份賽競預約畢'))
                if (('確認載入我的賽程表' in normalized and '要載入這份我的賽程表' in normalized)
                        or ('競賽預約完畢' in normalized and '已載入我的賽程表' in normalized)):
                    print('✅ 识别赛程弹窗，保留现场交给育成开局脚本', flush=True)
                    return 0
                if state in ("uma", "inherit", "team") and any(w in joined for w in ("選擇培育賽馬娘", "選擇培育赛馬娘", "選擇繼承賽馬娘", "編組支援")):
                    print("✅ 识别育成编组页，保留现场交给开局脚本", flush=True)
                    return 0
                if state in ("final_confirm", "spend_confirm") and "最後確認" in joined and "開始自主訓練培育" in joined:
                    print("✅ 识别育成最终确认，交给开局脚本检查费用；预检不确认消费", flush=True)
                    return 0
                if state == "scenario" and "無人島" in joined:
                    print("✅ 识别无人岛剧本选择页，保留现场交给育成开局脚本", flush=True)
                    return 0
                if state == "training" and "自主訓練培育" in joined:
                    # 育成面板有两种：已经跑完待结算（培育結束 / 倒计时 0:00:00），和
                    # 正在后台跑（倒计时非 0）。原先两者一并要求「培育結束」，进行中的
                    # 育成会被当成未知画面连等 8 次预检后整轮作废；而 train_start 的
                    # training 分支本来就会把它放后台退回主页，交棒才是不猜坐标的做法。
                    ended = "培育結束" in joined or any(
                        "0:00:00" in (b.get("text") or "").replace("：", ":")
                        for b in blocks)
                    if ended:
                        print("✅ 识别待结算育成面板，交给育成开局脚本转交结算", flush=True)
                    else:
                        print("✅ 识别进行中的育成面板，交给育成开局脚本放后台", flush=True)
                    return 0
                if state == "auto_train" and "自主訓練培育" in joined and "培育結束" in joined:
                    print("✅ 识别待结算育成面板，交给育成开局脚本转交结算", flush=True)
                    return 0
            except DeviceConfigError:
                raise
            except Exception:
                pass

        if args.preserve_settlement:
            # Only hand off on distinctive pages; loading/title and unknown
            # frames must not be mistaken for a ready settlement state.
            # （sys.path 已在循环外补过 tools 目录，这里只做已被缓存的 import。）
            from train_settle import classify_settlement_text
            try:
                import nav_lib
                blocks = nav_lib.ocr()
                from train_start import is_home_screen
                if is_home_screen(blocks):
                    print("✅ 通过底部导航及培育卡识别主页", flush=True)
                    return 0
                state = classify_settlement_text(blocks)
                if state is None and pending_home_card(blocks):
                    print("✅ 识别主页待结算育成卡（培育結束前），交给结算脚本点卡进面板", flush=True)
                    return 0
            except DeviceConfigError:
                raise
            except Exception:
                state = None
            if state in {"train_panel", "history", "train_end", "skill_page", "train_evo", "train_awaken",
                         "evo_animation", "train_rank", "factor", "detail", "reward1", "reward2", "end_page", "reward_receipt", "event_reward"}:
                print(f"✅ 识别待结算页面 {state}，保留现场交给结算脚本", flush=True)
                return 0

        if (is_competition_page(text) and not any(k in text for k in ("繼續", "關閉", "確定"))
                and not any(k in text for k in ("培育結束", "培育结束", "評價分數", "獲得報酬"))):
            print("竞赛页已确认 → 点底部「主頁面」标签", flush=True)
            tap(355, 1215, 3)
            continue

        # The title screen may ask to download additional game data. Confirm
        # only when the exact download title, explanatory text, cancel, and a
        # unique bounded OK are all recognized from the same fresh frame.
        if '下載資料' in text and '將下載追加資料' in text:
            import nav_lib as _nl
            # 帧落 %TEMP% 根，不起 0o700 目录（同上）。
            path = str(Path(tempfile.gettempdir()) / f'uma-download-{uuid.uuid4().hex}.png')
            try:
                if not _nl.shot(path):
                    return 2
                modal = _nl.ocr_saved_frame(path, (80, 370, 560, 520), 2)
                button = _nl.ocr_saved_frame(path, (370, 780, 300, 110), 3)
                joined = _nl.text_of(modal)
                matches = [b for b in button if str(b.get('text') or '').strip().upper() == 'OK'
                           and float(b.get('score') or 0) >= .6
                           and 460 <= _nl.center(b)[0] <= 580 and 800 <= _nl.center(b)[1] <= 860]
                if ('下載資料' not in joined or '將下載追加資料' not in joined or '取消' not in joined
                        or any(w in joined for w in ('寶石', '宝石', '消耗', '回復', '回复')) or len(matches) != 1):
                    print('⚠️ 下载弹窗未能安全确认，保留现场', flush=True)
                    return 2
                _nl.tap_at(*_nl.center(matches[0]), '下载追加游戏资料 → OK', wait=4)
                continue
            finally:
                Path(path).unlink(missing_ok=True)

        # Startup promotion animation has the same explicit skip icon as the
        # login-reward animation; never open the advertised gacha itself.
        if '特選轉蛋舉辦中' in text:
            import nav_lib as _nl
            # 帧落 %TEMP% 根，不起 0o700 目录（同上）。
            path = str(Path(tempfile.gettempdir()) / f'uma-promo-{uuid.uuid4().hex}.png')
            try:
                if not _nl.shot(path):
                    return 2
                title = _nl.ocr_saved_frame(path, (80, 0, 560, 200), 2)
                target = _nl.login_reward_skip_from_frame(path, title, startup_promo=True)
                if target is None:
                    print('⚠️ 宣传动画跳过按钮未确认，保留现场', flush=True)
                    return 2
                _nl.tap_at(*target, '启动宣传动画 → 跳过', wait=4)
                continue
            finally:
                Path(path).unlink(missing_ok=True)

        if '限時特賣開放' in text and '前往限時特賣' in text:
            import nav_lib as _nl
            # 帧落 %TEMP% 根，不起 0o700 目录（同上）。
            path = str(Path(tempfile.gettempdir()) / f'uma-sale-{uuid.uuid4().hex}.png')
            try:
                if not _nl.shot(path):
                    return 2
                modal = _nl.ocr_saved_frame(path, (60, 370, 600, 520), 2)
                joined = _nl.text_of(modal)
                cancel = [b for b in modal if str(b.get('text') or '').strip() == '取消'
                          and float(b.get('score') or 0) >= .7
                          and 150 <= _nl.center(b)[0] <= 250 and 800 <= _nl.center(b)[1] <= 860]
                if not ('限時特賣開放' in joined and '前往限時特賣' in joined and len(cancel) == 1):
                    print('⚠️ 限时特卖邀请取消按钮未确认，保留现场', flush=True)
                    return 2
                _nl.tap_at(*_nl.center(cancel[0]), '限时特卖邀请 → 取消', wait=3)
                continue
            finally:
                Path(path).unlink(missing_ok=True)

        if '未讀郵件' in text and '請前往用戶中心確認' in text:
            import nav_lib as _nl
            # 帧落 %TEMP% 根，不起 0o700 目录（同上）。
            path = str(Path(tempfile.gettempdir()) / f'uma-mail-{uuid.uuid4().hex}.png')
            try:
                if not _nl.shot(path):
                    return 2
                modal = _nl.ocr_saved_frame(path, (60, 370, 600, 520), 2)
                joined = _nl.text_of(modal)
                cancel = [b for b in modal if str(b.get('text') or '').strip() == '取消'
                          and float(b.get('score') or 0) >= .7
                          and 150 <= _nl.center(b)[0] <= 250 and 800 <= _nl.center(b)[1] <= 860]
                if not ('未讀郵件' in joined and '請前往用戶中心確認' in joined and len(cancel) == 1):
                    print('⚠️ 邮件提醒取消按钮未确认，保留现场', flush=True)
                    return 2
                _nl.tap_at(*_nl.center(cancel[0]), '未读邮件提醒 → 取消', wait=3)
                continue
            finally:
                Path(path).unlink(missing_ok=True)

        if '確認活動' in text and '要移動至活動頁面嗎' in text:
            import nav_lib as _nl
            # 帧落 %TEMP% 根，不起 0o700 目录（同上）。
            path = str(Path(tempfile.gettempdir()) / f'uma-event-{uuid.uuid4().hex}.png')
            try:
                if not _nl.shot(path):
                    return 2
                modal = _nl.ocr_saved_frame(path, (60, 370, 600, 520), 2)
                joined = _nl.text_of(modal)
                cancel = [b for b in modal if str(b.get('text') or '').strip() == '取消'
                          and float(b.get('score') or 0) >= .7
                          and 150 <= _nl.center(b)[0] <= 250 and 800 <= _nl.center(b)[1] <= 860]
                if not ('確認活動' in joined and '要移動至活動頁面嗎' in joined and len(cancel) == 1):
                    print('⚠️ 活动弹窗取消按钮未确认，保留现场', flush=True)
                    return 2
                _nl.tap_at(*_nl.center(cancel[0]), '活动邀请 → 取消', wait=3)
                continue
            finally:
                Path(path).unlink(missing_ok=True)

        # 跨日/活动弹窗链（變更日期 → 登入獎勵 → 公告）会盖住主页。
        # 2026-11-03 整夜卡死在这套窗上：每 5 分钟 "没能进入游戏主页"。
        try:
            import nav_lib as _nl
            _done = _nl.dismiss_daily_popup()
            if _done:
                print(f"  {_done}", flush=True)
                continue
        except DeviceConfigError:
            raise
        except Exception:
            pass

        # 被顶下线 / 连不上服务器：「連線整合錯誤 · 由於已在其他裝置上登入」这类框。
        # 2026-11-02 09:11 加：以前这种文本会掉进下面的「返回」兜底，点 (80,1080) 无效，
        # 于是整夜卡死。现在直接交棒给 nav_lib.relogin()（返回標題 → TAP TO START → 主页）。
        if any(w in text for w in ("已在其他裝置上登入", "已在其他设备上登入",
                                   "連線整合錯誤", "连线整合错误")):
            print("⚠️ 检测到掉线（其他裝置登入/連線整合錯誤），自动重登…", flush=True)
            try:
                sys.path.insert(0, str(ROOT / "tools"))
                import nav_lib as _N
                print("  " + _N.relogin(timeout=min(args.timeout, 240)), flush=True)
            except GameMaintenance:
                return MAINTENANCE_RC
            except DeviceConfigError:
                raise
            except Exception as exc:
                print(f"  重登异常：{type(exc).__name__}: {exc}", flush=True)
            continue

        # 安全阀：消耗 TP/RP 的确认框，一律取消，绝不盲点确认
        if is_spend_confirm(text):
            print("⚠️ 检测到消耗资源的确认框，已点「取消」（不会替你花 TP）", flush=True)
            tap(201, 1180, 4)
            continue

        # A generic TAP/開始 may appear on a result animation or button, not
        # just the title screen. In settlement mode only an explicit title
        # prompt is safe to advance before handing control to the state machine.
        title_prompt = any(k in text for k in ("TAPTOSTART", "CLICKTOSTART", "TOUCHTOSTART"))
        if is_click_prompt(text) and title_prompt:
            unknown_streak = 0
            clicks += 1
            # 2026-11-03 14:25 实测：点屏幕中央 (360,640) 连续 5 次都推不动标题页，
            # 有效落点 (360,900) 已实机验证；连续未推进时停止，不轮换猜点。
            if clicks > 4:
                print("⚠️ 标题页连续未推进，保留现场停止", flush=True)
                return 2
            sx, sy = (360, 900)
            print(f"标题/点击页，点击第 {clicks} 次 → ({sx},{sy})", flush=True)
            tap(sx, sy, 6)
            continue

        if args.preserve_settlement and any(k in text for k in (
                "技能獲得完畢", "技能获得完毕", "已獲得技能", "已获得技能")):
            print("✅ 识别技能获得完成页，交给结算脚本关闭并继续", flush=True)
            return 0

        if args.preserve_settlement and "前往主頁面" in text and ("開放賽馬娘故事" in text or "开放赛马娘故事" in text):
            print("✅ 识别育成收尾页，交给结算脚本返回主页", flush=True)
            return 0

        if args.preserve_settlement and any(k in text for k in (
                "評價分數", "評價分数", "統計成績", "统计成绩", "獲得報酬",
                "亲密度等级", "親密度等级", "辛苦了", "培育結束", "培育结束")):
            # 明确的培育结束页有「关闭/再次培育」两个选项；交给
            # train_settle 的安全处理器，只关闭，不点击再次培育。
            if "再次培育" in text and any(k in text for k in ("培育結束", "培育结束")):
                print("✅ 识别培育结束页，交给结算脚本安全关闭", flush=True)
                return 0
            print(f"⚠️ 疑似结算页但未能完整分类，保留现场停止，不猜点；OCR={text[:800]}", flush=True)
            return 2

        # 结算/结果链（2026-11-03 19:56 手工实证）：评价页 → 粉丝页 → 道具页 →
        # 「辛苦了」页，底部中央一直是「繼續」，连点能一路推回主页。
        # 以前这里认不出来，只能盲点底部空白 (360,1250)，正好避开按钮 → 卡死。
        if any(k in text for k in ("評價分數", "評價分数", "統計成績", "统计成绩",
                                    "獲得報酬", "亲密度等级", "親密度等级",
                                    "辛苦了", "培育結束", "培育结束")):
            print(f"⚠️ 发现疑似育成结果页，禁止主页预检推进；保留现场停止。OCR={text[:800]}", flush=True)
            return 2

        if args.preserve_settlement:
            unknown_streak += 1
            if unknown_streak < 8:
                print(f"⏳ 结算启动遇到未知画面，等待加载（{unknown_streak}/8），不点击", flush=True)
                # 8 轮预算不变，单轮从 4s 收到 1s：未知画面多半是切场动画，
                # 1s 一轮能早 3s 认出，总预算仍按 8 轮算够用。
                time.sleep(1.0)
                continue
            print("⚠️ 结算启动画面持续未知，保留现场停止，不做试探点击", flush=True)
            return 2

        # Unknown screens can be delayed settlement pages or destructive dialogs.
        # Wait for a recognized state; generic text and blank-space taps are unsafe.
        unknown_streak += 1
        if unknown_streak >= 8:
            print("⚠️ 主页预检画面持续未知，保留现场停止，不做试探点击", flush=True)
            return 2
        print(f"⏳ 主页预检遇到未知画面，等待加载（{unknown_streak}/8），不点击", flush=True)
        # 同上：8 轮预算不变，单轮 4s → 1s（总 8s，省 24s 才放弃）。
        time.sleep(1.0)
        continue

    print("⚠️ 超时未到主页", flush=True)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
