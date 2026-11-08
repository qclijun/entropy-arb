# 决定风控与 kill switch

Type: grilling
Label: wayfinder:grilling
Status: open
Assignee:
Parent: [规划 Ondo 流动性池挂单 × Lighter 对冲策略](../map.md)
Blocked by: 06, 07

## Question

哪些条件触发撤单、停止新增或强制减仓：任一腿行情或成交推送 stale、波动阈值、单周和累计最大亏损、周一开盘前的时间窗、奖励规则或合格市场变化、保证金占用阈值。触发后各自的动作和恢复条件是什么？

## Context

依赖：[决定挂单规则](06-decide-quote-rules.md)、[决定对冲场所、库存与对冲规则](07-decide-inventory-hedge.md)。

起点文档列了库存上限、剧烈波动撤单与 stale 全撤，数值未定。

周末研究发现：关键跳变时点是周日 20:00 ET（两所切回 Pyth 隔夜价），不是周一开盘；未对冲库存在此期间变动中位 |290| bps。研究代理提议周日 19:30 ET 前撤单并对冲或打平，尚未决定。

另参考[计算周日切换时点盘口深度与 Ondo 资金费历史](13-task-switch-depth-funding.md)（TODO，不阻塞）。

## Comments
