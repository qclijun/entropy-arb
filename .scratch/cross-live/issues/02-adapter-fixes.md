# 02: 共享场所适配器两处缺陷

**What to build:** 修 `entropy_arb/maker/` 下两处 SPY maker 也受影响的缺陷，修在共享代码一次：
1. `venue_lighter.py` `place()` 丢弃 `send_taker` 返回的 `avg_px`（`vl:199-206`）：保留并通过 `query_order` / 新增字段暴露给调用方。
2. `venue_arcus.py` ws 断线只记 `_down_since`，盘口不清、`ready` 仍为 True（`va:1137`），`degraded` 帧被忽略（`va:1241`）：断线清盘口或置不可用，`degraded` 视为陈旧。

**Blocked by:** None (can start immediately)

**Status:** done

- [x] lighter IOC 返回成交均价，单测覆盖全成 / 部分 / 未成
- [x] arcus 断线与 `degraded` 后 `book().is_fresh()` 为假或盘口为空，重连后恢复；单测覆盖
- [x] SPY maker 现有测试全过（`scripts/check.sh`）

## Implementation Notes

- `entropy_arb/maker/venue.py`：`OrderStatus` 末尾新增 `avg_px: Optional[float] = None`（有默认值，位置构造的既有调用方不受影响）。
- `entropy_arb/maker/venue_lighter.py`：`place()` 保留 `send_taker` 的 `avg_px`（成交量为 0 时为 None）；REST 解析（超时后 `query_order` 走 `accountOrders`）用 `filled_quote_amount / filled_base_amount` 算均价。
- `entropy_arb/maker/venue_arcus.py`：`ArcusWS` 新增 `on_degraded` 回调，`l2Orderbook` degraded 时调用；`ArcusVenue._book_degraded` 清盘口并只接受重订阅的 `subscribed` 快照重建（期间的 `channel_data` 推送忽略，code review 发现的缺陷）；`_set_down(ts)` 在断线时清盘口，重连后的快照恢复。
- 测试：`tests/test_maker_lighter_hedge.py` 全成 / 部分 / 未成 / REST 解析四种均价；`tests/test_spy_venue_arcus.py` 新增经真实 `ArcusWS.run` 接线（打桩 `connect`）的 连接→盘口→degraded→推送不恢复→快照恢复→断线→重连恢复 场景（含 1 s 真实重连退避）。
- `scripts/check.sh`：620 passed, 1 skipped，mypy 44 files 无错。

### 变异证明（逐条打红后还原）

| 变异 | 位置 | 失败 |
| --- | --- | --- |
| M1 place 丢弃均价（全成） | `entropy_arb/maker/venue_lighter.py:206` 改为 `None` | `test_maker_lighter_hedge.py:140` `('filled', 1.0, None) == ('filled', 1.0, 1000.0)` |
| M1b 同上（部分成交） | 同上 | `test_maker_lighter_hedge.py:149` `('canceled', 0.25, None) == (…, 1000.05)` |
| M2 未成交仍报均价 | `venue_lighter.py:206` 改为 `float(avg) if avg is not None` | `test_maker_lighter_hedge.py:158` `(…, 0.0, 0.0) == (…, 0.0, None)` |
| M3 REST 不算均价 | `venue_lighter.py:421` 改为 `None` | `test_maker_lighter_hedge.py:168` |
| M4 degraded 不清盘口 | `venue_arcus.py:1144` 删 `self._book.clear()` | `test_spy_venue_arcus.py:453` `assert (not True)` |
| M5 degraded 后推送即恢复 | `venue_arcus.py:1017` 跳过 `subscribed` 判断 | `test_spy_venue_arcus.py:457` `assert not True` |
| M6 断线不清盘口 | `venue_arcus.py:1149` 不清 | `test_spy_venue_arcus.py:465` `assert (not True)` |
| M7 WS 不回调 degraded | `venue_arcus.py:1255` 不调用 `on_degraded` | `test_spy_venue_arcus.py:453` |
| M8 连上后不复位断线状态 | `venue_arcus.py:1185` 删 `self.on_state(None)` | `test_spy_venue_arcus.py:448` `1794000000.0 is None` |
| M9 断线后不再重连 | `venue_arcus.py:1203` 改为恒 `break` | `test_spy_venue_arcus.py:472` `IndexError`（无第二条连接） |

### 对 SPY maker 的行为变化

- arcus WS 断线或 degraded 时盘口立即清空 → `strategy.decide` 判 `book_stale` → 撤全部报价，重连 / 新快照后再报。此前报价会撑到 `t_stale_book_sec`（实盘 5s）。短暂掉线会多一次撤 / 挂，奖励在线时长略降。这是本票要求（断线清盘口），SPY 使用方需知晓。

## Comments

- code review（Standards）判断项未改：lighter 均价两处写法（`place` 用返回的 `avg_px`、REST 用 quote/base）与基础层 `entropy_arb/venue_lighter.py:151` 的同类计算未合并；`_ScriptedWs` 与 lighter 测试里的假 WS 形状相近。
