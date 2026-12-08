# 六个场所的公共接口与可达性（票 01）

调研与实测日期：2026-12-08。实测机器：本机，只读 GET + 单标的 ws 订阅约 5 秒，未用任何密钥。
探测脚本放在 `/tmp/venue_probe/`，未入库。

## 0. 结论速览

| 场所 | 目录 REST | 前 5 档 ws | 资金费 ws | 直连 | 经 7898 代理 | 阻断/风险 |
|---|---|---|---|---|---|---|
| Binance USDⓈ-M | `GET fapi.binance.com/fapi/v1/exchangeInfo` | `/public` 下 `<sym>@depth5@100ms` | `/market` 下 `<sym>@markPrice@1s` 或 `!markPrice@arr` | REST 200，ws 通 | 不通 | 旧 `/ws` 已不推 markPrice（实测 0 条） |
| Bybit linear | `GET /v5/market/instruments-info?category=linear` | `orderbook.50.<SYM>`（无 5 档，取前 5） | `tickers.<SYM>` | **REST 403**（地区封锁），ws 通 | 不通 | **目录 REST 拿不到** |
| OKX SWAP | `GET /api/v5/public/instruments?instType=SWAP` | `books5` | `funding-rate` | 全通 | 不通 | 8443 端口将下线，用 443 |
| Gate USDT | `GET api.gateio.ws/api/v4/futures/usdt/contracts` | `futures.order_book`(limit 5) / `futures.obu` | `futures.tickers` | 全通 | 全通 | 合约接口费率与公告不一致 |
| MEXC 合约 | `GET contract.mexc.com/api/v1/contract/detail` | `sub.depth.full` limit 5 | `sub.funding.rate` / `sub.ticker` | 全通 | 不通 | 目录接口限频 1 次/5s；ws 限额文档未写 |
| lighter | `GET /api/v1/orderBooks` | `order_book/{id}`（全量快照+增量，取前 5） | `market_stats/{id}` | 全通 | 全通 | Standard 未认证 REST 60 次/分 |

代理 7898 说明：CONNECT 返回 200，但到 Binance/Bybit/OKX/MEXC 的 TLS 握手被上游断开（`unexpected eof`）。Gate、lighter 经代理可用。因此采集器应**直连**。Bybit 直连 REST 返回 CloudFront「block access from your country」，`api.bytick.com`、`api.bybitglobal.com`、`.eu/.kz/-tr/byhkbit` 也都是 403；`stream.bybit.com` ws 直连可用。

## 1. 合约目录与元数据

| 场所 | 乘数/面值 | 结算币 | 状态 | 上市/下架时间 | 本机实测（2026-12-08） |
|---|---|---|---|---|---|
| Binance | **无字段**，以 base 资产计量；乘数写进代号（`1000PEPEUSDT`、`1000SHIBUSDT`） | `marginAsset` | `status`：TRADING / PENDING_TRADING / SETTLING / TRADING_HALT … | `onboardDate`、`deliveryDate`（ms） | 965 个；`contractType` PERPETUAL 705、**TRADIFI_PERPETUAL 256**；status SETTLING 138；margin USDT 918 / USDC 41 |
| Bybit | 以 base 计量，`lotSizeFilter.qtyStep/minOrderQty/minNotionalValue`；代号同样带 `1000` 前缀 | `settleCoin` | `status`；默认只返回 Trading + PendingOpen，PreLaunch 需显式请求 | `launchTime`；`deliveryTime` 对永续是下架时间 | 未能实测（403） |
| OKX | `ctVal` × `ctMult`，单位 `ctValCcy`（BTC-USDT-SWAP：0.01 BTC） | `settleCcy` | `state`：live / suspend / preopen / rebase … | `listTime`、`expTime` | 559 个；settleCcy USDT 544（其余为币本位）；state live 558、rebase 1 |
| Gate | `quanto_multiplier`（BTC_USDT = 0.0001） | 路径 `usdt` 即结算币 | `status`、`in_delisting`、`delisting_time`、`delisted_time`、`is_pre_market` | `launch_time`、`create_time` | 1038 个；trading 1037、suspend 1；另带 `funding_rate`、`funding_interval`、`maker/taker_fee_rate` |
| MEXC | `contractSize`（BTC_USDT = 0.0001） | `settleCoin` | `state`：0 启用 1 交割 2 完成 3 下线 4 暂停；`apiAllowed`；`isHidden` | `openingTime`、`createTime` | 1184 个；state 0 1183；`apiAllowed=false` 8 个；带 `takerFeeRate/makerFeeRate` |
| lighter | `orderBooks` 给 `supported_size_decimals`、`min_base_amount`，`multiplier` 字段 | USDC（平台单一抵押） | `status` active / inactive；`is_frozen` | `created_at`、`start_timestamp`、`end_timestamp` | 246 个：perp 235、spot 11；active 228 |

注意：
- Binance、Bybit 永续以 base 数量计；OKX、Gate、MEXC 以「张」计，须乘面值。`1000X` 类代号与另一所的 `X` 对齐时要除以 1000（按 Notes「有歧义的剔除」处理）。
- Binance 目录里混有 TradFi 永续与已下架（SETTLING）合约，选市场时须按 `contractType=PERPETUAL`、`status=TRADING`、`marginAsset=USDT` 过滤。
- Binance 还在 `/market` 下提供 `!contractInfo` 流，合约状态变化时推送，可用来打「下架」标签。

## 2. ws 频道与限额

| 场所 | ws URL | 盘口频道与频率 | 资金费频道与频率 | 单连接上限 | 按 IP / 消息限额 | 保活 |
|---|---|---|---|---|---|---|
| Binance | `wss://fstream.binance.com/public`（盘口）、`/market`（markPrice 等） | `<sym>@depth<5/10/20>@100ms`/`@500ms`，部分档快照 | `@markPrice`（3s）/`@1s`，字段 `r` 资金费、`T` 下次结算；`!markPrice@arr` 全市场 | 1024 个流 | 每连接每秒最多 10 条入站消息，超出断开；文档未给每 IP 连接数，只说反复断连的 IP 可能被封 | 服务器 3 分钟 ping，10 分钟无 pong 断开；连接 24h 强制断开 |
| Bybit | `wss://stream.bybit.com/v5/public/linear` | linear 档位 1(10ms) / 50(20ms) / 200(100ms) / 1000(200ms)；**没有 5 档**，用 50 档自建前 5 档 | `tickers.<SYM>` 100ms，snapshot+delta，含 `fundingRate`、`nextFundingTime`、`fundingIntervalHour`、`fundingCap` | 单次订阅 args 总长 ≤ 21000 字符 | 5 分钟内建连不超过 500 条（按域名计） | 建议 20s 发 ping |
| OKX | `wss://ws.okx.com/ws/v5/public`（443；8443 将下线，实测收到 64010 通知） | `books5`：有变化时每 100ms 推 5 档快照 | `funding-rate`：每 30–90s 推一次 | 一条订阅消息的频道总长 ≤ 64KB；每连接 subscribe/unsubscribe/login 合计 480 次/小时 | 建连 3 次/秒/IP | 30s 无数据断开；客户端发 `ping` 字符串 |
| Gate | `wss://fx-ws.gateio.ws/v4/ws/usdt` | `futures.order_book`(limit 1/5/10/20/50/100，旧接口，官方不推荐)；`futures.order_book_update` 20ms(仅 20 档) / 100ms(20/50/100 档)；`futures.obu` 50 档 20ms、400 档 100ms，同一合约每连接只能订一次 | `futures.tickers` 含 `funding_rate`（频率文档未写） | 文档未写 | 每 IP 连接 ≤ 300；消息数不限（API v4 总则） | 服务器协议层 ping，不回应即断；可发 `futures.ping` |
| MEXC | `wss://contract.mexc.com/edge` | `sub.depth.full` limit 5/10/20，整份快照；`sub.depth` 增量带 version | `sub.funding.rate`（文档表字段 `fundingRate`，示例为 `rate`，需以实收为准）；`sub.ticker` 也含 `fundingRate` | 文档未写 | 文档未写 | 1 分钟无 ping 断开，建议 10–20s 发 `{"method":"ping"}` |
| lighter | `wss://mainnet.zklighter.elliot.ai/stream?readonly=true`（仓库已用） | `order_book/{id}` 首帧快照，之后每 50ms 批量增量，用 `begin_nonce`/`nonce` 检连续 | `market_stats/{id}`：`current_funding_rate`（预估）、`funding_rate`（上次结算）、`funding_timestamp` | 1000 个订阅 | 每 IP：50 连接、1000 订阅、客户端每分钟 200 条消息（含 subscribe 与 json ping）、50 条在途 | 2 分钟内必须有帧，否则断开 |

本机 5 秒采样（单标的 BTC，直连）：Binance 48 条（depth5@100ms）；Bybit 272 条（orderbook.50 + tickers）；OKX 47 条；Gate 55 条；MEXC 9 条（depth.full 推得稀，需关注是否只在变化时推）；lighter 105 条。

采集规模估算（约 200–500 个配对标的）：Binance、Bybit、lighter 单连接即可装下；OKX 受 480 次/小时订阅预算约束，应一次订阅多个频道而不是逐个发；Gate、MEXC 单连接上限未写，宜按每连接 ≤ 100 个标的分片，并观察是否被断开。

## 3. 充提状态与下架公告

| 场所 | 充提状态 | 下架公告 | 可回溯 |
|---|---|---|---|
| Binance | `GET /sapi/v1/capital/config/getall` 需 API key（实测无 key 返回 -2014） | 官方：`wss://api.binance.com/sapi/wss` 话题 `com_announcement_en`，**需 API key + 签名**，只推新公告。非官方：网站用的 `www.binance.com/bapi/composite/v1/public/cms/article/list/query?type=1&catalogId=161` 无需认证，实测 200，Delisting 目录共 448 篇 | 官方 ws 不可回溯；非官方 bapi 可翻页（无文档、随时可能变） |
| Bybit | `GET /v5/asset/coin/query-info` 需签名（`chainDeposit/chainWithdraw` 0 停 1 正常） | `GET /v5/announcements/index?locale=en-US&type=…` 官方示例不带认证，支持 page/limit | 可翻页；**本机 403 拿不到** |
| OKX | `GET /api/v5/asset/currencies` 需 key（实测 401） | `GET /api/v5/support/announcements?annType=announcements-delistings` 公开，实测 200；`/support/announcement-types` 列出类型 | 可翻页：delistings 共 8 页 × 20 条，第 5 页已到 2024-10-30 |
| Gate | `GET /api/v4/spot/currencies` **公开**，含 `deposit_disabled`、`withdraw_disabled`、`withdraw_delayed`、`delisted`、`trade_disabled` 与逐链 `chains`（实测 5734 个币，delisted 2467） | `POST /ann/list_article`（API v4 changelog 说无需 key；未实测） | 充提只有当前快照，须自己定时轮询存历史；公告接口支持分页 |
| MEXC | `GET /api/v3/capital/config/getall` 需 key（实测 400 "api key required"） | 未找到公共接口 | 未知，只能抓网页 |
| lighter | 不适用（链上桥，无逐币充提开关） | `GET /api/v1/announcement` 公开，实测 200 | 返回近期公告列表，回溯深度未知 |

结论：充提状态只有 Gate 公开；Binance/Bybit/OKX/MEXC 需账户 key（本图不开户，按 Notes 记「未知」）。下架公告：OKX、Bybit（被封）有官方公共接口，Binance 只有非官方路径，MEXC 无。

## 4. VIP0 费率（永续，吃单为主）

| 场所 | 挂单 | 吃单 | 来源 | 页面日期 |
|---|---|---|---|---|
| Binance | 0.02% | 0.05% | [Binance Futures Fee Structure & Fee Calculations](https://www.binance.com/en/support/faq/detail/360033544231)（以 Regular User 举例） | 更新于 2026-05-01；官方费率表 [futureFee](https://www.binance.com/en/fee/futureFee) 由 JS 渲染，未取到正文 |
| Bybit | 0.02% | 0.055% | [Bybit Trading Fee Structure](https://www.bybit.com/en/help-center/article/Trading-Fee-Structure)、[Futures fee schedule](https://www.bybit.com/en/fee/futures) | 直取超时，数字来自搜索摘要；Innovation Zone 为 0.04%/0.11%；TradFi 永续 2026-06-16 起吃单 0.0275% |
| OKX | 0.02% | 0.05% | [Advance Notice: Adjustments to VIP Tier Thresholds and Futures Fee Rates](https://www.okx.com/en-us/help/advance-notice-adjustment-to-vip-tier-and-future-fees) | 发布 2026-03-24，2026-04-08 生效，普通用户不变 |
| Gate | 0.02% | 0.05% | [Gate USDT-M Perpetual Futures Fee Updates](https://www.gate.com/announcements/article/101365)、[Gate Futures](https://www.gate.com/futures) FAQ | 发布 2026-08-26，2026-09-01 生效。**冲突**：公开合约接口 `taker_fee_rate` 实测全部为 0.075%，`maker_fee_rate` 为 -0.01% / -0.0075% |
| MEXC | 0.01% | 0.04%（标准档）；BTCUSDT 0 / 0.02%（文中写法；接口实测 BTC_USDT 为 0 / 0.01%） | [MEXC Fees Explained](https://www.mexc.com/learn/article/mexc-fees-explained-complete-trading-futures-withdrawal-fees-guide/1)；公开接口 `contract/detail` 的 `makerFeeRate/takerFeeRate` | 2026-12-08 实测：0.01%/0.04% 614 个，0/0.02% 384 个，0/0 107 个。**API 下单另有费率**：2026-06-01 起 0.06%/0.08%（[Updates to API Futures Trading Fees (Jun 1, 2026)](https://www.mexc.com/announcements/article/updates-to-api-futures-trading-fees-jun-1-2026-17827791535742)） |
| lighter | 0 | 0（Standard，吃单有 300ms 延迟） | [Lighter docs — Trading Fees](https://docs.lighter.xyz/llms-full.txt)；Premium 0.004%/0.028%，Plus 0.005% | 2026-12-08 取；`orderBooks` 接口 246 个市场 maker/taker 都是 0 |

风险：Gate 接口与公告差 2.5bp；MEXC 网页/APP 与 API 下单费率不同，且分标的、分地区。分析时按配对取费，并标注取的是哪一个口径。

## 5. 来源

- Binance — [Important WebSocket Change Notice](https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/Important-WebSocket-Change-Notice)（旧 URL 2026-04-23 停用）；[WebSocket Market Streams / Connect](https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/Connect)；[Change Log](https://developers.binance.com/docs/derivatives/change-log)（2025-07-02 单连接流数 200→1024）；[Exchange Information](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Exchange-Information)；[CMS General Info](https://developers.binance.com/docs/cms/general-info)。取于 2026-12-08。
- Bybit — [Connect](https://bybit-exchange.github.io/docs/v5/ws/connect)；[Orderbook](https://bybit-exchange.github.io/docs/v5/websocket/public/orderbook)；[Ticker](https://bybit-exchange.github.io/docs/v5/websocket/public/ticker)；[Get Instruments Info](https://bybit-exchange.github.io/docs/v5/market/instrument)；[Announcement](https://bybit-exchange.github.io/docs/v5/announcement)；[Coin Info](https://bybit-exchange.github.io/docs/v5/asset/coin-info)。取于 2026-12-08。
- OKX — [API v5 docs](https://www.okx.com/docs-v5/en/)（WebSocket 连接限额、books5、funding-rate）；[Changelog](https://www.okx.com/docs-v5/log_en/)。取于 2026-12-08。
- Gate — [Futures WebSocket v4](https://www.gate.com/docs/developers/futures/ws/en/)；[API v4](https://www.gate.com/docs/developers/apiv4/en/)（每 IP ≤ 300 连接；`/ann/list_article`）。取于 2026-12-08。
- MEXC — [Contract API v1](https://mexcdevelop.github.io/apidocs/contract_v1_en/)（ws、`contract/detail` 字段与限频）。取于 2026-12-08。
- lighter — [WebSocket](https://docs.lighter.xyz/api/websocket.md)；[llms-full.txt](https://docs.lighter.xyz/llms-full.txt)（Rate Limits、Trading Fees 两节）。仓库现有用法：`entropy_arb/config.py`（mainnet REST/ws URL）、`entropy_arb/feeds.py` `LighterBookFeed`（`order_book/{id}`）、`entropy_arb/venue_lighter.py`（`/api/v1/orderBooks`、代理参数）。

## 6. 未查清 / 未覆盖

- Binance 合约每 IP 的 ws 连接上限、Gate `futures.tickers` 推送频率、Gate 与 MEXC 单连接订阅上限：文档未写或未读到。
- Bybit 费率页直取超时，费率取自 Bybit 官方页面的搜索摘要。
- Gate `/ann/list_article` 与 Bybit 公告接口未实测（后者被地区封锁）。
- 未测长时间稳定性（24h 断线、限频触发）；应在采集票里观察。
