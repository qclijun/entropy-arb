# 07: L3 强制平仓与平仓目标量

**What to build:** 进入 L3 时，策略设平仓目标量，Ondo 用 reduce-only IOC 平仓，Lighter 逐笔跟随，不会把已对冲部分变成反向裸露。依据规格 6.3、3.1（对冲执行器）。

- L3 = L2 + 平仓目标量；两所都可交易时为 0；Lighter 不可用时取 −(Lighter 当前持仓)。
- Ondo reduce-only IOC 限价 = mid ± `unwind_slip_bps`。
- 触发：进入 L2 后 `T_force` 内未对冲仍 > $1k。
- 账本记录平仓目标量事件。

**Blocked by:** 02, 06

**Status:** done

- [x] 注入 Lighter 对冲持续失败：L2 → `T_force` 后 L3，Ondo 只减到与 Lighter 腿匹配
- [x] 两所正常时 L3 平到两所净持仓 ≈ 0
- [x] reduce-only 约束下不会开出反向仓位（测试）

## 实现备注（2026-11-13）

- 触发：`RiskGate` 新增 L3 触发 `hedge_failed`：任一 L2 进入后满 `risk.t_force_sec`，未对冲仍 > `unhedged_alarm_usd` → L3，锁存；重启需 `start(ack_risk=True)`，与 L2/HALT 同。按"进入 L2 后"字面实现，不限于对冲类 L2。
- 平仓执行：复用 `Hedger`（`reduce_only=True, tag="unwind"`，成交经 Core 的拉取入账）在 Ondo 上做 reduce-only IOC，限价 mid ± `hedge.unwind_slip_bps`；同一步先平 Ondo 再让 Lighter 跟随。
- 平仓目标量：Lighter 可交易（用户决定：最近一次下单无失败、流在线、盘口有 mid，每步重判）→ 0；否则 −(Lighter 账本持仓)。再夹到 [0, 当前持仓] 之间，只减不反手；变化写 `close_target` 事件。
- 有未确认推送成交或 Ondo 盘口过期（stale_book）时本步不平仓，等真实持仓/价格可信。
- 已知限制：Lighter 一次失败后要等下一次对冲成功才算恢复；匹配状态下没有对冲差额，所以停在"Ondo 与 Lighter 腿匹配"，由人工处理（`# shortcut:` 已注，工单 13 再看）。
- 模拟器：reduce-only IOC 按当前持仓封顶，不会开反向仓位；reduce-only post-only 未建模（断言）。
- 回放不受影响（无 L3）：指标与工单 06 一致。
