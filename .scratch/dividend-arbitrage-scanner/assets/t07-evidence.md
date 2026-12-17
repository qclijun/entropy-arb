# Ticket 07 evidence — machine metadata adapters + human-verified evidence pack

Date: 2026-12-17 (live fixture fetch day; UTC; review-fix round 2026-12-17) ·
Branch `feat/dividend-07-review-fixes` on integration tip `1a210ce`
(integration ref not moved; no merge needed).

## Deliverables

- `entropy_arb/cross/dividend_metadata.py` — read-only machine adapters:
  `parse_binance_exchange_info`, `parse_binance_funding_rate`
  (`FundingRateParse`), `parse_hl_meta_and_asset_ctxs`, `parse_arcus_market`,
  `admission_evidence_from_spec`, `margin_pressure_input_from_spec`,
  `unknown_contract_spec`, read-only fetchers (review fixes: listing gate
  passed into `AdmissionEvidence.listing_ok`, Arcus fee/margin wiring in
  `build_live_view`) (`fetch_binance_exchange_info`,
  `fetch_binance_funding_rate`, `fetch_arcus_markets`,
  `fetch_arcus_corporate_actions`) and `SourceFetchError`.
- `entropy_arb/cross/dividend_evidence.py` — `load_security_master`,
  `load_fee_profile`, `load_evidence_pack`, `apply_evidence_inputs`,
  `input_sources_health` (+ per-source health helpers); review fixes: shared
  `_read_yaml_root` scaffold, required pack time/sequence fields, 8 MiB file
  size cap, unmatched-special visibility, listing-gate overlay protection. Evidence pack format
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
| Evidence pack import | **implemented, offline fixtures + CLI e2e** | Missing/None `published_ts`/`received_ts`/`received_seq` now schema-rejected (never 0); unmatched special funding visible in health/WARN; 8 MiB size cap before hash/read. Valid EWY sample pack loads 7 records (1 event, 2 rules, 2 clocks, 1 exit, 1 special) with raw snapshot SHA checks; bad SHA / missing source_ref / missing raw / outside root / missing file / schema invalid / parse error all skipped + visible in `sources.evidence_pack.rejected` and WARN log; vague compensation -> UNKNOWN; only literal EXPLICIT_NONE counts zero; expired rule accepted at load then blocked by 02 (`evidence_expired`); missing reliable/other costs not fabricated; clock local tz (America/New_York) converts to UTC preserving zone; pack rules replace live `unknown_leg_rule` placeholders; exit-only scenario gets explicit UNKNOWN funding point (not implicit zero); special attaches only to matching event/leg and same-second regular funding point survives. |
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

Required time/sequence fields (missing or `None` rejects the record, never 0):
events `published_ts`, `received_ts`, `received_seq`; leg_rules `received_ts`,
`received_seq`; clocks `received_seq`. Size cap: record files and raw snapshots
must be <= `MAX_EVIDENCE_FILE_BYTES` (default 8 MiB; configurable via
`load_evidence_pack(..., max_file_bytes=...)`), checked with `stat()` before
hash/read (`record_file_too_large` / `raw_snapshot_too_large`).

Validation order per record: parse -> mapping -> `source_ref` present ->
`raw_snapshot` mapping + path under root + file exists + size cap + SHA256 match ->
category schema/domain constructors (including required time/sequence fields). Rejections are recorded in
`pack.records` with kind/path/source_ref/reasons and surfaced in
`sources.evidence_pack.rejected` + `WARN evidence_record_rejected ...`; records
never silently disappear. Missing pack/category dirs/loader files produce
visible reasons.

## Test results

- Ticket 07 suites: `tests/test_dividend_metadata.py` (24) + `tests/test_dividend_evidence.py` (72 cases; 35 original + 37 review-fix cases) = **96 cases**, all offline fixtures (no network; sandbox conftest).
- Test counts (exact command, run from this worktree repo root): `scripts/check.sh`
  - Worktree `div-fix07` with `.venv` symlink to the main checkout and without `logs/`:
    **1158 passed, 4 skipped**, 19 subtests passed; mypy clean in **68 source files**.
    Skips: `tests/test_dividend_cli.py:409` (live smoke, `--run-live`), `tests/test_maker_ondo.py:293` (sandbox Ondo credentials), `tests/test_spy_gate.py:21,41` (`sampled depth not present`).
  - Same checkout with gitignored `logs/spy-depth.csv` present (temporary `logs` symlink to main checkout):
    **1160 passed, 2 skipped**, 19 subtests passed; mypy clean in **68 source files**. The 2 extra passes are the `test_spy_gate.py` tests; only the live and Ondo skips remain.
  - Conditional skip explanation: `tests/test_spy_gate.py` skips via `skipif(not os.path.exists(root/logs/spy-depth.csv))`; `logs/` is gitignored (present in the main checkout, absent in a fresh worktree), so a fresh worktree reports 2 additional skips. `tests/test_dividend_metadata.py` (24) + `tests/test_dividend_evidence.py` (72 cases) = 96 cases, all offline fixtures (no network; sandbox conftest).
## Review fix dispositions (two-axis review)

| # | Severity | Finding | Disposition / test |
|---|---|---|---|
| 1 | P1 | security-master overlay cleared machine listing gate | `AdmissionEvidence.listing_ok` carries the machine gate (`admission_evidence_from_spec`); `admit_pair` rejects `listing_not_ok:<market_id>`; `apply_evidence_inputs` preserves `verified_ts`/`listing_ok` when listing failed and keeps the failure reason in `source_ref`. Tests: `test_security_master_overlay_does_not_resurrect_failed_listing_gate` (failed SETTLING stays unverified/rejected; valid TRADING control admits with master fields), `test_security_master_overlay_sets_field[*]`. Mutation rows 55-59 (listing gate/overlay protection) and 93 (listing reason kept in source_ref); identity/machine field overlay rows 60-65 and 94-100. |
| 2 | P1 | pack missing `published_ts`/`received_ts`/`received_seq` silently defaulted to 0 | `_req_int` requires present non-null ints for event `published_ts`/`received_ts`/`received_seq`, leg-rule `received_ts`/`received_seq`, clock `received_seq`; missing/None -> `schema_invalid:ValueError:missing required integer field <field>` in `rejected` + `WARN evidence_record_rejected`. Tests: `test_evidence_pack_missing_time_sequence_fields_rejected[*]`, `test_evidence_pack_null_time_sequence_fields_rejected[*]`. Mutation rows 77-83. |
| 3 | P2 | unmatched `special_funding` dropped silently | `apply_evidence_inputs` records unmatched records in `DividendView.unapplied_evidence` as `special_funding_unmatched:<event_id>:<market_id>:side=<+1/-1>:<settlement_id>`; `evaluate` adds `evidence_unapplied:*` to `DataHealth.reasons`; CLI merges into `sources.evidence_pack.unapplied` and logs `WARN evidence_unapplied ...`. Tests: `test_evidence_pack_unmatched_special_funding_visible_reason`, `test_cli_unmatched_special_funding_in_sources_and_warn`. Mutation rows 84-86. |
| 4 | P2 | Arcus fee/margin inputs parse-only; `maker_bps` unclear | `build_live_view` keeps metadata specs and wires: Arcus `taker_fee_bps` -> `PairScenario.long_fee_bps/short_fee_bps` (fee path), `maintenance_margin_fraction`/`initial_margin_fraction` + mark -> `MarginPressureInput` (adverse move remains `None` -> `margin_pressure_unknown` + `margin_input_unknown:adverse_move` visible); metadata health exposes fee/margin fields. Fee-profile overlay only overrides when the profile has a rate, so a metadata fee is not wiped by an absent venue. `maker_fee_bps`/`maker_bps` kept and documented as profile-completeness only: v1 entries/exits are taker-only VWAP walks. Tests: `test_live_builder_wires_arcus_long_leg_fee_bps`, `..._short_leg_fee_bps`, `..._margin_inputs_unknown_visible`; mutation rows 89-92 and 102-103. |
| 5 | P1 | mutation proofs missing for cited gates/tests | 49 new one-line mutation rows (55-103) re-run on this branch; original 54 rows (1-54) mapped to current file:line. Each row records mutation point, expected failure and distinct test; full table below. |
| 6 | P1 | report number caliber (1121/4 vs 1123/2) | Test results below now quote the exact command, this checkout's counts with and without gitignored `logs/spy-depth.csv`, and the conditional `test_spy_gate.py` skip reason. |
| 7 | P2 | no cap before reading/hashing pack files | `MAX_EVIDENCE_FILE_BYTES = 8 MiB` (default, configurable via `load_evidence_pack(..., max_file_bytes=...)`); record files are stat-checked before hashing/reading and raw snapshots before hashing; oversized -> rejected `record_file_too_large:<size>><max>` / `raw_snapshot_too_large:<rel>:<size>><max>` with no full read; `_sha256_file` streams 64 KiB chunks. Tests: `test_evidence_pack_oversized_record_file_rejected_visible`, `test_evidence_pack_configurable_max_file_bytes_rejects`, `test_evidence_pack_oversized_raw_snapshot_rejected`. Mutation rows 87-88. |
| 8 | P2 | smells: duplicated loader scaffold; venue dispatch duplicate | Security-master/fee-profile loaders share `_read_yaml_root` (same reason strings; tests unchanged; mutation proofs rows 53-54). Venue dispatch in `build_live_view` vs `predicted_for` left separate: metadata fetch (exchangeInfo/metaAndAssetCtxs/markets, per-venue ContractSpec) and predicted-funding fetch (premiumIndex/predictedFundings+ctx fallback, per-market PredictedFunding) have different cache keys, fallbacks and UNKNOWN provenance; dedupe would obscure those branches - recorded skip, no churn. |

Worktree quirk: temporary `.venv` symlink to the main checkout (and temporarily `logs` symlink for the with-logs count) was created for `check.sh` and removed before commit (neither committed).

## Mutation proofs (CODING_STANDARDS.md)

One-line mutations, each run against its named test, confirmed red, then restored from byte-identical backup (pycache cleared between runs). 103 effective rows (an initial row25 variant dropping only the long unknown point stayed green because the short leg remained UNKNOWN; replaced by the row25 shown below mutating both via `_unknown_point`).

| # | file:line | one-line mutation | failure observed | test |
|---|---|---|---|---|
| 1 | `entropy_arb/cross/dividend_events.py:494` | leverage_direction gate -> `if False:` | assert True is False (admitted) | test_security_master_missing_leverage_direction_blocks_admission |
| 2 | `entropy_arb/cross/dividend_evidence.py:192` | missing-field reason -> "" | AssertionError: issuer | test_security_master_missing_fields_stay_none_and_block_admission |
| 3 | `entropy_arb/cross/dividend_evidence.py:199` | bad-type lev_mult None -> 0.0 | assert 0.0 is None | test_security_master_bad_types_are_visible_none_not_zero |
| 4 | `entropy_arb/cross/dividend_evidence.py:893` | apply evidence_expires_ts -> None | assert None == 100 | test_security_master_expired_evidence_rejected_by_02_semantics |
| 5 | `entropy_arb/cross/dividend_evidence.py:213` | native_symbols value -> "WRONG" | assert 'WRONG' == 'EWYUSDT' | test_security_master_example_loads_expected_fields |
| 6 | `entropy_arb/cross/dividend_evidence.py:239` | effective fee ignores discount | 4.5 == 4.32 fails | test_fee_profile_missing_or_bad_fields_stay_unknown |
| 7 | `entropy_arb/cross/dividend_evidence.py:235` | missing discount returns taker | assert 5.0 is None | same |
| 8 | `entropy_arb/cross/dividend_evidence.py:237` | discount range check disabled | assert -1.0 is None | same |
| 9 | `entropy_arb/cross/dividend_evidence.py:253` | longest prefix -> shortest | 4.5 == 1.0 fails | test_fee_profile_longest_prefix_wins |
| 10 | `entropy_arb/cross/dividend_evidence.py:251` | missing venue -> 0.0 | assert 0.0 is None | test_fee_profile_missing_file_or_venue_is_none_never_zero |
| 11 | `entropy_arb/cross/dividend.py:470` | fee VWAP divisor 10000 -> 100 | 18.905 == 0.18905 fails | test_fee_profile_rates_compute_vwap_fees_and_missing_rate_blocks |
| 12 | `entropy_arb/cross/dividend.py:468` | missing fee rate returns 0.0 | assert 0.0 is None | same |
| 13 | `entropy_arb/cross/dividend_evidence.py:693` | missing_source_ref reason "" | assert False | test_evidence_pack_missing_raw_snapshot_or_source_ref_is_rejected |
| 14 | `entropy_arb/cross/dividend_evidence.py:407` | SHA mismatch check disabled | revisions non-empty | test_evidence_pack_sha_mismatch_is_rejected_with_visible_reason |
| 15 | `entropy_arb/cross/dividend_evidence.py:400` | missing raw file accepted | exits non-empty | test_evidence_pack_missing_raw_file_and_outside_root_rejected |
| 16 | `entropy_arb/cross/dividend_evidence.py:397` | outside-root check disabled | outside reason missing | same |
| 17 | `entropy_arb/cross/dividend_evidence.py:685` | parse_error record marked accepted | rejected count 1 != 2 | test_evidence_pack_schema_invalid_and_parse_error_visible |
| 18 | `entropy_arb/cross/dividend_evidence.py:704` | schema_invalid reason -> "dropped" | 'schema_invalid' not in reasons | same |
| 19 | `entropy_arb/cross/dividend_evidence.py:543` | vague compensation -> FULL | 'FULL' == 'UNKNOWN' fails | test_evidence_pack_vague_compensation_stays_unknown_not_full_nor_zero |
| 20 | `entropy_arb/cross/dividend_evidence.py:542` | EXPLICIT_NONE removed from allowed set | 'UNKNOWN' == 'EXPLICIT_NONE' fails | test_evidence_pack_explicit_none_only_when_literal |
| 21 | `entropy_arb/cross/dividend_evidence.py:423` | naive local tz treated as UTC | 1797274800 != 1797292800 | test_evidence_pack_clock_local_tz_converts_to_utc_preserving_zone |
| 22 | `entropy_arb/cross/dividend_evidence.py:583` | increase_banned -> () | seconds_left 3556 != 1756 | test_t05_ewy_timing_through_evidence_pack |
| 23 | `entropy_arb/cross/dividend_evidence.py:932` | applied exit other_costs -> None | eligible False is True | test_t05_ewy_timing_through_evidence_pack |
| 24 | `entropy_arb/cross/dividend_evidence.py:944` | applied special not appended | long_specials/special_net 0 not 16.0816 | test_evidence_pack_same_second_regular_funding_survives_special_entry |
| 25 | `entropy_arb/cross/dividend_evidence.py:914` | `_unknown_point` settlement_ts None -> 0 | regular_funding_net 0.0 is None | test_apply_exit_without_scenario_creates_unknown_funding_not_zero |
| 26 | `entropy_arb/cross/dividend_evidence.py:861` | live unknown rules not replaced | compensation UNKNOWN not FULL | test_pack_rules_replace_live_unknown_leg_rule_placeholders |
| 27 | `entropy_arb/cross/dividend_evidence.py:789` | health rejected filter inverted | rejected list [] | test_evidence_pack_sha_mismatch_is_rejected_with_visible_reason |
| 28 | `entropy_arb/cross/dividend_evidence.py:629` | exit reliable -> True always | reliable True is False | test_evidence_pack_exit_missing_reliable_and_other_costs_not_fabricated |
| 29 | `entropy_arb/cross/dividend_evidence.py:607` | missing other_costs -> 0.0 | 0.0 is None | same |
| 30 | `entropy_arb/cross/dividend_evidence.py:648` | side long -> -1 | specials side +1 count 0 | test_t07_arithmetic_through_evidence_pack_imports |
| 31 | `entropy_arb/cross/dividend_funding.py:133` | dedupe disabled | net 20.0333 != 3.9517 | test_t07_arithmetic_through_evidence_pack_imports |
| 32 | `entropy_arb/cross/dividend_metadata.py:282` | qty_step 10^-sz -> 10^sz | 100.0 != 0.01 | test_hl_meta_ctx_parses_sz_decimals_leverage_and_ctx_fields |
| 33 | `entropy_arb/cross/dividend_metadata.py:303` | HL min_notional None -> 1.0 | assert 1.0 is None | same |
| 34 | `entropy_arb/cross/dividend_metadata.py:181` | Binance stepSize -> 0.0 | 0.0 != 0.01 | test_binance_exchange_info_parses_verified_ewy_shape |
| 35 | `entropy_arb/cross/dividend_metadata.py:198` | status gate `status=="TRADING"` -> True | listing_ok True is False | test_binance_exchange_info_non_trading_or_unsupported_contract_rejected |
| 36 | `entropy_arb/cross/dividend_metadata.py:236` | Regular row skip disabled | unexpected reasons != () | test_binance_funding_rate_special_row_becomes_signed_special_entry |
| 37 | `entropy_arb/cross/dividend_metadata.py:248` | missing markPrice -> 0.0 | amount 0.0 is None | test_binance_funding_rate_missing_mark_is_unknown_not_zero |
| 38 | `entropy_arb/cross/dividend_metadata.py:246` | settlement_id drops rateType | id missing :Special | test_binance_funding_rate_special_row_becomes_signed_special_entry |
| 39 | `entropy_arb/cross/dividend_metadata.py:255` | amount sign flipped | -16.0816 != +16.0816 | same |
| 40 | `entropy_arb/cross/dividend_metadata.py:341` | ppm divisor 100 -> 1 | 225.0 != 2.25 | test_arcus_markets_parses_spy_fixture_fields |
| 41 | `entropy_arb/cross/dividend_metadata.py:321` | absent reason drops market name | AssertionError False | test_arcus_markets_ewy_absent_is_unknown_with_reason |
| 42 | `entropy_arb/cross/dividend_metadata.py:484` | 400 message -> generic arcus_error | http_400 substring missing | test_fetch_arcus_corporate_actions_reports_400_with_market |
| 43 | `entropy_arb/cross/dividend_sources.py:157` | settle None no longer incomplete | reasons empty (assert False) | test_binance_premium_index_missing_next_funding_time_stays_unknown |
| 44 | `tools/xdividend.py:521` | metadata admissions append -> pass | admissions 0 != 3 | test_live_builder_populates_machine_metadata_admissions_and_health |
| 45 | `tools/xdividend.py:519` | fetch error reason generic | metadata_fetch_error:TimeoutError missing | test_live_builder_metadata_timeout_is_visible_unknown |
| 46 | `tools/xdividend.py:200` | startup line drops security_master | 'security_master=s.yaml' not in out | test_cli_input_flags_listed_in_startup_and_parse |
| 47 | `tools/xdividend.py:784` | input warnings log disabled | 'evidence_record_rejected' not in out | test_cli_bad_pack_sha_is_visible_and_blocks_upgrade |
| 48 | `entropy_arb/cross/dividend_evidence.py:567` | rule evidence_expires_ts -> None | expired pack eligible True is False | test_cli_expired_pack_evidence_blocks_upgrade |
| 49 | `entropy_arb/cross/dividend_metadata.py:422` | admission security_id defaults "EWY" | scores non-empty (not []) | test_cli_metadata_admissions_without_security_master_reject_visible |
| 50 | `entropy_arb/cross/dividend_evidence.py:768` | exits bucket -> () | exits 0 != 1 | test_evidence_pack_example_loads_all_categories |
| 51 | `tools/xdividend.py:787` | provider overlay wiring `if False:` | StopIteration (eligible score missing) | test_cli_once_evidence_pack_matches_library_evaluate |
| 52 | `entropy_arb/cross/dividend_evidence.py:30` | add `from entropy_arb.cross import execute` | AssertionError: dividend_evidence.py | test_new_modules_keep_read_only_import_surface |
| 53 | `entropy_arb/cross/dividend_evidence.py:72` | `label}_missing:{p}` reason -> `""` | assert False (missing reason) | test_security_master_missing_file_is_visible_unknown |
| 54 | `entropy_arb/cross/dividend_evidence.py:735` | `evidence_dir_missing:{root}` reason -> `""` | assert False (missing reason) | test_evidence_pack_missing_dir_is_visible |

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
  cannot attach (no pair context); they are no longer dropped: they appear in
  `view.unapplied_evidence`, `EvaluationResult.health.reasons`
  (`evidence_unapplied:*`), `sources.evidence_pack.unapplied` and a WARN log.
  Pack `reviewed_by/reviewed_at` is preserved in EvidenceRecord/health (not
  added to domain EventRevision).
- `maker_fee_bps` (Arcus) / `maker_bps` (fee profile) are parsed/validated for
  completeness but unused by evaluate in v1 (taker-only VWAP entries/exits);
  documented in the module/fixture comments. Size cap is configurable through
  the loader keyword, not a new CLI flag (scope fence).
- Issuer/OCC HTML/PDF parsers and independent event validation remain ticket
  08; EWY sample is timing/arithmetic regression only.
- No live `xdividend --once` smoke was run with the new metadata fetchers
  inside this ticket (fixtures were fetched live with curl on 2026-12-17 and
  saved with provenance; tests are offline).
| 55 | `entropy_arb/cross/dividend_metadata.py:412` | `if not spec.listing_ok:` -> `if False:` | AssertionError: assert 100 is None \| E + where 100 = AdmissionEvidence(market_id='binance.EWY', native_symbol='EWYUSDT', security_id='EWY', issuer='iShares', share_class='...=None | test_binance_exchange_info_non_trading_or_unsupported_contract_rejected |
| 56 | `entropy_arb/cross/dividend_metadata.py:431` | `listing_ok=spec.listing_ok)` -> `listing_ok=True)` | AssertionError: assert True is False \| E + where True = AdmissionEvidence(market_id='binance.EWY', native_symbol='EWYUSDT', security_id='EWY', issuer='iShares', share_class='...s= | test_security_master_overlay_does_not_resurrect_failed_listing_gate |
| 57 | `entropy_arb/cross/dividend_events.py:502` | `if not ev.listing_ok:` -> `if False:` | assert False \| E + where False = any(<generator object test_security_master_overlay_does_not_resurrect_failed_listing_gate.<locals>.<genexpr> at 0x76f431120fb0>); FAILED test_divi | test_security_master_overlay_does_not_resurrect_failed_listing_gate |
| 58 | `entropy_arb/cross/dividend_evidence.py:891` | `verified_ts=(fields["verified_ts"] if a.listing_ok                              else a.verified_ts),` -> `verified_ts=fields["verified_ts"],` | AssertionError: assert 1797206400 is None \| E + where 1797206400 = AdmissionEvidence(market_id='binance.EWY', native_symbol='EWYUSDT', security_id='EWY', issuer='iShares', share_c | test_security_master_overlay_does_not_resurrect_failed_listing_gate |
| 59 | `entropy_arb/cross/dividend_evidence.py:897` | `listing_ok=a.listing_ok,` -> `listing_ok=True,` | AssertionError: assert True is False \| E + where True = AdmissionEvidence(market_id='binance.EWY', native_symbol='EWYUSDT', security_id='EWY', issuer='iShares', share_class='...fo | test_security_master_overlay_does_not_resurrect_failed_listing_gate |
| 60 | `entropy_arb/cross/dividend_evidence.py:891` | `verified_ts=(fields["verified_ts"] if a.listing_ok                              else a.verified_ts),` -> `verified_ts=None,` | assert None == 1234; FAILED test_dividend_evidence.py::test_security_master_overlay_sets_field[verified_ts-1234] | test_security_master_overlay_sets_field[verified_ts-1234] |
| 61 | `entropy_arb/cross/dividend_evidence.py:894` | `native_symbol=(fields["native_symbol"]                                if fields["native_symbol"] is not None                                else a.native_symbol),` -> `native_symbol=a.native_symbol,` | AssertionError: assert 'EWYUSDT' == 'MASTER_EWY' \| E - MASTER_EWY \| E + EWYUSDT | test_security_master_overlay_sets_field[native_symbol-MASTER_EWY] |
| 62 | `entropy_arb/cross/dividend_evidence.py:898` | `source_ref=_join_refs(                     a.source_ref or "", str(fields["source_ref"] or ""))))` -> `source_ref=a.source_ref))` | assert False \| E + where False = all(<generator object test_security_master_overlay_sets_field.<locals>.<genexpr> at 0x70590e0292f0>); FAILED test_dividend_evidence.py::test_secur | test_security_master_overlay_sets_field[source_ref-expected9] |
| 63 | `entropy_arb/cross/dividend_metadata.py:428` | `qty_step=spec.qty_step, min_notional=spec.min_notional,` -> `qty_step=None, min_notional=spec.min_notional,` | assert None == 0.01; FAILED test_dividend_evidence.py::test_security_master_overlay_sets_field[qty_step-0.01] | test_security_master_overlay_sets_field[qty_step-0.01] |
| 64 | `entropy_arb/cross/dividend_metadata.py:428` | `qty_step=spec.qty_step, min_notional=spec.min_notional,` -> `qty_step=spec.qty_step, min_notional=None,` | assert None == 5.0; FAILED test_dividend_evidence.py::test_security_master_overlay_sets_field[min_notional-5.0] | test_security_master_overlay_sets_field[min_notional-5.0] |
| 65 | `entropy_arb/cross/dividend_metadata.py:427` | `economic_multiplier=spec.economic_multiplier,` -> `economic_multiplier=None,` | assert None == 1.0; FAILED test_dividend_evidence.py::test_security_master_overlay_sets_field[economic_multiplier-1.0] | test_security_master_overlay_sets_field[economic_multiplier-1.0] |
| 66 | `entropy_arb/cross/dividend_evidence.py:965` | `long_fee_bps=(long_bps if long_bps is not None                               else s.long_fee_bps),` -> `long_fee_bps=None,` | assert None == 5.0 ± 5.0e-06 \| E comparison failed \| E Obtained: None | test_fee_profile_overlay_sets_leg_bps[long_fee_bps-5.0] |
| 67 | `entropy_arb/cross/dividend_evidence.py:967` | `short_fee_bps=(short_bps if short_bps is not None                                else s.short_fee_bps)))` -> `short_fee_bps=None))` | assert None == 4.5 ± 4.5e-06 \| E comparison failed \| E Obtained: None | test_fee_profile_overlay_sets_leg_bps[short_fee_bps-4.5] |
| 68 | `entropy_arb/cross/dividend_evidence.py:967` | `short_fee_bps=(short_bps if short_bps is not None                                else s.short_fee_bps)))` -> `short_fee_bps=(short_bps if short_bps is not None                                else 0.0)))` | assert True is False; FAILED test_dividend_evidence.py::test_cli_fee_profile_missing_venue_blocks_upgrade | test_cli_fee_profile_missing_venue_blocks_upgrade |
| 69 | `entropy_arb/cross/dividend_evidence.py:390` | `reasons.append("missing_raw_snapshot_sha256")` -> `pass` | AssertionError; FAILED test_dividend_evidence.py::test_evidence_pack_missing_raw_snapshot_sha256_rejected | test_evidence_pack_missing_raw_snapshot_sha256_rejected |
| 70 | `entropy_arb/cross/dividend_evidence.py:387` | `reasons.append("missing_raw_snapshot_path")` -> `pass` | AssertionError; FAILED test_dividend_evidence.py::test_evidence_pack_missing_raw_snapshot_path_rejected | test_evidence_pack_missing_raw_snapshot_path_rejected |
| 71 | `entropy_arb/cross/dividend.py:437` | `if scen is None:                         blockers.append("scenario_unknown")` -> `if False:                         blockers.append("scenario_unknown")` | assert False \| E + where False = any(<generator object test_evidence_pack_missing_funding_unknown_blocks_upgrade.<locals>.<genexpr> at 0x7c681d82d150>); FAILED test_dividend_evide | test_evidence_pack_missing_funding_unknown_blocks_upgrade |
| 72 | `entropy_arb/cross/dividend_sources.py:481` | `self._last_error = f"{type(exc).__name__}:{exc}"` -> `self._last_error = ""` | assert False \| E + where False = any(<generator object test_arcus_corporate_actions_400_visible_in_poller_health.<locals>.<genexpr> at 0x7376590124d0>); FAILED test_dividend_metad | test_arcus_corporate_actions_400_visible_in_poller_health |
| 73 | `entropy_arb/cross/dividend_metadata.py:150` | `return _unknown_spec(market, src, "binance_exchange_info_malformed")` -> `return _unknown_spec(market, src, "binance_exchange_info_bad")` | assert False \| E + where False = any(<generator object test_binance_exchange_info_malformed_payload_is_unknown.<locals>.<genexpr> at 0x7d87b4b58ad0>); FAILED test_dividend_metadat | test_binance_exchange_info_malformed_payload_is_unknown |
| 74 | `entropy_arb/cross/dividend_metadata.py:224` | `return FundingRateParse(reasons=(f"{UNKNOWN}:funding_rate_payload_not_list",))` -> `return FundingRateParse()` | assert False \| E + where False = any(<generator object test_binance_funding_rate_malformed_payload_and_rows_visible.<locals>.<genexpr> at 0x7a3443e14ad0>); FAILED test_dividend_me | test_binance_funding_rate_malformed_payload_and_rows_visible |
| 75 | `entropy_arb/cross/dividend_metadata.py:275` | `return _unknown_spec(market, src, f"hl_coin_absent:{market.native}")` -> `return _unknown_spec(market, src, f"hl_unknown:{market.native}")` | assert False \| E + where False = any(<generator object test_hl_meta_ctx_missing_coin_or_malformed_is_unknown.<locals>.<genexpr> at 0x72be74d78380>); FAILED test_dividend_metadata. | test_hl_meta_ctx_missing_coin_or_malformed_is_unknown |
| 76 | `entropy_arb/cross/dividend_metadata.py:316` | `return _unknown_spec(market, src, "arcus_markets_malformed")` -> `return _unknown_spec(market, src, "arcus_markets_bad")` | assert False \| E + where False = any(<generator object test_arcus_markets_malformed_is_unknown.<locals>.<genexpr> at 0x795d6ad0cad0>); FAILED test_dividend_metadata.py::test_arcus | test_arcus_markets_malformed_is_unknown |
| 77 | `entropy_arb/cross/dividend_evidence.py:530` | `published_ts=_req_int(data, "published_ts"),` -> `published_ts=_int_strict(data.get("published_ts"), "published_ts") or 0,` | assert (0 == 1) \| E + where 0 = len([]); FAILED test_dividend_evidence.py::test_evidence_pack_missing_time_sequence_fields_rejected[events/ewy-final.json-published_ts] | test_evidence_pack_missing_time_sequence_fields_rejected[events/ewy-final.json-published_ts] |
| 78 | `entropy_arb/cross/dividend_evidence.py:523` | `received_ts=_req_int(data, "received_ts"),` -> `received_ts=_int_strict(data.get("received_ts"), "received_ts") or 0,` | assert (0 == 1) \| E + where 0 = len([]); FAILED test_dividend_evidence.py::test_evidence_pack_missing_time_sequence_fields_rejected[events/ewy-final.json-received_ts] | test_evidence_pack_missing_time_sequence_fields_rejected[events/ewy-final.json-received_ts] |
| 79 | `entropy_arb/cross/dividend_evidence.py:524` | `received_seq=_req_int(data, "received_seq"),` -> `received_seq=_int_strict(data.get("received_seq"), "received_seq") or 0,` | assert (0 == 1) \| E + where 0 = len([]); FAILED test_dividend_evidence.py::test_evidence_pack_missing_time_sequence_fields_rejected[events/ewy-final.json-received_seq] | test_evidence_pack_missing_time_sequence_fields_rejected[events/ewy-final.json-received_seq] |
| 80 | `entropy_arb/cross/dividend_evidence.py:556` | `received_ts=_req_int(data, "received_ts"),` -> `received_ts=_int_strict(data.get("received_ts"), "received_ts") or 0,` | assert (0 == 1) \| E + where 0 = len([]); FAILED test_dividend_evidence.py::test_evidence_pack_missing_time_sequence_fields_rejected[leg_rules/binance-ewy.yaml-received_ts] | test_evidence_pack_missing_time_sequence_fields_rejected[leg_rules/binance-ewy.yaml-received_ts] |
| 81 | `entropy_arb/cross/dividend_evidence.py:557` | `received_seq=_req_int(data, "received_seq"),` -> `received_seq=_int_strict(data.get("received_seq"), "received_seq") or 0,` | assert (0 == 1) \| E + where 0 = len([]); FAILED test_dividend_evidence.py::test_evidence_pack_missing_time_sequence_fields_rejected[leg_rules/binance-ewy.yaml-received_seq] | test_evidence_pack_missing_time_sequence_fields_rejected[leg_rules/binance-ewy.yaml-received_seq] |
| 82 | `entropy_arb/cross/dividend_evidence.py:601` | `received_seq=_req_int(data, "received_seq"))` -> `received_seq=_int_strict(data.get("received_seq"), "received_seq") or 0)` | assert (0 == 1) \| E + where 0 = len([]); FAILED test_dividend_evidence.py::test_evidence_pack_missing_time_sequence_fields_rejected[clocks/binance-ewy.json-received_seq] | test_evidence_pack_missing_time_sequence_fields_rejected[clocks/binance-ewy.json-received_seq] |
| 83 | `entropy_arb/cross/dividend_evidence.py:486` | `if key not in data or data.get(key) is None:` -> `if key not in data:` | AssertionError: assert 'published_ts' in 'schema_invalid:AssertionError:' \| E + where 'schema_invalid:AssertionError:' = <built-in method join of str object at 0x1559230>(('schema | test_evidence_pack_null_time_sequence_fields_rejected[events/ewy-final.json-published_ts] |
| 84 | `entropy_arb/cross/dividend_evidence.py:952` | `if not applied:` -> `if False:` | assert False \| E + where False = any(<generator object test_evidence_pack_unmatched_special_funding_visible_reason.<locals>.<genexpr> at 0x789abd34d560>); FAILED test_dividend_evi | test_evidence_pack_unmatched_special_funding_visible_reason |
| 85 | `tools/xdividend.py:347` | `if view.unapplied_evidence:` -> `if False:` | assert False \| E + where False = any(<generator object test_cli_unmatched_special_funding_in_sources_and_warn.<locals>.<genexpr> at 0x7eb4cbd2b850>); FAILED test_dividend_evidence | test_cli_unmatched_special_funding_in_sources_and_warn |
| 86 | `entropy_arb/cross/dividend.py:594` | `health_reasons.extend(f"evidence_unapplied:{r}" for r in view.unapplied_evidence)` -> `pass` | assert False \| E + where False = any(<generator object test_evidence_pack_unmatched_special_funding_visible_reason.<locals>.<genexpr> at 0x7768f9701560>); FAILED test_dividend_evi | test_evidence_pack_unmatched_special_funding_visible_reason |
| 87 | `entropy_arb/cross/dividend_evidence.py:751` | `if size is None or size > max_file_bytes:` -> `if size is None:` | assert False \| E + where False = any(<generator object test_evidence_pack_oversized_record_file_rejected_visible.<locals>.<genexpr> at 0x78d26cd29150>); FAILED test_dividend_evide | test_evidence_pack_oversized_record_file_rejected_visible |
| 88 | `entropy_arb/cross/dividend_evidence.py:404` | `if size > max_file_bytes:` -> `if False:` | assert False \| E + where False = any(<generator object test_evidence_pack_oversized_raw_snapshot_rejected.<locals>.<genexpr> at 0x7b02c799ab20>); FAILED test_dividend_evidence.py: | test_evidence_pack_oversized_raw_snapshot_rejected |
| 89 | `tools/xdividend.py:618` | `long_fee_bps = (long_spec.taker_fee_bps                                 if long_spec is not None else None)` -> `long_fee_bps = None` | assert None == 2.25 ± 2.3e-06 \| E comparison failed \| E Obtained: None | test_live_builder_wires_arcus_long_leg_fee_bps |
| 90 | `tools/xdividend.py:620` | `short_fee_bps = (short_spec.taker_fee_bps                                  if short_spec is not None else None)` -> `short_fee_bps = None` | assert None == 2.25 ± 2.3e-06 \| E comparison failed \| E Obtained: None | test_live_builder_wires_arcus_short_leg_fee_bps |
| 91 | `tools/xdividend.py:622` | `margin_inputs = tuple(                     margin_pressure_input_from_spec(spec)                     for spec in (long_spec, short_spec)                     if spec is not None                     and (spec.maintenance_margin_fraction is not None                          or spec.initial_margin_fraction is not None))` -> `margin_inputs = ()` | AssertionError: assert set() == {'arcus.SPY'} \| E Extra items in the right set: \| E 'arcus.SPY' | test_live_builder_wires_arcus_margin_inputs_unknown_visible |
| 92 | `tools/xdividend.py:526` | `"taker_fee_bps": spec.taker_fee_bps,` -> `"taker_fee_bps": None,` | assert None == 2.25 ± 2.3e-06 \| E comparison failed \| E Obtained: None | test_live_builder_wires_arcus_margin_inputs_unknown_visible |
| 93 | `entropy_arb/cross/dividend_metadata.py:417` | `ref_parts.extend(spec.reasons)` -> `pass` | AssertionError: assert 'binance_status_not_trading' in 'binance:exchangeInfo:EWYUSDT' \| E + where 'binance:exchangeInfo:EWYUSDT' = AdmissionEvidence(market_id='binance.EWY', nativ | test_binance_exchange_info_non_trading_or_unsupported_contract_rejected |
| 94 | `entropy_arb/cross/dividend_evidence.py:886` | `a, security_id=fields["security_id"], issuer=fields["issuer"],` -> `a, security_id=None, issuer=fields["issuer"],` | AssertionError: assert None == 'EWY'; FAILED test_dividend_evidence.py::test_security_master_overlay_sets_field[security_id-EWY] | test_security_master_overlay_sets_field[security_id-EWY] |
| 95 | `entropy_arb/cross/dividend_evidence.py:886` | `a, security_id=fields["security_id"], issuer=fields["issuer"],` -> `a, security_id=fields["security_id"], issuer=None,` | AssertionError: assert None == 'MasterIssuer'; FAILED test_dividend_evidence.py::test_security_master_overlay_sets_field[issuer-MasterIssuer] | test_security_master_overlay_sets_field[issuer-MasterIssuer] |
| 96 | `entropy_arb/cross/dividend_evidence.py:887` | `share_class=fields["share_class"],` -> `share_class=None,` | AssertionError: assert None == 'master_class'; FAILED test_dividend_evidence.py::test_security_master_overlay_sets_field[share_class-master_class] | test_security_master_overlay_sets_field[share_class-master_class] |
| 97 | `entropy_arb/cross/dividend_evidence.py:888` | `leverage_direction=fields["leverage_direction"],` -> `leverage_direction=None,` | AssertionError: assert None == 'LONG'; FAILED test_dividend_evidence.py::test_security_master_overlay_sets_field[leverage_direction-LONG] | test_security_master_overlay_sets_field[leverage_direction-LONG] |
| 98 | `entropy_arb/cross/dividend_evidence.py:889` | `leverage_multiple=fields["leverage_multiple"],` -> `leverage_multiple=None,` | assert None == 2.5; FAILED test_dividend_evidence.py::test_security_master_overlay_sets_field[leverage_multiple-2.5] | test_security_master_overlay_sets_field[leverage_multiple-2.5] |
| 99 | `entropy_arb/cross/dividend_evidence.py:890` | `split_version=fields["split_version"],` -> `split_version=None,` | AssertionError: assert None == 'm-v9'; FAILED test_dividend_evidence.py::test_security_master_overlay_sets_field[split_version-m-v9] | test_security_master_overlay_sets_field[split_version-m-v9] |
| 100 | `entropy_arb/cross/dividend_evidence.py:893` | `evidence_expires_ts=fields["evidence_expires_ts"],` -> `evidence_expires_ts=None,` | assert None == 987654; FAILED test_dividend_evidence.py::test_security_master_overlay_sets_field[evidence_expires_ts-987654] | test_security_master_overlay_sets_field[evidence_expires_ts-987654] |
| 101 | `entropy_arb/cross/dividend_evidence.py:382` | `return None, ["missing_raw_snapshot"]` -> `return None, []` | AssertionError: assert (2 == 1) \| E + where 2 = len((LegClock(event_id='EWY:CASH_DISTRIBUTION:2026Q4', market_id='binance.EWY', venue='binance', tz_name='UTC', increase_b...open_t | test_evidence_pack_missing_raw_snapshot_or_source_ref_is_rejected |
| 102 | `entropy_arb/cross/dividend_metadata.py:441` | `maint = spec.mark_price * spec.maintenance_margin_fraction` -> `maint = None` | assert None == 9.39620312 ± 9.4e-06 \| E comparison failed \| E Obtained: None | test_arcus_margin_pressure_inputs_are_explicit_or_none |
| 103 | `entropy_arb/cross/dividend_metadata.py:446` | `adverse_move_per_share=None, initial_margin_per_share=init)` -> `adverse_move_per_share=0.0, initial_margin_per_share=init)` | AssertionError: assert 0.0 is None \| E + where 0.0 = MarginPressureInput(market_id='arcus.SPY', maintenance_margin_per_share=9.39620312, adverse_move_per_share=0.0, initial_margin | test_live_builder_wires_arcus_margin_inputs_unknown_visible |
