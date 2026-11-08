# 对齐 Ondo 执行核心：补 Arcus 适配层与交易批次视图

Type: grilling
Label: wayfinder:grilling
Status: open
Assignee:
Parent: [规划 SPY 跨平台挂单对冲策略](../map.md)
Blocked by: 05, 06, 07

## Question

执行核心的模块边界已由[决定执行核心模块边界](../../ondo-lp-maker/issues/05-decide-core-seams.md)定下（场所适配层、订单生命周期、对冲执行器、只追加账本、纯函数策略接口、风险门禁、限频调度）。本票只回答：Arcus 适配层怎样满足该契约（改单作为可选能力，以及 RH IOC 的部分成交和结果不明处理）；交易批次视图（净额匹配、首笔成交起算持有时限）怎样从账本事件推导；05–07 的执行和恢复规则中有哪些是核心契约无法表达、需要扩展的？不把实现代码带进地图。

## Context

2026-11-08 由 Ondo 地图改写：原问题"如何划分模块边界"已由 Ondo 核心定下，本票改为对齐。

依赖[决定报价基准与开平仓规则](05-decide-quote-entry-exit.md)、[决定分笔对冲与异常恢复状态模型](06-decide-fill-hedge-recovery.md)和[决定风险门禁与紧急退出优先级](07-decide-risk-escalation.md)。

本票解析模块边界时另用 `codebase-design` 技能；平台路由证据由[核实 SPY 合约身份与可对冲时段](01-verify-spy-contracts.md)持有。
