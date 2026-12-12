# C11/C12 本地候选安装与检查

本目录不启动设备、服务或调度器。67项实机E2E与五功能验收没有因本工具而完成。目前不能承诺在干净机器直接启动。

## 现有安装证据

本机Python为3.15.2；版本依据现存py_libs的METADATA/WHEEL，并非猜测或生成的lock：

| 发行包 | 版本 | wheel标签 |
|---|---|---|
| MaaFw | v5.14.3，安装约束规范化为5.14.3 | py3-none-win_amd64 |
| MaaAgentBinary | 1.0.1 | py3-none-any |
| numpy | 2.5.4 | cp315-cp315-win_amd64 |
| Pillow | 13.0.0 | cp315-cp315-win_amd64 |
| StrEnum | 0.4.15 | py3-none-any |

MaaFw声明Python>=3.9及maaagentbinary/numpy/strenum依赖；numpy要求>=3.12，Pillow要求>=3.11。项目实际导入PIL，故Pillow也明确列入requirements-observed.txt。本目录检查器只需Python标准库。

requirements-observed.txt是现有版本记录，没有依赖解析锁、wheel哈希锁或索引可用性保证。以后在独立新目录、选定可信软件源和目标Python后，可使用：

```powershell
python -m pip download --only-binary=:all: --dest .\wheelhouse -r .\tools\release\requirements-observed.txt
python -m pip install --no-index --find-links .\wheelhouse --target .\py_libs -r .\tools\release\requirements-observed.txt
```

本轮未执行这两条命令、未安装依赖。不要在现有py_libs上覆盖安装；任一版本缺失就停止并记录，不自行换版本或编造lock。先核目标Python/Windows架构和wheel标签；依赖包与wheelhouse不列入候选。干净安装、启动验证均尚未完成，安装成功也不代表允许启动设备。

## 配置与路径限制

按根 README §4.2 配置设备。当前候选包含 README 指向的 [设备配置示例](../../docs/device-config-prepare-20261207/device-config.example.json) 和 `tools/device_config.py`。示例的两个可执行文件字段为空，实例与地址为空值。由使用者填写本地配置，并通过进程级 `MAA_DEVICE_CONFIG` 显式传入。实际 `device.local.json` 及其同名备份留在本机。

- 本目录的 `device-local.example.json` 是早期迁移草稿，仍使用旧的嵌套格式。当前设备配置的输入格式以根 README 指向的示例为准。
- scheduler.example.json为重新编写的最小配置示例，9个现有任务全部禁用、未授权、无排期，总调度关闭；通知地址、账号、密码为空，恢复为wait，宝石恢复关闭。
- scheduler示例仅供未来隔离新目录使用，届时须核默认合并行为；禁止覆盖当前scheduler.json及其备份，禁止从用户真实配置复制示例。关闭调度不代表启动服务没有设备/账本副作用。
- 源码刷新默认值为05:00；本轮不改用户生产配置、排期或账本。
- 干净启动验证须等设备配置迁移、唯一控制器/锁和业务E2E条件具备后另行执行。本说明没有执行或授权设备动作。

## 新增的可移植非视觉回归

续轮提供 [PORTABLE.md](PORTABLE.md) 所述隔离入口：只携带明确清单中的文本源码，在临时目录以标准库验证原故事未决保护。它不依赖私人历史日志，不执行 OCR，不代表全套业务测试或干净安装完成。原 manifest.json 和旧失败报告保留，续轮清单为 manifest-portable.json，必须显式传入；检查器阻断规则不变。

## 检查命令和边界

从项目根目录：

```powershell
python -I -S -B tools/release/test_check.py
python -I -S -B tools/release/check.py --manifest tools/release/manifest-offline-20261208.json
```

检查器只向stdout输出JSON，不写报告、不复制文件、不打包、不改.gitignore。退出0表示本次结构/内容检查通过，1表示存在阻断项，2表示输入/路径/manifest不可安全读取。始终release_ready=false，因为工具不证明Git历史、许可证、干净安装或67项设备E2E。

manifest.json使用逐文件allowlist，无目录通配符；新增业务源码没有列入就报告缺失，不自动加入包。核必需源码、文件SHA256、Python语法、UTF-8/UTF-16、路径遍历/ADS/盘符/别名/大小写重复、符号链接和reparse祖先、硬链接、读取期间变化与PNG尺寸。PNG只核头/尺寸，小图仍须人工复核隐私和许可；这不是恶意并发文件系统安全沙箱。

候选保留运行源码/离线测试，排除个人配置和备份、state、日志、研究证据、完整截图、py_libs与临时文件。模板与OCR模型即使列入候选，也须核来源和再分发条件。敏感扫描仅输出路径、类别、行号，无匹配原文、值或生产配置摘要；启发式存在误报和漏报。历史审查未完成，忽略规则不等于清理历史。

private-evidence-reference列出对被排除目录的静态引用，包含文档、可选分支及实际输入；不能仅凭引用断言测试必失败。部分测试依赖研究原帧或本机依赖，排除这些目录后不能宣称全套测试可复现。由业务测试负责人后续拆分纯逻辑测试和去标识小样本，核来源/许可；本轮不改业务测试、不复制个人原图。

旧development明确某些测试会删除真实路径数据，因此本轮不运行其全套脚本，只运行本目录临时目录测试。操作系统拒绝符号链接创建时保留skip，不提权，也不把跳过记为实测通过。
