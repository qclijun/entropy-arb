# 04c AWS 悉尼实例检查（2026-12-10）

用户提供的实例：`ec2-<redacted>.ap-southeast-2.compute.amazonaws.com`

## 结论

**不作为套利策略的主测量/交易 VPS。** 实例本身健康，但区域错误：AWS 元数据确认它在 **悉尼 `ap-southeast-2b`**，不是东京 `ap-northeast-1`。这使得到 Arcus 的 WebSocket 握手约 330–355 ms，不符合低延迟要求。根盘也只有 8 GB，低于项目 50–80 GB 要求。

## 实例事实

| 项目 | 实测 |
|---|---|
| 实例 ID | `<redacted>` |
| 区域 / AZ | `ap-southeast-2` / `ap-southeast-2b`（悉尼） |
| 类型 | `t3.small` |
| CPU | Intel Xeon Platinum 8259CL，2 vCPU = 1 物理核 / 2 线程，KVM |
| 内存 | 1.9 GiB，无 swap |
| 根盘 | 8 GB NVMe，ext4，已用 2.1 GB |
| OS | Ubuntu 26.04.1 LTS x86_64 |
| Python | 3.14.4 |
| 公网 IP | `<redacted>` |
| 时钟 | chrony 已同步，NTP 偏差 < 1 μs，stratum 4 |

## 网络实测

### REST

每项 5 次，悉尼实例直连：

| 端点 | TCP connect | TLS | TTFB | 备注 |
|---|---:|---:|---:|---|
| `api.arcus.xyz/v1/markets` | 1.9–9.1 ms | 13.4–20.5 ms | **135–252 ms** | Arcus 在 Cloudflare 后；悉尼边缘到东京源站回源代价明显 |
| `mainnet.zklighter.elliot.ai/api/v1/orderBooks` | 1.3–1.8 ms | 11.9–12.4 ms | 18–125 ms | 首次 125 ms，后续约 18–20 ms |
| `api.rh.lighter.xyz/api/v1/orderBooks` | 1.3–4.2 ms | 12.0–15.6 ms | 16–127 ms | 首次 127 ms，后续约 16–20 ms |

### WebSocket 握手

使用 HTTP/1.1 Upgrade，记录收到 101 响应首字节的时间；每项 10 次：

| 端点 | 握手首字节 |
|---|---:|
| Arcus `wss://api.arcus.xyz/v1/ws` | **331–355 ms** |
| Lighter mainnet `wss://mainnet.zklighter.elliot.ai/stream?readonly=true` | **327–370 ms** |
| Lighter RH `wss://api.rh.lighter.xyz/stream?readonly=true` | **325–385 ms** |

ICMP ping 对 Lighter 域名显示约 0.2 ms，但解析到的是 AWS/CloudFront 悉尼边缘地址（AS16509），不是东京源站 RTT；不能据此判断交易路径低延迟。WebSocket 握手才是本任务更相关的指标，实测约 330–385 ms。

## 是否符合项目要求

- **区域：不符合。** 项目需要东京；Lighter 官方部署在 AWS 东京 `apne1-az4`，Arcus 源站被旁证推断在东京。
- **磁盘：不符合。** 8 GB 低于 50–80 GB；当前 ANT 录制约 260 MB/天，尚未计入 Arcus L2。
- **CPU：仅够轻量录制。** `t3.small` 名义 2 vCPU，但只有 1 物理核 / 2 线程且可突发；若 socket reader 单独占一核，策略线程余量很小。
- **内存：达到最低要求。** 2 GB 可用，但部署 Arcus L2 后建议升级 4 GB。
- **OS / 时钟：通过。** Ubuntu x86_64、Python 3.14、chrony 正常。

## 建议

1. 不要在悉尼实例部署正式录制或交易。
2. 在 **Tokyo `ap-northeast-1`** 重建，优先选择 `apne1-az4`。
3. 测量用 `t3.small` 可以；根盘改 **50 GB 起，推荐 80 GB gp3**。若 Arcus L2 内存吃紧，改 `t3.medium` 4 GB。
4. 悉尼实例最多作为安装/连通性 smoke test；延迟数据不能替代 04 的东京测量。
