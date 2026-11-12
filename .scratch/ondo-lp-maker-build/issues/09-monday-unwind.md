# 09: 周一平仓

**What to build:** 下一常规交易日自动把周末带过来的两腿平掉。依据规格 6.2。

- 09:30 ET 起，Ondo 在减仓侧最优价挂 reduce-only post-only 单，跟价沿用第 5 节防抖参数（不受前方深度与不改变 mid 的限制）；每笔成交按逐笔对冲减少 Lighter 腿。
- `t_unwind_deadline`（15:30 ET）仍有剩余：平仓目标量 0，Ondo reduce-only IOC（mid ± `unwind_slip_bps`），Lighter 跟随。
- 兜底失败的剩余计入下个周末起始持仓（受持仓上限约束）并告警。

**Blocked by:** 08

**Status:** ready-for-agent

- [ ] 回放：周一挂单只在减仓侧、reduce-only，成交后 Lighter 同步减少
- [ ] 15:30 ET 剩余被 IOC 平掉；注入 IOC 失败时结转并告警
- [ ] 结转持仓在下个周末开窗时计入持仓上限
- [ ] 遇休市顺延到下一交易日
