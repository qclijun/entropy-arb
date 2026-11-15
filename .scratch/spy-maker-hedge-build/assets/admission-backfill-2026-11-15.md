# SPY 双场所合约准入：经济乘数/公司行动/时段与 oracle/资金费/USD 换算（只读官方源）

**访问日期：2026-11-15（Asia/Taipei）**。实时采样时刻统一为 **2026-11-15 13:51 UTC**（= 21:51 Taipei，周日）。
采样对象：Arcus `marketId=23`（SPY-USD，`api.arcus.xyz`）；Lighter RH `market_id=26`（SPY perp，`api.rh.lighter.xyz`）。
本次未连接账户、未取凭据、未下单；只读公开 API 与官方文档。**旧研究（2026-11-07）已确认的事实不重复举证，只引用并标注"沿用"。**

标注约定：**【直证】**=官方原文/字段直接陈述；**【解】**=本文基于官方公式或字段做的算术解释（非原文结论）；**【未证】**=没有找到官方证据。

---

## 0. 一句话结论

两端**经济乘数均为 1**（PnL = 数量 × 价格差，无额外合约系数），数量单位都≈1 股 SPY（现场 volume/notional 比值 748.4 与 749.0 可交叉验证）；**但公司行动机制根本不同**：Arcus 在拆股时按比例改仓位与开仓价（20:05 NY 生效，市场不中断），Lighter 则**强制 delist + 按 mark 结算**且结算时点**不预告**；Arcus 现金股息**当前不付现金**（官方明说由做市商在价格/资金费里定价）。因此跨公司行动/除息日持有双边的"数量映射"不能靠"都叫 SPY"保证，这仍是硬性 UNKNOWN。

---

## 1. 经济乘数、PnL 数量基准、最终结算币

### 1.1 证明了的

| 事项 | 证据 | 等级 |
|---|---|---|
| Arcus PnL 公式：`unrealizedPnl = base size × (mark − avgEntryPrice)`，`positionValueNotional = base size × mark price`，均以 quote currency 计 | [get-positions](https://docs.arcus.xyz/api-reference/public/get-positions.md) 字段说明 | 【直证】 |
| Arcus **无**合约乘数字段；`size` 是"Signed position quantity"，`minOrderSize`/`maxOrderSize`/`openInterest` 均"in base-asset units" | 同上 + [get-markets](https://docs.arcus.xyz/api-reference/public/get-markets.md) | 【直证】 |
| Arcus 结算/抵押币 **USDG**；`equity = collateral + unrealized PnL`；funding 直接"credited to or debited from your collateral balance"且**不计入** uPnL | [margin](https://docs.arcus.xyz/concepts/perpetuals/margin.md)、[funding](https://docs.arcus.xyz/concepts/perpetuals/funding.md) | 【直证】 |
| Arcus 官方对结算币的逐字表述：**"Arcus settles in USDG … redeemable 1:1 for USD and backed by cash and US Treasuries. Whatever you deposit is converted to USDG"** | [onboarding](https://docs.arcus.xyz/concepts/onboarding.md) | 【直证】 |
| Lighter 合约面值：SPY 行"**Tracks the value of one share of the State Street SPDR S&P 500 ETF Trust**"，oracle 列"pyth pro"，指向 `Equity.US.SPY/USD` | [market-specifications](https://docs.lighter.xyz/trading/real-world-assets-rwas/market-specifications.md) | 【直证】 |
| Lighter PnL：`Unrealized PnL = Σ(mark − avgEntry) × position`；`ΔCollateral = (exit − avgEntry) × Δposition` → **乘数=1**，position 即基础单位 | [pnl-and-total-account-value](https://docs.lighter.xyz/trading/pnl-and-total-account-value.md) | 【直证】 |
| Lighter `multiplier` **不是**合约乘数，而是 real/display 换算系数：`display_size = real_size × multiplier`，`display_price = real_price ÷ multiplier`，取值范围 (0.1, 10) | [market-data](https://docs.lighter.xyz/developers/integration-guides/market-data.md)；[lighter-ts utils/README](https://github.com/elliottech/lighter-ts/blob/main/src/utils/README.md) | 【直证】 |
| perp26 现场：`multiplier="1.000000000000000000"`、`quote_multiplier=1`、`size_decimals=4`、`price_decimals=2`、`supported_quote_decimals=6` | [orderBookDetails?market_id=26](https://api.rh.lighter.xyz/api/v1/orderBookDetails?market_id=26) | 【直证】 |
| perp26 的 `quote_asset_id=0` 不能当资产引用：主站文档示例里 ETH perp 也是 `base_asset_id=0, quote_asset_id=0` → 该字段对 perp 是占位 | [orderBookDetails 文档](https://docs.lighter.xyz/api/orders/orderbookdetails.md) | 【解】（字段值 + 文档示例对比） |
| 数量单位≈1 股（算术校验）：Arcus `volume24hNotional/volume24h = 24,820,564.64 / 33,166.23 = 748.4`；RH `daily_quote_token_volume/daily_base_token_volume = 80,571,591.134005 / 107,580.9592 = 749.0`；同一时刻 Arcus mark 749.51 / RH mark 750.20 | 两个 API 的 13:51Z 快照 | 【解】 |

### 1.2 没证明的

- **Arcus 没有"1 单位 = 1 股"的明文**。只有 `baseAsset="SPY"`、`fullAssetName="SPDR S&P 500 ETF Trust"`、`category=INDICES`。数量单位是"SPY 基础数量"是直证，"等于一股 SPY"是补齐常识的【解】。
- **平仓瞬间 PnL 以 USDG 记账**没有逐字句；只有 `equity = collateral + uPnL` 与"collateral 是 USDG"。属强【解】，不是原文。
- Lighter 侧 `multiplier=1.0` 只证明"线上值=展示值"，不证明公司行动后仍为 1（未来事件见 §2）。

### 1.3 未取到的源码级证据

Arcus OpenAPI 版本为 `openapi-2026.11.12`（文档头部），本次未逐行读 `assetResolution` 与 `size` 的 scale 关系；现场 `assetResolution="10000000000"` **不应**当数量步长（沿用 2026-11-07 结论）。

---

## 2. 公司行动（股息、拆股）：进入价格、数量还是现金

### 2.1 Arcus —【直证】机制完整，当前是"改数量 + 改开仓价 + 股息不付现金"

官方 FAQ（比概念页更具体，是本轮最重要的补证）：

> "Corporate actions are handled automatically at the protocol level. **Splits adjust position size and entry price proportionally**; M&A and spin-offs trigger settlement or position adjustment depending on the deal. In future, cash dividends will be credited to longs and debited from shorts on the ex-date (**currently, it is incumbent on market makers to price the perps price and funding to reflect dividend payments**)."
> —— [help.arcus.xyz: Do corporate actions affect Equity Perps?](https://help.arcus.xyz/faq/arcus-perps-faq/off-hours-24-7-trading/do-corporate-actions-affect-equity-perps)，2026-11-15

配套的接口级定义：

- `ratioNumerator/ratioDenominator`："**When the split applies, prices divide by the ratio and position sizes multiply by it.**"（4-for-1 = `4/1`，1-for-10 = `1/10`，1-for-1 股票股息 = `1/1`）【直证】[get-corporate-actions](https://docs.arcus.xyz/api-reference/public/get-corporate-actions.md)
- `effectiveTime` = "**20:05 New York time on the evening before `exDate`**"，例：ex-date 2026-11-20 → 2026-11-19 20:05 EST【直证】同上
- 现金股息字段 `grossAmount`（税前，USD/share）、`netAmount`（税后，若有）——是**每股价**，不是自动贷记【直证】同上
- 概念页："Cash dividends are reflected in the market's oracle price … Arcus doesn't pay them out through funding"【直证】[real-world-assets](https://docs.arcus.xyz/concepts/perpetuals/real-world-assets.md)
- 另有 `GET /v1/corporateActions` 与 `upcomingCorporateActions`；现场 market 23 返回 **`upcomingCorporateActions: []`**（13:51Z）。
- 状态机：`ANNOUNCED → CONFIRMED → APPLIED`，或 `CANCELLED`；`version` 每次变更 +1。

**对数量映射的直接后果【解】**：Arcus 仓位数量会在 **20:05 NY**（正常 20:00 ET 封 anchor 后 5 分钟、市场仍在 24/7 交易）被乘上拆股比例，开仓价同步被除。任何缓存的 `economic_qty_Arcus` 在该时刻之后立即失效；对冲比率必须按 `corporateActions.version` 触发重算，而不是按日切。

**股息的经济含义【解】**：当前口径下，除息日 Arcus 多头**没有现金补偿**，损失的是 oracle 跟随的除息缺口；官方把定价责任推给做市商（价格 + funding）。因此跨除息日持有的"多 Arcus / 空 Lighter"组合会**净流出约一股股息**，除非价差/资金费已隐含。这不是推断协议缺陷，而是官方明示的当前状态。

### 2.2 Lighter —【直证】不调整，直接结算 + 重新上市

> "Open equity and ETF perp positions **are not adjusted** for stock splits or other corporate actions. Affected markets are **delisted and settled** before the change takes effect."
> "The market is settled directly, **without a reduce-only period**. The exact settlement time **is not announced in advance**. All open positions are closed at the market's **mark price** at the time of delisting. All open orders are cancelled. Funding accrues up to settlement … No trading fees are charged on the settlement. Settled positions appear in trade history as `market-settlement` trades."
> —— [corporate-actions](https://docs.lighter.xyz/trading/real-world-assets-rwas/corporate-actions.md)，2026-11-15

- 适用范围："Until further notice, the same applies to **other corporate actions that change the value of one share, such as spin-offs, mergers or special dividends**."（注意：**普通现金股息未被列入**）
- 重上市："may be relisted on a new market ID, usually under the same ticker. Positions and orders **do not carry over**"。
- 结算用 mark，而"mark can differ from the stock's official closing price"。
- 状态枚举 `status ∈ {inactive, active, in-settlement, waiting-for-settlement, settled}`（仅枚举名，无逐值语义文档）[orderBookDetails 文档](https://docs.lighter.xyz/api/orders/orderbookdetails.md)。

**对数量映射的直接后果【解】**：Lighter 腿在某未预告时刻被强制平仓，而 Arcus 腿在同一事件里被"改数量继续活着"。双边数量中性的定义在事件窗口内**不成立**：一侧归零、另一侧被重标。这不是滑点问题，是合约语义问题。

### 2.3 没证明的（本节）

- Arcus 股息是否真的完全不改 oracle 数值（"reflected in oracle" 与 FAQ "由做市商定价" 的精确分工）——见 §矛盾 3。
- Arcus 拆股生效瞬间是否暂停撮合、挂单是否被撤/改价、off-hours band 是否在 20:05 重算——**无任何官方文本**。
- **RH 上 SPY 普通季度现金股息是否触发 delist/结算**——文档只列 spin-off/merger/special dividend，普通股息留白。这是本节最关键的缺口。
- Lighter 结算时是否会提前给出可查询的 settlement 预告（`start_timestamp`/`end_timestamp` 目前为 0，"0 不等于没有"）。

---

## 3. 交易日历 / 停牌 / 盘外 oracle / 价格带 / 状态字段

### 3.1 Arcus（机制完整，可逐项核对）

| 项 | 内容 | 等级 / 来源 |
|---|---|---|
| RTH | 04:00–20:00 ET，美交易日；**含盘前盘后**；交易所假日全天 off-hours；早收市提前结束。`regularTradingHours={startSecondsOfDay:14400, endSecondsOfDay:72000, timezone:"America/New_York", isOvernight:false}` | 【直证】[real-world-assets](https://docs.arcus.xyz/concepts/perpetuals/real-world-assets.md) + 现场字段 |
| 交易时间 | perp 24/7；off-hours 不停止交易，**"There is no halt state"** | 【直证】同上 |
| off-hours anchor | `currentSettlementPrice` = **离开 RTH 时对 mark 取 5 分钟 EWMA** 并封存 | 【直证】同上 |
| band 公式 | `upper/lowerTradingBound = anchor × (1 ± initialMarginFraction × bandMultiplier)`，`bandMultiplier ∈ {0.5,1,2,4}`，两侧独立、单向不回缩；每交易日 20:00 ET 重封；**周五锚贯穿整个周末**（无周末重封） | 【直证】同上 |
| band 实际口径 | 现场：anchor 750.09，upper 757.59 / lower 742.59，next 765.09 / 735.09 ⇒ 恰为 `750.09×(1±0.02×0.5)` 与 `×(1±0.02×1)` | 【解】（算术反解）→ **band 用 in-session IMR 0.02，不用 `offHoursInitialMarginFraction` 0.03**；后者只抬保证金，不抬 band |
| 扩张节流 | 进入"expansion zone"（EWMA ≥ 从 anchor 到边的 90%，含越界）后持续 1 个时钟才升一档：STANDARD 1h / FAST 10min；现场 `markTier="FAST"` | 【直证】+ 现场 |
| 越界执行 | 跨价单"fills as far as the boundary allows，仅越界部分被拒 `FILL_WILL_EXCEED_TRADING_BOUND`"；挂单在带内可挂，挂到带外被拒；TP/SL 触发价与限价越界则"accepted and waits untriggered" | 【直证】 |
| RTH 内 mark | `mark = mean(median(last,bid,ask), oracle + EWMA_2.5m(impact mid − oracle))`，再 clamp 到 oracle 的 **±min(10/leverage, 1)%** | 【直证】[prices](https://docs.arcus.xyz/concepts/perpetuals/prices.md) |
| oracle 源 | Pyth 主 + **Stork 备用**（Pyth 超过 staleness 阈值未更新时自动切、Pyth 恢复即切回）；off-hours 不启用备用，oracle 由自家 mark 派生 | 【直证】同上 |
| 状态字段 | `status ∈ {ONLINE, OFFLINE}`，"**OFFLINE markets are returned for visibility but should not be quoted or traded**"；`isOutsideRth` 由交易所日历给出（含周末与 US 假日），"部署后短暂可为 null" | 【直证】[get-markets](https://docs.arcus.xyz/api-reference/public/get-markets.md) |
| 现场状态 | `status=ONLINE, isOutsideRth=true, currentSettlementPrice=750.09, markPrice=749.51, oraclePrice=749.42, openInterestCapNotional=128000000, liquidationFeePpm=2000, initialMarginFraction=0.02, maintenanceMarginFraction=0.013334, offHoursInitialMarginFraction=0.03` | 【直证】API |

**没证明**：`OFFLINE` 的触发条件、以及 OFFLINE 时挂单是否被撤、仓位是否可平；Stork 的具体 stale 阈值；早收市日 anchor 是否在早收时点（而非 20:00 ET）封存。

### 3.2 Lighter RH（机制存在，参数留白）

| 项 | 内容 | 等级 / 来源 |
|---|---|---|
| 盘外定价切换 | 外部价 stale → 切 internal price；"**current mainnet stale threshold is typically 1 minute; it can vary by market**"；外部价新鲜即切回 | 【直证】[internal-pricing-mechanism](https://docs.lighter.xyz/trading/internal-pricing-mechanism.md) |
| internal index | impact price 的 time-weighted EMA，**τ=30 min**；impact bid/ask 价差 >1% 的更新被丢弃 | 【直证】同上 |
| internal mark 分量 | EMA **τ=2 min**，相对"last oracle price"按 `±1/L` 截断 | 【直证】同上 |
| SPY 无价格带 | "**Price cap removal (2026-07-10)**: … SPY, US500, QQQ … have **no price caps** based on the last oracle price"；仍保留"risk checks"（跨平台比价、按杠杆限幅，阈值"可放宽或收紧"，**属裁量**） | 【直证】同上 + [fair-price-marking](https://docs.lighter.xyz/trading/fair-price-marking.md) |
| 现场口径 | `priceOracleInfo` 13:51Z：SPY 的 `index` 与 `mark` 均 `source="internal_price"`, `using_internal_price=true`, `price_cap_bps=0`, `price_cap_reference_price=0` | 【直证】[priceOracleInfo](https://api.rh.lighter.xyz/api/v1/priceOracleInfo) |
| mark 公式（全市场） | `Mark = Median(ImpactPrice, index + EMA_8m(clamp(ImpactPrice − index, ±index/200)), median(cexPrices))`；`Impact Notional = 500 USDC / IMR` → SPY 50x = **25,000 USDC** | 【直证】[fair-price-marking](https://docs.lighter.xyz/trading/fair-price-marking.md) + [contract-specifications](https://docs.lighter.xyz/trading/contract-specifications.md)（SPY 50x / IMR 2% / MMR 1.2% / CMR 0.8%，price step 0.01，amount step 0.0001） |
| RWA 杠杆 | "Leverage does not change outside trading hours"，无强制减仓；但"price volatility may increase at market open" | 【直证】[RWAs](https://docs.lighter.xyz/trading/real-world-assets-rwas.md) |
| 状态字段 | `status` 五值枚举（见 §2.2）；`is_frozen=false`、`force_reduce_only=false`、`market_config.trading_hours=""`、`market_flags=0`（现场） | 【直证】枚举值；**语义【未证】** |

**没证明（关键）**：

- `market_config.trading_hours` 的**字符串格式与取值**完全无文档；空串既不能证明 24/7，也不能证明无休市（沿用 2026-11-07 结论，本轮确认官方 schema 无描述）。
- `is_frozen` / `force_reduce_only` / `market_flags` 的**行为语义**无文档；`status` 五值只有名字。
- **RH 专属交易日历/假日表**：文档只给"RWA 24/7"。没有 RH 的假日/早收市表。
- 个股 LULD 停牌时 oracle 是否继续、mark 是否被 risk check 拦下：无文档。
- 现场 `daily_price_change=0.0640128025605121` 无法与任何一致口径对上（不等于 24h 变动、也不等于 vs 周五收盘），**单位未证**，不可用于任何计算。

---

## 4. 资金费：raw 编码、单位、周期

### 4.1 Arcus —【直证】公式齐全，单位为"每小时小数费率"

官方公式（RWA）：

```
sofr_rate_hourly   = (SOFR + 0.5%) / 360 / 24
oracle_sameday     = oracle / (1 + sofr_rate_hourly × 24 × days_to_settle)   # days_to_settle 通常 1
premium            = ( max(impact_bid − oracle, 0) − max(oracle − impact_ask, 0) ) / oracle
funding_rate_hourly = clamp( sofr_rate_hourly + premium/8 , ±max_rate )
payment            = funding_rate_hourly × position_size × oracle_price     # 正=多付空
```

- 每小时收一次；小时费率取该小时**样本的中位数**；RWA **无 dead-band**（crypto 有）。
- **off-hours 公式被替换**为固定 `SOFR + 0.5%`（年化折小时），每小时按最新 SOFR 重算——不是零资金费。
- 支付币：直接进/出 **USDG collateral**，**不计入** `unrealizedPnl`；`cumulativeFunding{allTime, sinceOpen, sinceChange}` 正=收。
- 字段语义【直证】：`fundingRate` = "most recently applied … the rate the engine actually charged"，off-hours 后一个区间内收敛到固定值；`nextFundingRate` = 下一期（off-hours 时就是固定 SOFR 费率）；`nextFundingAt` = Unix 秒。
- 单位佐证【解】：现场 `fundingRate=0.000005092592592592`，`×8640 = 0.0440` → 年化 4.40%，与"SOFR+0.5%"量级一致；`nextFundingRate=4.7454e-6 → 4.10%`。若误当 8h 费率会放大 8 倍，若误当百分数会放大 100 倍。

**没证明**：`max_rate`（硬上限 ±4%/h，但每市场值）当前取值；premium 采样间隔与"中位数"窗口的确切参数（官方："per-market config，读 API 而不是重算"）。

### 4.2 Lighter —【直证】公式齐全；raw 字段是"百分数写法 + ×100 整数"，端点 rate 单位未证

官方公式：

```
premium             = 1h TWAP of per-minute samples（每分钟随机时点取一次）
premium'            = premium × FundingPremiumMultiplier
smallClamp'         = SmallClamp × FundingPremiumMultiplier
smallClampedPremium = premium' + clamp(InterestRate − premium', ±smallClamp')
fundingRate         = clamp(smallClampedPremium, ±BigClamp) / 8      # 每小时整点结算
funding_payment     = − position × index × fundingRate               # 正 rate：多付空
```

- `FundingPremiumMultiplier` 语义范围 **(0, 1]**，默认 crypto=1、**RWA=1/2**、Pre-IPO/Prelaunch=1/100。
- 默认参数：`SmallClamp=0.05%`、`BigClamp=4%`、`InterestRate=0.01%`；"**0.0032% for many RWA markets**"；`/8` 的解释是"把 1 小时 premium 摊到 8 小时"。
- perp26 raw（现场）：`funding_premium_multiplier=50`、`funding_clamp_small="0.0500"`、`funding_clamp_big="4.0000"`、`base_interest_rate="0.0032"`。
- **解码【解】**：`50 → 0.5 = 1/2` 与"RWA 用 1/2"吻合 ⇒ FPM 是 **×100 整数**；`"0.0500"/"4.0000"/"0.0032"` 与文档默认值 **0.05% / 4% / 0.0032%** 字符串逐字相同 ⇒ 这些字段是**百分数单位的十进制字符串**（`0.0032` 表示 0.0032%，即 3.2e-5，而非 0.32%）。
- 由此 SPY 静默态（premium≈0）小时费率 ≈ `0.0032%/8 = 0.0004%/h = 4e-6`；年化 ≈ 3.5%【解】。
- 结算周期【直证】：合约规格页提示框"Currently each deployed market has a **funding period of 1 hour** … might be different for some of the new market deployments"；RH 页称"same transaction format/signer/REST/WS，everything in these docs applies"。

**没证明**：

- `GET /api/v1/funding-rates` 的 `rate` **单位/周期**：schema 只有 `number`，无任何描述（[funding-rates 文档](https://docs.lighter.xyz/api/funding/funding-rates.md)）。现场 `exchange=lighter, symbol=SPY, market_id=26, rate=0.000032` —— 该值 = `0.0032%` 的小数写法，恰为上述小时费率的 **8 倍**【解】，**不得**直接当小时成本。
- RH 是否严格沿用"每小时整点"的结算时点（只有"沿用通用文档"的继承声明）。
- `market_stats`（实时费率）与 `positionFunding`（实收）字段单位未核（需账户）。

---

## 5. USD 换算（USDG / USDC → USD）

### 5.1 证明了的

| 项 | 内容 | 来源 |
|---|---|---|
| 发行方条款：USDG | Paxos Digital Singapore（MAS 监管的 Major Payments Institution）发行；"**1 USDG = 1 USD**"、"fully backed 1:1"、"fully redeemable from Paxos on a one-to-one basis"、"redeemable 24/7"；储备月度鉴证，2026-02-27 起由 **KPMG LLP** 出具 | [globaldollar.com/about-usdg](https://globaldollar.com/about-usdg)、[paxos.com/assets/usdg](https://www.paxos.com/assets/usdg)、[paxos.com/transparency/usdg](https://www.paxos.com/transparency/usdg)（2026-11-15） |
| 发行方条款：USDC | Circle 条款：发行与赎回均 "one U.S. Dollar ($1) per one (1) USDC, less fees where applicable"；储备为 segregated 账户中的 USD 或等值 USD 计价资产；风险因素页明写"No guarantee of price stability" | [circle.com/legal/usdc-terms](https://www.circle.com/legal/usdc-terms)、[circle.com/legal/usdc-risk-factors](https://www.circle.com/legal/usdc-risk-factors)、[circle.com/transparency](https://www.circle.com/transparency)（2026-11-15） |
| 可核实的独立价格源（USDG） | Pyth `Crypto.USDG/USD`，feed id `daa58c6a3ce7d4b9c46c32a6e646012c17c4a2b24c08dd8c5e476118b855a7da`，指数 −8，`min_channel=fixed_rate@200ms`，schedule `America/New_York;O,O,O,O,O,O,O`（24/7） | [Pyth Hermes price_feeds?query=USDG](https://hermes.pyth.network/v2/price_feeds?query=USDG)（2026-11-15） |
| 可核实的独立价格源（USDC） | Pyth `Crypto.USDC/USD` 与 Chainlink USDC/USD 均存在（前者在 Pyth Pro push 迁移/弃用通告中出现过，需按当前渠道确认） | [Pyth price feed ids](https://docs.pyth.network/pro/price-feed-ids)、[Pyth 弃用通告](https://dev-forum.pyth.network/t/deprecation-notice-push-feeds-evm-october-15th-2026/835) |
| 方向与用法 | 预算以 USD 计 → 资产金额：`usd_value = qty_asset × P_asset/USD`（P≈1）；**美元名义报价 ≠ 资产到账**：Arcus `quoteAsset=USD` 而结算/抵押是 USDG；Lighter perp 的 `quote_asset_id=0` 不可解释 | 【解】基于本节与 §1 直证 |
| 规模/时点 | 小额（策略预算级）用发行方 1:1 即可；大额需注意 Lighter RH **fast withdrawal 只支持 USDG、最低 1 USDG**，Arcus 单笔 USDG 提币上限 **$1,000,000** | [RH overview](https://docs.lighter.xyz/developers/robinhood-chain/overview.md)、[onboarding](https://docs.arcus.xyz/concepts/onboarding.md) |

### 5.2 没证明的（平价未证之处）

- **二级市场 USDG/USD 不恒为 1**：Pyth 终端对 USDG/USD 曾显示 1.0001 量级报价（微偏）。发行方 1:1 是**赎回**条款，不是任意时刻的成交价。
- **USDG 在 Robinhood Chain 上的赎回路径/最小额/时效**没有官方文档（RH 页只给充值/快速提现）。USDC↔USDG 也**没有**官方 1:1 兑换通道：Arcus 侧走 Fun（第三方，逐笔显示成本），Lighter mainnet 侧是 USDC 而 RH 侧是 USDG——跨场所搬砖必须过桥/换汇，成本未量化。
- **USDC 在 Pyth Pro 当前是否仍有可用 feed**（存在 push feed 弃用通告，链/渠道相关），要用时须按当前 `priceOracleInfo`/Pyth 符号表确认，不能假设历史 feed 仍活。
- **无任何官方源**给出"USDG=USD 可视为零成本"的策略结论；本轮只能给"发行方 1:1 + 一个 24/7 独立 oracle + 微偏观测"。

---

## 矛盾与冲突（并列记录，不擅自裁决）

1. **Lighter 结算资产：USDC vs USDG。**
   - 通用文档（PnL 页、公司行动页例子）写 "**USDC**"（Total Account Value 也是 USDC 计）；
   - [RH 专页](https://docs.lighter.xyz/developers/robinhood-chain/overview.md)写 "**Main collateral USDG (6 decimals)**"，并在 checklist 要求"Label balances by collateral (USDC vs USDG)"；
   - RH `assetDetails` 里 `asset_id=3` 是 USDG（`l1_decimals=6`, `loan_to_value=1.0000`），**列表中没有 asset_id=0**。
   → 结论：RH 抵押/余额是 USDG 是直证；"RH 的 perp PnL/结算以 USDG 记账"只有间接链条（realized PnL 调 collateral + collateral 是 USDG），**没有 RH 专属逐字句**。**冲突未消解。**

2. **Arcus 股息："进入 oracle" vs "由做市商定价"。**
   - [real-world-assets](https://docs.arcus.xyz/concepts/perpetuals/real-world-assets.md)：cash dividends "are reflected in the market's oracle price"；
   - [perps FAQ](https://help.arcus.xyz/faq/arcus-perps-faq/off-hours-24-7-trading/do-corporate-actions-affect-equity-perps)：**currently** 由做市商在价格与 funding 中定价，**未来**才改为除息日多空贷记/借记。
   → 两句可并存（"oracle 跟随含除息缺口"），但若把前者读成"协议自动补偿"就会与后者直接冲突。准入应取更具体、更可操作的后者的运营口径。**两处并列保留。**

3. **Arcus RTH 04:00–20:00 ET vs Pyth 股票 feed 的 schedule。**
   - Arcus 称 RTH 内用外部数据、Pyth 主 Stork 备；
   - Pyth `Equity.US.SPY/USD`（id `19e09bb8…`）的 `schedule` 是 `America/New_York;0930-1600 ×5 + 假日例外`，`market_hours.is_open=false`，`next_open=1794839400`（= 2026-11-16 09:30 ET）；
   → 若 Arcus 的 SPY oracle 就映射到该 feed，则 **04:00–09:30 与 16:00–20:00 两个窗口内主 feed 必然是 stale**，只能靠 Stork 或按陈旧处理；官方未说明。另存在候选 feed `Equity.Index.SPY/USD`（描述 "PYTH PRICE IN USD FOR SPY 24/7"，id `f32c3fbd…`）。**Arcus `pythId="1398"` 尚未映射**（Pyth Pro 用数字 id，本机 Hermes 只给 hex id，两者不可直接对照）。

4. **Lighter `default_initial_margin_fraction=5000` 与文档 2% 不一致。**
   - 文档表：SPY 50x / IMR 2% / MMR 1.2% / CMR 0.8%；
   - 现场：`min_initial_margin_fraction=200`、`maintenance_margin_fraction=120`、`closeout_margin_fraction=80`（按 1e4 解读 = 2% / 1.2% / 0.8%，与文档一致），但 `default_initial_margin_fraction=5000` 无法用同一 scale 解释（可能是 50x×100）。
   → **字段单位未文档化**，不要据 `5000` 做任何保证金计算。

5. **旧研究（2026-11-07）推测"off-hours band 可能按 off-hours IMR 计算"——本轮算术反解否定。**
   现场 ±1.0%/±2.0% 恰为 in-session IMR 0.02 的 0.5x/1x 档，与文档公式（写 `initialMarginFraction`）一致；`offHoursInitialMarginFraction=0.03` 只作用于保证金。**以本轮为准。**

---

## 剩余 UNKNOWN 与关闭方式

| # | UNKNOWN | 影响 | 什么证据能关掉 |
|---|---|---|---|
| U1 | Arcus "1 单位 = 1 SPY 股"无明文；只在字段名与 fullAssetName 层面成立 | 数量归一化的最后一环 | 官方条款/文档出现 "1 contract = 1 share" 类表述；或授权只读账户在拆股前后的 position/entry 流水 |
| U2 | Arcus 现金股息对 oracle 的**具体算法**（是否含再投资加成）、未来改制的生效日与公告 | 跨除息日持仓的确定性损失 | 官方 changelog/公告；`corporateActions` 是否出现 `CASH_DIVIDEND` 条目；跨 ex-date 采 oracle/mark 与 SPY 官方收盘对照 |
| U3 | Arcus 拆股在 20:05 NY 生效瞬间：是否暂停撮合、挂单命运、band/anchor 是否重算、entry 舍入 | 事件窗口内的执行与对冲 | 官方 FAQ/changelog；一次真实 `SPLIT` 事件的只读采样（`corporateActions` + `/v1/markets` + marketAttributes `boundEvent` 时序） |
| U4 | **RH 上 SPY 普通现金股息是否触发 delist/settle**（文档只列 spin-off/merger/special dividend） | 决定"是否必须在每个季度除息日前清仓" | RH/Lighter 公告或支持声明；下次 SPY ex-date 前对 `status`/announcements 的采样 |
| U5 | Lighter RH 的 PnL/funding 记账币是 USDG 还是 USDC | 现金预算与 USD 换算 | RH 专属文档逐字句；授权账户的 realized PnL / 资产流水 |
| U6 | `market_config.trading_hours` 字符串格式；`is_frozen`/`force_reduce_only`/`market_flags`/`status` 五值的行为语义 | 可交易性判定不能只看 `active` | 官方字段说明；个股停牌日与 pre-market 的 `orderBookDetails`+WS 采样 |
| U7 | `GET /funding-rates` 的 `rate` 单位/周期；`market_stats`、`positionFunding` 的单位 | 资金费成本口径 | 官方字段文档；授权账户的实收 funding 与公式值对照 |
| U8 | Arcus SPY oracle 的 feed 身份（`pythId=1398`）、以及 04:00–09:30 / 16:00–20:00 的实际来源与 stale 判定 | 盘前盘后基差归因、oracle 可信度 | Pyth Pro 符号表把 1398 映射到具体 feed；盘前时段采 `/v1/prices` 与 Pyth/Stork 时间戳一致性 |
| U9 | Arcus `OFFLINE` 的触发与后果；早收市日 anchor 封存时点 | 状态机边界 | 官方 FAQ/changelog；早收市日（11/27、12/24 类）采 marketAttributes 的 `boundEvent` 时间 |
| U10 | USDG 在 Robinhood Chain 的赎回路径/门槛/时效；USDG 二级价是否长期 1.0000；USDC↔USDG 官方通道 | 退出与换算成本 | Paxos/Global Dollar 赎回条款（按链）+ Pyth `Crypto.USDG/USD` 时序采样 |
| U11 | Lighter 结算时点"不预告"⇒ 无法在结算前主动撤 Arcus 腿 | 事件窗口的对冲连续性只能靠"不开新仓"策略 | 官方是否提供 settlement 预告字段/公告（`start_timestamp`/`end_timestamp` 目前为 0） |

---

## 对 ticket 08 准入判断的直接含义（仅事实推论，不替策略决定）

1. **经济数量**：两端乘数=1 已足以支持 `economic_qty = decoded_qty`（无需乘数换算），但**格点不同**（Arcus `stepSize`1e-7 / `minOrderSize`0.001；Lighter `size_decimals=4` / `min_base_amount`0.01 / `min_quote_amount`10），最小可对冲量由 `max(0.01, 5/P_A, 10/P_L)` 决定（沿用）。
2. **公司行动**：不能把"都叫 SPY"当等价。Arcus 改数量+改开仓价（20:05 NY），Lighter 强平并按 mark 结算（时点不预告）⇒ 事件窗口内不存在稳定的数量映射，且 Arcus 当前不补股息现金。**该项仍应阻止在事件窗口附近开新仓**；能否"平时开仓、事件前退出"取决于 U4（普通股息是否触发 Lighter 结算）。
3. **时段/oracle**：Arcus off-hours 有明确 anchor/band（无 halt），Lighter off-hours 走内部价且 **SPY 无 oracle-relative 价格带**（2026-07-10 起），只有裁量式 risk check ⇒ 两侧"价格边界"强度不对称，不能用同一套越界假设。RH 的 `trading_hours` 空串**不构成**全天准入证据（沿用）。
4. **资金费**：Arcus 可整段复算（SOFR+premium/8，小时、小数费率）；Lighter 可复算但**端点 `rate` 不可直接用**（是小时值的 8 倍量级，且单位未文档化）。
5. **USD 换算**：两腿抵押都是 USDG；USDG 有发行方 1:1 + Pyth 24/7 feed 两条可辩护依据，但**"USDG=USD 零成本"未被任何官方源证明**，且退出/换汇路径成本未量化。

---

## 来源（本次访问 2026-11-15）

**Arcus（官方）**
- https://docs.arcus.xyz/concepts/perpetuals/real-world-assets.md — RTH/off-hours/anchor/band 主文档
- https://docs.arcus.xyz/concepts/perpetuals/funding.md — funding 公式、same-day oracle、off-hours 替换
- https://docs.arcus.xyz/concepts/perpetuals/prices.md — mark 公式、Pyth/Stork、off-hours oracle 派生
- https://docs.arcus.xyz/concepts/perpetuals/margin.md — USDG 抵押、equity 定义、off-hours IMR
- https://docs.arcus.xyz/concepts/onboarding.md — "Arcus settles in USDG … redeemable 1:1 for USD"
- https://docs.arcus.xyz/api-reference/public/get-markets.md — 字段语义、status、band 字段、`initialMarginFraction` 用法
- https://docs.arcus.xyz/api-reference/public/get-corporate-actions.md — 拆股"价格除、数量乘"、effectiveTime 20:05 NY
- https://docs.arcus.xyz/api-reference/public/get-positions.md — PnL/notional 公式、无乘数字段
- https://help.arcus.xyz/faq/arcus-perps-faq/off-hours-24-7-trading/do-corporate-actions-affect-equity-perps — **本轮关键补证**（拆股改数量与 entry、股息当前不付现金）
- https://help.arcus.xyz/faq/arcus-spot-faq/stock-tokens/do-i-get-dividends — Stock Token 侧"通过链上 oracle 再投资"（仅spot口径，勿套 perp）
- 实时：https://api.arcus.xyz/v1/markets?market=23 （13:51Z 快照）

**Lighter / Robinhood Chain（官方）**
- https://docs.lighter.xyz/trading/real-world-assets-rwas.md — 24/7、盘外定价切换、公司行动为 delist/settle
- https://docs.lighter.xyz/trading/real-world-assets-rwas/corporate-actions.md — **不调整**、无 reduce-only 期、时点不预告、按 mark 结算、新 market id
- https://docs.lighter.xyz/trading/real-world-assets-rwas/market-specifications.md — SPY = 1 股 SPDR S&P 500 ETF Trust，oracle pyth pro
- https://docs.lighter.xyz/trading/internal-pricing-mechanism.md — stale 阈值 ~1min、EMA τ=30/2min、**SPY 于 2026-07-10 移除 price cap**
- https://docs.lighter.xyz/trading/fair-price-marking.md — mark 公式、impact notional、risk checks
- https://docs.lighter.xyz/trading/contract-specifications.md — SPY 50x/2%/1.2%/0.8%、funding period 1h
- https://docs.lighter.xyz/trading/funding.md — funding 公式、FPM 语义（RWA=1/2）、`/8`
- https://docs.lighter.xyz/trading/pnl-and-total-account-value.md — PnL 与 ΔCollateral（乘数=1）
- https://docs.lighter.xyz/developers/robinhood-chain/overview.md — 独立交易所、USDG 主抵押、fast withdraw USDG only
- https://docs.lighter.xyz/developers/integration-guides/market-data.md + https://github.com/elliottech/lighter-ts/blob/main/src/utils/README.md — `multiplier` = real/display 换算
- https://docs.lighter.xyz/api/orders/orderbookdetails.md — `status` 五值枚举、字段清单
- https://docs.lighter.xyz/api/funding/funding-rates.md — `rate` **无单位描述**
- 实时：`/api/v1/orderBookDetails?market_id=26`、`/api/v1/assetDetails`、`/api/v1/priceOracleInfo`、`/api/v1/funding-rates`（13:51Z）

**稳定币与 oracle**
- https://globaldollar.com/about-usdg、https://www.paxos.com/assets/usdg、https://www.paxos.com/transparency/usdg — USDG 1:1、PDS/MAS、KPMG 鉴证
- https://www.circle.com/legal/usdc-terms、…/usdc-risk-factors、…/transparency — USDC 1:1 赎回与储备
- https://hermes.pyth.network/v2/price_feeds?query=USDG — `Crypto.USDG/USD` id/指数/24h schedule
- https://hermes.pyth.network/v2/price_feeds?query=SPY&asset_type=equity — `Equity.US.SPY/USD`（0930-1600 ET）与 `Equity.Index.SPY/USD`（24/7）

**拒绝/降级**
- 第三方 Lighter/Arcus 教程站（lighterdexperp.com、perpdexguide.com、arcusguide.com）— SEO 汇总，仅用于发现线索，未用于任何结论
- Context7 旧索引（`apidocs.lighter.xyz/docs/lighter-rh`）— 与官方当前正文冲突（沿用 2026-11-07 记录），不采信
- 旧研究 `/tmp/spy-*` 快照 — 已被本轮 13:51Z 现场采样取代

---

## 验证说明与局限

- `source_check` 对本轮两条最关键主张（Lighter 不调整/delist+settle；Arcus 拆股改数量与价格）各跑一次，工具返回 `status: unclear (0.30)`，**自动语义判定不可用**；但检索到的原文段落与本文引用一致（`docs.lighter.xyz` 的 "not adjusted / delisted and settled" 逐字命中），Arcus 侧由官方 FAQ 全文补齐。因此结论依赖**人工核对原文**，不是工具判定通过。
- 所有价格为单一时刻快照，不构成任何历史或未来可成交性证明；`isOutsideRth`、anchor、band 均会随会话变化。
- 未读账户、未读持仓流水、未做接口集成测试；凡涉及个人账户事实（实际费率档、可用抵押、实收 funding）一律未取。
