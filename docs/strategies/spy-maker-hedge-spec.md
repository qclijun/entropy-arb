# SPY：Arcus maker × Lighter RH 对冲 开发规格

汇编日期：2026-11-25。本文把 SPY 决策图（`.scratch/spy-maker-hedge/map.md`）的已定答案汇成一份交给开发的规格，不新增决定（第 8 节是决策票 09 的答案）。各节标出来源工单（`issues/NN`）；有歧义时以工单原文为准，工单答复变化时同步改本文。

与起点文档 [`mycndota-spy-arcus-lighter-rh.md`](mycndota-spy-arcus-lighter-rh.md)（2026-11-07，作者公开披露）的关系：起点文档只记录作者做法；**交易结构、预算、风控、验证与上线以本文为准**。不采用作者的两小时中位数开仓、等待回本等规则（05）。

术语以仓库 `GLOSSARY.md` 为准：交易批次、对冲目标量、结果不明订单、持仓上限、净交易损失。

## 1. 范围

**首版做：**
- 一个组合：Arcus `SPY-USD` 永续（市场 23）挂 maker，实际成交后在 Lighter RH SPY 永续（市场 26）反向 taker 对冲。
- 双边各一张 post-only 单，按真实净仓最多一个未平批次。
- 在 `entropy_arb/maker` 共享核心上扩展（第 3 节），Ondo 行为不变。
- 终点是一次机制验证小额实盘（第 8 节），不是常驻生产系统。

**首版不做：** 扩规模与长期调参；多标的、多平台组合；改动 Ondo 策略；用双腿 taker 套利替代 maker 成交后对冲；改造只读机会扫描地图。

## 2. 场所事实（实现依据）

来源：01、02、03、10，执行图 08（合约准入补证）、09（账户只读核验）、10（沙盒与最小单门，2026-11-27 实盘关闭 U1/U5/U7）。证据：[`.scratch/spy-maker-hedge-build/assets/admission-backfill-2026-11-15.md`](../../.scratch/spy-maker-hedge-build/assets/admission-backfill-2026-11-15.md)、[`.scratch/spy-maker-hedge-build/assets/live-gate-2026-11-27.md`](../../.scratch/spy-maker-hedge-build/assets/live-gate-2026-11-27.md)。

**Arcus（mainnet `api.arcus.xyz`）**
- ALO/post-only 跨价返回 `POST_ONLY_WOULD_CROSS`；下单/撤单 `202` 只表示受理，终态要查（02）。
- 成交有 `orderId`/`tradeId` 与累计量；推送按账户 `sequenceNumber`；dead-man `scheduleCancel`（已实盘验证超时撤单）。
- 写操作用 Ed25519 API key 签名（`X-API-Key`/`X-Timestamp`/`X-Signature`），读接口按 `address` + `accountIndex` 公开可读。
- 结算与抵押为 USDG；经济乘数为 1（**U1 已在工单 10 实盘关闭**：`0.008 SPY` 持仓下 `notional = size * mark`、`uPnL = size * (mark - averageEntryPrice)`）。拆股在除息日前一晚 20:05 NY 改数量与开仓价；现金股息当前不付现金（执行图 08）。
- SPY 专属费表：L0 maker 0 / taker 2.25 bps（225 ppm）；账户 5% 折扣（`feeDiscountPpm=50000`）**已实盘验证作用于 SPY 专属费表**，实收 taker `213 ppm`（`2.1300 bps`，执行图 10；配置仍保守按 `2.25 bps` 预算）。
- 最小单 0.001 股或 $5；tick 0.01；默认 CROSS、50 倍（执行图 09）。

**Lighter RH（`api.rh.lighter.xyz`，chain ID `466324` 已首笔实盘签名成交验证）**
- 复用 `venue_lighter.py`；独立 base URL、chain ID `466324` 与密钥（`LIGHTER_*`，Core 用 `LIGHTER_MAIN_*`）。
- IOC 可设价格边界、取消未成交余量，不保证全成；结果不明要查（02）。
- SPY maker/taker 均 0（Standard 档）；最小单 0.01 股或 $10；默认初始保证金率 50%、最低 2%（执行图 09）。
- **U5、U7 已在工单 10 实盘关闭**：已实现 PnL 与 funding 全部以 **USDG**（`asset_id=3`, 6 decimals）结算进 `collateral`；funding **每小时 UTC `:00` 整点结算**，`positionFunding.rate` 为 1h 小数费率，`/api/v1/fundings` `1h` `rate` 为百分数字符串，`/api/v1/funding-rates` 为下一期实时 8 倍小时小数费率。
- 限频 Standard 60 笔/分钟 sendTx。
- 公司行动不调整：delist 后按 mark 结算，结算时点不预告，换新 market id（执行图 08）。

**仍为 UNKNOWN 的准入项**（处置见第 7、8 节）：U1（**2026-11-27 实盘已关闭**）、U5（**已关闭**）、U7（**已关闭**）；剩余未闭项为 U2/U3 Arcus 股息算法与拆股瞬间行为、U4 RH 普通股息是否触发结算、U6 RH 可交易状态字段语义、U8 Arcus 盘外 oracle 来源、U9 Arcus `OFFLINE` 语义、U10 USDG 赎回、U11 RH 结算不预告。

## 3. 执行核心（08）

沿用 Ondo 执行核心的模块边界，不复制核心、不新建包。

| 文件 | 作用 |
| --- | --- |
| `entropy_arb/maker/venue_arcus.py` | Arcus 适配层，实现现有 `Venue` 协议；首版不提供改单，跟价 = 撤单 → 等终态 → 按剩余量重挂 |
| `entropy_arb/maker/batch_view.py` | 纯函数 `derive_batch_view(fills, orders, *, since_seq) -> BatchView`，从成交推导批次，不持久化批次事件 |
| `entropy_arb/maker/strategy_spy.py` | SPY 策略 `decide(snapshot)`：拆平仓量与开仓量、磨损检查与预算预留 |
| `entropy_arb/maker/risk.py` | 新增 `REDUCE_ONLY` 级别 |
| `entropy_arb/maker/hedge.py` | RH IOC 判 LOST 后先对账定案，再按差额发单 |
| `core.py` / `ledger.py` / `config.py` | 经济乘数、分场所对账容差、亏损期间类型（SPY：台北日 + 活动累计）、窗口类型（SPY：加成窗口）、`capital` 缩放 |

- 去重键 `fill_id = orderId:tradeId`，账本 UNIQUE(场所, fill_id)。
- 批次视图按场所成交时间、再按 `fill_id` 排序；正常从当前未平批次起点的序号锚点增量重放，补拉到早于锚点的成交时整体重放并写「锚点回退」事件；每 N 轮从零重算比对，不一致按对账不一致处理。
- 场所契约测试：Ondo、Lighter、模拟器、Arcus 四个适配层跑同一套（下单结果分类、`query_order` 映射、撤单 202 非终态、`fetch_fills` 窗口分页与重叠、仓位读取、`sequenceNumber` 去重），真实网络用录制夹具。

## 4. 报价与开平仓（05）

- 两侧分别以 Arcus 买一、卖一为目标挂 ALO；不改善一个 tick 吃单，不转 taker 开仓。每侧独立通过新增风险检查。
- 只用有效且未锁交叉的盘口；同价同量不重挂；ALO 被拒后重新评估，不借拒单转主动开仓。
- 不用两小时中位数作开仓门槛，也不为它预热；预热只指准入、盘口、换算、账户和参数全部就绪。
- **时段**：新开仓仅限已核实并配置的加成窗口（活动时区与交易日历，不写死台北偏移）；窗口外、窗口失效时停新增风险，对冲和减仓继续。
- **补单**：成交侧等该批次退出完成才开下一轮；部分成交不重置、不补量。另一侧合规时继续报价。
- **净仓匹配**：反向成交先结清当前批次，超出部分才是新批次；一笔 fill 和对应对冲只记一次。混合订单只保留可证实的减仓部分。
- **正常退出**：反向 Arcus maker 成交、RH taker 跟随；不等回本。仅减仓报价可在窗口外、磨损门槛不过或日预算耗尽时继续。
- **每侧预估磨损**（四笔保守口径：Arcus maker 入场、RH taker 对冲、Arcus taker 立即退出、RH taker 退出）：

```text
estimated_pnl = d*q*(A_exit - A_maker) - d*q*(RH_exit - RH_hedge) - fees_four_fills - extra_cost
estimated_wear_usd = max(0, -estimated_pnl)
new_opening_part_allowed = estimated_wear_usd <= max_opening_wear_usd
```

  不用自身挂单作可退出深度；积分与返佣不抵扣；超限只拦新增部分，不拦对冲与退出；未配置或关键成本 UNKNOWN 时不挂开仓部分。
- **持有时限**：从批次首笔 Arcus 成交计时，任何事件不重置；到 `max_batch_hold_sec` 撤开仓余量并触发 taker 收尾（第 6 节）。
- **跟价**：达到 `min_reprice_bps` 且距上次重报 ≥ `t_min_rest_sec` 才改；不阻止任何风控撤单；两侧在途价不自交叉。

## 5. 分笔对冲与恢复（06）

**数量**全部由只追加账本推导：`hedge_target = −Arcus 净仓`，`unhedged = hedge_target − hedged − in_flight`（在途按最坏情况）。对冲按差额驱动，不做逐笔配对。

- 库存只认 REST 确认的成交；WS 成交只用于尽早触发对冲，记「待核对」，不一致以 REST 为准重算。
- 订单状态按 `sequenceNumber` 丢弃旧更新；`filledSize` 与 fill 之和交叉核对，不一致先补拉、仍不一致按对账不一致处理。
- **原单余量**：部分成交后余量留驻、属同一批次；重挂量 = 批次目标量 − 链上已成交，绝不上调。到期、窗口结束、门禁失败或被反向成交翻转时撤销。
- **批次退出完成**（才释放该侧开仓额度）：Arcus 数量平至 0；原单链终态；两所无相关在途或不明订单；RH 残余小于一个 RH 最小单。
- **Arcus 异常**：下单超时或 202 先查单、history、fills，确认前按可能全成计风险；撤单 202 期间的成交照常对冲；超过确认窗仍不明停新开仓并告警。
- **RH IOC**：部分成交不追价，下一次盘口更新按新差额重发；结果不明先查 `accountOrders` 与 `trades`，查不到等 `hedge_unknown_settle_sec` 后以真实仓位定案并写对账调整。reduce-only 按真实仓位决定。
- **残余**：对冲量按 RH 步长向下取整；不足 RH 最小单时累积不发，账本如实记未对冲。
- **断线**：Arcus WS 断开时不新挂不改单，REST 补齐；RH WS 断开但 REST 盘口新鲜可继续对冲；RH 不可达或盘口不新鲜则全撤 Arcus 挂单（含减仓单）并告警。
- **重启七步**：全撤并等终态 → 按游标补拉两所 fills（重叠窗、去重、分页走完）→ 分场所严格对账 → 从账本恢复批次与首笔时间 → 解决不明订单 → 按差额对冲 → 恢复报价。
- **对账不一致**（单场所偏差超容差、tradeId 冲突、补拉后仍不一致、首笔时间无法恢复）：停新开仓并全撤开仓单；仓位读数可靠时按场所真实仓位重推目标继续对冲，否则全停人工介入；恢复报价需人工确认。

## 6. 风控与预算（04、07）

**预算**（04）：`V(t)` = 已实现 + 未平仓可退出估值 + 净资金费 − 净交易费用 − 未含的保守退出成本，全部按 USD；只归属本策略。`daily_loss = max(0, V(台北日初) − V)`，`campaign_loss = max(0, V(活动起点) − V)`。任一层耗尽即停新开仓、撤开仓余量，对冲与减仓继续；独立奖励、积分不回补额度；关键成本或估值 UNKNOWN 时禁止新开仓。

**级别**（07）：除 HALT 外各级都不拦对冲和减仓。

| 级别 | 动作 | 恢复 |
| --- | --- | --- |
| 仅减仓 | 撤开仓部分，只留可核实的减仓 maker 量 | 条件消失（及冷却）后自动 |
| L1 暂停市场 | 撤该市场全部 Arcus 挂单 | 冷却 `T_cool` 或重连并 REST 对账后自动 |
| L2 停止挂单 | 全撤，对冲退出照常 | 人工确认后走重启七步 |
| L3 强制平仓 | L2 + Arcus taker 减仓、RH 跟随；RH 不可用时 Arcus 只减到与 RH 腿相等 | 人工 |
| HALT | 全撤一次后不再发任何单 | 人工 |

**动作优先级**（限频紧张时）：撤单 > RH 对冲 > taker 减仓 > 补查成交与状态 > 减仓挂单 > 开仓挂单与改价；人工 HALT 或全撤永远第一。

**门禁**（数值见第 9 节）：规模与持仓上限；两所最小单同时满足；日预算 → 仅减仓（台北 00:00 自动恢复）；活动预算 → L2 并停用；预算预留（当前损失 + 两侧开仓部分预估磨损之和 ≤ 限额，不按净额互抵）；未对冲超阈值持续 `T_hedge_timeout` → L2，再持续 `T_force` → L3；Arcus 结果不明 30 s → 仅减仓、5 min → L2；对账不一致 → L2（读数不可靠 HALT）；连续接口错误 → L2；保证金占用 > `margin_l2` → L2 + 告警；强平 → HALT；盘口失效 → L1；推送断开 → L1；1 分钟波动或基差偏离超阈值 → 仅减仓，冷却 5 min；持有到期 → taker 收尾，2 min 未平完 → L3。

**持有到期收尾**：撤开仓余量，Arcus taker IOC 平仓，限价 mid ± `unwind_slip_bps`，RH 按差额跟随，未平完下一次盘口更新重发。

**时段不重叠**：RH 不可交易而 Arcus 开着 → L1，已对冲两腿不动，未对冲量 Arcus 只减到与 RH 腿相等；Arcus 不可交易而 RH 开着 → L1，已有 Arcus 成交继续对冲；两所恢复且冷却、对账完成后才报价。

**告警**：L2、L3、HALT、对账不一致、预算耗尽推 Telegram（与 Ondo 共用）；仅减仓与 L1 只写日志并每日汇总。

**资金与杠杆**：两所各备 `capital.side_usd`，保证金不互抵。持仓到 `pos_cap_usd`（= 2 × 每侧资金）时保证金占用须 ≤ 40%，因此 RH SPY 杠杆须 ≥ 5 倍（默认 50% 初始保证金率只有 2 倍，必须调整）；Arcus 默认 50 倍无需调整。

## 7. 合约准入与公司行动窗口（10、12）

**准入**（10）：三种模式——观察、带假设模拟、证据齐备的合约准入。任何必要项 UNKNOWN、冲突或不再适用时撤销新开仓资格；不默认乘数为 1、空时段为全天、同名现货为永续。启动、重连、环境或市场身份变化、影响单位的元数据变化、公司行动或证据矛盾时重新核对。准入失效时停新开仓、撤开仓余量，已发生敞口的对冲和退出继续。

**公司行动窗口**（12）：
- 事件日历来自 Arcus 公开 `corporateActions`；拉不到、过期或解析失败按「配置为空」拒绝开仓。
- 禁开窗口：普通除息为除息日前一交易日 09:30 ET 至除息日 10:00 ET；拆股、特别股息、分拆、并购等为 Arcus 首次列出起，至 Lighter 新市场上市且人工复核新 market id 止。
- 窗口起点视同批次持有到期，走持有到期收尾。
- 意外跨事件（RH `status` 非 `active`、出现 `market-settlement` 成交、持仓期间 Arcus `corporateActions.version` 变化）→ L3、全撤，Arcus 只减到 RH 剩余腿；RH 结算按 mark、0 手续费记平仓成交，Arcus 拆股记数量与价格重标定、不产生 PnL；L3 人工解除。
- 磨损试算不扣股息缺口；意外跨事件时周报单列实际缺口。

## 8. 验证与上线（09）

可开发的判据：本文每条规则都能落到执行图的某张票；第 9 节每个参数都有值或明确的「回放门内定」；仍未定的事项只在第 10 节，且各有阻断规则（未核实即不开仓）。模拟通过不能替代真实准入证据。

### 8.1 上线前三道门（全部通过才上实盘）

1. **模拟回放门**（执行图 07）：在已采的 `logs/spy-depth.csv`（至少一个完整 RTH、一个工作日盘外、一个周末时段）上，用模拟 Arcus 与模拟 RH 跑，**Arcus maker 成交由场景脚本注入**：全量、分笔、重复、乱序、补拉越界（锚点回退）、反向翻转、窗口结束与到期时的竞态成交、撤单 202 期间成交。故障注入：盘口 stale、私有 WS 断开、post-only 被拒、下单超时（UNKNOWN）、RH IOC LOST、对账偏差、断网重启、准入失效、公司行动窗口（窗口起点收尾、RH 无预告结算、Arcus 拆股重标定）、任一采样参数为空。逐条核对第 4–7 节的规则与第 6 节级别动作；账本库存全程与模拟场所一致。一条命令输出通过/失败摘要。RH 限频 backoff 与排队取值在本门内定。
2. **场所契约测试**（执行图 04）：四个适配层同一套契约全绿。
3. **沙盒与最小单门**（执行图 10）：Arcus testnet 跑通启动流程（全撤 → 补拉 → 严格对账）、post-only 被拒、dead-man、批次退出与按余量重挂；RH 实盘最小单 IOC 开仓、持有跨过一次整点 funding、再平仓。同时用实测关闭三项准入 UNKNOWN：
   - **U1**：读回 Arcus 持仓数量与 PnL 随价格的变化，确认 1 单位 = 1 股；
   - **U5**：读回 RH 账户流水，确认已实现 PnL 与 funding 的记账资产；
   - **U7**：对照 RH 实收 funding 与端点 `rate`，确认单位与周期。
   并验证 RH chain ID、Arcus 5% 折扣是否作用于 SPY 费表（看实收 taker 费）、记录两所活动资格。

**回放门的局限**（明确不证明）：成交率、排队位置、反向成交时延、逆向选择与真实滑点；采样深度是分桶近似，不是逐档。经济表现只在机制验证周报里观察，不作上线门槛。

### 8.2 准入 UNKNOWN 的处置

| 项 | 处置 |
| --- | --- |
| U1、U5、U7 | 已在沙盒与最小单门实盘关闭（2026-11-27，见执行图 10 与 `assets/live-gate-2026-11-27.md`） |
| U2、U3、U4、U11 | 由公司行动禁开窗口与跨事件处置兜住（第 7 节） |
| U6、U9 | 按「场所不可交易」处理：RH `status` 非 `active`、`is_frozen`、`force_reduce_only`，或 Arcus `OFFLINE`，即 L1 并只减仓 |
| U8、U10 | 不影响机制验证，只在周报中注明 |

### 8.3 机制验证小额实盘（执行图 12）

- 规模由 `capital.side_usd` 给出，其余金额按第 9 节同比缩放；两所各备 `side_usd`，RH 杠杆按第 6 节调整。
- 至少一个完整批次：开仓 → RH 对冲 → 正常退出或 taker 收尾 → 周报。终点即达成，不含扩规模。

### 8.4 停止条件（任一触发即暂停，复盘后人工恢复）

- 发生 HALT。
- 账本与场所对账偏差无法解释。
- 净交易损失中无法归因的部分超过 `unattributed_loss_usd`（$3，按 base $1,000 写，随 capital 缩放）。
- 违反规格：同时出现两个未平批次、跨公司行动窗口仍持仓、加成窗口外新开仓、任一必填参数为空时开仓、超过持仓上限。
- 亏多少钱只由日预算与活动预算兜住；不设收益类停止条件。

### 8.5 审计数据与周报

- **账本**（SQLite 只追加）：订单意图、回执、成交（含 `fill_id`）、撤单、对冲 IOC、对账调整、锚点回退、风控级别变化（含触发值）、资金费、公司行动重标定与结算。
- **快照**：`spy-depth-sampler` 每分钟两所分桶深度。
- **运行元数据**：每次运行的配置 hash 与代码 commit。
- **周报**：净交易损失（日 / 活动）、两所手续费、两所资金费、对冲滑点、基差损益、库存损益、已到账返佣、未兑现积分分别呈现；双场所总成交额与单位成交额磨损（零成交为 N/A，换算不明为 UNKNOWN）。

## 9. 参数总表

美元金额按 `capital.base_usd` = $1,000 写，加载时乘 `capital.side_usd / base_usd`（`entropy_arb/maker/config.py` 的 `SPY_CAPITAL_SCALED`：仓位、告警、日/活动预算、`max_opening_wear_usd`、`unattributed_loss_usd`）。比例、bps、秒数不缩放。采样定值在仓库根 `spy-maker.params.yaml`，并入 SPY 配置后每项来源与采样时段记在 `provenance` 段。任何必填项为空即拒绝开仓：配置加载拒绝空值或非正值，`strategy_spy.decide` 对 `SAMPLED_PARAMS` 任一缺失时只保留可核验的减仓量。

| 参数 | 值（base $1,000） | 缩放 | 来源 |
| --- | --- | --- | --- |
| `size_usd` / `pos_cap_usd` | $2,000 / $2,000 | 是 | 07 |
| `daily_loss_limit_usd` / `campaign_loss_limit_usd` | $20 / $150 | 是 | 04、07 |
| `unhedged_alarm_usd` / `T_hedge_timeout` / `T_force` | $500 / 10 s / 2 min | 金额是 | 07 |
| `max_opening_wear_usd` | $2.00 | 是 | 11 |
| `unattributed_loss_usd` | $3 | 是 | 09 |
| `max_batch_hold_sec` | 900 s | 否 | 11 |
| `min_reprice_bps` / `t_min_rest_sec` | 2 bps / 60 s | 否 | 11 |
| `vol_1m_bps` / 冷却 | 24 bps / 5 min | 否 | 11、07 |
| `basis_dev_bps` / 冷却 | 10 bps / 5 min | 否 | 11、07 |
| `unwind_slip_bps` | 15 bps | 否 | 07 |
| `margin_l2` | 60% | 否 | 07 |
| `T_stale_book` / `T_cool` | 5 s / 60 s | 否 | 07 |
| `N_err` | 3 | 否 | 07 |
| Arcus 结果不明：仅减仓 / L2（被动单确认窗 `unknown_window_sec` = 5 min，到期判 LOST） | 30 s / 5 min | 否 | 07 |
| `hedge_unknown_settle_sec` | 5 s | 否 | 07 |
| 对账容差 | Arcus 0.001 股 / RH < 0.01 股 | 否 | 07 |
| 推送断开 | Arcus 私有 WS > 10 s / RH > 5 s | 否 | 07 |
| dead-man 心跳 / 超时 | 5 s / 15 s | 否 | 07 |
| RH SPY 杠杆 | ≥ 5 倍 | 否 | 07、执行图 09 |
| RH 限频 | 60 笔/分钟 sendTx | 否 | 07 |
| RH backoff 与排队 | 回放门内定 | — | 07 |
| 公司行动禁开窗口 | 普通除息 T−1 09:30 ET 至 T 10:00 ET | 否 | 12 |
| 加成窗口时段与计分口径 | 未核实，未核实不开仓（配置 `boost_window.verified: false`；置 true 须同时填 `source`、`verified_at` 与时段） | — | 05、执行图 06 |

## 10. 未定与重开条件

- **加成窗口的真实时段与计分口径**：未核实前不开新仓。执行图 06 已接好 `boost_window` 配置（时区、时段、工作日、假日，未核实即关闭）；Arcus 公开文档查无加成活动页（2026-11-25），核实来源待人工补。
- **RH 限频 backoff 与排队数值**：回放门内定（执行图 07）。
- **U8、U10**：Arcus 盘外 oracle 来源、USDG 赎回；扩规模前重开。
- **扩规模、调参、周报自动化**：机制验证结果出来后再判断，本图终点不含。
- **Arcus 改单接口**：首版不用；改单可显著减少撤挂往返时再评估。
