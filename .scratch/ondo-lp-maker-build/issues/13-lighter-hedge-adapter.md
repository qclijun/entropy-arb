# 13: Lighter 对冲适配层

**What to build:** Lighter Core（SNDK，market 139）实现契约中"IOC + 查成交 + 查仓位"部分，供对冲执行器在实盘使用。依据规格 3.3。

- 底层复用 `LighterVenue.send_taker`、`AccountOrdersFeed`、持仓查询与 `load_market`/`px_round`；不复用 `Engine` 双腿路径与"总是采用链上值"的对账。
- 精度元数据：`size_decimals` 4、`min_base_amount` 0.0035、`min_quote_amount` $10。
- 盘口与账户推送断开可被风控感知（供 06 的 5 s 规则）。

**Blocked by:** 02

**Status:** ready-for-human

- [ ] 用录制的 Lighter 响应测试 IOC 成交、部分成交、超时三种结果映射（暂用官方 schema + 模拟 `send_taker`；只读录制被无效 API key 阻塞，待 16）
- [x] 对冲执行器可在模拟 Lighter 与真实 Lighter 适配层间切换，核心不改
- [x] 不发真实单（测试注入 fake `send_taker`；真实最小单在 16）

## 实现备注（2026-11-13）

- 新增 `entropy_arb/maker/venue_lighter.py`：`LighterHedgeVenue` 包装现有 `LighterVenue`，实现 maker 核心场所契约的 IOC / 查单 / 拉成交 / 仓位 / 保证金 / 断线部分。
- `place()` 复用 `LighterVenue.send_taker`（新增可选 `client_order_index`，把核心的字符串 `coid` 映射到 Lighter 的整数 `coi`）；`filled` → FILLED，部分成交/`canceled-*` → CANCELED + 实际 `filled_base`，超时/未确认 → UNKNOWN，429 → RATE_LIMITED，交易拒绝抛 `VenueError`。
- `query_order()` 先查进程内终态缓存；未决时用 auth token 调 `/api/v1/accountOrders?client_order_indexes=<coi>`，按 `filled_base_amount` 映射。
- `fetch_fills()` 用 auth token 调 `/api/v1/trades`（`market_id=139`、`account_index`、`sort_by=timestamp`、`from` 毫秒、`limit=100`），按 ask/bid 所属账户判定 side，`trade_id_str` 为 fill id，`usd_amount × fee_rate/1e6` 计手续费；时间戳游标 `ts:<max-1ms>`，分页走 `next_cursor`，重叠由账本 fill id 去重；新账本首次种子为当前时间，不导入历史成交。
- `meta()` 从 `load_market()` 读 size_decimals / price_decimals / min_base / min_quote；SNDK 为 0.0001 / 0.01 / 0.0035 / $10。
- `position()` 复用 `LighterVenue.fetch_position`；`margin_ratio()` 用 `1 - available_balance / total_asset_value`（近似口径，Lighter 未直接给 usedMargin 时）。
- 断线：`LighterBookFeed` / `AccountOrdersFeed` 增加 `down_since`，连接建立到快照/订阅成功前及重连 backoff 期间保持“断开”；`LighterHedgeVenue.disconnected_at()` 取两者最早时间，供 06 的 5 s 规则。
- 测试：`tests/test_maker_lighter_hedge.py` 覆盖精度元数据、filled/partial/timeout 映射、429、成交分页/手续费/方向、仓位/保证金、断线合并，以及同一个 `Hedger` 在 `LighterHedgeVenue` 与 `SimVenue` 之间切换。
- 评审修正：`coi` 改用 `base._next_coi()` 与旧路径共用同一计数器；成交里的 `client_id_str` 通过 `coi → coid` 映射回核心 coid；`margin_ratio()` 在权益 ≤0/读不到时返回 1.0（不再伪装健康）；`place()`/`query_order()` 识别 `liquidation` 并置 `in_liquidation=True`。
- **录制响应阻塞**：尝试用现有 Lighter 凭据只读请求 `/api/v1/accountActiveOrders`、`/api/v1/accountInactiveOrders`、`/api/v1/trades`，SDK 报 `no api key returned for index 4`，三条请求均 401/`20013 invalid auth: couldnt find account`。未保存任何生产响应、未下单。待 16 使用有效的 Lighter API key 录制后，把真实 `accountOrders`/`trades` 响应放进 `tests/fixtures/` 并重跑这两个映射测试。
- 未做：`in_liquidation()` 的强平公告流未接入（仅识别拒单/状态文本）；`cancel`/`cancel_all` 已实现但未测试；实盘入口（与 12 一起）未接线；真实最小单验证归 16。
- 实盘入口：`LighterHedgeVenue.from_env()` + `entropy_arb/maker/runner.py` 已接线（2026-11-14，见工单 17）。
