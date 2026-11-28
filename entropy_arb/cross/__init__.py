"""Cross-venue spread research: any two venues listing the same contract.

symbols   which listings are the same contract (aliases)
venues    public discovery + live books per venue
store     the on-disk format shared by collector and backtest
sim       spread-reversion replay (pure)
quotes    quote-layer Parquet cache + pre-start center warmup
backtest  shared single-pair and symbol-batch replay helpers
"""
