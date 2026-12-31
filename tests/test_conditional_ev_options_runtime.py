"""Conditional thresholds through HA validation and persisted options saves."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import MappingProxyType
from typing import Any

import probatio as vol
import pytest
from homeassistant import loader
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.ha_energy_planner.config_flow import INPUT_STEP_EV, ConfigFlow
from custom_components.ha_energy_planner.const import (
    CONF_EV_EARLIEST_START,
    CONF_EV_LOW_PRICE_CHARGING_ENABLED,
    CONF_EV_LOW_PRICE_THRESHOLD,
    CONF_EV_MAX_IMPORT_PRICE,
    CONF_EV_PRICE_LIMIT_ENABLED,
    DOMAIN,
)


@asynccontextmanager
async def _planner_entry(
    tmp_path: Path,
    options: dict[str, Any],
    *,
    data: dict[str, Any] | None = None,
) -> AsyncIterator[tuple[HomeAssistant, ConfigEntry]]:
    """Load a real entry without starting device control."""
    root = Path(__file__).resolve().parents[1]
    shutil.copytree(root / "custom_components/ha_energy_planner", tmp_path / "custom_components/ha_energy_planner")
    hass = HomeAssistant(str(tmp_path))
    try:
        loader.async_setup(hass)
        hass.config_entries = ConfigEntries(hass, {})
        await hass.config_entries.async_initialize()
        dr.async_setup(hass)
        await dr.async_load(hass, load_empty=True)
        await asyncio.wait_for(er.async_load(hass, load_empty=True), timeout=10)
        entry = ConfigEntry(
            domain=DOMAIN,
            title="Planner",
            data=data or {},
            options=options,
            source="user",
            unique_id=None,
            version=ConfigFlow.VERSION,
            minor_version=ConfigFlow.MINOR_VERSION,
            discovery_keys=MappingProxyType({}),
            subentries_data=[],
            disabled_by=None,
        )
        hass.config_entries._entries[entry.entry_id] = entry
        yield hass, entry
    finally:
        await hass.async_stop(force=True)


@pytest.mark.parametrize(
    "toggle,threshold",
    [
        (CONF_EV_PRICE_LIMIT_ENABLED, CONF_EV_MAX_IMPORT_PRICE),
        (CONF_EV_LOW_PRICE_CHARGING_ENABLED, CONF_EV_LOW_PRICE_THRESHOLD),
    ],
)
def test_optional_prices_survive_validated_saves(tmp_path: Path, toggle: str, threshold: str) -> None:
    """A blank disables the rule and zero enables it through real HA options."""

    async def run() -> None:
        async with _planner_entry(tmp_path, {threshold: -0.05, toggle: True}) as (hass, entry):
            for value in (-0.05, None, 0, 0.42):
                menu = await hass.config_entries.options.async_init(entry.entry_id)
                assert menu["type"] == "menu"
                flow_id = menu["flow_id"]
                form = await hass.config_entries.options.async_configure(flow_id, {"next_step_id": "settings"})
                ev = next(
                    group for marker, group in form["data_schema"].schema.items() if marker.schema == INPUT_STEP_EV
                )
                field = next(marker for marker in ev.schema.schema if marker.schema == threshold)
                expected = {"suggested_value": entry.options[threshold]} if entry.options[toggle] else None
                assert field.description == expected
                payload = {marker.schema: {} for marker in form["data_schema"].schema}
                payload[INPUT_STEP_EV] = {} if value is None else {threshold: value}
                result = await hass.config_entries.options.async_configure(flow_id, payload)
                assert result["type"] == "create_entry"
                assert entry.options[toggle] is (value is not None)
                assert entry.options[threshold] == (-0.05 if value is None else value)

    asyncio.run(run())


def test_departure_priority_prices_are_saved_only_when_visible(tmp_path: Path) -> None:
    policy, price, budget = "ev_price_policy", "ev_emergency_price", "ev_emergency_budget"
    original = {policy: "departure_priority", price: 0.4, budget: 4.0}

    async def run() -> None:
        async with _planner_entry(tmp_path, original) as (hass, entry):
            for cap in (None, 0.0):
                menu = await hass.config_entries.options.async_init(entry.entry_id)
                assert menu["type"] == "menu"
                flow_id = menu["flow_id"]
                form = await hass.config_entries.options.async_configure(flow_id, {"next_step_id": "settings"})
                payload = {marker.schema: {} for marker in form["data_schema"].schema}
                payload[INPUT_STEP_EV] = {policy: "departure_priority", price: 0.7, budget: 7.0}
                if cap is not None:
                    payload[INPUT_STEP_EV][CONF_EV_MAX_IMPORT_PRICE] = cap
                result = await hass.config_entries.options.async_configure(flow_id, payload)
                assert result["type"] == "create_entry"
                assert entry.options[price] == (0.4 if cap is None else 0.7)
                assert entry.options[budget] == (4.0 if cap is None else 7.0)

    asyncio.run(run())


@pytest.mark.parametrize("newer_settings", [None, "before", "same_amp", "options", "data"])
def test_amp_confirmation_retry_preserves_a_complete_settings_submission(
    tmp_path: Path,
    newer_settings: str | None,
) -> None:
    """Use the real OptionsFlowManager to verify confirmation routing and persistence."""

    async def run() -> None:
        limit = "number.current_limit"
        old_limit = "number.power_limit"
        charging = "binary_sensor.charging"
        measured = "sensor.ev_power"
        bindings = {"ev_power_limit_entity": old_limit, "ev_charging_entity": charging, "ev_power_entity": measured}
        old_options = {"ev_limit_min": 0, "ev_limit_max": 4, "ev_voltage": 0, "ev_phases": 2}
        async with _planner_entry(tmp_path, old_options, data=bindings) as (hass, entry):
            hass.states.async_set(limit, "10", {"min": 6, "max": 16, "step": 1, "unit_of_measurement": "A"})
            hass.states.async_set(old_limit, "4", {"min": 0, "max": 6, "step": 0.5, "unit_of_measurement": "kW"})
            hass.states.async_set(charging, "off")
            hass.states.async_set(measured, "0", {"unit_of_measurement": "W"})
            menu = await hass.config_entries.options.async_init(entry.entry_id)
            assert menu["type"] == "menu"
            flow_id = menu["flow_id"]
            configure = hass.config_entries.options.async_configure
            form = await configure(flow_id, {"next_step_id": "settings"})
            payload = {marker.schema: {} for marker in form["data_schema"].schema}
            payload[INPUT_STEP_EV] = {**bindings, "ev_power_limit_entity": limit, CONF_EV_EARLIEST_START: "02:30"}
            invalid_bounds = await configure(flow_id, payload)
            assert invalid_bounds["step_id"] == "settings"
            assert invalid_bounds["errors"] == {"base": "invalid_ev_policy"}
            ev = next(
                group
                for marker, group in invalid_bounds["data_schema"].schema.items()
                if marker.schema == INPUT_STEP_EV
            )
            proposed = next(marker for marker in ev.schema.schema if marker.schema == "ev_power_limit_entity")
            assert proposed.description["suggested_value"] == limit
            payload[INPUT_STEP_EV]["ev_limit_max"] = 16
            if newer_settings == "before":
                hass.config_entries.async_update_entry(
                    entry,
                    options={**entry.options, CONF_EV_EARLIEST_START: "04:00"},
                )
            if newer_settings == "same_amp":
                hass.config_entries.async_update_entry(
                    entry,
                    data={**entry.data, "ev_power_limit_entity": limit},
                    options={**entry.options, CONF_EV_EARLIEST_START: "04:00", "ev_voltage": 240, "ev_phases": 1},
                )
            form = await configure(flow_id, payload)
            if newer_settings in {"before", "same_amp"}:
                assert form["reason"] == "planner_settings_changed"
                assert entry.data["ev_power_limit_entity"] == (limit if newer_settings == "same_amp" else old_limit)
                assert entry.options[CONF_EV_EARLIEST_START] == "04:00"
                return
            assert form["step_id"] == "ev_amperage"
            assert entry.data["ev_power_limit_entity"] == old_limit
            with pytest.raises(vol.Invalid):
                await configure(flow_id, {"ev_voltage": 250, "ev_phases": "2"})
            if newer_settings == "options":
                hass.config_entries.async_update_entry(
                    entry,
                    options={**entry.options, CONF_EV_EARLIEST_START: "04:00"},
                )
            if newer_settings == "data":
                hass.config_entries.async_update_entry(
                    entry,
                    data={**entry.data, "person_entities": ["person.resident"]},
                )
            saved = await configure(flow_id, {"ev_voltage": 250, "ev_phases": "3"})
            if newer_settings:
                assert saved["reason"] == "planner_settings_changed"
                assert entry.data["ev_power_limit_entity"] == old_limit
                if newer_settings == "options":
                    assert entry.options[CONF_EV_EARLIEST_START] == "04:00"
                else:
                    assert entry.data["person_entities"] == ["person.resident"]
                return
            assert saved["type"] == "create_entry"
            assert entry.data["ev_power_limit_entity"] == limit
            assert entry.options[CONF_EV_EARLIEST_START] == "02:30"
            assert entry.options["ev_phases"] == 3

    asyncio.run(run())
