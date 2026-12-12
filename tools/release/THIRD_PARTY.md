# 第三方许可核查记录

此表记录现存证据，不为项目选择许可证。项目许可证、公开范围和仓库可见性仍由用户选择；未创建LICENSE或仓库、未提交/推送。

| 对象 | 本地许可证据 | 待核事项 |
|---|---|---|
| MaaFw v5.14.3 | py_libs/maafw-5.14.3.dist-info/licenses/LICENSE.md：GNU LGPL文本 | 版本、链接方式、修改、对应源码及告知义务 |
| MaaAgentBinary 1.0.1 | py_libs/MaaAgentBinary-1.0.1.dist-info/LICENSE：GNU AGPL文本 | 单独审阅分发及网络使用义务，不能套用MaaFw的LGPL |
| numpy 2.5.4 | METADATA：BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0；licenses目录 | 捆绑组件条款及版权告知 |
| Pillow 13.0.0 | METADATA：MIT-CMU；licenses/LICENSE | 长许可文本包含其他捆绑组件条款，不能简写成仅MIT |
| StrEnum 0.4.15 | py_libs/StrEnum-0.4.15.dist-info/LICENSE：MIT文本 | 分发时保留版权及许可 |
| det.onnx / rec.onnx / keys.txt | MaaUma/assets/resource/model/ocr | 尚未核到模型来源、版本及再分发许可 |
| 游戏裁剪模板和provenance/manifest | MaaUma/assets/templates、resource/image | 来源记录不等于授权；核隐私、裁剪必要性、游戏素材使用条件 |
| 外部研究代码、个人完整截图 | _research、_shots、_debug | 不列候选、不复制；排除不代表测试已解除这些依赖 |

依赖包保留在本机py_libs，不列入候选发布内容。本地audit-observed.json包含METADATA/许可SHA256、wheel标签及静态导入位置；它现在作为检查器回执列入allowlist并钉sha，但内容仍只是本机依赖快照，换机器不复现。

这里只核许可文本类型、元数据和文件存在，没有联网确认上游来源或取得授权，不把关键词命中当完整合规结论。公开前还需审查项目代码来源、模型/模板权限及许可兼容性；不能把某个依赖的许可证自动赋给整个项目。

续轮发现 MaaUma/assets/interface.json 的现有元数据写 version=0.2.0、license=MIT。该字符串不构成用户已选择项目许可证或代码来源兼容性的证明；本轮保留原文件，不生成 LICENSE，不把 MIT 当已核项目授权。依赖精确版本的可信索引可用性、制品来源与哈希锁仍未验证；METADATA/WHEEL 和本地许可摘要只能证明本机观察结果。
