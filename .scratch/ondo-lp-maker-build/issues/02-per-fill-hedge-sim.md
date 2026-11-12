# 02: 逐笔对冲（模拟 Lighter）

**What to build:** Ondo 每笔成交后，对冲执行器在模拟 Lighter 上用 IOC 把两所净敞口压回对冲死区内。依据规格 6.1 与 3.2。

- 对冲目标量 = −(Ondo 净持仓，按 SNDK 个数)；差额 ≥ Lighter 最小单量（0.0035 且 ≥ $10）才发，否则累积。
- IOC 限价 = 发送时 Lighter mid ± `hedge_slip_bps`；部分成交或未成交不追价，下次 Lighter 盘口更新按新差额重发。
- WS 成交推送立即触发对冲并记"待核对"；REST 按 fill id 核对后入账；不一致时以 REST 为准重算对冲目标量。
- 数量按基础币对齐，不按 USD 换算；平仓后低于最小单量的残余记为容差。
- 对冲执行器结果不明时先查后决定，不盲目重发（本票做到"不重发"，完整结果不明处理见 04）。

**Blocked by:** 01

**Status:** done

- [x] 回放中每笔 Ondo 成交后，两所净敞口在 Lighter 最小单量死区内
- [x] 低于最小单量的差额累积到下一笔再对冲（测试覆盖）
- [x] 注入 IOC 部分成交 / 零成交：不追价，盘口更新后按差额重发
- [x] 注入 WS 与 REST 成交不一致：以 REST 为准重算，账本无重复对冲
- [x] 账本可推导未对冲敞口与在途对冲量

## 实现备注（2026-11-13）

- 对冲执行器在 `entropy_arb/maker/hedge.py`；模拟 Lighter 盘口来自 `logs/minutes-lighter-SNDK.csv` 每分钟收盘买一卖一，每侧挂 `sim_hedge.top_notional_usd`（无深度数据，假设值）。
- 推送成交先计入对冲目标量（待核对，记在对冲 intent 的 `unconfirmed_fills`）；REST 入账即转正。超过 `hedge.push_confirm_sec` 仍未入账时先查订单：场所成交量确认则继续等 REST，否则丢弃推送（`push_dropped`），以 REST 为准重算。**`push_confirm_sec` 是规格第 8 节没有的新参数，示例取 10 s，需在规格参数表补上。**
- IOC 限价向 mid 取整，不超过 `hedge_slip_bps`。
- 真实数据回放（2026-11-08 11:00 至 2026-11-09 00:55 UTC）：975 笔对冲 IOC，6252 步净敞口全部在死区内，账本与两个模拟场所持仓全程一致。
- 未做：未对冲敞口没有单独的账本接口（两所 `inventory` 相加即可，06 需要时再加）；结果不明的对冲 IOC 会一直阻塞后续对冲，直到 04 加上放弃时间窗。
