# 开发约定（摘要）

> 本文件是压缩摘要：只讲怎么起服务、怎么加一个任务、怎么调试。红线与判屏铁律见 [架构与关键约束](architecture.md)。

## 一、起服务

先备依赖与设备配置（`PYTHONPATH` 必须带 `py_libs`，裸跑 `python server.py` 会 `ModuleNotFoundError: maa`）：

```powershell
python -m pip install --target .\py_libs MaaFw Pillow
$env:PYTHONPATH = "$PWD\py_libs"
Copy-Item .\docs\device-config-prepare-20261207\device-config.example.json .\device.local.json
# 用 UTF-8 无 BOM 填 adb_executable / mumu_manager_executable / instance_index
$env:MAA_DEVICE_CONFIG = (Resolve-Path -LiteralPath '.\device.local.json').Path
```

起停用 `启动控制台.vbs`（静默）/ `启动控制台.bat`（带日志）/ `停止控制台.bat`；控制台在 `http://127.0.0.1:8765`。等价命令是 `python tools\webui\launcher.py` 与 `--stop`。

**改动生效方式不一样**：`server.py`、`scheduler.py`、`MaaUma/assets/**`、`agent/main.py` 必须重启服务（资源包只在 `Engine.boot()` 加载一次）；`index.html` 刷新页面即可；`train_*.py`、`nav_lib.py` 下次任务自动生效。重启会中断在跑的任务，"开始"阶段被打断那一局就白开了。

## 二、加一个任务

五处都要动，少一处就"点了没反应"或"调度器不认识"。

1. **pipeline 入口**：在 `MaaUma/assets/resource/pipeline/` 加节点，入口名就是 `entries` 里的名字。`next` 是**候选集**——命中一个子节点跑完即结束，剩余候选不再续跑；`timeout` 是"等 next 命中的耐心"，不是本节点超时。模板图不能含会消失的元素（红点/`NEW`/活动横幅）。
2. **注册到调度器**：`scheduler.py` 的 `DEFAULT_TASK_DEFS` 加一条，`id` 稳定不改。`require_match` 的语义是"'没东西可领'算不算正常结果"——领奖/收菜填 False，必须做到的事填 True；`delay_after_success_minutes` 一次性任务填 0、周期任务填周期。
3. **消耗类任务额外一步**：在 `_may_spend()` 里明确站队，并在 `SPEND_ALLOWED` / `SPEND_FORBIDDEN` 里对齐红线。默认 `enabled=True`，但 `user_armed` 默认 False，所以新功能上线不会立刻自己花钱。
4. **说明文字**：设置页灰字来自 `help` 字段，不用改前端；只有需要新设置项时才动 `index.html` 与 `DEFAULT_SETTINGS` 白名单。
5. **验证**：先离线（下节），再真机单跑，最后看它能不能被调度器挑中。

改完 pipeline 一定先跑静态检查：`python tools\check_pipeline.py`。

## 三、调试

**离线优先**（不连游戏、不花资源，全部可用）：

```powershell
python tools\check_pipeline.py              # pipeline 结构 / 红线 / 死节点
python _debug\scripts\test_train_fsm.py     # 调度器状态机纯逻辑
python _debug\scripts\test_runs.py          # 留档原子写与"不编造字段"
python _debug\scripts\demo_navtrace.py      # 轨迹录制与回放
python tools\replay.py --trace latest --diff-only   # 判屏回归（改了 classify 必跑）
```

判屏回归的口径：只重放 `classify()`，`replay.py` 把会碰设备的入口换成"一调就炸"的哨兵，所以**在判屏路径里引入副作用会立刻报错**——这是故意的。

**真机按代价从低到高**：

```powershell
python tools\power.py status            # 设备就绪
python tools\run_task.py 回到主页面      # 通路 A 冒烟，不花钱
python tools\train_start.py --dry-run   # 通路 B 冒烟，到 TP 确认框取消
python tools\train_settle.py --dry-run  # 结算冒烟，结算本就不花资源
```

以上都过了，才去点界面上会花 TP/RP 的按钮。

**现场看屏别猜**：`python tools\ocr_dump.py`（可 `--roi x,y,w,h`、`--shot 名`）拿真实文字与坐标，对照 `classify()` 的关键词看为什么没命中。关键词只写"单个文字框里能完整出现"的词并带简繁变体（OCR 会把繁体认成简体、把相邻字拆框）。

**加判定时的排位**：花钱确认最先 → 具体页面（独占特征强的往前）→ 弹窗兜底最后。加完必须跑回归。

**日志**：`_debug/webui.log` 是第一现场（UTF-8，超 20MB 轮转）；`_debug/maa_log/` 是引擎侧匹配与错误。用 `Select-String -Path _debug\webui.log -Pattern "错误|失败|❌|⚠️" | Select-Object -Last 30` 摘尾部。

## 四、坐标与 ROI

优先级：OCR 找到文案再点它的框 → 模板匹配点中心 → 固定坐标。用固定坐标必须同时满足"该屏判定已成立"、"该位置在本页不漂"、"附近没有花钱按钮"（底栏右侧就是「轉蛋」）。

ROI 是 720×1280 下的既成事实，**别把倒计时框进数字 ROI**（会和数值粘成一串没法解析）。改完坐标用 `--dry-run` 走一遍再上真机。

## 五、提交前自检

`check_pipeline.py` 通过；新增确认框分支过了 `spend_guard()`；新判定排在弹窗兜底之前；异常路径 fail-closed；拿不到的字段留空；写死的坐标带注释说明是哪一屏哪个按钮；注释写清"为什么"（至少一行事故原因）；四个离线测试全绿；想清楚这次改动要不要重启服务。
