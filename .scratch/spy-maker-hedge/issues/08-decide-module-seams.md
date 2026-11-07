# 决定引擎复用范围与新增模块边界

Type: grilling
Label: wayfinder:grilling
Status: open
Assignee:
Parent: [规划 SPY 跨平台挂单对冲策略](../map.md)
Blocked by: 05, 06, 07

## Question

在执行及恢复模型明确后，如何复用现有行情、限频、精度、仓位对账与记录能力，并划分 Arcus 适配层、maker 订单生命周期、对冲调度、持久化账本和策略决策接口，使其不会沿用当前“双腿同时 taker”的执行假设，也不会把现有 Hyperliquid io 路由当成 Arcus？规格需要哪些输入输出契约与模块职责，才能交给开发而不将实现代码提前带入地图？

## Context

依赖[决定报价基准与开平仓规则](05-decide-quote-entry-exit.md)、[决定分笔对冲与异常恢复状态模型](06-decide-fill-hedge-recovery.md)和[决定风险门禁与紧急退出优先级](07-decide-risk-escalation.md)。

本票解析模块边界时另用 `codebase-design` 技能；平台路由证据由[核实 SPY 合约身份与可对冲时段](01-verify-spy-contracts.md)持有。
