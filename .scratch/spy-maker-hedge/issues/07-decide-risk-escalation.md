# 决定风险门禁与紧急退出优先级

Type: grilling
Label: wayfinder:grilling
Status: open
Assignee:
Parent: [规划 SPY 跨平台挂单对冲策略](../map.md)
Blocked by: 01, 02, 04, 06, 10

## Question

单笔规模、总仓位、未对冲数量与时间、保证金、行情新鲜度、交易磨损及基差亏损分别由哪些硬门禁约束？正常报价、撤单、对冲、taker 减仓和人工介入的优先级是什么，平台中断或交易时段不重叠时怎样降级？哪些上限必须在开发验收前定数值，哪些依赖只读采样或账户证据？用户已允许紧急 taker，此票不重复询问该授权。

## Context

依赖[核实 SPY 合约身份与可对冲时段](01-verify-spy-contracts.md)、[核实 maker 成交与 RH 对冲接口保证](02-verify-execution-lifecycle.md)、[决定激励目标与交易亏损预算](04-decide-loss-budget.md)和[决定分笔对冲与异常恢复状态模型](06-decide-fill-hedge-recovery.md)。

研究后新增前提：[决定合约准入证据与未知项处理](10-decide-contract-admission.md)，将产品未知项、休市和 oracle 状态纳入门禁。

[决定激励目标与交易亏损预算](04-decide-loss-budget.md)已确定预算规则；本票须在可执行配置前确定两层预算金额，并决定预算停开后的恢复时序、全局门禁和是否需要预留在途成交/退出成本。不要将预算层条件恢复直接等同于自动恢复报价。
