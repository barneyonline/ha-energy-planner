"""Conditional thresholds through HA validation and persisted options saves."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest
from homeassistant import loader
from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.ha_energy_planner.config_flow import INPUT_STEP_EV
from custom_components.ha_energy_planner.const import (
    CONF_EV_LOW_PRICE_CHARGING_ENABLED,
    CONF_EV_LOW_PRICE_THRESHOLD,
    CONF_EV_MAX_IMPORT_PRICE,
    CONF_EV_PRICE_LIMIT_ENABLED,
    DOMAIN,
)


@asynccontextmanager
async def _disabled_planner(
    tmp_path: Path, options: dict[str, Any],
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
            domain=DOMAIN, title="Disabled planner", data={}, options=options,
            source="user", unique_id=None, version=5, minor_version=2,
            discovery_keys=MappingProxyType({}), subentries_data=[], disabled_by=ConfigEntryDisabler.USER,
        )
        hass.config_entries._entries[entry.entry_id] = entry
        yield hass, entry
    finally:
        await hass.async_stop(force=True)


@pytest.mark.parametrize("toggle,threshold", [
    (CONF_EV_PRICE_LIMIT_ENABLED, CONF_EV_MAX_IMPORT_PRICE),
    (CONF_EV_LOW_PRICE_CHARGING_ENABLED, CONF_EV_LOW_PRICE_THRESHOLD),
])
def test_optional_prices_survive_validated_saves(tmp_path: Path, toggle: str, threshold: str) -> None:
    """A blank disables the rule and zero enables it through real HA options."""

    async def run() -> None:
        async with _disabled_planner(tmp_path, {threshold: -0.05, toggle: True}) as (hass, entry):
            for value in (-0.05, None, 0, 0.42):
                menu = await hass.config_entries.options.async_init(entry.entry_id)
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
        async with _disabled_planner(tmp_path, original) as (hass, entry):
            for cap in (None, 0.0):
                menu = await hass.config_entries.options.async_init(entry.entry_id)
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
