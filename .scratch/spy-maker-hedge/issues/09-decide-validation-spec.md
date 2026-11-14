# 决定验证门槛与最终规格结构

Type: grilling
Label: wayfinder:grilling
Status: open
Assignee:
Parent: [规划 SPY 跨平台挂单对冲策略](../map.md)
Blocked by: 04, 05, 06, 07, 08, 11

## Question

哪些可复现证据足以证明最终规格可开发且没有悬而未决的策略决策？如何用记录回放、模拟成交、故障注入与对账验证分笔幂等、敞口硬限额、预算停止和退出行为，并明确 maker 排队与成交模拟的局限？最终规格如何组织参数来源、状态/事件契约、风险规则与阶段验收，以及未来实施到实盘前仍须满足的条件？本阶段只决定验收，不执行实盘验证。

## Context

依赖[决定激励目标与交易亏损预算](04-decide-loss-budget.md)、[决定报价基准与开平仓规则](05-decide-quote-entry-exit.md)、[决定分笔对冲与异常恢复状态模型](06-decide-fill-hedge-recovery.md)、[决定风险门禁与紧急退出优先级](07-decide-risk-escalation.md)和[决定引擎复用范围与新增模块边界](08-decide-module-seams.md)。

纳入[合约准入决定](10-decide-contract-admission.md)的误配、未知经济数量、缺失 USD 换算、休市机制、元数据变化及失效后 fill 收尾场景；不得用模拟通过替代真实准入证据。

纳入[报价与开平仓决定](05-decide-quote-entry-exit.md)的双侧 BBO/ALO、成交侧不补量、部分成交与原单余量、反向净仓匹配、混合订单仅筛选新增风险、四腿预估磨损与成本去重、窗口结束仍减仓、首次成交计时及到期收尾场景；检验未配置参数不启用开仓，不以两小时观察统计作为未授权的策略门槛。
