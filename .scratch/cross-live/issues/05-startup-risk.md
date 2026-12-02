# 05: 启动对账、风控与重启恢复

**What to build:** 每次状态变化持久化到账本；启动时从账本还原状态并与两场所 `position()` 对账，不一致拒绝启动。可用保证金 ≥ $250 检查（启动与每次开仓前）。停开新仓规则：当日亏损（已实现 + 中价估值）> $10、盘口陈旧 > 5s、连续 3 次错误。单腿敞口（两腿差 > 一个步长）自动 IOC 补平。后台费用 / 成交对账（arcus `userFills`、lighter `/trades`），量对不上停机。

**Blocked by:** 04

**Status:** done (2026-12-02)

- [x] 伪造场所测试：带仓重启对账一致→继续按平仓规则管理；不一致→拒绝启动
- [x] 各停开新仓条件与单腿补平有测试
- [x] 保证金不足拒绝开仓

## 结果（2026-12-02）

全部在 `entropy_arb/cross/execute.py`（`Trader` / `Executor` / `FillCheck`）与 `tools/xlive.py`（`resume` / `check_fills`）。**未下任何真实订单**；验证到伪造场所测试、类型检查和纸面冒烟为止。

- **持久化与恢复**：`Trader` 的每个事件都带 `pos`（ea/eb、q1/q2、`closing`）与 `state`（规则）；部分平仓另记 `close_part`，补平记 `level`。重启时 `Trader.restore()` 取账本里最新一条带 `pos` 的事件（纸面事件没有 `pos`）。`closing.since` 改用墙钟，跨进程可续算 60s 告警。
- **启动对账**：`reconcile()` 用规则方向和 `first_is_a` 推出两腿带符号仓位（+ 多），与 `position()` 比对，差超过半个步长就拒绝启动（`xlive.resume` 抛 `SystemExit`）。启动时还要求两边可用保证金 ≥ $250。两个 adapter 的符号已核对：lighter 是 `sign*position`，arcus 的 SHORT 记为负。
- **停开新仓**（只拦开仓，平仓和补平照常；首次被拦时记一条 `block`）：
  - 当日亏损：只算已实现盈亏，按 UTC 自然日、只计实盘的 `round.usd`，亏损 > $10 即停（恰好 $10 仍可开）。因为同时最多一轮，开仓时必然空仓，没有浮动盈亏。
  - 保证金：可用保证金 < $250（lighter 取 `available_balance`，arcus 取 `freeCollateral`），场所查不到时按 0 处理；查询出错也停，并在 10s 内不再重查。
  - 连续 3 次错误：IOC 出现 place / query 错误或被限流都算一次，干净结算（含零成交）清零。触发后一直停到重启。
  - 盘口陈旧 > 5s：已由 1s `max_age_ms` 覆盖，陈旧盘口不产生报价，也就不会开仓，所以没写新代码。
- **单腿敞口**：两腿差超过一个步长，就对较长那条腿做 reduce-only IOC 补平（30bp 上限），补不平则 `Halt`。触发场景有三个：
  - 开仓对冲不足：先记账，再把 first 腿补平到 second 的量，然后 `Halt`。对冲了一部分的话，已对冲的仓位保留，重启后继续按规则平仓；完全没对冲的话，规则复位为空仓。
  - 平仓时 second 跟不上：在同一拍立即补平；补平量计入本轮，补完即写 `round`。
  - 重启后恢复出两腿差距：在第一拍处理。
  - 04 里 `Executor.open/close` 自己补平或停机的做法已移除：它在 `Trader` 记账之前就抛出，导致账本里的仓位是错的，重启时永远对不上。
- **后台成交对账**：`FillCheck.poll()` 每 10s 执行一次：
  - 拉两腿的 `fetch_fills`（lighter `/trades`、arcus fills），连同手续费写进账本（按 fill_id 去重）；
  - 对本次运行发出的每张 IOC，超过 30s 宽限后，比较场所成交量与 `query_order` 报的量，差超过半个步长就给 `halt_reason` 置位，下一拍 `Halt`；
  - 游标在启动下第一单之前设好；`VenueError` / `RateLimited` 跳过、下轮重试；其它异常算对账失效，同样停机。
- `ArcusError` 的分类见 04。

测试：`tests/test_cross_execute.py` 共 53 个，覆盖：
- 带仓重启后一致则继续、不一致则拒绝；
- 部分平仓后重启续平；
- 平仓时 second 被拒 → 补平失败停机 → 重启后补平并完成本轮；
- 开仓对冲全拒 / 部分对冲；
- 三种停开条件及其边界、保证金未知 / 无账户；
- `held()` 在四种方向下的符号；
- `FillCheck` 比对、宽限、只查本次运行；
- `check_fills` 的三条停机路径；
- `resume` 对账与保证金。

伪造场所 place 数量 ≤ 0 时报错（同 lighter）。`scripts/check.sh` 全绿（pytest + mypy），`xlive --paper` 冒烟正常。

变异证明：`/tmp/mutall.sh` 每次 sed 改一行，然后以 `PYTHONDONTWRITEBYTECODE=1` 跑 `tests/test_cross_execute.py tests/test_spy_venue_arcus.py`，再还原。最终代码上 77/77 全部被杀，行号以本提交为准；04 的变异也在新代码上重跑了。04 的 M12/M13/M16/X1 所测代码已删除，改由 Q1–Q3、P16、P22 覆盖。

| # | 位置 | 变异（sed） | 失败的测试 |
|---|---|---|---|
| M1 | execute.py:54 | `s/max(m.qty_step/min(m.qty_step/` | test_trader_opens_on_lighter_first_and_books_the_actual_fills |
| M2 | execute.py:55 | `s/q >= m.min_qty and //` | test_size_lands_on_both_grids_and_respects_both_minimums |
| M3 | execute.py:55 | `s/ and q \* px >= m.min_notional//` | test_size_lands_on_both_grids_and_respects_both_minimums |
| M4 | execute.py:83 | `s/1 + sign/1 - sign/` | test_the_second_leg_follows_what_the_first_actually_filled |
| M5 | execute.py:83 | `s/up=side != "buy"/up=side == "buy"/` | test_the_second_leg_follows_what_the_first_actually_filled |
| M6 | execute.py:115 | `s/if not settled:/if False:/` | test_a_leg_whose_outcome_never_settles_halts |
| M7 | execute.py:130 | `s/if self.clock() - start >= self.RETRY_SEC:/if False:/` | test_the_hedge_gives_up_after_its_window_even_with_retries_left |
| M8 | execute.py:125 | `s/1 + self.RETRIES/1/` | test_a_refused_hedge_widens_each_retry_then_reports_what_it_got |
| M9 | execute.py:133 | `s/ + i \* self.WIDEN_BPS//` | test_a_refused_hedge_widens_each_retry_then_reports_what_it_got |
| M10 | execute.py:145 | `s/q1 <= 0/q1 < 0/` | test_nothing_filled_on_the_first_leg_opens_nothing |
| M11 | execute.py:147 | `s/side2, q1,/side2, qty,/` | test_the_second_leg_follows_what_the_first_actually_filled |
| M14 | execute.py:154 | `s/reduce_only=True/reduce_only=False/` | test_an_open_the_hedge_refuses_flattens_the_first_leg_halts_and_restarts_flat |
| M15 | execute.py:163 | `s/reduce_only=True/reduce_only=False/` | test_close_goes_first_leg_first_and_a_partial_close_leaves_the_rest |
| M17 | execute.py:259 | `s/(side < 0) == opening/(side < 0) != opening/` | test_trader_opens_on_lighter_first_and_books_the_actual_fills |
| M18 | execute.py:286 | `s/not self.closing\["alerted"\] and/True and/` | test_a_partial_close_keeps_closing_each_tick_and_alerts_after_a_minute |
| M19 | execute.py:287 | `s/> self.CLOSING_ALERT_SEC/> 0/` | test_a_partial_close_keeps_closing_each_tick_and_alerts_after_a_minute |
| M20 | execute.py:308 | `s/if not qty:/if False:/` | test_an_open_too_small_or_unfilled_books_nothing |
| M21 | execute.py:312 | `s/if legs is None:/if False:/` | test_an_open_too_small_or_unfilled_books_nothing |
| M22 | execute.py:322 | `s/degraded=edge </degraded=sig["edge_bps"] </` | test_an_open_whose_first_leg_slipped_past_the_edge_is_flagged_degraded |
| M23 | execute.py:316 | `s/ - slip \* 1e4/ + slip * 1e4/` | test_trader_opens_on_lighter_first_and_books_the_actual_fills |
| M24 | execute.py:339 | `s/self.q1 - legs.q1/self.q1/` | test_a_partial_close_keeps_closing_each_tick_and_alerts_after_a_minute |
| M25 | execute.py:344 | `s/if self.q1 > 0:/if False:/` | test_a_partial_close_keeps_closing_each_tick_and_alerts_after_a_minute |
| M26 | execute.py:89 | `s/post_only=False/post_only=True/` | test_the_second_leg_follows_what_the_first_actually_filled |
| X2 | xlive.py:140 | `s/ and not args.confirm_live//` | test_real_orders_need_both_mode_live_and_the_confirm_flag[paper-True-True-False] |
| X3 | xlive.py:141 | `s/ and not args.paper//` | test_real_orders_need_both_mode_live_and_the_confirm_flag[live-True-True-False] |
| X4 | xlive.py:141 | `s/and args.confirm_live and/and/` | test_real_orders_need_both_mode_live_and_the_confirm_flag[live-False-False-False] |
| X5 | xlive.py:140 | `s/and args.paper and/and/` | test_real_orders_need_both_mode_live_and_the_confirm_flag[paper-False-False-False] |
| N1 | execute.py:94 | `s/result, error = UNKNOWN/result, error = REJECTED/` | test_a_hedge_whose_answer_was_lost_is_found_by_query_not_sent_again |
| N2 | execute.py:101 | `s/except (VenueError, RateLimited) as e:/except ZeroDivisionError as e:/` | test_failed_queries_are_asked_again_until_the_order_settles |
| N3 | execute.py:103 | `s/self.clock() - placed/self.clock() - t0/` | test_the_settle_window_starts_when_place_returns |
| N4 | execute.py:113 | `s/avg_est=bool(filled and not (st and st.avg_px))/avg_est=False/` | test_a_venue_without_an_average_is_booked_at_the_limit_and_flagged |
| N5 | execute.py:107 | `s/(st.avg_px or px)/st.avg_px/` | test_a_venue_without_an_average_is_booked_at_the_limit_and_flagged |
| N6 | execute.py:127 | `s/if rest < meta.qty_step \/ 2:/if rest < 0:/` | test_the_second_leg_follows_what_the_first_actually_filled |
| N7 | execute.py:140 | `s/return gap > max(.*/return gap > 0/` | test_a_partial_close_keeps_closing_each_tick_and_alerts_after_a_minute |
| N8 | execute.py:285 | `s/await self._close(t, qa, qb)/pass/` | test_a_partial_close_keeps_closing_each_tick_and_alerts_after_a_minute |
| N10 | execute.py:273 | `s/self._log("halt".*/pass/` | test_an_open_the_hedge_refuses_flattens_the_first_leg_halts_and_restarts_flat |
| N11 | execute.py:356 | `s/^/        pass  #/` | test_a_partial_close_keeps_closing_each_tick_and_alerts_after_a_minute |
| N12 | live.py:54 | `s/(k\[3\] - k\[2\])/(k[3] + k[2])/` | test_trader_opens_on_lighter_first_and_books_the_actual_fills |
| N13 | venue_arcus.py:72 | `s/(VenueRejected)/(VenueError)/` |  |
| P1 | execute.py:230 | `s/qty_step \/ 2/qty_step * 3/` | test_a_restart_refuses_when_a_venue_disagrees_with_the_ledger |
| P2a | execute.py:222 | `s/s1 = long_a if/s1 = -long_a if/` | test_held_signs_follow_the_pair_side_and_which_leg_goes_first[True--1-want0] |
| P2b | execute.py:222 | `s/else -long_a/else long_a/` | test_a_restart_with_a_position_reconciles_then_closes_it_by_the_rule |
| P2c | execute.py:221 | `s/side > 0/side < 0/` | test_a_restart_with_a_position_reconciles_then_closes_it_by_the_rule |
| P3 | execute.py:217 | `s/self.closing = pos\["closing"\]/pass/` | test_a_partly_closed_position_resumes_closing_after_a_restart |
| P4 | execute.py:237 | `s/e\["ts"\] >= start and //` | test_no_opens_while_today_lost_more_than_ten_dollars |
| P5 | execute.py:237 | `s/ and not e.get("paper")//` | test_no_opens_while_today_lost_more_than_ten_dollars |
| P6 | execute.py:244 | `s/< -self.MAX_DAY_LOSS_USD/<= -self.MAX_DAY_LOSS_USD/` | test_a_loss_of_exactly_ten_dollars_still_opens |
| P7 | execute.py:240 | `s/self.ex.errors >= self.MAX_ERRORS/self.ex.errors > self.MAX_ERRORS/` | test_no_opens_after_three_consecutive_venue_errors_until_a_restart |
| P8 | execute.py:241 | `s/self.blocked = f/return f/` | test_no_opens_after_three_consecutive_venue_errors_until_a_restart |
| P9 | execute.py:250 | `s/if free < self.MIN_MARGIN_USD/if free <= self.MIN_MARGIN_USD/` | test_no_opens_while_either_venue_has_under_250_free_margin |
| P10 | execute.py:159 | `s/return min(/return max(/` | test_no_opens_while_either_venue_has_under_250_free_margin |
| P11 | execute.py:301 | `s/if why != self.block_logged:/if True:/` | test_no_opens_after_three_consecutive_venue_errors_until_a_restart |
| P12 | execute.py:280 | `s/if qa and qb and self.ex.unhedged(abs(self.q1 - self.q2)):/if False:/` | test_legs_apart_by_more_than_a_step_are_levelled_on_the_longer_leg |
| P13 | execute.py:363 | `s/self.q1 > self.q2/self.q1 < self.q2/` | test_an_open_the_hedge_refuses_flattens_the_first_leg_halts_and_restarts_flat |
| P14 | execute.py:377 | `s/raise Halt(f"levelling.*/pass/` | test_a_close_halt_residue_is_flattened_and_the_round_finished_after_restart |
| P15 | execute.py:378 | `s/if self.closing and self.q1 <= 0:/if False:/` | test_a_close_halt_residue_is_flattened_and_the_round_finished_after_restart |
| P16 | execute.py:342 | `s/await self._level(t, qa, qb)/pass/` | test_a_close_halt_residue_is_flattened_and_the_round_finished_after_restart |
| P17 | execute.py:277 | `s/if self.halt_reason:/if False:/` | test_a_fill_check_mismatch_halts_on_the_next_tick |
| P18 | execute.py:401 | `s/< self.GRACE_SEC/< 0/` | test_the_fill_check_compares_venue_fills_with_what_was_booked |
| P19 | execute.py:404 | `s/> step\[e\["venue"\]\] \/ 2/> 10/` | test_the_fill_check_compares_venue_fills_with_what_was_booked |
| P20 | execute.py:391 | `s/self.since = max(.*/self.since = 0/` | test_the_fill_check_skips_orders_sent_before_it_started |
| P21 | execute.py:109 | `s/ or result == RATE_LIMITED//` | test_venue_errors_count_consecutively_and_a_clean_order_resets_them |
| P22 | xlive.py:112 | `s/if bad := await trader.reconcile():/if False:/` | test_xlive_resumes_only_when_the_venues_agree_and_have_margin |
| P23 | xlive.py:114 | `s/if (free := await trader.ex.free_margin()) < trader.MIN_MARGIN_USD:/if False:/` | test_xlive_resumes_only_when_the_venues_agree_and_have_margin |
| P24 | execute.py:346 | `s/self._log("close_part".*/pass/` | test_a_partly_closed_position_resumes_closing_after_a_restart |
| P25 | execute.py:374 | `s/^/            return  #/` | test_a_close_halt_residue_is_flattened_and_the_round_finished_after_restart |
| Q1 | execute.py:325 | `s/await self._level(t, qa, qb)/pass/` | test_an_open_the_hedge_refuses_flattens_the_first_leg_halts_and_restarts_flat |
| Q2 | execute.py:327 | `s/self.pair.rule.closed("unhedged")/pass/` | test_an_open_the_hedge_refuses_flattens_the_first_leg_halts_and_restarts_flat |
| Q3 | execute.py:328 | `s/raise Halt(f"second leg hedged.*/pass/` | test_an_open_the_hedge_refuses_flattens_the_first_leg_halts_and_restarts_flat |
| Q4 | execute.py:246 | `s/if self.wall() < self.margin_retry_at:/if False:/` | test_a_margin_the_venue_cannot_report_blocks_opens_and_is_asked_again_after_10s |
| Q5 | execute.py:252 | `s/why = f"free margin unknown: {e}"/raise/` | test_a_margin_the_venue_cannot_report_blocks_opens_and_is_asked_again_after_10s |
| Q6 | execute.py:159 | `s/g\[1\] if g else 0.0/g[1]/` | test_a_venue_with_no_account_counts_as_no_margin |
| Q7 | xlive.py:129 | `s/trader.halt_reason = .*/raise/` | test_the_fill_check_loop_halts_the_trader_on_a_mismatch_or_a_broken_check[results2-fill |
| Q8 | xlive.py:127 | `s/log.warning.*/raise/` | test_the_fill_check_loop_halts_the_trader_on_a_mismatch_or_a_broken_check[results1-fill |
| Q9 | xlive.py:124 | `s/trader.halt_reason = .*/pass/` | test_the_fill_check_loop_halts_the_trader_on_a_mismatch_or_a_broken_check[results0-fill |
| Q10 | execute.py:109 | `s/else 0$/else self.errors/` | test_venue_errors_count_consecutively_and_a_clean_order_resets_them |
| Q11 | execute.py:213 | `s/rows\[-1\]/rows[0]/` | test_an_open_the_hedge_refuses_flattens_the_first_leg_halts_and_restarts_flat |

过程中处理的存活变异：
- P2：测试用 `held()` 自己生成场所仓位，是循环论证。改成按实际下单方向断言，并加了 `held` 四种方向的参数化测试。
- P15：伪造场所接受零数量单，掩盖了问题。改成同 lighter 报错。
- P16：补充断言，要求补平发生在平仓的同一拍。

评审（两轴）已处理：
- 开仓中途停机时账本仓位错误（spec #1）；
- 保证金查询异常会让进程崩溃（spec #2）；
- `check_fills` 遇到非场所异常会静默退出；
- 缺失的变异证明；
- `last_pos` / restore 重复、`Trader` 未使用的单调钟、`_unhedged` 私有访问、`first` 命名。

未处理（判断题）：`closing` / `pos` 用 dict（直接 JSON 进账本）；`free_margin` 用 `cast(Any)` 调 adapter 的 `equity()`（不在 `Venue` 协议里，避免改 maker 协议）。

留给后续：
- 手续费只入账不比对：实际费率与 `fee_rt_bps` 的偏差留给 06 的日报。
- `day_usd` 用的是模型往返费；补平的损失不计入当日亏损。
- 补平价以本拍深度价为参考（`shortcut:`）。
- 若场所晚列成交，越过游标后会在 30s 宽限后误停：没有真实 API 证据，首次实盘需观察。
- `--flatten` / `--status` / Telegram 留给 06。
