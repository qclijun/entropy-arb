# 决定公司行动与结算事件窗口的开仓规则

Type: grilling
Label: wayfinder:grilling
Status: resolved
Assignee: qclijun (Claude, grilling 2026-11-24)
Parent: [规划 SPY 跨平台挂单对冲策略](../map.md)
Blocked by: 08（执行图：合约准入补证）

## Question

两所对公司行动的处理完全不同：Arcus 在 ex-date 前一晚 20:05 NY 按拆股比例改数量与开仓价、市场不中断；Lighter 不调整，直接 delist 并按 mark 结算，时点不预告、持仓不迁移。Arcus 当前也不付现金股息。据此回答：事件窗口前后是否禁止开新仓、是否必须在事件前主动清仓、跨事件仍持有的仓位如何处置与记账、除息日的价格缺口是否要在磨损试算中显式扣除。

## Context

证据见[合约准入补证](../../spy-maker-hedge-build/assets/admission-backfill-2026-11-15.md)与[决定合约准入证据与未知项处理](10-decide-contract-admission.md)。

已确定的事实：乘数为 1；Arcus 拆股自动改数量与开仓价；Lighter 结算按 mark、无 reduce-only 期、新 market id；普通现金股息在 RH 是否触发结算仍 UNKNOWN（U4）；Arcus 股息由做市商在价格与资金费中定价，不付现金。

本票不重新核证据，只决定策略规则；规则落地由执行图的后续票实现。

## Comments

- 2026-11-24：一轮四问（禁开窗口、事前清仓、跨事件处置与记账、股息缺口是否扣磨损），用户全部采纳推荐答案。未连接账户、未改代码。

## Answer

### 事件日历（门禁输入）

- 来源：Arcus 公开 `corporateActions`（SPLIT、现金股息等条目及 `exDate`、`effectiveTime`、`version`）。
- 日历拉不到、超过有效期或解析失败时，按“配置为空”处理：拒绝开新仓，既有风险照常对冲与减仓。

### 禁开窗口

| 事件 | 窗口起点 | 窗口终点 |
|---|---|---|
| 普通现金除息 | 除息日前一个交易日 09:30 ET | 除息日 10:00 ET |
| 拆股、特别股息、分拆、并购等改变每股价值的事件 | Arcus `corporateActions` 首次列出该事件 | Lighter 新市场上市，且对新 market id 完成合约准入复核（人工改配置） |

窗口内不开新仓、不挂开仓单。普通除息窗口在 U4（普通股息是否触发 RH 结算）证实前一律生效；U4 证实不触发后也保留，因为两所对股息缺口的定价方式不同。

### 窗口开始时的未平批次

窗口起点视同该批次到达 `max_batch_hold_sec`，走[风险决定](07-decide-risk-escalation.md)的「持有到期 taker 收尾」：撤开仓余量，Arcus taker IOC 平仓（mid ± `unwind_slip_bps`），RH 按差额跟随；2 min 未平完升 L3 并告警。不新增执行路径。

### 意外跨事件仍持有

触发条件（任一）：RH 市场 `status` 不是 `active`；出现 `market-settlement` 成交；持仓期间 Arcus `corporateActions.version` 变化。

- 处置：立即 L3，全撤挂单；Arcus taker 只减到与 RH 剩余腿相等（RH 已结算即减到 0），不把已对冲部分变成单腿裸露。
- 记账：Lighter 结算按结算 mark、0 手续费记为 RH 平仓成交（来源 `market-settlement`）；Arcus 拆股记为数量 × 比例、开仓价 ÷ 比例的重标定事件，不产生 PnL，缓存的数量映射作废并按新 `version` 重算。
- 恢复：L3 需人工解除；Lighter 换新 market id 时，人工改配置并复核准入后才允许开仓。

### 磨损试算

不显式扣除股息缺口。磨损试算保持[报价决定](05-decide-quote-entry-exit.md)的四笔口径；禁开窗口加事前收尾保证正常情况不跨除息日。意外跨事件时，周报单列实际缺口金额。
