# 06: 风控门禁 L1/L2/HALT 与告警

**What to build:** 风险门禁按规格 6.3 把各类异常映射到 L1 / L2 / HALT，削减或清空挂单，但永远不拦对冲和减仓；重要级别推送 Telegram。

- L1 暂停市场：盘口失效 `T_stale_book`、推送断开（Ondo 私有 WS > 10 s，Lighter > 5 s；重连并 REST 对账后恢复）、剧烈波动 `vol_1m_bps`、基差偏离 60 分钟滚动中位 > `basis_dev_bps`；条件消失持续 `T_cool` 后自动恢复。波动、基差只停挂单，不平已对冲两腿。
- L2 停止挂单：接口连续失败 `N_err`、对冲失败（未对冲 > `unhedged_alarm_usd` 持续 `T_hedge_timeout`）、保证金占用 > `margin_l2`；账户全撤，人工确认后按启动流程重启。
- HALT：强平事件、拒单码 `account_in_liquidation`、启动严格对账不过；不再发任何新单。
- 风控级别变化（含触发值）写入账本。
- 告警：L2、L3、HALT 推 Telegram bot；L1 只写日志并出每日汇总。仓库目前没有 Telegram 推送，需新增。

**Blocked by:** 03, 04

**Status:** done

- [x] 6.3 表中每个 L1/L2/HALT 触发条件有一个回放或单测用例
- [x] 任一级别下对冲 IOC 与减仓单仍放行（测试）
- [x] L1 恢复遵守 `T_cool`；L2 不自动恢复
- [x] 风控级别变化事件含触发值
- [x] L2+ 告警可发到 Telegram（可用假 bot 测）

## 实现备注（2026-11-13）

- `entropy_arb/maker/risk.py`：`RiskGate.evaluate(Observation) -> [Change]`，纯逻辑；Core 每步构造观测、写 `risk_level` 事件（触发名、级别、触发值、阈值、门级别）。
- **HALT 例外**：用户决定 HALT 连对冲也停（全撤一次后不发任何单）；L1–L2 对冲照常。spec 6.3 首句已同步。
- 下单/撤单的传输层异常（`VenueError`）按"结果不明"处理并计入连续失败；任一成功清零，连续 ≥ `n_err` → L2。
- 保证金率随对账周期（`reconcile_sec`）拉取，不是每步。
- L2/HALT 锁存跨重启：账本里最近一次 `risk_ack` 之后仍有 L2/HALT → `start()` 拒绝；人工 `start(ack_risk=True)` 写 `risk_ack` 后放行。
- L2 全账户撤单失败会在下一步重试；推送中断的恢复对账只在两条流都恢复后才触发。
- 基差：滚动中位数需 ≥10 分钟样本才判定；缺 mid 时 vol/基差保持原状态。"1 分钟波动"取 60 s 内 mid 的极差。
- 未做：L1 日汇总（归工单 15 日报）；`telegram_from_env` 已有，由实盘入口接入（工单 12/13）；`in_liquidation` 由各适配器映射（工单 12）；L3 留给工单 07。
- 真实数据回放（SNDK 周日 ~14 h）：L1 进入 basis 8 / stale_book 2 / vol 9，终态 L0；其余指标与工单 05 一致。
