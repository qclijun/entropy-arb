# 决定风险门禁与紧急退出优先级

Type: grilling
Label: wayfinder:grilling
Status: resolved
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

## Comments

- 2026-11-15 用户调用 implement 推进本票；依赖 01/02/04/06/10 均已 resolved。推荐值以 [Ondo 开发规格](../../../docs/strategies/ondo-lp-maker-spec.md) 6.3 风控为基线，按 SPY 规则调整。
- 第一轮 Q1–Q5（风控级别、动作优先级、规模、采样后定的参数、告警与人工介入）、第二轮 Q6–Q13（预算金额与恢复、未对冲阈值、06 交来的数值、保证金、行情与连接、持有到期收尾、时段不重叠）用户全部采纳推荐答案。未连接账户、未改交易代码。

- 2026-11-24 用户修订：每侧资金不写死，走配置 `capital.side_usd`。本票的美元金额（`size_usd`、`pos_cap_usd`、未对冲告警、日/活动预算，以及采样后定的 `max_opening_wear_usd`）视为在 `capital.base_usd` = $1,000 下写的值，加载时按 `side_usd / base_usd` 同比缩放；bps、秒数和 `margin_l2` 这类比例不缩放。缩放后开仓量低于场所最小名义时拒绝加载。共享加载器已实现（`entropy_arb/maker/config.py` 的 `CAPITAL_SCALED`）。

## Answer

所有数值是**机制验证阶段**的初值，不构成实盘授权；[合约准入](10-decide-contract-admission.md)的必要 UNKNOWN 解决前仍只允许观察或模拟。

### 风控级别

沿用 Ondo 四级，另加 SPY 专有的“仅减仓”（05、04 允许停开仓但继续以 maker 减仓）。除 HALT 外各级都不拦对冲和减仓。

| 级别 | 动作 | 恢复 |
| --- | --- | --- |
| 仅减仓 | 撤开仓部分，只保留可核实的减仓 maker 量 | 条件消失（及冷却）后自动 |
| L1 暂停市场 | 撤该市场全部 Arcus 挂单、不新挂 | 条件消失并冷却 `T_cool`，或重连并完成 REST 对账后自动 |
| L2 停止挂单 | 全撤；对冲和退出照常 | 人工确认后按[重启流程](06-decide-fill-hedge-recovery.md)恢复 |
| L3 强制平仓 | L2 + Arcus taker 减仓、RH 跟随；RH 不可用时 Arcus 只减到与 RH 腿匹配 | 人工 |
| HALT | 全撤一次后不再发任何单（含对冲） | 人工 |

### 动作优先级

限频紧张时（RH Standard 每分钟 60 次 sendTx）：撤单 > RH 对冲 > taker 减仓（L3 或持有到期）> 补查成交和状态 > 减仓挂单 > 开仓挂单与改价。人工发出的 HALT 或全撤任何时候排第一。

### 门禁与参数

| 类别 | 条件 | 级别 | 初值 |
| --- | --- | --- | --- |
| 规模 | 每侧开仓目标 `size_usd`；兜底硬门禁 `pos_cap_usd`（每次最多一个未平批次，\|净仓\| 天然不超过一张单） | 超限不挂开仓 | $2,000 / $2,000 |
| 最小量 | 每单须同时满足 Arcus 0.001 SPY / $5 与 RH 0.01 SPY / $10 | 不满足不挂 | — |
| 每日预算 | `daily_loss_limit_usd`，台北日界 | 仅减仓；下一个台北 00:00 其他门禁通过则自动恢复 | $20 |
| 活动预算 | `campaign_loss_limit_usd` | L2 并停用策略，复盘后人工恢复 | $150 |
| 预算预留 | 当前损失 + 两侧挂着的开仓部分预估磨损之和（两侧分别计入，不按净额互抵）须 ≤ 限额 | 不通过不挂开仓 | — |
| 未对冲 | 未对冲 > `unhedged_alarm_usd` 持续 `T_hedge_timeout` | L2 | $500 / 10 s |
| 未对冲持续 | 进入 L2 后 `T_force` 仍 > $500 | L3 | 2 min |
| 精度残余 | 小于一个 RH 最小单 | 不设时限 | — |
| Arcus 结果不明 | 超过确认时间窗仍不明 / 持续 | 仅减仓 / L2 | 30 s / 5 min |
| RH IOC 结果不明 | `hedge_unknown_settle_sec` 后读 RH 真实仓位定案 | — | 5 s |
| 对账不一致 | 单场所偏差超过容差（Arcus 一个步长 0.001 SPY；RH 小于一个最小单 0.01 SPY）、tradeId 冲突等 | L2；仓位读数也不可靠时 HALT | — |
| 接口报错 | 下单/撤单连续失败 `N_err` 次 | L2 | 3 |
| 保证金 | 任一所已用 / 余额 > `margin_l2` | L2 + 告警补资金 | 60% |
| 强平 | 强平事件或强平拒单码 | HALT | — |
| 盘口失效 | Arcus 盘口超过 `T_stale_book` 未更新 | L1 | 5 s；`T_cool` 60 s |
| 推送断开 | Arcus 私有 WS 断开 > 10 s，或 RH 盘口/账户推送断开 > 5 s | L1，重连并 REST 对账后恢复 | — |
| 死人开关 | 心跳间隔 / 超时 | Arcus 撤全部挂单 | 5 s / 15 s |
| 剧烈波动 / 基差异常 | 1 分钟 mid 变动、基差偏离阈值 | 仅减仓，冷却 5 min | 阈值待采样 |
| 持有到期 | 批次到 `max_batch_hold_sec` | 仅减仓内自动 taker 收尾；2 min 未平完 L3 + 告警 | 时限待采样 |

**资金**：两所各备约 $1,000，使持仓到 `pos_cap` 时保证金占用 ≤ 40%（实际约 2 倍杠杆）；两所保证金不能互抵。

### 持有到期 taker 收尾

批次到 `max_batch_hold_sec` 时撤其开仓余量，Arcus taker IOC 平仓，限价 mid ± `unwind_slip_bps` = 15 bps（Base 档 taker 费 2.25 bps），RH 按差额跟随；未成交完在下一次盘口更新重发；2 min 后仍未平完升 L3 并告警。

### 时段不重叠与停牌

- **RH 不可交易**（停牌、休市或状态未知）而 Arcus 开着：L1 全撤 Arcus 挂单，已对冲两腿持有不动；若有未对冲量，按 L3 匹配规则 Arcus taker 只减到与 RH 腿相等，不把已对冲部分变成单腿裸露。
- **Arcus 不可交易**而 RH 开着：L1，已发生的 Arcus 成交继续以 RH 对冲。
- 两所恢复且各自冷却与对账完成后才重新报价。

### 采样后定值的参数

`max_opening_wear_usd`、`max_batch_hold_sec`、普通改价最小幅度与最短间隔、1 分钟波动阈值、基差偏离阈值在开发验收前不定值；配置为空时不允许实盘开仓。建议值由新任务票[SPY 双所只读盘口与成交采样](11-task-spy-depth-sampling.md)产出。

### 告警与人工介入

L2、L3、HALT、对账不一致、预算耗尽推送现有 Telegram bot（与 Ondo 共用）；仅减仓与 L1 只写日志并每日汇总。所有人工恢复都走 06 的重启流程，不直接解除门禁。
