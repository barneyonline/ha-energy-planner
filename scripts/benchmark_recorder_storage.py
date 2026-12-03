#!/usr/bin/env python3
"""Compare planner entity attribute storage in disposable Home Assistant databases."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from homeassistant import config_entries, loader
from homeassistant.components.calendar import entity as calendar_entity
from homeassistant.components.recorder import get_instance
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.recorder import async_initialize_recorder
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest import MonkeyPatch
from recorder_test_helpers import prepare_recorder_entities
from test_discovery import FakeState
from test_entity_publication import NOW
from test_next_actions_publication import _full_presentation

from custom_components.ha_energy_planner import binary_sensor, button, calendar, select, sensor, switch
from custom_components.ha_energy_planner.const import CONF_HOUSEHOLD_LOAD
from custom_components.ha_energy_planner.vehicles import AUTO, VEHICLES

REFRESHES = 240
FOLLOW_UP_SENSORS = {"recovery", "current_load_forecast", "ev_charging_status"}
USAGE_QUERY = """
    WITH by_attribute AS (
        SELECT sm.entity_id, s.attributes_id, COUNT(*) AS state_rows,
               SUM(s.last_changed_ts IS NULL) AS state_changes,
               LENGTH(CAST(sa.shared_attrs AS BLOB)) AS attribute_bytes
        FROM states s JOIN states_meta sm USING (metadata_id)
        LEFT JOIN state_attributes sa USING (attributes_id)
        GROUP BY sm.entity_id, s.attributes_id
    )
    SELECT entity_id, SUM(state_rows), SUM(state_changes), COUNT(attributes_id),
           COALESCE(SUM(attribute_bytes), 0)
    FROM by_attribute GROUP BY entity_id ORDER BY entity_id
"""
STATE_QUERY = """
    SELECT sm.entity_id, s.state FROM states s JOIN states_meta sm USING (metadata_id)
    ORDER BY sm.entity_id, s.state_id
"""


async def _add_entities(hass: HomeAssistant, entry: SimpleNamespace) -> list[Entity]:
    entities: list[Entity] = []
    for module in (sensor, binary_sensor, switch, button, calendar, select):
        added: list[Entity] = []
        await module.async_setup_entry(hass, entry, added.extend)
        domain = module.__name__.rsplit(".", 1)[-1]
        await prepare_recorder_entities(hass, added, domain=domain)
        entities.extend(added)
    return entities


def _replay(owner: SimpleNamespace, entities: list[Entity], vehicle: dict[str, str]) -> None:
    snapshot = owner.store.data["forecast_snapshots"][0]
    model = snapshot["built_in_load_forecast"]
    model.update(first_expected_kw=0.1, first_upper_kw=0.11)
    owner.store.data["built_in_load_forecast"] = {
        "status": "ready", "validation": {"upper_coverage": 0.94}, "trained_at": NOW,
    }
    source = owner.entry_data[CONF_HOUSEHOLD_LOAD]
    outage_started = NOW + timedelta(minutes=90)
    with MonkeyPatch.context() as clock:
        now = NOW
        clock.setattr(dt_util, "utcnow", lambda: now)
        clock.setattr(dt_util, "now", lambda time_zone=None: now.astimezone(time_zone or NOW.tzinfo))
        for index in range(REFRESHES):
            now = NOW + timedelta(minutes=index)
            owner.data.plan_id = f"refresh-{index}"
            owner.data.created_at = now
            snapshot.update(plan_id=owner.data.plan_id, created_at=now)
            if 90 <= index < 120:
                outage_seconds = (index - 90) * 60
                owner.store.data["load_source_outage"] = {
                    "entity_id": source, "started_at": outage_started, "recovery_stage": "bounded_degraded",
                }
                owner.hass.states.values[source] = FakeState("unavailable")
                fallback = {
                    "fallback_applied": True, "live_source_status": "unavailable",
                    "fallback_remaining_seconds": 3_600 - outage_seconds, "recovery_stage": "bounded_degraded",
                    "fallback_reason": "consumption_source_unavailable", "live_source_outage_seconds": outage_seconds,
                }
                correction = 1.0
            else:
                owner.store.data.pop("load_source_outage", None)
                sample = 0.10001 + index % 2 / 100_000
                owner.hass.states.values[source] = FakeState(f"{sample:.5f}", {
                    "unit_of_measurement": "kW", "sampled_at_utc": now - timedelta(seconds=index % 40),
                })
                fallback = {"live_source_status": "ready", "fallback_applied": False}
                correction = round(sample / 0.1, 4)
            for key in (
                "fallback_remaining_seconds", "live_source_outage_seconds", "fallback_reason", "recovery_stage",
            ):
                model.pop(key, None)
            model.update(fallback, model_age_hours=round(index / 60, 3), recent_correction_factor=correction)
            owner._last_decision_context = SimpleNamespace(
                ev_evidence={"load_fallback": fallback}, ev_charging=index >= 160,
                current_ev_soc_percent=45, ev_target_soc_percent=80,
            )
            if index == 165:
                owner.store.data["ownership"] = {"hvac_control": {"phase": "preconditioning"}}
            if index == 200:
                owner.store.data.pop("ownership", None)
                owner.vehicle_session.selection = vehicle["id"]
            owner.last_refresh_metadata = {"completed_at": now, "succeeded": True, "duration_ms": 25 + index / 100}
            for entity in entities:
                entity.async_write_ha_state()


async def _measure(directory: str, baseline: bool) -> tuple[dict[str, list[int]], dict[str, list[str | None]]]:
    hass = HomeAssistant(directory)
    try:
        loader.async_setup(hass)
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        await hass.config_entries.async_initialize()
        async_initialize_recorder(hass)
        assert await async_setup_component(hass, "recorder", {
            "recorder": {"auto_purge": False, "auto_repack": False, "commit_interval": 1},
        })
        recorder = get_instance(hass)
        await hass.async_start()
        with MonkeyPatch.context() as fixture:
            # The replay drives event boundaries explicitly on its synthetic clock.
            fixture.setattr(calendar_entity, "async_track_point_in_time", lambda *_args: lambda: None)
            owner = _full_presentation(fixture)
            owner.data.actions[0].desired_state["optimization"].pop("physical_power_by_time")
            vehicle = {"id": "test", "name": "Test car"}
            configuration = {VEHICLES: [vehicle]}
            owner.entry.data = configuration
            owner.entry.options = {}
            owner.entry_data[CONF_HOUSEHOLD_LOAD] = "sensor.home_load"
            owner.vehicle_session = SimpleNamespace(profile=vehicle, allowed=True, reason="ready", selection=AUTO)
            owner.last_update_success = True
            owner.dry_run = True
            owner.hass.state = hass.state
            entry = SimpleNamespace(data=configuration, options={}, runtime_data=owner)
            if baseline:
                fixture.setattr(sensor, "SENSORS", tuple(
                    replace(description, sensor_type=None) if description.key in FOLLOW_UP_SENSORS else description
                    for description in sensor.SENSORS
                ))
            entities = await _add_entities(hass, entry)
            _replay(owner, entities, vehicle)
            await recorder.async_block_till_done()
    finally:
        await hass.async_stop(force=True)
    with closing(sqlite3.connect(Path(directory) / "home-assistant_v2.db")) as db:
        result = {entity_id: values for entity_id, *values in db.execute(USAGE_QUERY)}
        state_rows: dict[str, list[str | None]] = {}
        for entity_id, state in db.execute(STATE_QUERY):
            state_rows.setdefault(entity_id, []).append(state)
    assert result.keys() == {entity.entity_id for entity in entities}
    return result, state_rows


def main() -> None:
    """Report per-entity state rows, state changes, distinct blobs and JSON bytes."""
    results = {}
    state_rows = {}
    for label, baseline in (("first_five_filters", True), ("all_filters", False)):
        with TemporaryDirectory() as directory:
            measurement = asyncio.run(asyncio.wait_for(_measure(directory, baseline), timeout=60))
            results[label], state_rows[label] = measurement
    for entity_id, expected in state_rows["first_five_filters"].items():
        assert state_rows["all_filters"].get(entity_id) == expected, f"Recorded state rows differ for {entity_id}"
    print(json.dumps({
        "columns": ["state_rows", "state_changes", "distinct_attribute_blobs", "attribute_json_bytes"],
        "refreshes": REFRESHES, "results": results,
    }, indent=2))


if __name__ == "__main__":
    main()
