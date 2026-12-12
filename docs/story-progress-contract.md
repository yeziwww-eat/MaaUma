# 剧情执行链只读进度投影 · 接口契约（摘要）

> 压缩摘要，只留契约本体；实现看 `tools/feature_state.py`。

只读投影：在既有 `mode=ro` / `query_only` 一致快照里，复用 `StoryQueue._validated_actions` 已校验过的动作链，附带 `feature=story` 与脱敏 `progress`。无新库、无新 schema，不 `initialize`、不 `claim`、不碰驱动器，**展示不构成执行许可**。

## 选择

优先唯一 `active`/`needs_review`（阻塞）→ 否则队首 `pending` → 无待办则最后登记的归档记录 → 空队列 `progress=null`。只决定投影，不领取、不排期、不改 FIFO，也不声称归档按完成时间排序。

## progress 字段

只含 `job_state`、`phase`、`actions_total`、`actions_verified`、`next_ordinal`、`next_kind`；`next_kind` 只取 `skip`/`reward`，`next_ordinal` 为首个未核实步骤。**不返回**任务 id/目标/版本、控件名、执行与动作令牌、布局、证据引用、待复核原因原文。

## 状态→阶段（固定映射）

| 原记录 | 展示阶段 | 含义 |
|---|---|---|
| `pending` | `pending` | 队首待办，未领取 |
| `active` 无计划 | `open_uncertain` | 开播结果与流程待核；不能称未开始或已成功播放 |
| 首个未核实 `planned` | `action_planned` | 下一步待处理，不授权输入 |
| 首个未核实 `intent` | `action_intent` | 原动作结果待核，不等同完成 |
| `active` 且全 `verified` | `completion_pending` | 步骤已核实，跳过/领奖/完成链仍待独立核对 |
| `completed` | `completed` | 已归档 |
| `needs_review` | `needs_review` | 待人工复核，不建议继续步骤 |

## 降级与文案

计划截断、损坏、身份不符、库锁定 → 仍 `needs_review` 且**不展示部分 progress**；不得把证据不足降级成空任务或已成功；旧版无逐步计划的归档记录可保留 `completed` 计数但动作总数为零，**不虚构**跳过/领奖证明。

文案只给有限阶段标签与已核步骤 `x/y`：全核实但仍 `active` → 明写"最终完成待核"、不显示已归档；待处理/结果待核 → 只给已核实序号与跳过/领奖类别；待复核终态不建议下一步；零步骤不显示 `0/0`；未知阶段、非法数量、越界已核数 → 统一"剧情进度待核实"。既有竞赛、传奇、商店、巡演文案不变。
