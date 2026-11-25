# 07: 模拟回放上线门（第一道门）

**What to build:** 按[规格](../../../docs/strategies/spy-maker-hedge-spec.md) 8.1 用采样深度回放、**场景脚本注入 Arcus maker 成交**并注入故障，证明挂撤、对冲、风控与时间线按规格工作，同时定下回放中暴露的待定数值。

- 故障注入：盘口 stale、私有 WS 断开、post-only 被拒、下单超时（UNKNOWN）、RH IOC LOST、重复与乱序 fill、补拉越界（锚点回退）、对账偏差、断网重启、准入失效、任一采样参数为空（必须拒绝开仓）、公司行动窗口（窗口起点收尾、RH 无预告结算、Arcus 拆股重标定）。
- 逐条核对：批次退出四条件、未对冲 $500/10s→L2 与 2 min→L3、仅减仓行为、taker 收尾 15 bps 与 2 min 升 L3、重启七步、动作优先级。
- 产出：一条命令的通过/失败摘要 + 参数与结论报告，交用户审定。

**Blocked by:** 02, 03, 04, 05, 06, 13

**Status:** done（2026-11-25 用户签字确认参数与结论）

- [x] 一条命令跑完全部场景并输出摘要
- [x] 账本库存全程与模拟场所一致
- [x] 无同侧双单；任一时刻最多一个未平批次
- [x] 风控级别迁移与恢复路径逐条通过
- [x] HALT 拦截包括对冲在内的所有发单
- [x] 参数报告经用户签字（2026-11-25）

## 实现备注

### 一条命令

```bash
.venv/bin/python -m entropy_arb.maker.spy_gate --config spy-maker.example.yaml \
    --depth logs/spy-depth.csv --report logs/spy-gate-report.md
```

退出码 = 全场景通过/失败；`--only <name>...` 单跑。分层：`Harness`（每 5 s 推一步 `Core.step()`，每步后核对不变量）+ `SimVenue` 两所 + 脚本注入成交/故障 + `Feed` 提供 `corporateActions` 与 RH 状态。

### 场景与票面逐条对照

| 票面要求 | 场景 |
| --- | --- |
| 全量成交 | `fill_full_then_exit`（含批次退出四条件与退出后重新报价） |
| 分笔成交、不补量 | `fill_partial_no_topup`（剩余量 = 原量 − 已成交，全程不上调） |
| 重复 fill | `fill_duplicate_in_rest`（重叠分页重复投递只入账一次） |
| 乱序 fill | `fill_out_of_order`（先到新成交、后到旧成交，`first_fill_ts` 取最早） |
| 补拉越界（锚点回退） | `fill_backfill_before_anchor`（第二批次后补到第一批成交 → `anchor_rollback`） |
| 反向翻转 | `fill_flip_reverse`（混合单成交后净空，只有一个新批次） |
| 撤单 202 期间成交 / 窗口结束竞态 | `fill_during_cancel_202`（撤单受理未终态时成交照常对冲，窗口外不重开） |
| 到期竞态成交 | `fill_race_at_hold_expiry`（到期撤单 202 未终态时成交 → 照常对冲 + taker 收尾到平） |
| 盘口 stale | `fault_stale_book`（→ L1 撤单，冷却后自动恢复） |
| 私有 WS 断开 | `fault_private_ws_down`（→ L1，REST 对账干净后清除，已对冲两腿不动） |
| post-only 被拒 | `fault_post_only_reject`（重评后恢复，不借拒单转 taker 开仓） |
| 下单超时 UNKNOWN | `fault_place_unknown`（查不到即按全成计 `worst_case`、不并列第二单；30 s 仅减仓、300 s L2、确认窗满判 LOST 后才重挂） |
| RH IOC LOST | `fault_rh_ioc_lost`（`order_final lost` → `reconcile_adjust(hedge_lost)` → 才放行，不重复对冲） |
| 对账偏差 | `fault_reconcile_deviation`（`periodic_reconcile` 调整后按真实仓位重推目标） |
| 断网重启 | `fault_restart_mid_batch`（`cancel_all` → 补拉 → 严格对账 → 恢复首笔时间 → 补对冲 → 恢复报价） |
| 准入失效 | `fault_admission_lost`（停开仓、保留可核实的减仓报价，退出与对冲继续） |
| 采样参数为空 | `fault_sampled_param_empty`（运行中置空即不挂开仓）+ `param_empty_refuses_config`（六项逐项置空都被 `load_spy_config` 拒绝） |
| 公司行动：窗口起点收尾 | `corp_dividend_window_start`（窗口起点走持有到期收尾，窗口内不开仓） |
| 公司行动：RH 无预告结算 | `corp_rh_settlement`（只有结算成交、status 仍 active → L3 `corporate_event`，Arcus 只减到 RH 剩余腿，RH 不再对冲）+ `corp_rh_settlement_after_restart`（结算在进程停着时发生，启动补拉入账后第一步仍锁 L3） |
| 公司行动：Arcus 拆股重标定 | `corp_arcus_split`（数量×比例、无 PnL，持仓中跨事件锁 L3） |
| 未对冲 $500/10 s → L2、2 min → L3 | `risk_unhedged_l2_then_l3`（按 tick 容差校验迁移时刻与 L2 全撤） |
| 仅减仓行为与自动恢复 | `risk_reduce_only_budget`（只留减仓报价）+ `risk_reduce_only_auto_recover`（跨台北 00:00 自动回 L0 并恢复双侧报价） |
| L2 人工恢复 | `risk_l2_manual_restart`（未确认的 `start` 拒绝启动；`ack_risk` 后走重启序列、补对冲、恢复报价） |
| taker 收尾 15 bps、2 min 升 L3 | `risk_taker_unwind_15bps_then_l3`（IOC 价距 mid ≤ `unwind_slip_bps`；未平完 → `batch_hold_l3`） |
| HALT 拦所有发单 | `risk_halt_blocks_all_sends`（含对冲，订单数零增长） |
| 动作优先级 | `action_priority`（撤单 > 对冲 IOC > taker 减仓 > 查询 > 减仓挂单 > 开仓挂单） |
| 活动预算 → L2 并停用 | `risk_campaign_budget_l2`（`strategy_disabled`、无报价，1 小时后仍不自动恢复） |
| 波动超阈值 → 仅减仓、冷却恢复 | `risk_vol_reduce_only`（两所同步 +40 bps 触发，回落后冷却 5 min 回 L0） |
| 连续接口错误 → L2 | `fault_api_errors_l2`（`n_err` 次传输错误 → L2 全撤） |
| 磨损超限只拦新增 | `wear_gate_blocks_open`（开仓侧消失、减仓侧只留可核实量，退出与对冲照常） |
| 改价门（阈值 + 最短停留） | `reprice_gate`（`t_min_rest_sec` 未满不改价；未超 `min_reprice_bps` 不改价；放开后立即改） |
| 基差偏离 → 仅减仓、冷却恢复 | `risk_basis_reduce_only`（RH 单独 +20 bps 触发，10 min 预热后；回落后冷却 5 min 回 L0） |
| 保证金 > `margin_l2` → L2 | `risk_margin_l2`（`margin_ratio` 0.65 → L2 全撤） |
| 三个采样时段 | `baseline_rth_full` / `baseline_offhours` / `baseline_weekend`（全段每步核对不变量） |
| RH 限频取值 | `fill_burst_rh_rate`、`fault_rh_rate_limited`、`rh_429_backoff` 与全场景需求峰值统计 |

每步核对的不变量（`Harness._check`）：账本库存 = 模拟场所持仓（不明订单在途时豁免）、同侧最多一张挂单、批次视图方向与持仓一致、敞口 ≤ `pos_cap_usd`、禁止开仓时不存在超过持仓量的增敞侧挂单。另有一条全局钩子记录 Arcus 的每次 `place`：除 `-unwind-` 收尾 IOC 外一律必须是 post-only（规格 4「不借拒单转主动开仓」）。`tests/test_spy_gate.py` 反向验证了 Harness 会抓住“场所动了账本没动”和“HALT 下仍发单”。

### RH 限频 backoff 与排队（本门定值）

- `rh_per_sec` = 1.0（单笔突发，60 笔/分上限留余量）、429 后 `pause_sec` = 5 s。
- 排队按 07 的动作优先级；对冲器每次按当前差额只发一笔 IOC，部分成交不追价，排队期间的差额并入下一笔，不叠加。
- 全场景 RH 下单**需求**峰值 58 笔/任意 60 s（逐秒碎单场景），10 笔/任意 10 s；常态远低于上限。
- 口径：回放为了让 39 个场景在 9 s 内跑完，用 `e6` 速率绕过了令牌等待（壁钟限频会把回放拉成数分钟），所以上面的 58 是需求而非限频器输出。限频器自身的行为由 `rh_429_backoff`（把 `pause_sec` 压到 0.2 s，断言 429 后下一次调用确实被推迟）和 `action_priority`（真实限频器上的出队顺序）直接验证。

### 顺带修掉的 13 号票缺口

`corp_rh_settlement` 需要「RH 结算成交」可被识别：原先 `venue_lighter` 把结算成交的 `coid` 映射成原下单 coid，核心无法区分。现改为固定 `SETTLEMENT = "market-settlement"` 标记（`corporate.py` 导出，`venue_lighter.py` 使用；`tests/test_spy_corporate.py` 覆盖“原 coid 可映射时也用固定标记”）。`core._corporate_check` 在刷新日历前先 `sync_fills`，只要有**落在当前批次内**的结算成交且仍持仓就锁存 L3 `rh_settlement_fill`——不看“本次新增”，所以启动补拉先入账（重启时）也能锁存；这也是 `corp_rh_settlement_after_restart` 抓出的缺口。

### 结果（2026-11-25）

- 回放门：**42/42 项 PASS**（39 个回放场景 + 3 项单点检查），8.6 s，RH 需求峰值 58 笔/分；报告见 [`assets/replay-gate-2026-11-25.md`](../assets/replay-gate-2026-11-25.md)。
- `.venv/bin/pytest -q`：**497 passed, 1 skipped**；`mypy`：28 source files，0 errors。
- 样本：`logs/spy-depth.csv`（2026-11-15 → 2026-11-25，三个时段），未入库（`logs/` 已被忽略）；缺样本时门测试自动 skip。

### 签字时记录的待定口径（2026-11-25）

1. **「结果不明 5 min → L2」已按选项 A 落地（2026-11-25 用户拍板）**：`unknown_window_sec` 30 → 300 s，被动单在 5 min 内保持 UNKNOWN（该侧不重挂、按全成计险），30 s 仅减仓、300 s 触发 L2 并判 LOST；`fault_place_unknown` 逐帧断言这三个时刻。选 A 的代价：该侧最多锁 5 min，收尾 IOC 未知时也等这个窗（但持有到期 2 min 已升 L3，由人工接管）。背景：`lifecycle.unknown_window_sec` = 30 s 是**被动单确认窗**——超时下单在窗内可被 `query_order` 查回，到期查不到就判 LOST、尝试撤单并释放该侧（`_lost_unresolved` 阻止并列重挂，直到一次干净对账）。它不是风控升级计时器：风控用同一 `oldest_unknown_age` 对照 `arcus_unknown_ro_sec` 30 s / `arcus_unknown_l2_sec` 300 s。因为两者都等于 30 s，实测（2026-11-25，`executed=False` 回放）LOST 与仅减仓同帧发生，随后干净对账把年龄清零，`arcus_unknown_l2` 永不触发。两种自洽做法：确认窗提到 300 s（保留 5 min L2，该侧最多锁 5 min）或删掉 300 s 触发（承认 30 s + 对账即已解决）。**本票未改数值，等用户拍板。**
2. **RH 限频数值的真实口径**：`rh_per_sec` 1.0 是按 `max_per_window(60 s) ≤ 60` 选的；回放只测需求（见上），限频器行为另行验证。

### 不证明

成交率、排队位置、反向成交时延、逆向选择与真实滑点；采样深度是分桶近似。经济表现只在机制验证周报里观察。
