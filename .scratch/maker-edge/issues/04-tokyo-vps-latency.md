# 东京/亚洲 VPS 直连实测 lighter 与 arcus 的 RTT 和抖动

Type: HITL
Status: open
Blocked by: 02

## Question

在预算内租 2–3 个候选机房（如 AWS ap-northeast-1、东京 VPS 商），不经代理，测 lighter（REST 与 ws）和 arcus（ws 下单与撤单通道）的 RTT p50/p99、抖动、推送 recv−srv 延迟，以及时钟偏差（chrony）。产出机房选择、月成本与原始数据。之后所有毫秒级结论都以选定机房为准；本机数据只能作背景。

需用户：批准预算、开机器、放 API 密钥（只读密钥先行）。

## Comments

- 2026-12-09 用户批准 ≤ $50/月；机房选项与价格见 [`assets/04-vps-options.md`](../assets/04-vps-options.md)。

## Answer
