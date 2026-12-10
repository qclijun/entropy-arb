# 01 规则原文摘录（2026-12-09 读取）

原文快照：`01-sources/`（`docs.arcus.xyz_llms-full.txt`、`docs.lighter.xyz_llms-full.txt`、API 原始 JSON，抓取时间见 `fetched_at.txt`）。下文引号内为原句；`[snap:L行号]` 指快照中的行号。

## Arcus

| 项目 | 原文 / API 值 | 来源 |
|---|---|---|
| taker speed bump | "any order that could remove liquidity — a non-post-only place, or a modify whose time-in-force allows taking — is held for a short delay before sequencing. `ALO` (post-only) orders … **skip the speed bump**" ；"The delay is operator configuration that the API doesn't expose and that can change, so measure your own taker round trips" | docs.arcus.xyz/guides/latency [snap:L8337] |
| 撤单优先 | "Cancel requests are processed on a dedicated lane ahead of queued order placements" | 同上 [snap:L8339] |
| **ALO 改单也走优先通道** | "A modify on a post-only (ALO) order … is routed on the high-priority path ahead of order placements, the same as cancels (and skips the taker speed bump)" | api-reference/exchange/modify-order [snap:L1488]；全 ALO 批量同 [snap:L1431] |
| 队列优先 | "Same price, smaller size — the order keeps its queue priority. Any price change, or a size increase — … rejoins at the back of the queue" | concepts/perpetuals/order-types [snap:L6772] |
| 机房 | "The exchange is hosted in Asia … Running your trading systems in an Asian region" | guides/latency |
| L2 增量 | `l2OrderbookUpdates`：快照 + 价位级增量，带 `lastSequenceId`、`globalSequenceId`、引擎处理时间 `timestamp`（µs）；**无逐单 ID** → 队列位置只能建模估计 | api-reference/channels [snap:L560] |
| 成交带地址 | trades 推送含 `makerAddress`/`takerAddress`，一条消息 = 一个 taker 订单的全部成交 | 同上 [snap:L614] |
| ANT 费表 | `hasCustomSchedule: true`；L0–L4 maker 0 ppm，taker 225/190/160/135/115；L5 maker −20 / taker 100；L6 maker −30 / taker 95 | `GET /v1/markets/feeSchedules?market=ANT-USD` |
| 返佣门槛 | 量档 L5/L6，或 maker 份额档："Above 1.5% → Tier 5；Above 4% → Tier 6"（30 天占全 arcus maker 量）；"A maker rebate on a fill is capped at the taker fee charged on that same fill" | concepts/perpetuals/fees |
| 推荐折扣 | 正费率 5% 折扣，"Zero fees and maker rebates are not affected"（我们 SPY 实收 taker 213 ppm，见 spy-maker-hedge-build 10） | 同上 |
| 资金费 | 每小时收；RWA 基准 "SOFR + 0.5% per year"；premium 用 impact bid/ask 对 oracle、按小时内采样取中位数、"paid off over 8 hours"（每小时 1/8）、上限 ±4%/h；盘外改为固定 SOFR+0.5% | concepts/perpetuals/funding |
| 预言机 / 标记价 | 外部价 "come from **Pyth**"，RTH 内 Pyth 过期切次源；盘外 oracle "Derived from the exchange's own mark price"；mark 是 margin/PnL/强平的唯一参照 | concepts/perpetuals/prices |
| RTH | "04:00–20:00 ET on US trading days"；盘外价格带 + 更高初始保证金 | concepts/perpetuals/real-world-assets |
| ANT 合约 | `fullAssetName: Anthropic`、tick 0.001（≤$500）、minOrderNotional $5、IMF 0.10（盘外 0.15）、MMF 0.0667、liquidationFeePpm 10000（1%）、OI 上限 $4M、24h 名义额 $103.8M（占全所 $228M 的 45%）、pythId 4040、markTier FAST | `GET /v1/markets`（快照时刻） |
| 强平 | 先按簿内 IOC 平仓（收强平费），权益为负时 ADL；缓冲垫按市场设、不公开 | concepts/perpetuals/liquidations |
| 限速 | 下单池 20,000、撤单池 40,000（按子账户），"effective cap = starting cap + lifetime_notional_usd / 0.10"；下单不耗 IP 权重；"no maker-specific or taker-specific throttle" | api-reference/rate-limits |

## Lighter

| 项目 | 原文 / API 值 | 来源 |
|---|---|---|
| Standard 账户 | "0 maker / 0 taker …；Taker latency: 300ms；Maker latency: 0ms；Cancel/Modify latency: 300ms" | docs.lighter.xyz/trading/trading-fees#account-types [snap:L113-120] |
| Premium/Advanced | 0 质押：maker 0.0040%、taker 0.0280%、taker 140ms；"all order cancelations and Post Only order placements are not subject to any additional latency" | 同上 [snap:L126-128] |
| Plus | 0.5bps、taker 300ms、cancel/modify 300ms、maker 0ms | 同上 [snap:L136] |
| **原文自相矛盾** | API 指南："Only post-only orders, modifies of post-only orders and cancels skip the speed bump. Everything else … waits 140 ms on Premium/Advanced and 300 ms on Standard and Plus" —— 与费率页 Standard "Cancel/Modify latency: 300ms" 冲突。**按保守口径取 Standard 撤单 300ms**，须在 12 实盘实测 | [snap:L2130] vs [snap:L120] |
| 按 key 排队 | "the queue is per key, a slow transaction delays everything sent after it on the same key" | [snap:L2127] |
| 机房 | "AWS Tokyo `ap-northeast-1`, AZ `apne1-az4`" | [snap:L2275] |
| 撮合 | "Lighter uses a price-time priority system" | [snap:L398] |
| 成交带账户 | trades 有 `ask_account_id`、`bid_account_id`、`maker_fee`/`taker_fee`、`tx_hash` | OpenAPI [snap:L8802] |
| **ANT 已上市** | "After Anthropic's IPO, $ANTHROPIC is priced from the Pyth Pro ANT/USD share price × 17.615235684"；"$ANTHROPIC will settle and be delisted … Friday, 27 November 2026"；现有 `ANT` 市场 id 10902（active，24h $25.5M，IMF 10%/MMF 6%），`ANTHROPIC` id 193 inactive | trading/real-world-assets-rwas [snap:L466-498]；`orderBookDetails` |
| 资金费 | 每小时，60 个分钟 premium 的时间加权平均 + 固定利率项，带 clamp | trading/funding [snap:L1142] |
| SPY / QQQ | id 128 / 129，24h $16.2M / $17.0M，oracle "pyth pro" | 同上 |

## 借贷基准（机会成本）

| 来源 | 值 | 读取 |
|---|---|---|
| Aave v3 Ethereum USDC（最大池，$611M TVL） | apyBase 3.12%，30 日均 3.60% | DefiLlama yields API（聚合器，非链上直读），`01-sources/defillama_usdc_lending.json` |
| Compound v3 Ethereum USDC | 30 日均 3.10% | 同上 |
| SOFR | 3.91%（2026-12-07） | NY Fed API，`01-sources/nyfed_sofr_last5.json` |

建议 02 冻结口径：机会成本 = $10,000 × max(Aave v3 Ethereum USDC 30 日均, SOFR) ÷ 365，取冻结当日值（今日 3.91% → $1.07/天），再加实际机房费（≤ $50/月 → ≤ $1.67/天）。合计 ≤ $2.74/天，低于 $12，所以真正起约束的是日均净 $12。

## 对假设的直接影响

1. **H1 的结构性利好比预想的强**：arcus 的 ALO 下单、ALO 改单、撤单都走优先通道，不经过 speed bump。挂单方只要「判断 + RTT」比 speed bump 短，就能先撤或先改价。speed bump 的时长不公开，只能用 12 的实盘实测。
2. **lighter 对冲成本被证实偏高**：Standard 账户吃单要等 300ms；Premium 吃单费 2.8bp（等 140ms）。两者都高于粗筛中 maker 约 0.4bp 的收益 → H1 只能做库存轧平、超限才对冲的变体（与 00 的推论一致）。
3. **lighter 挂单方向排除**：Standard 账户按保守口径撤单 300ms，达到 01 设的 ≥ 200ms 排除线；Premium 撤单 0ms，但要付 0.4bp 挂单费、2.8bp 吃单费，而 lighter 是价格领先方，在领先方挂单被逆选的风险最大。不单独开票。
4. **H2 适用于 ANT 本身**（推翻 00 中「ANT 可能没有标的」的疑问）：两所在 RTH 内都以 Pyth ANT/USD 为预言机。参照价可用已录的 arcus `oraclePrices`（Pyth 经 arcus 转发，有延迟）；Pyth 直连是否免费、延迟多少，留给 06。
5. **队列位置只能估计**：arcus 的 L2 是价位级聚合，没有逐单信息。07 必须用保守的 FIFO 位置估计，并靠 12 的实盘去校准。
6. **返佣在可达范围之外**：L5 需要占全所 maker 量 1.5% 以上（以 $228M/天 计，约 $3.4M/天）。我们的目标规模是约 $0.3M/天，所以 maker 费按 0 计，不计返佣。

## 未检查的范围

- arcus 量档的 `volume_threshold` 单位没有核实（API 数值为 2.5e15 起），对结论没有影响，因为我们够不到返佣档。
- lighter 强平只读到「Liquidations & LLP」入口，没有逐条摘录（$10k 规模、低杠杆下不影响判定）。
- arcus 的 ANT 预言机（pythId 4040）是否就是 Pyth Pro 的 ANT/USD，文档里没有直接写明，只是从 lighter 原文和价格一致推断。
- lighter 账户的实际档位（Standard 还是 Premium）没有在本票查；记得此前 cross-live 用的是 Standard（费 0），待 04/12 确认。
- 粗筛中的 `0x5c82` 在两所文档里都没有出现（属于 03 的范围）。
- DefiLlama 是聚合器，没有直接从 Aave 合约读取利率。

## arcus 服务器位置（2026-12-09 核实）

- 官方原文（`docs.arcus.xyz/guides/latency`，见 `01-sources/docs.arcus.xyz_llms-full.txt`）："The exchange is hosted in Asia … Running your trading systems in an Asian region gives the lowest and most stable round trips." 只说亚洲，没说城市。
- `api.arcus.xyz`（REST 和 WS）在 Cloudflare 后面（104.18.12/13.22，`server: cloudflare`，`cf-cache-status: DYNAMIC`），DNS 和 IP 看不出源站在哪。
- 旁证：用 Globalping 公共探针请求 `GET /v1/mids`（不走缓存，每次回源），看「TLS 握手完成 → 首字节」= CF 边缘到源站往返 + 处理时间（原始结果 `01-sources/globalping-arcus-mids-20261209.json`）：东京 20–24ms，首尔 46–47，台北 51，香港 65–73，新加坡 84–94，孟买 149，阿什本 170，法兰克福 246。东京最低；其他城市多出来的部分（首尔 +25、香港 +45、新加坡 +65、阿什本 +150ms）和这些城市到东京的往返时间一致。**结论：源站在东京（推断，置信度高）**；具体是哪家云、哪个可用区仍不知道，因为源站 IP 被 CF 隐藏。
- 对 04 的含义：东京 VPS 是对的；到 arcus 的路径是 VPS → CF 东京节点（NRT）→ 源站，比 lighter（AWS apne1-az4 直连）多一跳 CF，预计几毫秒，以 VPS 实测为准。本机代理出口在美国西海岸（CF 节点为 SEA/LAX），所以本机到 arcus 要横跨太平洋两次，p50 274ms 的来源就是这个。
