# 05: RH 对冲器定案改造（LOST 先对账）

**What to build:** 让对冲器满足 06 票「先查后定、不盲发」，并接上 RH 的独立环境配置。

- IOC 判为 LOST 后，先强制对 RH 做一次仓位对账，差额写成对账调整事件，之后才允许按新差额发单。
- 部分成交或未成交不追价：等下一次盘口更新后按新差额与新价格边界重发。
- 复用 `venue_lighter.py`，配置 RH 的 base URL、chain ID、独立密钥；限频按 Standard 档 60 笔/分钟。
- 对冲目标 = −Arcus 基础量 × `m_A/m_L`；不一律强制 reduce-only，按真实仓位决定。

**Blocked by:** 01, 02

**Status:** done

- [x] LOST 后不发单，直到对账事件落账（测试断言）
- [x] 对账调整事件可追溯（来源、时间、差额）
- [x] 部分成交按新差额重发，不重复对冲
- [x] 限频预算不被单笔对冲链突破
- [x] 现有 Lighter 测试保持不变

## 实现备注（2026-11-25）

- [hedge.py](../../../entropy_arb/maker/hedge.py)：`reconcile_on_lost=True` 时 LOST IOC 进入 `_lost_reconcile_coid`，`has_unknown` 保持为真；查 RH `position()` 成功后写 `reconcile_adjust`（`source=hedge_lost`、`coid`、`ts`、`deviation`、`booked`、`venue_position`），之后才按新差额发单；查询失败（限频/场所错误）则本轮不发单。`dynamic_reduce_only=True` 时仅在严格减仓且不穿零时设 reduce-only。
- [core.py](../../../entropy_arb/maker/core.py)：SPY（`reduce_only_mode`）开启上述两项，RH 未知窗用 `hedge.unknown_settle_sec`；周期对账事件补 `source=periodic_reconcile` 与 `deviation`。Ondo 默认均为关闭，行为不变。
- [venue_lighter.py](../../../entropy_arb/maker/venue_lighter.py)：`from_rh_env` 与 `from_env(base_url/ws_url/chain_id/orders_per_min)`；RH 可用 `LIGHTER_RH_BASE_URL` / `LIGHTER_RH_WS_URL` / `LIGHTER_RH_CHAIN_ID` 覆盖（空白值视为未设），默认 60 笔/分。
- [config.py](../../../entropy_arb/maker/config.py) / [spy-maker.example.yaml](../../../spy-maker.example.yaml)：新增 `rate_limit.{arcus_per_sec,rh_per_sec,pause_sec}` 与 `hedge.unknown_settle_sec` 并校验。SPY 实盘 runner 尚未接线 `RateLimitedVenue`（现有 runner 仅 Ondo），目前无票明确负责，须在 10 沙盒票前补上。
- 测试 [test_spy_hedge.py](../../../tests/test_spy_hedge.py)：LOST 先对账（零成交/隐藏成交）、部分成交不追价、动态 reduce-only 双向对称、RH 环境与覆盖、单链限频预算、Core 接线。
- 结果：`pytest tests/test_spy_*.py tests/test_venue_contract.py tests/test_maker_*.py -q` 355 passed, 1 skipped；`pytest -q` 434 passed, 1 skipped；`mypy entropy_arb/maker` 0 errors。
