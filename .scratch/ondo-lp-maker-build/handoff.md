# 交接：Ondo LP Maker 实现与验证

## 前沿

- [18：多日前向回放复筛与 go/no-go](issues/18-multi-day-forward-rescreen.md) done；只读离线分析，未改实盘配置、未下单。
- 数据已够复筛：相较 12-08 单日报告，新增 ET 周二至周四完整数据，合计 4 个工作日。已实际扫描 2026-12-07 至 12-10 原始文件：五市场 Ondo 均覆盖完整 UTC 日，最大接收间隔 2.20 分钟；两路 Lighter 均 0 nonce gap / 0 missing nonce。
- 结果：85/85 格完成；**仅 XAG RTH GO**（4 天经济通过、42 笔、聚合前 10 分钟占比 16.4%）。GO 只指向下一张硬护栏 + 小仓位 switchback 设计票，不直接扩量或工作日上线。报告：`assets/forward-multi-day-2026-12-11/report.md`。
- 18 已收口后，当前没有已创建的执行中工单；若继续，下一票只针对 XAG RTH 的硬护栏 + switchback。旧票 11/14/17 的状态落后于已有实盘和结算记录，不要仅凭旧状态选票。
- 实盘点：`live/config-maker.yaml` 当前为 d4、`$20/$60`；`ondo-maker.timer` 已启用，下次触发 2026-12-12 08:50 CST。18 不修改这些配置。
