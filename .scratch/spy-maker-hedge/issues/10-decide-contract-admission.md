# 决定合约准入证据与未知项处理

Type: grilling
Label: wayfinder:grilling
Status: open
Assignee:
Parent: [规划 SPY 跨平台挂单对冲策略](../map.md)
Blocked by: 01

## Question

在产品同名但经济乘数、结算及公司行动、RH 时段/停牌/oracle/funding 单位仍有未确认项时，哪些精确证据是开仓准入的必要条件，哪些情景只能观察或模拟？数量归一化、两端可交易性和报价币差异应如何显式表示，未知项怎样阻止误配现货或未经核验的“等量对冲”？哪些缺口需要未来只读采样、官方补证或另行授权的账户证据，才能升级为可执行配置？不在本票连接账户或交易。

## Context

由[核实 SPY 合约身份与可对冲时段](01-verify-spy-contracts.md)揭示的缺口新建；不是继续模糊保留在地图的 Not yet specified。费用身份与单位可参考[核实费用返佣与积分证据](03-verify-fees-incentives.md)，资金费字段的未知单位不等同于交易手续费档位未知。
