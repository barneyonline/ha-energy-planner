"""Tests for config-flow validation helpers."""

from __future__ import annotations

import ast
import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import probatio as vol
import pytest
from homeassistant.data_entry_flow import _strip_hidden_fields, add_visible_conditions_to_serialized_schema

import custom_components.ha_energy_planner.config_flow as config_flow_module
from custom_components.ha_energy_planner.config_flow import (
    INPUT_STEP_AI,
    INPUT_STEP_CLIMATE,
    INPUT_STEP_ENERGY,
    INPUT_STEP_ENPHASE,
    INPUT_STEP_EV,
    INPUT_STEP_PRESENCE,
    PLANNER_SUBENTRY_SCHEMAS,
    POLICY_STEP_PRIORITIES,
    STEP_USER_DATA_SCHEMA,
    SUBENTRY_EV,
    ConfigFlow,
    OptionsFlow,
    _entity_values,
    _form_suggested_values,
    _normalize_ai_config,
    _normalize_options_input,
    _ready_by_valid,
    _validate_config,
    _validate_options,
    _validate_subentry_config,
)
from custom_components.ha_energy_planner.const import (
    CONF_AI_ADVISOR_SERVICE,
    CONF_AI_ENABLED,
    CONF_AI_PLANNING_MIN_INTERVAL,
    CONF_AI_PLANNING_PROVIDER,
    CONF_AI_PLANNING_REFRESH_INTERVAL,
    CONF_AI_TASK_ENTITY,
    CONF_AMBER_EXPORT_PRICE,
    CONF_AMBER_IMPORT_PRICE,
    CONF_BATTERY_SOC,
    CONF_CARBON_INTENSITY_FORECAST,
    CONF_CLIMATE_AUTOMATIONS,
    CONF_CLIMATE_CHANGE_FROM_SCHEDULER,
    CONF_CLIMATE_CONTROL_ENABLED,
    CONF_CLIMATE_MANUAL_OVERRIDE,
    CONF_CLIMATE_SCHEDULER_GUARD_TIMER,
    CONF_CLIMATE_TARGET_HIGH,
    CONF_CLIMATE_TARGET_LOW,
    CONF_CLIMATE_ZONES,
    CONF_DAIKIN_CLIMATE,
    CONF_DAIKIN_POWER,
    CONF_DECISION_SOURCE,
    CONF_DEFAULT_READY_BY,
    CONF_DRY_RUN,
    CONF_ENPHASE_AI_PROFILE,
    CONF_ENPHASE_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_ENTITY,
    CONF_ENPHASE_FULL_BACKUP_PROFILE,
    CONF_ENPHASE_PROFILE,
    CONF_ENPHASE_PROFILE_CONTROL_SERVICE,
    CONF_ENPHASE_SELF_CONSUMPTION_PROFILE,
    CONF_EV_CHARGE_RATE_KW,
    CONF_EV_CHARGER,
    CONF_EV_CHARGER_START,
    CONF_EV_CHARGER_STOP,
    CONF_EV_CHARGING,
    CONF_EV_CONTROL_ENABLED,
    CONF_EV_EARLIEST_START,
    CONF_EV_KEEP_CHARGER_ON,
    CONF_EV_LOW_PRICE_CHARGING_ENABLED,
    CONF_EV_LOW_PRICE_THRESHOLD,
    CONF_EV_MAX_IMPORT_PRICE,
    CONF_EV_MAX_SOC_PERCENT,
    CONF_EV_MIN_SOC_PERCENT,
    CONF_EV_PRICE_LIMIT_ENABLED,
    CONF_EV_SMART_CHARGING,
    CONF_EV_SMART_CHARGING_READY_BY,
    CONF_EV_SMART_CHARGING_START,
    CONF_EV_SMART_CHARGING_STOP,
    CONF_EV_SMART_CHARGING_TARGET_SOC,
    CONF_EV_SOC,
    CONF_EV_SOC_PER_KWH,
    CONF_HOUSEHOLD_LOAD,
    CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES,
    CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY,
    CONF_HVAC_PRECONDITION_LEAD_MINUTES,
    CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES,
    CONF_INSTANCE_NAME,
    CONF_PERSON_ENTITIES,
    CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED,
    CONF_PLANNER_ENABLED,
    CONF_PLANNING_HORIZON_HOURS,
    CONF_PLANNING_INTERVAL_MINUTES,
    CONF_PRIORITY_WEIGHTS,
    CONF_PV_FORECAST,
    CONF_PV_FORECAST_SECONDARY,
    CONF_PV_OBSERVED,
    CONF_WEATHER,
    DEFAULT_OPTIONS,
)
from custom_components.ha_energy_planner.entry_data import combined_entry_data
from custom_components.ha_energy_planner.subentry_migration import (
    async_migrate_subentries_to_entry_data,
    grouped_subentry_data,
)

CONF_BASELINE_LOAD_FORECAST = CONF_HOUSEHOLD_LOAD


def test_newer_selector_filter_type_is_not_a_runtime_dependency() -> None:
    """Keep the config flow importable on the minimum supported HA release."""
    module_path = Path(config_flow_module.__file__)
    module = ast.parse(module_path.read_text(encoding="utf-8"))
    runtime_selector_imports = {
        alias.name
        for node in module.body
        if isinstance(node, ast.ImportFrom) and node.module == "homeassistant.helpers.selector"
        for alias in node.names
    }

    assert "EntityWithDeviceFilterSelectorConfig" not in runtime_selector_imports


@dataclass(slots=True)
class FakeState:
    """Minimal state."""

    state: str = "on"
    attributes: dict[str, Any] | None = None


class FakeStates:
    """Minimal state registry."""

    def __init__(self, entity_ids: set[str], attributes: dict[str, dict[str, Any]] | None = None) -> None:
        self.entity_ids = entity_ids
        self.attributes = attributes or {}

    def get(self, entity_id: str) -> FakeState | None:
        return FakeState(attributes=self.attributes.get(entity_id, {})) if entity_id in self.entity_ids else None


class FakeServices:
    """Minimal service registry."""

    def __init__(self, services: set[tuple[str, str]]) -> None:
        self.services = services

    def has_service(self, domain: str, service: str) -> bool:
        return (domain, service) in self.services


class FakeHass:
    """Minimal HA object."""

    def __init__(
        self,
        entity_ids: set[str],
        services: set[tuple[str, str]],
        attributes: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.states = FakeStates(entity_ids, attributes)
        self.services = FakeServices(services)


class FakeConfigEntries:
    """Minimal config entry manager for migration tests."""

    def __init__(self) -> None:
        self.added: list[Any] = []
        self.removed: list[str] = []
        self.updated: list[tuple[Any, dict[str, Any]]] = []
        self.entry_updates: list[tuple[Any, dict[str, Any]]] = []

    def async_add_subentry(self, entry: Any, subentry: Any) -> bool:
        self.added.append(subentry)
        return True

    def async_remove_subentry(self, entry: Any, subentry_id: str) -> bool:
        self.removed.append(subentry_id)
        return True

    def async_update_subentry(self, entry: Any, subentry: Any, **changes: Any) -> bool:
        self.updated.append((subentry, changes))
        return True

    def async_update_entry(self, entry: Any, **changes: Any) -> None:
        self.entry_updates.append((entry, changes))


def _valid_input(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import_price",
        CONF_AMBER_EXPORT_PRICE: "sensor.export_price",
        CONF_PV_FORECAST: "sensor.pv_forecast",
        CONF_BASELINE_LOAD_FORECAST: "sensor.baseline_load",
        CONF_BATTERY_SOC: "sensor.battery_soc",
        CONF_DAIKIN_CLIMATE: "climate.daikin",
        CONF_CLIMATE_TARGET_LOW: "input_number.climate_low",
        CONF_CLIMATE_TARGET_HIGH: "input_number.climate_high",
        CONF_PERSON_ENTITIES: "person.james,person.cath",
    }
    data.update(overrides or {})
    return data


def _valid_hass() -> FakeHass:
    return FakeHass(
        {
            "sensor.import_price",
            "sensor.export_price",
            "sensor.pv_forecast",
            "sensor.baseline_load",
            "sensor.battery_soc",
            "climate.daikin",
            "climate.living_zone",
            "input_number.climate_low",
            "input_number.climate_high",
            "person.james",
            "person.cath",
            "automation.heat",
            "automation.cool",
            "switch.living_zone",
            "input_boolean.study_zone",
            "input_boolean.hvac_override",
            "input_boolean.scheduler_change",
            "timer.scheduler_guard",
            "select.enphase_profile",
            "switch.shared_charger",
            "sensor.ev_soc",
            "binary_sensor.ev_charging",
            "sensor.ev_target",
            "ai_task.extended_openai_ai_task",
        },
        {
            ("select", "select_option"),
            ("conversation", "process"),
            ("ai_task", "generate_data"),
        },
        {
            "select.enphase_profile": {
                "options": ["Self-Consumption", "AI Optimisation", "Full Backup"],
            },
        },
    )


def _settings_policy_fields() -> dict[Any, Any]:
    """Inspect policy fields from the actual central-settings form."""
    flow = OptionsFlow(SimpleNamespace(data={}, options={}))
    policy_fields = {
        field for fields in config_flow_module._SETTINGS_SECTION_OPTION_FIELDS.values() for field in fields
    }
    return {
        marker: validator
        for section in flow._settings_schema().schema.values()
        for marker, validator in section.schema.schema.items()
        if str(getattr(marker, "schema", marker)) in policy_fields
    }


def _settings_submission(
    flow: OptionsFlow,
    *,
    input_sections: dict[str, dict[str, Any]] | None = None,
    policy_overrides: dict[str, dict[str, Any]] | None = None,
    advanced: bool = False,
) -> dict[str, dict[str, Any]]:
    """Return a complete central-settings submission using schema defaults."""
    submission: dict[str, dict[str, Any]] = {}
    for marker, validator in flow._settings_schema(advanced=advanced).schema.items():
        current = {field.schema: field.description["suggested_value"] for field in validator.schema.schema
                   if isinstance(field.description, dict) and "suggested_value" in field.description}
        supplied = {field.schema: flow._data[field.schema] for field in validator.schema.schema
                    if field.schema in flow._data}
        submission[marker.schema] = validator({**current, **supplied})
    for step_id, values in (input_sections or {}).items():
        target = INPUT_STEP_CLIMATE if step_id == INPUT_STEP_PRESENCE else step_id
        for key in set(submission[target]) & flow._data.keys():
            submission[target].pop(key)
        values = dict(values)
        if CONF_PV_FORECAST in values:
            values[config_flow_module.PV_FORECAST_SOURCES] = [values.pop(CONF_PV_FORECAST)]
        submission[target].update(values)
    for step_id, values in (policy_overrides or {}).items():
        submission[step_id].update(values)
    return submission


def test_validate_config_accepts_available_entities_and_services() -> None:
    assert _validate_config(_valid_hass(), _valid_input()) == {}


def test_validate_config_requires_complete_scheduler_guard_pair() -> None:
    missing_timer = _validate_config(
        _valid_hass(),
        _valid_input({CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change"}),
    )
    missing_boolean = _validate_config(
        _valid_hass(),
        _valid_input({CONF_CLIMATE_SCHEDULER_GUARD_TIMER: "timer.scheduler_guard"}),
    )
    complete = _validate_config(
        _valid_hass(),
        _valid_input(
            {
                CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
                CONF_CLIMATE_SCHEDULER_GUARD_TIMER: "timer.scheduler_guard",
            }
        ),
    )

    assert missing_timer[CONF_CLIMATE_SCHEDULER_GUARD_TIMER] == ("climate_scheduler_guard_pair_required")
    assert missing_boolean[CONF_CLIMATE_CHANGE_FROM_SCHEDULER] == ("climate_scheduler_guard_pair_required")
    assert complete == {}


def test_validate_config_accepts_multi_entity_selector_lists() -> None:
    assert (
        _validate_config(
            _valid_hass(),
            _valid_input(
                {
                    CONF_PERSON_ENTITIES: ["person.james", "person.cath"],
                    CONF_CLIMATE_AUTOMATIONS: ["automation.heat", "automation.cool"],
                }
            ),
        )
        == {}
    )


def test_subentry_validation_rejects_household_actuators_owned_by_another_entry() -> None:
    hass = _valid_hass()
    current_entry = SimpleNamespace(entry_id="entry-current", data={}, subentries={})
    other_entry = SimpleNamespace(
        entry_id="entry-other",
        data={},
        subentries={
            "climate": SimpleNamespace(
                data={
                    CONF_DAIKIN_CLIMATE: "climate.daikin",
                    CONF_CLIMATE_AUTOMATIONS: ["automation.heat"],
                    CONF_CLIMATE_ZONES: ["switch.living_zone"],
                    CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.hvac_override",
                }
            ),
            "enphase": SimpleNamespace(data={CONF_ENPHASE_PROFILE: "select.enphase_profile"}),
        },
    )
    hass.config_entries = SimpleNamespace(async_entries=lambda domain: [current_entry, other_entry])

    errors = _validate_subentry_config(
        hass,
        current_entry,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: ["automation.heat", "automation.cool"],
            CONF_CLIMATE_ZONES: ["switch.living_zone"],
            CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.hvac_override",
            CONF_ENPHASE_PROFILE: "select.enphase_profile",
            CONF_CLIMATE_TARGET_LOW: "input_number.climate_low",
            CONF_CLIMATE_TARGET_HIGH: "input_number.climate_high",
        },
    )

    assert errors[CONF_DAIKIN_CLIMATE] == "household_actuator_in_use"
    assert errors[CONF_CLIMATE_AUTOMATIONS] == "household_actuator_in_use"
    assert errors[CONF_CLIMATE_ZONES] == "household_actuator_in_use"
    assert errors[CONF_CLIMATE_MANUAL_OVERRIDE] == "household_actuator_in_use"
    assert errors[CONF_ENPHASE_PROFILE] == "household_actuator_in_use"


def test_subentry_validation_allows_current_entry_to_keep_its_actuators() -> None:
    hass = _valid_hass()
    current_entry = SimpleNamespace(
        entry_id="entry-current",
        data={},
        subentries={"climate": SimpleNamespace(data={CONF_DAIKIN_CLIMATE: "climate.daikin"})},
    )
    hass.config_entries = SimpleNamespace(async_entries=lambda domain: [current_entry])

    errors = _validate_subentry_config(
        hass,
        current_entry,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_TARGET_LOW: "input_number.climate_low",
            CONF_CLIMATE_TARGET_HIGH: "input_number.climate_high",
        },
    )

    assert errors == {}


def test_ev_subentry_allows_its_legacy_aliased_actuator_on_reconfigure() -> None:
    hass = _valid_hass()
    current_entry = SimpleNamespace(
        entry_id="entry-current",
        data={},
        options={},
        subentries={"ev": SimpleNamespace(data={CONF_EV_SMART_CHARGING: "switch.shared_charger"})},
    )
    hass.config_entries = SimpleNamespace(async_entries=lambda domain: [current_entry])

    errors = _validate_subentry_config(
        hass,
        current_entry,
        {
            CONF_EV_SMART_CHARGING: "switch.shared_charger",
            CONF_EV_SOC: "sensor.ev_soc",
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
            CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.ev_target",
        },
        subentry_type=SUBENTRY_EV,
    )

    assert errors == {}


def test_subentry_validation_rejects_ev_controls_owned_under_another_key() -> None:
    hass = _valid_hass()
    current_entry = SimpleNamespace(entry_id="entry-current", data={}, subentries={})
    other_entry = SimpleNamespace(
        entry_id="entry-other",
        data={},
        subentries={"ev": SimpleNamespace(data={CONF_EV_SMART_CHARGING: "switch.shared_charger"})},
    )
    hass.config_entries = SimpleNamespace(async_entries=lambda domain: [current_entry, other_entry])

    errors = _validate_subentry_config(
        hass,
        current_entry,
        {CONF_EV_CHARGER: "switch.shared_charger"},
        subentry_type=SUBENTRY_EV,
    )

    assert errors[CONF_EV_CHARGER] == "household_actuator_in_use"


def test_subentry_validation_rejects_cross_role_actuator_collisions() -> None:
    hass = _valid_hass()
    current_entry = SimpleNamespace(
        entry_id="entry-current",
        data={},
        subentries={"ev": SimpleNamespace(data={CONF_EV_CHARGER: "switch.shared_charger"})},
    )
    other_entry = SimpleNamespace(
        entry_id="entry-other",
        data={},
        subentries={"ev": SimpleNamespace(data={CONF_EV_CHARGER: "switch.living_zone"})},
    )
    hass.config_entries = SimpleNamespace(async_entries=lambda domain: [current_entry, other_entry])

    errors = _validate_subentry_config(
        hass,
        current_entry,
        {
            CONF_CLIMATE_ZONES: ["switch.shared_charger", "switch.living_zone"],
            CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.hvac_override",
            CONF_EV_SMART_CHARGING: "input_boolean.hvac_override",
        },
    )

    assert errors[CONF_CLIMATE_ZONES] == "household_actuator_in_use"
    assert errors[CONF_CLIMATE_MANUAL_OVERRIDE] == "household_actuator_in_use"
    assert errors[CONF_EV_SMART_CHARGING] == "household_actuator_in_use"


def test_ev_subentry_rejects_keep_on_without_persistent_control() -> None:
    hass = _valid_hass()
    entry = SimpleNamespace(
        entry_id="entry-current",
        data={},
        options={CONF_EV_KEEP_CHARGER_ON: True},
        subentries={},
    )
    hass.config_entries = SimpleNamespace(async_entries=lambda domain: [entry])

    errors = _validate_subentry_config(
        hass,
        entry,
        {},
        subentry_type=SUBENTRY_EV,
    )

    assert errors["base"] == "ev_keep_on_requires_persistent_control"


def test_initial_config_schema_requires_a_planner_name() -> None:
    assert {getattr(key, "schema", key) for key in STEP_USER_DATA_SCHEMA.schema} == {CONF_INSTANCE_NAME}


def test_config_schema_does_not_default_environment_specific_people() -> None:
    presence_schema = PLANNER_SUBENTRY_SCHEMAS["presence"]
    schema_key = next(key for key in presence_schema.schema if getattr(key, "schema", None) == CONF_PERSON_ENTITIES)

    assert getattr(schema_key, "default", None) is vol.UNDEFINED


def test_presence_flow_uses_multi_entity_selector_for_people() -> None:
    presence_schema = PLANNER_SUBENTRY_SCHEMAS["presence"]
    schema_fields = {getattr(key, "schema", key): selector for key, selector in presence_schema.schema.items()}

    assert schema_fields[CONF_PERSON_ENTITIES].serialize()["selector"]["entity"] == {
        "domain": ["person"],
        "multiple": True,
        "reorder": False,
    }


def test_climate_flow_uses_multi_entity_selector_for_automations() -> None:
    climate_schema = PLANNER_SUBENTRY_SCHEMAS["climate"]
    schema_fields = {getattr(key, "schema", key): selector for key, selector in climate_schema.schema.items()}

    assert schema_fields[CONF_CLIMATE_AUTOMATIONS].serialize()["selector"]["entity"] == {
        "domain": ["automation"],
        "multiple": True,
        "reorder": False,
    }
    assert schema_fields[CONF_CLIMATE_ZONES].serialize()["selector"]["entity"] == {
        "domain": ["switch", "input_boolean", "climate"],
        "multiple": True,
        "reorder": False,
    }


def test_energy_flow_filters_sensor_selectors_by_expected_units() -> None:
    energy_schema = PLANNER_SUBENTRY_SCHEMAS["energy"]
    schema_fields = {getattr(key, "schema", key): selector for key, selector in energy_schema.schema.items()}

    import_filter = schema_fields[CONF_AMBER_IMPORT_PRICE].serialize()["selector"]["entity"]["filter"][0]
    export_filter = schema_fields[CONF_AMBER_EXPORT_PRICE].serialize()["selector"]["entity"]["filter"][0]
    pv_filter = schema_fields[CONF_PV_FORECAST].serialize()["selector"]["entity"]["filter"][0]
    second_pv_filter = schema_fields[CONF_PV_FORECAST_SECONDARY].serialize()["selector"]["entity"]["filter"][0]
    baseline_filter = schema_fields[CONF_BASELINE_LOAD_FORECAST].serialize()["selector"]["entity"]["filter"][0]
    carbon_filter = schema_fields[CONF_CARBON_INTENSITY_FORECAST].serialize()["selector"]["entity"]["filter"][0]
    pv_observed_filter = schema_fields[CONF_PV_OBSERVED].serialize()["selector"]["entity"]["filter"][0]
    battery_filter = schema_fields[CONF_BATTERY_SOC].serialize()["selector"]["entity"]["filter"][0]

    assert import_filter["domain"] == ["sensor"]
    assert "AUD/kWh" in import_filter["unit_of_measurement"]
    assert "c/kWh" in export_filter["unit_of_measurement"]
    assert {"W", "kW", "kWh"} <= set(pv_filter["unit_of_measurement"])
    assert second_pv_filter == pv_filter
    assert "kW" in baseline_filter["unit_of_measurement"]
    assert "kWh" not in baseline_filter["unit_of_measurement"]
    assert {"gCO2/kWh", "kgCO₂/kWh"} <= set(carbon_filter["unit_of_measurement"])
    assert pv_observed_filter["unit_of_measurement"] == ["W", "kW", "MW"]
    for key in ("grid_net_power_entity", "battery_net_power_entity"):
        assert schema_fields[key].serialize()["selector"]["entity"]["filter"][0] == pv_observed_filter
    assert battery_filter["unit_of_measurement"] == ["%", "percent", "percentage"]


def test_recommended_default_planning_horizon_is_twenty_four_hours() -> None:
    assert DEFAULT_OPTIONS[CONF_PLANNING_HORIZON_HOURS] == 24
    flow = OptionsFlow(SimpleNamespace(data={}, options={}))
    advanced = flow._settings_schema(advanced=True)
    planning = next(group for marker, group in advanced.schema.items() if marker.schema == POLICY_STEP_PRIORITIES)
    assert CONF_PLANNING_HORIZON_HOURS in {marker.schema for marker in planning.schema.schema}


def test_observed_power_sensor_must_not_be_the_forecast_sensor() -> None:
    hass = FakeHass({"sensor.pv"}, set(), {"sensor.pv": {"unit_of_measurement": "kW"}})

    errors = _validate_config(
        hass,
        {CONF_PV_FORECAST: "sensor.pv", CONF_PV_OBSERVED: "sensor.pv"},
    )

    assert errors[CONF_PV_OBSERVED] == "observation_must_differ_from_forecast"


def test_secondary_pv_forecast_must_be_distinct() -> None:
    hass = FakeHass(
        {"sensor.pv", "sensor.observed"},
        set(),
        {
            "sensor.pv": {"unit_of_measurement": "kW"},
            "sensor.observed": {"unit_of_measurement": "kW"},
        },
    )

    duplicate = _validate_config(
        hass,
        {CONF_PV_FORECAST: "sensor.pv", CONF_PV_FORECAST_SECONDARY: "sensor.pv"},
    )
    observed = _validate_config(
        hass,
        {
            CONF_PV_FORECAST: "sensor.pv",
            CONF_PV_FORECAST_SECONDARY: "sensor.observed",
            CONF_PV_OBSERVED: "sensor.observed",
        },
    )

    assert duplicate[CONF_PV_FORECAST_SECONDARY] == "forecast_sources_must_differ"
    assert observed[CONF_PV_OBSERVED] == "observation_must_differ_from_forecast"


def test_related_power_and_soc_fields_filter_sensor_selectors_by_expected_units() -> None:
    climate_schema = PLANNER_SUBENTRY_SCHEMAS["climate"]
    ev_schema = PLANNER_SUBENTRY_SCHEMAS["ev"]
    climate_fields = {getattr(key, "schema", key): selector for key, selector in climate_schema.schema.items()}
    ev_fields = {getattr(key, "schema", key): selector for key, selector in ev_schema.schema.items()}

    daikin_filter = climate_fields[CONF_DAIKIN_POWER].serialize()["selector"]["entity"]["filter"][0]
    ev_soc_filter = ev_fields[CONF_EV_SOC].serialize()["selector"]["entity"]["filter"][0]

    assert daikin_filter["domain"] == ["sensor"]
    assert daikin_filter["unit_of_measurement"] == ["W", "kW", "MW"]
    assert ev_soc_filter["domain"] == ["sensor"]
    assert ev_soc_filter["unit_of_measurement"] == ["%", "percent", "percentage"]


def test_weather_entity_lives_in_climate_group_not_energy_group() -> None:
    climate_schema = PLANNER_SUBENTRY_SCHEMAS["climate"]
    energy_schema = PLANNER_SUBENTRY_SCHEMAS["energy"]

    climate_fields = {getattr(key, "schema", key) for key in climate_schema.schema}
    energy_fields = {getattr(key, "schema", key) for key in energy_schema.schema}

    assert CONF_WEATHER in climate_fields
    assert CONF_WEATHER not in energy_fields


def test_enphase_roles_do_not_implicitly_write_profile_names() -> None:
    enphase_schema = PLANNER_SUBENTRY_SCHEMAS["enphase"]
    fields = {getattr(key, "schema", key) for key in enphase_schema.schema}
    defaults = {
        getattr(key, "schema", key): getattr(key, "default", None)()
        for key in enphase_schema.schema
        if callable(getattr(key, "default", None))
    }

    assert CONF_ENPHASE_PROFILE_CONTROL_SERVICE not in fields
    assert set(config_flow_module.ENPHASE_PROFILE_DEFAULTS) <= fields
    assert not set(config_flow_module.ENPHASE_PROFILE_DEFAULTS) & defaults.keys()


def test_ev_charger_uses_one_stateful_control() -> None:
    ev_schema = PLANNER_SUBENTRY_SCHEMAS["ev"]
    fields = {getattr(key, "schema", key): selector for key, selector in ev_schema.schema.items()}
    assert fields[CONF_EV_CHARGER].serialize()["selector"]["entity"]["domain"] == ["switch", "input_boolean"]
    assert not {CONF_EV_CHARGER_START, CONF_EV_CHARGER_STOP, CONF_EV_SMART_CHARGING_START,
                CONF_EV_SMART_CHARGING_STOP}.intersection(fields)


def test_ev_target_soc_can_follow_vehicle_and_ready_by_remains_native() -> None:
    ev_schema = PLANNER_SUBENTRY_SCHEMAS["ev"]
    schema_fields = {getattr(key, "schema", key): selector for key, selector in ev_schema.schema.items()}

    assert CONF_EV_SMART_CHARGING_TARGET_SOC in schema_fields
    assert CONF_EV_SMART_CHARGING_READY_BY not in schema_fields


def test_validate_config_ignores_retired_button_mappings() -> None:
    hass = FakeHass(
        {"input_button.ev_start", "input_button.ev_stop"},
        {("select", "select_option")},
    )

    assert (
        _validate_config(
            hass,
            {
                CONF_EV_SMART_CHARGING_START: "input_button.ev_start",
                CONF_EV_SMART_CHARGING_STOP: "input_button.ev_stop",
            },
        )
        == {}
    )


def test_validate_config_accepts_ev_target_soc_sensor_and_ready_by_select() -> None:
    hass = FakeHass(
        {"sensor.ev_target_soc", "select.ev_ready_by"},
        {("select", "select_option")},
        {
            "sensor.ev_target_soc": {
                "state_class": "measurement",
                "unit_of_measurement": "%",
                "device_class": "battery",
            },
            "select.ev_ready_by": {"options": ["06:00", "07:00", "08:00"]},
        },
    )

    assert (
        _validate_config(
            hass,
            {
                CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.ev_target_soc",
                CONF_EV_SMART_CHARGING_READY_BY: "select.ev_ready_by",
            },
        )
        == {}
    )


def test_form_suggested_values_convert_legacy_comma_lists_for_multi_selectors() -> None:
    assert _form_suggested_values(
        {
            CONF_PERSON_ENTITIES: "person.james, person.cath",
            CONF_CLIMATE_AUTOMATIONS: "automation.heat,automation.cool",
        }
    ) == {
        CONF_PERSON_ENTITIES: ["person.james", "person.cath"],
        CONF_CLIMATE_AUTOMATIONS: ["automation.heat", "automation.cool"],
    }


@pytest.mark.parametrize("stored", [None, "switch.room, switch.study"])
def test_saving_unchanged_multi_selector_preserves_legacy_storage(stored):
    data = {CONF_CLIMATE_ZONES: stored} if stored is not None else {}
    flow = OptionsFlow(SimpleNamespace(data=data, options={}))
    flow.hass = _valid_hass()
    flow.hass.config_entries = FakeConfigEntries()
    result = asyncio.run(flow.async_step_settings({INPUT_STEP_CLIMATE: {
        CONF_CLIMATE_ZONES: config_flow_module._entity_values(stored),
    }}))
    assert result["type"] == "create_entry"
    assert not flow.hass.config_entries.entry_updates


def test_config_flow_fields_have_readable_translation_labels() -> None:
    strings = _strings()
    labels = strings["config"]["step"]["user"]["data"]
    descriptions = strings["config"]["step"]["user"]["data_description"]
    schema_keys = {str(getattr(key, "schema", key)) for key in STEP_USER_DATA_SCHEMA.schema}

    assert schema_keys <= labels.keys()
    assert schema_keys <= descriptions.keys()
    for key in schema_keys:
        assert labels[key] != key
        assert "_" not in labels[key]


def test_central_input_sections_have_readable_translation_labels(monkeypatch) -> None:
    from custom_components.ha_energy_planner import enphase_charger
    strings = _strings()
    flow = OptionsFlow(SimpleNamespace(
        data={
            CONF_ENPHASE_PROFILE: "select.profile", CONF_BATTERY_SOC: "sensor.battery_soc",
            "ev_power_limit_entity": "number.charger",
        },
        options={key: DEFAULT_OPTIONS[key] + 1 for key in config_flow_module._LEGACY_TUNING_FIELDS},
    ))
    flow.hass = FakeHass({"number.charger"}, set(), {"number.charger": {"unit_of_measurement": "A"}})
    for advanced in (False, True):
        assert not any(
            field.schema.startswith("green_") for section in flow._settings_schema(advanced=advanced).schema.values()
            for field in section.schema.schema
        )
    monkeypatch.setattr(
        enphase_charger, "charger_entities", lambda *a, **kw: {"ev_power_limit_entity": "number.charger"},
    )
    for advanced, step in ((False, "settings"), (True, "advanced")):
        labels = strings["options"]["step"][step]["sections"]
        for marker, schema in flow._settings_schema(advanced=advanced).schema.items():
            translated = labels[marker.schema]
            keys = {field.schema for field in schema.schema.schema}
            if not advanced and marker.schema == INPUT_STEP_ENPHASE:
                keys.update(config_flow_module.ENPHASE_PROFILE_DEFAULTS)
            assert keys == translated["data"].keys()
            assert keys == translated["data_description"].keys()
            assert all("_" not in label for label in translated["data"].values())

    climate_section = strings["options"]["step"]["settings"]["sections"][INPUT_STEP_CLIMATE]
    assert climate_section["data"][CONF_CLIMATE_SCHEDULER_GUARD_TIMER] == ("Climate Scheduler Guard Timer")
    assert climate_section["data_description"][CONF_CLIMATE_SCHEDULER_GUARD_TIMER].startswith(
        "Select the timer paired with Scheduler Change Helper."
    )


def test_english_locale_files_include_central_input_section_labels() -> None:
    integration_dir = Path(__file__).parents[1] / "custom_components" / "ha_energy_planner"
    expected_steps = {
        INPUT_STEP_ENERGY,
        INPUT_STEP_CLIMATE,
        INPUT_STEP_ENPHASE,
        INPUT_STEP_AI,
        INPUT_STEP_EV,
    }

    for translations_path in (integration_dir / "translations").glob("en*.json"):
        translations = json.loads(translations_path.read_text(encoding="utf-8"))
        assert "config_subentries" not in translations
        assert expected_steps <= translations["options"]["step"]["settings"]["sections"].keys()
        assert {"household_actuator_in_use", "ev_planning_sensor_required", "invalid_ev_electrical_settings"} <= (
            translations["options"]["error"].keys()
        )


def test_english_locale_files_direct_healthy_reconfigure_to_vehicle_editor() -> None:
    integration_dir = Path(__file__).parents[1] / "custom_components" / "ha_energy_planner"

    for translations_path in (integration_dir / "translations").glob("en*.json"):
        translations = json.loads(translations_path.read_text(encoding="utf-8"))

        assert "vehicle editor" in translations["config"]["abort"]["use_vehicle_settings"]


def test_english_locale_files_explain_solcast_pv_forecast_sensor() -> None:
    integration_dir = Path(__file__).parents[1] / "custom_components" / "ha_energy_planner"

    for translations_path in (integration_dir / "translations").glob("en*.json"):
        translations = json.loads(translations_path.read_text(encoding="utf-8"))
        description = translations["options"]["step"]["settings"]["sections"][INPUT_STEP_ENERGY]["data_description"][
            config_flow_module.PV_FORECAST_SOURCES
        ]

        assert "Forecast Today" in description
        assert "Forecast Tomorrow" in description
        assert "first" in description


def test_english_locale_files_explain_bom_hourly_weather_forecast() -> None:
    integration_dir = Path(__file__).parents[1] / "custom_components" / "ha_energy_planner"

    for translations_path in (integration_dir / "translations").glob("en*.json"):
        translations = json.loads(translations_path.read_text(encoding="utf-8"))
        description = translations["options"]["step"]["settings"]["sections"][INPUT_STEP_CLIMATE]["data_description"][
            CONF_WEATHER
        ]

        assert "Bureau of Meteorology" in description
        assert "Hourly" in description
        assert "temperature forecast" in description


def test_english_locale_files_label_ev_charge_rate_as_kw() -> None:
    integration_dir = Path(__file__).parents[1] / "custom_components" / "ha_energy_planner"

    for translations_path in (integration_dir / "translations").glob("en*.json"):
        translations = json.loads(translations_path.read_text(encoding="utf-8"))
        label = translations["options"]["step"]["settings"]["sections"][INPUT_STEP_EV]["data"][CONF_EV_CHARGE_RATE_KW]

        assert label == "Charger power (kW)"
        for step in ("add_vehicle", "vehicle", "dedicated_vehicle"):
            vehicle = translations["options"]["step"][step]
            assert vehicle["data"][CONF_EV_CHARGE_RATE_KW] == "Vehicle planning power limit (kW)"
            assert "lower" in vehicle["data_description"][CONF_EV_CHARGE_RATE_KW]


def test_options_flow_fields_have_readable_translation_labels() -> None:
    strings = _strings()
    labels: dict[str, str] = {}
    descriptions: dict[str, str] = {}
    for section_strings in strings["options"]["step"]["settings"]["sections"].values():
        labels.update(section_strings.get("data", {}))
        descriptions.update(section_strings.get("data_description", {}))
    schema_keys = {str(getattr(key, "schema", key)) for key in _settings_policy_fields()}

    assert schema_keys <= labels.keys()
    assert schema_keys <= descriptions.keys()
    for key in schema_keys:
        assert labels[key] != key
        assert "_" not in labels[key]
        assert descriptions[key]
        assert descriptions[key] != key


def test_plan_fallback_notification_option_copy_matches_toggle_style() -> None:
    expected_heading = "Enable plan fallback notifications"
    expected_description = (
        "Shows persistent notifications only for problems that normally require user action, such as broken "
        "required mappings or a configured grid hard limit. Routine changes and successful recovery do not notify."
    )

    integration_dir = Path(__file__).parents[1] / "custom_components" / "ha_energy_planner"
    for path in (
        integration_dir / "strings.json",
        integration_dir / "translations" / "en.json",
        integration_dir / "translations" / "en-AU.json",
        integration_dir / "translations" / "en-GB.json",
    ):
        strings = json.loads(path.read_text(encoding="utf-8"))
        section = strings["options"]["step"]["settings"]["sections"][INPUT_STEP_AI]
        assert section["data"][CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED] == expected_heading
        assert section["data_description"][CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED] == expected_description


def test_options_flow_init_shows_one_collapsible_settings_form() -> None:
    flow = OptionsFlow(SimpleNamespace(options={}))

    result = asyncio.run(flow.async_step_settings())

    assert result["type"] == "form"
    assert result["step_id"] == "settings"
    assert result["last_step"] is True
    assert tuple(str(getattr(key, "schema", key)) for key in result["data_schema"].schema) == (
        INPUT_STEP_ENERGY,
        INPUT_STEP_CLIMATE,
        INPUT_STEP_ENPHASE,
        INPUT_STEP_AI,
        INPUT_STEP_EV,
    )


def test_config_flow_user_step_creates_entry_after_confirmation() -> None:
    flow = ConfigFlow.__new__(ConfigFlow)
    flow.async_set_unique_id = AsyncMock()
    flow._abort_if_unique_id_configured = Mock()
    flow.async_create_entry = Mock(return_value={"type": "create_entry"})
    flow.async_show_form = Mock(return_value={"type": "form"})

    form = asyncio.run(flow.async_step_user())
    created = asyncio.run(flow.async_step_user({CONF_INSTANCE_NAME: "Commuter EV"}))

    assert form == {"type": "form"}
    assert created == {"type": "create_entry"}
    flow.async_set_unique_id.assert_not_awaited()
    flow._abort_if_unique_id_configured.assert_not_called()
    flow.async_create_entry.assert_called_once_with(
        title="Commuter EV",
        data={CONF_INSTANCE_NAME: "Commuter EV"},
        options={**DEFAULT_OPTIONS, "ev_price_policy": "departure_priority"},
    )


def test_config_flow_rejects_duplicate_planner_name() -> None:
    flow = ConfigFlow.__new__(ConfigFlow)
    flow.hass = SimpleNamespace()
    flow._async_current_entries = Mock(return_value=[SimpleNamespace(title="Commuter EV")])
    flow.async_show_form = Mock(return_value={"type": "form"})

    result = asyncio.run(flow.async_step_user({CONF_INSTANCE_NAME: "Commuter EV"}))

    assert result == {"type": "form"}
    assert flow.async_show_form.call_args.kwargs["errors"] == {CONF_INSTANCE_NAME: "instance_name_in_use"}


def test_config_flow_rejects_blank_planner_name() -> None:
    flow = ConfigFlow.__new__(ConfigFlow)
    flow.async_show_form = Mock(return_value={"type": "form"})

    result = asyncio.run(flow.async_step_user({CONF_INSTANCE_NAME: "   "}))

    assert result == {"type": "form"}
    assert flow.async_show_form.call_args.kwargs["errors"] == {CONF_INSTANCE_NAME: "instance_name_required"}


def test_config_flow_reports_options_and_vehicle_subentry_flow() -> None:
    options_flow = ConfigFlow.async_get_options_flow(SimpleNamespace(options={}))

    assert isinstance(options_flow, OptionsFlow)
    assert ConfigFlow.async_get_supported_subentry_types(SimpleNamespace()) == {}


def test_options_flow_consolidates_related_settings_sections() -> None:
    flow = OptionsFlow(SimpleNamespace(options={}))
    schema = flow._settings_schema()

    assert len(schema.schema) == 5
    assert all(validator.options["collapsed"] is True for validator in schema.schema.values())


def test_options_flow_accepts_a_partial_combined_section_submission() -> None:
    flow = OptionsFlow(SimpleNamespace(data={}, options={}))
    flow.hass = SimpleNamespace(config_entries=SimpleNamespace())
    schema = flow._settings_schema(advanced=True)
    planning = next(
        validator
        for marker, validator in schema.schema.items()
        if str(getattr(marker, "schema", marker)) == POLICY_STEP_PRIORITIES
    )

    result = asyncio.run(flow.async_step_advanced({POLICY_STEP_PRIORITIES: planning({})}))

    assert result["type"] == "create_entry"


def test_ev_section_keeps_charger_and_vehicle_settings_in_separate_editors() -> None:
    schema = OptionsFlow(SimpleNamespace(data={}, options={}))._settings_schema()
    ev_section = next(group for marker, group in schema.schema.items() if marker.schema == INPUT_STEP_EV)
    fields = {marker.schema for marker in ev_section.schema.schema}
    assert {CONF_EV_CHARGER, CONF_EV_CHARGING, CONF_EV_LOW_PRICE_THRESHOLD, CONF_EV_KEEP_CHARGER_ON} <= fields
    assert not {CONF_EV_SOC, CONF_DEFAULT_READY_BY, CONF_EV_LOW_PRICE_CHARGING_ENABLED} & fields


def test_options_flow_excludes_settings_managed_by_native_entities() -> None:
    schema_keys = {str(getattr(key, "schema", key)) for key in _settings_policy_fields()}

    assert schema_keys.isdisjoint(
        {
            CONF_PLANNER_ENABLED,
            CONF_DRY_RUN,
            CONF_AI_ENABLED,
            CONF_EV_CONTROL_ENABLED,
            CONF_CLIMATE_CONTROL_ENABLED,
            CONF_ENPHASE_CONTROL_ENABLED,
        }
    )

    assert "ev_fallback_target_soc_percent" not in schema_keys
    assert CONF_EV_MAX_SOC_PERCENT not in schema_keys
    assert CONF_EV_MIN_SOC_PERCENT not in schema_keys
    assert CONF_DEFAULT_READY_BY not in schema_keys
    assert CONF_EV_LOW_PRICE_CHARGING_ENABLED not in schema_keys
    assert CONF_EV_LOW_PRICE_THRESHOLD in schema_keys
    assert CONF_EV_KEEP_CHARGER_ON in schema_keys


def test_options_flow_saves_all_sections_together_and_preserves_options() -> None:
    entry = SimpleNamespace(
        data={CONF_INSTANCE_NAME: "Energy Planner"},
        options={
            CONF_EV_CHARGE_RATE_KW: 5.5,
            CONF_PLANNING_HORIZON_HOURS: 18,
            CONF_PLANNING_INTERVAL_MINUTES: 15,
            CONF_PRIORITY_WEIGHTS: "comfort,cost,ev_readiness,battery_reserve,solar_self_consumption,carbon",
        },
    )
    updates: list[dict[str, Any]] = []
    flow = OptionsFlow(entry)
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_update_entry=lambda entry_arg, **kwargs: updates.append(kwargs),
        )
    )
    submission = _settings_submission(
        flow,
        advanced=True,
        policy_overrides={
            POLICY_STEP_PRIORITIES: {
                CONF_PLANNING_HORIZON_HOURS: 36,
                CONF_PLANNING_INTERVAL_MINUTES: 10,
            }
        },
    )

    result = asyncio.run(flow.async_step_advanced(submission))

    assert result["type"] == "create_entry"
    assert not updates
    assert result["data"][CONF_PLANNING_HORIZON_HOURS] == 36
    assert result["data"][CONF_EV_CHARGE_RATE_KW] == 5.5
    assert result["data"][CONF_PRIORITY_WEIGHTS] == (
        "comfort,cost,ev_readiness,battery_reserve,solar_self_consumption,carbon"
    )


def test_options_flow_sections_prefill_saved_policy_values() -> None:
    flow = OptionsFlow(
        SimpleNamespace(
            data={},
            options={
                CONF_PLANNING_HORIZON_HOURS: 36,
                CONF_PLANNING_INTERVAL_MINUTES: 10,
            },
        )
    )
    schema = flow._settings_schema(advanced=True)
    schedule = next(
        validator
        for marker, validator in schema.schema.items()
        if str(getattr(marker, "schema", marker)) == POLICY_STEP_PRIORITIES
    )
    fields = {str(getattr(marker, "schema", marker)): marker for marker in schedule.schema.schema}

    assert fields[CONF_PLANNING_HORIZON_HOURS].default() == 36
    assert fields[CONF_PLANNING_INTERVAL_MINUTES].default() == 10


@pytest.mark.parametrize("provider", [None, "ai_task.missing", "sensor.import_price", "ai_task.planner"])
def test_ai_decision_settings_require_a_selected_ai_task_and_preserve_it_on_reopen(provider) -> None:
    entry = SimpleNamespace(data={}, options={})
    flow = OptionsFlow(entry)
    flow.hass = SimpleNamespace(
        states=FakeStates({"ai_task.planner", "sensor.import_price"}), config_entries=FakeConfigEntries(),
    )
    choices = {CONF_DECISION_SOURCE: "ai"}
    if provider is not None:
        choices[CONF_AI_PLANNING_PROVIDER] = provider
    result = asyncio.run(flow.async_step_settings({INPUT_STEP_AI: choices}))

    if provider != "ai_task.planner":
        assert result["type"] == "form"
        assert result["errors"] == {"base": "ai_planning_provider_required"}
        assert entry.options == {}
        return

    assert result["type"] == "create_entry"
    entry.options = result["data"]
    reopened = _settings_submission(OptionsFlow(entry))[INPUT_STEP_AI]
    assert reopened[CONF_DECISION_SOURCE] == "ai"
    assert reopened[CONF_AI_PLANNING_PROVIDER] == provider


@pytest.mark.parametrize("minutes", [1, 15, 240])
def test_ai_timer_in_decision_source_settings(minutes) -> None:
    flow = OptionsFlow(SimpleNamespace(data={}, options={CONF_AI_PLANNING_MIN_INTERVAL: 1}))
    flow.hass = SimpleNamespace(states=FakeStates({"ai_task.planner"}), config_entries=FakeConfigEntries())
    schema = flow._settings_schema()
    section = next(value for marker, value in schema.schema.items() if marker.schema == INPUT_STEP_AI)
    fields = {field.schema: field for field in section.schema.schema}
    assert fields[CONF_AI_PLANNING_REFRESH_INTERVAL].default() == 15
    serialized = vol.to_field_list(schema, custom_serializer=config_flow_module.cv.custom_serializer)
    add_visible_conditions_to_serialized_schema(schema, serialized)
    group = next(row for row in serialized if row["name"] == INPUT_STEP_AI)
    interval = next(row for row in group["schema"] if row["name"] == CONF_AI_PLANNING_REFRESH_INTERVAL)
    assert interval["visible"] == {"field": CONF_DECISION_SOURCE, "value": "ai"}
    assert CONF_AI_PLANNING_MIN_INTERVAL not in fields
    result = asyncio.run(flow.async_step_settings({INPUT_STEP_AI: {
        CONF_DECISION_SOURCE: "ai", CONF_AI_PLANNING_PROVIDER: "ai_task.planner",
        CONF_AI_PLANNING_REFRESH_INTERVAL: minutes,
    }}))
    assert result["type"] == "create_entry"
    assert result["data"][CONF_AI_PLANNING_REFRESH_INTERVAL] == minutes
    assert CONF_AI_PLANNING_MIN_INTERVAL not in result["data"]


@pytest.mark.parametrize("choices,reason", [
    ({CONF_DECISION_SOURCE: "unknown"}, "invalid_decision_source"),
    ({CONF_AI_PLANNING_REFRESH_INTERVAL: 0}, "invalid_ai_planning_cadence"),
    ({CONF_AI_PLANNING_REFRESH_INTERVAL: 241}, "invalid_ai_planning_cadence"),
    ({CONF_AI_PLANNING_REFRESH_INTERVAL: 11.5}, "invalid_ai_planning_cadence"),
])
def test_ai_decision_options_reject_unsupported_source_and_invalid_cadence(choices, reason) -> None:
    flow = OptionsFlow(SimpleNamespace(data={}, options={}))
    flow.hass = SimpleNamespace(config_entries=FakeConfigEntries())
    if CONF_DECISION_SOURCE not in choices:
        choices = {**choices, CONF_DECISION_SOURCE: "ai"}
        saved = {CONF_DECISION_SOURCE: "ai", CONF_AI_PLANNING_REFRESH_INTERVAL: 20}
        flow._options.update(saved)
        flow._config_entry.options.update(saved)
    result = asyncio.run(flow.async_step_settings({INPUT_STEP_AI: choices}))
    assert result["type"] == "form"
    assert result["errors"] == {"base": reason}


def test_ev_price_visibility_accepts_zero_and_hides_departure_fields_without_a_cap() -> None:
    flow = OptionsFlow(SimpleNamespace(data={}, options={}))
    schema = flow._settings_schema()
    serialized = vol.to_field_list(schema, custom_serializer=config_flow_module.cv.custom_serializer)
    add_visible_conditions_to_serialized_schema(schema, serialized)
    ev = next(group for group in serialized if group["name"] == INPUT_STEP_EV)
    markers = {row["name"]: row for row in ev["schema"]}
    assert CONF_EV_PRICE_LIMIT_ENABLED not in markers
    assert markers["ev_price_policy"]["visible"] == {"field": CONF_EV_MAX_IMPORT_PRICE, "operator": "exists"}
    for cap in ({}, {CONF_EV_MAX_IMPORT_PRICE: 0}):
        _, payload = _strip_hidden_fields(schema, {INPUT_STEP_EV: {
            **cap, "ev_price_policy": "departure_priority", "ev_emergency_price": 0.50,
        }})
        assert ("ev_emergency_price" in payload[INPUT_STEP_EV]) is bool(cap)


def test_options_flow_discards_legacy_ev_soc_limits() -> None:
    flow = OptionsFlow(SimpleNamespace(data={}, options={}))
    flow.hass = SimpleNamespace(config_entries=SimpleNamespace())
    submission = _settings_submission(
        flow,
        policy_overrides={
            INPUT_STEP_EV: {
                CONF_EV_MIN_SOC_PERCENT: 95,
                CONF_EV_MAX_SOC_PERCENT: 80,
            }
        },
    )

    result = asyncio.run(flow.async_step_settings(submission))

    assert result["type"] == "create_entry"
    assert CONF_EV_MAX_SOC_PERCENT not in result["data"]
    assert CONF_EV_MIN_SOC_PERCENT not in result["data"]


def test_options_flow_rejects_incomplete_climate_scheduler_guard() -> None:
    entry = SimpleNamespace(entry_id="entry-current", data={}, options={}, subentries={})
    flow = OptionsFlow(entry)
    flow.hass = _valid_hass()
    flow.hass.config_entries = SimpleNamespace(async_entries=lambda domain: [entry])
    submission = _settings_submission(
        flow,
        input_sections={
            INPUT_STEP_CLIMATE: {
                CONF_DAIKIN_CLIMATE: "climate.daikin",
                CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
                CONF_CLIMATE_TARGET_LOW: "input_number.climate_low",
                CONF_CLIMATE_TARGET_HIGH: "input_number.climate_high",
            }
        },
    )

    result = asyncio.run(flow.async_step_settings(submission))

    assert result["type"] == "form"
    assert result["errors"] == {"base": "climate_scheduler_guard_pair_required"}


def test_options_flow_rejects_keep_on_without_persistent_control() -> None:
    flow = OptionsFlow(
        SimpleNamespace(
            data={
                CONF_EV_SMART_CHARGING_START: "button.ev_start",
                CONF_EV_SMART_CHARGING_STOP: "button.ev_stop",
            },
            options={},
        )
    )
    flow.hass = SimpleNamespace(config_entries=SimpleNamespace())
    submission = _settings_submission(
        flow,
        policy_overrides={INPUT_STEP_EV: {CONF_EV_KEEP_CHARGER_ON: True}},
    )

    result = asyncio.run(flow.async_step_settings(submission))

    assert result["type"] == "form"
    assert result["errors"] == {"base": "ev_keep_on_requires_persistent_control"}


@pytest.mark.parametrize(
    "zones",
    [[], ["switch.living_zone"], ["switch.living_zone", "input_boolean.study_zone"]],
)
def test_options_flow_rejects_zone_only_preconditioning_without_zone_thermostat(
    zones: list[str],
) -> None:
    entry = SimpleNamespace(
        entry_id="entry-current",
        data={
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: zones,
            CONF_CLIMATE_TARGET_LOW: "input_number.climate_low",
            CONF_CLIMATE_TARGET_HIGH: "input_number.climate_high",
        },
        options={},
        subentries={},
    )
    flow = OptionsFlow(entry)
    flow.hass = _valid_hass()
    flow.hass.config_entries = SimpleNamespace(async_entries=lambda domain: [entry])
    submission = _settings_submission(
        flow,
        policy_overrides={
            INPUT_STEP_CLIMATE: {
                config_flow_module.ZONE_CONTROL_MODE: "synchronised",
            }
        },
    )

    result = asyncio.run(flow.async_step_settings(submission))

    assert result["type"] == "form"
    assert result["errors"] == {"base": "zone_only_preconditioning_requires_climate_zone"}


def test_options_flow_accepts_zone_only_preconditioning_with_zone_thermostat() -> None:
    entry = SimpleNamespace(
        entry_id="entry-current",
        data={
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["switch.living_zone", "climate.living_zone"],
            CONF_CLIMATE_TARGET_LOW: "input_number.climate_low",
            CONF_CLIMATE_TARGET_HIGH: "input_number.climate_high",
        },
        options={},
        subentries={},
    )
    updates: list[dict[str, Any]] = []
    flow = OptionsFlow(entry)
    flow.hass = _valid_hass()
    flow.hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [entry],
        async_update_entry=lambda entry_arg, **changes: updates.append(changes),
    )
    submission = _settings_submission(
        flow,
        policy_overrides={
            INPUT_STEP_CLIMATE: {
                config_flow_module.ZONE_CONTROL_MODE: "synchronised",
            }
        },
    )

    result = asyncio.run(flow.async_step_settings(submission))

    assert result["type"] == "create_entry"
    assert result["data"][CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY] is True


def test_options_flow_uses_one_advanced_priority_editor() -> None:
    flow = OptionsFlow(SimpleNamespace(data={}, options={}))
    assert POLICY_STEP_PRIORITIES not in {marker.schema for marker in flow._settings_schema().schema}
    advanced = flow._settings_schema(advanced=True)
    section = next(item for marker, item in advanced.schema.items() if marker.schema == POLICY_STEP_PRIORITIES)
    assert {marker.schema for marker in section.schema.schema} == {
        CONF_PLANNING_HORIZON_HOURS, CONF_PRIORITY_WEIGHTS, "update_interval_minutes",
    }


def test_priority_editor_normalizes_the_custom_order() -> None:
    normalized = _normalize_options_input({
        **DEFAULT_OPTIONS,
        CONF_PRIORITY_WEIGHTS: "comfort, cost, ev_readiness, battery_reserve, solar_self_consumption, carbon",
    })
    assert normalized[CONF_PRIORITY_WEIGHTS] == (
        "comfort,cost,ev_readiness,battery_reserve,solar_self_consumption,carbon"
    )


def test_production_code_does_not_hardcode_inventory_entity_ids() -> None:
    integration_dir = Path(__file__).parents[1] / "custom_components" / "ha_energy_planner"
    production_text = "\n".join(path.read_text(encoding="utf-8") for path in integration_dir.glob("*.py"))

    assert "person.james" not in production_text
    assert "person.cath" not in production_text


def test_combined_entry_data_merges_subentries_after_hub_data() -> None:
    entry = SimpleNamespace(
        data={
            "haeo_optimize_service": "haeo.optimize",
            "haeo_config_entry_id": "optimizer-entry",
            CONF_AMBER_IMPORT_PRICE: "sensor.old_import",
        },
        subentries={
            "prices": SimpleNamespace(
                data={
                    CONF_AMBER_IMPORT_PRICE: "sensor.import_price",
                    CONF_AMBER_EXPORT_PRICE: "sensor.export_price",
                },
            ),
            "forecasts": SimpleNamespace(
                data={
                    "haeo_entry_id": "legacy-optimizer-entry",
                    CONF_PV_FORECAST: "sensor.pv_forecast",
                    CONF_BASELINE_LOAD_FORECAST: "sensor.baseline_load",
                    CONF_BATTERY_SOC: "sensor.battery_soc",
                },
            ),
        },
    )

    assert combined_entry_data(entry) == {
        CONF_AMBER_IMPORT_PRICE: "sensor.import_price",
        CONF_AMBER_EXPORT_PRICE: "sensor.export_price",
        CONF_PV_FORECAST: "sensor.pv_forecast",
        CONF_BASELINE_LOAD_FORECAST: "sensor.baseline_load",
        CONF_BATTERY_SOC: "sensor.battery_soc",
    }


def test_central_energy_settings_updates_main_entry_data() -> None:
    entry = SimpleNamespace(
        entry_id="entry-current",
        data={
            CONF_INSTANCE_NAME: "Energy Planner",
            CONF_AI_TASK_ENTITY: "ai_task.old",
        },
        options={},
        subentries={},
    )
    updates: list[dict[str, Any]] = []
    flow = OptionsFlow(entry)
    flow.hass = _valid_hass()
    flow.hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [entry],
        async_update_entry=lambda entry_arg, **changes: updates.append(changes),
    )
    energy = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import_price",
        CONF_AMBER_EXPORT_PRICE: "sensor.export_price",
        CONF_PV_FORECAST: "sensor.pv_forecast",
        CONF_BASELINE_LOAD_FORECAST: "sensor.baseline_load",
        CONF_BATTERY_SOC: "sensor.battery_soc",
    }

    result = asyncio.run(
        flow.async_step_settings(
            _settings_submission(
                flow,
                input_sections={INPUT_STEP_ENERGY: energy},
            )
        )
    )

    assert result["type"] == "create_entry"
    assert updates == [
        {
            "data": {
                CONF_INSTANCE_NAME: "Energy Planner",
                CONF_AI_TASK_ENTITY: "ai_task.old",
                **energy,
            }
        }
    ]


def test_central_input_settings_prefill_and_validate_sections() -> None:
    entry = SimpleNamespace(
        entry_id="entry-current",
        data={CONF_AMBER_IMPORT_PRICE: "sensor.import_price"},
        options={},
        subentries={},
    )
    flow = OptionsFlow(entry)
    flow.hass = _valid_hass()
    flow.hass.config_entries = SimpleNamespace(async_entries=lambda domain: [entry])
    form = asyncio.run(flow.async_step_settings())
    energy_section = next(
        validator
        for marker, validator in form["data_schema"].schema.items()
        if str(getattr(marker, "schema", marker)) == INPUT_STEP_ENERGY
    )
    fields = {str(getattr(marker, "schema", marker)): marker for marker in energy_section.schema.schema}

    invalid = asyncio.run(
        flow.async_step_settings(
            _settings_submission(
                flow,
                input_sections={
                    INPUT_STEP_ENERGY: {
                        CONF_AMBER_IMPORT_PRICE: "input_number.import_price",
                        CONF_AMBER_EXPORT_PRICE: "sensor.export_price",
                        CONF_PV_FORECAST: "sensor.pv_forecast",
                        CONF_BASELINE_LOAD_FORECAST: "sensor.baseline_load",
                        CONF_BATTERY_SOC: "sensor.battery_soc",
                    }
                },
            )
        )
    )

    assert fields[CONF_AMBER_IMPORT_PRICE].description["suggested_value"] == "sensor.import_price"
    assert invalid["errors"]["base"] == "invalid_entity_domain"


def test_central_settings_reject_cross_section_actuator_collisions() -> None:
    entry = SimpleNamespace(entry_id="entry-current", data={}, options={}, subentries={})
    flow = OptionsFlow(entry)
    flow.hass = _valid_hass()
    flow.hass.config_entries = SimpleNamespace(async_entries=lambda domain: [entry])
    submission = _settings_submission(
        flow,
        input_sections={
            INPUT_STEP_CLIMATE: {
                CONF_DAIKIN_CLIMATE: "climate.daikin",
                CONF_CLIMATE_ZONES: ["switch.shared_charger"],
                CONF_CLIMATE_TARGET_LOW: "input_number.climate_low",
                CONF_CLIMATE_TARGET_HIGH: "input_number.climate_high",
            },
            INPUT_STEP_EV: {
                CONF_EV_CHARGER: "switch.shared_charger",
                CONF_EV_SOC: "sensor.ev_soc",
                CONF_EV_CHARGING: "binary_sensor.ev_charging",
                CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.ev_target",
            },
        },
    )

    result = asyncio.run(flow.async_step_settings(submission))

    assert result["type"] == "form"
    assert result["errors"] == {"base": "household_actuator_in_use"}


def test_central_ai_settings_normalize_and_clear_task_configuration() -> None:
    entry = SimpleNamespace(
        entry_id="entry-current",
        data={
            CONF_INSTANCE_NAME: "Energy Planner",
            CONF_AI_TASK_ENTITY: "ai_task.old",
            CONF_AI_ADVISOR_SERVICE: "ai_task.generate_data",
        },
        options={},
        subentries={},
    )
    updates: list[dict[str, Any]] = []
    flow = OptionsFlow(entry)
    flow.hass = _valid_hass()
    flow.hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [entry],
        async_update_entry=lambda entry_arg, **changes: updates.append(changes),
    )
    ai_section = next(
        validator
        for marker, validator in flow._settings_schema().schema.items()
        if str(getattr(marker, "schema", marker)) == INPUT_STEP_AI
    )
    ai_task_marker = next(
        marker for marker in ai_section.schema.schema if str(getattr(marker, "schema", marker)) == CONF_AI_TASK_ENTITY
    )
    assert ai_task_marker.description["suggested_value"] == "ai_task.old"

    result = asyncio.run(
        flow.async_step_settings(
            _settings_submission(
                flow,
                input_sections={INPUT_STEP_AI: {CONF_AI_TASK_ENTITY: " ai_task.extended_openai_ai_task "}},
            )
        )
    )
    assert result["type"] == "create_entry"
    assert updates[-1]["data"][CONF_AI_TASK_ENTITY] == "ai_task.extended_openai_ai_task"
    assert CONF_AI_ADVISOR_SERVICE not in updates[-1]["data"]

    clear_entry = SimpleNamespace(
        entry_id="entry-current",
        data=updates[-1]["data"],
        options=result["data"],
        subentries={},
    )
    clear_flow = OptionsFlow(clear_entry)
    clear_flow.hass = _valid_hass()
    clear_flow.hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [clear_entry],
        async_update_entry=lambda entry_arg, **changes: updates.append(changes),
    )
    asyncio.run(
        clear_flow.async_step_settings(
            _settings_submission(
                clear_flow,
                input_sections={INPUT_STEP_AI: {}},
            )
        )
    )
    assert CONF_AI_TASK_ENTITY not in updates[-1]["data"]
    assert CONF_AI_ADVISOR_SERVICE not in updates[-1]["data"]


def test_consolidated_settings_sections_are_required_collapsible_groups() -> None:
    flow = OptionsFlow(SimpleNamespace(data={}, options={}))
    schema = flow._settings_schema()
    fields = {str(getattr(marker, "schema", marker)): marker for marker in schema.schema}

    for step_id in (
        INPUT_STEP_ENERGY,
        INPUT_STEP_CLIMATE,
        INPUT_STEP_ENPHASE,
        INPUT_STEP_AI,
        INPUT_STEP_EV,
    ):
        assert isinstance(fields[step_id], vol.Required)
        assert schema.schema[fields[step_id]].options["collapsed"] is True


def test_ai_subentry_normalizes_task_and_ignores_legacy_agent_selection() -> None:
    assert _normalize_ai_config(
        {
            CONF_AI_TASK_ENTITY: " ai_task.extended_openai_ai_task ",
            "ai_agent_id": " conversation.extended_openai_conversation ",
        }
    ) == {
        CONF_AI_TASK_ENTITY: "ai_task.extended_openai_ai_task",
    }
    assert _normalize_ai_config({CONF_AI_TASK_ENTITY: " ", "ai_agent_id": " "}) == {}


def test_legacy_subentry_data_groups_into_consolidated_buttons() -> None:
    entry = SimpleNamespace(
        subentries={
            "optimizer": SimpleNamespace(subentry_type="optimizer", data={"haeo_optimize_service": "haeo.optimize"}),
            "prices": SimpleNamespace(
                subentry_type="prices",
                data={
                    CONF_AMBER_IMPORT_PRICE: "sensor.import_price",
                    CONF_AMBER_EXPORT_PRICE: "sensor.export_price",
                },
            ),
            "forecasts": SimpleNamespace(
                subentry_type="forecasts",
                data={
                    CONF_PV_FORECAST: "sensor.pv_forecast",
                    CONF_BASELINE_LOAD_FORECAST: "sensor.baseline_load",
                    CONF_BATTERY_SOC: "sensor.battery_soc",
                },
            ),
            "energy": SimpleNamespace(subentry_type="energy", data={CONF_WEATHER: "weather.home"}),
            "climate": SimpleNamespace(
                subentry_type="climate",
                data={CONF_PERSON_ENTITIES: ["person.james", "person.cath"]},
            ),
            "enphase": SimpleNamespace(
                subentry_type="enphase",
                data={
                    "enphase_arbitrage_profile": "Savings",
                    CONF_ENPHASE_PROFILE_CONTROL_SERVICE: "select.select_option",
                    "ai_advisor_service": "ai_task.generate_data",
                },
            ),
            "advisor": SimpleNamespace(
                subentry_type="advisor",
                data={
                    "ai_advisor_service": "ai_task.generate_data",
                    CONF_AI_TASK_ENTITY: "ai_task.extended_openai_ai_task",
                },
            ),
        },
    )

    grouped = grouped_subentry_data(entry)

    assert grouped["energy"] == {
        CONF_AMBER_IMPORT_PRICE: "sensor.import_price",
        CONF_AMBER_EXPORT_PRICE: "sensor.export_price",
        CONF_PV_FORECAST: "sensor.pv_forecast",
        CONF_BASELINE_LOAD_FORECAST: "sensor.baseline_load",
        CONF_BATTERY_SOC: "sensor.battery_soc",
    }
    assert grouped["climate"] == {CONF_WEATHER: "weather.home"}
    assert grouped["presence"] == {CONF_PERSON_ENTITIES: ["person.james", "person.cath"]}
    assert grouped["enphase"] == {
        CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
        CONF_ENPHASE_PROFILE_CONTROL_SERVICE: "select.select_option",
        CONF_ENPHASE_SELF_CONSUMPTION_PROFILE: "Self-Consumption",
        CONF_ENPHASE_FULL_BACKUP_PROFILE: "Full Backup",
    }
    assert grouped["ai"] == {CONF_AI_TASK_ENTITY: "ai_task.extended_openai_ai_task"}


def test_legacy_load_subentry_maps_only_measured_sensor() -> None:
    measured = SimpleNamespace(
        subentries={
            "forecasts": SimpleNamespace(
                subentry_type="forecasts",
                data={
                    "baseline_load_forecast_entity": "sensor.prediction",
                    "baseline_load_observed_entity": "sensor.whole_home_power",
                },
            )
        }
    )
    forecast_only = SimpleNamespace(
        subentries={
            "forecasts": SimpleNamespace(
                subentry_type="forecasts",
                data={"baseline_load_forecast_entity": "sensor.prediction"},
            )
        }
    )

    assert grouped_subentry_data(measured)["energy"][CONF_HOUSEHOLD_LOAD] == "sensor.whole_home_power"
    assert "household_load_entity" not in grouped_subentry_data(forecast_only).get("energy", {})


def test_migration_moves_all_subentry_settings_into_main_entry() -> None:
    hass = SimpleNamespace(config_entries=FakeConfigEntries())
    entry = SimpleNamespace(
        data={CONF_INSTANCE_NAME: "Energy Planner"},
        subentries={
            "energy": SimpleNamespace(
                subentry_id="energy",
                subentry_type="energy",
                data={CONF_WEATHER: "weather.home"},
            ),
        },
    )

    assert async_migrate_subentries_to_entry_data(hass, entry) is True

    assert hass.config_entries.entry_updates == [
        (
            entry,
            {
                "data": {
                    CONF_INSTANCE_NAME: "Energy Planner",
                    CONF_WEATHER: "weather.home",
                }
            },
        )
    ]
    assert hass.config_entries.removed == ["energy"]


def test_migration_removes_retired_config_from_entry_without_subentries() -> None:
    hass = SimpleNamespace(config_entries=FakeConfigEntries())
    entry = SimpleNamespace(
        data={
            CONF_INSTANCE_NAME: "Energy Planner",
            "haeo_optimize_service": "haeo.optimize",
            "haeo_config_entry_id": "optimizer-entry",
            "haeo_entry_id": "legacy-optimizer-entry",
        },
        subentries={},
    )

    assert async_migrate_subentries_to_entry_data(hass, entry) is True
    assert hass.config_entries.entry_updates == [(entry, {"data": {CONF_INSTANCE_NAME: "Energy Planner"}})]


def test_validate_config_accepts_compatible_units() -> None:
    hass = FakeHass(
        _valid_hass().states.entity_ids,
        _valid_hass().services.services,
        {
            "sensor.import_price": {"unit_of_measurement": "AUD/kWh"},
            "sensor.export_price": {"unit_of_measurement": "c/kWh"},
            "sensor.pv_forecast": {"unit_of_measurement": "W"},
            "sensor.baseline_load": {"unit_of_measurement": "kW"},
            "sensor.battery_soc": {"unit_of_measurement": "%"},
        },
    )

    assert _validate_config(hass, _valid_input()) == {}


def test_validate_config_accepts_solcast_energy_units_for_pv_forecast() -> None:
    hass = FakeHass(
        _valid_hass().states.entity_ids,
        _valid_hass().services.services,
        {
            "sensor.pv_forecast": {"unit_of_measurement": "kWh", "device_class": "energy"},
        },
    )

    assert _validate_config(hass, _valid_input()) == {}


def test_validate_config_accepts_optional_carbon_intensity_sensor() -> None:
    hass = FakeHass(
        _valid_hass().states.entity_ids | {"sensor.carbon_intensity"},
        _valid_hass().services.services,
        {"sensor.carbon_intensity": {"unit_of_measurement": "gCO₂/kWh"}},
    )

    assert (
        _validate_config(
            hass,
            _valid_input({CONF_CARBON_INTENSITY_FORECAST: "sensor.carbon_intensity"}),
        )
        == {}
    )


def test_validate_config_rejects_invalid_carbon_intensity_unit() -> None:
    hass = FakeHass(
        _valid_hass().states.entity_ids | {"sensor.carbon_intensity"},
        _valid_hass().services.services,
        {"sensor.carbon_intensity": {"unit_of_measurement": "kW"}},
    )

    errors = _validate_config(
        hass,
        _valid_input({CONF_CARBON_INTENSITY_FORECAST: "sensor.carbon_intensity"}),
    )

    assert errors[CONF_CARBON_INTENSITY_FORECAST] == "invalid_unit"


def test_validate_config_rejects_incompatible_sensor_unit() -> None:
    hass = FakeHass(
        _valid_hass().states.entity_ids,
        _valid_hass().services.services,
        {"sensor.battery_soc": {"unit_of_measurement": "kWh"}},
    )

    errors = _validate_config(hass, _valid_input())

    assert errors[CONF_BATTERY_SOC] == "invalid_unit"


def test_validate_config_rejects_wrong_entity_domain() -> None:
    errors = _validate_config(
        _valid_hass(),
        _valid_input({CONF_AMBER_IMPORT_PRICE: "input_number.import_price"}),
    )

    assert errors[CONF_AMBER_IMPORT_PRICE] == "invalid_entity_domain"


def test_validate_config_accepts_zone_climate_entity() -> None:
    hass = _valid_hass()
    hass.states.entity_ids.add("climate.zone_temperature")

    errors = _validate_config(
        hass,
        _valid_input({CONF_CLIMATE_ZONES: ["climate.zone_temperature"]}),
    )

    assert CONF_CLIMATE_ZONES not in errors


def test_legacy_ai_service_does_not_block_configuration() -> None:
    data = _valid_input({CONF_AI_ADVISOR_SERVICE: "obsolete.service"})
    assert _validate_config(_valid_hass(), data) == {}


def test_validate_config_rejects_invalid_or_missing_entities() -> None:
    invalid = _validate_config(_valid_hass(), _valid_input({CONF_AMBER_IMPORT_PRICE: "not an entity"}))
    missing = _validate_config(_valid_hass(), _valid_input({CONF_AMBER_IMPORT_PRICE: "sensor.missing"}))

    assert invalid[CONF_AMBER_IMPORT_PRICE] == "invalid_entity_id"
    assert missing[CONF_AMBER_IMPORT_PRICE] == "entity_not_found"


def test_validate_config_ignores_units_for_fields_without_unit_rules() -> None:
    hass = FakeHass(
        {"person.james"},
        set(),
        {"person.james": {"unit_of_measurement": "kWh"}},
    )

    assert _validate_config(hass, {CONF_PERSON_ENTITIES: "person.james"}) == {}


def test_entity_values_and_ready_by_helpers_handle_edge_cases() -> None:
    assert _entity_values(None) == []
    assert _entity_values("sensor.one, sensor.two") == ["sensor.one", "sensor.two"]
    assert _entity_values(["sensor.one", "", 7]) == ["sensor.one", "7"]
    assert _entity_values(7) == []
    assert _ready_by_valid("07:30:15") is True
    assert _ready_by_valid("07") is False
    assert _ready_by_valid("aa:bb") is False


def test_validate_options_accepts_default_policy_values() -> None:
    assert _validate_options(dict(DEFAULT_OPTIONS)) == {}


@pytest.mark.parametrize("value", [None, -1, 1441, float("nan"), float("inf")])
def test_validate_options_rejects_invalid_household_load_outage_grace(
    value: object,
) -> None:
    errors = _validate_options({**DEFAULT_OPTIONS, CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES: value})

    assert errors[CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES] == ("invalid_load_outage_grace")


@pytest.mark.parametrize("value", [0, 30, 360, 720, 1440])
def test_validate_options_accepts_extended_load_fallback(value):
    assert _validate_options({**DEFAULT_OPTIONS, CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES: value}) == {}


def test_default_options_require_intentional_active_mode_enablement() -> None:
    assert DEFAULT_OPTIONS["planner_enabled"] is False
    assert DEFAULT_OPTIONS["dry_run"] is True
    assert DEFAULT_OPTIONS[CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED] is True
    assert DEFAULT_OPTIONS[CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY] is False


def test_validate_options_rejects_invalid_default_ready_by() -> None:
    errors = _validate_options({**DEFAULT_OPTIONS, CONF_DEFAULT_READY_BY: "24:90"})

    assert errors[CONF_DEFAULT_READY_BY] == "invalid_ready_by"


def test_validate_options_rejects_invalid_ev_earliest_start() -> None:
    errors = _validate_options({**DEFAULT_OPTIONS, CONF_EV_EARLIEST_START: "25:00"})

    assert errors[CONF_EV_EARLIEST_START] == "invalid_ready_by"


def test_validate_options_rejects_invalid_priority_weights() -> None:
    errors = _validate_options({
        **DEFAULT_OPTIONS,
        CONF_PRIORITY_WEIGHTS: "cost,comfort,cost,battery_reserve,solar_self_consumption,carbon",
    })
    assert errors["base"] == "invalid_priority_weights"


def _strings() -> dict[str, Any]:
    path = Path(__file__).parents[1] / "custom_components" / "ha_energy_planner" / "strings.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("enable_keep_on", [False, True])
def test_options_flow_validates_ev_mapping_with_submitted_keep_on(enable_keep_on: bool) -> None:
    sensors = {
        CONF_EV_SOC: "sensor.ev_soc",
        CONF_EV_CHARGING: "binary_sensor.ev_charging",
        CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.ev_target",
    }
    switch = {CONF_EV_CHARGER: "switch.shared_charger"}
    entry = SimpleNamespace(
        entry_id="entry-current",
        data={**sensors, **switch},
        options={CONF_EV_KEEP_CHARGER_ON: not enable_keep_on},
        subentries={},
    )
    flow = OptionsFlow(entry)
    flow.hass = _valid_hass()
    flow.hass.states.entity_ids.update({"button.ev_start", "button.ev_stop"})
    manager = SimpleNamespace(async_entries=lambda domain: [entry], async_update_entry=Mock())
    flow.hass.config_entries = manager
    submission = _settings_submission(
        flow,
        input_sections={INPUT_STEP_EV: {**sensors, **switch}},
        policy_overrides={INPUT_STEP_EV: {CONF_EV_KEEP_CHARGER_ON: enable_keep_on}},
    )
    result = asyncio.run(flow.async_step_settings(submission))
    assert result["type"] == "create_entry"
    assert result["data"][CONF_EV_KEEP_CHARGER_ON] is enable_keep_on
    manager.async_update_entry.assert_not_called()
    assert {key: value for key, value in entry.data.items() if key.startswith("ev_")} == {
        **sensors, **switch
    }


def test_ev_policy_rejects_invalid_thresholds_and_unfunded_emergency():
    for change in ({"ev_readiness_buffer_minutes": float("nan")}, {"ev_charging_strategy": "wrong"},
                   {"ev_price_policy": "wrong"}, {"ev_price_policy": "departure_priority",
                    "ev_price_limit_enabled": True, "ev_emergency_price": 0, "ev_emergency_budget": 0}):
        assert "invalid_ev_policy" in _validate_options({**DEFAULT_OPTIONS, **change}).values()


def test_ev_power_mapping_requires_supported_capability_and_feedback():
    from homeassistant.core import State

    state = State("number.limit", "6", {"unit_of_measurement": "kW", "min": 1, "max": 6, "step": 1})
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _: state),
                           config_entries=SimpleNamespace(async_entries=lambda _: []))
    entry = SimpleNamespace(entry_id="entry", data={}, subentries={}, options={})
    errors = _validate_subentry_config(hass, entry, {"ev_power_limit_entity": "number.limit"},
                                      options={"ev_limit_min": 1, "ev_limit_max": 6})
    assert errors["ev_power_limit_entity"] == "invalid_ev_policy"


def test_ev_power_mapping_accepts_valid_capability_and_feedback():
    from homeassistant.core import State

    state = State("number.limit", "6", {"unit_of_measurement": "kW", "min": 1, "max": 6, "step": 1})
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _: state),
                           config_entries=SimpleNamespace(async_entries=lambda _: []))
    entry = SimpleNamespace(entry_id="entry", data={}, subentries={}, options={})
    errors = _validate_subentry_config(
        hass, entry, {"ev_power_limit_entity": "number.limit", "ev_power_entity": "sensor.power"},
                                      options={"ev_limit_min": 1, "ev_limit_max": 6})
    assert "ev_power_limit_entity" not in errors


def test_review_watt_limit_settings_accept_typical_ev_charging_power():
    assert config_flow_module._option_selector("ev_limit_max")(7400) == 7400
    assert config_flow_module._option_selector("ev_limit_min")(1400) == 1400


@pytest.mark.parametrize("value", [None, -1, 0, 31, float("nan"), "bad"])
def test_load_recovery_max_age_rejects_invalid_values(value):
    errors = _validate_options({**DEFAULT_OPTIONS, "load_recovery_max_age_minutes": value})
    assert errors["load_recovery_max_age_minutes"] == "invalid_load_recovery_age"


@pytest.mark.parametrize("minutes", [1, 10, 15, 30])
def test_load_recovery_max_age_accepts_supported_sources(minutes):
    assert _validate_options({**DEFAULT_OPTIONS, "load_recovery_max_age_minutes": minutes}) == {}


@pytest.mark.parametrize("primary_key", [CONF_EV_CHARGER, CONF_EV_SMART_CHARGING, None])
def test_combined_data_retires_all_separate_controls_without_promoting_them(primary_key) -> None:
    controls = {
        CONF_EV_CHARGER_START: "switch.old_start",
        CONF_EV_CHARGER_STOP: "switch.old_stop",
        CONF_EV_SMART_CHARGING_START: "button.old_start",
        CONF_EV_SMART_CHARGING_STOP: "button.old_stop",
    }
    data = {**controls, CONF_INSTANCE_NAME: "Charger"}
    if primary_key:
        data[primary_key] = "switch.charger"
    entry = SimpleNamespace(data=data, subentries={"ev": SimpleNamespace(data=controls)})
    combined = combined_entry_data(entry)
    assert not set(controls).intersection(combined)
    assert combined.get(CONF_EV_CHARGER) == ("switch.charger" if primary_key else None)
    assert entry.data == data  # Pure reads leave the persisted migration to setup.


@pytest.mark.parametrize("domain", ["button", "input_button"])
def test_validate_config_rejects_momentary_primary_charger_control(domain) -> None:
    hass = _valid_hass()
    entity = f"{domain}.charger"
    hass.states.entity_ids.add(entity)
    assert _validate_config(hass, {CONF_EV_CHARGER: entity})[CONF_EV_CHARGER] == "invalid_entity_domain"


@pytest.mark.parametrize(("base", "maximum"), [(0, 0), (0, 360), (90, 180), (120, 240), (240, 240), (360, 360)])
def test_preconditioning_preserves_saved_leads_when_switching_views(base, maximum):
    entry = SimpleNamespace(data={}, options={
        CONF_HVAC_PRECONDITION_LEAD_MINUTES: base, CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES: maximum,
    })
    flow = OptionsFlow(entry)
    flow.hass = SimpleNamespace(config_entries=SimpleNamespace())
    form = _settings_submission(flow)
    assert form[INPUT_STEP_CLIMATE][config_flow_module.PRECONDITION_TIMING] == ("off" if base == 0 else "adaptive")
    result = asyncio.run(flow.async_step_settings(form))
    assert result["type"] == "create_entry"
    assert result["data"][CONF_HVAC_PRECONDITION_LEAD_MINUTES] == base
    assert result["data"][CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES] == maximum


def test_turning_preconditioning_back_on_restores_a_valid_lead():
    flow = OptionsFlow(SimpleNamespace(data={}, options={
        CONF_HVAC_PRECONDITION_LEAD_MINUTES: 0, CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES: 0,
    }))
    flow.hass = SimpleNamespace(config_entries=SimpleNamespace())
    result = asyncio.run(flow.async_step_settings({INPUT_STEP_CLIMATE: {
        config_flow_module.PRECONDITION_TIMING: "fixed", CONF_HVAC_PRECONDITION_LEAD_MINUTES: 0,
    }}))
    assert result["data"][CONF_HVAC_PRECONDITION_LEAD_MINUTES] == 90
    assert result["data"][CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES] == 90


@pytest.mark.parametrize(("base", "maximum"), [
    (240, 180), (360, 240), (-5, 180), (90, -5), (361, 361), (90, 361),
    (float("nan"), 240), (240, float("nan")), (float("inf"), 360), (90, float("inf")),
    (float("-inf"), 180), (None, 180), (90, "invalid"),
])
def test_preconditioning_lead_backend_rejects_invalid_form_submissions(base, maximum):
    assert _validate_options({
        **DEFAULT_OPTIONS, CONF_HVAC_PRECONDITION_LEAD_MINUTES: base,
        CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES: maximum,
    })[CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES] == "invalid_precondition_lead"


@pytest.mark.parametrize("field", [CONF_HVAC_PRECONDITION_LEAD_MINUTES, CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES])
@pytest.mark.parametrize("value", [-5, 365])
def test_preconditioning_lead_selectors_reject_out_of_range_values(field, value):
    with pytest.raises(vol.Invalid):
        config_flow_module._option_selector(field)(value)


@pytest.mark.parametrize("sources,expected", [
    (["sensor.pv_forecast", "sensor.pv_tomorrow"], None),
    (["sensor.pv_forecast", "sensor.pv_forecast"], "invalid_pv_forecast_sources"),
    (["sensor.pv_forecast", "sensor.pv_tomorrow", "sensor.extra"], "invalid_pv_forecast_sources"),
])
def test_pv_forecast_sources_keep_order_and_reject_ambiguous_lists(sources, expected):
    flow = OptionsFlow(SimpleNamespace(data={}, options={}))
    flow.hass = _valid_hass()
    flow.hass.states.entity_ids.add("sensor.pv_tomorrow")
    flow.hass.config_entries = FakeConfigEntries()
    submission = {INPUT_STEP_ENERGY: {config_flow_module.PV_FORECAST_SOURCES: sources}}
    result = asyncio.run(flow.async_step_settings(submission))
    if expected:
        assert result["errors"] == {"base": expected}
        assert not flow.hass.config_entries.entry_updates
    else:
        updated = flow.hass.config_entries.entry_updates[-1][1]["data"]
        assert updated == {CONF_PV_FORECAST: sources[0], CONF_PV_FORECAST_SECONDARY: sources[1]}


def test_select_profile_discovers_only_unique_standard_roles():
    entry = SimpleNamespace(data={}, options={})
    flow = OptionsFlow(entry)
    profile = "select.profile"
    flow.hass = FakeHass({profile}, set(), {profile: {
        "options": ["ai_optimization", "Self-Consumption", "self_consumption", "full_backup"],
    }})
    flow.hass.config_entries = FakeConfigEntries()
    section_data = {CONF_ENPHASE_PROFILE: profile}
    result = asyncio.run(flow.async_step_settings({INPUT_STEP_ENPHASE: section_data}))
    assert result["errors"] == {"base": "invalid_enphase_profile_role"}
    assert not flow.hass.config_entries.entry_updates
    enphase = next(group for marker, group in result["data_schema"].schema.items()
                   if marker.schema == INPUT_STEP_ENPHASE)
    selectors = {marker.schema: selector for marker, selector in enphase.schema.schema.items()}
    choices = selectors[CONF_ENPHASE_SELF_CONSUMPTION_PROFILE].config["options"]
    assert choices == ["ai_optimization", "Self-Consumption", "self_consumption", "full_backup"]
    section_data[CONF_ENPHASE_SELF_CONSUMPTION_PROFILE] = "full_backup"
    result = asyncio.run(flow.async_step_settings({INPUT_STEP_ENPHASE: section_data}))
    assert result["errors"] == {"base": "duplicate_enphase_profile_roles"}
    section_data[CONF_ENPHASE_SELF_CONSUMPTION_PROFILE] = "self_consumption"
    result = asyncio.run(flow.async_step_settings({INPUT_STEP_ENPHASE: section_data}))
    assert result["type"] == "create_entry"
    data = flow.hass.config_entries.entry_updates[-1][1]["data"]
    assert data[CONF_ENPHASE_AI_PROFILE] == "ai_optimization"
    assert data[CONF_ENPHASE_FULL_BACKUP_PROFILE] == "full_backup"
    assert data[CONF_ENPHASE_SELF_CONSUMPTION_PROFILE] == "self_consumption"


def test_enphase_mapping_rejects_malformed_native_option_list():
    flow = OptionsFlow(SimpleNamespace(data={}, options={}))
    profile = "select.profile"
    flow.hass = FakeHass({profile}, set(), {profile: {
        "options": ["ai_optimization", None, "full_backup"],
    }})
    result = asyncio.run(flow.async_step_settings({INPUT_STEP_ENPHASE: {CONF_ENPHASE_PROFILE: profile}}))
    assert result["errors"] == {"base": "enphase_profile_options_unavailable"}


def test_enphase_remap_rejects_a_label_that_cannot_resolve_to_an_exact_native_option():
    roles, error = config_flow_module._resolve_enphase_remap(
        [" Custom ", "Self-Consumption", "Full Backup"], {}, {CONF_ENPHASE_AI_PROFILE: " Custom "},
    )
    assert roles[CONF_ENPHASE_AI_PROFILE] == " Custom "
    assert error == "invalid_enphase_profile_role"


def test_one_ai_task_provider_can_author_schedules_and_explain():
    provider = "ai_task.planner"
    flow = OptionsFlow(SimpleNamespace(data={}, options={}))
    flow.hass = FakeHass({provider}, set())
    flow.hass.config_entries = FakeConfigEntries()
    result = asyncio.run(flow.async_step_settings({INPUT_STEP_AI: {
        CONF_AI_TASK_ENTITY: provider, CONF_DECISION_SOURCE: "ai",
    }}))
    assert result["type"] == "create_entry"
    assert result["data"][CONF_AI_PLANNING_PROVIDER] == provider
    entry = SimpleNamespace(data={CONF_AI_TASK_ENTITY: provider}, options=result["data"])
    form = _settings_submission(OptionsFlow(entry))
    assert CONF_AI_PLANNING_PROVIDER not in form[INPUT_STEP_AI]


@pytest.mark.parametrize("external_ready_by", [False, True])
def test_dedicated_vehicle_edit_preserves_actuator_and_existing_deadline(external_ready_by):
    entry = SimpleNamespace(
        data={CONF_EV_CHARGER: "switch.charger"}, options={CONF_DEFAULT_READY_BY: "06:30"},
    )
    if external_ready_by:
        entry.data[CONF_EV_SMART_CHARGING_READY_BY] = "input_datetime.vehicle_deadline"
    flow = OptionsFlow(entry)
    flow.hass = _valid_hass()
    flow.hass.config_entries = FakeConfigEntries()
    result = asyncio.run(flow.async_step_dedicated_vehicle())
    fields = {marker.schema for marker in result["data_schema"].schema}
    assert (CONF_DEFAULT_READY_BY in fields) is not external_ready_by
    result = asyncio.run(flow.async_step_dedicated_vehicle({
        CONF_EV_SOC: "sensor.ev_soc", CONF_DEFAULT_READY_BY: "99:02",
    }))
    assert result["errors"] == {
        CONF_DEFAULT_READY_BY: "invalid_ready_by", CONF_EV_SMART_CHARGING_TARGET_SOC: "ev_planning_sensor_required",
    }
    result = asyncio.run(flow.async_step_dedicated_vehicle({
        CONF_EV_SOC: "sensor.ev_soc", CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.ev_target",
        "advanced": {CONF_EV_SOC_PER_KWH: 1.5},
    }))
    assert result["type"] == "create_entry"
    assert result["data"][CONF_DEFAULT_READY_BY] == "06:30"
    assert result["data"][CONF_EV_SOC_PER_KWH] == 1.5
    assert flow.hass.config_entries.entry_updates[-1][1]["data"][CONF_EV_CHARGER] == "switch.charger"
    entry.data = flow.hass.config_entries.entry_updates[-1][1]["data"]
    assert asyncio.run(flow.async_step_dedicated_vehicle({}))["type"] == "create_entry"
    assert CONF_EV_SOC not in flow.hass.config_entries.entry_updates[-1][1]["data"]


def test_independent_zone_choice_requires_verified_room_configuration():
    flow = OptionsFlow(SimpleNamespace(data={}, options={}))
    flow.hass = SimpleNamespace(config_entries=FakeConfigEntries())
    result = asyncio.run(flow.async_step_settings({
        INPUT_STEP_CLIMATE: {config_flow_module.ZONE_CONTROL_MODE: "independent"},
    }))
    assert result["errors"] == {"base": "configure_independent_rooms"}


def test_existing_independent_room_topology_survives_settings_save():
    zones = ["switch.main", "switch.bed", "climate.main", "climate.bed"]
    topology = {
        "pairs": {"switch.main": "climate.main", "switch.bed": "climate.bed"},
        "safe_open_sets": [["switch.main", "switch.bed"]],
    }
    entry = SimpleNamespace(data={CONF_CLIMATE_ZONES: zones, "hvac_zone_control": topology}, options={})
    flow = OptionsFlow(entry)
    flow.hass = FakeHass(set(zones), set())
    flow.hass.config_entries = FakeConfigEntries()
    result = asyncio.run(flow.async_step_settings({INPUT_STEP_CLIMATE: {
        config_flow_module.ZONE_CONTROL_MODE: "independent", CONF_CLIMATE_ZONES: zones,
    }}))
    assert result["type"] == "create_entry"
    assert not flow.hass.config_entries.entry_updates
    assert entry.data["hvac_zone_control"] == topology


def test_settings_save_keeps_automated_ready_by_and_room_edits_made_in_other_forms():
    entry = SimpleNamespace(data={}, options={CONF_DEFAULT_READY_BY: "07:00"})
    flow = OptionsFlow(entry)
    flow.hass = SimpleNamespace(config_entries=FakeConfigEntries())
    room_mapping = {"climate.room": {"temperature": "sensor.room"}}
    entry.data.update({"hvac_zone_mappings": room_mapping, CONF_CLIMATE_ZONES: ["climate.room"]})
    entry.options[CONF_DEFAULT_READY_BY] = "05:30"
    result = asyncio.run(flow.async_step_settings({INPUT_STEP_EV: {CONF_EV_EARLIEST_START: "01:00"}}))
    assert result["type"] == "create_entry"
    assert result["data"][CONF_DEFAULT_READY_BY] == "05:30"
    assert not flow.hass.config_entries.entry_updates
    assert entry.data["hvac_zone_mappings"] == room_mapping


def test_tracked_vehicles_do_not_expose_a_dedicated_vehicle_editor():
    flow = OptionsFlow(SimpleNamespace(data={"ev_vehicles": []}, options={}))
    assert asyncio.run(flow.async_step_dedicated_vehicle())["reason"] == "no_dedicated_vehicle"


def test_rooms_menu_is_available_when_a_zone_is_configured():
    flow = OptionsFlow(SimpleNamespace(data={CONF_CLIMATE_ZONES: ["switch.room"]}, options={}))
    assert asyncio.run(flow.async_step_rooms())["step_id"] == "rooms"
    menu = asyncio.run(flow.async_step_init())["menu_options"]
    assert "rooms" in menu
    assert "dedicated_vehicle" in menu


def test_saving_empty_room_rows_does_not_create_a_room_mapping():
    room = "climate.room"
    flow = OptionsFlow(SimpleNamespace(data={CONF_CLIMATE_ZONES: [room]}, options={}))
    flow.hass = _valid_hass()
    flow.hass.config_entries = FakeConfigEntries()
    assert asyncio.run(flow.async_step_rooms({room: {}}))["type"] == "create_entry"
    assert not flow.hass.config_entries.entry_updates


@pytest.mark.parametrize("unit", [None, "W", "kW", "A", "unknown"])
def test_saved_power_limit_only_shows_phase_inputs_for_amp_controls(unit):
    limit = "number.charger_limit"
    flow = OptionsFlow(SimpleNamespace(data={"ev_power_limit_entity": limit}, options={}))
    state = FakeHass({limit} if unit else set(), set(), {limit: {"unit_of_measurement": unit}})
    flow.hass = state
    schema = flow._settings_schema()
    ev = next(group for marker, group in schema.schema.items() if marker.schema == INPUT_STEP_EV)
    assert ("ev_phases" in {marker.schema for marker in ev.schema.schema}) is (unit == "A")


def test_advanced_settings_preserve_older_subentry_mappings_when_disabled():
    tariff = {CONF_AMBER_IMPORT_PRICE: "sensor.import_price"}
    subentry = SimpleNamespace(subentry_id="prices", subentry_type="energy", data=tariff)
    entry = SimpleNamespace(data={}, options={}, subentries={"prices": subentry})
    flow = OptionsFlow(entry)
    flow.hass = FakeHass(set(tariff.values()), set())
    flow.hass.config_entries = FakeConfigEntries()
    result = asyncio.run(flow.async_step_advanced({}))
    assert result["type"] == "create_entry"
    assert flow.hass.config_entries.removed == ["prices"]
    assert flow.hass.config_entries.entry_updates[-1][1]["data"] == tariff


def test_room_settings_preserve_new_unrelated_mapping_and_reject_topology_conflicts():
    entry = SimpleNamespace(data={CONF_CLIMATE_ZONES: ["climate.room"]}, options={})
    flow = OptionsFlow(entry)
    flow.hass = _valid_hass()
    flow.hass.config_entries = FakeConfigEntries()
    asyncio.run(flow.async_step_rooms())
    entry.data[CONF_AMBER_IMPORT_PRICE] = "sensor.new_tariff"
    result = asyncio.run(flow.async_step_rooms({"climate.room": {"humidity": "sensor.room_humidity"}}))
    assert result["type"] == "create_entry"
    assert flow.hass.config_entries.entry_updates[-1][1]["data"][CONF_AMBER_IMPORT_PRICE] == "sensor.new_tariff"
    asyncio.run(flow.async_step_rooms())
    entry.data[CONF_CLIMATE_ZONES] = ["climate.replacement"]
    assert asyncio.run(flow.async_step_rooms({"climate.room": {}}))["reason"] == "room_configuration_changed"


def test_room_settings_preserve_existing_unavailable_temperature_and_hidden_humidity_ceiling():
    room = "climate.room"
    topic = "hvac_zone_mappings"
    temperature = {"temperature": "sensor.temporarily_unavailable"}
    entry = SimpleNamespace(data={CONF_CLIMATE_ZONES: [room], topic: {
        room: {**temperature, "humidity": "sensor.humidity", "maximum_humidity": 65},
    }}, options={})
    flow = OptionsFlow(entry)
    flow.hass = _valid_hass()
    flow.hass.config_entries = FakeConfigEntries()
    row = {**temperature, "presence": "binary_sensor.room_presence"}
    assert asyncio.run(flow.async_step_rooms({room: row}))["type"] == "create_entry"
    entry.data = flow.hass.config_entries.entry_updates[-1][1]["data"]
    assert entry.data[topic] == {room: {**row, "maximum_humidity": 65}}
    assert asyncio.run(flow.async_step_rooms())["step_id"] == "rooms"
    assert asyncio.run(flow.async_step_rooms({room: row}))["type"] == "create_entry"
    assert flow.hass.config_entries.entry_updates[-1][1]["data"][topic] == {room: row}


@pytest.mark.parametrize("duplicate", [False, True])
def test_rooms_can_replace_an_actuator_without_discarding_paired_tuning(monkeypatch, duplicate):
    old, replacement, bedroom = "switch.old", "switch.replacement", "switch.bedroom"
    main, bedroom_thermostat = "climate.main", "climate.bedroom"
    original_zones = [old, bedroom, main, bedroom_thermostat]
    changed_zones = [replacement, bedroom, main, bedroom_thermostat]
    offset = "cooling_equipment_offset_c"
    old_evidence = {offset: -1, "temperature": "sensor.main", "humidity": "sensor.humidity", "maximum_humidity": 65}
    mappings = {old: old_evidence, bedroom_thermostat: {offset: -0.5}}
    entry = SimpleNamespace(data={
        CONF_CLIMATE_ZONES: original_zones, "hvac_zone_mappings": mappings,
        "hvac_zone_control": {"pairs": {old: main, bedroom: bedroom_thermostat}, "safe_open_sets": [[old, bedroom]]},
    }, options={})
    if duplicate:
        entry.data[CONF_EV_CHARGER] = replacement
    flow = OptionsFlow(entry)
    flow.hass = FakeHass(set(changed_zones), set())
    flow.hass.config_entries = FakeConfigEntries()
    monkeypatch.setattr(config_flow_module, "read_topology", lambda *_: {"supported": True})
    form = asyncio.run(flow.async_step_rooms({CONF_CLIMATE_ZONES: changed_zones}))
    assert form["errors"] == {"base": "review_room_layout"}
    assert not flow.hass.config_entries.entry_updates
    fields = {marker.schema: group for marker, group in form["data_schema"].schema.items()}
    assert old not in fields and replacement in fields
    marker = next(marker for marker in fields[main].schema.schema if marker.schema == offset)
    assert marker.description["suggested_value"] == -1
    temperature = next(marker for marker in fields[main].schema.schema if marker.schema == "temperature")
    assert temperature.description["suggested_value"] == "sensor.main"
    if not duplicate:
        incomplete = asyncio.run(flow.async_step_rooms({CONF_CLIMATE_ZONES: changed_zones}))
        assert incomplete["errors"] == {"base": "review_room_layout"}
        assert not flow.hass.config_entries.entry_updates
    result = asyncio.run(flow.async_step_rooms({
        CONF_CLIMATE_ZONES: changed_zones, replacement: {"thermostat": main}, main: old_evidence,
        bedroom: {"thermostat": bedroom_thermostat, offset: -0.5}, bedroom_thermostat: {},
        "safe_open_sets": [[replacement, bedroom]],
    }))
    if duplicate:
        assert result["errors"] == {"base": "household_actuator_in_use"}
        assert not flow.hass.config_entries.entry_updates
        return
    assert result["type"] == "create_entry"
    stored = flow.hass.config_entries.entry_updates[-1][1]["data"]
    assert stored[CONF_CLIMATE_ZONES] == changed_zones
    assert stored["hvac_zone_mappings"] == {
        main: old_evidence, bedroom_thermostat: {offset: -0.5},
    }


def test_room_evidence_follows_retained_switch_when_replacing_its_thermostat():
    actuator, previous = "switch.room", "climate.old"
    mappings = {previous: {"temperature": "sensor.room", "low": "input_number.room_low"}}
    result = config_flow_module._relocate_room_mappings(mappings, {actuator: previous}, [actuator, "climate.new"])
    assert result[actuator] == mappings[previous]
    assert actuator not in mappings


@pytest.mark.parametrize("explicit_mode", [False, True])
def test_settings_recheck_independent_room_support_when_replacing_the_shared_head(monkeypatch, explicit_mode):
    old, replacement = "climate.old_head", "climate.replacement_head"
    zones = ["switch.main", "switch.bed", "climate.main", "climate.bed"]
    entry = SimpleNamespace(data={CONF_DAIKIN_CLIMATE: old, CONF_CLIMATE_ZONES: zones, "hvac_zone_control": {
        "pairs": {"switch.main": "climate.main", "switch.bed": "climate.bed"},
        "safe_open_sets": [["switch.main", "switch.bed"]],
    }}, options={})
    flow = OptionsFlow(entry)
    flow.hass = FakeHass(set(zones) | {old, replacement}, set())
    flow.hass.config_entries = FakeConfigEntries()
    monkeypatch.setattr(config_flow_module, "read_topology", lambda *_: {"supported": False})
    proposed = {CONF_DAIKIN_CLIMATE: replacement}
    if explicit_mode:
        proposed[config_flow_module.ZONE_CONTROL_MODE] = "independent"
    result = asyncio.run(flow.async_step_settings({INPUT_STEP_CLIMATE: proposed}))
    assert result["errors"] == {"base": "configure_independent_rooms"}
    assert not flow.hass.config_entries.entry_updates


def test_rooms_do_not_clear_required_synchronised_climate_targets():
    room = "climate.room"
    entry = SimpleNamespace(data={
        CONF_CLIMATE_ZONES: [room], "hvac_zone_control": {"enabled": False},
    }, options={"hvac_precondition_configured_zones_only": True})
    flow = OptionsFlow(entry)
    flow.hass = _valid_hass()
    flow.hass.config_entries = FakeConfigEntries()
    assert asyncio.run(flow.async_step_rooms({CONF_CLIMATE_ZONES: []}))["errors"] == {"base": "review_room_layout"}
    result = asyncio.run(flow.async_step_rooms({CONF_CLIMATE_ZONES: []}))
    assert result["errors"] == {"base": "zone_only_preconditioning_requires_climate_zone"}
    assert not flow.hass.config_entries.entry_updates


def test_synchronised_rooms_can_replace_hardware_without_clearing_other_room_mappings():
    old, replacement, retained = "climate.old", "climate.replacement", "climate.retained"
    room_evidence = {"temperature": "sensor.retained"}
    entry = SimpleNamespace(data={
        CONF_CLIMATE_ZONES: [old, retained],
        "hvac_zone_mappings": {old: {"temperature": "sensor.old"}, retained: room_evidence},
    }, options={"hvac_precondition_configured_zones_only": True})
    flow = OptionsFlow(entry)
    flow.hass = FakeHass({old, replacement, retained}, set())
    flow.hass.config_entries = FakeConfigEntries()
    zones = [replacement, retained]
    result = asyncio.run(flow.async_step_rooms({CONF_CLIMATE_ZONES: zones}))
    assert result["errors"] == {"base": "review_room_mappings"}
    result = asyncio.run(flow.async_step_rooms({CONF_CLIMATE_ZONES: zones, replacement: {}, retained: room_evidence}))
    assert result["type"] == "create_entry"
    assert flow.hass.config_entries.entry_updates[-1][1]["data"] == {
        CONF_CLIMATE_ZONES: zones, "hvac_zone_mappings": {retained: room_evidence},
    }


def test_advanced_settings_promote_measured_load_from_a_disabled_legacy_subentry():
    from custom_components.ha_energy_planner.const import CONF_BASELINE_LOAD_OBSERVED

    subentry = SimpleNamespace(
        subentry_id="legacy-load", subentry_type="energy",
        data={CONF_BASELINE_LOAD_OBSERVED: "sensor.measured_load"},
    )
    entry = SimpleNamespace(data={}, options={}, subentries={"legacy-load": subentry})
    flow = OptionsFlow(entry)
    flow.hass = SimpleNamespace(config_entries=FakeConfigEntries())
    assert asyncio.run(flow.async_step_advanced({}))["type"] == "create_entry"
    assert flow.hass.config_entries.removed == ["legacy-load"]
    assert flow.hass.config_entries.entry_updates[-1][1]["data"] == {CONF_HOUSEHOLD_LOAD: "sensor.measured_load"}


def test_saving_unchanged_secondary_only_pv_preserves_its_role():
    entry = SimpleNamespace(data={CONF_PV_FORECAST_SECONDARY: "sensor.pv_forecast"}, options={})
    flow = OptionsFlow(entry)
    flow.hass = _valid_hass()
    flow.hass.config_entries = FakeConfigEntries()
    result = asyncio.run(flow.async_step_settings({
        INPUT_STEP_ENERGY: {config_flow_module.PV_FORECAST_SOURCES: ["sensor.pv_forecast"]},
    }))
    assert result["type"] == "create_entry"
    assert not flow.hass.config_entries.entry_updates
    assert flow._data == {CONF_PV_FORECAST_SECONDARY: "sensor.pv_forecast"}


@pytest.mark.parametrize("extra", ["cost", "unknown"])
def test_priority_order_rejects_extra_tokens(extra):
    options = {**DEFAULT_OPTIONS, CONF_PRIORITY_WEIGHTS: f"{DEFAULT_OPTIONS[CONF_PRIORITY_WEIGHTS]},{extra}"}
    assert _validate_options(options)["base"] == "invalid_priority_weights"


def test_preconditioning_off_preserves_custom_lead_on_resume():
    entry = SimpleNamespace(data={}, options={
        CONF_HVAC_PRECONDITION_LEAD_MINUTES: 210, CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES: 300,
    })
    flow = OptionsFlow(entry)
    flow.hass = SimpleNamespace(config_entries=FakeConfigEntries())
    result = asyncio.run(flow.async_step_settings({
        INPUT_STEP_CLIMATE: {config_flow_module.PRECONDITION_TIMING: "off"},
    }))
    assert result["data"][CONF_HVAC_PRECONDITION_LEAD_MINUTES] == 0
    entry.options = result["data"]
    flow = OptionsFlow(entry)
    flow.hass = SimpleNamespace(config_entries=FakeConfigEntries())
    result = asyncio.run(flow.async_step_settings({
        INPUT_STEP_CLIMATE: {config_flow_module.PRECONDITION_TIMING: "adaptive"},
    }))
    assert result["data"][CONF_HVAC_PRECONDITION_LEAD_MINUTES] == 210
    assert result["data"][CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES] == 300


def test_separate_ai_provider_equal_to_explain_stays_explicit():
    provider = "ai_task.shared"
    entry = SimpleNamespace(data={CONF_AI_TASK_ENTITY: provider}, options={
        CONF_DECISION_SOURCE: "ai", CONF_AI_PLANNING_PROVIDER: provider,
    })
    flow = OptionsFlow(entry)
    flow.hass = FakeHass({provider, "ai_task.replacement"}, set())
    flow.hass.config_entries = FakeConfigEntries()
    submission = _settings_submission(flow)[INPUT_STEP_AI]
    assert submission[CONF_AI_PLANNING_PROVIDER] == provider
    submission[CONF_AI_TASK_ENTITY] = "ai_task.replacement"
    result = asyncio.run(flow.async_step_settings({INPUT_STEP_AI: submission}))
    assert result["data"][CONF_AI_PLANNING_PROVIDER] == provider


@pytest.mark.parametrize("advanced", [False, True])
def test_complete_settings_form_keeps_equivalent_numeric_representations(advanced):
    from custom_components.ha_energy_planner.coordinator import _decision_options
    from custom_components.ha_energy_planner.preflight import production_evidence_fingerprint

    original = {CONF_AI_TASK_ENTITY: "ai_task.original"}
    options = {**DEFAULT_OPTIONS, CONF_DECISION_SOURCE: "ai", CONF_AI_PLANNING_PROVIDER: "ai_task.schedule"}
    flow = OptionsFlow(SimpleNamespace(data=original, options=options))
    flow.hass = FakeHass({"ai_task.original", "ai_task.schedule", "ai_task.replacement"}, set())
    flow.hass.config_entries = FakeConfigEntries()
    submission = _settings_submission(flow, advanced=advanced)
    if advanced:
        submission[INPUT_STEP_CLIMATE][CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES] = 240.0
        result = asyncio.run(flow.async_step_advanced(submission))
    else:
        submission[INPUT_STEP_AI][CONF_AI_TASK_ENTITY] = "ai_task.replacement"
        result = asyncio.run(flow.async_step_settings(submission))
    assert result["type"] == "create_entry"
    assert json.dumps(_decision_options(options), sort_keys=True) == json.dumps(
        _decision_options(result["data"]), sort_keys=True,
    )
    if not advanced:
        saved = flow.hass.config_entries.entry_updates[-1][1]["data"]
        assert production_evidence_fingerprint(original, options) == production_evidence_fingerprint(
            saved, result["data"],
        )


def test_new_amp_limit_does_not_save_until_electrical_configuration_is_confirmed():
    from homeassistant.core import State

    charger = "number.current_limit"
    data = {CONF_EV_CHARGING: "binary_sensor.ev_charging", "ev_power_entity": "sensor.ev_power",
            "ev_power_limit_entity": "number.power_limit"}
    entry = SimpleNamespace(data=data, options={"ev_limit_min": 6, "ev_limit_max": 16})
    flow = OptionsFlow(entry)
    states = {
        charger: State(charger, "10", {"min": 6, "max": 16, "step": 1, "unit_of_measurement": "A"}),
        data["ev_power_limit_entity"]: State("number.power_limit", "6", {"unit_of_measurement": "kW"}),
        data[CONF_EV_CHARGING]: State("binary_sensor.ev_charging", "off"),
        data["ev_power_entity"]: State("sensor.ev_power", "0", {"unit_of_measurement": "W"}),
    }
    flow.hass = SimpleNamespace(states=SimpleNamespace(get=states.get), config_entries=FakeConfigEntries())
    settings = asyncio.run(flow.async_step_settings({INPUT_STEP_EV: {**data, "ev_power_limit_entity": charger}}))
    assert settings["step_id"] == "ev_amperage"
    assert not flow.hass.config_entries.entry_updates
    assert all(field.default is vol.UNDEFINED for field in settings["data_schema"].schema)
    invalid = asyncio.run(flow.async_step_ev_amperage({"ev_voltage": 250, "ev_phases": 2}))
    assert invalid["errors"] == {"base": "invalid_ev_electrical_settings"}
    assert invalid["step_id"] == "ev_amperage"
    assert not flow.hass.config_entries.entry_updates
    saved = asyncio.run(flow.async_step_ev_amperage({"ev_voltage": 250, "ev_phases": 3}))
    assert saved["type"] == "create_entry"
    assert saved["data"]["ev_phases"] == 3
    assert flow.hass.config_entries.entry_updates[-1][1]["data"]["ev_power_limit_entity"] == charger


def test_saved_charger_limit_rejects_bounds_outside_the_device_range():
    from homeassistant.core import State

    charger = "number.current_limit"
    flow = OptionsFlow(SimpleNamespace(data={"ev_power_limit_entity": charger}, options={}))
    state = State(charger, "10", {"min": 6, "max": 16, "step": 1, "unit_of_measurement": "A"})
    flow.hass = SimpleNamespace(states=SimpleNamespace(get=lambda _: state), config_entries=FakeConfigEntries())
    result = asyncio.run(flow.async_step_settings({INPUT_STEP_EV: {
        "ev_power_limit_entity": charger, "ev_limit_min": 18, "ev_limit_max": 20,
    }}))
    assert result["errors"] == {"base": "invalid_ev_policy"}
    assert not flow.hass.config_entries.entry_updates


def test_amp_confirmation_without_a_pending_mapping_aborts():
    flow = OptionsFlow(SimpleNamespace(data={}, options={}))
    assert asyncio.run(flow.async_step_ev_amperage())["reason"] == "charger_limit_edit_expired"


def test_verified_room_layout_is_dormant_until_enabled_and_preserved_when_suspended(monkeypatch):
    from custom_components.ha_energy_planner.zone_control import topology

    main, bed = "switch.main", "switch.bed"
    main_thermostat, bed_thermostat = "climate.main", "climate.bed"
    zones = [main, bed, main_thermostat, bed_thermostat]
    entry = SimpleNamespace(data={CONF_CLIMATE_ZONES: zones}, options={})
    manager = FakeConfigEntries()

    def flow_for_entry():
        flow = OptionsFlow(entry)
        flow.hass = FakeHass(set(zones), set())
        flow.hass.config_entries = manager
        return flow

    verified = False

    def read_layout(_hass, data):
        assert data["hvac_zone_control"]["enabled"] is True
        return topology(data) if verified else {"supported": False}

    monkeypatch.setattr(config_flow_module, "read_topology", read_layout)
    room_edit = {
        main: {"thermostat": main_thermostat, "cooling_equipment_offset_c": -1},
        bed: {"thermostat": bed_thermostat}, "safe_open_sets": [[main, bed]],
    }
    assert asyncio.run(flow_for_entry().async_step_rooms(room_edit))["errors"] == {
        "base": "invalid_climate_configuration",
    }
    verified = True
    assert asyncio.run(flow_for_entry().async_step_rooms(room_edit))["type"] == "create_entry"
    entry.data = manager.entry_updates[-1][1]["data"]
    assert topology(entry.data)["reason"] == "independent_control_disabled"
    for mode in ("independent", "shared"):
        result = asyncio.run(flow_for_entry().async_step_settings({
            INPUT_STEP_CLIMATE: {CONF_CLIMATE_ZONES: zones, config_flow_module.ZONE_CONTROL_MODE: mode},
        }))
        assert result["type"] == "create_entry"
        entry.data = manager.entry_updates[-1][1]["data"]
        entry.options = result["data"]
        assert topology(entry.data)["supported"] is (mode == "independent")
        assert entry.data["hvac_zone_control"]["pairs"] == {main: main_thermostat, bed: bed_thermostat}
        assert entry.data["hvac_zone_mappings"][main]["cooling_equipment_offset_c"] == -1
    verified = False
    result = asyncio.run(flow_for_entry().async_step_settings({
        INPUT_STEP_CLIMATE: {CONF_CLIMATE_ZONES: zones, config_flow_module.ZONE_CONTROL_MODE: "independent"},
    }))
    assert result["errors"] == {"base": "configure_independent_rooms"}


def test_advanced_enphase_profile_roles_reject_unavailable_options_and_allow_resolution():
    from custom_components.ha_energy_planner.discovery import CapabilityDiscovery
    from custom_components.ha_energy_planner.inputs import _profile_name

    profile = "select.profile"
    entry = SimpleNamespace(data={
        CONF_ENPHASE_PROFILE: profile,
        CONF_ENPHASE_AI_PROFILE: "ai_optimization",
        CONF_ENPHASE_SELF_CONSUMPTION_PROFILE: "",
        CONF_ENPHASE_FULL_BACKUP_PROFILE: "full_backup",
    }, options={})
    flow = OptionsFlow(entry)
    attributes = {"options": ["ai_optimization", "self_consumption", "Self-Consumption", "full_backup"]}
    flow.hass = FakeHass({profile}, {("select", "select_option")}, {profile: attributes})
    flow.hass.states.get = lambda _: FakeState("ai_optimization", attributes)
    flow.hass.config_entries = FakeConfigEntries()
    assert _profile_name(entry.data, CONF_ENPHASE_SELF_CONSUMPTION_PROFILE, "Self-Consumption") == "Self-Consumption"
    discovery = CapabilityDiscovery(flow.hass, entry.data)
    assert discovery.inspect().enphase.issues == []
    submission = _settings_submission(flow, advanced=True)[INPUT_STEP_ENPHASE]
    submission[CONF_ENPHASE_SELF_CONSUMPTION_PROFILE] = "unavailable_role"
    assert asyncio.run(flow.async_step_advanced({INPUT_STEP_ENPHASE: submission}))["errors"] == {
        "base": "invalid_enphase_profile_role",
    }
    submission[CONF_ENPHASE_SELF_CONSUMPTION_PROFILE] = "self_consumption"
    result = asyncio.run(flow.async_step_advanced({INPUT_STEP_ENPHASE: submission}))
    assert result["type"] == "create_entry"
    stored = flow.hass.config_entries.entry_updates[-1][1]["data"]
    assert CapabilityDiscovery(flow.hass, stored).inspect().enphase.issues == []


@pytest.mark.parametrize("offers_default", [False, True])
def test_clearing_a_legacy_enphase_role_requires_an_offered_default(offers_default):
    profile = "select.profile"
    entry = SimpleNamespace(data={
        CONF_ENPHASE_PROFILE: profile, CONF_ENPHASE_AI_PROFILE: "ai_optimization",
    }, options={})
    offered = ["ai_optimization", "Self-Consumption", "Full Backup"]
    if offers_default:
        offered.append("AI Optimisation")
    flow = OptionsFlow(entry)
    flow.hass = FakeHass({profile}, set(), {profile: {"options": offered}})
    flow.hass.config_entries = FakeConfigEntries()
    result = asyncio.run(flow.async_step_advanced({INPUT_STEP_ENPHASE: {CONF_ENPHASE_AI_PROFILE: ""}}))
    if offers_default:
        assert result["type"] == "create_entry"
        assert flow.hass.config_entries.entry_updates[-1][1]["data"][CONF_ENPHASE_AI_PROFILE] == "AI Optimisation"
    else:
        assert result["errors"] == {"base": "invalid_enphase_profile_role"}
        assert not flow.hass.config_entries.entry_updates


def test_dedicated_vehicle_can_supply_a_lower_verified_charging_rate():
    from custom_components.ha_energy_planner.const import CONF_DEDICATED_EV_CHARGE_RATE_KW
    from custom_components.ha_energy_planner.coordinator import EnergyPlannerCoordinator

    entry = SimpleNamespace(data={}, options={CONF_EV_CHARGE_RATE_KW: 11, CONF_EV_SOC_PER_KWH: 15})
    flow = OptionsFlow(entry)
    flow.hass = _valid_hass()
    flow.hass.config_entries = FakeConfigEntries()
    invalid = asyncio.run(flow.async_step_dedicated_vehicle({CONF_EV_CHARGE_RATE_KW: 0}))
    assert invalid["errors"] == {"base": "invalid_vehicle_settings"}
    result = asyncio.run(flow.async_step_dedicated_vehicle({CONF_EV_CHARGE_RATE_KW: 7}))
    assert result["data"][CONF_DEDICATED_EV_CHARGE_RATE_KW] == 7
    assert result["data"][CONF_EV_CHARGE_RATE_KW] == 11
    assert result["data"][CONF_EV_SOC_PER_KWH] == 15
    entry.options = result["data"]
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.entry = entry
    coordinator.ready_by = "07:00"
    assert coordinator.planner_options[CONF_EV_CHARGE_RATE_KW] == 7
    assert coordinator.options[CONF_EV_CHARGE_RATE_KW] == 11
    reopened = OptionsFlow(entry)
    reopened.hass = flow.hass
    result = asyncio.run(reopened.async_step_dedicated_vehicle({}))
    assert CONF_DEDICATED_EV_CHARGE_RATE_KW not in result["data"]


@pytest.mark.parametrize("replacement", [None, "switch.shared_charger", "input_boolean.charger"])
@pytest.mark.parametrize("canonical_present", [False, True])
def test_legacy_charger_alias_is_editable_without_resurrecting_or_duplicating_it(replacement, canonical_present):
    legacy = "switch.shared_charger"
    feedback = "binary_sensor.ev_charging"
    entry = SimpleNamespace(data={CONF_EV_SMART_CHARGING: legacy, CONF_EV_CHARGING: feedback}, options={})
    if canonical_present:
        entry.data[CONF_EV_CHARGER] = legacy
    flow = OptionsFlow(entry)
    flow.hass = FakeHass({legacy, feedback, "input_boolean.charger"}, set())
    flow.hass.config_entries = FakeConfigEntries()
    flow.hass.config_entries.async_entries = lambda _: [entry]
    submission = _settings_submission(flow)[INPUT_STEP_EV]
    assert submission[CONF_EV_CHARGER] == legacy
    if replacement is None:
        submission.pop(CONF_EV_CHARGER)
    else:
        submission[CONF_EV_CHARGER] = replacement
    assert asyncio.run(flow.async_step_settings({INPUT_STEP_EV: submission}))["type"] == "create_entry"
    if replacement == legacy:
        assert not flow.hass.config_entries.entry_updates
    else:
        updated = flow.hass.config_entries.entry_updates[-1][1]["data"]
        assert CONF_EV_SMART_CHARGING not in updated
        assert updated.get(CONF_EV_CHARGER) == replacement


def test_shared_charger_edit_preserves_inactive_dedicated_vehicle_mappings():
    from custom_components.ha_energy_planner.const import CONF_EV_CONNECTED
    from custom_components.ha_energy_planner.vehicles import VEHICLES

    previous, replacement = "switch.shared_charger", "input_boolean.charger"
    feedback, connected = "binary_sensor.ev_charging", "binary_sensor.ev_connected"
    dedicated_mappings = {
        CONF_EV_SOC: "sensor.retired_soc",
        CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.retired_target",
        CONF_EV_SMART_CHARGING_READY_BY: "sensor.retired_ready_by",
    }
    entry = SimpleNamespace(data={
        VEHICLES: [], CONF_EV_CHARGER: previous, CONF_EV_CHARGING: feedback,
        CONF_EV_CONNECTED: connected, **dedicated_mappings,
    }, options={})
    flow = OptionsFlow(entry)
    flow.hass = FakeHass({previous, replacement, feedback, connected}, set())
    flow.hass.config_entries = FakeConfigEntries()
    flow.hass.config_entries.async_entries = lambda _: [entry]
    submission = _settings_submission(flow)[INPUT_STEP_EV]
    submission[CONF_EV_CHARGER] = replacement

    result = asyncio.run(flow.async_step_settings({INPUT_STEP_EV: submission}))

    assert result["type"] == "create_entry"
    updated = flow.hass.config_entries.entry_updates[-1][1]["data"]
    assert updated[CONF_EV_CHARGER] == replacement
    assert {key: updated[key] for key in dedicated_mappings} == dedicated_mappings


@pytest.mark.parametrize("also_map_actuator", [False, True])
def test_room_save_keeps_explicit_enable_and_existing_offset_location(monkeypatch, also_map_actuator):
    main, bed = "switch.main", "switch.bed"
    thermostat, bed_thermostat = "climate.main", "climate.bed"
    topology = {"pairs": {main: thermostat, bed: bed_thermostat}, "safe_open_sets": [[main, bed]], "enabled": True}
    data = {
        CONF_CLIMATE_ZONES: [main, bed, thermostat, bed_thermostat],
        "hvac_zone_control": topology,
        "hvac_zone_mappings": {thermostat: {"temperature": "sensor.room", "cooling_equipment_offset_c": -1}},
    }
    if also_map_actuator:
        data["hvac_zone_mappings"][main] = {"temperature": "sensor.room"}
    flow = OptionsFlow(SimpleNamespace(data=data, options={}))
    flow.hass = FakeHass({"sensor.room"}, set(), {"sensor.room": {"unit_of_measurement": "°C"}})
    flow.hass.config_entries = FakeConfigEntries()
    monkeypatch.setattr(config_flow_module, "read_topology", lambda *_: {"supported": False})
    form = asyncio.run(flow.async_step_rooms())
    fields = {marker.schema: group for marker, group in form["data_schema"].schema.items()}
    offset = next(marker for marker in fields[main].schema.schema if marker.schema == "cooling_equipment_offset_c")
    assert offset.description["suggested_value"] == -1
    result = asyncio.run(flow.async_step_rooms({
        main: {"thermostat": thermostat, "cooling_equipment_offset_c": -1.0,
               **({"temperature": "sensor.room"} if also_map_actuator else {})},
        bed: {"thermostat": bed_thermostat},
        thermostat: {"temperature": "sensor.room"},
        "safe_open_sets": [[main, bed]],
    }))
    assert result["type"] == "create_entry"
    assert not flow.hass.config_entries.entry_updates


def test_enphase_remap_retains_valid_override_and_rejects_duplicate_changed_roles():
    old, new = "input_select.previous_profile", "select.replacement_profile"
    entry = SimpleNamespace(data={
        CONF_ENPHASE_PROFILE: old,
        CONF_ENPHASE_PROFILE_CONTROL_SERVICE: "input_select.select_option",
        CONF_ENPHASE_SELF_CONSUMPTION_PROFILE: "vendor_discharge",
    }, options={})
    flow = OptionsFlow(entry)
    flow.hass = FakeHass({old, new}, set(), {
        new: {"options": ["ai_optimization", "vendor_discharge", "full_backup"]},
    })
    flow.hass.config_entries = FakeConfigEntries()
    untouched = asyncio.run(flow.async_step_settings({INPUT_STEP_ENPHASE: {CONF_ENPHASE_PROFILE: old}}))
    assert untouched["type"] == "create_entry"
    assert not flow.hass.config_entries.entry_updates
    result = asyncio.run(flow.async_step_settings({INPUT_STEP_ENPHASE: {CONF_ENPHASE_PROFILE: new}}))
    assert result["type"] == "create_entry"
    entry.data = flow.hass.config_entries.entry_updates[-1][1]["data"]
    assert entry.data[CONF_ENPHASE_SELF_CONSUMPTION_PROFILE] == "vendor_discharge"
    assert CONF_ENPHASE_PROFILE_CONTROL_SERVICE not in entry.data
    reopened = OptionsFlow(entry)
    reopened.hass = flow.hass
    advanced = {CONF_ENPHASE_FULL_BACKUP_PROFILE: "vendor_discharge"}
    assert asyncio.run(reopened.async_step_advanced({INPUT_STEP_ENPHASE: advanced}))["errors"] == {
        "base": "duplicate_enphase_profile_roles",
    }


def test_clearing_the_enphase_profile_removes_only_its_actuator_service(monkeypatch):
    from homeassistant.helpers import entity_registry

    profile = "input_select.legacy_profile"
    export = "select.export_limit"
    entry = SimpleNamespace(data={
        CONF_ENPHASE_PROFILE: profile,
        CONF_ENPHASE_PROFILE_CONTROL_SERVICE: "input_select.select_option",
        CONF_ENPHASE_EXPORT_LIMIT_ENTITY: export,
    }, options={})
    flow = OptionsFlow(entry)
    flow.hass = FakeHass({profile, export}, set())
    flow.hass.config_entries = FakeConfigEntries()
    registry = {export: SimpleNamespace(
        platform="enphase_ev", domain="select", config_entry_id="site", unique_id="site_export_limit", device_id=None,
    )}
    monkeypatch.setattr(entity_registry, "async_get", lambda _: SimpleNamespace(async_get=registry.get))
    submission = _settings_submission(flow)[INPUT_STEP_ENPHASE]
    submission.pop(CONF_ENPHASE_PROFILE)

    assert asyncio.run(flow.async_step_settings({INPUT_STEP_ENPHASE: submission}))["type"] == "create_entry"
    saved = flow.hass.config_entries.entry_updates[-1][1]["data"]
    assert saved == {CONF_ENPHASE_EXPORT_LIMIT_ENTITY: export}


def test_battery_efficiency_requires_a_battery_mapping():
    key = "battery_round_trip_efficiency_percent"
    flow = OptionsFlow(SimpleNamespace(data={}, options={key: 85}))
    advanced = flow._settings_schema(advanced=True)
    section = next(group for marker, group in advanced.schema.items() if marker.schema == INPUT_STEP_ENERGY)
    assert key not in {marker.schema for marker in section.schema.schema}


@pytest.mark.parametrize("value", [-1, .5, 61, None, "invalid"])
def test_update_frequency_requires_whole_minutes(value):
    errors = _validate_options({**DEFAULT_OPTIONS, "update_interval_minutes": value})
    assert errors["update_interval_minutes"] == "invalid_update_interval"
    for valid in (0, 1, 5, 15, 60):
        assert "update_interval_minutes" not in _validate_options({**DEFAULT_OPTIONS, "update_interval_minutes": valid})


def test_advanced_battery_permissions_and_normal_inverter_rating():
    flow = OptionsFlow(SimpleNamespace(data={"battery_soc_entity": "sensor.soc"}, options={}))
    flow.hass = FakeHass(set(), set())
    for advanced in (False, True):
        schema = flow._settings_schema(advanced=advanced)
        energy = next(group for marker, group in schema.schema.items() if marker.schema == INPUT_STEP_ENERGY)
        fields = {marker.schema: field for marker, field in energy.schema.schema.items()}
        for key in ("battery_discharge_enabled", "battery_charge_enabled", "battery_preserve_enabled",
                    "grid_import_headroom_percent"):
            assert (key in fields) is advanced
        if not advanced:
            assert fields["battery_max_discharge_kw"].config["step"] == .001
            assert fields["battery_max_discharge_kw"](7.68) == 7.68
