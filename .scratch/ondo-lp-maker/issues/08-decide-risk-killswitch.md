# 决定风控与 kill switch

Type: grilling
Label: wayfinder:grilling
Status: resolved
Assignee: qclijun（agent）
Parent: [规划 Ondo 流动性池挂单 × Lighter 对冲策略](../map.md)
Blocked by: 06, 07

## Question

哪些条件触发撤单、停止新增或强制减仓：任一腿行情或成交推送 stale、波动阈值、单周和累计最大亏损、周一开盘前的时间窗、奖励规则或合格市场变化、保证金占用阈值。触发后各自的动作和恢复条件是什么？

## Context

依赖：[决定挂单规则](06-decide-quote-rules.md)、[决定对冲场所、库存与对冲规则](07-decide-inventory-hedge.md)。

起点文档列了库存上限、剧烈波动撤单与 stale 全撤，数值未定。

周末研究发现：关键跳变时点是周日 20:00 ET（两所切回 Pyth 隔夜价），不是周一开盘；未对冲库存在此期间变动中位 |290| bps。研究代理提议周日 19:30 ET 前撤单并对冲或打平，尚未决定。

另参考[计算周日切换时点盘口深度与 Ondo 资金费历史](13-task-switch-depth-funding.md)（TODO，不阻塞）。

## Comments
- 2026-11-09 与用户两轮 grilling 逐题确认，答案见下。阈值依据：11-08 周末 Ondo SNDK 1 分钟 mid 变动中位 3.6 bps、p99 45 bps、最大 108 bps；分钟级 Ondo−Lighter 基差中位 −10 bps、p1/p99 −41/+25 bps（只有一天样本，两边采样时刻不一致，偏宽）。

## Answer

风控用四级动作；所有触发条件映射到其中一级。任何一级都不拦对冲和减仓（05）。阈值都是初值，由工单 10 的回放与小额实盘校准。

### 动作级别

| 级别 | 动作 | 恢复 |
| --- | --- | --- |
| L1 暂停市场 | 撤该市场挂单、停新挂 | 条件消失并持续 `T_cool` 后自动恢复 |
| L2 停止挂单 | 账户全撤、停所有新挂；对冲与平仓照常 | 人工确认后按 05 启动流程重启（全撤 → 补拉成交 → 严格对账） |
| L3 强制平仓 | L2 + 设平仓目标量，Ondo 用 reduce-only IOC 平仓，Lighter 跟随 | 人工 |
| HALT | 不再发任何新单，只留死人开关撤单 | 人工 |

L3 的平仓目标量：两所都能交易时为 0；Lighter 不可用时取 −(Lighter 当前持仓)，即 Ondo 只减到与对冲腿匹配，避免把已对冲部分变成反向裸露。平仓目标量是对 05 接口的修订（已在 05 留评论，GLOSSARY 新增"平仓目标量"）。

### 触发条件

| 类别 | 条件 | 级别 | 参数初值 |
| --- | --- | --- | --- |
| 盘口失效 | Ondo 盘口超过 `T_stale_book` 未更新 | L1 该市场 | 5 s；`T_cool` 60 s |
| 推送断开 | Ondo 私有 WS 断开 > 10 s，或 Lighter 盘口/账户推送断开 > 5 s | L1 该账户全部市场，重连并完成 REST 对账后恢复 | — |
| 接口报错 | Ondo 或 Lighter 下单/撤单连续失败 `N_err` 次 | L2 | 3（沿用仓库 `max_consecutive_errors`） |
| 死人开关 | 心跳间隔 / 超时 | Ondo 撤全部挂单 | 5 s / 15 s |
| 对冲失败 | 未对冲 > `unhedged_alarm_usd` 持续 `T_hedge_timeout`（07） | L2 | $1k / 10 s |
| 对冲失败持续 | 进入 L2 后 `T_force` 仍 > $1k | L3（匹配 Lighter） | 5 min |
| 剧烈波动 | Ondo 或 Lighter 1 分钟 mid 变动 > `vol_1m_bps` | L1 该市场 | 50 bps；`T_cool` 5 min |
| 基差异常 | Ondo−Lighter 基差偏离 60 分钟滚动中位 > `basis_dev_bps` | L1 该市场 | 40 bps；`T_cool` 5 min |
| 周亏损 | 本周净交易损失 > `weekly_loss_usd` | L2，本周不再挂，下周人工确认后恢复 | $100 |
| 累计亏损 | 实盘起累计净交易损失 > `total_loss_usd` | L2 并停用策略，回工单 10 复盘 | $300 |
| 保证金 | 任一场所 已用保证金 / 保证金余额 > `margin_l2` | L2 + 告警补资金 | 60% |
| 强平 / 严重偏差 | 任一场所强平事件、拒单码 `account_in_liquidation`、启动严格对账不过 | HALT | — |
| 周日切换前 | 19:45 ET 仍有净敞口 > $1k 或挂单未到终态 | L3（匹配 Lighter） | 19:45 ET |
| 资格变化 | 开窗前 schedule API 显示 SNDK 本周不合格，或预算 < `min_weekly_budget` | 该市场整个周末不开窗 + 告警 | — |
| 周一兜底失败 | 07 规则 8 的 IOC 后仍有剩余 | 告警，按 07 规则 9 结转 | — |

### 口径与资金准备

- **亏损**：按 GLOSSARY "净交易损失"计算，包括两腿浮动与已实现损益、手续费、资金费、保守退出成本；奖励单列、不抵减。按自然周算（周五窗口开始至下周四）。限额随工单 10 定的实盘规模按比例缩放。
- **资金准备**：两腿的保证金不能跨场所互抵。每个场所要备足资金，使持仓到上限（$15k）时保证金占用 ≤ 40%，即实际杠杆约 2 倍，Ondo、Lighter 各约 $8k。这样可以承受周一开盘最大约 639 bps 的跳变。
- **波动、基差只停挂单**：已对冲的两腿不怕单边波动，所以不平仓。

### 告警

L2、L3、HALT、资格核对失败、周一兜底失败都推送到 Telegram bot；L1 只写日志，每日汇总。对应 `docs/go-live-checklist.md` 里"告警推送到手机"的待办。规则文本的变化无法自动检测，归入每周人工例行检查（map Not yet specified）。
