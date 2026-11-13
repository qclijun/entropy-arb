# 09: 周一平仓

**What to build:** 下一常规交易日自动把周末带过来的两腿平掉。依据规格 6.2。

- 09:30 ET 起，Ondo 在减仓侧最优价挂 reduce-only post-only 单，跟价沿用第 5 节防抖参数（不受前方深度与不改变 mid 的限制）；每笔成交按逐笔对冲减少 Lighter 腿。
- `t_unwind_deadline`（15:30 ET）仍有剩余：平仓目标量 0，Ondo reduce-only IOC（mid ± `unwind_slip_bps`），Lighter 跟随。
- 兜底失败的剩余计入下个周末起始持仓（受持仓上限约束）并告警。

**Blocked by:** 08

**Status:** done

- [x] 回放：周一挂单只在减仓侧、reduce-only，成交后 Lighter 同步减少
- [x] 15:30 ET 剩余被 IOC 平掉；注入 IOC 失败时结转并告警
- [x] 结转持仓在下个周末开窗时计入持仓上限
- [x] 遇休市顺延到下一交易日

## 实现备注（2026-11-13）

- 时间由 `Weekend` 给出（工单 08 的交易日已含休市顺延）：`trading_open_ts` 09:30 ET 起挂单平仓，`unwind_deadline_ts`（配置 `window.t_unwind_deadline_et`，严格 HH:MM、须在 09:30–16:00 之间）起 IOC，`cash_close_ts` 16:00 ET 结转。周末对象持续到这个 16:00，周一重启仍是同一个周末；重启时从账本恢复收窗 / 19:45 检查 / 结转状态，不重做。
- 周一挂单：`strategy.decide_unwind` —— 整个持仓一张 reduce-only post-only 单，挂在减仓侧"他人最优价"（排除我方挂单），不受前方深度与 mid 规则约束；跟价、被拒退避沿用生命周期参数。L1+ 或 Lighter 不可交易（`Hedger.tradable`）时暂停挂单（用户决定 L1+ 暂停）。
- 截止后：先撤周一挂单，确认终态后才发 reduce-only IOC（不与挂单同时覆盖整仓）；平仓目标量 0，Lighter 不可交易时匹配 Lighter 腿。IOC 在任何低于 HALT 的级别都执行；不看 L1 冷却，只看盘口本身是否新鲜。
- 16:00 ET（用户决定）：剩余 ≥ Ondo 最小名义额 → `carry_over` 事件 + 告警，两腿保持对冲；仍有结果不明的 IOC 时等它落定。结转持仓经账本库存进入下个周末的持仓上限（测试）。
- 模拟器：挂单式 reduce-only 只把成交截到持平（`# shortcut:`，待 12 沙盒核对真实行为）。
- 回放（真实数据，周日 06:00 ET → 周一 16:30 ET）：周一 10:21–10:37 ET 19 笔 post-only 卖单成交平掉 7.382，全部在减仓侧，Lighter 同步到 0；无需 IOC，无结转。
- 已知限制：16:00 ET 时进程不在线则不会写 `carry_over`、不告警（库存仍经账本结转）；Core 只管一个周末，由实盘入口每周新建（12/13）。
