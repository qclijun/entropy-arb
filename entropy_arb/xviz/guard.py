"""Hard parameter guardrails for pair tuning and full reruns (violations become HTTP 400)."""
from __future__ import annotations

import math
from dataclasses import replace
from typing import Any, Mapping, Sequence

from entropy_arb.cross import sim

# what a user may override, and how to read it
FIELDS: dict[str, type] = {
    "notional": float, "window": int, "exit_bps": float, "stop_bps": float,
    "max_hold": int, "lag": int, "max_age_ms": int,
}
MIN_WINDOW = 600
MAX_AGE_MS = 60000


class ParamError(ValueError):
    pass


def num(key: str, raw: Any, typ: type) -> Any:
    try:
        val = typ(float(raw)) if typ is int and float(raw).is_integer() else typ(raw)
    except (TypeError, ValueError):
        raise ParamError(f"{key} 不是合法的数字: {raw!r}") from None
    if not math.isfinite(val):
        raise ParamError(f"{key} 必须是有限数: {raw!r}")
    return val


def parse(raw: Mapping[str, Any], base: sim.Params) -> sim.Params:
    """`base` with every non-empty field of `raw` applied."""
    upd = {k: num(k, raw[k], t) for k, t in FIELDS.items() if raw.get(k) not in (None, "")}
    return replace(base, **upd)


def parse_entries(raw: Any) -> list[float]:
    """Entry thresholds from `15,25`, `15` or a JSON list."""
    items = raw if isinstance(raw, list) else str(raw).split(",")
    out = [num("entry", x, float) for x in items if str(x).strip()]
    if not out:
        raise ParamError("entry 至少需要一个入场档位")
    return out


def check(p: sim.Params, entries: Sequence[float], depth_usd: float) -> None:
    """Reject parameter sets the replay must never run with."""
    errs = []
    if p.lag < 1:
        errs.append("lag 必须 >= 1（禁止零延迟未来函数）")
    if not 0 < p.notional <= depth_usd:
        errs.append(f"notional 必须 > 0 且 <= 采集深度上限 {depth_usd:g}")
    if not entries or any(e <= 0 for e in entries):
        errs.append("entry 必须 > 0")
    if p.stop_bps <= 0:
        errs.append("stop_bps 必须 > 0")
    if p.max_hold <= 0:
        errs.append("max_hold 必须 > 0")
    if p.exit_bps < 0:
        errs.append("exit_bps 必须 >= 0")
    if p.window < MIN_WINDOW:
        errs.append(f"window 必须 >= {MIN_WINDOW}")
    if not 0 < p.max_age_ms <= MAX_AGE_MS:
        errs.append(f"max_age_ms 必须 > 0 且 <= {MAX_AGE_MS}")
    if errs:
        raise ParamError("；".join(errs))
