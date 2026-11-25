# 03: SPY 策略、仅减仓门禁与核心配置化

**What to build:** SPY 策略完整规则与对现有核心的向后兼容扩展。规则依据 05/07 票，边界依据 08 票。

- `strategy_spy.py`：拆每侧挂单的开仓量与平仓量；05 票四笔口径的磨损试算；两侧分别做预算预留；仅减仓级别只返回平仓量；不依赖 Arcus reduce-only 标志。
- `risk.py` 新增 `REDUCE_ONLY`：撤开仓部分、保留可核实减仓挂单；对冲与减仓不拦。
- 核心配置化（Ondo 默认值不变）：经济乘数 `m_A/m_L`、分场所对账容差、预算期间（台北日 + 活动累计）、时间窗口类型（周末窗口 / 加成窗口）、动作优先级。
- 日额度耗尽次日自动恢复；活动额度耗尽进 L2 并停用策略；HALT 不拦人工全撤。

**Blocked by:** 02

**Status:** done

- [x] Ondo 现有测试全绿，行为无变化；任何变化有单独举证
- [x] 仅减仓下只撤开仓量，对冲与减仓照常
- [x] 预算预留两侧分别计入，不按净额互抵
- [x] 日界与活动额度的恢复路径可测
- [x] 磨损超限只停新增开仓，已发生敞口照常对冲

## 实现备注（2026-11-25）

- **SPY 策略 (`entropy_arb/maker/strategy_spy.py`, `strategy.py`, `lifecycle.py`)**：
  - 实现双侧 `close_qty`（可核验减仓）+ `open_qty` 拆分与 `Quote(open_qty=..., is_reducing=...)`，仅减仓时只挂可核验 `close_qty`（`open_qty=0.0`），不依赖 Arcus `reduce_only` 标志（始终 `reduce_only=False`）。
  - 实现 4 笔成交保守开仓磨损估算 `estimate_opening_wear_usd`，必需费率/深度/`max_opening_wear_usd`/`max_batch_hold_sec`/非零仓位 `first_fill_ts`/Boost 时段任一缺失、无效或超限均拒绝新开仓，已发生敞口照常减仓与对冲。
  - 双侧开仓预算独立预留（`wear_buy + wear_sell <= min(daily_left, campaign_left)`），不按净额互抵；预算仅够一侧时仅保留磨损更低的一侧。
  - `Lifecycle` 支持混合订单链按 `open_filled` 跟踪已成交开仓量，部分成交并被门禁撤开仓后关闭未完开仓链直至批次退出。
- **风险门禁 (`entropy_arb/maker/risk.py`)**：
  - 级别表扩展为 `L0 < REDUCE_ONLY < L1 < L2 < L3 < HALT`。
  - 启用 `reduce_only_mode=True` 后接入 SPY 触发器：`vol`/`basis`/`weekly_loss` 触发 `REDUCE_ONLY`；总亏损达限、未知挂单/异常超阈值触发 `L2`（含 `_unknown_since` 跨 `LOST` 锁存直至 clean reconcile）；批次持仓超 `max_batch_hold_sec` 触发 `REDUCE_ONLY` + `hold_expired`，超时未平升级 `L3`。
- **Core 可配置化与边界模块 (`core.py`, `loss.py`, `window.py`, `venue.py`, `ratelimit.py`, `config.py`, `replay.py`, `spy-maker.example.yaml`)**：
  - 支持经济乘数 `passive_multiplier`/`hedge_multiplier`、两侧独立对账容差 `reconcile_tol`/`reconcile_tol_hedge`（严格 `< tol_hedge`）、`taipei_daily` 日界 + `campaign_id` 亏损与估值恢复、`BoostWindow`（DST/节假日/未核验 fail-closed，YAML 参数与已核验时段接线的完整配置落于工单 06）、7 级 `RateLimitedVenue` 优先级与绕过 `HALT` 的 `manual_cancel_all`，以及 `hold_expired` 下停止补挂 post-only 并由 taker IOC 卸载。
  - Ondo 默认参数（`reduce_only_mode=False`、`order_chain=False`、`loss_period="weekly"`、乘数 `1.0`）保持不变，`tests/test_maker_*.py` 全量未修改且通过。
- **验证与回归**：
  - 新增并更新 `tests/test_spy_strategy_gate.py`、`tests/test_spy_decide.py`、`tests/test_spy_config.py`、`tests/test_spy_replay.py`、`tests/test_spy_batch_view.py`。
  - `.venv/bin/pytest tests/test_spy_*.py tests/test_maker_*.py -q`：**316 passed, 1 skipped**；`mypy`（24 files）：0 errors；全量 `pytest -q`：**394 passed, 1 skipped, 19 subtests passed**（仅既有 `tests/test_dashboard.py::test_renders_key_numbers` 因 80 列非 TTY 截断失败）。
