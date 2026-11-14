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

[报价与开平仓决定](05-decide-quote-entry-exit.md)另要求本票确定目标规模、每侧新增风险的 USD 预估磨损上限、从首笔成交起算的持有硬时限，以及普通改价幅度/间隔和估值数据有效性。双边在途订单不能仅按净额互抵免除风险预留；到期 taker 价格保护、退出优先级及状态恢复也须明确，金额和时间未配置前不实盘开仓。

[分笔对冲与异常恢复决定](06-decide-fill-hedge-recovery.md)另交本票定数值：Arcus 订单结果不明的确认时间窗、`hedge_unknown_settle_sec`、单场所对账容差、RH 残余持续时限、RH 对冲连续失败的次数/时间上限及升级路径。
