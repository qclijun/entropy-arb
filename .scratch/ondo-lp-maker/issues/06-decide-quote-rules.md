# 决定挂单规则

Type: grilling
Label: wayfinder:grilling
Status: open
Assignee:
Parent: [规划 Ondo 流动性池挂单 × Lighter 对冲策略](../map.md)
Blocked by: 01, 02, 11

## Question

Ondo 侧怎么挂单：距 mid 的位置（是否仍取 3–5 bps，与 k 的研究结果怎么权衡）、单边还是双边、每边单量、mid 用什么定义、重挂触发条件（mid 偏移阈值与最短驻留时间）、撤单条件，以及有库存时是否只挂回补侧。区分要从数据估计的参数与必须先定的规则。

## Context

依赖：[核实 Ondo Perps 交易 API 与保证金规则](01-verify-ondo-trading-api.md)、[核实流动性池计分细节与合规边界](02-verify-lp-scoring.md)。

另依赖[向 Ondo 确认限频、挂单与计分规则](11-task-confirm-rate-limits.md)。API 研究发现：周末 oracle 是 impact 价（约 $1k）的 EMA，我方 3–5 bps 挂单可能推动周末 oracle 和 mark，挂单规则须考虑这一点（自我影响、合规）。

起点文档的建议：0–5 bps 带内但不在最优价，持续按 mid 重挂。最优价成交过多，费后为负。

## Comments
