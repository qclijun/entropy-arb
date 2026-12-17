# Ticket 07 evidence — machine metadata adapters + human-verified evidence pack

Date: 2026-12-17 (live fixture fetch day; UTC) · Branch `feat/dividend-07-impl`
on integration tip `7a78e19` (dev @ 7a78e19; no merge needed).

## Deliverables

- `entropy_arb/cross/dividend_metadata.py` — read-only machine adapters:
  `parse_binance_exchange_info`, `parse_binance_funding_rate`
  (`FundingRateParse`), `parse_hl_meta_and_asset_ctxs`, `parse_arcus_market`,
  `admission_evidence_from_spec`, `margin_pressure_input_from_spec`,
  `unknown_contract_spec`, read-only fetchers (`fetch_binance_exchange_info`,
  `fetch_binance_funding_rate`, `fetch_arcus_markets`,
  `fetch_arcus_corporate_actions`) and `SourceFetchError`.
- `entropy_arb/cross/dividend_evidence.py` — `load_security_master`,
  `load_fee_profile`, `load_evidence_pack`, `apply_evidence_inputs`,
  `input_sources_health` (+ per-source health helpers). Evidence pack format
  is documented below and in the module docstring.
- `entropy_arb/cross/dividend_events.py` — `AdmissionEvidence.leverage_direction`
  may be `None` (UNKNOWN) and `admit_pair` rejects missing/UNKNOWN direction
  (`leverage_direction_unknown`); existing default `"NONE"` preserved.
- `entropy_arb/cross/dividend.py` — `PairScenario.long_fee_bps/short_fee_bps`
  optional fields (backward-compatible); `evaluate` converts fee-profile bps
  to per-share fees at entry/exit VWAPs; explicit fee fields still win and
  missing rate stays `None` (UNKNOWN).
- `tools/xdividend.py` — `--security-master`, `--fee-profile`, `--evidence-dir`;
  startup line lists paths; input load warnings printed; `build_live_view`
  builds machine-metadata admissions when no explicit admissions are passed
  (Binance exchangeInfo, HL metaAndAssetCtxs reused from ctx fetcher, Arcus
  markets), records `metadata:<market_id>` health; `_live_main` appends pack
  revisions before scenarios so pack events get funding fetchers, applies
  pack/security/fee overlay, and uses `fetch_arcus_corporate_actions`
  (HTTP 400 message names status + market). Provider path in `main` applies
  the same overlay and emits `sources.evidence_pack/security_master/fee_profile`.
- `record/security_master.example.yaml`, `record/fee_profile.example.yaml`
  (examples; missing fields -> None/UNKNOWN, never 0).
- `scripts/check.sh` mypy enumeration += `dividend_metadata.py`,
  `dividend_evidence.py`.
- Fixtures (all trimmed verbatim with `_source` provenance):
  - `tests/fixtures/binance-exchange-info-ewyusdt-sample-2026-12-17.json`
    (GET exchangeInfo 2026-12-17T12:36Z; 1.21 MB full payload trimmed to
    `symbols=[EWYUSDT]`).
  - `tests/fixtures/binance-funding-rate-ewyusdt-sample-2026-12-17.json`
    (GET fundingRate?symbol=EWYUSDT&limit=100, 100 rows, 99 Regular + 1
    Special at fundingTime 1797296401002 rate -0.11567 mark 139.03).
  - `tests/fixtures/hl-meta-asset-ctxs-io-ewy-sample-2026-12-17.json` /
    `...-xyz-ewy-...json` (POST metaAndAssetCtxs io/xyz; trimmed to EWY
    universe+ctx entries verbatim).
  - `tests/fixtures/arcus-markets-spyusd-sample-2026-12-17.json` (GET
    /v1/markets; 92 markets, **EWY absent**, trimmed to SPY-USD entry).
  - `tests/fixtures/arcus-corporate-actions-ewy-400-sample-2026-12-17.json`
    (GET /v1/corporateActions/EWY-USD HTTP 400 body verbatim; SPY-USD 200
    with empty list at same time).
  - `tests/fixtures/evidence-pack-ewy/` — EWY timing/arithmetic regression
    sample pack (explicitly labeled `sample` in manifests/source_refs; not
    independent event verification).

## Adapter honesty status (per source)

| Source / adapter | Status | Evidence |
|---|---|---|
| Binance exchangeInfo → ContractSpec/AdmissionEvidence | **verified-live-shape** | EWYUSDT = TRADIFI_PERPETUAL/TRADING, base EWY, quote/margin USDT, LOT_SIZE.stepSize=0.01, MIN_NOTIONAL.notional=5, multiplier=Market.ct. Status/contractType/base/quote gates reject; missing filters stay None + reason; malformed/missing symbol -> UNKNOWN reason. |
| Binance premiumIndex (existing) | **verified-live-shape + UNKNOWN nextFundingTime test** | Reuses `binance_predicted_funding`; fixture 2026-12-16 has nextFundingTime -> settlement_ts; removing it leaves settlement_ts=None + UNKNOWN reason (no epoch 0). |
| Binance fundingRate → SpecialFundingEntry | **verified-live-shape** | 100-row fixture: only rateType Special becomes an entry; Regular counted (`regular_rows=99`) and **not** emitted as special cash; `settlement_id=binance:EWYUSDT:1797296401002:Special`, settlement_ts ms→s floor, amount = `-side*rate*mark` (long +16.0816…, short negative); missing markPrice -> amount None + reason; duplicate rows deduped by 04 key; malformed/missing fundingTime/unknown rateType visible reasons. |
| HL metaAndAssetCtxs | **verified-live-shape, partial by venue** | io:EWY szDecimals=2→qty_step=0.01, maxLeverage=25, marginTableId=25, ctx mark 124.53/funding 3.66834e-5/oracle 124.42; xyz:EWY szDecimals=3→0.001, 20, 20, mark 124.38. HL publishes no min notional -> `min_notional=None` + `hl_min_notional_unpublished`; 02 admission therefore rejects HL leg with `min_notional_unknown` until evidence supplies it. Absent coin/malformed -> UNKNOWN reason. |
| Arcus /v1/markets | **verified-live-shape (SPY) / EWY absent UNKNOWN** | SPY-USD fixture: baseAsset, fullAssetName, stepSize=1e-7, minOrderSize=0.001, minOrderNotional=5, effective taker 225 ppm→2.25 bps, maker 0, initial 0.02, maintenance 0.013334, nextFundingAt, upcomingCorporateActions=(), mark 704.68 -> AdmissionEvidence + explicit margin inputs (adverse move not published -> None). EWY absent from live 92 markets -> `arcus_market_absent:EWY-USD`, fields None. Missing fee/margin fields -> None + reasons. |
| Arcus corporateActions | **verified-live-shape 400/200, parser reused** | Live EWY-USD HTTP 400 body saved; `fetch_arcus_corporate_actions` raises `SourceFetchError("arcus_corporate_actions_http_400:EWY-USD")`; `CalendarPoller` health shows NEVER_SUCCEEDED + that reason (never silent). SPY-USD 200 empty accepted by existing `parse_arcus_actions`; EWY revision fixture remains fixture-only with UNKNOWN amount (no amount in shape). |
| security_master.yaml | **configured input, tested** | Example loads all EWY fields + per-venue native symbols; missing file/reasons visible; missing fields -> None + `security_master_missing_field:*`; bad types -> None + reason; `evidence_expires_ts` flows to 02 `evidence_expired` rejection; missing leverage_direction -> admission `leverage_direction_unknown`. |
| fee_profile.yaml | **configured input, tested** | Example binance 5 bps, hl 4.5 bps, arcus 2.25 bps; effective = taker*(1-discount); longest prefix wins (`hl-io` over `hl`); missing file/venue -> None; missing discount/bad range -> None + reason; evaluate computes per-share fees at VWAP and missing rate/venue degrades/blocks (fee_unknown). |
| Evidence pack import | **implemented, offline fixtures + CLI e2e** | Valid EWY sample pack loads 7 records (1 event, 2 rules, 2 clocks, 1 exit, 1 special) with raw snapshot SHA checks; bad SHA / missing source_ref / missing raw / outside root / missing file / schema invalid / parse error all skipped + visible in `sources.evidence_pack.rejected` and WARN log; vague compensation -> UNKNOWN; only literal EXPLICIT_NONE counts zero; expired rule accepted at load then blocked by 02 (`evidence_expired`); missing reliable/other costs not fabricated; clock local tz (America/New_York) converts to UTC preserving zone; pack rules replace live `unknown_leg_rule` placeholders; exit-only scenario gets explicit UNKNOWN funding point (not implicit zero); special attaches only to matching event/leg and same-second regular funding point survives. |
| EWY sample (timing/arithmetic) | **regression sample only** | T05: arrival 00:00:44 UTC -> effective deadline 00:30:00, seconds_left 1756, openable (with test-supplied HL min_notional=5 to exercise upgrade path); arrival revision at 00:31 -> 0 seconds / not openable / no prompts. T07: pack rules (FULL/FULL), special 16.0816, exit other costs explicit 0, fee-profile fees 0.2426715 -> net 3.9516985 within 1e-5 of 3.95170; duplicate special row unchanged. Not independent event validation. |
| CLI `--once` e2e | **tested** | Provider base view + `--evidence-dir --security-master --fee-profile` -> JSONL score matches library `evaluate(apply_evidence_inputs(...))` field-by-field (seconds_left 1756, eligible True, base/stress yield); bad SHA pack visible + ineligible; expired rule blocks; fee profile missing venue blocks; no security master -> event listed `no_admitted_pair`, no scores; live builder populates metadata admissions and health. |

## Evidence pack format (as implemented)

`--evidence-dir <dir>` reads normalized files; paths below are relative to `<dir>`:

```
events/*.json          EventRevision fields: revision_id, security_id, action_type,
                       batch, scope, ex_date (ISO), components[{kind,status,
                       amount_low,amount_high,currency}], announcement_status,
                       tz_name, published_ts, received_ts, received_seq,
                       verified_ts, effective_from_ts, effective_to_ts,
                       is_special, manual_watch, record_date, pay_date;
                       optional reviewed_by/reviewed_at (preserved in
                       EvidenceRecord metadata/health), source_ref,
                       raw_snapshot{path,sha256}
leg_rules/*.yaml       LegRule fields: event_id, venue, native_id, compensation
                       (FULL|PARTIAL|EXPLICIT_NONE|UNKNOWN; missing/vague ->
                       UNKNOWN, only literal EXPLICIT_NONE counts zero),
                       compensation_fraction, component_kinds,
                       eligibility_snapshot_ts, eligibility_verified,
                       exclusion_verified, basis, evidence_expires_ts,
                       verified_ts, received_ts, received_seq, source_ref,
                       raw_snapshot
clocks/*.json          LegClock fields incl. intervals [start_ts,end_ts] or
                       ISO start/end + tz_name (naive local converted by 03
                       interval_from_local, original tz retained), eligible,
                       increase_banned, halted, eligibility_snapshot_ts,
                       eligibility_verified, evidence_expires_ts,
                       regular_settlement_ts, special_settlement_ts, ex_ts,
                       us_open_ts, index_switch_ts, observed_unlock_ts,
                       received_seq, source_ref, raw_snapshot
exits/*.json           event_id, long_market_id, short_market_id,
                       expected_exit_ts, delayed_exit_ts, basis, reliable
                       (default false, never fabricated), normal_range_low/high,
                       other_incremental_costs (omitted -> None, blocks),
                       stress{comp_shortfall_per_share,
                       short_overcharge_per_share,
                       exit_spread_worsening_per_share}, source_ref,
                       raw_snapshot
special_funding/*.json event_id, venue, market_id, side (long/short or +/-1),
                       settlement_id, settlement_ts, amount_per_share (None
                       = UNKNOWN), kind=SPECIAL, source_ref, raw_snapshot
<source>/<id>/raw.*    raw snapshot files + manifest.json convention (no
                       credentials); raw_snapshot.path is relative to <dir>
                       and SHA256 must match (path outside root rejected).
```

Validation order per record: parse -> mapping -> `source_ref` present ->
`raw_snapshot` mapping + path under root + file exists + SHA256 match ->
category schema/domain constructors. Rejections are recorded in
`pack.records` with kind/path/source_ref/reasons and surfaced in
`sources.evidence_pack.rejected` + `WARN evidence_record_rejected ...`; records
never silently disappear. Missing pack/category dirs/loader files produce
visible reasons.

## Test results

- New tests: `tests/test_dividend_metadata.py` (24), `tests/test_dividend_evidence.py` (35) = **59 tests**, all offline fixtures (no network; sandbox conftest).
- Full `scripts/check.sh`: **1121 passed, 4 skipped**, 19 subtests passed; mypy clean in **68 source files** (66 before + 2 new).
  Skip breakdown: 1 live xdividend smoke `tests/test_dividend_cli.py:409` (`--run-live`), 1 Ondo sandbox credentials `tests/test_maker_ondo.py:293`, 2 spy sampled depth `tests/test_spy_gate.py:21,41`.
- Worktree quirk: temporary `.venv` symlink to the main checkout was created for `check.sh` and removed before commit (not committed).

## Mutation proofs (CODING_STANDARDS.md)

One-line mutations, each run against its named test, confirmed red, then restored from byte-identical backup (pycache cleared between runs). 54 effective rows (an initial row25 variant dropping only the long unknown point stayed green because the short leg remained UNKNOWN; replaced by the row25 shown below mutating both via `_unknown_point`).

| # | file:line | one-line mutation | failure observed | test |
|---|---|---|---|---|
| 1 | `entropy_arb/cross/dividend_events.py:490` | leverage_direction gate -> `if False:` | assert True is False (admitted) | test_security_master_missing_leverage_direction_blocks_admission |
| 2 | `entropy_arb/cross/dividend_evidence.py:177` | missing-field reason -> "" | AssertionError: issuer | test_security_master_missing_fields_stay_none_and_block_admission |
| 3 | `entropy_arb/cross/dividend_evidence.py:184` | bad-type lev_mult None -> 0.0 | assert 0.0 is None | test_security_master_bad_types_are_visible_none_not_zero |
| 4 | `entropy_arb/cross/dividend_evidence.py:827` | apply evidence_expires_ts -> None | assert None == 100 | test_security_master_expired_evidence_rejected_by_02_semantics |
| 5 | `entropy_arb/cross/dividend_evidence.py:198` | native_symbols value -> "WRONG" | assert 'WRONG' == 'EWYUSDT' | test_security_master_example_loads_expected_fields |
| 6 | `entropy_arb/cross/dividend_evidence.py:224` | effective fee ignores discount | 4.5 == 4.32 fails | test_fee_profile_missing_or_bad_fields_stay_unknown |
| 7 | `entropy_arb/cross/dividend_evidence.py:220` | missing discount returns taker | assert 5.0 is None | same |
| 8 | `entropy_arb/cross/dividend_evidence.py:222` | discount range check disabled | assert -1.0 is None | same |
| 9 | `entropy_arb/cross/dividend_evidence.py:238` | longest prefix -> shortest | 4.5 == 1.0 fails | test_fee_profile_longest_prefix_wins |
| 10 | `entropy_arb/cross/dividend_evidence.py:236` | missing venue -> 0.0 | assert 0.0 is None | test_fee_profile_missing_file_or_venue_is_none_never_zero |
| 11 | `entropy_arb/cross/dividend.py:467` | fee VWAP divisor 10000 -> 100 | 18.905 == 0.18905 fails | test_fee_profile_rates_compute_vwap_fees_and_missing_rate_blocks |
| 12 | `entropy_arb/cross/dividend.py:465` | missing fee rate returns 0.0 | assert 0.0 is None | same |
| 13 | `entropy_arb/cross/dividend_evidence.py:652` | missing_source_ref reason "" | assert False | test_evidence_pack_missing_raw_snapshot_or_source_ref_is_rejected |
| 14 | `entropy_arb/cross/dividend_evidence.py:375` | SHA mismatch check disabled | revisions non-empty | test_evidence_pack_sha_mismatch_is_rejected_with_visible_reason |
| 15 | `entropy_arb/cross/dividend_evidence.py:373` | missing raw file accepted | exits non-empty | test_evidence_pack_missing_raw_file_and_outside_root_rejected |
| 16 | `entropy_arb/cross/dividend_evidence.py:370` | outside-root check disabled | outside reason missing | same |
| 17 | `entropy_arb/cross/dividend_evidence.py:644` | parse_error record marked accepted | rejected count 1 != 2 | test_evidence_pack_schema_invalid_and_parse_error_visible |
| 18 | `entropy_arb/cross/dividend_evidence.py:663` | schema_invalid reason -> "dropped" | 'schema_invalid' not in reasons | same |
| 19 | `entropy_arb/cross/dividend_evidence.py:503` | vague compensation -> FULL | 'FULL' == 'UNKNOWN' fails | test_evidence_pack_vague_compensation_stays_unknown_not_full_nor_zero |
| 20 | `entropy_arb/cross/dividend_evidence.py:502` | EXPLICIT_NONE removed from allowed set | 'UNKNOWN' == 'EXPLICIT_NONE' fails | test_evidence_pack_explicit_none_only_when_literal |
| 21 | `entropy_arb/cross/dividend_evidence.py:391` | naive local tz treated as UTC | 1797274800 != 1797292800 | test_evidence_pack_clock_local_tz_converts_to_utc_preserving_zone |
| 22 | `entropy_arb/cross/dividend_evidence.py:543` | increase_banned -> () | seconds_left 3556 != 1756 | test_t05_ewy_timing_through_evidence_pack |
| 23 | `entropy_arb/cross/dividend_evidence.py:862` | applied exit other_costs -> None | eligible False is True | test_t05_ewy_timing_through_evidence_pack |
| 24 | `entropy_arb/cross/dividend_evidence.py:873` | applied special not appended | long_specials/special_net 0 not 16.0816 | test_evidence_pack_same_second_regular_funding_survives_special_entry |
| 25 | `entropy_arb/cross/dividend_evidence.py:844` | `_unknown_point` settlement_ts None -> 0 | regular_funding_net 0.0 is None | test_apply_exit_without_scenario_creates_unknown_funding_not_zero |
| 26 | `entropy_arb/cross/dividend_evidence.py:796` | live unknown rules not replaced | compensation UNKNOWN not FULL | test_pack_rules_replace_live_unknown_leg_rule_placeholders |
| 27 | `entropy_arb/cross/dividend_evidence.py:731` | health rejected filter inverted | rejected list [] | test_evidence_pack_sha_mismatch_is_rejected_with_visible_reason |
| 28 | `entropy_arb/cross/dividend_evidence.py:589` | exit reliable -> True always | reliable True is False | test_evidence_pack_exit_missing_reliable_and_other_costs_not_fabricated |
| 29 | `entropy_arb/cross/dividend_evidence.py:567` | missing other_costs -> 0.0 | 0.0 is None | same |
| 30 | `entropy_arb/cross/dividend_evidence.py:608` | side long -> -1 | specials side +1 count 0 | test_t07_arithmetic_through_evidence_pack_imports |
| 31 | `entropy_arb/cross/dividend_funding.py:133` | dedupe disabled | net 20.0333 != 3.9517 | test_t07_arithmetic_through_evidence_pack_imports |
| 32 | `entropy_arb/cross/dividend_metadata.py:280` | qty_step 10^-sz -> 10^sz | 100.0 != 0.01 | test_hl_meta_ctx_parses_sz_decimals_leverage_and_ctx_fields |
| 33 | `entropy_arb/cross/dividend_metadata.py:301` | HL min_notional None -> 1.0 | assert 1.0 is None | same |
| 34 | `entropy_arb/cross/dividend_metadata.py:179` | Binance stepSize -> 0.0 | 0.0 != 0.01 | test_binance_exchange_info_parses_verified_ewy_shape |
| 35 | `entropy_arb/cross/dividend_metadata.py:196` | status gate `status=="TRADING"` -> True | listing_ok True is False | test_binance_exchange_info_non_trading_or_unsupported_contract_rejected |
| 36 | `entropy_arb/cross/dividend_metadata.py:234` | Regular row skip disabled | unexpected reasons != () | test_binance_funding_rate_special_row_becomes_signed_special_entry |
| 37 | `entropy_arb/cross/dividend_metadata.py:246` | missing markPrice -> 0.0 | amount 0.0 is None | test_binance_funding_rate_missing_mark_is_unknown_not_zero |
| 38 | `entropy_arb/cross/dividend_metadata.py:244` | settlement_id drops rateType | id missing :Special | test_binance_funding_rate_special_row_becomes_signed_special_entry |
| 39 | `entropy_arb/cross/dividend_metadata.py:253` | amount sign flipped | -16.0816 != +16.0816 | same |
| 40 | `entropy_arb/cross/dividend_metadata.py:339` | ppm divisor 100 -> 1 | 225.0 != 2.25 | test_arcus_markets_parses_spy_fixture_fields |
| 41 | `entropy_arb/cross/dividend_metadata.py:319` | absent reason drops market name | AssertionError False | test_arcus_markets_ewy_absent_is_unknown_with_reason |
| 42 | `entropy_arb/cross/dividend_metadata.py:481` | 400 message -> generic arcus_error | http_400 substring missing | test_fetch_arcus_corporate_actions_reports_400_with_market |
| 43 | `entropy_arb/cross/dividend_sources.py:157` | settle None no longer incomplete | reasons empty (assert False) | test_binance_premium_index_missing_next_funding_time_stays_unknown |
| 44 | `tools/xdividend.py:509` | metadata admissions append -> pass | admissions 0 != 3 | test_live_builder_populates_machine_metadata_admissions_and_health |
| 45 | `tools/xdividend.py:508` | fetch error reason generic | metadata_fetch_error:TimeoutError missing | test_live_builder_metadata_timeout_is_visible_unknown |
| 46 | `tools/xdividend.py:199` | startup line drops security_master | 'security_master=s.yaml' not in out | test_cli_input_flags_listed_in_startup_and_parse |
| 47 | `tools/xdividend.py:746` | input warnings log disabled | 'evidence_record_rejected' not in out | test_cli_bad_pack_sha_is_visible_and_blocks_upgrade |
| 48 | `entropy_arb/cross/dividend_evidence.py:527` | rule evidence_expires_ts -> None | expired pack eligible True is False | test_cli_expired_pack_evidence_blocks_upgrade |
| 49 | `entropy_arb/cross/dividend_metadata.py:420` | admission security_id defaults "EWY" | scores non-empty (not []) | test_cli_metadata_admissions_without_security_master_reject_visible |
| 50 | `entropy_arb/cross/dividend_evidence.py:711` | exits bucket -> () | exits 0 != 1 | test_evidence_pack_example_loads_all_categories |
| 51 | `tools/xdividend.py:749` | provider overlay wiring `if False:` | StopIteration (eligible score missing) | test_cli_once_evidence_pack_matches_library_evaluate |
| 52 | `entropy_arb/cross/dividend_evidence.py:30` | add `from entropy_arb.cross import execute` | AssertionError: dividend_evidence.py | test_new_modules_keep_read_only_import_surface |
| 53 | `entropy_arb/cross/dividend_evidence.py:152` | security master missing reason -> () | assert False | test_security_master_missing_file_is_visible_unknown |
| 54 | `entropy_arb/cross/dividend_evidence.py:687` | evidence dir missing reason -> () | assert False | test_evidence_pack_missing_dir_is_visible |

## Uncovered / residual

- **HL minimum notional is not published** by metaAndAssetCtxs: adapter keeps
  `min_notional=None` + reason and 02 admission rejects HL legs with
  `min_notional_unknown`. The EWY sample CLI test uses an explicit test-only
  `min_notional=5.0` on the HL admission to exercise the full upgrade path;
  production/live runs will not admit HL until a human-verified source
  supplies the minimum. Honest gap, not hidden.
- **Arcus EWY is currently absent** from `/v1/markets` (92 markets) and
  `/v1/corporateActions/EWY-USD` returns HTTP 400: EWY Arcus metadata is
  UNKNOWN with visible reasons; the SPY-USD fixture verifies the Arcus shape
  only. No amount field exists in corporateActions shape (still UNKNOWN).
- Binance fundingRate special entries are implemented/tested as an adapter
  and consumed via evidence pack `special_funding/*.json`; automatic
  attachment of the whole historical fundingRate response to live scenarios
  is intentionally not wired (no event-window filter yet; would risk counting
  historical specials).
- Margin **adverse move** is not published by any adapter -> None/UNKNOWN;
  `margin_pressure_input_from_spec` provides published maintenance/initial
  amounts only (adverse move remains UNKNOWN).
- Special funding records in a pack without a matching event/leg scenario
  (or exits record) cannot attach (no pair context); the sample pack includes
  exits. Pack `reviewed_by/reviewed_at` is preserved in EvidenceRecord/health
  (not added to domain EventRevision).
- Issuer/OCC HTML/PDF parsers and independent event validation remain ticket
  08; EWY sample is timing/arithmetic regression only.
- No live `xdividend --once` smoke was run with the new metadata fetchers
  inside this ticket (fixtures were fetched live with curl on 2026-12-17 and
  saved with provenance; tests are offline).
