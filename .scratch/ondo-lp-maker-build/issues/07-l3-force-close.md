# 07: L3 强制平仓与平仓目标量

**What to build:** 进入 L3 时，策略设平仓目标量，Ondo 用 reduce-only IOC 平仓，Lighter 逐笔跟随，不会把已对冲部分变成反向裸露。依据规格 6.3、3.1（对冲执行器）。

- L3 = L2 + 平仓目标量；两所都可交易时为 0；Lighter 不可用时取 −(Lighter 当前持仓)。
- Ondo reduce-only IOC 限价 = mid ± `unwind_slip_bps`。
- 触发：进入 L2 后 `T_force` 内未对冲仍 > $1k。
- 账本记录平仓目标量事件。

**Blocked by:** 02, 06

**Status:** ready-for-agent

- [ ] 注入 Lighter 对冲持续失败：L2 → `T_force` 后 L3，Ondo 只减到与 Lighter 腿匹配
- [ ] 两所正常时 L3 平到两所净持仓 ≈ 0
- [ ] reduce-only 约束下不会开出反向仓位（测试）
