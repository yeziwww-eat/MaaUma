# 素材来源声明（本目录总说明）

`MaaUma/assets/templates` 下所有识别模板都来自《赛马娘 Pretty Derby》繁中服
（包名 `com.komoe.umamusumeofficial`）的实机截图，按矩形框裁出，只用于本地模板匹配。

> 模板截取自游戏《赛马娘 Pretty Derby》，版权归 Cygames 所有，仅用于本地图像识别。

各子目录的登记方式（按文件结构能不能安全扩展来定，硬约束是「不改被 sha 钉死的 json」）：

| 子目录 | 登记方式 |
| --- | --- |
| `daily_home` | `provenance.json` 顶层 `game_material` 字段（对象，可加键）+ `SOURCE.md` 人读版 |
| `shop_clover_currency` | `provenance.json` 顶层 `game_material` 字段（对象，可加键） |
| `shop_hoof_currency` | `provenance.json` 顶层 `game_material` 字段（对象，可加键） |
| `daily_race` | `SOURCE.md`（`provenance.json` 是数组，且被 `build_templates()` 整份重写） |
| `story` | `SOURCE.md`（`manifest.json` 是数组，且同上会被重写） |
| `daily_normal_layout` | `SOURCE.md`（判定几何在 `reference.json`，`catalog-bottom` 那份被 sha 钉死） |
| `nav` | `SOURCE.md`（纯散图目录，无元数据文件） |

版权归 **Cygames**；本项目开源仅供学习交流，严禁商业用途——注意代码是 GPL-3.0（允许商用），
素材按上面这句更紧的限定使用，边界见仓库根 `THIRD_PARTY.md`。
