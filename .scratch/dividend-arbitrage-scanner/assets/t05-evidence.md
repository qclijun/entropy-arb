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
