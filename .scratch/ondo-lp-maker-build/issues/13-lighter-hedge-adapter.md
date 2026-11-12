# 13: Lighter 对冲适配层

**What to build:** Lighter Core（SNDK，market 139）实现契约中"IOC + 查成交 + 查仓位"部分，供对冲执行器在实盘使用。依据规格 3.3。

- 底层复用 `LighterVenue.send_taker`、`AccountOrdersFeed`、持仓查询与 `load_market`/`px_round`；不复用 `Engine` 双腿路径与"总是采用链上值"的对账。
- 精度元数据：`size_decimals` 4、`min_base_amount` 0.0035、`min_quote_amount` $10。
- 盘口与账户推送断开可被风控感知（供 06 的 5 s 规则）。

**Blocked by:** 02

**Status:** ready-for-agent

- [ ] 用录制的 Lighter 响应测试 IOC 成交、部分成交、超时三种结果映射
- [ ] 对冲执行器可在模拟 Lighter 与真实 Lighter 适配层间切换，核心不改
- [ ] 不发真实单（真实最小单在 16）
