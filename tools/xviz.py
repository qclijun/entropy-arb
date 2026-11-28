#!/usr/bin/env python3
"""Start the read-only cross-spread browser on 127.0.0.1 (loopback only).

    .venv/bin/python tools/xviz.py                  # http://127.0.0.1:8765
    .venv/bin/python tools/xviz.py --runs logs/xviz/runs --port 8765

Runs are `<runs>/<run-id>/result.json` written by `tools/xbacktest.py --out`.
Remote access: ssh -L 8765:127.0.0.1:8765 <host>.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from entropy_arb.xviz.server import PORT, RUNS_DIR, serve  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--runs", type=Path, default=RUNS_DIR, help="directory of <run-id>/result.json")
    args = ap.parse_args()
    serve(args.port, args.runs)


if __name__ == "__main__":
    main()
