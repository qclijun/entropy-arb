# 核实费用返佣与积分证据

Type: research
Label: wayfinder:research
Status: resolved
Assignee: qclijun (research agent: spy_economics)
Parent: [规划 SPY 跨平台挂单对冲策略](../map.md)
Blocked by:

## Question

当前 Arcus 与 Lighter RH 的 maker/taker 费率、返佣资格与结算条件、资金费及积分活动规则，有哪些可被官方来源核实？哪些依赖账户等级、活动资格或未知估值？如何分清交易成本、已确认现金返佣、预期返佣和未兑现积分，避免重复记账，并为“允许有限亏损换激励”的预算决策提供证据边界？不估造积分现金价格。

## Comments

- 已先认领；新上下文 research agent 在隔离克隆 `/tmp/entropy-spy-economics-cMkTT6` 工作。
- 核对积分是否按成交量、报价质量/时间或其他维度计分，不预先假设增加成交量就增加有效奖励。
- 研究分支：`research/spy-economics-2026-11-07`；资产路径：`.scratch/spy-maker-hedge/research/spy-economics.md`。只提交研究资产、推送分支、不创建 PR 或合并。

## Answer

Arcus SPY 有专属市场费表，不能套通用档位；负 maker 费、正手续费折扣、affiliate 应计/领取/到账及积分必须可区分。RH 是独立实例，需按其账户类型与当前直接官方正文核费；发现 Plus 直接正文与索引旧缓存冲突，研究以直接正文为准，保留冲突证据。

Arcus 积分由交易方式、报价质量/深度/持续时间等多个维度决定，盘外是加成，不是只有盘外才计分。RH 积分细则、个体等级/活动资格、积分现金价值仍 UNKNOWN；不能承诺每单位磨损换取多少积分，亦不能将未知成本隐含设为零。

各项当前费率、资格、结算条件、正常四成交与紧急退出成本口径及官方来源见[费用返佣与积分研究资产](https://github.com/qclijun/entropy-arb/blob/543118737eeda64dcdd105db3ea9f0e5eca19484/.scratch/spy-maker-hedge/research/spy-economics.md)。研究不替用户选择预算金额、周期或返佣回补规则；这些记录在[决定激励目标与交易亏损预算](04-decide-loss-budget.md)。

独立研究分支已推送：`research/spy-economics-2026-11-07`；提交 [`543118737eeda64dcdd105db3ea9f0e5eca19484`](https://github.com/qclijun/entropy-arb/commit/543118737eeda64dcdd105db3ea9f0e5eca19484)。未开 PR、未合并。
