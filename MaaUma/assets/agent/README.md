# Agent

MaaFW 的 Agent 侧（Python），负责 Pipeline 做不到的两件事：**资源判断**和**记录**。

## 启动

由 `interface.json` 声明，MaaPiCli / 通用 UI 自动拉起：

```json
"agent": {
    "child_exec": "python",
    "child_args": ["../agent/main.py"]
}
```

运行时 MaaFW 会把连接 identifier 作为 `sys.argv[1]` 传入，
`AgentServer.start_up(identifier)` → `join()` → `shut_down()`。

> 注意：`child_exec: "python"` 要求 `python` 在 PATH 里，且该环境能 `import maa`。
> 若用的是隔离库目录，请把 `PYTHONPATH` 设成 `<项目根>\py_libs` 后再启动 UI，
> 或把 `child_exec` 改成绝对路径的 python.exe。

## 已注册组件

### 1. 自定义识别 `资源可用`

数字资源闸门。ROI 内 OCR 出 `当前/上限`，当前值落在 `[min, max]` 才命中。

```json
"竞技场_检查RP": {
    "recognition": "Custom",
    "custom_recognition": "资源可用",
    "custom_recognition_param": "{\"min\": 1}",
    "roi": [420, 20, 190, 60],
    "action": "DoNothing",
    "next": ["竞技场_报名"],
    "on_error": ["竞技场_RP不足退出"]
}
```

**这是消耗型操作的安全闸门**：RP/TP 为 0 时流程自然失败退出，而不是继续点按钮。

### 2. 自定义动作 `记录资源`

OCR 顶部资源栏，把 RP / TP / 宝石追加写入 `logs/resources.jsonl`：

```json
"日常_记录资源": { "action": "Custom", "custom_action": "记录资源" }
```

## 为什么用 Agent 而不是纯 Pipeline

Pipeline 的 `OCR` + `expected` 只能判断「文本在不在」，做不了：

- 把 `3/5` 解析成数字再做比较（`资源可用`）
- 写日志、做跨任务的状态累积（`记录资源`）

这些交给 Agent，Pipeline 保持声明式。

## 调试

```powershell
$env:PYTHONPATH = "<项目根>\py_libs;<项目根>\MaaUmassetsgent"
python -c "import main"     # 只验证注册，不启动服务
```
