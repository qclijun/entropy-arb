"""Maker execution core: post-only quoting on a passive venue + hedging elsewhere.

Spec: docs/strategies/ondo-lp-maker-spec.md (section 3). Independent of the
taker `Engine`; venues plug in through the adapter contract in `venue`.
"""
