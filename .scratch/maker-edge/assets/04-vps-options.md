# 04 机房选项与价格（2026-12-09 查询）

来源：AWS 价格计算器数据（`b0.p.awsstatic.com/.../Asia Pacific (Tokyo)/Linux`）、Lightsail 定价页、Vultr 公开 API `/v2/plans`（东京 = nrt）、Linode 公开 API `/v4/linode/types`。

| 选项 | 配置 | 月价 | 备注 |
|---|---|---|---|
| AWS EC2 t4g.small | 2 vCPU (ARM)、2 GiB | $15.8 | 突发型 CPU；lighter SDK 有 linux-arm64 签名库 |
| AWS EC2 t3.small | 2 vCPU、2 GiB | $19.9 | 突发型 |
| AWS EC2 t4g.medium | 2 vCPU (ARM)、4 GiB | $31.5 | 突发型 |
| AWS EC2 t3.medium | 2 vCPU、4 GiB | $39.7 | 突发型 |
| AWS EC2 c7g.large / c7i.large | 2 vCPU、4 GiB | $66.4 / $82.0 | 非突发，适合实盘；超出 $50 预算 |
| AWS Lightsail | 2 vCPU、2 GB、60 GB、3 TB 流量 / 2 vCPU、4 GB、80 GB、4 TB 流量 | $12 / $24 | 含公网 IPv4；突发型；可用区只能选名字（1a/1c/1d），**不保证对应 apne1-az4** |
| Vultr 东京 vhf-2c-2gb / vc2-2c-4gb | 2 vCPU、2 GB、80 GB / 2 vCPU、4 GB、80 GB，3 TB 流量 | $18 / $20 | 不在 AWS 内网 |
| Linode 东京 g6-standard-2 / g6-dedicated-2 | 2 vCPU、4 GB（共享 / 独占） | $24 / $36 | 不在 AWS 内网 |

EC2 另外收费：公网 IPv4 每小时 $0.005（约 $3.65/月）、EBS 盘与出网流量（东京出网 $0.114/GB，每月前 100 GB 免费，按 AWS 公布的规则计）。EBS 单价本次没有核实。

**选择逻辑**：lighter 原文写明机房在 AWS 东京 `apne1-az4`；arcus 原文只说「hosted in Asia」，前面有 Cloudflare。所以 04 先在两处各开一台，实测两所的 RTT 与抖动，再定常驻机器。
