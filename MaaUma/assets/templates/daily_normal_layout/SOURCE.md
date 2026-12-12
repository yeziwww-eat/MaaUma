# 素材来源声明

本目录（`MaaUma/assets/templates/daily_normal_layout`）下的 `*.png` 全部是从《赛马娘 Pretty Derby》
繁中服（包名 `com.komoe.umamusumeofficial`）的实机截图上按矩形框裁出的小图，只用于本地模板匹配。

> 模板截取自游戏《赛马娘 Pretty Derby》，版权归 Cygames 所有，仅用于本地图像识别。

- **为什么这里用 `SOURCE.md` 而不是往 json 里加字段**：本目录的判定几何存在各子目录的
  `reference.json` 里，schema 为 `daily-normal-layout-reference/1`，且 `catalog-bottom/reference.json`
  的裁剪几何被 sha256 钉死（连 `bytes`/`sha256`/`shape` 一起校验）。改这些 json 就得连带重算摘要，
  所以整棵子树只加这份说明文件，`reference.json` 一个字节都不动。
- 每个子目录的 `reference.json` 里仍保留原始证据帧路径与 `source_sha256`，可据此回溯到具体截图。
- 版权归 **Cygames**；本项目开源仅供学习交流，严禁商业用途。与代码许可的边界见仓库根
  `THIRD_PARTY.md` 的「游戏素材」一节。
