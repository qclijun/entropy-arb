# 计算周日切换时点盘口深度与 Ondo 资金费历史

Type: task
Label: wayfinder:task
Status: open
Assignee:
Parent: [规划 Ondo 流动性池挂单 × Lighter 对冲策略](../map.md)
Blocked by: 

## Question

补齐[核实周末对冲条件与周一开盘基差风险](03-verify-weekend-hedge.md)留下的两个 UNKNOWN，记录数字和数据范围：

1. **周日 20:00 ET 切换前后的 Ondo 盘口**：用 `logs/ondo-depth.csv` 计算 SNDK、DRAM、CRCL 在 2026-11-09 00:30–02:00 UTC（周日 19:30–21:00 EST）各分档深度和价差的变化，对比周末平时的水平。同一时段 Lighter Core 的深度，如果本地没有采样，记为缺口。
2. **Ondo 资金费历史**：公开接口 `GET https://api.ondoperps.xyz/v1/perps/funding_rate_history?market=SNDK-USD.P`（每页 1000 条按小时记录，最早到 2026-09-27，用 `pageInfo.nextCursor` 翻页；当前费率见 `/v1/perps/funding_rates`）。按周末和工作日分别统计 SNDK、DRAM、CRCL 的每小时中位数和每个周末合计，与 Lighter Core 对比（见周末对冲研究资产）。研究阶段标为 UNKNOWN 的数据，实际可以从这个接口取到。

## Context

TODO：用户 2026-11-08 要求记录，等数据到位后计算。

- **最早可执行时间**：第 1 项在 2026-11-09 02:00 UTC 之后，确认深度采样服务 `ondo-depth-sampler` 在这段时间内持续运行；第 2 项现在就可以做。
- 结果用于[决定对冲场所、库存与对冲规则](07-decide-inventory-hedge.md)和[决定风控与 kill switch](08-decide-risk-killswitch.md)。

## Comments
