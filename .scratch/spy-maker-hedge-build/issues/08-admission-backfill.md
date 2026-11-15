# 08: 合约准入补证（research）

**What to build:** 补齐[决定合约准入证据与未知项处理](../spy-maker-hedge/issues/10-decide-contract-admission.md)列出的必要 UNKNOWN。只查官方规则、SDK 或合约单位公式，不用字段猜测替代语义。

- 双方经济乘数、PnL 数量口径、最终结算币。
- 公司行动（股息、拆股）怎样进入价格、数量或现金流。
- RH 交易日历、停牌、盘外 oracle 与价格带；Arcus 休市锚点与价格带。
- 资金费 raw 编码、字段单位与计费周期（两所分别）。
- USD 换算来源：USDG ≠ USD 时的取价方向、规模与时点。

**Blocked by:** 无

**Status:** done

- [ ] 每项写明「证明了什么、没证明什么」及官方来源与访问时点
- [ ] 仍为 UNKNOWN 的显式标注，不含推测
- [ ] 结论可直接供 07（回放门）与 10（沙盒门）判断准入
- [ ] 产出写入 `assets/`，票内只放链接与摘要

## 实现备注

## Answer

证据全部在[合约准入补证](../assets/admission-backfill-2026-11-15.md)（2026-11-15，只读官方源与公开 API，未连账户）。

### 已证明

- **经济乘数**：两端均为 1，PnL = 数量 × 价格差，`economic_qty = decoded_qty`。Arcus 无乘数字段；Lighter 的 `multiplier` 是 real/display 换算，现场 = 1.0。数量格点不同，最小可对冲量由两所最小量与最小名义额共同决定。
- **结算币**：Arcus 官方 "settles in USDG"，USDG 1:1 可赎回；RH 抵押是 USDG（`asset_id=3`）。
- **公司行动（关键差异）**：Arcus 拆股在 ex-date 前一晚 **20:05 NY** 按比例改数量与开仓价，市场不中断；Lighter **不调整**，直接 delist + 按 mark 结算，**时点不预告**、无 reduce-only 期、新 market id、持仓不迁移。Arcus 现金股息当前**不付现金**（由做市商在价格与资金费中定价）。
- **时段与 oracle**：Arcus RTH 04:00–20:00 ET、无 halt，off-hours 用离开 RTH 的 5 分钟 EWMA 作 anchor，band 用 in-session IMR 0.02（不是 off-hours 0.03）；RH 盘外走 internal price（stale ≈ 1 min），SPY 自 2026-07-10 起**无相对 oracle 的价格带**，只剩裁量式 risk check。
- **资金费**：Arcus 可整段复算（小时小数费率，off-hours 固定 SOFR+0.5%）；Lighter 可复算，但 `GET /funding-rates` 的 `rate` 单位未文档化且约为小时值的 8 倍，**不得直接当小时成本**。
- **USD 换算**：USDG 有发行方 1:1 与 Pyth 24/7 feed 两条依据；"USDG = USD 零成本"无官方源，跨所换汇与退出成本未量化。

### 仍未解决（影响准入）

| # | UNKNOWN | 影响 |
| --- | --- | --- |
| U1 | Arcus "1 单位 = 1 股 SPY" 无明文（只在字段与 fullAssetName 层面成立） | 数量归一化最后一环 |
| U4 | RH 上 SPY **普通现金股息**是否触发 delist/结算（文档只列 spin-off/merger/special dividend） | 是否必须每个除息日前清仓 |
| U5 | RH 的 PnL/funding 记账币是 USDG 还是 USDC（文档通用页写 USDC，RH 页写 USDG） | 现金预算与换算 |
| U6 | `trading_hours` 字符串格式；`is_frozen`/`force_reduce_only`/`market_flags`/`status` 五值的行为语义 | 可交易性不能只看 `active` |
| U7 | funding 端点 `rate` 单位；`market_stats`、`positionFunding` 单位 | 资金费成本口径 |
| U8 | Arcus SPY oracle 的 feed 身份（`pythId=1398`）与 04:00–09:30 / 16:00–20:00 的实际来源 | 盘前盘后基差归因 |
| U9 | Arcus `OFFLINE` 触发与后果；早收市日 anchor 封存时点 | 状态机边界 |
| U10 | USDG 在 RH chain 的赎回门槛与时效；USDG 二级价是否长期 1.0000 | 退出成本 |
| U11 | Lighter 结算时点不预告 | 事件窗口无法提前主动退出 |

### 对执行的影响

- 乘数为 1，`m_A/m_L` 配置默认 1，但保留配置项（[03](03-strategy-gate-config.md)）。
- 公司行动的差异不是滑点问题，是合约语义问题：事件窗口内不存在稳定的数量映射。已新开决策票[决定公司行动与结算事件窗口的开仓规则](../spy-maker-hedge/issues/12-decide-corporate-action-window.md)。
- 准入状态不变：U4、U5 等未关闭前仍只能观察或模拟；沙盒门（[10](10-sandbox-min-size-gate.md)）与机制验证（[12](12-mechanism-validation-live.md)）不依赖跨事件持仓，可照常推进。
