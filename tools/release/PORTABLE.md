# C11/C12 标准库隔离保护回归

本入口解决一个具体测试可移植性缺口：故事“原 next/skip 未决日志阻止新角色请求”是文件身份、完成状态、摘要和 SQLite 队列合同，不需要读取私人历史日志或 OCR 原帧。原测试 `tools/test_story_character_start.py` 的历史回归完整保留；本目录补可公开携带的逻辑回归入口，不改业务实现和原测试断言。

从项目根目录执行：

```powershell
python -B tools/release/portable_check.py --manifest tools/release/manifest-portable.json
python -B tools/release/test_portable_check.py
python -B tools/release/test_check.py
python -B tools/release/check.py --manifest tools/release/manifest-portable.json
```

运行器按固定清单读取 9 个业务源码和 1 个专用测试，逐个核对 allowlist、路径安全及 SHA256，只把这些文本源码写入新建临时目录。子进程以 `-I -S -B` 启动，不借用 PYTHONPATH、site-packages 或本地依赖目录。测试实际创建临时 JSON 日志、保护登记与 SQLite 队列，核 pending next/skip、未知来源、错误身份、摘要变化、漏项及旧队列未决都被原业务入口拒绝，并核文件字节不变、未新建请求库；正向用例只证明逻辑完成态可以创建临时请求且不能覆盖重建。

这些数据是明确标注的逻辑夹具，不是游戏日志或图证；没有生成任何图片。测试中的网络连接、监听及子进程动作直接失败。完成态夹具不证明任何真实角色已读完，也不改变本机历史登记。

隔离过程结束会删除自身临时目录，仅向 stdout 输出结果。缺 allowlist 条目返回 1，无法安全读取或执行返回 2；不得用移除保护或跳过测试换取通过。故障注入回归只在临时源码副本移除未决拒绝分支，要求隔离合同失败，原业务文件不变。

`contract_passed` 仅指这个非视觉保护合同；`release_ready` 始终为 false。最终全候选检查仍有真实硬编码等失败，不能用本入口退出 0 替代它。manifest-portable.json 是原629条清单加显式新项的独立候选，原 manifest.json 及旧失败报告保留。它不是完整可安装包；商店展示目录 JSON、设备配置加载、图证测试分离及授权仍有缺口。

现有 dependency 版本见 INSTALL.md；没有下载或安装依赖。默认设备示例仍不被运行时加载，配置示例存在不等于迁移完成。完整干净安装、模型/OCR、设备E2E及 Git 历史仍未验证。第三方和项目许可必须另行核实，不自动发布。

本轮逐项审阅和执行证据保留在本地 `portability-20261207/REPORT.md`；报告、审计清单和日志不进入发布候选。
