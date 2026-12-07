# 交易所位置与本机往返（2026-12-07）

本机经 Mihomo TUN（fake-ip 198.18.x），`NO_PROXY` 只绕开 HTTP 代理 7898，不等于直连；按 Mihomo 规则出站。
测量：curl 复用连接，取后 5 次中最小 3 个 TTFB；edge-only = Cloudflare `/cdn-cgi/trace` 或 CloudFront 缓存命中。

| | 本机出口 | CDN 边缘 | 到边缘 | 到源站 | 源站推断 |
|---|---|---|---|---|---|
| arcus `api.arcus.xyz` | 直连（Cloudflare 视为 CN） | Cloudflare SEA（西雅图） | 178ms | 277ms | 边缘→源站 ~100ms；官方文档 "hosted in Asia" → 大概率东京 |
| lighter `mainnet.zklighter.elliot.ai` | — | CloudFront KIX（大阪） | 115ms | 110ms（未命中缓存） | 源站紧邻 KIX → 日本（东京/大阪） |
| 默认 TUN 出口 | LAX（美国） | | | | |

## 关键发现：arcus 有 taker speed bump

[Arcus Docs – Optimize for latency](https://docs.arcus.xyz/guides/latency)（无日期，2026-12-07 读）：
- "The exchange is hosted in Asia"；建议在亚洲区域部署。
- 吃单有 taker speed bump，时长是运营方配置、API 不暴露、可变；`ALO` 只挂单不经过 speed bump。
- 撤单走专用通道，排在已排队的下单之前。

含义：在 arcus 上用 IOC 抢陈旧报价（延迟套利）是交易所刻意防御的方向——做市商在我们的吃单穿过 speed bump 前就能撤掉陈旧报价。结构上被偏袒的是 arcus 挂单方（maker 费 0，taker 2.25bp；`/v1/markets` ANT effectiveTakerFeePpm 225、maker 0）。

## 下一步候选

1. arcus 挂单（ALO）+ lighter 对冲：复用 `entropy_arb/maker`；先用逐笔数据评估被动成交后的 markout。
2. 若仍做吃单：在东京云主机上实测 arcus IOC 往返，量出 speed bump。
3. `$40/腿` arcus 先下实盘的主要价值变为实测 speed bump 与未成交率，而非盈利。
