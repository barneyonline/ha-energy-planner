"""Helpers for reading Energy Planner config entry data."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .const import (
    CONF_AI_ADVISOR_SERVICE,
    CONF_AI_PLANNING_MIN_INTERVAL,
    CONF_BYPASS_SAFETY_GATES,
    CONF_EV_CHARGER,
    CONF_EV_CHARGER_START,
    CONF_EV_CHARGER_STOP,
    CONF_EV_SMART_CHARGING,
    CONF_EV_SMART_CHARGING_READY_BY,
    CONF_EV_SMART_CHARGING_START,
    CONF_EV_SMART_CHARGING_STOP,
    CONF_EV_SMART_CHARGING_TARGET_SOC,
    CONF_EV_SOC,
    DEFAULT_OPTIONS,
)
from .type_defs import EnergyPlannerConfigEntry
from .vehicles import VEHICLE, VEHICLES

DEDICATED_EV_MAPPING_KEYS = frozenset({CONF_EV_SOC, CONF_EV_SMART_CHARGING_TARGET_SOC, CONF_EV_SMART_CHARGING_READY_BY})

_RETIRED_CONFIG_KEYS = frozenset(
    {
        CONF_AI_ADVISOR_SERVICE,
        "haeo_config_entry_id",
        "haeo_entry_id",
        "haeo_optimize_service",
        CONF_EV_CHARGER_START,
        CONF_EV_CHARGER_STOP,
        CONF_EV_SMART_CHARGING_START,
        CONF_EV_SMART_CHARGING_STOP,
    }
)


def remove_retired_config_keys(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return config data without retired integration or control mappings."""
    return {key: value for key, value in data.items() if key not in _RETIRED_CONFIG_KEYS}


def entry_options_for_storage(options: Mapping[str, Any]) -> dict[str, Any]:
    """Drop the retired AI minimum but preserve the pending safety migration marker."""
    merged = {**DEFAULT_OPTIONS, **options}
    merged.pop(CONF_AI_PLANNING_MIN_INTERVAL, None)
    return merged


def merged_entry_options(options: Mapping[str, Any]) -> dict[str, Any]:
    """Never expose the retired safety override to runtime code."""
    merged = entry_options_for_storage(options)
    merged.pop(CONF_BYPASS_SAFETY_GATES, None)
    return merged


def combined_entry_data(entry: EnergyPlannerConfigEntry) -> dict[str, Any]:
    """Return hub data merged with planner input subentry data."""
    data = remove_retired_config_keys(getattr(entry, "data", {}))
    if VEHICLES in data:
        data[VEHICLES] = [dict(profile) for profile in data[VEHICLES]]
    for subentry in getattr(entry, "subentries", {}).values():
        if getattr(subentry, "subentry_type", None) == VEHICLE:
            profiles = [p for p in data.get(VEHICLES, []) if p["id"] != subentry.subentry_id]
            data[VEHICLES] = [*profiles, {**subentry.data, "id": subentry.subentry_id, "name": subentry.title}]
            continue
        subentry_data = getattr(subentry, "data", None)
        if isinstance(subentry_data, Mapping):
            data.update(remove_retired_config_keys(subentry_data))
    if data.get("ev_vehicle_mode") or VEHICLES in data:
        data.setdefault(VEHICLES, [])
        for key in DEDICATED_EV_MAPPING_KEYS:
            data.pop(key, None)
    # Read legacy EV Smart Charging control keys as direct charger controls.
    # This keeps existing entries safe until the EV subentry is reconfigured.
    aliases = {
        CONF_EV_CHARGER: CONF_EV_SMART_CHARGING,
    }
    for current_key, legacy_key in aliases.items():
        if not data.get(current_key) and data.get(legacy_key):
            data[current_key] = data[legacy_key]
    return data
