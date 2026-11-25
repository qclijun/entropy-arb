# 执行图交接

图：`spy-maker-hedge-build`（13 票）。终点：用真实小额资金跑通一次机制验证批次。

## 已关

- 08 合约准入补证（research）：证据在 `assets/admission-backfill-2026-11-15.md`。乘数两端为 1；公司行动机制相反（Arcus 20:05 NY 改数量与开仓价；Lighter delist + 按 mark 结算、时点不预告）；Arcus 股息不付现金；RH 的 SPY 无价格带；funding 端点单位未文档化。剩余 U1、U4–U11 列在票内。
- 2026-11-24 决策图 12（公司行动窗口）已关，门禁实现出新票 13（阻塞于 01、03、05），并加入 07 回放门的前置与故障场景。
- 2026-11-24 09 账户只读核验已关：两所签名就绪；资金未到位（Arcus 0、RH 9.98 USDG）；RH chain ID、活动资格、Arcus 折扣是否适用转 10。

- 2026-11-25 决策图 11（采样）已关：六项定值在 `spy-maker.params.yaml`；06 解锁。

- 2026-11-25 决策图 09（验收规格）已关：规格 `docs/strategies/spy-maker-hedge-spec.md`；决策图全部关闭，01 解锁。

- 2026-11-25 执行票 01–07、13 已关；07 回放门 42/42 项 PASS，参数报告已签字（`assets/replay-gate-2026-11-25.md`）。`unknown_window_sec` 与「5 min → L2」的口径待拍板（票内记录）。

## 前沿

- 10（沙盒与最小单）已解锁；开始前先给 Arcus index 0 入金。

## 下一步

1. 拍板 `unknown_window_sec`：提到 300 s 保住「结果不明 5 min → L2」，或删掉该触发。
2. 10（沙盒与最小单）：Arcus testnet 启动流程 + post-only 被拒 + dead-man + 批次退出；
   RH 实盘最小单 IOC、跨一次 funding、平仓，并用实测关闭 U1/U5/U7。

范围：只读与代码；账户核验、沙盒、机制验证三张人工票未动。
