# C11/C12 本地发布准备结果

生成时间：2026-12-07T04:27:18.362496+00:00。本次是本地准备，不是发布完成或67项E2E通过。

## 结果与边界

已新增独立只读检查器、逐文件allowlist、无凭据配置示例、现有依赖版本记录和准确安装/许可说明。所有本轮永久写入限定在tools/release；未改业务源码、业务测试、scheduler/server/index、生产配置、备份或账本，未改监督清单状态。没有服务/设备动作、开启门禁、安装依赖、创建Git仓库、提交、推送或选定项目许可证；未删除/移动用户文件。测试只创建并清理自己的临时目录。

开始时检查docs/tools及_research/feature-evidence的发布命名产物，未找到本轮C11/C12报告/工具。发现业务文件和监督清单持续更新，故使用新建tools/release独立目录。两次执行被中断后均先确认落盘状态：保留已存在文件，只继续未有完成回执的步骤。首次manifest和首次失败检查均保留，未覆盖旧成果。

直接阅读的既有规范限定四份：README.md、docs/development.md、docs/feature-supervision-checklist.md、docs/github-publishing.md。development指向的其他文档未展开，以用户四份限制为准。本次未做业务判屏改动；发布说明放在tools/release，不改并发docs。相关五语言站点目录未存在于本项目当前结构，本次没有创建站点文档。

监督清单基线共67项：已完成10、未完成47、待实机10，五功能完整验收0/5。本次仅C11/C12本地准备有进展，二者及全清单E2E均不提高验收状态。

## 实际交付文件

- check.py：标准库只读检查，不导入业务代码，不打包；敏感结果仅路径/类别/行号。
- manifest.json：最终629个显式路径；manifest-initial.json保留初版627路径。后续显式补入legend_name_run.py及test_legend_name_run.py，不修改它们。
- test_check.py：发布工具专用临时目录回归，不是业务/E2E测试。
- scheduler.example.json：重新编写，9个任务全部禁用、user_armed=false、next_run=null、总调度关闭；通知字段为空。
- device-local.example.json：重新编写的空设备字段示例，明确尚未实现运行时加载器，不能冒充已迁移设备配置。
- requirements-observed.txt、INSTALL.md、THIRD_PARTY.md：现有版本、可执行安装准备命令及许可缺口；未执行安装。
- audit-observed.json：元数据、wheel/许可摘要、静态导入位置和首次源码基线。
- check-first.json、check-first-command.json：首次真实检查及失败证据。
- tests-final.txt、check-final.json、commands-final.json：最终工具测试与检查结果。
- evidence-summary.json：并发差异、私有目录排除统计及后续漂移记录。
- REPORT.md：本报告。报告与各份检查回执均已列入候选allowlist并钉sha；日志、截图仍不在内。

## 命令与退出码

| 实际命令/操作 | 退出码 | 结果 |
|---|---:|---|
| 初始目录发现中调用rg | 1 | rg不在PATH；后续改用PowerShell/Python只读枚举 |
| 初始依赖/源码元数据查询 | 1 | 旧vbs实际UTF-16，按UTF-8读失败；保留失败，检查器已支持UTF-16 |
| python --version | 0 | Python 3.15.2 |
| manifest/依赖快照生成，后台pwsh-270 | 0 | 初版627路径，五个发行元数据及wheel标签 |
| python -B tools/release/test_check.py，首轮 | 0 | 18项：16通过，2跳过 |
| python -B tools/release/check.py，首次 | 1 | 627候选、17处路径命中、357处私有目录引用；并发新增legend_name_run.py缺allowlist，正确阻断 |
| 显式补入新增源文件 | 0 | 加legend_name_run.py和test_legend_name_run.py，629路径 |
| python -B tools/release/test_check.py，最终 | 0 | 22项：20通过，2跳过；详情tests-final.txt |
| python -B tools/release/check.py，最终 | 1 | 629候选，无缺失必需源码/拒绝文件/Python语法错误；17处路径命中，367处私有目录引用；release_ready=false |
| 生成evidence-summary.json | 0 | 发现检查后又有2项源码变化，故不是冻结版本 |

最终回归验证必需源保留、读取前后内容不变、个人配置/state/日志/py_libs/完整截图排除、路径遍历/盘符/UNC/ADS/Windows别名/大小写重复拒绝、硬链接拒绝、完整画面即使塞入模板目录也拒绝、必要小模板保留、无业务模块导入、UTF-16及错误编码/缺文件/语法错误、扫描值不回显、无凭据禁用示例、读取期间变化拒绝。两个真实symlink创建用例被操作系统拒绝后跳过，未提权、未用junction等替代方式绕过。额外mock验证symlink位及Windows reparse属性的拒绝分支通过；不能把mock当真实链接实测。

## 分离与依赖核查

候选含491个Python文件、3个CJS、1个HTML、105张小模板PNG、2个ONNX及其他文本/配置/启动脚本，共629项。没有生成分发包。PNG大小检查不等于人工隐私/版权确认；模型和模板仍是待授权候选。

元数据统计的_debug 4941文件、_shots 87文件、_research 8080文件、py_libs 1345文件，以及MaaUma/logs、assets/logs、webui/state，候选选择数全部0；只枚举这些日志/截图目录的元数据，没有读取日志或完整图片内容，没有复制原图。scheduler.json及备份不在allowlist，只做不回显值的本地文本规则扫描；未命中也不能当作无凭据证明。根目录个人截图、临时目录和隐藏工具配置同样不在显式清单中。

最终367处私有目录静态引用中，业务测试为55文件111处（不含发布工具测试）。其余包括运行源码、文档和说明；部分是真实研究图/本机依赖输入，部分是注释或可选分支，不把全部命中等同必失败。未把研究图复制进候选、未改业务测试；完整离线测试可复现性仍未验证。旧development中会删除真实路径数据的测试未运行。

现有发行元数据：MaaFw v5.14.3、MaaAgentBinary 1.0.1、numpy 2.5.4、Pillow 13.0.0、StrEnum 0.4.15。numpy/Pillow wheel为cp315-cp315-win_amd64，MaaFw为py3-none-win_amd64，其余为py3-none-any。现有元数据存在不等于在干净目录安装/动态加载已验证。没有联网查询版本、下载安装包或编造lock。

17处路径命中含检查器自身规则1处及README旧文档2处，余下14处在业务源码/接口资源，具体路径/类别/行号见check-final.json；不在报告复述路径值。MuMu硬编码迁移仍缺，JSON设备示例不自动生效。最终扫描没有其他凭据规则命中，仅说明这些启发式规则本轮未命中。

第三方许可本地文件：MaaFw为LGPL文本，MaaAgentBinary为AGPL文本，应分别审查；numpy元数据为多许可表达式，Pillow为MIT-CMU且捆绑其他许可，StrEnum为MIT。OCR模型来源及再分发许可、游戏模板授权和代码来源兼容性尚未核实。项目许可证未选定。

Git不在PATH，四个常见Windows入口均未发现；工作区、MaaUma和卷根未见.git元数据。Git历史审查明确未验证，不假定历史干净；没有修改忽略规则并宣称清理完成。

## 源码摘要与并发限制

manifest SHA256：`5c6abf325b5fa14a9f3a8e05de8037c9299ce7d964f803365b083f8a337bcb47`。
候选记录集合SHA256：`b139394c777e199647a7424018d657a26f69de501361a340d9ea7c40599b6f18`。

| 检查时文件 | SHA256 |
|---|---|
| tools/release/check.py | `b8ea1e8a20d88b4d2c41fce0cc936c4fefa176dbc1bea5647f9180f3e1d31114` |
| tools/release/test_check.py | `8b5748848608a8372561310fd7d23fcfa513cbcd5367e3701ef72dde1b774336` |
| tools/webui/scheduler.py | `8de4614e05c4bd56ab2d7bb75954a1cf7e45c12533c7a9a39bde001f99b8f72d` |
| tools/webui/server.py | `98b73541aa9e6558c0f77596bb28f1afc989ce8322e2a40a4397fae023210166` |
| tools/webui/index.html | `3dfa214be04f0e9120f3e324f7490f67c1c67ed6bcec3fa9f740cfbf1a31a170` |
| tools/device.py | `73dfde7cb4842ce0948cfb8c5d7f35b05e5f4fa17862d0126150c7f261a19f33` |

全629项的独立大小/SHA256在check-final.json；聚合摘要绑定其顺序与记录，不是Git提交号。

首次基线到最终检查观察到的差异：

- `tools/legend_run.py`（其他代理并发变化，未覆盖）
- `tools/readonly_device.py`（其他代理并发变化，未覆盖）
- `tools/release/test_check.py`（本轮发布测试修改）
- `tools/test_readonly_device.py`（其他代理并发变化，未覆盖）
- `tools/test_shop_live_adapters.py`（其他代理并发变化，未覆盖）
- `tools/test_story_followup.py`（其他代理并发变化，未覆盖）
- `tools/test_story_scheduler_integration.py`（其他代理并发变化，未覆盖）

在最终检查之后，`tools/legend_name_run.py`、`tools/legend_named_catalog.py` 又变化。已记录、不覆盖、不无限刷新清单追赶并发代理；本报告不宣称绑定最终业务源码。合并各代理成果并冻结候选后，应重新运行只读检查生成新的独立结果。没有本轮开始前全量生产状态摘要，不声称所有生产文件前后SHA已获证明不变；这里只能确认本轮操作未向这些文件写入。

## 后续仍需处理或选择

由业务负责人完成设备路径本地配置加载、无个人原图的测试分离、共享入口集成及67项实机E2E；当前不开放门禁。对真实symlink/junction边界实测需由具备原生能力的验证环境处理，本会话不升级权限。用户后续选择目标Windows/Python安装环境与可信依赖来源，确认模型/模板可分发范围、项目许可证、仓库可见性及是否发布。未满足这些条件前，C11/C12保持未完成，release_ready保持false。
