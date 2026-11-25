# 10: 沙盒与最小单上线门（人工）

**What to build:** 在真实场所验证行为与模拟一致，是第三道门。

- Arcus 沙盒：启动流程（全撤 → 补拉成交 → 严格对账）、post-only 被拒、dead-man（停心跳后挂单被撤）、批次退出与按余量重挂。
- RH 实盘：最小单 IOC 开仓、持有跨过一次整点 funding、再平仓，确认 `send_taker`、回报路径、账本入账与残余容差。
- 实测关闭准入 U1（Arcus 1 单位 = 1 股）、U5（RH 记账资产）、U7（RH funding 单位与周期），见规格 8.1 第 3 条。

**Blocked by:** 04, 07, 08, 09

**Status:** todo

- [ ] 沙盒四项逐项通过并留日志
- [ ] $10 往返完成，账本与场所持仓一致
- [ ] 残余在容差内；差异有解释

## 实现备注

## Comments

- 2026-11-24（来自 [09](09-account-readonly-verify.md)）：开始前先给 Arcus index 0 入金；本票首笔签名交易顺带验证 RH chain ID 466324、Arcus 5% 折扣是否作用于 SPY 费表（看实收 taker 费），并记录两所活动资格。
