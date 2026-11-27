# 决定对冲场所、库存与对冲规则

Type: grilling
Label: wayfinder:grilling
Status: resolved
Assignee: qclijun（agent）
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

- 2026-11-09 与用户逐题确认（grilling 两轮），答案见下。依据补充：Lighter Core SNDK（market 139）`size_decimals` 4、`min_base_amount` 0.0035、`min_quote_amount` $10、maker/taker 0、初始保证金 6.66%（约 15x）；Ondo SNDK-USD.P `baseIncrement` 0.001、maxLeverage 5，11-13 起费率 maker 2 bps / taker 5 bps。

## Answer

SNDK 首版：只用 Lighter Core 对冲，逐笔对冲，周末结束只撤单不平仓，带着已对冲的两腿过周日 20:00 ET 切换，下一个常规交易日盘中用 Ondo maker 平仓、收盘前 taker 兜底。以下都是策略层配置取值，核心（工单 05）不写死。

### 规则（已定）

1. **对冲场所**：只用 Lighter Core（0 费；$5k/$20k 往返 1.23/1.58 bps；±25 bps 单边 $0.7–1.1M；周日切换时基差变化中位 |2.7| bps）。Binance 不建适配器，作为备选：规模超出 Lighter 深度或 Lighter 出故障时再评估（taker 7.5 bps、USDT 计价约 11 bps 偏差需要另行处理）。
2. **对冲触发——逐笔**：对冲目标量 = −(Ondo 净持仓，按 SNDK 个数)。差额 ≥ Lighter 最小单量（0.0035 SNDK 且 ≥ $10）就对冲，否则累积到下一笔。理由：周末内部漂移中位 |65| bps、最大 416 bps，$5k 未对冲库存的中位漂移约 $32，与周末奖励同一量级；Lighter 对冲几乎免费。"maker 回补"由双边挂单自然完成：减仓侧成交 → Ondo 净持仓下降 → 对冲目标量随之下降。
3. **触发时机**：WS 成交推送立即触发对冲 IOC，记为待核对；REST 按 fill id 核对后入账。两者不一致时以 REST 为准重算对冲目标量（05 的生命周期硬规则）。
4. **IOC 价格**：限价 = 发送时 Lighter 对手价（买取卖一、卖取买一）± `hedge_slip_bps`，并封顶在 mid ± `hedge_max_slip_bps`（防过期或异常盘口）。部分成交或未成交不追价，下一次 Lighter 盘口更新后按新差额重发。（2026-11-28 由 mid ± 5 bps 改：价差 > 10 bps 时 mid 锚点够不到卖一，回放出现 49 s 未对冲 → L2。）
5. **数量对齐**：按基础币数量对齐，不按 USD 名义额换算（避开两所约 8 bps 价差）。Ondo 单位 0.001 是 Lighter 0.0001 的整数倍，总能精确对齐。平仓后 Lighter 上低于最小单量的残余记为容差，不强行处理。
6. **两个上限**：
   - **持仓上限** `pos_cap_usd`：口径为 Ondo 已成交净持仓 + 加仓侧未终态挂单剩余量，按名义额计。达到后停挂加仓侧，减仓侧照常。这替换 06 规则 5 的判断量（已在 06 留评论）。
   - **库存上限** = 对冲死区（Lighter 最小单量）。未对冲的已成交敞口超过 `unhedged_alarm_usd` 且持续 `T_hedge_timeout` 时，交给工单 08 处理（例如清空挂单）。
7. **周日窗口结束**：挂单窗口结束时（06 规则 3）全撤，确认所有挂单到终态、对冲已经 REST 核对、净敞口（Ondo + Lighter）≈ 0，然后两腿持有过切换。不在周日用 Ondo taker 平仓：工单 13 显示 17:00 EST 起 Ondo 0–5 bps 深度只剩平时的 13–20%。上述确认做不到时由工单 08 处理。
8. **平仓**：下一个常规交易日（按 Ondo 时刻表，通常是周一；遇休市顺延）09:30 ET 起，Ondo 在减仓侧最优价挂 reduce-only post-only 单（maker 2 bps），跟价沿用 06 的防抖参数（工作日用外部 oracle，06 关于自我影响 oracle 的限制不适用）；每笔成交按规则 2 逐笔减少 Lighter 腿。`t_unwind_deadline` 到时仍有剩余，Ondo 改用 IOC（限价 mid ± `unwind_slip_bps`）平掉，Lighter 跟随。
9. **结转**：兜底失败留下的持仓计入下个周末的起始持仓，受持仓上限约束，并告警。

### 参数

| 参数 | 初值 | 依据 / 待验证 |
| --- | --- | --- |
| `pos_cap_usd` | $15k（3 × `size_usd`） | 保证金：Ondo 5x 时 $15k 持仓 + $5k 挂单约占 $4k，Lighter 设 5x 约占 $3k；一个交易日内用 maker 平完 |
| `unhedged_alarm_usd` / `T_hedge_timeout` | $1k / 10 s | 动作由工单 08 定 |
| `hedge_slip_bps` | 2 bps（越过对手价；原 mid ± 5 bps） | $5k 往返实测约 1.2 bps；2026-11-28 改为对手价锚点 |
| `hedge_max_slip_bps` | 25 bps（距 mid 封顶） | 2026-11-28 新增，防过期 / 异常盘口 |
| `t_unwind_deadline` | 15:30 ET | 等工单 04 的工作日深度数据复核 |
| `unwind_slip_bps` | 10 bps | Ondo taker 5 bps 另计 |
| Lighter 杠杆 | 5x | 保证金与强平阈值由工单 08 复核 |

### 留给其他票

- 08：对冲长时间补不齐、窗口结束时无法确认已对冲、Lighter 不可用、兜底失败时的动作。
- 04 / 09：工作日深度是否足够让平仓在 15:30 ET 前完成；工作日减仓挂单是否顺带计入工作日奖励，不影响本规则。
- 资金费：两腿只持有约一个交易日，工作日资金费差约 0.13 bps/h，可忽略；周末逐笔对冲时的跨所资金费差见工单 13，计入策略收益核算，不改变规则。
