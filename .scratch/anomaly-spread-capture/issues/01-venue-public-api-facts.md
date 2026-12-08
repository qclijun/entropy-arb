# 六个场所的公共接口与网络可达性

Type: research
Status: resolved
Blocked by:

## Question

Binance、Bybit、OKX、Gate、MEXC 的 USDT 永续，以及 lighter，各自的公共接口能否支撑本图的只读采集？需要以一手文档和本机实测回答：

- 全市场合约目录与合约元数据（面值 / 乘数、结算币种、状态、上下架）的接口；
- 前 5 档盘口与资金费率的 ws 频道，单连接订阅上限、消息频率与按 IP 限额；
- 充提状态、下架公告有没有公共接口，能否回溯；
- 各所 VIP0 吃单费率（附来源与日期）；
- 本机直连或经 7898 代理能否连通各所 REST 与 ws（只读探测，不打印任何密钥）。

## Comments

## Answer

全文与来源见 [assets/01-venue-public-api-facts.md](../assets/01-venue-public-api-facts.md)（2026-12-08 实测与取文）。

- 六所公共目录与前 5 档、资金费 ws 都存在。Binance 的盘口走 `/public`，markPrice（资金费）必须走 `/market`：旧 `/ws` 自 2026-04-23 起不推（实测 0 条）。Bybit linear 没有 5 档，用 `orderbook.50` 取前 5；OKX 用 `books5` + `funding-rate`（30–90s）；Gate 用 `futures.order_book` 5 档或 `futures.obu`，资金费在 `futures.tickers`；MEXC 用 `sub.depth.full` limit 5 + `sub.funding.rate`；lighter 沿用仓库的 `order_book/{id}` + `market_stats/{id}`。
- 面值：OKX `ctVal×ctMult`、Gate `quanto_multiplier`、MEXC `contractSize` 按张计；Binance/Bybit 按 base 计，乘数写在 `1000X` 代号里。Binance 目录混有 TRADIFI_PERPETUAL 256 个、SETTLING 138 个，须过滤。
- 限额：Binance 每连接 1024 流、每秒 10 条入站消息；Bybit 5 分钟内 ≤ 500 次建连；OKX 每 IP 3 次建连/秒，每连接 480 次订阅/小时；Gate 每 IP ≤ 300 连接；lighter 每 IP 50 连接、1000 订阅；MEXC 文档未写。
- 充提状态只有 Gate（`/spot/currencies`）公开，且只是快照；其余四所需 key，记「未知」。下架公告：OKX 官方公开、可翻页（delistings 约 160 条）；Bybit 有接口但本机被封；Binance 只有非官方 bapi；MEXC 无。
- VIP0 挂单/吃单：Binance 0.02/0.05%，Bybit 0.02/0.055%，OKX 0.02/0.05%，Gate 0.02/0.05%（但合约接口显示吃单 0.075%），MEXC 标准档 0.01/0.04%（分标的；API 下单 0.06/0.08%），lighter Standard 0/0。
- 可达性：直连除 **Bybit REST 403（CloudFront 地区封锁，替代域名同样 403）** 外全通，Bybit ws 直连可用；7898 代理只通 Gate 和 lighter，另外四所 TLS 被上游断开。采集器应直连，Bybit 目录需另找来源。
