"""Cross-venue spread research: any two venues listing the same contract.

symbols   which listings are the same contract (aliases)
venues    public discovery + live books per venue
store     the on-disk format shared by collector and backtest
sim       spread-reversion replay (pure)
quotes    quote-layer Parquet cache + pre-start center warmup
dividend_events dividend event merge/visibility, leg rules, contract admission (ticket 02)
dividend_recording per-leg clocks, effective deadlines, recording plan handoff (ticket 03)
dividend_books tiered matchable capacity / VWAP walks (ticket 04)
dividend_funding round-trip cashflows, funding points, stress scenarios (ticket 04)
dividend unified read-only entry, alert continuity, no-open gate output, replay (ticket 05)
dividend_sources read-only source adapters: calendar poller, feeds, predicted funding (ticket 06)
backtest  shared single-pair and symbol-batch replay helpers
"""
