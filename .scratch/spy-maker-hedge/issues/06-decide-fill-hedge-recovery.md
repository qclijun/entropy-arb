# 决定分笔对冲与异常恢复状态模型

Type: grilling
Label: wayfinder:grilling
Status: open
Assignee:
Parent: [规划 SPY 跨平台挂单对冲策略](../map.md)
Blocked by: 01, 02, 05, 10

## Question

maker 累计成交、已对冲、对冲在途与未对冲数量如何定义并保持可核对？重复/乱序事件、IOC 部分成交、取消与成交竞态、请求超时结果不明、断线及重启时，哪些动作允许继续、重试、补对冲或必须停机核对？如何在不盲目重发的前提下满足部分成交及时对冲，并明确最小数量与精度残余的处理？

## Context

依赖[核实 SPY 合约身份与可对冲时段](01-verify-spy-contracts.md)和[核实 maker 成交与 RH 对冲接口保证](02-verify-execution-lifecycle.md)。

研究后新增前提：[决定合约准入证据与未知项处理](10-decide-contract-admission.md)，先明确归一化数量与未知状态，再落实实际对冲契约。

[决定报价基准与开平仓规则](05-decide-quote-entry-exit.md)确定双边报价、真实净仓匹配和成交侧等待批次退出再补。本票须明确原单余量保留/撤销时序、多批次匹配顺序及成本归属、混合平仓/开仓 fill 的分配、等待批次退出的补单限制与批次退出完成条件；未知在途量、改单双事件和单腿归零均不能提前恢复开仓额度。首笔时间必须可恢复，部分成交或重挂不能重置持有时限；每个真实 fill 及其对冲只入账一次，不把 reduce-only 冒充批次/FIFO 规则。
