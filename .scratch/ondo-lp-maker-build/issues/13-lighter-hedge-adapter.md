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

## 遗留项补齐与实网核验修正（2026-11-20）

- **实网只读核验发现并修复的 3 项严重缺陷**：
  1. **`fetch_fills()`（`/api/v1/trades`）游标与分页方向**：实网验证 `sort_dir=asc` 返回 400 `20001 invalid param`，且 `sort_dir=desc` 传 `from=<start_ms>` 只返回早于 `<start_ms>` 的旧成交，导致开盘后新成交被漏拉。现已移除 `from`，改用 `sort_dir=desc` 按页向下扫至 `ts_ms < start` 即停并反转为时间升序返回（超出 20 页上限仍未到达 `start` 时抛 `VenueError` 而不推进游标漏单）；同步修正 `ask_client_id_str`/`bid_client_id_str == "0"` 时退回 `fill_id`（避免落成 `"0"`）、省略 0 手续费字段兼容，以及 `type == "liquidation"` 触发强平标志。
  2. **`cancel_all()` 时间戳参数被 Go 签名器拒绝**：本地直调 Lighter Go 签名器核实 `CANCEL_ALL_TIF_IMMEDIATE` 要求 `timestamp_ms=0`（传毫秒时间戳会直接报 `CancelAllTime should be nil`）。已改为传 `0`，并为 `cancel()`/`cancel_all()` 补齐未初始化签名器保护、已终态短路跳过撤单、异常处理及 Go 签名器锁定单测。
  3. **断线计时 `down_since` 被反复重置与漏记**：`AccountOrdersFeed.run()` 与 `LighterBookFeed.run()` 原来每次重连失败/外层循环都覆盖 `down_since = time.time()`，导致无法触发 06 的 5 s 断开阈值；且 `LighterBookFeed` 在正常断流与 diff-nonce gap 重订阅期间未标断开。现改为 `_mark_down()` 保留最早断线时刻直至重新订阅成功/拿到快照，并在正常断开和 diff gap 时立即置位。
- **补齐原未做与契约项**：
  - **强平通知流**：`AccountOrdersFeed` 在连接后同时订阅私有频道 `notification/{account_index}`，`update/notification` 收到 `kind == "liquidation"` 立即置 `liquidating=True` 并唤醒主循环；`subscribed/notification` 历史快照仅当通知时间戳 `>= _started_at` 才触发（防历史未确认强平误停新进程）；同步识别订单更新中的 `canceled-liquidation`。
  - **429 与错误边界**：`LighterHedgeVenue` 的 REST 查询（含 code `23000` / HTTP 429 / `Too Many Requests`）、`_account()`/`position()`/`margin_ratio()`、`cancel()`/`cancel_all()` 及 `LighterVenue.send_taker()` 统一映射 `RateLimited` / `RATE_LIMITED` 与 `VenueError`；`RateLimitedVenue._call()` 新增在非重试 `place()` 返回 `RATE_LIMITED` 时同样触发整所暂停与日志。
  - **真实底层路径集成测试与公开夹具**：新增只读公开录制夹具 `tests/fixtures/lighter-orderbook-sndk-2026-11-20.json` 与 `tests/fixtures/lighter-trades-sample-2026-11-20.json`（经官方 SDK `Trade.from_dict()` 校验）；用真实 `LighterVenue.send_taker` + `AccountOrdersFeed`（仅注入假 `signer.create_order`，不发真实单）+ `Order.from_dict()` 校验的订单结构测通 IOC 成交 / 部分成交 / 超时转查单三条映射。
  - **资源释放与配置/类型清理**：`LighterHedgeVenue` 新增 `close()` 与 `from_env(..., env=...)` 严格校验，`live_gate._live` 在 `try...finally` 中关闭；`maker.example.yaml` 补注 Lighter Standard（60/min）与 Plus（24k 权重/min）限频说明；修复 `entropy_arb/venue_lighter.py` 与 `entropy_arb/maker/venue_lighter.py` 全部 `mypy` 报错。
- **仍阻塞 / 实网状况（需人工处理，勾选 1 保持未勾）**：
  - **主网与 RH 凭据已隔离，主网认证只读通过**：2026-11-20 排查发现原报错 `no api key returned for index 4` 系代码把 RH 凭据（`LIGHTER_ACCOUNT_INDEX=47768`）拿去连主网所致；已在 `entropy_arb/config.py` 新增 `LIGHTER_ENV_KEYS` 并改造 `LighterHedgeVenue.from_env()` 与 `load_config()`，主网（`lighter`）强制读取 `LIGHTER_MAIN_ACCOUNT_INDEX` / `LIGHTER_MAIN_KEY_INDEX` / `LIGHTER_MAIN_API_PRIVATE_KEY`，RH（`lighter-rh`）读取 `LIGHTER_*` 且绝不跨链回退。已用主网 `LIGHTER_MAIN_*` 只读验证 `init_signer()`、`/api/v1/account`、`/api/v1/accountOrders`、`/api/v1/trades`、`/api/v1/liquidations` 全返回 200 OK，并录制空结果夹具 `tests/fixtures/lighter-account-orders-empty-2026-11-20.json` 与 `tests/fixtures/lighter-account-trades-empty-2026-11-20.json`。
  - **缺真实历史成交/订单样本**：主网账户历史订单与成交均为空（且尚未对活跃市场下单），尚无真实的已成交 / 部分成交 / 超时私有 `accountOrders` 响应样本，故勾选 1 保持未勾，仍待在活跃市场下小额实单后补录。
  - **SNDK 永续当前 `inactive`**：2026-11-20 只读查询显示主网 `SNDK`（`market_id=139`）与 RH `SNDK` 永续（`market_id=32`）均为 `status="inactive"`（仅 RH `SNDK/USDG` 现货为 `active`），主网最近公有成交为 `market-settlement`（`timestamp=1795035751113`），`load_market()` 按设计拒绝加载；实盘前需人工核实 Lighter 上 SNDK 市场状态及是否更换对冲标的。
