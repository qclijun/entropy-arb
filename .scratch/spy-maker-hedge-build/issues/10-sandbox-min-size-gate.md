# 10: 沙盒与最小单上线门（人工）

**What to build:** 在真实场所验证行为与模拟一致，是第三道门。

- Arcus 沙盒：启动流程（全撤 → 补拉成交 → 严格对账）、post-only 被拒、dead-man（停心跳后挂单被撤）、批次退出与按余量重挂。
- RH 实盘：最小单 IOC 开仓、持有跨过一次整点 funding、再平仓，确认 `send_taker`、回报路径、账本入账与残余容差。
- 实测关闭准入 U1（Arcus 1 单位 = 1 股）、U5（RH 记账资产）、U7（RH funding 单位与周期），见规格 8.1 第 3 条。

**Blocked by:** 04, 07, 08, 09

**Status:** done

- [x] 沙盒四项逐项通过并留日志
- [x] $10 往返完成，账本与场所持仓一致
- [x] 残余在容差内；差异有解释

## 实现备注（2026-11-27）

- **完整实证报告**：[`assets/live-gate-2026-11-27.md`](../assets/live-gate-2026-11-27.md)、[`assets/live-gate-rh-min.json`](../assets/live-gate-rh-min.json)、[`assets/live-gate-arcus-min.json`](../assets/live-gate-arcus-min.json)。
- **代码实现**：[`entropy_arb/maker/live_gate.py`](../../../entropy_arb/maker/live_gate.py) 新增 `rh_round_trip`（`--gate rh-min`）、`arcus_gate`（`--gate arcus-sandbox` / `arcus-min`，支持 `--include-dead-man` 与 `--max-funding-wait`）及 `require_arcus_testnet`，Ondo 路径（`ondo_sandbox`/`lighter_round_trip`/`test_maker_live_gate.py`）零改动；单测 [`tests/test_spy_live_gate.py`](../../../tests/test_spy_live_gate.py) 共 19 项（含无绕过 `t_min_rest_sec=60s` 单点检查与部分成交/错链/非 USDG 失败路径）。
- **实盘与准入收口**：
  - `rh-min`（account `47768`，`chain_id=466324`）**7/7 PASS**：`0.0146 @ 720.82` 开仓 → 跨 `2026-11-26T19:00:00Z` 整点 funding（`positionFunding.change="-0.000042"`, `rate="0.000004"`, `/api/v1/fundings` `"0.0004"`, `/api/v1/funding-rates` 下一期 `8x`）→ 重读实时 mid `721.385` 按 `721.37` 平仓，抵押精确 `9.981000 - 0.000043 + 0.008030 = 9.988987 USDG`，零残余；**U5 / U7 / chain_id 466324 关闭**。RH 积分端点 `/api/v1/livePoints/total` 可读（`200`, 当前 `0`）。
  - `arcus-min --include-dead-man`（因 testnet 无 key 且无测试金，按确认在主网 index `0` 以 `$5` 最小单跑全套四项）**7/7 PASS**：`startup` 全撤补拉严格对账、`post-only` 跨价拒单 `REJECTED_POST_ONLY`、撤单 `202` 终态后重挂与 IOC 开仓 `0.008 @ 720.83` → **U1 闭合**（`averageEntryPrice=720.83, markPx=720.90, notional=5.7672 == 0.008*720.9, uPnL=+0.000560`）与 **5% 折扣确认**（`feeDiscountPpm=50000`，SPY 自定义 225 ppm 实收 `213 ppm = 2.1300 bps`，配置仍保守按 `2.25 bps` 计提）→ 四条件批次退出归零 → `scheduleCancel` `22s` 超时自动撤单（保住 WS 不断）。Arcus `/v1/account/stats` 无积分字段，`boost_window.verified` 维持 `false`。
  - **口径与绕过**（见报告第 5 节）：`_arcus_spy_core` 为测试速度把 `t_min_rest_sec` 设 `0.0` 属**需求**（非真实 `60s` 去抖行为，由 `test_arcus_unbypassed_min_rest_blocks_early_reprice` 单点核验）；干跑与单腿门绕过 `RateLimitedVenue`/`BoostWindow`/`CorporateWatch`（已在 07/11 票单测与回放覆盖）；部分成交按余量重挂与 RH 残余阻断退出在单测用 `SimVenue` 严格验证。
- **变异打红证明（15/15 全部 RED 并立即还原）**：
  1. `live_gate.py:1075`（`_require_env_url` / `require_arcus_testnet` 跳过 URL 检查）→ `test_arcus_sandbox_refuses_mainnet_urls` `Failed: DID NOT RAISE SystemExit`
  2. `lifecycle.py:260`（`open_capped = open_want` 不按剩余量截断）→ `test_arcus_dry_run_verifies_remaining_qty_reprice_and_batch_exit` `assert 'FAIL' == 'PASS'`
  3. `live_gate.py:893`（`_finish_batch_exit` 跳过四条件退出检查）→ `test_arcus_batch_exit_fails_when_hedge_residual_blocks_four_cond_completion` `assert 'PASS' == 'FAIL'`
  4. `live_gate.py:935`（`_arcus_dead_man_check` 跳过 `OPEN` 拒判）→ `test_arcus_dead_man_does_not_disarm_timer_and_requires_cancel` `assert 'PASS' == 'FAIL'`
  5. `live_gate.py:927`（`_arcus_dead_man_check` 改 cancel 全部 task 连同 WS 一起杀掉）→ `test_arcus_dead_man_preserves_ws_stream_while_cancelling_deadman_only` FAIL
  6. `live_gate.py:748`（`_evaluate_u1_and_fee` 跳过 `notional/uPnL` 公式校验）→ `test_arcus_default_u1_fee_probe_parses_position_schema_and_catches_upnl_error` `assert 'PASS' == 'FAIL'`
  7. `live_gate.py:756`（`_evaluate_u1_and_fee` 跳过 `taker_notional <= 0` 保护）→ `test_u1_fee_probe_rejects_missing_taker_notional_and_rh_rejects_wrong_chain_id` `ZeroDivisionError`
  8. `live_gate.py:488`（`_evaluate_rh_funding` 跳过非 USDG 校验）→ `test_rh_funding_rejects_non_usdg_and_unaligned_timestamp` `assert 'PASS' == 'FAIL'`
  9. `live_gate.py:494`（`_evaluate_rh_funding` 跳过 `:00` 对齐校验）→ `test_rh_funding_rejects_non_usdg_and_unaligned_timestamp` `assert 'PASS' == 'FAIL'`
  10. `live_gate.py:497`（`_evaluate_rh_funding` 跳过 `3600s` 间隔校验）→ `test_rh_funding_rejects_collateral_mismatch_and_non_hourly_interval` `assert 'PASS' == 'FAIL'`
  11. `live_gate.py:506`（`_evaluate_rh_funding` 跳过 `col_delta == pf_change` 校验）→ `test_rh_funding_rejects_collateral_mismatch_and_non_hourly_interval` `assert 'PASS' == 'FAIL'`
  12. `live_gate.py:511`（`_evaluate_rh_funding` 跳过 `ledger.book_funding`）→ `test_rh_round_trip_verifies_hourly_funding_and_uses_fresh_close_price` `assert 0 == 1`
  13. `live_gate.py:599`（`rh_round_trip` 部分成交 `not fill_ok` 不早退）→ `test_rh_round_trip_aborts_on_partial_fill_and_flattens` `assert 'funding & u5/u7' not in seen`
  14. `live_gate.py:621`（`rh_round_trip` 平仓沿用旧 `open_px` 而非 `fresh_mid`）→ `test_rh_round_trip_verifies_hourly_funding_and_uses_fresh_close_price` FAIL
  15. `live_gate.py:582` / `645` / `1180`（`chain_id == 466324` 校验 / `ledger == venue` 校验 / `main` `--confirm-live` 门卫）→ 分别对应单测全红
- **双轴 `code-review`**：已按 Standards 与 Spec 两轴意见修正：`rh_round_trip` 部分成交立即平仓早退、校验 `chain_id == 466324`、校验 `col_delta == pf_change` 与 `3600s` 周期、dead-man 仅撤心跳任务保留 WS、`_evaluate_u1_and_fee` 拒绝空 `taker_notional`、`_flatten` 毫秒防重与共享 `_rh_acct_snap`/`_cancel_tasks`/`_spy_arcus_grid`/`_require_env_url` 去重，并补齐完整口径与变异证明文档。

## Comments

- 2026-11-24（来自 [09](09-account-readonly-verify.md)）：开始前先给 Arcus index 0 入金；本票首笔签名交易顺带验证 RH chain ID 466324、Arcus 5% 折扣是否作用于 SPY 费表（看实收 taker 费），并记录两所活动资格。
