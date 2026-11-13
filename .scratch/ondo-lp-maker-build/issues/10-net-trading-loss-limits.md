# 10: 净交易损失与亏损限额

**What to build:** 账本能算出每周与累计净交易损失，超过限额自动进入 L2。依据规格 6.3 亏损口径。

- 净交易损失 = 两腿浮动与已实现损益 + 手续费 + 资金费 + 保守退出成本；奖励单列、不抵减。
- 资金费结算写入账本事件（分两所）。
- 自然周：周五窗口开始至下周四。
- 周亏损 > `weekly_loss_usd` → L2，本周不再挂；累计 > `total_loss_usd` → L2 并停用策略。

**Blocked by:** 02, 06

**Status:** done

- [x] 手算样例与推导结果一致（含手续费、资金费、退出成本）
- [x] 周边界按周五窗口开始切分（测试）
- [x] 超周限额进入 L2 且本周不自动恢复；超累计限额停用
- [x] 奖励不进入净交易损失

## 实现备注（2026-11-13）

- `entropy_arb/maker/loss.py`：`net_value` 是"现在平掉两腿"的可退出损益 —— 成交现金流（买为负、卖为正）+ 持仓按当前 mid 计值 − 手续费 − 资金费 − 保守退出成本。`total_loss = max(0, -net_value)`，盈利可抵减累计损失。
- 手续费随 `Fill.fee`（正数=已付）入账；也接受独立的 `fee` 事件。资金费用 `Ledger.book_funding(venue, settlement_id, ...)` 写 `funding` 事件（正数=付出），按 settlement id 去重，分场所各自记录；真实适配层（12/13）负责拉取并写入。
- 退出成本 = 各腿持仓名义额 × `loss.ondo_exit_bps` / `loss.hedge_exit_bps`（默认 15 / 5 = taker 费 + 滑点，新增参数，规格参数表待补）。缺 mid 时用该腿最后一笔成交价，仍无则不计。
- 自然周：`week_start(ts)` 取周五 20:00 ET + `window.start_offset_sec`（复用 `window.friday_open`）；周五窗口前仍属上一周。每周首次计算时写 `loss_anchor`（含该周开始前的账本状态），之后 `weekly_loss = max(0, anchor - net_value)`；重启沿用同一 anchor；迟到补拉的周前成交会重算该周 anchor，不把上周损益算进本周。
- 风控：`risk.weekly_loss_usd` / `risk.total_loss_usd` 映射到 L2 触发 `weekly_loss` / `total_loss`（锁存，不自动恢复）。累计超限额外写一次 `strategy_disabled`，`RiskGate.disabled` / `Core.disabled` 为真；L2 下只停新挂单，对冲与平仓照常。重启仍需 `ack_risk=True`，且累计仍超限会在下一步重新进入 L2。
- 奖励：`reward` 事件本模块完全不读，单列不抵减（测试覆盖）。`reconcile_adjust` 计入持仓但不产生现金流，对账偏差仍由既有告警处理。
- 未做：累计口径从账本第一条事件算起，不区分回放/实盘；实盘入口（12/13）应使用独立账本或写入起始锚点。L1 日汇总仍归 15。
