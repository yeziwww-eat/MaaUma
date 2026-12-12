# 第三方依赖与许可登记

本文件逐条登记本项目**实际安装/实际随仓分发**的第三方依赖、用途、上游地址与许可名，
并按 LICENSE 文本要求保留上游许可证。仓库根 [LICENSE](LICENSE) 的 GPL-3.0 **只覆盖本项目
自己写的代码**，不改变下列各依赖与下方「游戏素材」的许可。

- Python 依赖装在 `py_libs`（本机运行目录，不随候选 allowlist 分发），许可证随 `.dist-info` 保存。
- Web 端三个前端库是**构建产物单体文件**，放在 `tools/webui/vendor`，其上游 MIT 许可证已按文件名
  逐份保留在同目录，见下表「保留的许可证文本」列。
- 版本以本机实况为准（`.dist-info` 与 vendor 产物内嵌 banner），不写未安装的东西。

## 一、Python 依赖

| 组件 | 版本 | 用途 | 上游地址 | 许可名 | 保留的许可证文本 |
| --- | --- | --- | --- | --- | --- |
| MaaFramework（`MaaFw`，含 MaaCore/`maa` 包） | v5.14.3 | 驱动游戏自动化：截图、点击、模板识别、OCR 的框架本体 | https://github.com/MaaXYZ/MaaFramework | LGPL-3.0 | `py_libs` 下 `maafw-5.14.3.dist-info/licenses/LICENSE.md` |
| MaaAgentBinary | 1.0.1 | MaaFw 依赖的 agent 二进制（minitouch/maatouch/minicap 等），随 MaaFw 装入 | https://github.com/MaaXYZ/MaaAgentBinary | AGPL-3.0 | `py_libs` 下 `MaaAgentBinary-1.0.1.dist-info/LICENSE` |
| numpy | 2.5.4 | 图像比对的数值运算（模板匹配、ROI 像素统计） | https://github.com/numpy/numpy | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0（PyPI `License-Expression`） | `py_libs` 下 `numpy-2.5.4.dist-info/licenses` 整目录 |
| Pillow | 13.0.0 | 截图裁剪、模板切图、像素读取 | https://github.com/python-pillow/Pillow | MIT-CMU（PyPI `License-Expression`） | `py_libs` 下 `pillow-13.0.0.dist-info/licenses/LICENSE` |
| StrEnum | 0.4.15 | MaaFw 要求的枚举基类（Python < 3.11 兼容） | https://github.com/irgeek/StrEnum | MIT | `py_libs` 下 `StrEnum-0.4.15.dist-info/LICENSE` |

说明：MaaFw 的 LGPL-3.0 与 MaaAgentBinary 的 AGPL-3.0 不同，不能混用同一条款；两者都**原样使用**、
未改动源码，因此本项目按 GPL-3.0 分发自身代码不与之冲突。若日后把 `py_libs` 一并随包分发，
仍需带上各自的许可证与对应源码/告知义务。

## 二、Web 控制台前端依赖（`tools/webui/vendor`）

| 组件 | 版本 | 用途 | 上游地址 | 许可名 | 保留的许可证文本 |
| --- | --- | --- | --- | --- | --- |
| Vue | 3.5.13 | 本地控制台前端框架（`vue.global.prod.js`） | https://github.com/vuejs/core | MIT | `tools/webui/vendor/LICENSE.vue.txt` |
| Element Plus | 2.9.1 | 控制台 UI 组件库（`index.css` 主题样式 + `index.full.min.js` 组件本体） | https://github.com/element-plus/element-plus | MIT | `tools/webui/vendor/LICENSE.element-plus.txt` |
| @element-plus/icons-vue | 随 Element Plus 2.9.1 内联（上游依赖声明为 `^2.3.1`） | Element Plus 内置图标组件（已编译进 `index.full.min.js`，无独立文件） | https://github.com/element-plus/element-plus-icons | MIT | `tools/webui/vendor/LICENSE.element-plus-icons-vue.txt` |

来源核实记录：

- 三个文件均带上游产物署名：`index.full.min.js` 首行 banner 为 `/*! Element Plus v2.9.1 */`，
  `vue.global.prod.js` 内嵌版本串 `3.5.13`；`@element-plus/icons-vue` 的组件（如 `ArrowDown`）以
  `defineComponent({name:"ArrowDown",__name:"arrow-down"})` 形式内联在同一 bundle 内。
- Element Plus 2.9.1 的 npm 包**本身不附 LICENSE 文件**（已核对包内文件树与 `?meta` 列表，均无）。
  其 `package.json` 声明 `"license": "MIT"`，故此处 `LICENSE.element-plus.txt` 为标准 MIT 全文 +
  该项目版权行（版权行取自同组织官方包 @element-plus/icons-vue 的 LICENSE：「Copyright (c) 2020-PRESENT
  Element Plus」）。若上游后续补发文件，以官方原文为准替换。
- 三个 MIT 许可证文本用 `curl` 从 `unpkg.com` 对应版本取的 `LICENSE`（icons 取 `@element-plus/icons-vue@2.3.1`）。

## 三、游戏素材（不属于上述依赖）

`MaaUma/assets/templates` 下的识别模板（以及 `MaaUma/assets/resource/image` 下同类按钮图）都是
**从《赛马娘 Pretty Derby》（繁中服，包名 `com.komoe.umamusumeofficial`）的实机截图上裁剪**出来的
小图，用于本地模板匹配，不含整屏大图。

> 本项目部分图像识别模板截取自游戏《赛马娘 Pretty Derby》，仅用于本地图像识别，版权归 Cygames 所有，本项目开源仅供学习交流，严禁商业用途

- 版权：Cygames（游戏画面、UI、文字、图标的美术权利均归其所有）。
- 使用范围：仅本地图像识别（NCC 模板匹配 / 白字判定），不改图、不二次创作、不单独售卖。
- 与 GPL-3.0 的关系：素材**不随代码的 GPL-3.0 一并授权**。GPL-3.0 允许商用，但按上面这句用户声明，
  本项目整体按「仅供学习交流、严禁商业用途」使用；确需商用请自行确认 Cygames 的二次利用条款。
- 素材的来源与裁剪几何记录在各目录的 `provenance.json` / `manifest.json` 的素材字段里，
  结构不便加字段的目录（`nav`、`story`、`daily_race`、`daily_normal_layout`）用同目录 `SOURCE.md` 说明。
- 素材目录里的 `reference.json` 是**被 sha 钉死的判定几何**（`schema`：
  `daily-normal-layout-reference/1`，例如 `daily_normal_layout/catalog-bottom/reference.json`），
  所以 `daily_normal_layout` 整棵子树只加 `SOURCE.md`、不改 `reference.json` 一个字节。

## 四、未登记的东西

- `det.onnx` / `rec.onnx` / `keys.txt`（`MaaUma/assets/resource/model/ocr`）：本地 OCR 模型，
  上游为 PaddleOCR 的 `PP-OCRv5_mobile_det` / `PP-OCRv5_mobile_rec`，取自 MaaFramework 官方
  `MaaCommonAssets` 仓 `OCR/ppocr_v5/zh_cn/`（三个文件的 git blob sha 均与上游相等）。
  再分发条件仍以 PaddleOCR 上游许可为准，获取步骤见 README 4.0.3。
- `_research`、`_shots`、`_debug` 下的整屏截图与实验产物：属证据，不是分发物，不逐条登记。
- `MaaUma/assets/interface.json` 里的 `license: MIT` 是历史字段，尚未与本文件的 GPL-3.0 对齐。
