# MaaUma

基于 **MaaFramework** 驱动的《赛马娘 Pretty Derby（繁中服）》Windows 模拟器自动化助手，内置轻量级本地 Web 控制台（`http://127.0.0.1:8765`）。

> **⚠️ 早期预览版说明（v0.1）**
> 本次为首个公开版本，目前仅上传了部分核心代码与基础框架，**部分功能模块尚未完成或仍在实机调优中**。仓库当前主要面向代码结构展示与本地开发交流，暂不提供开箱即用的完整无人值守体验。

---

## 核心特性与当前进度

- **目标区服与设备**：繁中服（`com.komoe.umamusumeofficial`）· Windows + MuMu 模拟器（**720×1280 竖屏**）
- **技术栈**：Python 3.15 · MaaFramework `maafw 5.14.3` · 标准库 `ThreadingHTTPServer`（零第三方 Web 框架）

| 模块 | 当前状态 | 说明 |
| --- | --- | --- |
| **Web 控制台与调度器** | ✅ 基础可用 | ALAS 式 `next_run` 时间轴、TP/RP 资源账本推算、空闲释放与电源管理 |
| **回到主页 / 日常领奖** | ✅ 基础可用 | 礼物盒与日常任务奖励领取（pipeline JSON 通路） |
| **URA 育成托管** | 🚧 持续打磨 | 「开始 / 结算」两阶段 Python 状态机，局内托管给游戏自带「自主訓練培育」 |
| **队伍竞技场** | 🚧 开发中 | 已有 pipeline 与独立脚本，尚待完整接入调度器与真机闭环 |
| **每日竞赛 / 传奇 / 商店 / 巡演 / 剧情** | 🚧 未完成 | 处于分阶段重构与实机适配中，默认均保持关闭（`runnable=false`） |

---

## 安全红线与资源保护

自动化脚本涉及游戏内资源操作，本项目在设计上将**资源消耗权限**作为最高优先级约束，通过「四道闸」防止误花关键资产：

| 资源类型 | 默认策略 | 说明 |
| --- | --- | --- |
| **TP（体力）/ RP（竞技场点数）/ 金币** | ✅ 允许按规则消耗 | 仅在对应任务启用且账本校验通过时使用 |
| **恢复道具（TP / RP 药水等）** | ❓ 必须先确认 | 状态机识别到恢复弹窗即停手，不会自行使用 |
| **宝石 / 抽卡资源** | ❌ **绝对禁止** | 任何场景下一分不花（包含有偿/无偿宝石、转蛋等） |

**四道工程化防线**：
1. **状态机闸门（`spend_guard`）**：点击任何「确认消耗」按钮前再次核对屏幕文本。
2. **宝石硬闸（`gem_screen`）**：每轮 OCR 必检「宝石字样 + 花费动作词」，命中立即取消或返回（避免误拦「獲得 寶石×50」等结算奖励）。
3. **调度器闸门（`_may_spend`）**：在任务调度层硬性禁止高风险消耗任务自动排期。
4. **静态检查（`tools/check_pipeline.py`）**：对 pipeline JSON 进行静态扫描，提前揪出存在误触消耗风险或死链的节点。

---

## 系统架构

```text
 ┌──────────────────────────── Windows 本机 ────────────────────────────┐
 │                                                                       │
 │  启动器 (launcher.py)          Web 服务进程 (server.py :8765)         │
 │  ├── 启动控制台.vbs/.bat  ──▶  ├── HTTP + SSE 实时日志与状态          │
 │  └── 独立窗口打开控制台        ├── Engine：常驻 Controller/Tasker     │
 │                                ├── Scheduler：next_run 调度时间轴     │
 │                                └── 资源账本 (TP / RP 推算与锚定)      │
 │                                       │                │              │
 │                    ┌──────────────────▼──┐      ┌──────▼───────────┐  │
 │                    │ 通路 A：pipeline JSON│      │ 通路 B：Python    │  │
 │                    │ 声明式节点与候选链  │      │ 状态机 + 常驻 OCR │  │
 │                    └──────────────────┬──┘      └──────┬───────────┘  │
 │                                       └────────┬───────┘              │
 │                                                ▼                      │
 │                                      Agent 子进程 (资源校验/流水)      │
 └────────────────────────────────────────────────┼──────────────────────┘
                                                  │ ADB
                                       ┌──────────▼──────────┐
                                       │ MuMu 模拟器 (720p)  │
                                       └─────────────────────┘
```

为什么采用**双识别通路**？
- **通路 A（pipeline JSON）**：适合短链路、布局固定的界面（如回主页、领礼物、竞技场）。
- **通路 B（Python 状态机）**：适合 10+ 屏、动画过渡多、穿插随机弹窗的长流程（如育成开始与结算），每轮全屏 OCR 判屏，任意中断画面均可接续。

---

## 快速开始

> **注意**：由于版权与本机环境差异，仓库**不包含** `py_libs/` 依赖、游戏模板截图（`*.png`）、OCR 模型（`*.onnx`）及本机设备配置文件（`device.local.json`），需按以下步骤在本地补齐。

### 1. 环境准备

- **系统**：Windows（脚本依赖 `taskkill` / PowerShell 等 Windows 特性）
- **Python**：**CPython 3.15（64 位）**（扩展模块按 `cp315` 编译，请勿混用其他版本）
- **模拟器**：MuMu 模拟器，分辨率设置为 **720×1280（竖屏）**

如需指定特定 Python 3.15 目录，可设置环境变量 `MAA_CONSOLE_PYTHON_DIR`（绝对路径，不带引号）；未设置时默认读取 `PATH` 中的首个 `python.exe`。

### 2. 安装依赖

在仓库根目录将依赖安装到局部目录 `py_libs/`（不污染全局 Python 环境）：

```powershell
python -m pip install --target py_libs -r tools/release/requirements-observed.txt
$env:PYTHONPATH = "$PWD\py_libs"
python -c "import maa, numpy, PIL; print('deps ok')"
```

### 3. 补齐模板图与 OCR 模型

1. **OCR 模型（必需）**：
   从 MaaFramework 官方资产库 [MaaCommonAssets](https://github.com/MaaXYZ/MaaCommonAssets) 下载 `OCR/ppocr_v5/zh_cn/` 下的 `det.onnx` 与 `rec.onnx`，放入：
   - `MaaUma/assets/resource/model/ocr/det.onnx`
   - `MaaUma/assets/resource/model/ocr/rec.onnx`
   - （同目录的 `keys.txt` 已随仓库提供）

2. **游戏模板图片（按需补齐）**：
   使用自带截图与裁切工具从实机界面截取 1:1 模板至 `MaaUma/assets/resource/image/`：
   ```powershell
   # 1. 截取带坐标网格的原图
   python tools/gui.py shot 92_team_top --grid
   # 2. 按网格坐标裁切并生成预览
   python tools/crop.py --shot _shots/92_team_top.png --out MaaUma/assets/resource/image --crop team_btn_join=245,1030,230,120 --preview _debug/crops.png
   ```
   > 裁图规范见 [MaaUma/docs/命名约定.md](MaaUma/docs/命名约定.md)（请勿将红点、`NEW` 等会消失的元素裁入模板）。

### 4. 配置本机设备 (`device.local.json`)

- **方式 A（推荐）**：直接启动控制台，通过浏览器首次启动向导自动探测并生成配置。
- **方式 B（手动配置）**：复制示例文件并填写本机绝对路径：

```powershell
Copy-Item .\docs\device-config-prepare-20261207\device-config.example.json .\device.local.json
```

用 UTF-8（无 BOM）编辑 `device.local.json`：填写 `adb_executable`、`mumu_manager_executable` 的本机 `.exe` 绝对路径与 `instance_index`（`adb_address` 可留 `null` 由管理器自动查询）。

启动前设置环境变量：

```powershell
$env:MAA_DEVICE_CONFIG = (Resolve-Path -LiteralPath '.\device.local.json').Path
```

### 5. 启动与停止

| 操作 | 命令 / 方式 |
| --- | --- |
| **启动（静默无黑框）** | 运行 `启动控制台.vbs` |
| **启动（带终端日志）** | `python .\tools\webui\launcher.py` 或 `.\启动控制台.bat` |
| **默认浏览器打开** | `python tools/webui/launcher.py --browser` |
| **停止服务** | 双击 `停止控制台.bat` 或运行 `python tools/webui/launcher.py --stop` |
| **手动访问控制台** | 浏览器打开 `http://127.0.0.1:8765` |

**首次使用建议顺序**：等待日志输出 `✅ 就绪` → 在「设置 → 资源」核对并校准当前 TP / RP → 在「设置 → 育成」配置模式与轮次 → 在「概览 → 调度器」点击「启动」。

---

## 目录结构

```text
MaaUma/
├── 启动控制台.vbs / .bat      # 控制台快捷启动脚本
├── 停止控制台.bat             # 停止服务与清理进程
├── MaaUma/
│   ├── assets/
│   │   ├── interface.json     # ProjectInterface V2 配置
│   │   ├── agent/main.py      # 自定义识别与资源记录 Agent
│   │   └── resource/
│   │       ├── pipeline/      # 声明式任务流 JSON
│   │       ├── image/         # 游戏模板图（本地补齐，不入仓）
│   │       └── model/ocr/     # PP-OCRv5 模型（本地补齐，不入仓）
│   └── docs/                  # 结算链路笔记与模板命名约定
├── tools/
│   ├── webui/                 # Web 控制台服务端、调度器与前端页面
│   ├── nav_lib.py             # 状态机底座与红线安全闸门
│   ├── train_start.py         # 育成开始状态机（支持 --dry-run）
│   ├── train_settle.py        # 育成结算状态机
│   ├── ocr_server.py          # 常驻 OCR 识别服务
│   ├── check_pipeline.py      # pipeline JSON 静态检查工具
│   └── power.py / gui.py      # 模拟器电源管理与 ADB 调试工具
└── docs/                      # 架构说明、排障手册与开发规范
```

---

## 常用调试命令

运行 `tools/` 下的独立脚本前，请确保已设置 `$env:PYTHONPATH = "$PWD\py_libs"` 与 `$env:MAA_DEVICE_CONFIG`。

```powershell
python tools/webui/run_via_api.py --state              # 查看控制台运行状态
python tools/train_start.py --dry-run                  # 育成试跑（到 TP 确认框自动取消，不花体力）
python tools/ocr_dump.py                               # 抓取当前屏幕 OCR 文字与坐标
python tools/power.py status                           # 检查模拟器与游戏运行状态
python tools/check_pipeline.py                         # 静态检查 pipeline JSON 规范与红线风险
```

---

## 已知限制

1. **适用范围固定**：当前仅适配**繁中服**、**URA 剧本**与 **720×1280 竖屏**分辨率。
2. **资源为推算值**：TP / RP 仅在服务启动时通过 OCR 锚定一次，后续按恢复速率推算；若中途手动游玩，需在控制台重新校准。
3. **单实例串行**：同一时刻只允许执行一个任务，不支持多开。
4. **部分代码待整理**：本次为首个公开提交，仓库内尚有部分未完成的扩展模块与历史调试脚本（如 `tools/daily.py`、`tools/grid.py` 存在待修复问题），后续版本将逐步清理并补全实机验证。

---

## 延伸阅读

- [架构与关键设计决策](docs/architecture.md)
- [开发约定](docs/development.md)
- [排障手册](docs/runbook.md)
- [判屏铁律与断线恢复](docs/architecture.md)
- [实机证据包（2026-12-11）](docs/proof-20261211/申请回帖.md)

---

## 许可与声明

- **代码许可**：本项目自研代码基于 [GPL-3.0](LICENSE) 协议开源。
- **游戏素材**：`MaaUma/assets/templates` 与 `MaaUma/assets/resource/image` 所涉及的游戏截图与裁切模板版权归 **Cygames** 所有，**不随 GPL-3.0 一并授权**，仅供本地图像识别与学习交流使用，**严禁用于任何商业用途**。
- **第三方依赖**：依赖清单与上游许可证见 [THIRD_PARTY.md](THIRD_PARTY.md)（前端依赖许可证位于 `tools/webui/vendor`）。
