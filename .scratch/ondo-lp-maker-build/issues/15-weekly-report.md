# 15: 每周周报

**What to build:** 每周二生成周报，分项列出本周损益与奖励。依据规格 7.6。

- 分项：奖励、Ondo 手续费、Lighter 手续费、资金费（分两所）、对冲滑点、基差损益、库存损益。
- 附"实得 / 模拟"比值；实得低于模拟一半时标红（不停策略，只提示重新校准）。
- 附本周风控事件与运行元数据（配置 hash、commit）。

**Blocked by:** 10, 14

**Status:** ready-for-human

- [x] 用回放账本生成一份周报，分项之和与净交易损失 + 奖励对得上
- [x] 低于一半时标红

## 实现备注（2026-11-14）

- **一条命令**：
  `.venv/bin/python -m entropy_arb.maker.report --config maker.example.yaml --week 2026-11-03 --actual 2.8 [--json report.json]`
  新增 `entropy_arb/maker/report.py`（只读：不下单、不改账本）。
- **窗口 = 奖励周**（周二 00:00 UTC → 下周二），这样奖励与损益覆盖同一段时间；风控的周亏损限额仍按工单 10 的周五自然周（`loss.week_start`），周报打印的是本窗口的 `max(0, -P&L)`（同一亏损口径，退出成本/手续费/资金费都在内），不是风控锚点那个数。
- **分项**（都按"利润为正"列示，直接相加等于净交易损益）：
  - `库存损益` = 被动腿（Ondo）的成交现金流 + 期末持仓 × 标记价；
  - `基差损益` = 对冲腿（Lighter）现金流 + 持仓 × 标记价，再加回对冲滑点；
  - `对冲滑点` = 每笔对冲成交相对该 IOC 发送时 Lighter mid 的偏离（买在 mid 上方/卖在 mid 下方为正成本）；
  - `Ondo 手续费`、`Lighter 手续费`、`Ondo 资金费`、`Lighter 资金费`（账本 `fee`/`funding` 事件，正数=已付）；
  - `退出成本` = 两腿按 `loss.ondo_exit_bps` / `loss.hedge_exit_bps` 平掉的保守成本。
  退出成本不在工单列举项里，但它是工单 10 亏损口径的一部分，不加进去分项就与净交易损失对不上，所以单列一行。
- **对账不变量**：分项之和由账本独立重算，再与 `loss.net_value(week_end) - loss.net_value(week_start)`（同一标记价）比对，报告里直接打印 `agrees / DISAGREES by x`；差异非零就是 bug。`reconcile_adjust` 只改持仓、不产生现金流，与工单 10 一致。
- **标记价**：`--ondo-mark` / `--lighter-mark`，缺省用该腿最后一笔成交价（两端口径一致，不会一边用 mid 一边用成交价）。
- **对冲滑点需要 mid**：`Hedger.step` 现在把定价用的 `mid` 写进 IOC `intent` 事件。改动前生成的账本（包括现有回放库）没有这个字段，滑点无法拆分——此时滑点并入基差损益，总数依然对得上，报告会打印 `N hedge fill(s) had no mid`。
- **奖励与比值**：`--actual` / `--actuals`，都没有就尝试工单 14 的 `/v1/rewards/v2/history`（失败只留空行，不中断）。模拟值复用 `rewards.simulate`（同一 `--current-k`，默认 0 = 研究假设）与 `rewards.schedule_budget`。`实得 < 模拟的一半` 打印 `[RED]` 并提示重新校准 k；**不触发停止条件**（规格 7.4）。
- **风控事件**：按 (级别, 触发项) 汇总 `on/off` 次数与最大值/阈值，L2/L3/HALT 逐条列时间；**运行元数据**列窗口内每次 `run` 的实例、配置 hash、commit。
- 测试：`tests/test_maker_report.py` 9 个 —— 手算账本（两腿成交、手续费、两所资金费、对账调整、退出成本、带 mid 的对冲 IOC）分项之和 = `loss.net_value`；奖励不进亏损且"低于一半"标红（5.0/10.0 不标红）；亏损周口径；缺 mid 的滑点并入基差仍对账；窗口边界排除；风控/运行事件按窗口过滤；CLI 文本 + JSON 端到端（`difference≈0`、`[RED]`）；无深度数据时模拟值留空。另有 `test_maker_hedge.py` 断言 IOC intent 带 mid。
- **未做/已知**：回放库没有资金费事件、也没有对冲 mid，所以对回放库跑周报时资金费=0、滑点并入基差；**`funding` 事件目前没有生产者（只有测试在写）**——实盘适配层（12/13）必须在首个真实周报前按工单 10 写入，否则"资金费（分两所）"两行永远是 0，这是规格 3.1/7.6 的发布前缺口。周报不自动推送 Telegram（工单 08 的告警只管 L2+），周二跑一次由 cron/人工触发。

## 评审修正（2026-11-14）

- **不再复制 `loss.py` 的记账**：`loss.NetValue` 现在暴露每条腿的 `LegValue`（cash / qty / mark / exit_cost）与按场所的 `fees_by_venue` / `funding_by_venue`；报告用两次 `net_value` 快照相减，记账只有一份实现，"分项之和 = 净交易损失口径"由结构保证。新增 `loss.last_prices()` 供按边界取标记价。
- **携带库存的浮动不再被吞掉**：原先两端都用窗口末标记价，跨周持仓的 mark-to-market 变化会抵消掉。现在起点用窗口开始前最后一笔成交价、终点用窗口末最后一笔成交价（`--ondo-mark` / `--lighter-mark` 覆盖终点价），所以跨周持仓的浮动计入本周库存损益，退出成本也按两端的差算。新增测试：周前建仓、周内无成交、终点标记价 +10 → 库存损益 +10。
- **一致性检查有后果**：`|分项之和 − 账本参考| > 1e-6` 时命令返回 exit 1（不再只是打印 `DISAGREES`）；`--actuals` 里没有该周直接报错，不再静默 n/a。
- **模拟值覆盖率进报告**：`simulated_coverage` 打印在模拟值旁边并写入 JSON。方向说明：缺采样分钟记 0 份额 ⇒ 模拟值是**下界** ⇒ `ratio = 实得/模拟` 偏大 ⇒ "低于一半"的红标是保守的（只会漏报、不会因数据缺口误报），所以照常标红并附覆盖注释，而不是压制。
- **命名与结构**：`report()` → `render()`（避免与模块同名）；`_day` → `_stamp`；窗口判定统一 `_in_window`；风控汇总用 `_TriggerStat` 记录类型；删除未用的 `_label`；`hedge_venue` 改为必填参数（不再藏默认值）；风控事件按 `market` 过滤（一个账本可含多个市场）。
- 评审确认算得对的地方（保留）：分项符号与 `loss._State` 一致（正数=已付/成本）、`reconcile_adjust` 只改持仓、奖励不进亏损、`basis = 对冲腿 P&L + 滑点` 与 `− 滑点` 精确抵消、IOC intent 的 `mid` 无 kwarg 冲突。
- 测试：10 个（新增跨周浮动、按市场过滤风控事件），全量 251 passed。
