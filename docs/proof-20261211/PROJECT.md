# 项目说明

本文件只写事实：能跑什么、怎么跑、边界在哪、代码有多少。无宣传语。

## 1. 一句话定位

Windows 上的《赛马娘》繁中服（`com.komoe.umamusumeofficial`，竖屏 720×1280）本地自动化控制台：MaaFramework 5.14.3 驱动 MuMu 12 模拟器执行育成、竞技场、每日竞赛等 PC 端重复操作，本地网页界面负责开关、排期、总闸、资源账本与日志。

## 2. 运行环境

| 项 | 实测值 |
| --- | --- |
| 操作系统 | Windows 10/11 x64（PowerShell + `.bat`/`.vbs` 启动） |
| Python | 3.15，路径 `F:\Python-3.15\python.exe`（`启动控制台.bat` 内固定） |
| 框架 | MaaFramework `maafw 5.14.3`（Python 绑定，随仓库 `py_libs/` 携带） |
| 识别/动作扩展 | 自研 MaaFramework Agent（`MaaUma/assets/agent`，自定义识别器与动作） |
| 模拟器 | MuMu 12，ADB 目标 `127.0.0.1:16416`，`adb.exe` 取自 `<盘符>:\MuMu\nx_main\adb.exe` |
| 游戏 | 繁中服 `com.komoe.umamusumeofficial`，竖屏 720×1280 |
| 控制台 | `http://127.0.0.1:8765`（仅回环，标准库 `ThreadingHTTPServer`，无 Web 框架） |
| 设备配置 | `device.local.json`（实例 ADB 地址等；缺失时任务停在「设备配置拒绝」） |
| 外部依赖 | 无网络依赖；通知可选 Webhook / SMTP |

启动与停止步骤见 README §4.2；首次使用（模拟器、串口地址、游戏包）见 README §4.3。

## 3. 可自动化任务

界面上共 11 个任务，按「要不要花资源」分三组。`跑不了` 表示执行流程尚未实机验收，界面会给出后端判定的阻断原因。

| 分组 | 任务 | 任务 ID | 入口 | 状态 |
| --- | --- | --- | --- | --- |
| 消耗资源 | 育成 | `train` | `培育_一键` | 可用；单次约 50 分钟，按次数上限停 |
| 消耗资源 | 队伍竞技场 | `arena` | `竞技场_单场` | 可用 |
| 消耗资源 | 每日竞赛 | `daily_race` | 功能 runner（`daily_race_run.py`） | 已验证功能，按难度目录 + 票数闸门执行 |
| 消耗资源 | 每日传奇竞赛 | `daily_legend` | 功能 runner（entries 空） | 跑不了（适配未验证） |
| 消耗资源 | 月度商店 | `monthly_shop` | 功能 runner（entries 空） | 跑不了（白名单/币种/价格待确认） |
| 不消耗 | 领取奖励 | `daily_reward` | `日常_领取礼物` + `日常_领取任务奖励` | 可用 |
| 不消耗 | 回到主页面 | `goto_main` | `回到主页面` | 可用 |
| 不消耗 | 剧情 | `story` | 功能 runner（entries 空） | 跑不了（解锁/跳过/领奖待验证） |
| 不消耗 | 全国巡演 | `nationwide_tour` | 功能 runner（entries 空） | 跑不了（场地/并发/轮换待确认） |
| 只看不跑 | 每日资源汇总 | `daily_report` | 账本汇总 | 可用，不发设备指令 |
| 只看不跑 | 巡演到时检查（本地） | `tour_check` | 本地检查 | 只读本地状态，不唤醒设备 |

育成的可调项：育成剧本、次数策略（每日/无限/单次）、每日次数上限、结算等待分钟、任务前先回主页。每日竞赛的可调项：对手模式/对手名、角色模式/角色名。

## 4. 四道闸门与安全策略

资源误花是这类工具的主要风险，因此「不许花宝石」被工程化成了四道彼此独立的闸门，任何一道不通就停：

1. **调用前拦截** — `tools/nav_lib.py` 的 `spend_guard`：进入任何会消耗资源的入口前核对资源与上下文。
2. **宝石页身份校验** — `tools/nav_lib.py` 的 `gem_screen` / `escape_gem`：确认当前确实停在宝石/道具购买页，能识别并退出。
3. **调度器准入** — `tools/webui/scheduler.py` 的 `_may_spend`，按 `SPEND_ALLOWED / FORBIDDEN / ASK` 三态判定：宝石一律禁止；TP / RP / 金币可花；**道具补充必须先问人**。
4. **静态检查** — `tools/check_pipeline.py` 对流水线 JSON 做静态 lint（节点引用、入口可达、闸门挂载）。

配套策略：`tools/feature_runtime.py` 用 `FEATURES` + `VERIFIED = {"daily_race"}` 维护「已验收」白名单，未在名单里的功能即便有代码也只能显示、不能经原始引擎入口运行（`/api/run` 会以 409 拒绝）。派发前先落 `inflight` 意图，崩溃后可续核，不重复派发。

## 5. 技术栈

| 层 | 选型 | 规模 |
| --- | --- | --- |
| 自动化内核 | MaaFramework 5.14.3（`py_libs/maafw-5.14.3`） | 随仓库携带 |
| 识别/动作 | 自研 Agent：自定义识别器 + 自定义动作（Python） | `MaaUma/assets/agent` |
| 流水线 | MaaFramework pipeline JSON + Python 驱动脚本 | `MaaUma/assets/resource`、`tools/*.py` |
| 控制台后端 | Python 标准库 `ThreadingHTTPServer`、SSE、SQLite | `tools/webui/server.py` 3987 行 / 206 736 B |
| 调度 | 自研 ALAS 式调度器（到点、队列、总闸、失败重试、账本） | `tools/webui/scheduler.py` 4131 行 / 223 686 B |
| 新界面 | 原生 JS + CSS 变量双主题（无框架） | `tools/webui/index.html` 3095 行 / 159 301 B |
| 旧界面（结构骨架） | Vue 3 + Element Plus（`vendor/` 内置，含许可证） | `tools/webui/skeleton.html` 2918 行 / 135 381 B |
| 资源账本 | JSON 账本 + SQLite（商店/巡演） | `_debug/resource_ledger.json`、`*.sqlite3` |
| 测试 | `unittest` | `tools/test_*.py` 328 个模块 |

## 6. 代码规模

统计方式：仓库无 `.git`（工作副本交付），用 `git ls-files --others --exclude-standard` 配合空索引复现「按 `.gitignore` 纳入版本管理」的文件集，共 **5770** 个文件。注意其中包含 `_delivery/_venvs`（2639 个三方包文件），因此另列「自研源码」口径。

| 口径 | 文件数 | 说明 |
| --- | --- | --- |
| 纳入版本管理 | 5770 | 含 `doc .md`、测试夹具、内置三方包 |
| 自研源码（剔除 `_delivery/_tmp/.tmp_chrome_probe/_backup/_pytmp_doc/tmp*`） | 2369 | 下表的分母口径 |

| 语言 | 文件数 | 行数 |
| --- | --- | --- |
| Python（`.py`） | 868 | 150 284 |
| JSON（`.json`） | 280 | 164 746 |
| 文本（`.txt`） | 822 | 27 529 |
| Markdown（`.md`） | 174 | 8 211 |
| HTML（`.html`） | 6 | 5 702 |
| JavaScript（`.js`） | 32 | 2 271 |
| ES Module（`.mjs`） | 11 | 1 286 |
| PowerShell（`.ps1`） | 1 | 55 |

测试：`tools/test_*.py` 共 **328** 个模块；`tools/` 下 Python 合计 147 858 行，其中测试与验证脚本占多数。仓库另有 `_debug` 12 788 个、`_research` 5 549 个取证文件（被 `.gitignore` 排除，不进版本库）。

## 7. 目录结构

| 路径 | 内容 | 纳入版本管理的文件数 |
| --- | --- | --- |
| `MaaUma/assets/` | 流水线 JSON、Agent 自定义识别/动作、模板图 | 196（`MaaUma` 全量） |
| `tools/` | 驱动脚本、闸门、调度器、控制台、测试 | 2005 |
| `tools/webui/` | 控制台（`server.py`、`scheduler.py`、`index.html`、`skeleton.html`、`vendor/`） | 含上 |
| `tools/nav/` | 导航与页面识别 | 含上 |
| `tools/check_pipeline.py` | 第四道闸门：流水线静态 lint | 1 |
| `tools/feature_runtime.py` | 功能白名单与阻断原因 | 1 |
| `docs/` | 架构、验收记录、契约文档（`architecture.md` 281 行） | 126 |
| `py_libs/` | 内置 Python 依赖（maafw、numpy、Pillow 等） | 1341（被忽略，随目录携带） |
| `_debug/` | 运行日志与实机取证（`webui.log`、`maa_log/`、各批次证据目录） | 12 788（被忽略） |
| `_research/` | 研究期原帧与目录数据 | 5 549（被忽略） |
| `_shots/` | 界面截图与 CDP 脚本 | 786（被忽略） |
| `_fixtures/` | 测试夹具 | 46（被忽略） |
| `_delivery/` | 交付物、历史报告、虚拟环境 | 5106 |
| 根目录 | `README.md`、`LICENSE`(GPL-3.0)、`THIRD_PARTY.md`、`device.local.json`、启停脚本 | 16 |

## 8. 明确不做 / 未验证

- 只支持 Windows + MuMu 12 + 繁中服竖屏 720×1280；其它分辨率、渠道服、模拟器未适配。
- 宝石默认不花，需要花的路径一律停了问人。
- 5 个任务的执行流程**未经实机验收**：每日传奇竞赛、月度商店、剧情、全国巡演（4 个功能 runner）与巡演到时检查（本地检查）。代码在、路由在，界面标 `跑不了` 并给出后端判定的原因，不能经原始引擎入口强跑。
- 育成的「其他剧本」选项置灰（未实测）。
