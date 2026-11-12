# 决定工作日是否挂单

Type: grilling
Label: wayfinder:grilling
Status: resolved
Assignee: qclijun（agent）
Parent: [规划 Ondo 流动性池挂单 × Lighter 对冲策略](../map.md)
Blocked by: 04, 06

## Question

在工作日竞争深度、成交 markout 与 11-13 后费率（maker 2 bps）下，工作日是否挂单、在哪些时段挂、规则与周末有何不同？如果否，什么证据出现后重新评估？

## Context

依赖：[保活深度采样并复算工作日成交与奖励](04-task-weekday-data.md)、[决定挂单规则](06-decide-quote-rules.md)。

起点文档：工作日 markout 符号对 mid 新鲜度口径敏感（120 / 30 / 10 秒时 −2.6 / −2.4 / +1.3 bps）。

## Comments
- 2026-11-10 按时段拆分工作日成交与 markout：`research/weekday_sessions.py`，输出 `research/weekday_sessions-output.md`。SNDK 挂 3 bps，未扣 maker 费：隔夜 −3.5/−2.9、盘前 −7.8/−9.4、盘中 −3.1/−5.4、盘后 +7.4/+0.8 bps（stale 10/30）。只有盘后为正，样本为近 7 天成交、约 1.5 个工作日的深度。
- 2026-11-12 用户决定：工作日不挂单。

## Answer

**工作日不挂单**，首版只挂周末（06 规则 3 不变）。07 规则 8（周一用 maker 平仓、15:30 用 taker 兜底）继续作为常规流程。

依据：
- SNDK 工作日奖励按同分估算约 $472/周（k=0 的上界），但成交成本在 3 bps 时为 −$60 至 −$404/周，符号取决于 mid 新鲜度口径。
- 按时段看，只有盘后 markout 为正，盘前最差，离线数据无法确定挂单是否赚钱。
- 用户确定的方向：先把周末方案做稳。

**重新评估的条件**（满足任一即可重开本票）：
1. 10 的校准完成（k 区间已知），并且周末实盘成交的实际 markout 证明本模型的 stale 口径中有一种可信，可以用它重算 04 的工作日成本。
2. 周末实盘稳定后需要扩量，而周末奖励已无法再增加。
3. Ondo 的计分规则或预算出现明显偏向工作日的变化。

重开时的起点：本票的时段拆分、04 的数字，以及 2026-11-10 grilling 草案（工作日取消 `ahead_depth_min`、允许与最优价同价但不改善最优价、`d_target_weekday` 4 bps、优先考虑盘后时段）。
