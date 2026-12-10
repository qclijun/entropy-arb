# 04b 东京 VPS 候选补充与推荐（2026-12-10）

本文补充 [`04-vps-options.md`](04-vps-options.md)，不修改已提交的 04。价格均为公开目录价、税外、按月；库存和结算价以商家页面为准。

## 结论

1. **测量周仍开两台**：AWS EC2 `t3.small`，东京 `apne1-az4`；Vultr 东京 `vc2-2c-4gb`。先用 x86 的 t3，避免把 ARM 兼容性混进网络测量。
2. **常驻录制优先 Vultr `vc2-2c-4gb`（$20 / 4 GB / 80 GB）**，除非 AWS 的同区路径明显更好。Linode 东京 `g6-standard-2`（$24 / 4 GB / 80 GB / 4 TB）是同价档备选。
3. **$50 内并非没有固定 CPU**：Linode 东京 `g6-dedicated-2`（$36 / 2 dedicated vCPU / 4 GB / 80 GB）和 Vultr 东京 `voc-c-2c-4gb-75s-amd`（$45 / 2 dedicated vCPU / 4 GB / 75 GB）都值得纳入实盘前复测。它们不是裸金属，但不再是 burstable/shared CPU。
4. **DMIT 东京 `TYO.AS3.T1.MINI` 可以作录制备选，但不是当前首选**：$21.90 / 2 vCPU / 2 GB / 60 GB / 8 TB，配置够用却比 Vultr 的 $20 / 4 GB / 80 GB 少内存和磁盘；DMIT 的溢价主要买中国优化线路，对本任务的两所亚洲交易所帮助有限。若库存紧张，不必等。
5. **“DMIT 星舰”不是 DMIT 官网的正式产品名**。DMIT 官方产品线是 Premium / Eyeball / Tier 1。若指的是东京 T1.MINI，按上一条判断；若指的是“星舰云”，那是另一家台湾商家，常见套餐只有 20 GB 盘，且不在东京，不适合本任务。
6. **腾讯轻量东京 $8.50 是录制价格杀手，阿里云 `ecs.c8a.large` 是 $50 内固定 CPU 的强候选**。但两者都不在 AWS 内网，必须用 04 实测到 Lighter 的路径；腾讯轻量还是月付预购，不如 EC2/Vultr 适合一周测量。

## 为什么 AWS 仍然是第一候选

[`01-venue-rules.md`](01-venue-rules.md) 新增的旁证显示：Arcus 虽只官方声称“hosted in Asia”，但 Globalping 探针结果与“源站在东京”高度一致；Lighter 则明确在 AWS 东京 `apne1-az4`。因此 AWS 同区是当前唯一同时覆盖两条路径合理假设的候选。仍须用 04 的 RTT / p99 / 抖动实测确认，不能把旁证当定论。

## 补充候选

| 商家 / 套餐 | CPU | RAM | 磁盘 | 月价 | 流量 / 备注 | 定位 |
|---|---:|---:|---:|---:|---|---|
| Vultr 东京 `vc2-2c-4gb` | 2 shared vCPU | 4 GB | 80 GB | **$20** | 3 TB；东京可选 | 录制首选 |
| Linode 东京 `g6-standard-2` | 2 shared vCPU | 4 GB | 80 GB | **$24** | 4 TB；东京 `ap-northeast` / `jp-tyo-3` 均有货 | 录制备选 |
| Linode 东京 `g6-dedicated-2` | 2 dedicated vCPU | 4 GB | 80 GB | **$36** | 4 TB；非突发 | $50 内实盘候选 |
| Vultr 东京 `voc-c-2c-4gb-75s-amd` | 2 dedicated vCPU | 4 GB | 75 GB | **$45** | 5.12 TB；AMD EPYC | $50 内实盘候选 |
| DMIT 东京 `TYO.AS3.T1.MINI` | 2 shared vCPU | 2 GB | 60 GB | **$21.90** | 8 TB；Tier 1，无中国专项优化 | 录制备选，非首选 |
| KAGOYA CLOUD VPS 4GB | 4 virtual CPU | 4 GB | 600 GB NVMe | **¥1,760 上限**（约 $11.5） | 日额 ¥63；东京 | 超低价 wildcard，需实测网络与 CPU steal |
| さくらのVPS 东京 4GB | 4 virtual CPU | 4 GB | 200 GB SSD | **¥3,960/月**（约 $26） | 12 个月一括月均 ¥3,630 | 日本本地备选 |
| 腾讯轻量东京 Razor Speed | 2 vCPU | 4 GB | 60 GB SSD | **$8.50** | 200 Mbps 峰值、公网流量不限、含公网 IP | 录制价格杀手；月付预购 |
| 阿里云东京 `ecs.e-c1m2.large` | 2 shared vCPU | 4 GB | 40–80 GB 自选 | **$16.91 + 盘/流量** | 经济型；非绑定 CPU | 录制备选，配置不优于 Vultr |
| 阿里云东京 `ecs.c8a.large` | 2 fixed vCPU | 4 GB | 40–80 GB 自选 | **$39.53 + 盘/流量** | 企业级计算优化；非突发 | $50 内实盘强候选 |

## 腾讯 / 阿里补充判断

### 腾讯云东京轻量

官方价目表把东京列入“中国境外地域”，Razor Speed 2 vCPU / 4 GB / 60 GB SSD / 200 Mbps 峰值 / 不限公网流量为 **$8.50/月**，含独立公网 IP。这个价格相对 Vultr $20 很有攻击性，60 GB 也达到本项目最低盘要求。

限制：

- Lighthouse 是月付预购，不是理想的一周按小时测试机；测量周仍优先 EC2 + Vultr。
- 底层 CPU 型号随机分配，官方只承诺同规格下与 CVM 相近；没有 dedicated CPU 承诺。
- 200 Mbps 是峰值而非 SLA，官方明确不适合要求公网质量强保障的场景。

因此：**适合做常驻录制或第三台对照，不适合直接上实盘。**

### 阿里云东京 ECS

从阿里云国际站官方价格 JS（2026-12-10 读取）的东京 `ap-northeast-1` 数据：

- 经济型 `ecs.e-c1m2.large`：2 vCPU / 4 GB，月付 $16.91，按量 $0.0364/小时；共享 CPU。
- 计算优化 `ecs.c8a.large`：2 vCPU / 4 GB，月付 $39.53，按量 $0.0824/小时；企业级固定 CPU 调度。
- 东京 ESSD Entry 系统盘约 $0.052/GB/月：50 GB 约 $2.60，80 GB 约 $4.16。
- 公网出向流量约 $0.087/GB，入向免费；订单与心跳出向流量很小。

估算：

- `ecs.e-c1m2.large` + 80 GB ESSD Entry ≈ **$21.07/月**，与 Vultr $20 接近，但 CPU 是共享型，没有明显优势。
- `ecs.c8a.large` + 80 GB ESSD Entry ≈ **$43.69/月**，加少量出向流量仍低于 $50；是本次发现的**最便宜的固定 CPU 候选之一**。

限制：阿里云有 5 个东京可用区，但 Lighter 在 AWS `apne1-az4`，Arcus 只是被推断在东京；阿里云到两所都要走公网。**必须实测，不能按“同在东京”直接判优。**

### 不建议作为本次首选

- **AWS Lightsail $24**：配置不差、流量充足，但不能选 `apne1-az4`。若 AWS 网络关键，直接买可选择可用区的 EC2 更合理；若不关键，Vultr $20 的 4 GB / 80 GB 更便宜。
- **ConoHa VPS**：价格很好（4 GB / 4 vCPU / 100 GB，月付 ¥2,189），但 2026-11 起新规申请处于停止状态，当前不宜作为可执行方案。
- **DMIT Premium / Pro**：东京 Pro 明显更贵，主要价值是 CN2 GIA 等中国方向路由；本任务流量是东京 VPS → 交易所，不是中国大陆 → VPS。
- **星舰云**：若用户指的是这家台湾商家，常见 2C2G 套餐只有 20 GB 盘，低于本项目 50–80 GB 要求，且台北/彰化不是东京。

## 建议的实测顺序

1. **现在**：开 AWS `t3.small`（`apne1-az4`）+ Vultr `vc2-2c-4gb`（东京），按 04 测至少 3–5 个美股交易日，覆盖 RTH。
2. **若只有一台预算**：先开 AWS `t3.small`；若 arcus L2 录制内存吃紧，直接升 `t3.medium`（4 GB）。
3. **录制常驻**：若 Vultr 到两所的 p99 / 抖动与 AWS 相差 ≤1 ms，留 Vultr；若腾讯轻量实测同样稳定，$8.50 的 Razor Speed 是更便宜的录制选择。若 AWS 明显更好且差值稳定，留 AWS。
4. **实盘前**：在胜出的两家云端各开一台 dedicated CPU 候选（Linode $36、Vultr $45、阿里云 `c8a.large` 约 $44），复测同一组指标。若跨云路径增加 ≤1 ms 且 p99 抖动不劣化，优先 Linode $36，其次阿里云约 $44；若 AWS 同区优势超过约 $20–40/月，再讨论提高预算上 `c7g/c7i`。

## 来源

- Lighter 机房与 Arcus 东京旁证：本仓库 [`01-venue-rules.md`](01-venue-rules.md) 及其引用的官方快照 / Globalping 原始结果。
- Vultr 公共 API（2026-12-10 读取）：<https://api.vultr.com/v2/plans>。`vc2-2c-4gb` = $20 / 4 GB / 80 GB；`voc-c-2c-4gb-75s-amd` = $45 / 4 GB / 75 GB / dedicated vCPU；两者均列出 `nrt`。
- Linode 公共 API（2026-12-10 读取）：<https://api.linode.com/v4/linode/types>、<https://api.linode.com/v4/regions/ap-northeast/availability>。`g6-standard-2` = $24 / 4 GB / 80 GB；`g6-dedicated-2` = $36 / 4 GB / 80 GB；东京可用。
- DMIT 官方价格页：<https://www.dmit.io/pages/pricing?language=chinese>。本次直接读取被 Cloudflare 403 阻挡；`TYO.AS3.T1.MINI` 的 $21.90 / 2 vCPU / 2 GB / 60 GB / 8 TB 由官方搜索结果与多个公开库存页交叉确认，下单前仍需官网复查。
- KAGOYA 官方：<https://www.kagoya.jp/vps/>、<https://support.kagoya.jp/vps/charge/>。
- さくらのVPS 官方：<https://vps.sakura.ad.jp/specification/>。
- ConoHa 官方价格：<https://vps.conoha.jp/pricing/>；新规停止状态来自 2026-11 至 12 月的多家公开核对，执行前以官网公告为准。
- 腾讯轻量官方价格与套餐：<https://www.tencentcloud.com/document/product/1103/47794>、<https://www.tencentcloud.com/document/product/1103/41264>、<https://www.tencentcloud.com/document/product/1103/43335>。
- 阿里云国际站 ECS 官方价格页：<https://www.alibabacloud.com/en/product/ecs-pricing-list/en?_p_lc=1>。本次读取其公开价格数据 `priceInfoVersion 2.0.434` 的东京 `ap-northeast-1` 行；实例、盘、带宽分项计费。
- 阿里云共享型 / 企业级 CPU 调度定义：<https://www.alibabacloud.com/help/en/ecs/user-guide/shared-instance-families>、<https://www.alibabacloud.com/help/en/ecs/instance-types-and-specifications-faqs>。
