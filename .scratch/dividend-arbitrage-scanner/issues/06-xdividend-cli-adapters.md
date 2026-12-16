# 06 · xdividend 薄 CLI 与数据源适配器（可挂跑）

**Status:** done

Status: ready-for-agent

**Blocked by:** None（01–05 已合入 dev、PR #1 已合并；以 dev 为基线）

## 背景

01–05 交付纯函数库（`entropy_arb/cross/dividend*.py`：`evaluate`/`AlertTracker`/`replay`/`format_human_summary`），无 CLI、无数据源适配器，评审证据已记录为未覆盖。用户 2026-12-16 确认开此票，把监控变成可挂着跑的程序。规格仍为[正式规格](../../../docs/strategies/dividend-arbitrage-scanner-spec.md)；本票不放宽其只读边界与 Out of Scope 中"不自动下单/不改生产门禁"。

## 交付目标

`tools/xdividend.py` 薄 CLI（风格参照 `tools/xgate.py`/`tools/scan.py`，argparse + 模块常量/配置必须可版本化）：

- **调度循环**：默认每 `alert_cadence_sec`（10s，`DividendConfig` 现有值）构造 `DividendView` → `evaluate(...)` → `AlertTracker.observe(...)`；`--once` 单次评估后退出（验收与调试入口）；`--duration` 可选限时。每拍输出一份 JSON 记录（append 到本地 `--out` 目录的 JSONL）+ `format_human_summary()` 摘要行打 stdout；告警 transition 单独成行，不得重复吐同一 transition。
- **状态落盘**：`AlertTracker.snapshot()` / `from_snapshot()` 写 `--out/state.json`，重启恢复；恢复不了连续性证据时按 §6 从头重新确认（现有语义不改）。
- **配置**：CLI 参数映射到现有 `DividendConfig`/`RecordingConfig` 字段，配置指纹（digest）打进每条输出；缺参数沿用 dataclass 默认并在启动日志列明。

数据源适配器（只读公开接口/本地只读快照；不写交易所、不控制服务）：

1. **事件源 → `EventRevision`**：发行方分配日历/预估表、OCC 公告、Arcus 公司行动（复用 `maker/corporate.parse_actions` 形状则写明）、交易所公告。按 §2：未来 21 天日历刷新、来源限频与最近成功时间、失败退避、过期状态可见；原始时区保留、UTC 转换在 02/03 既有类型内完成。网络 payload 以已核验的公开接口为准，录制样本入 `tests/fixtures/`，**不得凭猜测编造字段**；联网细节不确定时停下报告。
2. **场所公告 → `LegRule`**：逐腿补偿规则与证据有效期，只允许把"明确不补"标为 EXPLICIT_NONE，其余 UNKNOWN（沿用 02 语义）。
3. **行情 → `LegQuote`**：复用 `venues.discover(only={...})` 显式场所集合（T04：hl + binance 显式指定，缺腿要在健康输出里列缺口，不得静默降级为单腿）与既有 feed 的 `snapshot(now)`；HL 必须声明 `fast_levels` 来源，未声明时沿用 04 的 5 档上限+`hl_fast_undeclared` 标记。
4. **预估资金费 → `FundingPoint`**：HL `predictedFunding`/ctxs 与 Binance premiumIndex 等公开预估端点（01–05 探索确认仓库现无此调用，属新增）；结算流水只读拉取用于特殊资金费去重（沿用 04 的 (venue,kind,id) 规则）。查不到可靠预估值就留 UNKNOWN，禁止用已结算费率冒充预测。
5. **录制计划落地**：`build_recording_plan(...)` → `--out/symbols.txt`（`recording_plan_symbols_text`，与 `tools/xcollect.load_symbols` 格式互验）→ 运维子命令/文档说明如何启动独立 `--out` 的 xcollect 消费它；**不覆盖现有录制目录、不替用户启停服务**。
6. **systemd 单元文件**：在 `deploy/systemd/` 增 `entropy-xdividend.service` 示例（`--out` 独立目录、只读无网络下单路径），仅提供文件，不 install、不 enable、不 start。

安全边界（T10 延续）：进程不导入下单/执行路径（`cross/execute.py` 等），不写生产配置；测试断言 CLI 模块的导入面与 `--once` 全流程不产生订单/配置/服务动作。网络访问只允许公开只读端点；`tests/conftest.py` 的离线沙箱默认继续有效，真实联网冒烟用 `@pytest.mark.live`。

## 验收清单

- [ ] 离线端到端：可控时钟 + 假 feed（样本 payload）驱动 `--once` 与短时循环，产出 JSONL/摘要/告警 transition 与库 `evaluate` 结果一致；T05 EWY 时序经 CLI 复现（00:00:44 定版 → 窗口 ≤1756s；00:31 到达 → 无开仓提示）。
- [ ] 缺腿/缺证据：仅 CEX 在线时健康输出列明缺 HL 腿、录制计划标缺口；某腿预估资金费缺失 → UNKNOWN 阻断升级，不静默置零。
- [ ] 重启恢复：`--out/state.json` 往返后连续性不丢；损坏状态文件 → 从头确认且告警，不崩溃。
- [ ] 变异证明按 CODING_STANDARDS.md：每个新增门/不变量/adapter 契约一行变异打红并记录于本票 Answer。
- [ ] `scripts/check.sh` 全绿，新模块（含 `tools/xdividend.py` 与 adapter 模块）进 mypy 枚举；运行证据（配置摘要、样本输入版本、测试结果、未覆盖项）存本图 `assets/`，EWY 仍只作时序/算术样例。

## Answer

Delivered on `feat/dividend-06-cli`, review fixes on
`feat/dividend-06-review-fixes` @ eb917d3 (integration tip unchanged):
`tools/xdividend.py` thin read-only CLI (--once/--duration/--out,
venue+symbol selection, cadence loop, per-tick JSONL + human summary,
alert transitions once, state.json restore with corrupt-state AND
config-version-mismatch restart, config digest on every record,
recording plan -> `symbols.txt` verified against `xcollect.load_symbols`,
AST + runtime import-surface read-only tests over both CLI and
dividend_sources) and `entropy_arb/cross/dividend_sources.py` adapters
(CalendarPoller 21d-retention/rate-limit/backoff/expiry now driven by
DividendConfig source_poll/backoff/max_age fields, success=poll gap,
failure=backoff governs immediately, Arcus->EventRevision,
announcement->LegRule EXPLICIT_NONE-only-when-explicit,
feeds->LegQuote with HL provenance fast_levels, HL/Binance predicted
funding->FundingPoint with UNKNOWN fallback and None settlement never
fabricated, settled special rows). Live tick construction is the
testable `build_live_view` seam (injected fetchers): required markets
derive from discovered bases on the default no---symbols path, predicted
funding is wired per in-scope market into PairScenario funding points,
unknown_leg_rule is attached per in-scope event, and the hard-coded BTC
probe is gone. Example systemd unit in `deploy/systemd/` (file only).
Evidence: [../assets/t06-evidence.md](../assets/t06-evidence.md) incl.
per-source honesty status and per-finding dispositions.

Mutation proofs (51 one-line mutations, each red then restored from
byte-identical backup, + 1 deletion row; old #1/#7 rewritten with
distinct points):

| old-1 | `entropy_arb/cross/dividend_sources.py:90` _unknown_pred rate None->0.0 | assert (0.0 is None) - test_hl_predicted_missing_coin_is_unknown_never_zero |
| old-2 | `entropy_arb/cross/dividend_sources.py:142` HL ctx settlement reasons -> () | assert False (no_next_funding_time) - test_hl_ctx_funding_has_rate_and_mark_but_no_settlement_time |
| old-3 | `entropy_arb/cross/dividend_sources.py:246` HL_FAST_LEVELS->None | assert None == 5 - test_hl_feed_provenance_declares_fast_levels_binance_does_not |
| old-4 | `entropy_arb/cross/dividend_sources.py:337` absent compensation default UNKNOWN->EXPLICIT_NONE | assert 'EXPLICIT_NONE' == 'UNKNOWN' - test_leg_rule_explicit_none_only_when_explicit |
| old-5 | `entropy_arb/cross/dividend_sources.py:311` issuer reasons -> () | assert False - test_issuer_calendar_unverified_shape_is_explicit_unknown |
| old-6 | `entropy_arb/cross/dividend_sources.py:381` special amount `or 0.0` | assert 0.0 is None - test_special_entries_need_id_and_dedupe_by_key |
| old-7 | `entropy_arb/cross/dividend_sources.py:186` funding_point rate=pred.rate->pred.rate or 0.0 (distinct point from old-1: pred.rate assert still passes, pt.rate assert fails) | assert 0.0 is None at pt.rate - test_hl_predicted_missing_coin_is_unknown_never_zero |
| old-8 | `entropy_arb/cross/dividend_sources.py:496` poll-after-success next_attempt -> now (rate-limit/poll disabled; new poll test is the single-point check) | assert 2 == 1 fetch count - test_poller_poll_governs_after_success |
| old-9 | `entropy_arb/cross/dividend_sources.py:484` backoff now+backoff->now | assert 1700000000 == 1700000000+60 next_retry_ts - test_poller_backoff_governs_immediately_after_failure_not_poll |
| old-10 | `entropy_arb/cross/dividend_sources.py:454` EXPIRED->OK | assert 'OK' == 'EXPIRED' - test_poller_rate_limit_backoff_and_expiry_are_visible |
| old-11 | `tools/xdividend.py:251` corrupt-state fresh-return->raise (first except block) | JSONDecodeError propagates - test_corrupt_state_recovers_from_scratch_without_crashing |
| old-12 | `tools/xdividend.py:42` add `from entropy_arb.cross import execute` (xdividend top-level) | assert 'execute' not in joined imports - test_cli_and_sources_import_surfaces_have_no_order_path |
| old-13 | `tools/xdividend.py:331` symbols.txt write -> "" | assert set() == {'EWY'} - test_symbols_txt_round_trips_load_symbols |
| old-14 | `tools/xdividend.py:132` --tiers mapping disabled (`if False and`) | AssertionError: scan_tiers_usd - test_each_cli_flag_maps_onto_its_config_field |
| state-count | `tools/xdividend.py:196` _state_to_json count->0 | assert 0 == 3 - test_state_json_round_trip_preserves_every_field_group |
| state-seen | `tools/xdividend.py:207` seen_evals->[] | assert 0 == 3 len(seen_evals) - same state round-trip test |
| state-alerted | `tools/xdividend.py:202` alerted_final->False | assert False is True - same state round-trip test |
| state-lastseqs | `tools/xdividend.py:198` last_seqs->None | assert None == (14, 15) - same state round-trip test |
| state-fingerprint | `tools/xdividend.py:199` fingerprint->None | assert None is not None - same state round-trip test |
| duration-guard | `tools/xdividend.py:345` shared duration_reached drops cadence term (ONE mutation covers run_loop + _live_main via helper) | IndexError (extra tick exhausts fake views) - test_short_loop_alert_transition_printed_once |
| cadence-use | `tools/xdividend.py:363` run_loop sleep cadence->999.0 | assert [999.0] == [10, 10, 10] - test_short_loop_alert_transition_printed_once |
| transition-once | `entropy_arb/cross/dividend.py:710` drop alerted_final guard in AlertTracker upgrade | assert 2 == 1 FINAL transitions - test_short_loop_alert_transition_printed_once |
| cli-cadence | `tools/xdividend.py:124` --cadence mapping disabled | AssertionError: alert_cadence_sec - test_each_cli_flag_maps_onto_its_config_field |
| cli-confirm | `tools/xdividend.py:126` --confirm-samples mapping disabled | AssertionError: alert_confirm_samples - same per-field test |
| cli-safety | `tools/xdividend.py:128` --safety-margin mapping disabled | AssertionError: safety_margin_sec - same per-field test |
| cli-minyield | `tools/xdividend.py:130` --min-base-yield mapping disabled | AssertionError: min_base_yield - same per-field test |
| once-digest | `tools/xdividend.py:279` record digest->"mutated" | assert '<cfg.version>' == 'mutated' - test_once_e2e_matches_library_evaluate |
| t05-deadline | `entropy_arb/cross/dividend.py:540` seconds_left->0 | assert 0 == 1756 - test_t05_final_at_000044_window_at_most_1756s |
| cex-missing | `entropy_arb/cross/dividend.py:577` health missing_market_ids->() | assert set() >= {'hl-io.EWY','hl-xyz.EWY'} - test_cex_only_health_lists_missing_hl_legs_and_plan_gaps |
| default-required | `tools/xdividend.py:379` no-scope bases derivation -> set() | assert {'hl-io.EWY'} >= {'hl-io.EWY','hl-xyz.EWY'} - test_default_path_without_symbols_reports_missing_hl_legs |
| venue-required | `tools/xdividend.py:382` required -> binance-only per base | assert {'hl-io.EWY'} >= {'hl-io.EWY','hl-xyz.EWY'} - same default-path test (required tuple assert) |
| missing-funding-net | `entropy_arb/cross/dividend_funding.py:172` cash-None funding_unknown reason dropped (net becomes 0.0) | assert True is False (eligible) - test_missing_predicted_funding_unknown_blocks_upgrade |
| builder-btc | `tools/xdividend.py:445` HL coin hard-coded to BTC | assert ('hl_ctx','io') in calls (calls show hl_pred only for io dex, ctx never fetched for BTC) - test_adapter_builder_view_evaluate_chain_missing_funding_blocks |
| builder-funding-wiring | `tools/xdividend.py:514` builder drops short funding point | IndexError tuple index (short_funding_points empty) - same adapter-chain test |
| builder-legrule | `tools/xdividend.py:495` builder leg rule UNKNOWN->FULL after append | assert all UNKNOWN fails (FULL present) - same adapter-chain test |
| binance-parse | `entropy_arb/cross/dividend_sources.py:152` rate parsed from markPrice instead | assert 120.33 == 2.246e-05 - test_binance_premium_index_parses_verified_shape |
| binance-malformed | `entropy_arb/cross/dividend_sources.py:157` incomplete-branch disabled (reasons=()) | assert False (no UNKNOWN reason) - test_binance_malformed_payload_is_unknown |
| hl-venue | `entropy_arb/cross/dividend_sources.py:110` HlPerp->BinPerp entry match | assert 2.233e-05 (BinPerp rate) == 9.2194e-06 - test_hl_predicted_fundings_parses_hlperp_row |
| hl-ms-to-s | `entropy_arb/cross/dividend_sources.py:113` drop `// 1000` ms->s conversion (HL line) | assert 1797411600000 == 1797411600 - test_hl_predicted_fundings_parses_hlperp_row |
| legquote-conv | `entropy_arb/cross/dividend_sources.py:260` swap px/sz | assert ((10.0,99.5),...) == ((99.5,10.0),...) - test_leg_quote_from_snapshot_converts_string_levels |
| arcus-parse | `entropy_arb/cross/dividend_sources.py:284` status UNKNOWN->FINAL | assert 'FINAL' == 'UNKNOWN' - test_arcus_actions_parse_to_revision_with_unknown_amount |
| partial-fraction | `entropy_arb/cross/dividend_sources.py:340` fraction validation disabled | ValueError: PARTIAL requires 0 < fraction < 1, got None (LegRule ctor) - test_leg_rule_partial_requires_fraction_in_open_unit_interval |
| special-missing-id | `entropy_arb/cross/dividend_sources.py:380` ValueError->continue | Failed: DID NOT RAISE ValueError - test_special_entries_need_id_and_dedupe_by_key |
| check-required | `entropy_arb/cross/dividend_recording.py:291` check_required_markets -> () | assert () == ('hl-io.EWY','hl-xyz.EWY') - test_check_required_markets_lists_hl_legs_when_cex_only |
| poller-far | `entropy_arb/cross/dividend_sources.py:475` clear cache on every fetch attempt | assert 'r-far' in {'r-near2'} - test_poller_retains_far_events_beyond_21d_refresh |
| poller-seq-churn | `entropy_arb/cross/dividend_sources.py:488` always reassign seq (if True) | assert {'r-a':11,'r-b':12} == {'r-a':10,'r-b':11} - test_poller_seq_monotonic_and_refetch_does_not_churn |
| settlement-unknown | `entropy_arb/cross/dividend_sources.py:180` unknown settlement -> 0 (fabricated epoch) | assert 0 is None - test_hl_ctx_funding_has_rate_and_mark_but_no_settlement_time |
| null-settlement-net | `entropy_arb/cross/dividend_funding.py:163` None-settlement branch disabled | TypeError: '<=' not supported between int and NoneType - same hl_ctx test (regular_funding_net) |
| config-mismatch | `tools/xdividend.py:257` config-version check disabled | assert 'state_config_mismatch' in out - test_config_change_state_restore_starts_fresh_with_warning |
| runtime-import | `tools/xdividend.py:620` dynamic `import entropy_arb.cross.execute` inside main() | assert ['entropy_arb.cross.execute'] == [] - test_once_run_imports_no_execution_module_at_runtime |
| recording-mapping | `tools/xdividend.py:152` --pre-record-sec mapping disabled | assert 259200 == 3600 - test_recording_config_flags_change_plan_and_digest |
| within-calendar-window | DELETED (dividend_sources.py) - no mutation applicable: dead helper removed, grep shows no live/poller call site; poller intentionally retains far-future cached revisions (spec: far events retained), so a 21d cache filter would contradict retention. CALENDAR_WINDOW_DAYS constant kept as the documented refresh-scope value only. | deletion row - test_within_21d_window removed with the helper |

Verification: `scripts/check.sh` exit 0 - 1062 passed, 4 skipped
(1x live xdividend smoke `tests/test_dividend_cli.py:409`, 1x Ondo
sandbox creds `tests/test_maker_ondo.py:293`, 2x spy sampled-depth
`tests/test_spy_gate.py:21,41`), 19 subtests passed, mypy clean in
66 files. Live `--once` smoke discovered binance.EWY/hl-io.EWY/
hl-xyz.EWY; live admissions/clocks/fees/exit evidence remain
unconfigured (UNKNOWN by design, visible in logs/records) - see
evidence 未覆盖项.
