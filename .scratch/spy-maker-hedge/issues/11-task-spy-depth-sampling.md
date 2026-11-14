# SPY 双所只读盘口与成交采样

Type: task
Label: wayfinder:task
Status: open
Assignee:
Parent: [规划 SPY 跨平台挂单对冲策略](../map.md)
Blocked by: 

## Question

用公开只读接口持续采样 Arcus SPY 永续（市场 23）与 Lighter RH SPY 永续（市场 26）的盘口深度与公开成交，覆盖开市、盘外与周末时段；据此给出 `max_opening_wear_usd`、`max_batch_hold_sec`、普通改价最小幅度与最短间隔、1 分钟波动阈值、基差偏离阈值的建议值，并记录样本路径、时段覆盖与关键分布。

## Context

[风险门禁决定](07-decide-risk-escalation.md)把这几项定为“采样后定值”；配置为空时不允许实盘开仓。参照 Ondo 地图[工作日数据任务](../../ondo-lp-maker/issues/04-task-weekday-data.md)的保活采样做法。预估磨损按[报价决定](05-decide-quote-entry-exit.md)的四笔保守口径计算。只读公开数据，不连接账户、不下单；本票产出建议值，最终取值仍由用户确认。
