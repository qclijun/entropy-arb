# 决定对冲场所、库存与对冲规则

Type: grilling
Label: wayfinder:grilling
Status: open
Assignee:
Parent: [规划 Ondo 流动性池挂单 × Lighter 对冲策略](../map.md)
Blocked by: 01, 03, 12

## Question

选哪个场所作对冲腿（依据对冲场所比较）；Ondo 侧成交后如何管理库存：库存上限的口径与数值依据；超限后在 Lighter Core 用 taker 对冲，还是先在 Ondo 用 maker 回补；对冲数量与精度如何对齐；周末结束前在什么时点、用什么方式把净敞口（Ondo + Lighter 合计）清零或锁定；两腿都有仓位时如何平仓。

## Context

依赖：[核实 Ondo Perps 交易 API 与保证金规则](01-verify-ondo-trading-api.md)、[核实周末对冲条件与周一开盘基差风险](03-verify-weekend-hedge.md)。

另依赖[比较并核实 SNDK 对冲场所候选](12-verify-hedge-venue.md)：对冲场所未选定前，Lighter Core 只是候选之一。

起点文档：不逐笔对冲，超上限再对冲，尽量用 maker 回补。审核指出周一开盘基差跳空未覆盖。

用户确认 Binance 账户可用，费率 maker 0%、taker 7.5 bps。按 taker 对冲，Binance 单边 7.5 bps，远高于 Lighter Core（0 费，$20k 往返 1.58 bps）；只有用 maker 单对冲，或规模超出 Lighter 深度时，Binance 才有优势。另有 USDT 计价约 11 bps 的偏差需要处理。

周末研究发现：关键跳变时点是周日 20:00 ET（两所切回 Pyth 隔夜价），不是周一开盘；未对冲库存在此期间变动中位 |290| bps。研究代理提议周日 19:30 ET 前撤单并对冲或打平，尚未决定。

另参考[计算周日切换时点盘口深度与 Ondo 资金费历史](13-task-switch-depth-funding.md)（TODO，不阻塞）。

## Comments
