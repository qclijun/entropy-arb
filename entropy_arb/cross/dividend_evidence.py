"""Dividend scanner ticket 07: configured inputs + human-verified evidence pack.

Two read-only input layers over the ticket 01-06 domain:
- Security master / fee profile YAML loaders (no guessing: missing file or
  field -> None/UNKNOWN with visible reasons; expired evidence is rejected by
  02 semantics downstream, never silently refreshed).
- `--evidence-dir` pack loader: normalized JSON/YAML for events, leg_rules,
  clocks, exits and special_funding, each record carrying `source_ref` and a
  `raw_snapshot` {path, sha256} resolved under the pack root. Bad records
  (missing source_ref / raw snapshot, hash mismatch, schema invalid, bad
  parse) are skipped from the domain lists AND recorded with visible reasons
  in the source health dict; never silently dropped.

Evidence pack layout (paths relative to --evidence-dir):
    events/*.json
    leg_rules/*.yaml
    clocks/*.json
    exits/*.json
    special_funding/*.json
    <source>/<id>/raw.* + manifest.json      (snapshots referenced above)

`apply_evidence_inputs` merges a pack + security master + fee profile into a
DividendView for the CLI / tests. The same evaluator then runs unchanged.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo

import yaml

from entropy_arb.cross.dividend import DividendView, PairScenario
from entropy_arb.cross.dividend_events import (
    UNKNOWN,
    AdmissionEvidence,
    ComponentAmount,
    EventRevision,
    LegRule,
)
from entropy_arb.cross.dividend_funding import (
    ExitEvidence,
    FundingPoint,
    SpecialFundingEntry,
    StressAssumptions,
)
from entropy_arb.cross.dividend_recording import (
    LegClock,
    UtcInterval,
    interval_from_local,
)

# Explicit cap for pack record files and raw snapshots: checked via stat()
# before any read/hash so a hostile or accidental huge file is rejected with a
# visible reason instead of being loaded into memory. Configurable per call.
MAX_EVIDENCE_FILE_BYTES = 8 * 1024 * 1024


def _read_yaml_root(path: Optional[str], *, label: str, container_key: str,
                    container_type: type):
    """Shared YAML loader scaffold; returns (raw, path_str, error_reasons)."""
    if path is None:
        return None, None, None
    p = Path(path)
    if not p.exists():
        return None, str(p), (f"{UNKNOWN}:{label}_missing:{p}",)
    try:
        raw = yaml.safe_load(p.read_text())
    except Exception as exc:
        return None, str(p), (f"{UNKNOWN}:{label}_parse_error:{type(exc).__name__}:{exc}",)
    if not isinstance(raw, Mapping) or not isinstance(raw.get(container_key), container_type):
        return None, str(p), (f"{UNKNOWN}:{label}_malformed",)
    return raw, str(p), None


# --- security master -------------------------------------------------------------

@dataclass(frozen=True)
class SecurityRecord:
    security_id: str
    issuer: Optional[str] = None
    share_class: Optional[str] = None
    leverage_direction: Optional[str] = None
    leverage_multiple: Optional[float] = None
    split_version: Optional[str] = None
    verified_ts: Optional[int] = None
    evidence_expires_ts: Optional[int] = None
    source_ref: Optional[str] = None
    native_symbols: Mapping[str, str] = field(default_factory=dict)

    def admission_fields(self, market_id: str) -> dict[str, Any]:
        return {
            "security_id": self.security_id,
            "issuer": self.issuer,
            "share_class": self.share_class,
            "leverage_direction": self.leverage_direction,
            "leverage_multiple": self.leverage_multiple,
            "split_version": self.split_version,
            "verified_ts": self.verified_ts,
            "evidence_expires_ts": self.evidence_expires_ts,
            "native_symbol": self.native_symbols.get(market_id),
            "source_ref": self.source_ref,
        }


@dataclass(frozen=True)
class SecurityMaster:
    records: Mapping[str, SecurityRecord] = field(default_factory=dict)
    reasons: tuple[str, ...] = ()
    path: Optional[str] = None

    def record_for(self, security_id: Optional[str]) -> Optional[SecurityRecord]:
        if not security_id:
            return None
        return self.records.get(security_id.strip().upper())

    def record_for_market(self, market_id: str) -> Optional[SecurityRecord]:
        for key in sorted(self.records):
            rec = self.records[key]
            if market_id in rec.native_symbols:
                return rec
        return None

    def find_for_admission(self, market_id: str,
                           security_id: Optional[str]) -> Optional[SecurityRecord]:
        return self.record_for(security_id) or self.record_for_market(market_id)


def _float_strict(value: Any, name: str) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number, got bool")
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number, got {value!r}") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return out


def _int_strict(value: Any, name: str) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer, got bool")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    raise ValueError(f"{name} must be an integer, got {value!r}")


def _str_or_none(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def load_security_master(path: Optional[str]) -> SecurityMaster:
    """Load security_master.yaml; missing/invalid stays visible, never guessed."""
    if path is None:
        return SecurityMaster()
    raw, path_str, err = _read_yaml_root(
        path, label="security_master", container_key="securities",
        container_type=list)
    if err is not None:
        return SecurityMaster(reasons=err, path=path_str)
    assert raw is not None
    records: dict[str, SecurityRecord] = {}
    reasons: list[str] = []
    for idx, entry in enumerate(raw["securities"]):
        if not isinstance(entry, Mapping):
            reasons.append(f"{UNKNOWN}:security_master_entry_malformed:{idx}")
            continue
        sid = _str_or_none(entry.get("security_id"))
        if sid is None:
            reasons.append(f"{UNKNOWN}:security_master_entry_missing_security_id:{idx}")
            continue
        key = sid.upper()
        for fld in ("issuer", "share_class", "leverage_direction",
                    "leverage_multiple", "split_version", "verified_ts"):
            if entry.get(fld) is None or (isinstance(entry.get(fld), str)
                                          and not str(entry.get(fld)).strip()):
                reasons.append(f"security_master_missing_field:{sid}:{fld}")
        try:
            lev_mult = _float_strict(entry.get("leverage_multiple"), "leverage_multiple")
            verified_ts = _int_strict(entry.get("verified_ts"), "verified_ts")
            expires = _int_strict(entry.get("evidence_expires_ts"), "evidence_expires_ts")
        except ValueError as exc:
            reasons.append(f"security_master_bad_field:{sid}:{exc}")
            lev_mult = None
            verified_ts = None
            expires = None
        native_raw = entry.get("native_symbols") or {}
        native_symbols: dict[str, str] = {}
        if not isinstance(native_raw, Mapping):
            reasons.append(f"security_master_bad_native_symbols:{sid}")
        else:
            for market_id, sym in native_raw.items():
                s = _str_or_none(sym)
                if s is None:
                    reasons.append(
                        f"security_master_missing_native_symbol:{sid}:{market_id}")
                else:
                    native_symbols[str(market_id)] = s
        records[key] = SecurityRecord(
            security_id=sid, issuer=_str_or_none(entry.get("issuer")),
            share_class=_str_or_none(entry.get("share_class")),
            leverage_direction=_str_or_none(entry.get("leverage_direction")),
            leverage_multiple=lev_mult,
            split_version=_str_or_none(entry.get("split_version")),
            verified_ts=verified_ts, evidence_expires_ts=expires,
            source_ref=_str_or_none(entry.get("source_ref")),
            native_symbols=native_symbols)
    return SecurityMaster(records=records, reasons=tuple(reasons), path=path_str)


# --- fee profile -------------------------------------------------------------------

@dataclass(frozen=True)
class VenueFee:
    taker_bps: Optional[float] = None
    maker_bps: Optional[float] = None
    discount: Optional[float] = None

    def effective_taker_bps(self) -> Optional[float]:
        if self.taker_bps is None or self.discount is None:
            return None
        if not (0.0 <= self.discount <= 1.0):
            return None
        return self.taker_bps * (1.0 - self.discount)


@dataclass(frozen=True)
class FeeProfile:
    venues: Mapping[str, VenueFee] = field(default_factory=dict)
    reasons: tuple[str, ...] = ()
    path: Optional[str] = None

    def effective_taker_bps_for(self, market_id: str) -> Optional[float]:
        venue = market_id.split(".", 1)[0] if "." in market_id else market_id
        keys = [k for k in self.venues if venue == k or venue.startswith(k)]
        if not keys:
            return None
        key = max(keys, key=len)          # exact/longest prefix wins
        return self.venues[key].effective_taker_bps()


def load_fee_profile(path: Optional[str]) -> FeeProfile:
    """Load fee_profile.yaml; missing fields stay None (never 0).

    `maker_bps` is validated/kept for profile completeness, but v1 entries and
    exits are taker-only VWAP executions, so evaluate consumes only
    `effective_taker_bps()`.
    """
    if path is None:
        return FeeProfile()
    raw, path_str, err = _read_yaml_root(
        path, label="fee_profile", container_key="venues",
        container_type=Mapping)
    if err is not None:
        return FeeProfile(reasons=err, path=path_str)
    assert raw is not None
    venues: dict[str, VenueFee] = {}
    reasons: list[str] = []
    for key, entry in raw["venues"].items():
        venue = str(key).strip()
        if not isinstance(entry, Mapping):
            reasons.append(f"fee_profile_venue_malformed:{venue}")
            venues[venue] = VenueFee()
            continue
        try:
            taker = _float_strict(entry.get("taker_bps"), "taker_bps")
        except ValueError as exc:
            reasons.append(f"fee_profile_bad_field:{venue}:taker_bps:{exc}")
            taker = None
        try:
            maker = _float_strict(entry.get("maker_bps"), "maker_bps")
        except ValueError as exc:
            reasons.append(f"fee_profile_bad_field:{venue}:maker_bps:{exc}")
            maker = None
        try:
            discount = _float_strict(entry.get("discount"), "discount")
        except ValueError as exc:
            reasons.append(f"fee_profile_bad_field:{venue}:discount:{exc}")
            discount = None
        if "taker_bps" not in entry or taker is None:
            reasons.append(f"fee_profile_missing_field:{venue}:taker_bps")
        if "maker_bps" not in entry or maker is None:
            reasons.append(f"fee_profile_missing_field:{venue}:maker_bps")
        if "discount" not in entry or discount is None:
            reasons.append(f"fee_profile_missing_field:{venue}:discount")
        if discount is not None and not (0.0 <= discount <= 1.0):
            reasons.append(f"fee_profile_bad_discount:{venue}:{discount}")
        venues[venue] = VenueFee(taker_bps=taker, maker_bps=maker, discount=discount)
    return FeeProfile(venues=venues, reasons=tuple(reasons), path=path_str)


# --- evidence pack -------------------------------------------------------------------

@dataclass(frozen=True)
class EvidenceRecord:
    kind: str
    path: str
    source_ref: Optional[str]
    accepted: bool
    reasons: tuple[str, ...] = ()
    expires_ts: Optional[int] = None
    reviewed_by: Optional[str] = None
    reviewed_at: Optional[int] = None


@dataclass(frozen=True)
class ExitRecord:
    event_id: str
    long_market_id: str
    short_market_id: str
    exit_evidence: ExitEvidence
    expected_exit_ts: Optional[int]
    delayed_exit_ts: Optional[int]
    other_incremental_costs: Optional[float]
    stress: StressAssumptions
    source_ref: str


@dataclass(frozen=True)
class SpecialRecord:
    event_id: str
    venue: str
    market_id: str
    side: int                      # +1 long leg, -1 short leg
    entry: SpecialFundingEntry
    source_ref: str


@dataclass(frozen=True)
class EvidencePack:
    root: Optional[str] = None
    revisions: tuple[EventRevision, ...] = ()
    leg_rules: tuple[LegRule, ...] = ()
    clocks: tuple[LegClock, ...] = ()
    exits: tuple[ExitRecord, ...] = ()
    special_funding: tuple[SpecialRecord, ...] = ()
    records: tuple[EvidenceRecord, ...] = ()
    reasons: tuple[str, ...] = ()
    digest: str = ""


_CATEGORIES = (("events", (".json",)), ("leg_rules", (".yaml", ".yml", ".json")),
               ("clocks", (".json",)), ("exits", (".json",)),
               ("special_funding", (".json",)))


def _file_size(path: Path) -> Optional[int]:
    try:
        return path.stat().st_size
    except OSError:
        return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_raw(root: Path, data: Mapping[str, Any], *,
                max_file_bytes: int = MAX_EVIDENCE_FILE_BYTES
                ) -> tuple[Optional[tuple[str, str]], list[str]]:
    raw = data.get("raw_snapshot")
    if not isinstance(raw, Mapping):
        return None, ["missing_raw_snapshot"]
    rel = raw.get("path")
    sha = raw.get("sha256")
    reasons: list[str] = []
    if not isinstance(rel, str) or not rel.strip():
        reasons.append("missing_raw_snapshot_path")
        rel = None
    if not isinstance(sha, str) or not sha.strip():
        reasons.append("missing_raw_snapshot_sha256")
        sha = None
    if reasons:
        return None, reasons
    assert rel is not None and sha is not None
    root_resolved = root.resolve()
    target = (root / rel).resolve()
    if target != root_resolved and root_resolved not in target.parents:
        return None, [f"raw_snapshot_outside_root:{rel}"]
    if not target.is_file():
        return None, [f"raw_snapshot_missing_file:{rel}"]
    size = _file_size(target)
    if size is None:
        return None, [f"raw_snapshot_stat_error:{rel}"]
    if size > max_file_bytes:
        return None, [f"raw_snapshot_too_large:{rel}:{size}>{max_file_bytes}"]
    actual = _sha256_file(target)
    if actual.lower() != sha.strip().lower():
        return None, [f"raw_snapshot_sha256_mismatch:{rel}"]
    return (rel, sha.strip().lower()), []


def _parse_iso_dt(text: Any, tz_name: str, name: str) -> dt.datetime:
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"{name} must be an ISO datetime string")
    norm = text.strip()
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(norm)
    except ValueError as exc:
        raise ValueError(f"{name} invalid ISO datetime {text!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(tz_name))
    return parsed


def _parse_ts(value: Any, tz_name: str, name: str) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} must be timestamp/int or ISO string")
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise ValueError(f"{name} must be finite")
        return int(value)
    if isinstance(value, str):
        return int(round(_parse_iso_dt(value, tz_name, name).timestamp()))
    raise ValueError(f"{name} must be timestamp/int or ISO string, got {value!r}")


def _parse_intervals(raw: Any, tz_name: str, name: str) -> tuple[UtcInterval, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"{name} must be a list")
    out: list[UtcInterval] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError(f"{name} interval must be a mapping")
        if "start_ts" in item and "end_ts" in item:
            start = _int_strict(item["start_ts"], f"{name}.start_ts")
            end = _int_strict(item["end_ts"], f"{name}.end_ts")
            if start is None or end is None:
                raise ValueError(f"{name} interval needs start_ts/end_ts")
            out.append(UtcInterval(
                start_ts=start, end_ts=end,
                tz_name=str(item.get("tz_name", tz_name)),
                origin_start=str(item.get("origin_start", "")),
                origin_end=str(item.get("origin_end", ""))))
        elif "start" in item and "end" in item:
            tz = str(item.get("tz_name", tz_name))
            start_dt = _parse_iso_dt(item["start"], tz, f"{name}.start")
            end_dt = _parse_iso_dt(item["end"], tz, f"{name}.end")
            out.append(interval_from_local(start_dt, end_dt))
        else:
            raise ValueError(f"{name} interval needs start_ts/end_ts or start/end")
    return tuple(out)


def _bool_field(data: Mapping[str, Any], key: str, default: bool = False) -> bool:
    if key not in data or data[key] is None:
        return default
    if not isinstance(data[key], bool):
        raise ValueError(f"{key} must be bool")
    return bool(data[key])


def _req_str(data: Mapping[str, Any], key: str) -> str:
    val = data.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"missing/invalid required string field {key}")
    return val.strip()


def _req_int(data: Mapping[str, Any], key: str) -> int:
    if key not in data or data.get(key) is None:
        raise ValueError(f"missing required integer field {key}")
    val = _int_strict(data.get(key), key)
    assert val is not None
    return val


def _parse_event(data: Mapping[str, Any], source_ref: str) -> EventRevision:
    ex_raw = _req_str(data, "ex_date")
    ex_date = dt.date.fromisoformat(ex_raw)
    comps_raw = data.get("components", [])
    if comps_raw is None:
        comps_raw = []
    if not isinstance(comps_raw, list):
        raise ValueError("components must be a list")
    comps: list[ComponentAmount] = []
    for c in comps_raw:
        if not isinstance(c, Mapping):
            raise ValueError("component must be a mapping")
        comps.append(ComponentAmount(
            kind=_req_str(c, "kind"), status=_req_str(c, "status"),
            amount_low=_float_strict(c.get("amount_low"), "amount_low"),
            amount_high=_float_strict(c.get("amount_high"), "amount_high"),
            currency=_str_or_none(c.get("currency"))))
    rec_date = data.get("record_date")
    pay_date = data.get("pay_date")
    if rec_date is not None:
        rec_date = dt.date.fromisoformat(_req_str(data, "record_date"))
    if pay_date is not None:
        pay_date = dt.date.fromisoformat(_req_str(data, "pay_date"))
    return EventRevision(
        revision_id=_req_str(data, "revision_id"),
        security_id=_req_str(data, "security_id"),
        action_type=_req_str(data, "action_type"),
        batch=_req_str(data, "batch"),
        scope=_req_str(data, "scope"),
        ex_date=ex_date,
        received_ts=_req_int(data, "received_ts"),
        received_seq=_req_int(data, "received_seq"),
        source_ref=source_ref,
        components=tuple(comps),
        announcement_status=str(data.get("announcement_status", "ACTIVE")),
        record_date=rec_date, pay_date=pay_date,
        tz_name=str(data.get("tz_name", "America/New_York")),
        published_ts=_req_int(data, "published_ts"),
        effective_from_ts=_int_strict(data.get("effective_from_ts"), "effective_from_ts"),
        effective_to_ts=_int_strict(data.get("effective_to_ts"), "effective_to_ts"),
        verified_ts=_int_strict(data.get("verified_ts"), "verified_ts"),
        is_special=_bool_field(data, "is_special"),
        manual_watch=_bool_field(data, "manual_watch"))


def _parse_leg_rule(data: Mapping[str, Any], source_ref: str) -> LegRule:
    comp_raw = data.get("compensation")
    comp = str(comp_raw).strip().upper() if isinstance(comp_raw, str) and comp_raw.strip() \
        else "UNKNOWN"
    if comp not in ("FULL", "PARTIAL", "EXPLICIT_NONE", "UNKNOWN"):
        comp = "UNKNOWN"  # vague wording is not evidence; keep UNKNOWN, never guess
    kinds_raw = data.get("component_kinds")
    if kinds_raw is None:
        kinds: tuple[str, ...] = ()
    elif isinstance(kinds_raw, (list, tuple)):
        if not all(isinstance(k, str) for k in kinds_raw):
            raise ValueError("component_kinds must be strings")
        kinds = tuple(str(k) for k in kinds_raw)
    else:
        raise ValueError("component_kinds must be a list")
    return LegRule(
        event_id=_req_str(data, "event_id"), venue=_req_str(data, "venue"),
        native_id=_req_str(data, "native_id"), compensation=comp,
        received_ts=_req_int(data, "received_ts"),
        received_seq=_req_int(data, "received_seq"),
        source_ref=source_ref,
        compensation_fraction=_float_strict(data.get("compensation_fraction"),
                                            "compensation_fraction"),
        component_kinds=kinds,
        eligibility_snapshot_ts=_int_strict(data.get("eligibility_snapshot_ts"),
                                            "eligibility_snapshot_ts"),
        eligibility_verified=_bool_field(data, "eligibility_verified"),
        exclusion_verified=_bool_field(data, "exclusion_verified"),
        basis=str(data.get("basis", "VERIFIED")),
        evidence_expires_ts=_int_strict(data.get("evidence_expires_ts"),
                                        "evidence_expires_ts"),
        verified_ts=_int_strict(data.get("verified_ts"), "verified_ts"))


def _parse_clock(data: Mapping[str, Any], source_ref: str) -> LegClock:
    tz = str(data.get("tz_name", "UTC"))
    reg_raw = data.get("regular_settlement_ts") or []
    if not isinstance(reg_raw, list):
        raise ValueError("regular_settlement_ts must be a list")
    regular = tuple(
        ts for ts in (_parse_ts(v, tz, "regular_settlement_ts") for v in reg_raw)
        if ts is not None)
    return LegClock(
        event_id=_req_str(data, "event_id"), market_id=_req_str(data, "market_id"),
        venue=_req_str(data, "venue"), tz_name=tz,
        increase_banned=_parse_intervals(data.get("increase_banned"), tz,
                                         "increase_banned"),
        halted=_parse_intervals(data.get("halted"), tz, "halted"),
        eligible=_parse_intervals(data.get("eligible"), tz, "eligible"),
        eligibility_snapshot_ts=_parse_ts(data.get("eligibility_snapshot_ts"), tz,
                                          "eligibility_snapshot_ts"),
        eligibility_verified=_bool_field(data, "eligibility_verified"),
        evidence_expires_ts=_parse_ts(data.get("evidence_expires_ts"), tz,
                                      "evidence_expires_ts"),
        regular_settlement_ts=regular,
        special_settlement_ts=_parse_ts(data.get("special_settlement_ts"), tz,
                                        "special_settlement_ts"),
        ex_ts=_parse_ts(data.get("ex_ts"), tz, "ex_ts"),
        us_open_ts=_parse_ts(data.get("us_open_ts"), tz, "us_open_ts"),
        index_switch_ts=_parse_ts(data.get("index_switch_ts"), tz, "index_switch_ts"),
        observed_unlock_ts=_parse_ts(data.get("observed_unlock_ts"), tz,
                                     "observed_unlock_ts"),
        source_ref=source_ref,
        received_seq=_req_int(data, "received_seq"))


def _parse_exit(data: Mapping[str, Any], source_ref: str) -> ExitRecord:
    expected_exit_ts = _int_strict(data.get("expected_exit_ts"), "expected_exit_ts")
    delayed_exit_ts = _int_strict(data.get("delayed_exit_ts"), "delayed_exit_ts")
    other = _float_strict(data.get("other_incremental_costs"),
                          "other_incremental_costs")
    if other is not None and other < 0:
        raise ValueError("other_incremental_costs must be >= 0")
    stress_raw = data.get("stress")
    if stress_raw is None:
        stress_raw = {}
    if not isinstance(stress_raw, Mapping):
        raise ValueError("stress must be a mapping")
    stress = StressAssumptions(
        comp_shortfall_per_share=_float_strict(
            stress_raw.get("comp_shortfall_per_share"), "comp_shortfall_per_share"),
        short_overcharge_per_share=_float_strict(
            stress_raw.get("short_overcharge_per_share"), "short_overcharge_per_share"),
        exit_spread_worsening_per_share=_float_strict(
            stress_raw.get("exit_spread_worsening_per_share"),
            "exit_spread_worsening_per_share"))
    basis = data.get("basis", UNKNOWN)
    if not isinstance(basis, str):
        raise ValueError("basis must be a string")
    ev = ExitEvidence(
        expected_exit_ts=expected_exit_ts, basis=basis,
        reliable=_bool_field(data, "reliable"), source_ref=source_ref,
        normal_range_low=_float_strict(data.get("normal_range_low"), "normal_range_low"),
        normal_range_high=_float_strict(data.get("normal_range_high"), "normal_range_high"))
    return ExitRecord(
        event_id=_req_str(data, "event_id"),
        long_market_id=_req_str(data, "long_market_id"),
        short_market_id=_req_str(data, "short_market_id"),
        exit_evidence=ev, expected_exit_ts=expected_exit_ts,
        delayed_exit_ts=delayed_exit_ts, other_incremental_costs=other,
        stress=stress, source_ref=source_ref)


def _parse_side(value: Any) -> int:
    if value in (+1, 1) and not isinstance(value, bool):
        return +1
    if value in (-1,) and not isinstance(value, bool):
        return -1
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("long", "+1", "1"):
            return +1
        if low in ("short", "-1"):
            return -1
    raise ValueError(f"side must be long/short or +1/-1, got {value!r}")


def _parse_special(data: Mapping[str, Any], source_ref: str) -> SpecialRecord:
    side = _parse_side(data.get("side", data.get("leg")))
    entry = SpecialFundingEntry(
        venue=_req_str(data, "venue"),
        settlement_id=_req_str(data, "settlement_id"),
        amount_per_share=_float_strict(data.get("amount_per_share"), "amount_per_share"),
        kind=str(data.get("kind", "SPECIAL")),
        market_id=_req_str(data, "market_id"),
        settlement_ts=_int_strict(data.get("settlement_ts"), "settlement_ts"))
    return SpecialRecord(
        event_id=_req_str(data, "event_id"), venue=entry.venue,
        market_id=entry.market_id, side=side, entry=entry, source_ref=source_ref)


_PARSERS = {
    "events": _parse_event,
    "leg_rules": _parse_leg_rule,
    "clocks": _parse_clock,
    "exits": _parse_exit,
    "special_funding": _parse_special,
}


def _load_record(root: Path, kind: str, path: Path, *,
                 max_file_bytes: int = MAX_EVIDENCE_FILE_BYTES):
    rel = str(path.relative_to(root))
    try:
        text = path.read_text()
        data = json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)
    except Exception as exc:
        return None, EvidenceRecord(kind, rel, None, False,
                                    (f"parse_error:{type(exc).__name__}:{exc}",))
    if not isinstance(data, Mapping):
        return None, EvidenceRecord(kind, rel, None, False,
                                    ("schema_invalid:not_a_mapping",))
    source_ref = _str_or_none(data.get("source_ref"))
    reasons: list[str] = []
    if source_ref is None:
        reasons.append("missing_source_ref")
    _, raw_reasons = _verify_raw(root, data, max_file_bytes=max_file_bytes)
    reasons.extend(raw_reasons)
    if reasons:
        return None, EvidenceRecord(kind, rel, source_ref, False, tuple(reasons))
    assert source_ref is not None
    try:
        obj = _PARSERS[kind](data, source_ref)
    except Exception as exc:
        return None, EvidenceRecord(
            kind, rel, source_ref, False,
            (f"schema_invalid:{type(exc).__name__}:{exc}",))
    expires = None
    for attr in ("evidence_expires_ts", "effective_to_ts"):
        val = getattr(obj, attr, None)
        if isinstance(val, int) and not isinstance(val, bool):
            expires = val
            break
    reviewed_by = _str_or_none(data.get("reviewed_by"))
    try:
        reviewed_at = _int_strict(data.get("reviewed_at"), "reviewed_at")
    except ValueError:
        reviewed_at = None
    return obj, EvidenceRecord(kind, rel, source_ref, True, (), expires,
                               reviewed_by, reviewed_at)


def load_evidence_pack(root_arg: Optional[str], *,
                       max_file_bytes: int = MAX_EVIDENCE_FILE_BYTES) -> EvidencePack:
    """Load and validate a human-verified evidence directory (never raises)."""
    if root_arg is None:
        return EvidencePack(digest=hashlib.sha256(b"[]").hexdigest())
    if isinstance(max_file_bytes, bool) or not isinstance(max_file_bytes, int) \
            or max_file_bytes <= 0:
        return EvidencePack(
            root=str(root_arg),
            reasons=(f"{UNKNOWN}:evidence_max_file_bytes_invalid:{max_file_bytes}",),
            digest=hashlib.sha256(b"[]").hexdigest())
    root = Path(root_arg)
    if not root.is_dir():
        return EvidencePack(
            root=str(root),
            reasons=(f"{UNKNOWN}:evidence_dir_missing:{root}",),
            digest=hashlib.sha256(b"[]").hexdigest())
    buckets: dict[str, list[Any]] = {kind: [] for kind, _ in _CATEGORIES}
    metas: list[EvidenceRecord] = []
    reasons: list[str] = []
    digest_parts: list[list[str]] = []
    for kind, suffixes in _CATEGORIES:
        d = root / kind
        if not d.is_dir():
            reasons.append(f"{UNKNOWN}:evidence_category_missing:{kind}")
            continue
        files = sorted(p for p in d.iterdir()
                       if p.is_file() and p.suffix.lower() in suffixes)
        for path in files:
            rel = str(path.relative_to(root))
            size = _file_size(path)
            if size is None or size > max_file_bytes:
                marker = "stat_error" if size is None else f"oversized:{size}"
                digest_parts.append([rel, marker])
                reason = ("record_file_stat_error" if size is None else
                          f"record_file_too_large:{size}>{max_file_bytes}")
                metas.append(EvidenceRecord(kind, rel, None, False, (reason,)))
                continue
            digest_parts.append([rel, _sha256_file(path)])
            obj, meta = _load_record(root, kind, path,
                                     max_file_bytes=max_file_bytes)
            metas.append(meta)
            if meta.accepted and obj is not None:
                buckets[kind].append(obj)
    digest = hashlib.sha256(json.dumps(digest_parts, sort_keys=True).encode()).hexdigest()
    return EvidencePack(
        root=str(root), revisions=tuple(buckets["events"]),
        leg_rules=tuple(buckets["leg_rules"]), clocks=tuple(buckets["clocks"]),
        exits=tuple(buckets["exits"]), special_funding=tuple(buckets["special_funding"]),
        records=tuple(sorted(metas, key=lambda m: (m.kind, m.path))),
        reasons=tuple(reasons), digest=digest)


# --- health + view application ------------------------------------------------------

def evidence_pack_health(pack: Optional[EvidencePack], *,
                         unapplied: tuple[str, ...] = ()) -> dict[str, Any]:
    if pack is None:
        return {}
    return {
        "root": pack.root,
        "digest": pack.digest,
        "accepted": sum(1 for r in pack.records if r.accepted),
        "reviewed": [{"kind": r.kind, "path": r.path,
                      "reviewed_by": r.reviewed_by,
                      "reviewed_at": r.reviewed_at}
                     for r in pack.records if r.accepted and r.reviewed_by],
        "rejected": [{"kind": r.kind, "path": r.path,
                      "source_ref": r.source_ref, "reasons": list(r.reasons)}
                     for r in pack.records if not r.accepted],
        "unapplied": list(unapplied),
        "reasons": list(pack.reasons),
    }


def security_master_health(sm: Optional[SecurityMaster]) -> dict[str, Any]:
    if sm is None:
        return {}
    return {"path": sm.path, "securities": sorted(sm.records),
            "reasons": list(sm.reasons)}


def fee_profile_health(fp: Optional[FeeProfile]) -> dict[str, Any]:
    if fp is None:
        return {}
    return {"path": fp.path, "venues": sorted(fp.venues),
            "reasons": list(fp.reasons)}


def input_sources_health(*, evidence_pack: Optional[EvidencePack] = None,
                         security_master: Optional[SecurityMaster] = None,
                         fee_profile: Optional[FeeProfile] = None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if evidence_pack is not None:
        out["evidence_pack"] = evidence_pack_health(evidence_pack)
    if security_master is not None:
        out["security_master"] = security_master_health(security_master)
    if fee_profile is not None:
        out["fee_profile"] = fee_profile_health(fee_profile)
    return out


def _join_refs(*refs: str) -> str:
    return ";".join(r for r in dict.fromkeys(refs) if r)


def apply_evidence_inputs(
        view: DividendView, *,
        evidence_pack: Optional[EvidencePack] = None,
        security_master: Optional[SecurityMaster] = None,
        fee_profile: Optional[FeeProfile] = None) -> DividendView:
    """Overlay pack/config inputs onto a DividendView (pure; no I/O).

    - pack events/rules/clocks merge; pack leg rules replace live
      `unknown_leg_rule` placeholders for the same (event, native contract).
    - security master fills identity fields on matching admissions (missing
      fields become None; machine contract fields are kept), but it never
      resurrects an admission whose machine listing gate failed: `verified_ts`
      stays unverified and `listing_ok` stays False.
    - fee profile attaches effective taker bps per leg (an absent venue does
      not wipe an exchange-published fee already on the scenario); evaluate
      converts them to per-share fees at the capacity/exit VWAPs (None stays
      UNKNOWN). `maker_bps` is profile completeness only: v1 entries/exits are
      taker-only VWAP walks.
    - exits/special_funding overlay matching scenarios (exit records also
      create a scenario when none exists); unmatched special funding records
      are recorded in `view.unapplied_evidence` with visible reasons.
    """
    cursor = view.cursor_seq
    revisions = list(view.revisions)
    seen_revs = {r.revision_id for r in revisions}
    if evidence_pack is not None:
        for r in evidence_pack.revisions:
            if r.revision_id not in seen_revs:
                revisions.append(r)
                seen_revs.add(r.revision_id)
            cursor = max(cursor, r.received_seq)

    rules = list(view.leg_rules)
    if evidence_pack is not None:
        for pr in evidence_pack.leg_rules:
            rules = [r for r in rules
                     if not (r.event_id == pr.event_id and r.native_id == pr.native_id
                             and r.source_ref.startswith("live:unknown_leg_rule"))]
            rules.append(pr)
            cursor = max(cursor, pr.received_seq)

    clocks = list(view.clocks)
    if evidence_pack is not None:
        for pc in evidence_pack.clocks:
            clocks = [c for c in clocks
                      if not (c.event_id == pc.event_id
                              and c.market_id == pc.market_id)]
            clocks.append(pc)
            cursor = max(cursor, pc.received_seq)

    admissions = list(view.admissions)
    if security_master is not None and security_master.records:
        updated: list[AdmissionEvidence] = []
        for a in admissions:
            sec_rec = security_master.find_for_admission(a.market_id, a.security_id)
            if sec_rec is None:
                updated.append(a)
                continue
            fields = sec_rec.admission_fields(a.market_id)
            updated.append(dataclasses.replace(
                a, security_id=fields["security_id"], issuer=fields["issuer"],
                share_class=fields["share_class"],
                leverage_direction=fields["leverage_direction"],
                leverage_multiple=fields["leverage_multiple"],
                split_version=fields["split_version"],
                verified_ts=(fields["verified_ts"] if a.listing_ok
                             else a.verified_ts),
                evidence_expires_ts=fields["evidence_expires_ts"],
                native_symbol=(fields["native_symbol"]
                               if fields["native_symbol"] is not None
                               else a.native_symbol),
                listing_ok=a.listing_ok,
                source_ref=_join_refs(
                    a.source_ref or "", str(fields["source_ref"] or ""))))
        admissions = updated

    scenarios = list(view.scenarios)
    unapplied: list[str] = list(view.unapplied_evidence)
    if evidence_pack is not None:
        for exit_rec in evidence_pack.exits:
            matches = [i for i, s in enumerate(scenarios)
                       if s.event_id == exit_rec.event_id
                       and s.long_market_id == exit_rec.long_market_id
                       and s.short_market_id == exit_rec.short_market_id]
            if not matches:
                def _unknown_point(market_id: str, side: int) -> FundingPoint:
                    return FundingPoint(
                        venue=market_id.split(".", 1)[0] if "." in market_id else market_id,
                        market_id=market_id, settlement_ts=None, side=side,
                        rate=None, mark_price=None,
                        source_ref="evidence:funding_unavailable")
                scenarios.append(PairScenario(
                    event_id=exit_rec.event_id,
                    long_market_id=exit_rec.long_market_id,
                    short_market_id=exit_rec.short_market_id, received_seq=0,
                    long_funding_points=(_unknown_point(exit_rec.long_market_id, +1),),
                    short_funding_points=(_unknown_point(exit_rec.short_market_id, -1),),
                    other_incremental_costs=exit_rec.other_incremental_costs,
                    expected_exit_ts=exit_rec.expected_exit_ts,
                    delayed_exit_ts=exit_rec.delayed_exit_ts,
                    exit_evidence=exit_rec.exit_evidence, stress=exit_rec.stress,
                    source_ref=exit_rec.source_ref))
                continue
            for i in matches:
                s = scenarios[i]
                scenarios[i] = dataclasses.replace(
                    s, other_incremental_costs=exit_rec.other_incremental_costs,
                    expected_exit_ts=exit_rec.expected_exit_ts,
                    delayed_exit_ts=exit_rec.delayed_exit_ts,
                    exit_evidence=exit_rec.exit_evidence, stress=exit_rec.stress,
                    source_ref=_join_refs(s.source_ref, exit_rec.source_ref))
        for special_rec in evidence_pack.special_funding:
            applied = False
            for i, s in enumerate(scenarios):
                if s.event_id != special_rec.event_id:
                    continue
                if special_rec.side > 0 and s.long_market_id == special_rec.market_id:
                    scenarios[i] = dataclasses.replace(
                        s, long_specials=s.long_specials + (special_rec.entry,),
                        source_ref=_join_refs(s.source_ref, special_rec.source_ref))
                    applied = True
                elif special_rec.side < 0 and s.short_market_id == special_rec.market_id:
                    scenarios[i] = dataclasses.replace(
                        s, short_specials=s.short_specials + (special_rec.entry,),
                        source_ref=_join_refs(s.source_ref, special_rec.source_ref))
                    applied = True
            if not applied:
                unapplied.append(
                    f"special_funding_unmatched:{special_rec.event_id}:"
                    f"{special_rec.market_id}:side={special_rec.side}:"
                    f"{special_rec.entry.settlement_id}")

    if fee_profile is not None:
        updated_scenarios = []
        for s in scenarios:
            long_bps = fee_profile.effective_taker_bps_for(s.long_market_id)
            short_bps = fee_profile.effective_taker_bps_for(s.short_market_id)
            updated_scenarios.append(dataclasses.replace(
                s,
                long_fee_bps=(long_bps if long_bps is not None
                              else s.long_fee_bps),
                short_fee_bps=(short_bps if short_bps is not None
                               else s.short_fee_bps)))
        scenarios = updated_scenarios

    for s in scenarios:
        cursor = max(cursor, s.received_seq)
    return dataclasses.replace(
        view, cursor_seq=cursor, revisions=tuple(revisions),
        leg_rules=tuple(rules), clocks=tuple(clocks),
        admissions=tuple(admissions), scenarios=tuple(scenarios),
        unapplied_evidence=tuple(dict.fromkeys(unapplied)))
