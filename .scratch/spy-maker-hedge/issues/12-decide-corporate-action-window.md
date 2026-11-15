# 决定公司行动与结算事件窗口的开仓规则

Type: grilling
Label: wayfinder:grilling
Status: open
Assignee:
Parent: [规划 SPY 跨平台挂单对冲策略](../map.md)
Blocked by: 08（执行图：合约准入补证）

## Question

两所对公司行动的处理完全不同：Arcus 在 ex-date 前一晚 20:05 NY 按拆股比例改数量与开仓价、市场不中断；Lighter 不调整，直接 delist 并按 mark 结算，时点不预告、持仓不迁移。Arcus 当前也不付现金股息。据此回答：事件窗口前后是否禁止开新仓、是否必须在事件前主动清仓、跨事件仍持有的仓位如何处置与记账、除息日的价格缺口是否要在磨损试算中显式扣除。

## Context

证据见[合约准入补证](../../spy-maker-hedge-build/assets/admission-backfill-2026-11-15.md)与[决定合约准入证据与未知项处理](10-decide-contract-admission.md)。

已确定的事实：乘数为 1；Arcus 拆股自动改数量与开仓价；Lighter 结算按 mark、无 reduce-only 期、新 market id；普通现金股息在 RH 是否触发结算仍 UNKNOWN（U4）；Arcus 股息由做市商在价格与资金费中定价，不付现金。

本票不重新核证据，只决定策略规则；规则落地由执行图的后续票实现。
