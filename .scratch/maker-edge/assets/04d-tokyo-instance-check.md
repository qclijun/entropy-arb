# 04d AWS 东京实例检查（2026-12-10）

用户提供的实例：`ec2-<redacted>.ap-northeast-1.compute.amazonaws.com`

## 结论

**满足 04 测量周与轻量录制的基本要求，可以开始东京实测；暂不能据此批准实盘。** 区域、磁盘、OS、内存和时钟均达标。Lighter 主网/RH 的 WS 消息延迟很好；Arcus 的 WS `recv−srv` 仍约 93 ms p50，是后续 04 重点比较项。

## 实例事实

| 项目 | 实测 |
|---|---|
| 实例 ID | `<redacted>` |
| Region | `ap-northeast-1`（东京） |
| AZ name | `ap-northeast-1a` |
| Subnet | `<redacted>` |
| VPC | `<redacted>` |
| 类型 | `t3.small` |
| CPU | Intel Xeon Platinum 8259CL，2 vCPU = 1 物理核 / 2 线程，KVM |
| 内存 | 1.9 GiB，无 swap |
| 根盘 | 50 GB NVMe EBS，ext4，可用约 46 GB |
| OS | Ubuntu 24.04.5 LTS x86_64 |
| Python | 3.12.3 |
| 公网 IP | `<redacted>` |
| 时钟 | chrony 已同步，偏差约 2 μs |

AZ 说明：EC2 元数据返回的是账户内 AZ name `ap-northeast-1a`；控制台 Subnet 列表常显示 AZ ID（如 `apne1-az4`）。两者不是同一字段。需在 VPC → Subnets 打开对应 Subnet，确认其 Availability Zone ID 是否为 `apne1-az4`。

## REST 实测

每项 10 次：

| 端点 | TTFB 范围 | 中位约 |
|---|---:|---:|
| Arcus `/v1/markets` | 42.9–49.5 ms | **46 ms** |
| Lighter mainnet `/api/v1/orderBooks` | 36.9–46.3 ms | **40 ms** |
| Lighter RH `/api/v1/orderBooks` | 35.7–52.7 ms | **38 ms** |

## WebSocket 实测

### 握手

HTTPS Upgrade，收到 101 响应首字节，每项 10 次：

| 端点 | 握手首字节 |
|---|---:|
| Arcus | **50–57 ms** |
| Lighter mainnet | **37–60 ms** |
| Lighter RH | **44–51 ms** |

### 持续消息

每所订阅 ANT 永续 L2，约 10 秒：

| 指标 | Arcus | Lighter mainnet | Lighter RH |
|---|---:|---:|---:|
| 消息数 | 42 | 173 | 156 |
| 间隔 p50 | 200 ms | 50.9 ms | 51.7 ms |
| 间隔 p95 | 212.8 ms | 105.0 ms | 147.0 ms |
| `recv−srv` p50 | **93.1 ms** | **2.70 ms** | **4.24 ms** |
| `recv−srv` p95 | **144.0 ms** | **3.43 ms** | **5.75 ms** |
| `recv−srv` max | 406.0 ms | 11.78 ms | 14.37 ms |

说明：Arcus 的 `timestamp` 取 `contents.timestamp`（引擎处理时间，μs）；Lighter 取消息顶层 `timestamp`（ms）。该指标包含网络、Cloudflare/边缘转发和服务器处理，不等同于纯光纤 RTT，但比 ping 更贴近策略实际看到的数据龄。

## 资源负载

双核各跑一个 `yes` 10 秒，`vmstat` 未见 steal；短时 CPU 可满载。但 `t3.small` 仍是 1 物理核 / 2 线程的突发实例，长时间录制需观察 CPU credit 与实际吞吐。

## 是否符合项目要求

- **区域：通过。** 东京 `ap-northeast-1`。
- **磁盘：通过。** 50 GB 达到最低要求；若 Arcus L2 增长快，建议后续扩到 80 GB。
- **内存：最低通过。** 2 GB；部署完整 L2 后建议观察，吃紧则升 `t3.medium`。
- **OS / 时钟：通过。**
- **Lighter 路径：表现优秀。** WS 消息 `recv−srv` p50 2.7–4.2 ms。
- **Arcus 路径：需要对照。** p50 93 ms，明显高于 Lighter；需要用 Vultr/其他东京候选确认这是 Arcus 本身的转发路径还是 AWS 路由问题。
- **实盘：暂不批准。** `t3.small` 是突发型且只有 1 物理核；当前结论仅支持测量和录制。

## 下一步

1. 在 VPC → Subnets 核对对应 Subnet 的 AZ ID 是否为 `apne1-az4`。
2. 部署 05 的只读录制，先跑 24–72 小时，观察内存、磁盘增长速度、断档率。
3. 开 Vultr 东京候选，按相同脚本对比 Arcus/Lighter 的 WS `recv−srv` p50/p95/p99。
4. 若 AWS 的 Arcus 路径确实差于其他东京候选，录制常驻换机；若 AWS 最好，再讨论升级 `t3.medium` 或固定 CPU 实例。
