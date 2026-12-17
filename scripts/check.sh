#!/usr/bin/env bash
# One command for the repo's checks: tests, then types.
# Used by README and by scripts/hooks/pre-commit (git config core.hooksPath scripts/hooks).
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -z "${TERM:-}" ] || [ "${TERM}" = "dumb" ]; then
    export TERM=xterm-256color
fi

PY=.venv/bin/python
if [ ! -x "$PY" ]; then
    echo "check: missing .venv — uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt -r requirements-dev.txt" >&2
    exit 1
fi
MYPY=.venv/bin/mypy
if [ ! -x "$MYPY" ]; then
    MYPY=$(command -v mypy || true)
fi
if [ -z "$MYPY" ]; then
    echo "check: missing mypy — uv pip install --python .venv/bin/python -r requirements-dev.txt" >&2
    exit 1
fi

echo "== pytest"
"$PY" -m pytest -q -rs "$@"
echo "== mypy"
# typed scope is the maker core + cross core + xviz web service + samplers tracked by docs/strategies tickets;
# entropy_arb/engine.py (the older Ondo path) and entropy_arb/cross/venues.py still carry pre-existing errors
"$MYPY" --python-executable "$PY" --ignore-missing-imports --check-untyped-defs \
    entropy_arb/maker \
    entropy_arb/cross/sim.py entropy_arb/cross/store.py entropy_arb/cross/symbols.py \
    entropy_arb/cross/quotes.py entropy_arb/cross/backtest.py entropy_arb/cross/live.py entropy_arb/cross/execute.py entropy_arb/cross/gate.py entropy_arb/cross/ops.py \
    entropy_arb/cross/arcus_l2.py entropy_arb/cross/l2sim.py entropy_arb/cross/h1.py entropy_arb/cross/discovery.py entropy_arb/cross/dividend_events.py entropy_arb/cross/dividend_recording.py entropy_arb/cross/dividend_books.py entropy_arb/cross/dividend_funding.py entropy_arb/cross/dividend.py entropy_arb/cross/dividend_sources.py entropy_arb/cross/dividend_metadata.py entropy_arb/cross/dividend_evidence.py tools/xdividend.py tools/h1screen.py tools/hl_growth_check.py tools/price_discovery.py \
    entropy_arb/xviz tools/xviz.py \
    tools/xbacktest.py tools/spy_depth_sampler.py tools/xlive.py tools/xgate.py tools/ondo_live_report.py
