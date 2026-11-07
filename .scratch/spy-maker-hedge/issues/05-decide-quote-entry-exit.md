# 决定报价基准与开平仓规则

Type: grilling
Label: wayfinder:grilling
Status: open
Assignee:
Parent: [规划 SPY 跨平台挂单对冲策略](../map.md)
Blocked by: 01, 03, 04, 10

## Question

在已确认的合约、费用和亏损预算下，双方向 maker 报价、开仓许可、正常退出如何定义？价差用什么可执行价格与单位，两小时滚动中位数是否适用、如何预热与处理持仓期间基准变化，报价刷新/撤换、激励窗口和最大持有期限如何约束？阈值区分需数据估计的参数与必须先决定的规则，不复刻作者未披露的数值。

## Context

依赖[核实 SPY 合约身份与可对冲时段](01-verify-spy-contracts.md)、[核实费用返佣与积分证据](03-verify-fees-incentives.md)和[决定激励目标与交易亏损预算](04-decide-loss-budget.md)。

研究后新增前提：[决定合约准入证据与未知项处理](10-decide-contract-admission.md)，避免对尚未确认数量与交易日历的组合定义可执行报价。
