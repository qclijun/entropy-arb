# Ticket 06 evidence — xdividend CLI + data adapters

Date: 2026-12-16 · Branch `feat/dividend-06-cli` on integration tip `0ad6df1`
(off dev/PR#1, tickets 01–05 merged).

## Deliverables

- `tools/xdividend.py` — thin read-only CLI: `--once` / `--duration` /
  `--out` / `--venues` / `--symbols` / `--cadence` / `--confirm-samples` /
  `--safety-margin` / `--min-base-yield` / `--tiers` mapped onto
  `DividendConfig` fields (absent args keep dataclass defaults; startup
  lines list the effective config and its digest). Each tick:
  `evaluate_with_alerts` → append JSON record to `<out>/dividend.jsonl`
  (config digest stamped on every record) → `format_human_summary()` +
  one `ALERT ...` line per new transition on stdout → recording plan →
  `<out>/symbols.txt` → alert state → `<out>/state.json`.
  Loop cadence is `DividendConfig.alert_cadence_sec` (default 10s);
  `--duration` stops before a tick that would start at/after the limit.
  Corrupt `state.json` → `WARN state_corrupt_restart_from_scratch ...`,
  fresh tracker, no crash (continuity re-confirms from zero, §6).
- `entropy_arb/cross/dividend_sources.py` — adapters (see honesty table).
- `deploy/systemd/entropy-xdividend.service` — example unit file only;
  nothing installed/enabled/started by this ticket. It documents starting
  a separate xcollect with its own `--out` against `symbols.txt`.
- Tests: `tests/test_dividend_sources.py` (19), `tests/test_dividend_cli.py`
  (19 offline + 1 `@pytest.mark.live` smoke, skipped by default).
- `scripts/check.sh` mypy enumeration += `dividend_sources.py`, `tools/xdividend.py`.

## Adapter honesty status (per source)

| Source | Status | Evidence |
|---|---|---|
| HL predicted funding (`predictedFundings`, HlPerp entry) | **verified-live-shape** | POST https://api.hyperliquid.xyz/info `{"type":"predictedFundings"}` fetched live 2026-12-16; fixture `tests/fixtures/hl-predicted-fundings-sample-2026-12-16.json` (BTC row verbatim). Builder-dex coins (`io:EWY`) are absent from the main-dex rows → UNKNOWN with reason, never 0. |
| HL asset ctxs (`metaAndAssetCtxs`, dex=io) | **verified-live-shape, partial** | Same endpoint fetched 2026-12-16; fixture `hl-meta-ctx-io-ewy-sample-2026-12-16.json` (io:EWY entry verbatim: funding `0.0000095709`, markPx `120.2`). Ctx carries **no** next-funding time → `settlement_ts=None` + `UNKNOWN:hl_ctx_no_next_funding_time`, not a guessed boundary. |
| Binance premiumIndex | **verified-live-shape** | GET https://fapi.binance.com/fapi/v1/premiumIndex?symbol=EWYUSDT fetched live 2026-12-16; fixture `binance-premium-index-ewyusdt-sample-2026-12-16.json` verbatim. `lastFundingRate` used as predicted next rate, source-ref stamped. |
| Feeds → LegQuote (`venues.discover(only={hl,binance})`, `HLFeed.snapshot`, Binance `depth5`) | **verified via repo code** | Snapshot tuple `(age_ms, bids, asks)` from `venues.py:211`/`cex.py:172`; HL `fast_levels=5` declared from `HLFeed` provenance (`fast`+`with_deep` attrs), undeclared HL → ticket-04 cap+flag. Live `--once` discovered `binance.EWY`, `hl-io.EWY`, `hl-xyz.EWY` (required_missing=[]). |
| Arcus corporate actions → EventRevision | **fixture/schema-only** | Shape = `maker/corporate.parse_actions` (verified by `tests/test_spy_corporate.py:74`); fixture `arcus-corporate-actions-sample.json` constructed on that schema (recorded spy fixture is an empty list). No cash amount in shape → component UNKNOWN/None. Live Arcus fetch attempted in smoke run and failed visibly in `sources` health (backoff/expiry machinery exercised, not hidden). |
| Issuer/OCC calendar pages → EventRevision | **UNKNOWN-fallback** | No clean public shape verified → `parse_issuer_calendar` returns `()` + `UNKNOWN:issuer_calendar_shape_unverified`. Fetcher seam (`CalendarPoller` injected fetch) is live; a parser needs a recorded sample per source. |
| Venue announcements → LegRule | **UNKNOWN-fallback (seam contract)** | `leg_rule_from_announcement` consumes a *normalized* mapping (documented adapter contract, not a claimed wire shape). `EXPLICIT_NONE` only when literally explicit; absent/vague → UNKNOWN. No per-venue announcement wire shape was verified live in this ticket. |
| Settled special funding rows | **fixture-only (seam contract)** | Normalized rows `{settlement_id, amount_per_share}`; missing id → ValueError (never fabricated), missing amount → None (UNKNOWN). Repo settled-rate fetchers (`venue_costs.hl_funding`) return `(ts, rate)`, not special amounts, so they cannot mint `SpecialFundingEntry` rows. |
| Calendar refresh mechanics | **implemented + tested offline** | `CalendarPoller`: 21d window helper, min-interval rate limit, exponential backoff, EXPIRED/ZERO-success health visible, far events retained in cache. |

## Test results

- `scripts/check.sh` exit 0: **1062 passed, 4 skipped** (1x live xdividend smoke `test_dividend_cli.py:409`, 1x Ondo sandbox creds `test_maker_ondo.py:293`, 2x spy sampled-depth `test_spy_gate.py:21,41`), 19 subtests passed; review-fix round on `feat/dividend-06-review-fixes` @ eb917d3 (integration tip unchanged, no merge needed).
  **mypy clean, 66 source files** (64 before + 2 new).
- `--once` e2e == library `evaluate` on identical injected view
  (tier/eligible/base_yield/seconds_left compared field-by-field).
- T05 through CLI: final at 00:00:44 UTC → `seconds_left == 1756`
  (00:30:00 deadline, zero margin); arrival 00:31 → eligible False,
  no transitions, no `FINAL_OPPORTUNITY` printed.
- CEX-only: health `INCOMPLETE`, `missing_market_ids` and plan gaps list
  `hl-io.EWY`/`hl-xyz.EWY`; missing predicted funding point in-window →
  `regular_funding_net=None`, eligible False.
- State: round-trip across two processes preserves continuity (3rd sample
  alerts once); corrupt state → warning + fresh tracker + valid JSONL/state.
- `symbols.txt` round-trips the real `tools/xcollect.load_symbols`
  (`{"EWY"}`), verified by importing the tool module in-test.
- Import surface: AST test over `tools/xdividend.py` imports (incl.
  `from entropy_arb.cross import execute` alias form) + source scan.
- Worktree quirk: `.venv` symlinked from the main checkout for
  `check.sh` (worktree has none), removed before commit and noted here.

## Mutation proofs (CODING_STANDARDS) - review-fix round

One-line mutations, each confirmed red, then restored from byte-identical
backup (harness cleared `__pycache__` between mutations; cadence-use row
re-run singly with sleep->999.0 for the clean assertion below). 51
mutation rows + 1 deletion row. Old rows #1/#7 were indistinguishable in
the first evidence (same test, same `rate is None` assertion); they are
rewritten here with distinct mutation points (old-1 faults the
prediction, old-7 faults only the FundingPoint conversion).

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

## Review-fix dispositions (two-axis review, 2026-12-16)

| Finding | Disposition |
|---|---|
| SPEC P1-1 missing-leg health on default path | FIXED: `required_markets_for` derives bases from discovery when no `--symbols` scope; builder plan gaps flow to health. Test: `test_default_path_without_symbols_reports_missing_hl_legs` (no --symbols). |
| SPEC P1-2 funding + leg rules unwired live | FIXED: `build_live_view` (injected fetchers) is the single tick-construction seam for `_live_main` and tests; per-market Binance premiumIndex / HL predictedFundings+ctx adapters -> FundingPoints on ordered-pair scenarios; `unknown_leg_rule` per in-scope event/market; no BTC probe. Test: `test_adapter_builder_view_evaluate_chain_missing_funding_blocks` (fixture payloads through CLI --once; no hand-made FundingPoint). |
| SPEC P2-3 settlement_ts=0 + dropped reasons | FIXED: `FundingPoint.settlement_ts` is now Optional; unknown stays None (only caller-supplied expected reaches a point), pred reasons ride `source_ref`, and `regular_funding_net` reports funding UNKNOWN for None settlements. Tests: hl_ctx + settlement-unknown/null-settlement-net mutation rows. |
| SPEC P2-4 poller config/backoff masked | FIXED: DividendConfig `source_poll_sec/source_backoff_base_sec/source_backoff_max_sec/source_max_age_sec` (digest-versioned); poller due-instant is post-success poll gap OR post-failure backoff, never masked. `within_calendar_window` DELETED (dead code; retention semantics forbid a cache window filter - see deletion row). Tests: backoff-governs-immediately, poll-governs-after-success, far-retention, seq-monotonic/no-churn. |
| SPEC P2-5 read-only + state config | FIXED: AST import test covers xdividend.py AND dividend_sources.py; runtime sys.modules test proves --once imports no `entropy_arb.cross.execute`; state restore verifies stored `config_version` == current digest, mismatch -> fresh tracker + `WARN state_config_mismatch...`. Tests added for both. |
| SPEC P2-6 RecordingConfig mapping | FIXED: `--pre-record-sec`/`--unlock-timeout-sec` -> `build_recording_config`, consumed by `build_live_view` plan building; startup lines list recording config + digest. Test: flag changes fields, digest and plan version/config_version. |
| STANDARDS P2 counts caliber | FIXED: counts below carry the skipped breakdown. |
| Smell: duplicated duration guard | FIXED: shared `duration_reached()` used by `run_loop` and `_live_main`; one mutation (duration-guard row) covers both loops. |
| Smell: Middle Man missing_required_markets | FIXED (deleted): callers/tests use `check_required_markets` directly; churn was one test + definition. |
| Smell: _KeyState private import | FIXED: public `make_key_state()` factory in dividend.py; CLI restore uses it. |
| Smell: seq=[0] name | FIXED: renamed `next_seq_box` throughout the live builder path. |

## Live smoke (manual, 2026-12-16)

`tools/xdividend.py --once --out /tmp/opencode/xdiv-live-test --venues hl,binance --symbols EWY`
→ rc 0; discovered all 3 required EWY markets; one JSONL record +
`state.json` + `symbols.txt` written; health OK with zero scores
(admissions/rules/scenarios unconfigured live → UNKNOWN by design, stated
in startup log); Arcus calendar fetch failure visible in the record's
`sources` health (NEVER_SUCCEEDED + backoff), HL/Binance funding probes
recorded. A repeatable version is the `@pytest.mark.live` test.
(Pre-review-fix smoke text kept for the record; the builder now wires
funding/leg-rules live - see dispositions above.)

## Uncovered / residual

- Live admissions, leg clocks, fees and exit evidence are **not**
  configured by the live provider (no verified live sources wired), so
  live runs produce observation/health output only - scores stay
  UNKNOWN/degraded until those seams are supplied. Leg rules ARE now
  attached live as explicit `unknown_leg_rule` and predicted funding
  IS wired into scenarios through `build_live_view` (review fix P1-2);
  both stay UNKNOWN with reasons visible rather than fabricated. This
  is honest by design, not a silent gap: startup log + JSONL reasons
  say so.
- Issuer/OCC calendar parsing and per-venue announcement wire shapes
  remain UNKNOWN-fallbacks pending recorded samples (see table).
- HL builder-dex predicted funding has no verified endpoint shape
  (`predictedFundings` main list excludes `io:EWY`; ctxs lacks settlement
  time) → UNKNOWN for hl-io/hl-xyz legs until HL documents one.
- EWY remains a timing/arithmetic sample only (spec Further Notes).
