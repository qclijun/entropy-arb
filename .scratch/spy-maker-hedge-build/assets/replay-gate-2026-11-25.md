# SPY 回放门结果（2026-11-25）

**总结：PASS**（42/42 项通过：39 个回放场景 + 3 项单点检查）

| 场景 | 时段 | 结果 | 问题 |
| --- | --- | --- | --- |
| fill_full_then_exit | rth | PASS |  |
| fill_partial_no_topup | rth | PASS |  |
| fill_duplicate_in_rest | rth | PASS |  |
| fill_out_of_order | rth | PASS |  |
| fill_backfill_before_anchor | rth | PASS |  |
| fill_flip_reverse | rth | PASS |  |
| fill_during_cancel_202 | rth | PASS |  |
| fill_race_at_hold_expiry | rth | PASS |  |
| fill_burst_rh_rate | rth | PASS |  |
| fault_stale_book | rth | PASS |  |
| fault_private_ws_down | rth | PASS |  |
| fault_post_only_reject | rth | PASS |  |
| fault_place_unknown | rth | PASS |  |
| fault_rh_ioc_lost | rth | PASS |  |
| fault_rh_rate_limited | rth | PASS |  |
| fault_reconcile_deviation | rth | PASS |  |
| fault_restart_mid_batch | rth | PASS |  |
| fault_admission_lost | rth | PASS |  |
| fault_sampled_param_empty | rth | PASS |  |
| corp_dividend_window_start | rth | PASS |  |
| corp_rh_settlement | rth | PASS |  |
| corp_rh_settlement_after_restart | rth | PASS |  |
| corp_arcus_split | rth | PASS |  |
| risk_unhedged_l2_then_l3 | rth | PASS |  |
| risk_reduce_only_budget | rth | PASS |  |
| risk_reduce_only_auto_recover | rth | PASS |  |
| risk_l2_manual_restart | rth | PASS |  |
| risk_taker_unwind_15bps_then_l3 | rth | PASS |  |
| risk_halt_blocks_all_sends | rth | PASS |  |
| risk_campaign_budget_l2 | rth | PASS |  |
| risk_vol_reduce_only | rth | PASS |  |
| fault_api_errors_l2 | rth | PASS |  |
| wear_gate_blocks_open | rth | PASS |  |
| reprice_gate | rth | PASS |  |
| risk_basis_reduce_only | rth | PASS |  |
| risk_margin_l2 | rth | PASS |  |
| baseline_rth_full | rth | PASS |  |
| baseline_offhours | offhours | PASS |  |
| baseline_weekend | weekend | PASS |  |
| action_priority | - | PASS |  |
| rh_429_backoff | - | PASS |  |
| param_empty_refuses_config | - | PASS |  |

## RH 限频（回放内定）

- 全部场景 RH 下单需求峰值：58 笔 / 任意 60 s，10 笔 / 任意 10 s（Standard 上限 60 笔/分）。
- 取值：`rh_per_sec` = 1.0（突发 1 笔）、429 后 `pause_sec` = 5 s；排队按 07 决定的优先级（人工撤单 > 撤单 > 对冲 IOC > taker 收尾 > 查询 > 减仓报价 > 开仓报价）。
- 口径：回放用 `e6` 速率绕过令牌等待（壁钟限频会把 37 个场景拉成数分钟），所以上表是**需求**，不是限频器的输出。限频器本身由 `rh_429_backoff`（暂停压缩到 0.2 s）与 `action_priority` 直接验证。
- 结论：对冲器每次只按当前差额发一笔 IOC、部分成交不追价，所以需求不超过 Arcus 成交事件率。常态远低于上限；只有逐秒碎单（`fill_burst_rh_rate`）才接近 60 笔/分，`rh_per_sec` 1.0 正好把它压在 60 笔/分内，排队中的差额并入下一笔 IOC，不会叠加成多笔。429 下单返回 RATE_LIMITED，按下一帧盘口重新定价（`fault_rh_rate_limited`）。

## 本次运行参数

- `size_usd` / `pos_cap_usd`：2000.0 / 2000.0；`t_stale_book_sec` 5（实盘值）
- `max_opening_wear_usd` 2.0、`max_batch_hold_sec` 900、`vol_1m_bps` 24、`basis_dev_bps` 10
- `unhedged_alarm_usd` 500.0、`t_hedge_timeout_sec` 10、`t_force_sec` 120、`unwind_slip_bps` 15
- Arcus 结果不明：确认窗 `unknown_window_sec` 300 s 后判 LOST；仅减仓 30 s、L2 300 s（风控默认）
- 加成窗口按全天开放模拟（真实时段未核实，实盘不开仓）。

## 不证明

成交率、排队位置、反向成交时延、逆向选择与真实滑点；采样深度为分桶近似。
