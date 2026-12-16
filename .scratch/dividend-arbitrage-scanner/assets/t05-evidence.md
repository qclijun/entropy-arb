# Ticket 05 evidence — unified read-only entry, alerts, gate, replay (T09–T11)

Date: 2026-12-16. Branch `feat/dividend-05-entry` on integration tip `10618b7`.

## Run configuration

`DividendConfig` (extended additively in ticket 05; digest = sha256 of canonical
field JSON, stamped on every output record):

- Default config digest: `eb5244b65c4169f6b6b2002eb127be10cf4fdfa02a6a115e62bdba173ad8fd07`
- Thresholds/cardinality: `min_base_yield=0.025` (2.5% base, spec §6), stress must
  exceed `min_stress_per_share=0.0`, `alert_cadence_sec=10`,
  `alert_confirm_samples=3`, `safety_margin_sec=0`, `scan_tiers_usd=(500, 2000,
  5000, 10000, 25000)` USD, `max_quote_age_ms=1000`, `max_leg_skew_ms=1000`,
  `priority_floor_pct=2.0`.
- Test fixture config digest (`scan_tiers_usd=(500, 25000)`):
  `c1ca50f090e1d8dde64a4dbbba2a0c9a03c1d4c7fce1c6610cf0beda8caee03a`

## Input versions / fixtures used

All inputs are injected in-memory fixtures in `tests/test_dividend_entry.py`
(no network, no wall clock): EWY event revisions (`rev1` FINAL / ESTIMATED /
CANCELLED branches, seq 1 and 5000), verified `LegRule`s (Binance FULL /
hl-io EXPLICIT_NONE, seqs 2–3 and v2 900–901), `AdmissionEvidence` pairs,
`LegClock`s (eligible window `[0, 10000)`), `LegQuote` beats at seqs
10/11…50/51 and a beyond-cursor seq-999 quote, and a `PairScenario`
(fees 0.01×4/share, other costs explicitly 0, reliable same-scale exit
evidence at ts 9000, zero stress magnitudes). Fees/funding specials are
explicit-fixture values; nothing is read from live venues.

## What was built

`entropy_arb/cross/dividend.py`: pure `evaluate(now_ts, view, cfg)` (seq-carrying
inputs filtered `received_seq <= cursor` before any leg join; admissions/clocks
are caller-visible snapshots gated by their own expiry), `AlertTracker`
(continuity key event×revision×pair/direction×tier; rule/scenario fingerprint
change, skipped beat > cadence, stale duplicate quotes, any failed condition,
and the effective deadline all reset; 3rd sample at the deadline barred;
estimate-stage hints emitted separately and once per key; invalidation is
immediate incl. keys that vanish), `evaluate_with_alerts`, `replay` driver and
`replay_report`, per-symbol `NoOpenWindow` gate outputs emitted from the event
list even with no admitted pair. Sorting: evidence group, tier, stress yield,
base yield, seconds left; failed reasons retained on every score.

## Test results

- `tests/test_dividend_entry.py`: 16 passed — T09 (3-valid-once, duplicate
  delivery idempotent, duplicate old quote recount, skipped beat recount,
  rule-change recount, third-at-deadline barred, cancel revokes, snapshot
  restart survives / fresh restart re-confirms, failed-yield reset), T10
  (estimated event observable in scanner while protected strategy blocked,
  no-pair gate window, expired-calendar + held-position compatibility,
  data-only frozen outputs with zero write-action fields), T11 (online ==
  replay full-result equality, no future revision/quote leak past cursor,
  missing short-leg depth → degraded + coverage gap never fillable,
  HL slow-depth-only → degraded estimate, capacity refused).
- With tickets 02–04 the dividend suite covers T01–T11.
- `scripts/check.sh`: **958 passed, 3 skipped, 19 subtests passed; mypy clean
  on 64 source files** (`dividend.py` added to the enumeration). Worktree
  quirk: the worktree's `.scratch/ondo-lp-maker-build/assets` lacks the
  main-only `reward` module, so collection of `test_ondo_forward_screen.py`
  initially failed; a temporary symlink of that assets dir (and of the main
  `.venv`) was used for the run and removed before commit (not committed).

## Mutation proofs (each reddened its test, then restored)

| Mutation | Location | Red test |
|---|---|---|
| cadence gap `> cfg.alert_cadence_sec` → `> 10**9` | dividend.py:664 | T09 skipped beat (alert at wrong ts) |
| stale-quote equality `==` → `!=` | dividend.py:651 | T09 duplicate old quote |
| fingerprint reset disabled (`if False and …`) | dividend.py:638 | T09 rule change |
| quote cursor filter `received_seq <= cursor` dropped | dividend.py:208 | T11 future quote selected |
| deadline blocker + eligible deadline clauses removed | dividend.py:411,475 | T09 third-at-deadline barred |
| missing-cashflow `degraded = True` → `False` | dividend.py:470 | T11 missing leg degraded |
| no-pair reason renamed to window | dividend.py:321 | T10 no-pair gate |
| confirm threshold `>= cfg.alert_confirm_samples` → `>= 1` | dividend.py:670 | T09 three-valid-once |
| seen-eval idempotence disabled | dividend.py:613 | T09 duplicate delivery |
| `EvaluationResult` unfrozen | dividend.py:182 | T10 data-only frozen outputs |
| estimate stage forced to FINAL | dividend.py:274 | T10 ESTIMATE observable |

Note: the revision cursor path is layered (`_visible_revisions` +
`event_list`/`merge_events` `up_to_seq`); removing any single layer does not
leak, which is itself the defense-in-depth evidence. The quote-path mutation
above proves the cursor test can go red.

## Uncovered / honest limits

- **Live feed adapters and any deployed service are NOT implemented** (spec
  Out of Scope): the unified entry is `evaluate` + `replay` over injected
  inputs. No live Binance/HL wiring, no recorder process control.
- **Independent-event validation is pending**: no real event has been scored
  end-to-end against synchronous dual-leg books. **EWY remains a
  timing/arithmetic sample only** (T07 arithmetic; no contemporaneous Binance
  dual-leg book), exactly as the spec's Further Notes state. Alert lead-time /
  false-positive / false-negative rates are therefore unmeasured; thresholds
  are unfrozen research hypotheses.
- Gate consumption is simulated in-test only (`opening_block`-style consumer);
  no production config, `maker/corporate.py`, or `cross/gate.py` was modified.
- Admissions/clocks enter the view as snapshots (no `received_seq` on those
  ticket-02/03 types); their seq discipline is the caller's, gated inside by
  evidence-expiry timestamps. `replay_report` timing fields (lead time,
  undecidable periods) are derived from results, not wall-clock latency
  measurements.


## Review-fix pass (2026-12-16, branch `feat/dividend-review-fixes` on `d7ef7a3`)

Two-axis code-review findings, fixed test-first (new tests reddened before
each fix; see mutation table for the post-fix one-line proofs).

### Per-finding disposition

| Finding | Disposition |
|---|---|
| P1-1 HL slow depth confirmed by default (spec §4) | **Fixed.** `dividend_books.HL_FAST_LEVELS=5`: HL legs (market_id starts `hl`) with `fast_levels=None` are capped at 5 confirmed levels and flagged `hl_fast_undeclared` (+ per-leg reason text on TierCapacity/ExitWalk and PairScore). Non-HL single-stream books unchanged. Tests: `test_review_hl_undeclared_*`, `test_review_non_hl_undeclared_*`. |
| P1-2 delayed-unlock stress silently omitted (spec §5) | **Fixed.** `round_trip_breakdown` always emits `DELAYED_UNLOCK`; missing delayed/expected exit gives `delta_per_share=None`, which blocks combined stress and `upgradeable` (all-deltas-known rule). Test: `test_review_missing_delayed_exit_*`. Fixtures in funding/entry tests now supply a delayed exit where upgradeable is expected. |
| P1-3 component kinds collapsed before leg rules | **Fixed.** `RoundTripInputs.component_amounts` + per-kind `net_compensation(..., component_kind=kind)` summed after leg rules; `_stage_and_amount` returns per-kind amounts. A rule covering only ORDINARY leaves CAPITAL_GAINS_ST UNKNOWN (blocks, never full-sum). Tests: `test_review_rule_covering_one_kind_*`, `test_review_per_kind_compensation_sums_*`. |
| Standards P1 mutation-proof backfill | **Done.** `tests/test_dividend_validators.py` pins every `__post_init__` raise (11 sites) per-case; 60 one-line mutations below each reddened their targeted test(s), then restored (bytecode cache purged per mutation — same-size mutations within one second otherwise hit stale `.pyc`). |
| P2-4 cursor discipline | **Fixed additively.** `AdmissionEvidence.received_seq` and `LegClock.received_seq` (default 0 = always visible, merged constructors unchanged); reference prices gained optional `DividendView.reference_price_seqs`. `evaluate` filters all three by cursor. Tests: `test_review_future_admission_and_clock_*`, `test_review_future_reference_price_*`. |
| P2-5 hardcoded gate default | **Fixed.** `DividendView.gate_strategies` default `()`; callers must supply. Test: `test_review_gate_strategies_default_empty_*`. |
| P2-6 human summary (§1) | **Fixed.** Pure `format_human_summary(result)` in `dividend.py`: symbol, long/short venue, tier, matched qty, both leg notionals, base/stress yield, effective deadline + seconds left, revision, top reasons. Test: `test_review_human_summary_*`. |
| P2-7 recording-plan → xcollect symbols | **Serialization fixed; live ingestion NOT covered.** Pure `recording_plan_symbols_text(plan)` in `dividend_recording.py` (one canonical symbol/line, verified loadable by real `tools/xcollect.load_symbols`). No service control, no live polling — deployment/live adapters remain out of scope per spec and are recorded here as uncovered, not faked. |
| Smell: `_primary` substring matching | **Fixed.** `_structural_reasons` now returns structured `_Structural(code, text)`; `_primary` maps codes, not substrings of report text. Mutation `crossed-primary` proves the crossed-book reason. |
| Smell: dead `REASON_OK` | **Deleted** (no references). |
| Smell: `PredictedRate`/`project_points` | **Deleted.** No caller existed; `evaluate` consumes `FundingPoint` tuples from `PairScenario`, which already carry predicted rate/mark/limits/source per point. Wiring a second projection input into the scenario snapshot was judged scope creep for this pass. |
| Smell: dedup CANCELLED/ZERO blocks (merge/_allocation_basis/_stage_and_amount) | **Skipped, justified.** The three aggregations look similar but differ semantically (state replacement vs priority basis vs stage/amounts); the P1-3 rework touched `_stage_and_amount` only. Extracting a shared helper risks behaviour drift for no spec gain. |
| Smell: duplicate Status lines, tickets 04/05 | **Cleaned** to a single `**Status:** done` line each. `handoff.md` untouched (parent's closure job). |

### Mutation proofs (review-fix pass; each: mutate one line → targeted test RED → restore)

| Mutation | Location | Mutated behavior → expected failure |
|---|---|---|
| cfg-priority-floor | entropy_arb/cross/dividend_events.py:80 | priority_floor_pct<0 accepted | RED (1 failed in 0.05s) |
| cfg-scan-tiers | entropy_arb/cross/dividend_events.py:84 | empty/dup/nonpositive tiers accepted | RED (3 failed, 8 passed in 0.06s) |
| cfg-age-skew | entropy_arb/cross/dividend_events.py:86 | negative quote-age/skew accepted | RED (2 failed, 9 passed in 0.06s) |
| cfg-min-yield | entropy_arb/cross/dividend_events.py:88 | negative min_base_yield accepted | RED (1 failed in 0.05s) |
| cfg-alert-cadence | entropy_arb/cross/dividend_events.py:90 | zero cadence/samples accepted | RED (2 failed, 9 passed in 0.05s) |
| cfg-safety | entropy_arb/cross/dividend_events.py:92 | negative safety margin accepted | RED (1 failed in 0.05s) |
| cfg-min-stress | entropy_arb/cross/dividend_events.py:94 | NaN min_stress accepted | RED (1 failed in 0.05s) |
| comp-kind | entropy_arb/cross/dividend_events.py:116 | bogus component kind accepted | RED (1 failed in 0.05s) |
| comp-status | entropy_arb/cross/dividend_events.py:118 | bogus component status accepted | RED (1 failed in 0.05s) |
| comp-finite | entropy_arb/cross/dividend_events.py:55 | negative/nonfinite amounts accepted | RED (2 failed, 5 passed in 0.06s) |
| comp-low-gt-high | entropy_arb/cross/dividend_events.py:123 | low>high accepted | RED (1 failed in 0.05s) |
| comp-zero-nonzero | entropy_arb/cross/dividend_events.py:125 | ZERO_CONFIRMED with nonzero amount accepted | RED (1 failed in 0.05s) |
| comp-unknown-amount | entropy_arb/cross/dividend_events.py:127 | UNKNOWN status carrying an amount accepted | RED (1 failed in 0.05s) |
| rev-scope | entropy_arb/cross/dividend_events.py:156 | bogus scope accepted | RED (1 failed in 0.05s) |
| rev-status | entropy_arb/cross/dividend_events.py:158 | bogus announcement status accepted | RED (1 failed in 0.05s) |
| rev-required | entropy_arb/cross/dividend_events.py:160 | blank security/batch accepted | RED (2 failed, 2 passed in 0.05s) |
| rule-comp | entropy_arb/cross/dividend_events.py:337 | bogus compensation accepted | RED (1 failed in 0.05s) |
| rule-basis | entropy_arb/cross/dividend_events.py:339 | bogus basis accepted | RED (1 failed in 0.05s) |
| rule-partial | entropy_arb/cross/dividend_events.py:343 | PARTIAL without valid fraction accepted | RED (3 failed, 2 passed in 0.05s) |
| lq-price | entropy_arb/cross/dividend_books.py:83 | zero/NaN level price accepted | RED (2 failed, 3 passed in 0.05s) |
| lq-qty | entropy_arb/cross/dividend_books.py:85 | negative/NaN level qty accepted | RED (2 failed, 3 passed in 0.05s) |
| lq-fast | entropy_arb/cross/dividend_books.py:87 | negative fast_levels accepted | RED (1 failed in 0.05s) |
| fp-side | entropy_arb/cross/dividend_funding.py:82 | side=0 accepted | RED (1 failed in 0.05s) |
| amt-finite-shared | entropy_arb/cross/dividend_funding.py:46 | NaN rate/special amount/distribution accepted | RED (4 failed, 6 passed in 0.06s) |
| fp-mark | entropy_arb/cross/dividend_funding.py:85 | nonpositive mark accepted | RED (2 failed, 4 passed in 0.05s) |
| fp-fx-pos | entropy_arb/cross/dividend_funding.py:88 | zero fx accepted | RED (1 failed in 0.05s) |
| sp-kind | entropy_arb/cross/dividend_funding.py:118 | non-SPECIAL kind accepted as special | RED (1 failed in 0.05s) |
| sp-id | entropy_arb/cross/dividend_funding.py:120 | blank settlement_id accepted (dedup key broken) | RED (1 failed in 0.05s) |
| cost-negative-shared | entropy_arb/cross/dividend_funding.py:52 | negative stress/fees/other-costs accepted | RED (5 failed, 5 passed in 0.06s) |
| rt-entry-vwap | entropy_arb/cross/dividend_funding.py:295 | nonpositive entry VWAP accepted | RED (2 failed in 0.05s) |
| rt-exit-vwap | entropy_arb/cross/dividend_funding.py:299 | nonpositive/NaN exit VWAP accepted | RED (2 failed in 0.05s) |
| utc-interval | entropy_arb/cross/dividend_recording.py:48 | end<start interval accepted | RED (1 failed in 0.05s) |
| rec-cfg | entropy_arb/cross/dividend_recording.py:265 | negative pre-record/unlock timeout accepted | RED (2 failed in 0.05s) |
| seq-cursor | entropy_arb/cross/dividend_events.py:221 | future-seq revision leaks into earlier cursor | RED (1 failed in 0.03s) |
| batch-separation | entropy_arb/cross/dividend_events.py:165 | same-day batches merged into one event | RED (1 failed in 0.03s) |
| date-change-link | entropy_arb/cross/dividend_events.py:294 | date-change history dropped (only first ex-date kept) | RED (1 failed in 0.03s) |
| split-version | entropy_arb/cross/dividend_events.py:471 | split-version mismatch no longer named/rejected as split_version | RED (1 failed in 0.03s) |
| 72h-default | entropy_arb/cross/dividend_recording.py:260 | 72h pre-record default dropped to 0 | RED (1 failed in 0.03s) |
| ex-midnight-fallback | entropy_arb/cross/dividend_recording.py:361 | ex-date fallback uses UTC midnight not issuer-tz midnight | RED (1 failed in 0.03s) |
| separate-countdowns | entropy_arb/cross/dividend_recording.py:238 | deadline conflated with US open | RED (1 failed in 0.02s) |
| leg-skew | entropy_arb/cross/dividend_books.py:351 | leg skew over limit no longer rejected STALE | RED (1 failed in 0.04s) |
| crossed-book | entropy_arb/cross/dividend_books.py:215 | crossed book walked as fillable | RED (1 failed in 0.04s) |
| crossed-primary | entropy_arb/cross/dividend_books.py:229 | structured primary reason for crossed book lost | RED (1 failed in 0.04s) |
| replayed-old | entropy_arb/cross/dividend_books.py:210 | replayed old snapshot accepted | RED (1 failed in 0.04s) |
| exit-direction | entropy_arb/cross/dividend_books.py:456 | exit walk uses entry side for long leg | RED (1 failed in 0.04s) |
| other-costs-degraded | entropy_arb/cross/dividend_funding.py:485 | unknown other-costs no longer degrade the breakdown | RED (1 failed in 0.04s) |
| margin-unknown | entropy_arb/cross/dividend_funding.py:247 | missing margin inputs reported WITHIN_INPUTS instead of UNKNOWN | RED (1 failed in 0.04s) |
| failed-yield-reset | entropy_arb/cross/dividend.py:715 | failed sample no longer resets continuity count | RED (1 failed in 0.06s) |
| cancel-immediate | entropy_arb/cross/dividend.py:727 | cancelled-revision key vanishing no longer invalidates immediately | RED (1 failed in 0.06s) |
| snapshot-restore | entropy_arb/cross/dividend.py:627 | snapshot restore drops continuity state | RED (1 failed in 0.07s) |
| replay-equality | entropy_arb/cross/dividend.py:776 | replay evaluates at shifted ts, online != replay | RED (1 failed in 0.07s) |
| hl-cap | entropy_arb/cross/dividend_books.py:42 | HL undeclared depth confirmed beyond 5 levels | RED (1 failed in 0.04s) |
| delayed-omitted | entropy_arb/cross/dividend_funding.py:468 | delayed-unlock scenario silently omitted again | RED (1 failed in 0.04s) |
| component-bypass | entropy_arb/cross/dividend_funding.py:367 | component kinds collapsed before leg rules (full-sum) | RED (1 failed in 0.04s) |
| gate-default | entropy_arb/cross/dividend.py:122 | hardcoded maker-spy gate default returns | RED (1 failed in 0.06s) |
| cursor-admissions | entropy_arb/cross/dividend.py:237 | future admission beyond cursor becomes visible | RED (1 failed in 0.06s) |
| cursor-clocks | entropy_arb/cross/dividend.py:241 | future clock beyond cursor becomes visible | RED (1 failed in 0.06s) |
| cursor-refprice | entropy_arb/cross/dividend.py:378 | future reference price beyond cursor used for allocation | RED (1 failed in 0.06s) |
| summary-seconds | entropy_arb/cross/dividend.py:865 | human summary drops real seconds-left | RED (1 failed in 0.06s) |
| symbols-text | entropy_arb/cross/dividend_recording.py:472 | symbols serialization emptied | RED (1 failed in 0.09s) |

### Run counts (this pass)

- `scripts/check.sh`: **1023 passed, 3 skipped, 19 subtests passed; mypy clean
  on 64 source files.** (Skip delta vs the d7ef7a3 merge run is environmental:
  worktree lacks sampled spy depth; temp `.venv` + ondo sweep-assets symlinks
  from the main worktree were used for the run and removed before commit.)
- Dividend suite alone: 148 passed.
