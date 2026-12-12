# 素材来源声明

本目录（`MaaUma/assets/templates/daily_race`）下的 `*.png` 全部是从《赛马娘 Pretty Derby》繁中服
（包名 `com.komoe.umamusumeofficial`）的实机截图上按矩形框裁出的小图，只用于本地模板匹配。

> 模板截取自游戏《赛马娘 Pretty Derby》，版权归 Cygames 所有，仅用于本地图像识别。

- **为什么这里用 `SOURCE.md`**：本目录的 `provenance.json` 顶层是**数组**
  （每条 `{template, source, crop_xywh, source_sha256}`），加不了顶层字段；而且该文件由
  `tools/daily_race_vision.py` 的 `build_templates()` 整份重写，塞进去的字段会被下次重建冲掉。
- 每条模板的来源帧与 `source_sha256` 仍记录在 `provenance.json`，可据此回溯。
- 版权归 **Cygames**；本项目开源仅供学习交流，严禁商业用途。见仓库根 `THIRD_PARTY.md` 的「游戏素材」一节。
