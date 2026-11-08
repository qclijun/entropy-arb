# 核实周末对冲条件与周一开盘基差风险

Type: research
Label: wayfinder:research
Status: resolved
Assignee: qclijun (research agent: ondo_weekend_hedge)
Parent: [规划 Ondo 流动性池挂单 × Lighter 对冲策略](../map.md)
Blocked by: 

## Question

周末用 Lighter Core 对冲 SNDK 是否可行，库存过周末的风险有多大？核实：Lighter Core SNDK 周末盘口深度、价差与资金费（本地 `logs/minutes-lighter-SNDK.csv` 可算）；Ondo 与 Lighter 周末各自的定价来源（oracle、内部撮合或固定锚点）；用 Ondo 历史成交与 Lighter 分钟数据，量化周日晚到周一美股开盘两所基差和各自价格的跳变分布；Ondo SNDK 周末盘口在什么时点前后变化。

## Context

本地数据显示 Lighter SNDK 11-08（周日）报价在线。起点文档的风控只写了「周一开盘前撤单」，没处理持有中的库存。

## Comments

- 2026-11-08 研究完成：分支 `research/ondo-weekend-hedge-2026-11-08`，提交 [`dd2f57f`](https://github.com/qclijun/entropy-arb/commit/dd2f57f3453304acd2f5660a9e20d0eb4bf3ec74)，未开 PR、未合并。研究代理受 worktree 隔离限制未能回写本票，由主会话代为记录。

## Resolution

周末可以在 Lighter Core 对冲。真正的跳变点不在周一开盘，而在**周日 20:00 ET**：此时两所都切回 Pyth 隔夜价格。Lighter 的切换时刻是从 1 分钟价格跳变推断的，文档没有写明。详见[周末对冲研究资产](../research/weekend-hedge.md)。

数据：8 个周末（09-13 至 11-01），来源是公开 API 和本地 CSV。

- **Lighter Core 条件**：价差中位 0.73 bps；±5 bps 深度每侧 $0.3–0.7M（只有 11-08 的两次快照）；0 费；资金费每个周末 −1 至 +4 bps。
- **周末定价**：两所都是用自身盘口价做 EMA，不是固定锚点。Ondo τ=1h、限 ±20%；Lighter τ=30min、无上限。
- **未对冲库存的价格变动**：周日 19:55 → 周一 09:35 中位 |290| bps、最大 639 bps；切换前后 20 分钟中位 |60| bps、最大 122 bps。
- **已对冲后的残差**：Ondo 一直比 Lighter Core 低约 8 bps；周日 19:45 → 周一 09:35 期间这个基差的变化中位 |2.7| bps、最大 12 bps（n=7）。

研究代理的建议：周日 19:30 ET 前撤单，并把库存对冲或打平。这只是提议，留给[决定对冲场所、库存与对冲规则](07-decide-inventory-hedge.md)决定。

UNKNOWN：
- 切换前后两所的盘口深度（Ondo 采样器最早 11-09 01:00 UTC 才有样本）。
- Ondo 的资金费历史（没有找到公开接口）。
- Lighter 的风控阈值。
- 假日周末（未分析）。
