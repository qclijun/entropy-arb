# 08: 周末窗口：开窗前资格核对、开窗、收窗、19:45 检查

**What to build:** 策略按规格第 4 节时间线自动跑一个周末：开窗前核对资格，周五晚开窗挂单，周日收窗全撤并带已对冲两腿过切换。

- 开窗前：公开 schedule API 核对 SNDK 本周合格且预算 ≥ `min_weekly_budget`，否则整个周末不开窗并告警。
- 开窗：周五 20:00 ET 内部 oracle 生效后 + 起点偏移，按启动流程开始。
- 收窗：周日 20:00 ET − `t_end_buffer` 全撤，确认挂单全部终态、对冲已 REST 核对、两所净敞口 ≈ 0。
- 19:45 ET 仍有净敞口 > $1k 或挂单未终态 → L3（匹配 Lighter）。
- 周日不用 Ondo taker 平仓。
- 交易日按 Ondo 时刻表确定（遇休市顺延），供 09 使用。

**Blocked by:** 07

**Status:** done

- [x] 资格不满足时不开窗并告警（用录制的 schedule 响应测试）
- [x] 回放一个完整周末：开窗、收窗时刻正确，收窗后无未终态挂单
- [x] 注入收窗时对冲未核对：19:45 ET 触发 L3
- [x] 时区与夏令时切换处理正确（测试）

## 实现备注（2026-11-13）

- `entropy_arb/maker/window.py`：`weekend_for(ts, cfg) -> Weekend`（开窗 = 周五 20:00 ET + `start_offset_sec`；收窗 = 周日 20:00 ET − `t_end_buffer_sec`；检查 = 周日 19:45 ET；周末持续到下一交易日 09:30 ET，所以周日夜里重启仍是同一个周末）。时区用 `zoneinfo` 的 America/New_York，3 月 / 11 月夏令时切换有测试。
- 交易日：跳过周末与配置 `window.holidays`（带引号的 ISO 日期；NYSE 全天休市，手工维护，`# shortcut:` 已注）。`Weekend.trading_day` 供 09 用。
- 资格（用户决定）：配置 `window.eligible_markets` 手工维护（API 没有市场列表）；每市场预算 = schedule API 的 `makerPoolUSDC` / `eligible_count`，低于 `min_weekly_budget_usd`、或 schedule 里没有覆盖本周末的奖励周 → 不开窗，写 `window_refused` 并告警（`Core.refuse_window`）。录制响应在 `tests/fixtures/ondo-rewards-schedule-2026-11-13.json`；实盘拉取归 12/13 入口。
- Core 收窗：首个 ≥ 收窗时刻的步全撤（`window_close`）；之后直到 19:45 每步强制对账；挂单 / 对冲 / 平仓 IOC 全部终态、收窗后有一次干净对账、净敞口在对冲死区内 → `window_closed_ok`。
- 19:45 检查（在本步撤单之后执行）：净敞口 > `unhedged_alarm_usd`、取不到价格、或有未终态订单（含结果不明的对冲 / 平仓 IOC，即"对冲未核对"）→ L3 `weekend_close`，写 `window_check`。
- 周日 00:00 ET 到下一交易日开盘：平仓目标量一律匹配 Lighter 腿（不在周日用 Ondo taker 平掉已对冲部分），任何 L3 来源都一样。
- 占位参数（待 11 定）：起点偏移 5 min、`t_end_buffer` 30 min（配置校验要求在 19:45 前收窗）、`min_weekly_budget` $2,500。
- 回放：录制数据没有周五，用周日（11-08 06:00–21:00 ET）跑到收窗后：19:30 ET 收窗并当步确认，19:45 检查通过，收窗后挂单 0，两腿 7.382 / −7.382 带过切换。
- 未做：重启后不记得本周末已被拒（入口每次启动重新核对资格，会再告警一次）；收窗与 L2/HALT 同一步时会发两次全撤（无害）。
