# 12: Ondo 适配层（沙盒）

**What to build:** Ondo Perps 实现场所适配层契约，核心不改一行即可从模拟场所切到 Ondo 沙盒跑通 01 的最小路径。依据规格第 2 节、3.1、3.3。

- REST + API Key（HMAC）：post-only GTC 与 reduce-only IOC 下单、按 ID 撤单 / 全撤、按 `clientOrderId` 查单、按游标拉成交、查仓位与保证金。无改单接口，不提供改单能力。
- 结果映射：400 `post_only_has_match` → post-only 被拒；`account_in_liquidation` 可识别；超时 → 结果不明。
- WS：盘口（`OrderBook` 新增 `apply_ondo`）与私有订单/成交推送；断线不补发，WS 只作提早触发。
- 元数据：精度 0.001、最小名义额 $10，统一为每市场一份。
- 死人开关心跳（间隔 5 s / 超时 15 s）。
- 公开 `/v1/markets` 读 `impactPriceQuoteSize` 供 `ahead_depth_min`。

**Blocked by:** 01

**Status:** done

- [ ] 沙盒：挂一张 post-only、撤单、全撤，回执与查询一致（用户决定跳过，归入小额实盘）
- [ ] 沙盒：故意交叉的 post-only 返回被拒结果而非异常（用户决定跳过，归入小额实盘）
- [ ] 沙盒：成交按游标拉取、按 fill id 去重入账（用户决定跳过，归入小额实盘）
- [x] `apply_ondo` 有单测；签名有单测
- [ ] 沙盒跑通 01 的最小路径（用户决定跳过，归入小额实盘）

## 实现备注（2026-11-13）

- `entropy_arb/maker/venue_ondo.py`：`OndoRest`（HMAC REST，含 `POST /v1/perps/orders`、按 `client:` 撤单、按市场全撤、按 `clientOrderId` 查单、按游标/时间拉成交、仓位、保证金余额）；`OndoVenue` 实现场所契约（post-only GTC / IOC、`post_only_has_match` → `REJECTED_POST_ONLY`、超时 → `UNKNOWN`、429 → `RATE_LIMITED`、`account_in_liquidation` → 标记强平）；`OndoWS` 负责 login / 订阅 `depthBooksPerps`、`fillsPerps`、`ordersPerps`、死人开关、5 s 心跳与断线重连。
- 成交游标：新账本第一次拉取直接种子为 `ts:当前毫秒-1000`，不导入账户历史成交（否则会被严格启动对账拒绝）；之后用 `startTime` + API `nextCursor` 逐页拉完再推进到 `ts:最大成交毫秒-1000`，重叠靠账本 fill id 去重。响应/字段形状取自官方 `rest-spec.json`（`success`/`result`/`pageInfo`、`filledSize`、`netQuantity`、`underLiquidation`），错误判断放宽为 `success is False` 或存在 `error_code`。
- 元数据从 `/v1/markets` 的 `baseIncrement` / `quoteIncrement` / `impactPriceQuoteSize` 读取；`MarketMeta` 最小名义额 $10。签名与官方 payload 一致（单测固定向量）。
- 测试：`tests/test_maker_ondo.py` 覆盖签名、post-only 拒单、超时不明、429、查单映射、撤单已终态、成交映射/游标、仓位/保证金、市场元数据、WS 盘口/成交消息；`tests/test_book.py` 增加 `apply_ondo` 快照替换。
- **2026-11-14 用户决定**：沙盒五项验收先跳过，待小额实盘（工单 16/17）验证；生产 key 未被用于任何下单，也没有用生产 key 跑沙盒单。以下沙盒排查记录保留。
- **沙盒验收状态**：尝试用现有 `ONDO_API_KEY_ID` / `ONDO_API_SECRET` 跑沙盒，沙盒返回 `api_key_not_found`；同一组 key 对生产 `/v1/perps/balance` 只读请求成功，说明这是**生产 key**，不能用于沙盒（也不应用生产 key 下沙盒单）。因此五项沙盒验收仍未完成。
- 适配器现在优先读取 `ONDO_SANDBOX_API_KEY_ID` / `ONDO_SANDBOX_API_SECRET`（再退回 `ONDO_API_*`），并在 `.env.example` 中把沙盒/生产 key 分开，避免把生产 key 误发到沙盒。设置沙盒专用 key 后运行：
  `pytest tests/test_maker_ondo.py -k sandbox -q`
  （若把沙盒 key 放在 `ONDO_API_*`，需同时把 `ONDO_BASE_URL` 设为沙盒地址，测试才会运行。）
- 订单状态：`open`/`pending`/`untriggered` → OPEN，`fullyfilled` → FILLED，`canceled` → CANCELED，`rejected`/`expired`/未知终态 → REJECTED（避免该侧永久停在“挂着”）；空 200 视为查不到（None）。WS 订单推送现在经 `apply_orders` 消费（实时性触发，不替代成交），断线后 backoff 期间 `disconnected_at` 保持断开。
- 未做：实盘入口接线（与 13 一起）未做；`start_tasks` 未加入 `Venue` Protocol（仅适配器提供给实盘入口）；`delayed` 下单路径、`must_use_delayed_path` 映射未实现；生产 URL 需显式覆盖 `ONDO_BASE_URL` / `ONDO_WS_URL`；`ahead_depth_usd` 已暴露，但 `maker.example.yaml` 的 `ahead_depth_min_usd` 尚未自动接入。
- 实盘入口：已由 `entropy_arb/maker/runner.py` 接线（2026-11-14，见工单 17）。

## 遗留项补齐（2026-11-19）

- **`ahead_depth_usd` 自动接入**：`MarketMeta` 新增 `impact_quote_size`（默认 0.0），`OndoVenue.load()` 将 `/v1/markets` 的 `impactPriceQuoteSize` 写入 `MarketMeta`；`strategy.effective_ahead_depth()` 统一计算 `max(cfg.ahead_depth_min_usd, meta.impact_quote_size)`（配置填 0 时直接跟随场所，回放/模拟零改动）；`runner.run_process()` 在两侧皆 ≤ 0 时拒绝启动（退出码 3 + `[preflight]` 告警）。
- **生产 / 沙盒 URL 与凭据切换**：`venue_ondo` 新增 `PROD_BASE` / `PROD_WS`；`OndoCredentials.from_env(..., sandbox=None|True|False)` 与 `OndoVenue.from_env(..., sandbox=...)` 严格隔离沙盒与生产凭据（`sandbox=False` 拒绝含 `"sandbox"` 的 URL，`sandbox=True` 拒绝非沙盒 URL），未设 WS URL 时自动按 `base_url` 推导并拦截 REST/WS 环境混用；`runner.py` 显式传入 `sandbox=False`（默认生产），`live_gate.py` 显式传入 `sandbox=True`，`rewards.py` 优先按生产模式委托 `OndoCredentials.from_env`。
- **`start_tasks` 加入 `Venue` Protocol**：`Venue.start_tasks(stop, notify=None) -> List[asyncio.Task]` 纳入统一契约（并移除多余的 `start_venue_tasks` 包装，调用方直接调 `venue.start_tasks`）；`SimVenue` 返回 `[]`，`RateLimitedVenue` 直接委托 `inner.start_tasks`；`live_gate.ondo_sandbox` 改为按 `bool(tasks)` 判定实盘/干跑（避免干跑误判）。
- **`must_use_delayed_path` 与强平映射**：核实官方 `rest-spec.json`，Ondo 仅在 Spot 提供 `/v1/spot/orders/delayed` 与 `/v1/spot/orders/batch/delayed`，Perps 并无 `/delayed` 端点（不臆造未文档化路径）；`OndoRest` 新增 `DelayedPathRequired(OndoError)` 显式映射 `must_use_delayed_path`，补齐 `account_in_liquidation` → `LiquidationError` + `in_liquidation()` 单测，并顺手消除 `book.py` / `venue_ondo.py` 两处 mypy 类型报错。
- **验证**：`mypy` 对本次触及的 9 个模块（`book.py`、`venue.py`、`venue_ondo.py`、`ratelimit.py`、`sim.py`、`strategy.py`、`runner.py`、`live_gate.py`、`rewards.py`）0 errors；`.venv/bin/pytest --ignore=tests/test_dashboard.py -q` 通过 314 passed, 1 skipped（沙盒实测按原用户决定跳过）, 19 subtests passed。
