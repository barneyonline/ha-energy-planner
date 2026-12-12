"""Shared fail-closed safety-state parsing."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

DRY_RUN_READY_CYCLES_REQUIRED = 1
# Internal projection only. Never read authority from persisted configuration.
FORCED_AREAS = "_runtime_forced_areas"


def is_restored_state(state: Any) -> bool:
    """A restored HA value is not evidence of live device state."""
    return bool((getattr(state, "attributes", {}) or {}).get("restored"))


def control_area(asset: str) -> str:
    """Map a planner asset to its operator control area."""
    return "hvac" if asset == "daikin" else asset


def forced(options: Mapping[str, Any], asset: str) -> bool:
    """Only in-memory tuples created by the entry coordinator grant an override."""
    areas = options.get(FORCED_AREAS)
    return isinstance(areas, tuple) and control_area(asset) in areas

_MAX_REASONABLE_LEGACY_READY_CYCLES = 10_000
_CONTROL_AREA_ASSETS = {
    "ev": "ev", "hvac": "daikin", "enphase": "enphase", "enphase_export_limit": "enphase_export_limit",
}


@dataclass(frozen=True, slots=True)
class ProductionSafetyState:
    """Defensively parsed production-gate state."""

    raw: dict[str, Any]
    armed: bool
    dry_run_ready_cycles: int
    dry_run_evidence_fingerprint: str | None


def strict_bool(value: Any, *, default: bool = False) -> bool:
    """Accept only actual booleans, falling back safely for corrupt values."""
    return value if isinstance(value, bool) else default


def parse_production_state(value: Any) -> ProductionSafetyState:
    """Return bounded fail-closed production state from persisted data."""
    raw = dict(value) if isinstance(value, Mapping) else {}
    cycles_value = raw.get("dry_run_ready_cycles", 0)
    cycles = 0
    if (
        isinstance(cycles_value, int)
        and not isinstance(cycles_value, bool)
        and 0 <= cycles_value <= _MAX_REASONABLE_LEGACY_READY_CYCLES
    ):
        cycles = min(cycles_value, DRY_RUN_READY_CYCLES_REQUIRED)
    fingerprint_value = raw.get("dry_run_evidence_fingerprint")
    fingerprint = fingerprint_value if isinstance(fingerprint_value, str) and fingerprint_value else None
    return ProductionSafetyState(
        raw=raw,
        armed=raw.get("armed") is True,
        dry_run_ready_cycles=cycles,
        dry_run_evidence_fingerprint=fingerprint,
    )


def control_pause_reason(value: Any, now: datetime, *, asset: str | None = None) -> str | None:
    """Return a pause rejection reason, treating malformed active state as paused."""
    if isinstance(value, dict) and "scopes" in value:
        for record in _pause_scopes(value):
            if reason := _single_pause_reason(record, now, asset):
                return reason
        return None
    return _single_pause_reason(value, now, asset)


def _single_pause_reason(value: Any, now: datetime, asset: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        return "planner_paused"
    if not value:
        return None
    active = value.get("active")
    if active is False or str(active).lower() in {"false", "off", "0"}:
        return None
    legacy_pause = active is None and any(key in value for key in ("until", "assets", "reason"))
    if active is None:
        if not legacy_pause:
            return None
    elif active is not True:
        return "planner_paused"
    until = _datetime_or_none(value.get("until"))
    if value.get("until") is not None and until is None:
        return "planner_paused"
    if until is not None and _as_utc(now) >= until:
        return None
    assets = value.get("assets")
    if asset is None or assets is None:
        return "planner_paused"
    if isinstance(assets, str):
        asset_values = {assets}
    elif isinstance(assets, list) and all(isinstance(item, str) for item in assets):
        asset_values = set(assets)
    else:
        return "planner_paused"
    if not asset_values or not asset_values <= {"all", *_CONTROL_AREA_ASSETS.values()} or "all" in asset_values:
        return "planner_paused"
    return f"{asset}_control_paused" if asset in asset_values else None


def _pause_scopes(value: dict[str, Any]) -> list[dict[str, Any]]:
    """Read the bounded collection without recursively trusting nested records."""
    scopes = value["scopes"]
    if not isinstance(scopes, list) or not scopes or not all(
        isinstance(item, dict) and item.get("active") is True and "scopes" not in item
        and isinstance(item.get("assets"), list) and len(item["assets"]) == 1
        and item["assets"][0] in _CONTROL_AREA_ASSETS.values()
        for item in scopes
    ):
        return [{"active": True, "assets": ["all"], "malformed": True}]
    return scopes


def _active_scopes(value: Any, now: datetime) -> list[dict[str, Any]]:
    if isinstance(value, dict) and "scopes" in value:
        return [record for record in _pause_scopes(value) if _single_pause_reason(record, now, None)]
    if not _single_pause_reason(value, now, None):
        return []
    if not isinstance(value, dict):
        return [{"active": True, "assets": ["all"], "malformed": True}]
    if value.get("active") is not True and value.get("active") is not None:
        # An invalid flag blocks all assets regardless of its purported expiry.
        return [{**value, "active": True, "assets": ["all"], "until": None, "malformed": True}]
    return [value]


def _latest_pause_expiry(records: list[dict[str, Any]]) -> datetime | None:
    """An indefinite hold outlasts every timed one."""
    ends = [_datetime_or_none(record.get("until")) for record in records]
    return None if None in ends else max((end for end in ends if end is not None), default=None)


def _pause_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    if len(records) == 1:
        return dict(records[0])
    return {
        "active": True,
        "assets": list(dict.fromkeys(asset for record in records for asset in record["assets"])),
        "until": _latest_pause_expiry(records),
        "reason": "multiple_pauses",
        "scopes": records,
    }


def update_control_pause(
    value: Any, now: datetime, *, add: dict[str, Any] | None = None, resume: str | None = None,
    reason: str = "user_requested",
) -> dict[str, Any]:
    """Retain the longest hold per asset, independently tracking failed stop backoff."""
    records = _active_scopes(value, now)
    if add is not None:
        if not records:
            return add
        records.append(add)
    retained: dict[tuple[str, bool], dict[str, Any]] = {}
    forever = datetime.max.replace(tzinfo=UTC)
    for record in records:
        for asset in _CONTROL_AREA_ASSETS.values():
            if resume in ("all", asset) or not _single_pause_reason(record, now, asset):
                continue
            key = (asset, record.get("safety_stop_failure") is True)
            end = _datetime_or_none(record.get("until"))
            previous = retained.get(key)
            if previous and (end or forever) <= (_datetime_or_none(previous["until"]) or forever):
                continue
            retained[key] = {**record, "active": True, "assets": [asset], "until": end}
    if not retained:
        return {"active": False, "assets": [], "resumed_at": now, "reason": reason}
    return _pause_summary(list(retained.values()))


def control_pause_until(value: Any, now: datetime, asset: str) -> datetime | None:
    """Find the retry deadline for one paused asset, independent of other holds."""
    return _latest_pause_expiry([
        record for record in _active_scopes(value, now) if _single_pause_reason(record, now, asset)
    ])


def ev_stop_failure_paused(value: Any, now: datetime) -> bool:
    """An ordinary operator pause must not extend an expired safety-stop backoff."""
    return any(record.get("safety_stop_failure") is True and _single_pause_reason(record, now, "ev")
               for record in _active_scopes(value, now))


def control_pause_status(value: Any, now: datetime) -> dict[str, Any]:
    """Return effective pause state while retaining bounded audit fields."""
    if value is None or value == {}:
        return {"active": False, "expired": False}
    if not isinstance(value, dict):
        return {
            "active": True,
            "expired": False,
            "reason": "planner_paused",
            "assets": ["all"],
            "until": None,
            "malformed": True,
        }
    if records := _active_scopes(value, now):
        value = _pause_summary(records)
    status = dict(value)
    raw_active = value.get("active")
    explicitly_inactive = raw_active is False or str(raw_active).lower() in {
        "false",
        "off",
        "0",
    }
    until = _datetime_or_none(value.get("until"))
    expired = bool(
        not explicitly_inactive
        and until is not None
        and _as_utc(now) >= until
    )
    active = control_pause_reason(value, now) is not None
    status["active"] = active
    status["expired"] = expired
    if active and not status.get("reason"):
        status["reason"] = "planner_paused"
    if value.get("until") is not None and until is None:
        status["malformed"] = True
    return status


def partition_control_areas_by_pause(
    value: Any,
    now: datetime,
    areas: list[str],
) -> tuple[list[str], list[str]]:
    """Return available and paused control areas using runtime asset semantics."""
    available: list[str] = []
    paused: list[str] = []
    for area in areas:
        asset = _CONTROL_AREA_ASSETS.get(area)
        if asset is None or control_pause_reason(value, now, asset=asset) is not None:
            paused.append(area)
        else:
            available.append(area)
    return available, paused


def _datetime_or_none(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _as_utc(value)
    if not isinstance(value, str):
        return None
    try:
        return _as_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
