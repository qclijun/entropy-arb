# 13: 公司行动与结算事件窗口门禁

**What to build:** 按[决定公司行动与结算事件窗口的开仓规则](../../spy-maker-hedge/issues/12-decide-corporate-action-window.md)实现事件日历、禁开窗口和跨事件处置。规则以决策票 Answer 为准，本票不改规则。

- 事件日历：只读拉 Arcus `corporateActions`；拉不到、过期或解析失败时拒绝开仓（与配置为空同路径）。
- 禁开窗口：普通除息为前一交易日 09:30 ET 至除息日 10:00 ET；改每股价值的事件从首次列出到人工复核新 market id 止。窗口内仅减仓。
- 窗口起点：未平批次复用「持有到期 taker 收尾」路径，不新增执行路径。
- 跨事件：RH `status` 非 `active`、`market-settlement` 成交或 Arcus `corporateActions.version` 变化 → L3、全撤、Arcus 减到 RH 剩余腿；账本记 RH 结算成交（mark、0 费）与 Arcus 拆股重标定（无 PnL）。

**Blocked by:** 01, 03, 05

**Status:** done

- [x] 窗口边界（ET 夏令时切换、周末与休市日的“前一交易日”）有单测
- [x] 日历缺失或过期时拒绝开仓有单测
- [x] RH 结算与 Arcus 拆股入账后账本库存与场所一致
- [x] Ondo、Lighter、模拟器既有测试保持全绿

## 实现备注（2026-11-25）

- **事件日历**：新增 [corporate.py](../../../entropy_arb/maker/corporate.py)。`parse_actions` 按 Arcus `GET /v1/corporateActions/{market}` 的 schema 严格解析（类型、状态、`version`、`exDate`、比例、`splitTime`），偏离 schema 即 `ValueError`。`CorporateWatch` 按 `refresh_sec` 轮询日历与 RH 市场状态；日历拉不到、超过 `max_age_sec`、解析失败，或 RH 状态读不到 / 非 `active`，都在 `opening_block` 返回原因。`Core` 把它与加成窗口合并为「可开仓」输入（与配置为空同一路径：只保留减仓量），原因变化时写 `corporate_block` 事件。SPY 模式下 `Core` 未配 watch 一律不开仓。
- **禁开窗口**：普通除息为前一交易日（跳过周末与 `corporate.market_holidays`）09:30 ET 至除息日 10:00 ET，按 `America/New_York` 计算夏令时；拆股 / 反向拆股 / 股票股息从首次列出起，直到其 id 写入 `corporate.reviewed_action_ids`（人工复核新 RH market id 之后）。已取消的条目不设窗口。
- **窗口起点**：持仓时窗口打开即在 `Observation.force_exit` 置位，`RiskGate` 视同 `batch_hold_expired`，复用持有到期 taker 收尾与 2 min 升 L3；`max_batch_hold_sec` 为空也照样触发。
- **跨事件**：持仓时 RH 状态非 `active`（含 `market-settlement` 成交后适配层返回的状态）、`version` 变化、条目被撤回，或拆股生效，都锁存新 L3 触发器 `corporate_event`（需人工解除），并写 `corporate_event` 事件。锁存后对冲器只记账不发单（`Hedger.step(None)`），Arcus 收尾目标为 −RH 剩余腿 × 拆股比例（RH 已结算即 0）。空仓时同样的事实只阻断开仓，不锁存。
- **记账**：RH 结算成交由 [venue_lighter.py](../../../entropy_arb/maker/venue_lighter.py) 按 mark、0 手续费入账（`coid` 一律记为 `market-settlement`，原下单 coid 可映射时也不例外），并使 `market_status()` 返回 `market-settlement`。Arcus 拆股记为 `reconcile_adjust`（`source=arcus_split`、`action_id`、`version`、`ratio`）：只改数量、无现金流，所以不产生 PnL。差额按「拆股前仓位 × 比例 + 拆股后成交 − 当前账本」计算，不与周期对账重复入账；只处理 `splitTime` 已过、且在开始监视之后生效的拆股。
- **只读接口**：`ArcusVenue.corporate_actions()`、`LighterHedgeVenue.market_status()`；配置段 `corporate`（`refresh_sec` 60、`max_age_sec` 300、NYSE 2026–2027 休市日、`reviewed_action_ids`），构造函数为 `spy_corporate_watch(cfg, fetch_actions, fetch_rh_status)`。回放用 `CorporateWatch.static`（空日历、RH active）。
- **现场核对（2026-11-25）**：`/v1/corporateActions/SPY-USD` 返回空列表；SPY 12 月除息尚未列出，列出后自动生效。
- **尚未接线**：SPY 实盘 runner 不存在，接线时必须传 `corporate=spy_corporate_watch(...)`。`ledger.open_batch`（仅回放导出用）不计拆股调整；实盘批次视图走 `batch_view`，已计入。
- **Code review**（medium）：已修复 7 项（拆股生效判定与重复入账、RH 状态未知放行、空仓状态抖动锁存 L3、空持有上限时不强退、条目撤回漏检、结算 coid）；另修首次启动写空 `corporate_block` 的问题。
- 结果：`pytest -q` 494 passed, 1 skipped；`mypy entropy_arb/maker` 0 errors；`tests/test_maker_*.py` 未改动且全绿；回放 2026-11-25 00:00–02:09 UTC 与改动前一致（565 fills，账本/场所最大偏差 2.66e-15）。
