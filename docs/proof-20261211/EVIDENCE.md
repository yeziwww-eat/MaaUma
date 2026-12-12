# 已跑过的链路与证据位置

本文件列出这个项目**已经实际跑通**的链路、证据落在哪、用什么测试模块复现，以及哪些功能因为证据不足而关闭。

证据分三类，目录都被 `.gitignore` 排除（不进版本库，随工作副本留存）：

- `_debug/` — 运行日志、原帧、`result.json`、`events.jsonl`（实机取证主体）
- `_research/` — 研究期原帧与目录数据
- `_delivery/` — 交付报告与离线复验包

## 1. 每日竞赛 NORMAL 端到端（实机）

真实设备上跑完的完整链路：赛事列表导航 → 当日难度目录采集 → 设 NORMAL → 排期派发 → 引擎串行执行 → 逐场结算 → 票数 3→2→0 两批结清。

| 环节 | 证据 |
| --- | --- |
| 链路说明与限制 | `docs/d2-d8-normal-e2e-20261208.md` |
| 首批结算回执（3→2） | `_debug/daily-normal-e2e/9f1295a166dc4410bb60e9415429f448/presubmit-settle-0b832bfaf7f5-result.json` |
| 第二批结算回执（2→0） | `_debug/daily-normal-e2e/9f1295a166dc4410bb60e9415429f448/presubmit/second-6023488872c8-result.json` |
| 引擎作业 ID | 首批 `0b832bfaf7f5`，第二批 `6023488872c8`；原账本末批 `completed`，汇总 2 场 |
| 复现测试 | `tools/test_daily_normal_e2e.py`、`test_daily_normal_production.py`、`test_daily_normal_resume.py`、`test_daily_normal_single_result.py` |

该链路之外的旁证：`test_daily_batch_*`（6 个模块）覆盖批量计划、提交、对账、摘要；`test_daily_quota_boundary.py`、`test_daily_final_confirmation.py` 覆盖票数与提交前确认边界。

## 2. 剧情解锁入队与 P6 确认框核验（实机 + 离线复验）

两段分开取证：

**(a) 入队走查（实机）** — `_debug/story-new-20261208-final/`：`result.json` 记录 8 个检查点（tour-lobby → tour-home-icon → home → story-category → character-list → display-settings → new-selected → sorted-list），`stdout.log` 带 6 条 `native_input_receipt` 原生点击回执（每帧含 SHA256 与前帧绑定），结束时 `controller_count=1`、`production_paused=true`、`protected_unchanged=true`，并在首卡属于保护名单时主动停在角色名单（`status=stopped_protected_first`）。

**(b) 主线目录观察（实机）** — `_debug/story-main-p6-20261208-live/`：`result.json` 5 个检查点至 `status=catalog_observed`，`events.jsonl` 含 `controller_created`、`ocr_bound_same_controller`、`foreground`（游戏包前台复核）。

**(c) 最终 OK 确认框的绑定契约（离线复核）** — `_delivery/p6-final-ok-binding-20261209/REPORT.md`：切换「無語音」后唯一 OK 框的受控点 `[517,833]`，旧框沿用旧坐标零派发、错话帧、两张付款帧、未知回执全部拦截；P6 套件 42 项通过，剧情套件共 662 项通过。产物含 `boundary-probe.json`、`frame-probe.json`、`formal-write.diff`、`story-regression.json`。

复现测试：`tools/test_train_settle_story_unlock.py`、`test_story_unlock_notice.py`、`test_story_*`（共 40 余个模块）。

## 3. 每日竞赛难度重取证（浏览器受信输入 + 目录时效）

`_debug/d2-browser-difficulty-20261208/`：`run-04` 走通正式页面的难度选择、保存、刷新回读与同一隔离 Scheduler 入队。难度下拉由 Chrome 原生键盘选择，`change` 事件 `isTrusted=true`；两次 `POST /api/settings` 均 200，刷新后 `GET /api/settings` 回读 `moonlight / normal / enabled=true`。产物含 `browser.json`（动作与网络）、`http.json`（请求响应）、`scheduler-before-browser.json` / `-after-browser.json`、`child-launch.json`、`child-stop.json`。

同一目录另有目录时效验证：已归档目录 `moon-catalog-20261208-6da83...` 取证时间 2026-12-08 05:05:26，缓存于 2026-12-09 05:00 到期；旧目录 `replayed` 退出 0 且在日界与实际时刻均被拒（`catalog-timeline.json`）。

复现测试：`tools/test_daily_difficulty_catalog.py`、`test_daily_difficulty_http.py`、`test_daily_settings_backend.py`。

## 4. 商店预览（离线回放 + 目录完整性）

`_debug/shop-horseshoe-preview-20261208/`：`evidence.py` 是只读入口，`replay` 回放整批、`inspect-list` 逐店核对首尾与排序、`inspect-frame` 复核单帧。报告固定保留 `catalog_complete=false`、`ranking_confirmed=false`、`can_submit=false` 三个保守标志；同价锚色、同余额同币种检查、相邻 OCR 行锚分别输出。三店（彩虹/黄金/白银）逐店来源与边界见 `HANDOFF.md` 表格，含 86/87 段复核。

复现测试：`tools/test_shop_quantity_preview.py`、`test_shop_clover_preview_offer.py`、`test_shop_*`。

## 5. 全国巡演到时检查（实机观察 + 验收数据）

`_debug/tour-observe-20261208/acceptance-20261208/`：`acceptance.json`、`audit.json`、`events.jsonl` 与 `request/tour.sqlite3` 一并留存；保护清单在运行前后做 SHA256 比对（见 `_debug/story-main-p6-20261208-live/result.json` 的 `protected_before`）。

复现测试：`tools/test_tour_due_preflight.py`、`test_tour_due_controls.py`、`test_tour_history_integrity.py`。

## 6. 本次取证时跑的一次育成（2026-12-11 18:18）

录屏与截图所在地那轮控制台（`127.0.0.1:8899`）上真实触发的一次运行：日志记录 `执行：育成` → 识别主页 → 接管既有育成且不重复扣 TP → 起跑，28 秒后回 `ok: true`，任务进「待命」并排下次。相关行在 `_debug/webui.log`（同一实例的运行日志）与 `SHOTS.md` 第 7 张截图里；原始结果 JSON 见该实例任务页「上次运行结果」（`{"ok": true, "duration": 28}`）。

同一轮还能看到待命期间 `TP 74/100`、`引擎状态 idle`、`游戏进程 是`、`画面尺寸 720×1280`、`最近错误 —`。

## 7. 育成连续两班端到端（2026-12-11）

同一晚接着跑了两班，两次都是调度器到点自己派发的：没有手动点「立即运行」，也没有在待命里插队，`run_now` 全程没用过。

| 班次 | 排期到点（`settle_due`） | 实际派发 | 派发方式 | 结果 |
| --- | --- | --- | --- | --- |
| 第 2 次（`done_today` 1→2） | 21:21:04 | 21:21:05 | 调度器到点，差 1 秒 | `ok:true`，308s |
| 第 3 次（`done_today` 2→3） | 22:26:33 | 22:26:34 | 调度器到点，差 1 秒 | `ok:true`，332s |

两班都把整条结果链走完了，一步没跳：读面板计时到零 → 点「前往培育」→ 选人/历史页 OK → 买技能（预设 / 灵感Lv / 降序 / 循环加点）→ 觉醒技能与进化（勾选、決定、推进进化动画）→ `RANK` → `factor` → `detail` → `reward1` → `reward2` → 育成活动 Pt 报酬 → `refill_confirm` → 点「前往主頁面（不再次培育）」→ 回主页收尾。两班都是先回主页才落结算，没有停在结果页。

`done_today` 按 1→2→3 递增，配额满（3/3）之后调度器自己把下一次排到次日刷新点并停手，22:32:05 之后再无派发、无空转重试。

TP 只扣了一次：真正起跑的那一局在确认框上扣 30（21:27:17 `[TRAIN_TP_COST] 30`），随即断线未核（21:27:21 `connection_pending`，付了钱的确认没被证实就不重放），恢复后走接管分支（21:31:32「交由调度器接管」、21:31:33「不重复扣记 TP」），该次接管的 `train_tp_cost` 为 `null`，账本不记第二笔。读屏序列 63 → 34 → 39（21:26:27 / 21:44:32 / 22:26:43），30 的差值只出现一次。

期间修掉两个根因，都在 `bce12ba` 里：

1. `tools/restart_game.py` 原来把「进行中」和「已结束待结算」并成同一个条件——两种面板都要求出现「培育結束」，于是正在后台跑的育成被当成未知画面，连等 8 次预检后整轮作废。现在拆成两支：进行中的走「交给开局脚本放后台」退回主页，已结束的走「转交结算」，各认各的判据。
2. `tools/webui/server.py` 用 `rc == 0` 判成败，而 rc 6「育成已在后台跑、本次只是接管、不重复扣 TP」本来就是正常结果，会被判成失败并假报「未匹配到目标节点」。改成 `rc == 0 or (rc == 6 and _training_start)`，与调度器口径一致。不修这一条，22:26 那一班接管就会被记成失败。

| 环节 | 证据 |
| --- | --- |
| 两次到点派发与全链时序 | `_debug/webui.log` 21:21:05–21:32 与 22:26:34–22:32:05 两段 |
| `settle_due`=21:21:04 / 22:26:33、`done_today` 1→2、`inflight` 变 true | `_debug/settle_watch.jsonl`（20:47–21:41 每 2 分钟只读轮询）、`_debug/settle_2111_evidence.md` 时间线表 |
| 两班结束帧 | `_debug/loading/2d4b0405cc25.png`（21:26:11）、`_debug/loading/c8c6ca61414f.png`（22:32:03） |
| 两班结果本体 | `_debug/runs.json` 末三条：21:26:12 与 22:32:05 两班均 `ok:true`（中间 21:27:21 的 `connection_pending` 是下一局开局断线待核，不是本班失败），且 `tp_spent` 为 `null`、`tp_spent_evidence` 为 `unknown`（接管未重复扣费） |
| 配额满后停手 | `_debug/webui.log` 22:32:05「今日育成已完成 3 次，下次自动开始：2026-12-12 05:00」；`tools/webui/scheduler.json` 的 train 段 `done_today=3`、`settle_due=null`、`next_run=2026-12-12 05:00:00`、`inflight=false`，之后无新派发 |
| 两个根因的修复 | 提交 `bce12ba`：`restart_game.py` 进行中/待结算分叉、`server.py` rc 6 计入成功 |

复现测试：`tools/test_train_tp_pending_takeover.py`（随 `bce12ba` 新增，钉住「未决带钱、只补记一次、连续未决不丢、新费用不被旧值覆盖」）。

## 8. 资源账本与闸门（实机 + 单元）

账本落盘 `_debug/resource_ledger.json`（含 `.bak`），TP/RP 逐条记录并带校准时间；宝石页识别与退出见 `tools/nav_lib.py` 的 `gem_screen` / `escape_gem`；调度器 `_may_spend` 三态判定与 `SPEND_ALLOWED/FORBIDDEN/ASK` 常量由 `tools/test_spend_*`、`test_arena_shop_guard.py`、`test_arena_shop_logic.py` 覆盖；流水线静态闸门见 `tools/check_pipeline.py`。

## 9. 因证据不足而关闭的功能（默认不开）

`tools/feature_runtime.py` 的 `VERIFIED` 白名单当前只有 `daily_race`。下列功能代码、界面、调度路由都在，但与 `VERIFIED` 无关——未验收就保持关闭，界面显示 `跑不了` 并给出后端判定的原因，`/api/run` 以 409 拒绝原始入口强跑：

| 任务 | 当前状态 | 缺口 |
| --- | --- | --- |
| 每日传奇竞赛 | `adapter_pending` | 真实目录、目标与赛果适配未验收 |
| 月度商店 | `adapter_pending` | 逐店兑换白名单、币种与价格未确认 |
| 剧情 | `adapter_pending` | 免费解锁、跳过、领奖与完成标记未验收；确认框坐标已离线核实，但设备会话与第 3 话免费凭证仍缺 |
| 全国巡演 | `adapter_pending` | 场地、人数、并发、轮换与实际时长未确认 |
| 巡演到时检查（本地） | 只读 | 仅核对本地到时状态，设备执行未开放 |

另外两处保守处理：育成的「其他剧本」选项置灰（未实测）；宝石兜底默认关闭，需要花的路径一律停下问人。

## 10. 复现方式

离线用例可直接跑（`PYTHONPATH=tools;py_libs`）：

```powershell
& F:\Python-3.15\python.exe -B -m unittest -v test_daily_normal_e2e test_train_settle_story_unlock test_shop_quantity_preview
```

全量测试模块 328 个，均在 `tools/test_*.py`。实机链路需要 MuMu 12 + 实例 1 的 `device.local.json`，并按 `docs/` 下对应文档的前置条件（生产调度暂停、租约释放、账本结清）执行。
