# 12: Ondo 适配层（沙盒）

**What to build:** Ondo Perps 实现场所适配层契约，核心不改一行即可从模拟场所切到 Ondo 沙盒跑通 01 的最小路径。依据规格第 2 节、3.1、3.3。

- REST + API Key（HMAC）：post-only GTC 与 reduce-only IOC 下单、按 ID 撤单 / 全撤、按 `clientOrderId` 查单、按游标拉成交、查仓位与保证金。无改单接口，不提供改单能力。
- 结果映射：400 `post_only_has_match` → post-only 被拒；`account_in_liquidation` 可识别；超时 → 结果不明。
- WS：盘口（`OrderBook` 新增 `apply_ondo`）与私有订单/成交推送；断线不补发，WS 只作提早触发。
- 元数据：精度 0.001、最小名义额 $10，统一为每市场一份。
- 死人开关心跳（间隔 5 s / 超时 15 s）。
- 公开 `/v1/markets` 读 `impactPriceQuoteSize` 供 `ahead_depth_min`。

**Blocked by:** 01

**Status:** ready-for-agent

- [ ] 沙盒：挂一张 post-only、撤单、全撤，回执与查询一致
- [ ] 沙盒：故意交叉的 post-only 返回被拒结果而非异常
- [ ] 沙盒：成交按游标拉取、按 fill id 去重入账
- [ ] `apply_ondo` 有单测；签名有单测
- [ ] 沙盒跑通 01 的最小路径
