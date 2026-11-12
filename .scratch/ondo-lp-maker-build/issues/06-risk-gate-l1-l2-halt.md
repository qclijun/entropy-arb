# 06: 风控门禁 L1/L2/HALT 与告警

**What to build:** 风险门禁按规格 6.3 把各类异常映射到 L1 / L2 / HALT，削减或清空挂单，但永远不拦对冲和减仓；重要级别推送 Telegram。

- L1 暂停市场：盘口失效 `T_stale_book`、推送断开（Ondo 私有 WS > 10 s，Lighter > 5 s；重连并 REST 对账后恢复）、剧烈波动 `vol_1m_bps`、基差偏离 60 分钟滚动中位 > `basis_dev_bps`；条件消失持续 `T_cool` 后自动恢复。波动、基差只停挂单，不平已对冲两腿。
- L2 停止挂单：接口连续失败 `N_err`、对冲失败（未对冲 > `unhedged_alarm_usd` 持续 `T_hedge_timeout`）、保证金占用 > `margin_l2`；账户全撤，人工确认后按启动流程重启。
- HALT：强平事件、拒单码 `account_in_liquidation`、启动严格对账不过；不再发任何新单。
- 风控级别变化（含触发值）写入账本。
- 告警：L2、L3、HALT 推 Telegram bot；L1 只写日志并出每日汇总。仓库目前没有 Telegram 推送，需新增。

**Blocked by:** 03, 04

**Status:** ready-for-agent

- [ ] 6.3 表中每个 L1/L2/HALT 触发条件有一个回放或单测用例
- [ ] 任一级别下对冲 IOC 与减仓单仍放行（测试）
- [ ] L1 恢复遵守 `T_cool`；L2 不自动恢复
- [ ] 风控级别变化事件含触发值
- [ ] L2+ 告警可发到 Telegram（可用假 bot 测）
