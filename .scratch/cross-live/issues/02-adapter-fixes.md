# 02: 共享场所适配器两处缺陷

**What to build:** 修 `entropy_arb/maker/` 下两处 SPY maker 也受影响的缺陷，修在共享代码一次：
1. `venue_lighter.py` `place()` 丢弃 `send_taker` 返回的 `avg_px`（`vl:199-206`）：保留并通过 `query_order` / 新增字段暴露给调用方。
2. `venue_arcus.py` ws 断线只记 `_down_since`，盘口不清、`ready` 仍为 True（`va:1137`），`degraded` 帧被忽略（`va:1241`）：断线清盘口或置不可用，`degraded` 视为陈旧。

**Blocked by:** None (can start immediately)

**Status:** todo

- [ ] lighter IOC 返回成交均价，单测覆盖全成 / 部分 / 未成
- [ ] arcus 断线与 `degraded` 后 `book().is_fresh()` 为假或盘口为空，重连后恢复；单测覆盖
- [ ] SPY maker 现有测试全过（`scripts/check.sh`）
