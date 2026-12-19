"""Bounded availability log details from known issue codes and entity mappings."""

from __future__ import annotations

import re
from typing import Any

from . import const

_ENTITY_KEYS = frozenset(
    value for name, value in vars(const).items()
    if name.startswith("CONF_") and isinstance(value, str) and value.endswith(("_entity", "_entities"))
)
_ISSUE_SUFFIXES = ("unavailable", "not_found", "missing", "stale", "non_numeric", "not_configured")
_ISSUE_KEYS: dict[str, tuple[str, ...]] = {
    "ev_power_feedback_unavailable": ("ev_power_entity",),
    "ev_power_control_unavailable": ("ev_power_limit_entity",),
    "household_load_entity_forecast_stale": (const.CONF_HOUSEHOLD_LOAD,),
    "household_load_entity_recorder_unavailable": (const.CONF_HOUSEHOLD_LOAD,),
    "hvac_comfort_bounds_unavailable": (const.CONF_CLIMATE_TARGET_LOW, const.CONF_CLIMATE_TARGET_HIGH),
    **{
        f"{key}_missing_current_interval": (key,)
        for key in (
            const.CONF_AMBER_IMPORT_PRICE, const.CONF_AMBER_EXPORT_PRICE,
            const.CONF_PV_FORECAST, const.CONF_HOUSEHOLD_LOAD,
        )
    },
    "daikin_climate_unavailable": ("daikin_climate_entity",),
    "climate_automation_unavailable": ("climate_automation_entities",),
    "climate_zone_unavailable": ("climate_zone_entities",),
    "main_climate_target_unavailable": ("daikin_climate_entity",),
    "climate_zone_target_unavailable": ("climate_zone_entities",),
    "climate_manual_override_unavailable": ("climate_manual_override_entity",),
    "climate_scheduler_guard_unavailable": (
        "climate_change_from_scheduler_entity", "climate_scheduler_guard_timer_entity",
    ),
    "ev_start_control_unavailable": ("ev_charger_entity",),
    "ev_stop_control_unavailable": ("ev_charger_entity",),
}
_ZONE_FAULT_DETAILS = {
    "climate_zone_unavailable": "unavailable_zones",
    "climate_zone_target_unavailable": "zone_targets_unavailable",
}

type AvailabilityIdentity = tuple[tuple[str, ...], tuple[str, ...]]


def availability_details(
    issues: list[str], entry_data: dict[str, Any], *, hvac_details: dict[str, Any] | None = None,
) -> dict[AvailabilityIdentity, str]:
    """Never put arbitrary issue text, configuration values or payloads in logs."""
    details: dict[AvailabilityIdentity, set[str]] = {}
    for issue in sorted(set(issues)):
        if issue.startswith("advisory_") or not any(part in issue for part in _ISSUE_SUFFIXES):
            continue
        keys = _ISSUE_KEYS.get(issue)
        if keys is None:
            keys = tuple(key for key in sorted(_ENTITY_KEYS) if issue in {
                f"{key}_{suffix}" for suffix in _ISSUE_SUFFIXES
            })
        if not keys:
            details.setdefault(((), ()), set()).add("issue=required_evidence_missing entities=unidentified")
            continue
        entities: set[str] = set()
        for key in keys:
            value = entry_data.get(key, [])
            values = value.split(",") if isinstance(value, str) else value if isinstance(value, list) else []
            for entity in values:
                if isinstance(entity, str) and re.fullmatch(r"[a-z_]+\.[a-z0-9_]{1,100}", entity.strip()):
                    entities.add(entity.strip())
        # Discovery can distinguish a new zone outage from a reason change
        # affecting a zone that is already faulted.
        zone_detail_key = _ZONE_FAULT_DETAILS.get(issue)
        if hvac_details is not None and zone_detail_key is not None:
            affected_zones = entities.intersection(hvac_details.get(zone_detail_key, ()))
            if affected_zones:
                for entity in affected_zones:
                    details.setdefault((keys, (entity,)), set()).add(f"issue={issue} entities={entity}")
                continue
        identity = (tuple(sorted(keys)), tuple(sorted(entities)))
        details.setdefault(identity, set()).add(
            f"issue={issue} entities={','.join(sorted(entities)[:4]) or 'not_configured'}"
        )
    return {identity: "; ".join(sorted(reasons)[:20]) for identity, reasons in sorted(details.items())[:20]}
