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
- Tests: `tests/test_dividend_sources.py` (16), `tests/test_dividend_cli.py`
  (11 offline + 1 `@pytest.mark.live` smoke, skipped by default).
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

- `scripts/check.sh` exit 0: **1051 passed, 4 skipped** (live xdividend
  smoke, Ondo sandbox creds, 2× spy sampled-depth), 19 subtests passed;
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

## Mutation proofs (CODING_STANDARDS)

One-line mutations, each confirmed red, then reverted:

| # | Mutation (file) | Red test / failure |
|---|---|---|
| 1 | missing-coin HL rate `None→0.0` (dividend_sources) | `test_hl_predicted_missing_coin_is_unknown_never_zero`: `assert (0.0 is None)` |
| 2 | HL ctx settlement reason dropped | `test_hl_ctx_funding_has_rate_and_mark_but_no_settlement_time`: assert False |
| 3 | HL provenance `HL_FAST_LEVELS→None` | `test_hl_feed_provenance_declares_fast_levels_binance_does_not`: `assert None == 5` |
| 4 | absent compensation default `UNKNOWN→EXPLICIT_NONE` | `test_leg_rule_explicit_none_only_when_explicit`: `'EXPLICIT_NONE' == 'UNKNOWN'` |
| 5 | issuer reasons `→ ()` | `test_issuer_calendar_unverified_shape_is_explicit_unknown`: assert False |
| 6 | special amount `None→0.0` | `test_special_entries_need_id_and_dedupe_by_key`: `assert 0.0 is None` |
| 7 | predicted→point rate `None→0.0` | `test_hl_predicted_missing_coin…`: `assert 0.0 is None` |
| 8 | poller rate-limit `→ <0` (never limits) | `test_poller_rate_limit_backoff_and_expiry…`: `assert 2 == 1` (fetch count) |
| 9 | poller backoff `now+backoff→now` | same test: `assert ...401 == (...7201)+60`. NB the 3600s rate limit also suppresses the +30s retry — requirement vs mechanism noted; the `next_retry_ts` equality is the single-point backoff check. |
| 10 | poller expiry status `EXPIRED→OK` | same test: `assert 'OK' == 'EXPIRED'` |
| 11 | corrupt state `return fresh→raise` (xdividend) | `test_corrupt_state_recovers…`: `JSONDecodeError` propagates |
| 12 | add `from entropy_arb.cross import execute` (xdividend) | `test_cli_import_surface_has_no_order_path`: `'execute' not in '…entropy_arb.cross.execute…'` |
| 13 | symbols.txt write `→ ""` | `test_symbols_txt_round_trips_load_symbols`: `assert set() == {'EWY'}` |
| 14 | `--tiers` ignored in build_config | `test_cli_config_digest_matches_dataclass_defaults`: tiers tuple mismatch |

## Live smoke (manual, 2026-12-16)

`tools/xdividend.py --once --out /tmp/opencode/xdiv-live-test --venues hl,binance --symbols EWY`
→ rc 0; discovered all 3 required EWY markets; one JSONL record +
`state.json` + `symbols.txt` written; health OK with zero scores
(admissions/rules/scenarios unconfigured live → UNKNOWN by design, stated
in startup log); Arcus calendar fetch failure visible in the record's
`sources` health (NEVER_SUCCEEDED + backoff), HL/Binance funding probes
recorded. A repeatable version is the `@pytest.mark.live` test.

## Uncovered / residual

- Live admissions, leg-rule evidence and pair scenarios are **not**
  configured by the live provider (no verified live sources wired), so
  live runs produce observation/health output only — scores stay
  UNKNOWN/degraded until those seams are supplied. This is honest by
  design, not a silent gap: startup log + JSONL reasons say so.
- Issuer/OCC calendar parsing and per-venue announcement wire shapes
  remain UNKNOWN-fallbacks pending recorded samples (see table).
- HL builder-dex predicted funding has no verified endpoint shape
  (`predictedFundings` main list excludes `io:EWY`; ctxs lacks settlement
  time) → UNKNOWN for hl-io/hl-xyz legs until HL documents one.
- EWY remains a timing/arithmetic sample only (spec Further Notes).
