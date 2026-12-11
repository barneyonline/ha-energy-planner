"""Config subentry consolidation helpers."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .entry_data import remove_retired_config_keys
from .type_defs import EnergyPlannerConfigEntry
from .vehicles import VEHICLE, VEHICLES

SUBENTRY_SYSTEM = "system"
SUBENTRY_ENERGY = "energy"
SUBENTRY_CLIMATE = "climate"
SUBENTRY_PRESENCE = "presence"
SUBENTRY_ENPHASE = "enphase"
SUBENTRY_AI = "ai"
SUBENTRY_EV = "ev"

_LEGACY_TO_TARGET = {
    "energy": SUBENTRY_ENERGY,
    "optimizer": SUBENTRY_ENERGY,
    "prices": SUBENTRY_ENERGY,
    "forecasts": SUBENTRY_ENERGY,
    "weather": SUBENTRY_ENERGY,
    "climate": SUBENTRY_CLIMATE,
    "presence": SUBENTRY_PRESENCE,
    "enphase": SUBENTRY_ENPHASE,
    "advisor": SUBENTRY_AI,
    "ai": SUBENTRY_AI,
    "ev": SUBENTRY_EV,
}

_AI_KEYS = {"ai_advisor_service", "ai_task_entity"}
_CLIMATE_KEYS_FROM_ENERGY = {"weather_entity"}
_PRESENCE_KEYS = {"person_entities"}
_ENPHASE_REMOVED_KEYS = {"enphase_arbitrage_profile"}
# Preserve the historical profile labels saved by earlier migrations.
_ENPHASE_DEFAULTS = {
    "enphase_ai_profile": "AI Optimisation",
    "enphase_self_consumption_profile": "Self-Consumption",
    "enphase_full_backup_profile": "Full Backup",
}
_LEGACY_LOAD_FORECAST = "baseline_load_forecast_entity"
_LEGACY_LOAD_OBSERVED = "baseline_load_observed_entity"
_HOUSEHOLD_LOAD = "household_load_entity"


def _migrate_load_keys(data: dict[str, Any]) -> dict[str, Any]:
    """Retain only an explicitly measured legacy load as built-in model input."""
    migrated = remove_retired_config_keys(data)
    if not migrated.get(_HOUSEHOLD_LOAD) and migrated.get(_LEGACY_LOAD_OBSERVED):
        migrated[_HOUSEHOLD_LOAD] = migrated[_LEGACY_LOAD_OBSERVED]
    migrated.pop(_LEGACY_LOAD_FORECAST, None)
    migrated.pop(_LEGACY_LOAD_OBSERVED, None)
    return migrated


def grouped_subentry_data(entry: EnergyPlannerConfigEntry) -> dict[str, dict[str, Any]]:
    """Return current and legacy subentry data grouped by the consolidated type."""
    grouped: dict[str, dict[str, Any]] = {}
    for subentry in getattr(entry, "subentries", {}).values():
        target = _LEGACY_TO_TARGET.get(subentry.subentry_type)
        if target is None:
            continue
        data = _migrate_load_keys(dict(subentry.data))
        if subentry.subentry_type == SUBENTRY_ENERGY:
            climate_data = {key: value for key, value in data.items() if key in _CLIMATE_KEYS_FROM_ENERGY}
            energy_data = {key: value for key, value in data.items() if key not in _CLIMATE_KEYS_FROM_ENERGY}
            if energy_data:
                grouped.setdefault(SUBENTRY_ENERGY, {}).update(energy_data)
            if climate_data:
                grouped.setdefault(SUBENTRY_CLIMATE, {}).update(climate_data)
            continue
        if subentry.subentry_type == SUBENTRY_CLIMATE:
            presence_data = {key: value for key, value in data.items() if key in _PRESENCE_KEYS}
            climate_data = {key: value for key, value in data.items() if key not in _PRESENCE_KEYS}
            if climate_data:
                grouped.setdefault(SUBENTRY_CLIMATE, {}).update(climate_data)
            if presence_data:
                grouped.setdefault(SUBENTRY_PRESENCE, {}).update(presence_data)
            continue
        if subentry.subentry_type == SUBENTRY_ENPHASE:
            ai_data = {key: value for key, value in data.items() if key in _AI_KEYS}
            enphase_data = {
                key: value for key, value in data.items() if key not in _AI_KEYS and key not in _ENPHASE_REMOVED_KEYS
            }
            if enphase_data or any(key in data for key in _ENPHASE_REMOVED_KEYS):
                for key, value in _ENPHASE_DEFAULTS.items():
                    enphase_data.setdefault(key, value)
            if enphase_data:
                grouped.setdefault(SUBENTRY_ENPHASE, {}).update(enphase_data)
            if ai_data:
                grouped.setdefault(SUBENTRY_AI, {}).update(ai_data)
            continue
        grouped.setdefault(target, {}).update(data)
    return {target: data for target, data in grouped.items() if data}


def consolidated_entry_data(entry: EnergyPlannerConfigEntry) -> dict[str, Any]:
    """Project legacy input sections into their current persisted representation."""
    data = _migrate_load_keys(dict(getattr(entry, "data", {})))
    for section_data in grouped_subentry_data(entry).values():
        data.update(section_data)
    for subentry in getattr(entry, "subentries", {}).values():
        if subentry.subentry_type == VEHICLE:
            profiles = [p for p in data.get(VEHICLES, []) if p["id"] != subentry.subentry_id]
            data[VEHICLES] = [*profiles, {**subentry.data, "id": subentry.subentry_id, "name": subentry.title}]
            data["ev_vehicle_mode"] = True
        elif subentry.subentry_type not in _LEGACY_TO_TARGET:
            data.update(_migrate_load_keys(dict(subentry.data)))

    return data


def async_migrate_subentries_to_entry_data(
    hass: HomeAssistant, entry: EnergyPlannerConfigEntry, *, data: dict[str, Any] | None = None,
) -> bool:
    """Persist the consolidated data and remove superseded subentries."""
    subentries = list(getattr(entry, "subentries", {}).values())
    if data is None:
        data = consolidated_entry_data(entry)
    if not subentries and data == dict(entry.data):
        return False
    hass.config_entries.async_update_entry(entry, data=data)
    for subentry in subentries:
        hass.config_entries.async_remove_subentry(entry, subentry.subentry_id)
    return True
