"""Tests for coordinator helper behavior."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import OrderedDict
from contextlib import asynccontextmanager, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from enum import IntEnum, StrEnum
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import CoreState
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import entity_registry
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from custom_components.ha_energy_planner import advice_runtime as advice_runtime_module
from custom_components.ha_energy_planner import coordinator as coordinator_module
from custom_components.ha_energy_planner import notifications as notifications_module
from custom_components.ha_energy_planner import startup_recovery as startup_recovery_module
from custom_components.ha_energy_planner.ai_advisor import AIAdviceResult
from custom_components.ha_energy_planner.const import (
    CONF_AI_ENABLED,
    CONF_AI_TASK_ENTITY,
    CONF_AMBER_EXPORT_PRICE,
    CONF_AMBER_IMPORT_PRICE,
    CONF_CLIMATE_CHANGE_FROM_SCHEDULER,
    CONF_CLIMATE_CONTROL_ENABLED,
    CONF_CLIMATE_MANUAL_OVERRIDE,
    CONF_CLIMATE_ZONES,
    CONF_DAIKIN_CLIMATE,
    CONF_DEFAULT_READY_BY,
    CONF_DRY_RUN,
    CONF_ENPHASE_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
    CONF_ENPHASE_PROFILE,
    CONF_EV_CHARGER,
    CONF_EV_CHARGING,
    CONF_EV_CONNECTED,
    CONF_EV_CONTROL_ENABLED,
    CONF_EV_KEEP_CHARGER_ON,
    CONF_EV_SMART_CHARGING_READY_BY,
    CONF_EV_SMART_CHARGING_TARGET_SOC,
    CONF_EV_SOC,
    CONF_HOUSEHOLD_LOAD,
    CONF_HVAC_IRRADIANCE,
    CONF_HVAC_IRRADIANCE_FORECAST,
    CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY,
    CONF_PLANNER_ENABLED,
    CONF_PLANNING_INTERVAL_MINUTES,
    CONF_PRICE_FRESHNESS_MINUTES,
    CONF_PV_FORECAST,
    HVAC_DRY_RELEASE_DURING_OFF_START,
    HVAC_DRY_ZONE_TARGETS_ABSENT,
)
from custom_components.ha_energy_planner.coordinator import (
    EnergyPlannerCoordinator,
    _active_control_not_ready_reason,
    _ai_advice_notification_message,
    _bounded_reason,
    _consume_expected_ev_start_feedback,
    _coupled_zone_entity_ids_match,
    _decision_input_fingerprint,
    _decision_input_groups,
    _ev_start_feedback_is_expected,
    _event_reports_ev_charging_started,
    _expired_manual_hvac_state,
    _hvac_control_from_ownership,
    _is_manual_hvac_change,
    _is_manual_hvac_zone_change,
    _is_manual_override_helper_change,
    _is_material_state_change,
    _is_pending_main_hvac_manual_change,
    _is_planner_owned_control_feedback,
    _latest_ai_plan_fingerprint,
    _latest_ai_service_call_at,
    _matches_pending_main_hvac_feedback,
    _matches_pending_zone_hvac_feedback,
    _material_plan_fingerprint,
    _normalize_hourly_forecast,
    _overrides_from_store,
    _parse_datetime_or_none,
    _pending_zone_hvac_manual_change_entity_id,
    _PlanExecution,
    _seconds_until_next_interval_boundary,
    _snapshot_action_load_forecasts,
    _snapshot_actions,
    _startup_auto_recovery_prerequisites,
    _startup_auto_recovery_successful_runs,
    _startup_auto_recovery_validation_ready,
    _unexpired_overrides,
    _updated_load_forecast_training_attempted,
    _updated_load_source_outage,
    _weather_forecast_from_response,
)
from custom_components.ha_energy_planner.ev_adapter import EVChargerAdapter, EVCommandResult
from custom_components.ha_energy_planner.executor import Executor
from custom_components.ha_energy_planner.hvac_adapter import DaikinHVACAdapter
from custom_components.ha_energy_planner.hvac_cycle import HvacModeFeedback, record_cycle
from custom_components.ha_energy_planner.models import (
    ActionAsset,
    ActionKind,
    AIEvidence,
    DecisionContext,
    DecisionSlot,
    EnergyPlan,
    InputHealth,
    OccupancyState,
    OutcomeResult,
    Override,
    PlanAction,
    PlannerMode,
)
from custom_components.ha_energy_planner.preflight import production_evidence_fingerprint


def test_hourly_weather_response_normalizes_naive_sydney_datetimes_across_dst() -> None:
    response = {
        "weather.home": {
            "forecast": [
                {"datetime": "2026-10-04T01:00:00", "temperature": 12},
                {"datetime": "2026-10-04T03:00:00", "temperature": 14},
            ]
        }
    }

    extracted = _weather_forecast_from_response(response, "weather.home")
    normalized = _normalize_hourly_forecast(
        extracted,
        timezone="Australia/Sydney",
    )

    assert normalized[0]["datetime"] == "2026-10-03T15:00:00+00:00"
    assert normalized[1]["datetime"] == "2026-10-03T16:00:00+00:00"


def test_load_source_outage_retains_start_until_numeric_recovery() -> None:
    now = datetime(2026, 8, 25, tzinfo=UTC)
    states: dict[str, Any] = {
        "sensor.house": SimpleNamespace(
            state="unknown",
            attributes={"unit_of_measurement": "kW"},
            last_changed=now - timedelta(minutes=2),
        )
    }
    hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    entry_data = {CONF_HOUSEHOLD_LOAD: "sensor.house"}

    first = _updated_load_source_outage(hass, entry_data, {}, now=now)
    states["sensor.house"] = SimpleNamespace(
        state="unavailable",
        attributes={"unit_of_measurement": "kW"},
        last_changed=now + timedelta(minutes=5),
    )
    retained = _updated_load_source_outage(
        hass,
        entry_data,
        first,
        now=now + timedelta(minutes=5),
    )
    states["sensor.house"] = SimpleNamespace(
        state="bad",
        attributes={"unit_of_measurement": "kW"},
        last_changed=now + timedelta(minutes=6),
    )
    still_retained = _updated_load_source_outage(
        hass,
        entry_data,
        retained,
        now=now + timedelta(minutes=6),
    )
    states["sensor.house"] = SimpleNamespace(
        state="unknown",
        attributes={"unit_of_measurement": "kW"},
        last_changed=now + timedelta(minutes=6, seconds=30),
    )
    still_ineligible = _updated_load_source_outage(
        hass,
        entry_data,
        still_retained,
        now=now + timedelta(minutes=6, seconds=30),
    )
    states["sensor.house"] = SimpleNamespace(
        state="1.5",
        attributes={"unit_of_measurement": "kW"},
        last_changed=now + timedelta(minutes=7),
    )

    assert retained["started_at"] == first["started_at"]
    assert still_retained["started_at"] == first["started_at"]
    assert still_retained["fallback_eligible"] is False
    assert still_ineligible["fallback_eligible"] is False
    recovering = _updated_load_source_outage(
        hass,
        entry_data,
        still_retained,
        now=now + timedelta(minutes=7),
    )
    assert recovering == {}
    states["sensor.house"].last_changed = now + timedelta(minutes=8)
    assert (
        _updated_load_source_outage(
            hass,
            entry_data,
            recovering,
            now=now + timedelta(minutes=8),
        )
        == {}
    )


def test_load_source_outage_handles_missing_and_malformed_persisted_evidence() -> None:
    now = datetime(2026, 8, 25, tzinfo=UTC)
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _entity_id: None))

    assert _updated_load_source_outage(hass, {}, {}, now=now) == {}
    missing = _updated_load_source_outage(
        hass,
        {CONF_HOUSEHOLD_LOAD: "sensor.house"},
        {},
        now=now,
    )
    malformed = _updated_load_source_outage(
        hass,
        {CONF_HOUSEHOLD_LOAD: "sensor.house"},
        {"entity_id": "sensor.house", "started_at": "invalid"},
        now=now + timedelta(minutes=1),
    )

    assert missing["started_at"] == now.isoformat()
    assert missing["last_observed_state"] == "missing"
    assert missing["fallback_eligible"] is False
    assert malformed["malformed"] is True
    assert malformed["started_at"] == (now + timedelta(minutes=1)).isoformat()


def test_coordinator_persists_load_source_outage_through_store_contract() -> None:
    save_outage = AsyncMock()
    coordinator = SimpleNamespace(
        store=SimpleNamespace(
            data={},
            async_save_load_source_outage=save_outage,
        )
    )
    outage = {
        "entity_id": "sensor.house",
        "started_at": "2026-08-25T00:00:00+00:00",
    }

    asyncio.run(
        EnergyPlannerCoordinator._async_save_load_source_outage(
            coordinator,
            outage,
        )
    )
    coordinator.store.data["load_source_outage"] = outage
    asyncio.run(
        EnergyPlannerCoordinator._async_save_load_source_outage(
            coordinator,
            outage,
        )
    )

    assert save_outage.await_count == 2

    legacy = SimpleNamespace(store=FakeStore())
    asyncio.run(
        EnergyPlannerCoordinator._async_save_load_source_outage(
            legacy,
            outage,
        )
    )
    assert legacy.store.data["load_source_outage"] == outage


def test_hourly_weather_response_skips_dst_gaps_and_disambiguates_folds() -> None:
    spring = _normalize_hourly_forecast(
        [
            {"datetime": "2026-10-04T01:00:00", "temperature": 11},
            {"datetime": "2026-10-04T02:00:00", "temperature": 12},
            {"datetime": "2026-10-04T03:00:00", "temperature": 13},
        ],
        timezone="Australia/Sydney",
    )
    autumn = _normalize_hourly_forecast(
        [
            {"datetime": "2026-04-05T01:00:00", "temperature": 11},
            {"datetime": "2026-04-05T02:00:00", "temperature": 12},
            {"datetime": "2026-04-05T02:00:00", "temperature": 13},
            {"datetime": "2026-04-05T03:00:00", "temperature": 14},
        ],
        timezone="Australia/Sydney",
    )
    aware = _normalize_hourly_forecast(
        [{"datetime": "2026-10-03T16:00:00+00:00", "temperature": 13}],
        timezone="Australia/Sydney",
    )

    assert [item["datetime"] for item in spring] == [
        "2026-10-03T15:00:00+00:00",
        "2026-10-03T16:00:00+00:00",
    ]
    assert [item["datetime"] for item in autumn] == [
        "2026-04-04T14:00:00+00:00",
        "2026-04-04T15:00:00+00:00",
        "2026-04-04T16:00:00+00:00",
        "2026-04-04T17:00:00+00:00",
    ]
    assert aware[0]["datetime"] == "2026-10-03T16:00:00+00:00"


def test_hourly_weather_forecast_fetch_caches_and_manual_force_refreshes() -> None:
    now = datetime(2026, 8, 25, tzinfo=UTC)
    forecast = [
        {
            "datetime": (datetime(2026, 8, 25, 10) + timedelta(hours=index)).isoformat(),
            "temperature": 12 + index / 10,
        }
        for index in range(73)
    ]

    class ForecastServices:
        def __init__(self) -> None:
            self.calls = 0

        async def async_call(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            return {"weather.home": {"forecast": forecast}}

    services = ForecastServices()
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(
            services=services,
            states=SimpleNamespace(get=lambda _entity_id: SimpleNamespace(state="sunny")),
            config=SimpleNamespace(time_zone="Australia/Sydney"),
        ),
        _weather_forecast_cache={},
    )
    options = {"planning_interval_minutes": 5, "forecast_freshness_minutes": 120}

    first, first_details = asyncio.run(
        EnergyPlannerCoordinator._async_weather_forecast(
            coordinator,
            {"weather_entity": "weather.home"},
            options,
            now=now,
            force=False,
        )
    )
    cached, cached_details = asyncio.run(
        EnergyPlannerCoordinator._async_weather_forecast(
            coordinator,
            {"weather_entity": "weather.home"},
            options,
            now=now + timedelta(minutes=1),
            force=False,
        )
    )
    forced, forced_details = asyncio.run(
        EnergyPlannerCoordinator._async_weather_forecast(
            coordinator,
            {"weather_entity": "weather.home"},
            options,
            now=now + timedelta(minutes=2),
            force=True,
        )
    )

    assert len(first["forecast"]) == 73
    assert first_details["fetch_status"] == "fetched"
    assert cached == first
    assert cached_details["fetch_status"] == "cache_hit"
    assert forced == first
    assert forced_details["fetch_status"] == "fetched"
    assert coordinator.weather_forecast_diagnostics == forced_details
    assert services.calls == 2


def test_hourly_weather_cache_hit_respects_shorter_forecast_freshness() -> None:
    now = datetime(2026, 8, 25, tzinfo=UTC)

    class ForecastServices:
        def __init__(self) -> None:
            self.calls = 0

        async def async_call(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            return {"weather.home": {"forecast": [{"datetime": now.isoformat(), "temperature": 12}]}}

    services = ForecastServices()
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(
            services=services,
            states=SimpleNamespace(get=lambda _entity_id: SimpleNamespace(state="sunny")),
            config=SimpleNamespace(time_zone="UTC"),
        ),
        _weather_forecast_cache={},
    )
    options = {
        "planning_interval_minutes": 5,
        "forecast_freshness_minutes": 1,
    }

    asyncio.run(
        EnergyPlannerCoordinator._async_weather_forecast(
            coordinator,
            {"weather_entity": "weather.home"},
            options,
            now=now,
            force=False,
        )
    )
    _forecast, details = asyncio.run(
        EnergyPlannerCoordinator._async_weather_forecast(
            coordinator,
            {"weather_entity": "weather.home"},
            options,
            now=now + timedelta(minutes=2),
            force=False,
        )
    )

    assert services.calls == 2
    # An identical successful retry does not renew the original evidence age.
    assert details["fetch_status"] == "failed"


def test_hourly_weather_forecast_failure_uses_fresh_cache_then_legacy_fallback() -> None:
    now = datetime(2026, 8, 25, tzinfo=UTC)

    class FailureServices:
        response: Any = RuntimeError("weather unavailable")

        async def async_call(self, *_args: Any, **_kwargs: Any) -> Any:
            if isinstance(self.response, Exception):
                raise self.response
            return self.response

    services = FailureServices()
    cached_forecast = [
        {"datetime": now.isoformat(), "temperature": 12},
    ]
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(
            services=services,
            states=SimpleNamespace(get=lambda _entity_id: SimpleNamespace(state="sunny")),
            config=SimpleNamespace(time_zone="UTC"),
        ),
        _weather_forecast_cache={
            "identity": ("weather.home", 5, 120, "UTC"),
            "entity_id": "weather.home",
            "fetched_at": now - timedelta(minutes=10),
            "forecast": cached_forecast,
        },
    )
    options = {"planning_interval_minutes": 5, "forecast_freshness_minutes": 120}

    cached, details = asyncio.run(
        EnergyPlannerCoordinator._async_weather_forecast(
            coordinator,
            {"weather_entity": "weather.home"},
            options,
            now=now,
            force=True,
        )
    )
    assert cached == {"forecast": cached_forecast}
    assert details["fetch_status"] == "cached_after_error"
    assert details["failure_reason"] == "RuntimeError"
    assert coordinator.weather_forecast_diagnostics == details

    coordinator._weather_forecast_cache = {}
    services.response = {}
    failed, failed_details = asyncio.run(
        EnergyPlannerCoordinator._async_weather_forecast(
            coordinator,
            {"weather_entity": "weather.home"},
            options,
            now=now,
            force=True,
        )
    )
    assert failed == {}
    assert failed_details["fetch_status"] == "failed"
    assert failed_details["point_count"] == 0
    assert failed_details["coverage_start"] is None

    coordinator.weather_forecast_diagnostics = {
        **failed_details,
        "entity_id": "weather.home",
        "source_type": "point_value_repeated",
        "point_count": 1,
        "coverage_start": now.isoformat(),
        "coverage_end": now.isoformat(),
        "covered_hours": 0.0,
    }
    retained, retained_details = asyncio.run(
        EnergyPlannerCoordinator._async_weather_forecast(
            coordinator,
            {"weather_entity": "weather.home"},
            options,
            now=now + timedelta(minutes=1),
            force=True,
        )
    )
    assert retained == {}
    assert retained_details["source_type"] == "point_value_repeated"
    assert retained_details["point_count"] == 1

    services.response = {"weather.home": {"forecast": [{"datetime": "invalid", "temperature": 12}]}}
    invalid, invalid_details = asyncio.run(
        EnergyPlannerCoordinator._async_weather_forecast(
            coordinator,
            {"weather_entity": "weather.home"},
            options,
            now=now,
            force=True,
        )
    )
    assert invalid == {}
    assert "response_invalid" in invalid_details["failure_reason"]


def test_hourly_weather_helpers_fail_closed_on_malformed_shapes() -> None:
    assert _weather_forecast_from_response([], "weather.home") == []
    assert _weather_forecast_from_response({}, "weather.home") == []
    assert _weather_forecast_from_response({"weather.home": {"forecast": "invalid"}}, "weather.home") == []
    normalized = _normalize_hourly_forecast(
        [
            {"datetime": "invalid", "temperature": 1},
            {"datetime": "2026-08-25T00:00:00", "temperature": 2},
        ],
        timezone="Invalid/Timezone",
    )
    assert normalized == [{"datetime": "2026-08-25T00:00:00+00:00", "temperature": 2}]
    assert _bounded_reason(RuntimeError()) == "RuntimeError"


def test_configured_entity_ids_excludes_services_and_splits_lists() -> None:
    entity_ids = _decision_input_groups(
        {
            "haeo_optimize_service": "haeo.optimize",
            "enphase_profile_control_service": "select.select_option",
            "amber_import_price_entity": "sensor.import_price",
            "climate_automation_entities": "automation.heat, automation.cool",
            "person_entities": "person.james,person.cath",
            "ai_advisor_service": "ai_task.generate_data",
            "ai_task_entity": "ai_task.local",
            "daikin_power_entity": "sensor.daikin_power",
            "ev_smart_charging_entity": "switch.ev_control",
            "ev_charging_entity": "sensor.ev_charging",
            "ev_smart_charging_ready_by_entity": "select.ev_ready_by",
            "pv_forecast_secondary_entity": "sensor.pv_tomorrow",
            "empty_entity": "",
        }
    ).all_ids
    assert entity_ids == [
        "person.cath",
        "person.james",
        "select.ev_ready_by",
        "sensor.ev_charging",
        "sensor.import_price",
        "sensor.pv_tomorrow",
        "switch.ev_control",
    ]


def test_ev_charging_started_requires_mapped_new_active_feedback() -> None:
    entry_data = {CONF_EV_CHARGING: "sensor.ev_charging"}

    assert _event_reports_ev_charging_started(
        entry_data,
        FakeEvent("sensor.ev_charging", "connected", "charging"),
    )
    assert not _event_reports_ev_charging_started(
        entry_data,
        FakeEvent("sensor.ev_charging", "on", "charging"),
    )
    assert not _event_reports_ev_charging_started(
        entry_data,
        FakeEvent("sensor.other", "connected", "charging"),
    )
    assert not _event_reports_ev_charging_started(
        entry_data,
        FakeEvent("sensor.ev_charging", "charging", "connected"),
    )


def test_expected_ev_start_feedback_is_bounded_and_consumed_once() -> None:
    now = datetime.now(UTC)
    executor = SimpleNamespace(ev_start_feedback_expected_until=now + timedelta(minutes=1))

    assert _ev_start_feedback_is_expected(executor, now)
    assert _consume_expected_ev_start_feedback(executor, now)
    assert executor.ev_start_feedback_expected_until is None
    assert not _consume_expected_ev_start_feedback(executor, now)

    executor.ev_start_feedback_expected_until = now - timedelta(seconds=1)
    assert not _ev_start_feedback_is_expected(executor, now)

    executor.ev_start_feedback_expected_until = datetime.now() + timedelta(minutes=1)
    assert _ev_start_feedback_is_expected(executor, now)


@pytest.mark.parametrize(
    ("previously_attempted", "reason", "expected"),
    [
        (False, "load_forecast_household_load_not_configured", False),
        (False, "load_forecast_household_load_unavailable", False),
        (False, "load_forecast_training_recent", False),
        (False, "load_forecast_ready", True),
        (True, "load_forecast_household_load_unavailable", True),
    ],
)
def test_load_forecast_startup_attempt_remains_pending_until_training_runs(
    previously_attempted: bool, reason: str, expected: bool
) -> None:
    assert _updated_load_forecast_training_attempted(previously_attempted, reason) is expected


def test_startup_auto_recovery_preflight_helpers_cover_every_blocker() -> None:
    base = {
        "entities": {"missing": [], "unavailable": []},
        "services": {"missing": [], "unavailable": []},
        "control_areas": {
            "required": ["ev"],
            "ready": ["ev"],
            "available": ["ev"],
            "confidence_eligible": ["ev"],
        },
        "discovery": {"ev": {"supported": True}},
        "recorder": {"available": True},
        "checks": [{"check": "control_not_paused", "ok": True}],
        "current_plan": {"safe": True},
    }
    assert _startup_auto_recovery_prerequisites(base, {}) == (True, "startup_dependencies_ready")
    assert _startup_auto_recovery_validation_ready(base, {}) == (True, "validation_succeeded")

    cases = (
        (
            {**base, "control_areas": {"required": []}},
            {},
            "no_required_control_areas",
        ),
        (
            {
                **base,
                "control_areas": {
                    "required": ["ev"],
                    "ready": [],
                    "available": [],
                    "confidence_eligible": [],
                },
            },
            {},
            "no_ready_control_area",
        ),
        (
            {
                **base,
                "control_areas": {
                    "required": ["ev"],
                    "ready": ["ev"],
                    "available": [],
                    "confidence_eligible": [],
                },
            },
            {},
            "control_paused",
        ),
        (
            {
                **base,
                "control_areas": {
                    "required": ["ev"],
                    "ready": ["ev"],
                    "available": ["ev"],
                    "confidence_eligible": [],
                },
            },
            {},
            "no_confidence_eligible_control_area",
        ),
        ({**base, "recorder": {"available": False}}, {CONF_HOUSEHOLD_LOAD: "sensor.load"}, "recorder_unavailable"),
    )
    for report, entry_data, reason in cases:
        assert _startup_auto_recovery_prerequisites(report, entry_data) == (False, reason)
        assert _startup_auto_recovery_validation_ready(report, entry_data) == (False, reason)

    unsafe = {**base, "current_plan": {"safe": False}}
    assert _startup_auto_recovery_validation_ready(unsafe, {}) == (False, "current_plan_unsafe")
    isolated = {
        **base,
        "entities": {"missing": [], "unavailable": ["switch.ev"]},
        "control_areas": {
            "required": ["ev", "hvac"],
            "ready": ["hvac"],
            "available": ["hvac"],
            "confidence_eligible": ["hvac"],
        },
        "discovery": {
            "ev": {"supported": False},
            "hvac": {"supported": True},
        },
    }
    assert _startup_auto_recovery_validation_ready(isolated, {}) == (
        True,
        "validation_succeeded",
    )
    assert _startup_auto_recovery_successful_runs("invalid") == 0


@pytest.mark.parametrize("fault", [None, "zone_target", "other_area", "missing_entity", "recorder", "unsafe_plan"])
def test_startup_waiting_for_dry_distinguishes_genuine_faults(fault: str | None) -> None:
    required = ["hvac", "ev"] if fault == "other_area" else ["hvac"]
    issues = [HVAC_DRY_ZONE_TARGETS_ABSENT]
    if fault == "zone_target":
        issues.append("climate_zone_target_unavailable")
    report = {
        "control_areas": {"required": required, "ready": []},
        "discovery": {"hvac": {"supported": False, "issues": issues}},
        "entities": {"missing": ["sensor.input"] if fault == "missing_entity" else []},
        "recorder": {"available": fault != "recorder"},
        "current_plan": {"safe": fault != "unsafe_plan"},
    }

    ready, reason = _startup_auto_recovery_validation_ready(report, {CONF_HOUSEHOLD_LOAD: "sensor.load"})

    assert ready is False
    assert reason == (HVAC_DRY_ZONE_TARGETS_ABSENT if fault is None else "no_ready_control_area")
    assert _startup_auto_recovery_validation_ready(report, {})[1] == (
        HVAC_DRY_ZONE_TARGETS_ABSENT if fault in {None, "recorder"} else "no_ready_control_area"
    )


@dataclass(slots=True)
class FakeState:
    """Minimal HA state."""

    state: str
    attributes: dict[str, object] = field(default_factory=dict)
    last_updated: datetime | None = None


class FakeStates:
    """Minimal state registry."""

    def __init__(self, values: dict[str, str | FakeState]) -> None:
        self.values = values

    def get(self, entity_id: str) -> FakeState | None:
        value = self.values.get(entity_id)
        if value is None:
            return None
        if isinstance(value, FakeState):
            return value
        attributes = {"temperature": 21.0} if entity_id.startswith("climate.") else {}
        return FakeState(value, attributes)


class CompletedTask:
    """Synchronous scheduler result honoring the task callback contract."""

    def add_done_callback(self, callback: Any) -> None:
        callback(self)

    def done(self) -> bool:
        return True


class FakeHass:
    """Minimal HA object."""

    def __init__(self, values: dict[str, str | FakeState] | None = None) -> None:
        self.state = CoreState.running
        self.data = {
            "entity_registry": SimpleNamespace(async_get=lambda _: None, async_get_entity_id=lambda *_: None),
        }
        self.states = FakeStates(values or {})
        self.services = SimpleNamespace(calls=[], async_call=self._async_call_service)
        self.created_tasks: list[object] = []

    def async_create_task(self, task: object) -> CompletedTask:
        close = getattr(task, "close", None)
        if callable(close):
            close()
        self.created_tasks.append(task)
        return CompletedTask()

    def async_create_background_task(self, coroutine: object, name: str) -> asyncio.Task:
        return asyncio.create_task(coroutine)

    def async_run_hass_job(self, job: object, *args: object) -> None:
        self.async_create_task(job.target(*args))

    async def async_add_executor_job(self, func: object, *args: object) -> object:
        return func(*args)

    async def _async_call_service(
        self,
        domain: str,
        service: str,
        data: dict[str, object],
        *,
        blocking: bool,
    ) -> None:
        self.services.calls.append((domain, service, data, blocking))


class FakeStore:
    """Minimal planner store."""

    async def async_publish_plan(self, stage, is_current):
        if not is_current():
            return None
        result = stage()
        return result if is_current() else None

    def __init__(self, data: dict[str, object] | None = None) -> None:
        self.data = data or {}
        self.calendar_plan: EnergyPlan | None = None
        self.saved_plans: list[EnergyPlan] = []
        self.discovery: list[dict[str, object]] = []
        self.ev_charge_calibrations: list[dict[str, object]] = []
        self.forecast_calibrations: list[dict[str, object]] = []
        self.load_forecasts: list[dict[str, object]] = []
        self.thermal_models: list[dict[str, object]] = []
        self.haeo_runs: list[dict[str, object]] = []
        self.ai_recommendations: list[dict[str, object]] = []
        self.snapshot_ai: list[tuple[str, dict[str, object]]] = []
        self.forecast_snapshots: list[dict[str, object]] = []
        self.dry_run_comparisons: list[dict[str, object]] = []
        self.production_saves: list[dict[str, object]] = []
        self.control_pause_saves: list[dict[str, object]] = []

    async def async_save_plan(
        self,
        plan: EnergyPlan,
        *,
        calendar_events: list[dict[str, str]] | None = None,
    ) -> None:
        self.record_plan(plan, calendar_events=calendar_events)

    def record_plan(self, plan: EnergyPlan, *, calendar_events: list[dict[str, str]] | None) -> None:
        self.saved_plans.append(plan)
        self.data["saved_calendar_events"] = calendar_events
        if calendar_events is not None:
            self.calendar_plan = plan
            from custom_components.ha_energy_planner.calendar_history import update_calendar_history

            self.data["calendar_history"] = update_calendar_history(
                self.data.get("calendar_history"),
                calendar_events,
                datetime.now(UTC),
            )

    async def async_save_overrides(self, overrides: list[object]) -> None:
        self.data["overrides"] = overrides

    async def async_save_calendar_events(self, events, *, now=None):
        self.record_calendar_events(events, now=now)
        return self.data["calendar_history"]

    def record_calendar_events(self, events, *, now=None, location=None) -> bool:
        from custom_components.ha_energy_planner.calendar_history import update_calendar_history

        previous = self.data.get("calendar_history")
        history = update_calendar_history(
            previous,
            events,
            now or datetime.now(UTC),
            replace_plan=False,
            location=location,
        )
        if history == previous:
            return False
        self.data["calendar_history"] = history
        return True

    async def async_flush(self) -> None:
        pass

    async def async_save_restore_notification_failures(self, failures: dict[str, Any]) -> None:
        self.data["restore_notification_failures"] = failures

    async def async_save_command_rate_limits(self, value):
        self.data["command_rate_limits"] = value

    async def async_reanchor_export_attempts(self, now):
        from custom_components.ha_energy_planner.action_limits import budget_history, reanchor_export_attempts

        self.data["action_attempts"] = reanchor_export_attempts(budget_history(self.data), now)

    async def async_save_ownership(self, ownership: dict[str, object]) -> None:
        self.data["ownership"] = ownership

    async def async_save_discovery(self, discovery: dict[str, object]) -> None:
        self.discovery.append(discovery)

    async def async_save_ev_telemetry(self, model: dict[str, object]) -> None:
        self.data["ev_telemetry"] = model

    async def async_save_ev_charge_calibration(self, model: dict[str, object]) -> None:
        self.ev_charge_calibrations.append(model)
        self.data["ev_charge_calibration"] = model

    async def async_save_forecast_calibration(self, calibration: dict[str, object]) -> None:
        self.forecast_calibrations.append(calibration)
        self.data["forecast_calibration"] = calibration

    async def async_save_builtin_load_forecast(self, model: dict[str, object]) -> None:
        self.load_forecasts.append(model)
        self.data["built_in_load_forecast"] = model

    async def async_save_load_source_outage(self, outage: dict[str, object]) -> None:
        self.data["load_source_outage"] = outage

    async def async_save_climate_engine(self, state: dict[str, object]) -> None:
        self.data["climate_engine"] = state

    async def async_save_thermal_model(self, thermal_model: dict[str, object]) -> None:
        self.thermal_models.append(thermal_model)
        self.data["thermal_model"] = thermal_model

    async def async_add_haeo_run(self, run: dict[str, object]) -> None:
        self.haeo_runs.append(run)

    async def async_save_ai_attempt(self, attempt: dict[str, object]) -> None:
        self.data["ai_last_attempt"] = attempt

    async def async_add_ai_recommendation(self, recommendation: dict[str, object]) -> None:
        self.ai_recommendations.append(recommendation)

    async def async_attach_ai_to_forecast_snapshot(self, plan_id: str, metadata: dict[str, object]) -> None:
        self.snapshot_ai.append((plan_id, metadata))

    async def async_add_forecast_snapshot(self, snapshot: dict[str, object]) -> None:
        self.record_forecast_snapshot(snapshot)

    def record_forecast_snapshot(self, snapshot: dict[str, object]) -> None:
        self.forecast_snapshots.append(snapshot)

    async def async_add_dry_run_comparison(self, comparison: dict[str, object]) -> None:
        self.record_dry_run_comparison(comparison)

    def record_dry_run_comparison(self, comparison: dict[str, object]) -> None:
        self.dry_run_comparisons.append(comparison)
        self.data["dry_run_comparisons"] = [comparison]

    async def async_save_production(self, production: dict[str, object]) -> None:
        self.record_production(production)

    def record_production(self, production: dict[str, object]) -> None:
        self.production_saves.append(production)
        self.data["production"] = production

    async def async_save_control_pause(self, pause: dict[str, object]) -> None:
        self.control_pause_saves.append(pause)
        self.data["control_pause"] = pause

    @contextmanager
    def defer_save(self):
        self.delay_entered = True
        yield
        self.delay_exited = True

    @asynccontextmanager
    async def async_delay_save(self):
        with self.defer_save():
            yield

    async def async_flush_deferred(self) -> None:
        pass


class FakeExecutor:
    """Minimal executor."""

    def __init__(self) -> None:
        self.options = {}
        self.entry_data = {}
        self.evaluated: list[tuple[EnergyPlan, object]] = []
        self.restored: list[str] = []
        self.device_restores: list[tuple[str, str]] = []
        self.device_restore_result = SimpleNamespace(result=OutcomeResult.RESTORED)
        self.hvac_releases: list[str] = []
        self.hvac_release_preserved_zones: list[str | None] = []
        self.hvac_release_preserved_main: list[bool] = []
        self.hvac_mode_feedback = HvacModeFeedback()
        self.pending_hvac_desired_state: dict[str, object] | None = None
        self.ev_start_feedback_expected_until: datetime | None = None
        self.pending_hvac_manual_overrides = 0
        self.pending_hvac_manual_zone_overrides: list[str] = []
        self.manual_ev_commands: list[tuple[bool, object, dict[str, object], dict[str, object]]] = []
        self.ev_auto_start_compensations: list[object] = []
        self.reservation_syncs = 0
        self.reservation_persists = 0
        self.startup_recovery_notifications: list[str] = []
        self.startup_recovery_dismissals = 0
        self.notification_grace_until: datetime | None = None

    async def async_evaluate(self, plan: EnergyPlan, context: object, *, plan_is_current=None) -> PlanAction | None:
        self.evaluated.append((plan, context))
        return None

    async def async_restore_safe_state(self, reason: str, *, preserve_export_retry: bool = False) -> None:
        self.restored.append(reason)

    async def async_restore_device_control(self, asset: str, reason: str) -> object:
        self.device_restores.append((asset, reason))
        return self.device_restore_result

    async def async_release_hvac_control(
        self,
        reason: str,
        *,
        preserve_zone_entity_id: str | None = None,
        preserve_main_state: bool = False,
    ) -> None:
        self.hvac_releases.append(reason)
        self.hvac_release_preserved_zones.append(preserve_zone_entity_id)
        self.hvac_release_preserved_main.append(preserve_main_state)

    async def async_persist_hvac_manual_supersessions(self, main: bool, zones: set[str]) -> None:
        pass

    def mark_pending_hvac_manual_override(self) -> bool:
        """Mark a pending fake HVAC transaction as user-superseded."""
        if self.pending_hvac_desired_state is None:
            return False
        self.pending_hvac_desired_state["manual_override_detected"] = True
        self.pending_hvac_manual_overrides += 1
        return True

    def mark_pending_hvac_zone_manual_override(self, entity_id: str) -> bool:
        """Mark a pending fake zone transaction as user-superseded."""
        if self.pending_hvac_desired_state is None:
            return False
        self.pending_hvac_desired_state["manual_zone_entity_ids"] = [entity_id]
        self.pending_hvac_manual_zone_overrides.append(entity_id)
        return True

    async def async_manual_ev_charging(self, enabled: bool, context: object) -> object:
        self.manual_ev_commands.append((enabled, context, dict(self.options), dict(self.entry_data)))
        return SimpleNamespace(applied=True)

    async def async_compensate_ev_auto_start(self, context: object) -> object:
        self.ev_auto_start_compensations.append(context)
        return SimpleNamespace(applied=True)

    def sync_ev_grid_reservation(self) -> None:
        self.reservation_syncs += 1

    async def async_persist_ev_grid_reservation(self) -> None:
        self.reservation_persists += 1

    async def async_notify_plan_fallback(self, plan: EnergyPlan, violations: list[str]) -> None:
        self.fallback = (plan, violations)
        self.fallback_options = dict(self.options)

    async def async_notify_startup_recovery_unsafe(self, reason: str) -> None:
        self.startup_recovery_notifications.append(reason)

    async def async_dismiss_startup_recovery_notification(self) -> None:
        self.startup_recovery_dismissals += 1


@dataclass(slots=True)
class FakeEntry:
    """Minimal config entry."""

    data: dict[str, str]
    options: dict[str, object] = field(default_factory=dict)
    entry_id: str = "entry-1"
    title: str = "Energy Planner"

    def async_create_background_task(
        self,
        hass: object,
        coroutine: object,
        name: str,
        eager_start: bool = True,
    ) -> object:
        """Create background work through the test Home Assistant instance."""
        return hass.async_create_task(coroutine)


class EntryWithRuntime(FakeEntry):
    """Fake entry that allows Core to attach and detach runtime_data."""


def test_options_update_restores_when_direct_update_enables_safe_mode() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.entry = FakeEntry(
        {},
        {
            CONF_PLANNER_ENABLED: False,
            CONF_DRY_RUN: True,
        },
    )
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_control_mode_state = (True, False)
    coordinator.executor = FakeExecutor()
    restore_calls: list[tuple[str, bool]] = []
    replan_calls: list[str] = []

    async def restore(reason: str, *, refresh: bool = True) -> None:
        restore_calls.append((reason, refresh))

    async def replan() -> None:
        replan_calls.append("replan")

    coordinator.async_restore_safe_state = restore
    coordinator.async_request_replan = replan

    asyncio.run(coordinator.async_handle_options_update())

    assert restore_calls == [("planner_disabled", False)]
    assert replan_calls == ["replan"]
    assert coordinator._last_control_mode_state == (False, True)
    assert coordinator.executor.options[CONF_DRY_RUN] is True
    assert coordinator.executor.reservation_syncs == 1


def test_options_update_handles_each_option_snapshot_once() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.entry = FakeEntry(
        {},
        {
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: True,
        },
    )
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_handled_options = {CONF_PLANNER_ENABLED: False, CONF_DRY_RUN: True}
    coordinator._last_control_mode_state = (False, True)
    coordinator.executor = FakeExecutor()
    coordinator.async_restore_safe_state = AsyncMock()
    coordinator.async_request_replan = AsyncMock()

    async def handle_duplicate_update() -> None:
        await coordinator.async_handle_options_update()
        await coordinator.async_handle_options_update()

    asyncio.run(handle_duplicate_update())

    assert coordinator.executor.reservation_syncs == 1
    assert coordinator.executor.reservation_persists == 1
    coordinator.async_request_replan.assert_awaited_once_with()


def test_options_update_restores_only_hvac_when_climate_control_is_disabled() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.entry = FakeEntry(
        {},
        {
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_CLIMATE_CONTROL_ENABLED: False,
        },
    )
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_handled_options = {
        CONF_PLANNER_ENABLED: True,
        CONF_DRY_RUN: False,
        CONF_CLIMATE_CONTROL_ENABLED: True,
    }
    coordinator._last_control_mode_state = (True, False)
    coordinator.executor = FakeExecutor()
    coordinator.store = FakeStore(
        {
            "ownership": {
                "hvac_control": {"phase": "peak_coast"},
                "ev_smart_charging_state": "off",
            }
        }
    )
    coordinator._planner_lock = asyncio.Lock()
    coordinator._command_lock = asyncio.Lock()
    coordinator.async_restore_safe_state = AsyncMock()
    coordinator.async_request_replan = AsyncMock()

    asyncio.run(coordinator.async_handle_options_update())

    assert coordinator.executor.device_restores == [("daikin", "hvac_control_disabled")]
    assert coordinator.executor.hvac_releases == []
    assert coordinator.store.data["ownership"]["ev_smart_charging_state"] == "off"
    coordinator.async_restore_safe_state.assert_not_awaited()
    coordinator.async_request_replan.assert_awaited_once_with()


def test_options_update_runs_one_idempotent_restore_for_unowned_disabled_hvac() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.entry = FakeEntry(
        {},
        {
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_CLIMATE_CONTROL_ENABLED: False,
        },
    )
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_handled_options = {
        CONF_PLANNER_ENABLED: True,
        CONF_DRY_RUN: False,
        CONF_CLIMATE_CONTROL_ENABLED: True,
    }
    coordinator._last_control_mode_state = (True, False)
    coordinator.executor = FakeExecutor()
    coordinator.store = FakeStore(
        {
            "ownership": {
                "ev_smart_charging_state": "off",
            }
        }
    )
    coordinator._planner_lock = asyncio.Lock()
    coordinator._command_lock = asyncio.Lock()
    coordinator.async_restore_safe_state = AsyncMock()
    coordinator.async_request_replan = AsyncMock()

    asyncio.run(coordinator.async_handle_options_update())

    assert coordinator.executor.device_restores == [("daikin", "hvac_control_disabled")]
    assert coordinator.executor.hvac_releases == []
    assert coordinator.store.data["ownership"] == {"ev_smart_charging_state": "off"}
    coordinator.async_restore_safe_state.assert_not_awaited()
    coordinator.async_request_replan.assert_awaited_once_with()


def test_options_update_does_not_repeat_device_restore_when_replan_fails() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.entry = FakeEntry(
        {},
        {
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: False,
        },
    )
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._planner_lock = asyncio.Lock()
    coordinator._command_lock = asyncio.Lock()
    coordinator._last_handled_options = {
        CONF_PLANNER_ENABLED: True,
        CONF_DRY_RUN: False,
        CONF_EV_CONTROL_ENABLED: True,
    }
    coordinator._last_control_mode_state = (True, False)
    coordinator.executor = FakeExecutor()
    coordinator.async_restore_safe_state = AsyncMock()

    async def fail_replan() -> None:
        raise RuntimeError("replan failed")

    coordinator.async_request_replan = fail_replan

    with pytest.raises(RuntimeError, match="replan failed"):
        asyncio.run(coordinator.async_handle_options_update())
    asyncio.run(coordinator.async_handle_options_update())

    assert coordinator.executor.device_restores == [("ev", "ev_control_disabled")]


def test_options_update_surfaces_restore_error_after_safe_option_is_applied() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.entry = FakeEntry(
        {},
        {
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: True,
        },
    )
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_control_mode_state = (True, False)
    coordinator.executor = FakeExecutor()

    async def restore(reason: str, *, refresh: bool = True) -> None:
        raise RuntimeError(f"{reason}:{refresh}")

    coordinator.async_restore_safe_state = restore
    coordinator.async_request_replan = AsyncMock()

    with pytest.raises(RuntimeError, match="dry_run_enabled:False"):
        asyncio.run(coordinator.async_handle_options_update())

    assert coordinator.dry_run is True
    assert coordinator._last_control_mode_state == (True, True)
    coordinator.async_request_replan.assert_not_awaited()


def test_keep_on_option_rejects_nonpersistent_control_before_persisting() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.entry = FakeEntry(
        {"ev_charger_entity": "button.ev_start"},
        {CONF_EV_KEEP_CHARGER_ON: False},
    )

    with pytest.raises(HomeAssistantError):
        asyncio.run(coordinator.async_set_ev_keep_charger_on(True))

    assert coordinator.entry.options[CONF_EV_KEEP_CHARGER_ON] is False


def test_keep_on_option_accepts_persistent_control_and_runs_option_update() -> None:
    class ConfigEntries:
        def async_update_entry(
            self,
            entry: FakeEntry,
            *,
            options: dict[str, object],
        ) -> None:
            entry.options = options

    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.entry = FakeEntry(
        {CONF_EV_CHARGER: "switch.ev_control"},
        {
            CONF_PLANNER_ENABLED: False,
            CONF_DRY_RUN: True,
            CONF_EV_KEEP_CHARGER_ON: False,
        },
    )
    coordinator.hass = SimpleNamespace(config_entries=ConfigEntries())
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_control_mode_state = (False, True)
    coordinator.executor = FakeExecutor()
    coordinator.async_request_replan = AsyncMock()

    asyncio.run(coordinator.async_set_ev_keep_charger_on(True))

    assert coordinator.entry.options[CONF_EV_KEEP_CHARGER_ON] is True
    assert coordinator.executor.reservation_persists == 1
    assert coordinator.async_request_replan.await_count == 1


def test_coordinator_records_refresh_duration_in_memory() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator._refresh_generation = 0
    coordinator._planner_lock = asyncio.Lock()
    coordinator.store = FakeStore()
    expected = _plan("refresh-duration")

    async def update_locked(*, defer_execution: bool, defer_publication: bool) -> EnergyPlan:
        assert defer_execution and defer_publication
        coordinator._pending_refresh_trigger = "newer_request"
        return expected

    coordinator._pending_refresh_trigger = "state_change"
    coordinator._async_update_data_locked = update_locked

    result = asyncio.run(coordinator._async_update_data())

    assert result is expected
    assert coordinator.last_refresh_metadata["succeeded"] is True
    assert coordinator.last_refresh_metadata["duration_ms"] >= 0
    assert coordinator.last_refresh_metadata["completed_at"].tzinfo is not None
    assert coordinator.last_refresh_metadata["trigger"] == "state_change"
    assert coordinator.refresh_metrics["trigger_counts"] == {"state_change": 1}
    assert coordinator.refresh_metrics["succeeded"] == 1


def test_queued_refresh_skips_work_after_teardown() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator._planner_lock = asyncio.Lock()
    coordinator._tearing_down = True
    coordinator.data = _plan("last-committed")
    coordinator._pending_refresh_trigger = "queued_before_teardown"
    coordinator._async_update_data_locked = AsyncMock()

    result = asyncio.run(coordinator._async_update_data())

    assert result is coordinator.data
    assert coordinator._async_update_data_locked.await_count == 0
    assert coordinator.refresh_metrics["teardown_skipped"] == 1
    assert coordinator.last_refresh_metadata["succeeded"] is True


def test_wait_for_refresh_shutdown_reaches_planner_safe_boundary() -> None:
    async def scenario() -> bool:
        coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
        coordinator._command_lock = asyncio.Lock()
        coordinator._planner_lock = asyncio.Lock()
        release = asyncio.Event()
        started = asyncio.Event()

        async def active_refresh() -> None:
            async with coordinator._planner_lock:
                started.set()
                await release.wait()

        refresh_task = asyncio.create_task(active_refresh())
        await started.wait()
        waiter = asyncio.create_task(coordinator.async_wait_for_refresh_shutdown())
        await asyncio.sleep(0)
        waiting_before_release = not waiter.done()
        release.set()
        await waiter
        await refresh_task
        return waiting_before_release

    assert asyncio.run(scenario()) is True


def test_coordinator_records_failed_refresh() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator._planner_lock = asyncio.Lock()
    coordinator.store = FakeStore()

    async def update_locked(*, defer_execution: bool, defer_publication: bool) -> EnergyPlan:
        assert defer_execution and defer_publication
        raise RuntimeError("failed refresh")

    coordinator._async_update_data_locked = update_locked
    try:
        asyncio.run(coordinator._async_update_data())
    except RuntimeError:
        pass

    assert coordinator.refresh_metrics["failed"] == 1
    assert coordinator.last_refresh_metadata["succeeded"] is False


class FakeEvent:
    """Minimal state changed event."""

    def __init__(
        self,
        entity_id: str,
        old: str,
        new: str,
        *,
        old_attributes: dict[str, object] | None = None,
        new_attributes: dict[str, object] | None = None,
        context_id: str | None = None,
        parent_context_id: str | None = None,
        context_user_id: str | None = None,
    ) -> None:
        self.data = {
            "entity_id": entity_id,
            "old_state": FakeState(old, old_attributes or {}),
            "new_state": FakeState(new, new_attributes or {}),
        }
        self.context = SimpleNamespace(
            id=context_id,
            parent_id=parent_context_id,
            user_id=context_user_id,
        )


def test_manual_hvac_change_detected_without_guard() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    assert _is_manual_hvac_change(
        FakeHass(),
        {CONF_DAIKIN_CLIMATE: "climate.daikin"},
        {"ownership": {}},
        FakeEvent("climate.daikin", "heat", "off"),
        now,
    )


def test_manual_hvac_setpoint_change_detected_without_mode_change() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    assert _is_manual_hvac_change(
        FakeHass(),
        {CONF_DAIKIN_CLIMATE: "climate.daikin"},
        {"ownership": {}},
        FakeEvent(
            "climate.daikin",
            "heat",
            "heat",
            old_attributes={"temperature": 20, "current_temperature": 19},
            new_attributes={"temperature": 22, "current_temperature": 19},
        ),
        now,
    )


def test_hvac_observation_attribute_change_is_not_manual_control() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    assert not _is_manual_hvac_change(
        FakeHass(),
        {CONF_DAIKIN_CLIMATE: "climate.daikin"},
        {"ownership": {}},
        FakeEvent(
            "climate.daikin",
            "heat",
            "heat",
            old_attributes={"temperature": 20, "current_temperature": 19},
            new_attributes={"temperature": 20, "current_temperature": 19.5},
        ),
        now,
    )


def test_manual_hvac_change_ignored_when_scheduler_guard_on() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    assert not _is_manual_hvac_change(
        FakeHass({"input_boolean.scheduler": "on"}),
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler",
        },
        {"ownership": {}},
        FakeEvent("climate.daikin", "heat", "off"),
        now,
    )


def test_manual_hvac_change_preserved_during_planner_grace_when_not_expected() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    assert _is_manual_hvac_change(
        FakeHass(),
        {CONF_DAIKIN_CLIMATE: "climate.daikin"},
        {"ownership": {"planner_hvac_action_expires_at": (now + timedelta(minutes=1)).isoformat()}},
        FakeEvent("climate.daikin", "heat", "off"),
        now,
    )


def test_material_state_change_uses_configured_percent_threshold() -> None:
    assert not _is_material_state_change(
        FakeEvent("sensor.price", "100", "104"), {"material_change_threshold_percent": 5}
    )
    assert _is_material_state_change(FakeEvent("sensor.price", "100", "105"), {"material_change_threshold_percent": 5})
    assert _is_material_state_change(
        FakeEvent("person.james", "home", "not_home"), {"material_change_threshold_percent": 5}
    )
    assert not _is_material_state_change(
        FakeEvent("sensor.price", "on", "on"), {"material_change_threshold_percent": 5}
    )


def test_material_state_change_treats_non_finite_numbers_as_material() -> None:
    options = {"material_change_threshold_percent": 5}

    assert _is_material_state_change(FakeEvent("sensor.price", "1.0", "nan"), options)
    assert _is_material_state_change(FakeEvent("sensor.price", "inf", "1.0"), options)


def test_material_state_and_hvac_feedback_fail_closed_for_structured_values() -> None:
    """Malformed structured states cannot be mistaken for numeric planner feedback."""
    structured_state_event = SimpleNamespace(
        data={
            "old_state": SimpleNamespace(state={"value": 1}, attributes={}),
            "new_state": SimpleNamespace(state={"value": 2}, attributes={}),
        }
    )
    structured_temperature_event = SimpleNamespace(
        data={
            "old_state": SimpleNamespace(state="heat", attributes={"temperature": 20}),
            "new_state": SimpleNamespace(
                state="heat",
                attributes={"temperature": {"unexpected": 21}},
            ),
        }
    )

    assert _is_material_state_change(
        structured_state_event,
        {"material_change_threshold_percent": 5},
    )
    assert not coordinator_module._matches_hvac_command_feedback(
        {"hvac_mode": "heat", "target_temperature": 21},
        structured_temperature_event,
    )


def test_material_state_change_detects_only_planner_input_attribute_updates() -> None:
    options = {"material_change_threshold_percent": 5}
    old_forecast = [{"valid_at": "2026-06-27T10:00:00+00:00", "value": 1.0}]
    new_forecast = [{"valid_at": "2026-06-27T10:00:00+00:00", "value": 2.0}]

    assert _is_material_state_change(
        FakeEvent(
            "sensor.pv_forecast",
            "1.0",
            "1.0",
            old_attributes={"forecast": old_forecast, "friendly_name": "PV old"},
            new_attributes={"forecast": new_forecast, "friendly_name": "PV new"},
        ),
        options,
    )
    assert not _is_material_state_change(
        FakeEvent(
            "sensor.pv_forecast",
            "1.0",
            "1.0",
            old_attributes={"forecast": old_forecast, "friendly_name": "PV old"},
            new_attributes={"forecast": old_forecast, "friendly_name": "PV new"},
        ),
        options,
    )


def test_material_attribute_change_overrides_subthreshold_numeric_state_change() -> None:
    assert _is_material_state_change(
        FakeEvent(
            "weather.home",
            "20.0",
            "20.1",
            old_attributes={"temperature": 20.0},
            new_attributes={"temperature": 21.0},
        ),
        {"material_change_threshold_percent": 5},
    )


def test_material_state_change_canonicalizes_camel_case_forecast_attributes() -> None:
    changes = (
        ("pvEstimate", [1.0, 2.0], [2.0, 3.0]),
        ("baselineLoadForecastKw", [0.5, 0.6], [0.7, 0.8]),
        ("forecastConfidence", 0.8, 0.9),
        ("unitOfMeasurement", "W", "kW"),
        ("forecastIntervalMinutes", 30, 60),
        ("intervalMinutes", 30, 15),
        ("resolutionMinutes", 30, 15),
        ("detailedForecast", [{"value": 1.0}], [{"value": 2.0}]),
        ("importPrice", {"2026-06-27T10:00:00+00:00": 0.2}, {"2026-06-27T10:00:00+00:00": 0.3}),
        ("exportPrice", {"2026-06-27T10:00:00+00:00": 0.1}, {"2026-06-27T10:00:00+00:00": 0.05}),
    )

    for key, old_value, new_value in changes:
        assert _is_material_state_change(
            FakeEvent(
                "sensor.forecast",
                "unchanged",
                "unchanged",
                old_attributes={key: old_value},
                new_attributes={key: new_value},
            ),
            {"material_change_threshold_percent": 5},
        ), key


@pytest.mark.parametrize(
    ("attributes", "update"),
    [
        ({"interval_minutes": 30, "intervalMinutes": 30}, {"intervalMinutes": 15}),
        (
            {"detailed_forecast": [0.2], "detailedForecast": [0.2]},
            {"detailedForecast": [0.3]},
        ),
    ],
)
def test_tariff_alias_change_is_material_even_if_other_spelling_is_unchanged(attributes, update):
    now = datetime(2026, 6, 27, tzinfo=UTC)
    old = FakeState("0.2", attributes, last_updated=now)
    new = FakeState("0.2", {**attributes, **update}, last_updated=now)
    data = {CONF_AMBER_IMPORT_PRICE: "sensor.price"}
    hass = FakeHass({"sensor.price": old})
    baseline = _decision_input_fingerprint(hass, data, {}, [], now=now)

    hass.states.values["sensor.price"] = new
    assert coordinator_module._material_attributes_changed(old, new)
    assert _decision_input_fingerprint(hass, data, {}, [], now=now) != baseline


@pytest.mark.parametrize(
    ("before", "after", "material"),
    [
        (
            {"forecasts": [{"Import Price": 0.2, "importPrice": 0.4}]},
            {"forecasts": [{"importPrice": 0.4, "Import Price": 0.2}]},
            True,
        ),
        ({"forecasts": [{"per_kwh": 1}]}, {"forecasts": [{"per_kwh": True}]}, True),
        ({"forecasts": [{"per_kwh": 1}]}, {"forecasts": ({"per_kwh": 1},)}, True),
        ({"issuedAt": "2026-06-27T00:00:00Z"}, {"issuedAt": "2026-06-26T23:20:00Z"}, True),
        ({}, {"forecastIssuedAt": "2026-06-27T00:00:00Z"}, True),
        ({"generated_at": "2026-06-27T00:00:00Z"}, {}, True),
        (
            {"generatedTime": "2026-06-27T00:00:00Z"},
            {"generatedTime": "2026-06-26T23:20:00Z"},
            True,
        ),
        (
            {"forecast_generated_at": "2026-06-27T00:00:00Z"},
            {"forecast_generated_at": "2026-06-26T23:20:00Z"},
            True,
        ),
        (
            {"forecasts": [{"per_kwh": 1, "diagnostic": "previous"}], "friendly_name": "previous"},
            {"forecasts": [{"per_kwh": 1, "diagnostic": "current"}], "friendly_name": "current"},
            False,
        ),
    ],
)
def test_tariff_fingerprint_and_listener_track_validation_inputs(monkeypatch, before, after, material):
    now = datetime(2026, 6, 27, tzinfo=UTC)
    data = {CONF_AMBER_IMPORT_PRICE: "sensor.price"}
    old = FakeState("0.2", before, last_updated=now)
    new = FakeState("0.2", after, last_updated=now)
    hass = FakeHass({"sensor.price": old})
    cached_tariffs = {}
    baseline = _decision_input_fingerprint(hass, data, {}, [], now=now, tariff_fingerprints=cached_tariffs)
    coordinator = _coordinator_for_runtime_services(entry_data=data, hass=hass)
    coordinator._schedule_next_boundary_refresh = Mock()
    coordinator._schedule_debounced_refresh = Mock()
    track = Mock(return_value=lambda: None)
    monkeypatch.setattr(coordinator_module, "async_track_state_change_event", track)
    coordinator.async_start_listeners()

    hass.states.values["sensor.price"] = new
    track.call_args.args[2](
        FakeEvent(
            "sensor.price",
            "0.2",
            "0.2",
            old_attributes=old.attributes,
            new_attributes=new.attributes,
        )
    )
    if material:
        coordinator._schedule_debounced_refresh.assert_called_once_with("state_change")
    else:
        coordinator._schedule_debounced_refresh.assert_not_called()
    updated_tariffs = {}
    updated = _decision_input_fingerprint(
        hass,
        data,
        {},
        [],
        now=now,
        tariff_fingerprints=updated_tariffs,
        previous_tariff_fingerprints=cached_tariffs,
    )
    assert (updated != baseline) is material
    assert (updated_tariffs["sensor.price"] is cached_tariffs["sensor.price"]) is not material


@pytest.mark.parametrize(
    "mutation",
    ["same_zero", "signed_zero", "same_nan", "changed_to_nan", "list_subclass", "dict_subclass"],
)
def test_cached_tariff_fingerprint_preserves_digest_distinctions(mutation):
    class ProviderList(list):
        pass

    now = datetime(2026, 6, 27, tzinfo=UTC)
    entity = "sensor.price"
    row = {"per_kwh": float("nan" if mutation == "same_nan" else "0")}
    attributes = {"forecasts": [row]}
    hass = FakeHass({entity: FakeState("0", attributes, last_updated=now)})
    data = {CONF_AMBER_IMPORT_PRICE: entity}
    initial = {}
    baseline = _decision_input_fingerprint(hass, data, {}, [], now=now, tariff_fingerprints=initial)
    if mutation == "signed_zero":
        row["per_kwh"] = -0.0
    elif mutation == "list_subclass":
        attributes["forecasts"] = ProviderList([row])
    elif mutation == "dict_subclass":
        attributes["forecasts"] = [OrderedDict(row)]
    elif mutation in {"same_nan", "changed_to_nan"}:
        row["per_kwh"] = float("nan")
    else:
        row["per_kwh"] = float("0")

    refreshed = _decision_input_fingerprint(hass, data, {}, [], now=now, previous_tariff_fingerprints=initial)
    assert refreshed == _decision_input_fingerprint(hass, data, {}, [], now=now)
    unchanged = mutation in {"same_zero", "same_nan", "dict_subclass"}
    assert (refreshed == baseline) is unchanged
    assert (
        coordinator_module._tariff_fingerprints_current(
            hass,
            initial,
            now=now,
            options={},
            export_entity=None,
        )
        is unchanged
    )


@pytest.mark.parametrize("mutation", ["unchanged", "changed", "oversized"])
def test_tariff_publication_rehashes_digestible_uncacheable_provider_payload(mutation):
    now = datetime(2026, 6, 27, tzinfo=UTC)
    entity = "sensor.price"
    row = OrderedDict(per_kwh=0.2)
    hass = FakeHass({entity: FakeState("0.2", {"forecasts": [row]}, last_updated=now)})
    initial = {}
    assert (
        _decision_input_fingerprint(
            hass,
            {CONF_AMBER_IMPORT_PRICE: entity},
            {},
            [],
            now=now,
            tariff_fingerprints=initial,
        )
        is not None
    )
    assert initial[entity].attributes is None
    if mutation == "changed":
        row["per_kwh"] = 0.3
    elif mutation == "oversized":
        row["per_kwh"] = "0" * 1_000

    assert coordinator_module._tariff_fingerprints_current(
        hass,
        initial,
        now=now,
        options={},
        export_entity=None,
    ) is (mutation == "unchanged")


def test_overrides_restored_only_when_active() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    overrides = _overrides_from_store(
        {
            "overrides": [
                {
                    "kind": "manual_hvac",
                    "source": "service",
                    "expires_at": (now + timedelta(minutes=5)).isoformat(),
                    "reason": "active",
                },
                {
                    "kind": "manual_hvac",
                    "source": "service",
                    "expires_at": (now - timedelta(minutes=5)).isoformat(),
                    "reason": "expired",
                },
                {
                    "kind": "manual_ev_charging",
                    "source": "button",
                    "expires_at": (now.replace(tzinfo=None) - timedelta(minutes=5)).isoformat(),
                    "reason": "legacy_naive_expired",
                },
                {
                    "kind": "manual_ev_charging",
                    "source": "button",
                    "expires_at": "not-a-timestamp",
                    "reason": "malformed_expiry",
                },
                {
                    "kind": "manual_hvac",
                    "source": "service",
                    "reason": "missing_expiry",
                },
            ]
        },
        now,
    )
    assert len(overrides) == 1
    assert overrides[0].reason == "active"


def test_unexpired_overrides_prunes_runtime_expiry_and_keeps_unbounded_values() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    active = Override(
        "manual_ev_charging",
        "button",
        now + timedelta(minutes=5),
        "manual_start",
    )
    unbounded = Override("manual_hvac", "service", None, "manual")
    expired = Override(
        "manual_ev_charging",
        "button",
        now.replace(tzinfo=None) - timedelta(minutes=5),
        "manual_stop",
    )

    assert _unexpired_overrides([expired, active, unbounded], now) == [
        active,
        unbounded,
    ]


def test_seconds_until_next_interval_boundary() -> None:
    assert (
        _seconds_until_next_interval_boundary(
            datetime(2026, 6, 27, 10, 3, 30, tzinfo=UTC),
            5,
        )
        == 90.0
    )
    assert (
        _seconds_until_next_interval_boundary(
            datetime(2026, 6, 27, 10, 5, 0, tzinfo=UTC),
            5,
        )
        == 300.0
    )
    assert (
        _seconds_until_next_interval_boundary(
            datetime(2026, 6, 27, 11, 20, 0, tzinfo=UTC),
            40,
        )
        == 2400.0
    )


def test_start_listeners_schedules_configured_boundary_refresh_without_entities(monkeypatch: object) -> None:
    calls: list[float] = []

    def fake_async_call_later(hass: object, delay: float, action: object) -> object:
        calls.append(delay)
        return lambda: None

    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_call_later",
        fake_async_call_later,
    )
    coordinator = _listener_coordinator_double()
    coordinator.hass = FakeHass()
    coordinator.entry = FakeEntry({}, {CONF_PLANNING_INTERVAL_MINUTES: 15})
    coordinator._boundary_cancel = None
    coordinator._debounce_cancel = None
    coordinator._unsub_listeners = []

    coordinator.async_start_listeners()

    assert len(calls) == 1
    assert 0 < calls[0] <= 900
    assert len(coordinator._unsub_listeners) == 2  # Recovery observer and retry cleanup.


def test_startup_auto_recovery_begins_only_after_home_assistant_started(monkeypatch: object) -> None:
    class Task:
        def __init__(self, *, done: bool = False) -> None:
            self.completed = done
            self.cancelled = False

        def done(self) -> bool:
            return self.completed

        def cancel(self) -> None:
            self.cancelled = True

    class Entry:
        def __init__(self) -> None:
            self.created = 0
            self.hass: object | None = None
            self.task_name: str | None = None
            self.task = Task()

        def async_create_background_task(self, hass: object, coroutine: object, name: str) -> Task:
            self.created += 1
            self.hass = hass
            self.task_name = name
            coroutine.close()
            return self.task

    callbacks: list[object] = []
    unsubscribed: list[bool] = []

    def at_started(hass: object, action: object) -> object:
        callbacks.append(action)
        return lambda: unsubscribed.append(True)

    monkeypatch.setattr(startup_recovery_module, "async_at_started", at_started)

    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.hass = object()
    coordinator.entry = Entry()
    coordinator._startup_auto_recovery_authorized = False
    coordinator._startup_auto_recovery_task = None
    coordinator._startup_auto_recovery_start_unsub = None
    coordinator._startup_recovery_wakeup = asyncio.Event()
    coordinator.store = FakeStore({"production": {"armed": True}})
    coordinator.executor = FakeExecutor()
    coordinator._async_update_startup_auto_recovery = AsyncMock()

    coordinator.async_start_startup_auto_recovery()
    assert coordinator.entry.created == 0

    coordinator._startup_auto_recovery_authorized = True
    coordinator.async_start_startup_auto_recovery()
    coordinator.async_start_startup_auto_recovery()
    assert coordinator.entry.created == 0
    assert len(callbacks) == 1

    asyncio.run(callbacks[0](coordinator.hass))
    assert coordinator.entry.created == 1
    assert coordinator.entry.hass is coordinator.hass
    assert coordinator.entry.task_name == "ha_energy_planner startup automatic-control recovery"
    coordinator._async_update_startup_auto_recovery.assert_awaited_once_with(
        "grace",
        successful_runs=0,
        required_runs=1,
        reason="startup_grace_in_progress",
        started=True,
    )

    coordinator._wake_startup_auto_recovery()
    assert coordinator._startup_recovery_wakeup.is_set()

    coordinator._tearing_down = False
    coordinator._debounce_cancel = None
    coordinator._boundary_cancel = None
    coordinator._ai_advice_task = None
    coordinator._unsub_listeners = []
    coordinator._begin_shutdown()
    assert coordinator.entry.task.cancelled is True
    assert coordinator._startup_auto_recovery_authorized is False


def test_start_listeners_retries_pending_load_training_when_source_appears(monkeypatch: object) -> None:
    tracked: list[tuple[list[str], object]] = []
    scheduled: list[tuple[float, object]] = []
    unsubscribed: list[str] = []

    def fake_track(hass: object, entity_ids: list[str], action: object) -> object:
        tracked.append((entity_ids, action))
        return lambda: unsubscribed.append(entity_ids[0])

    def fake_call_later(hass: object, delay: float, action: object) -> object:
        scheduled.append((delay, action))
        return lambda: None

    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_track_state_change_event",
        fake_track,
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_call_later",
        fake_call_later,
    )
    coordinator = _listener_coordinator_double()
    coordinator.hass = FakeHass({"sensor.house_load": "unavailable"})
    coordinator.entry = FakeEntry(
        {CONF_HOUSEHOLD_LOAD: "sensor.house_load"},
        {CONF_PLANNING_INTERVAL_MINUTES: 60},
    )
    coordinator._load_forecast_training_attempted = False
    coordinator._boundary_cancel = None
    coordinator._debounce_cancel = None
    coordinator._unsub_listeners = []
    coordinator._refresh_generation = 0
    coordinator._force_next_refresh = False

    coordinator.async_start_listeners()
    source_callback = tracked[0][1]
    source_callback(FakeEvent("sensor.house_load", "unavailable", "unknown"))
    assert len(scheduled) == 1

    source_callback(FakeEvent("sensor.house_load", "unknown", "1.2"))
    source_callback(FakeEvent("sensor.house_load", "1.2", "1.3"))

    assert tracked[0][0] == ["sensor.house_load"]
    assert unsubscribed == ["sensor.house_load"]
    assert len(coordinator._unsub_listeners) == 2  # Recovery observer and retry cleanup.
    assert len(scheduled) == 2
    assert scheduled[-1][0] == 0
    assert coordinator._refresh_generation == 1
    assert coordinator._force_next_refresh is True

    coordinator._load_forecast_training_attempted = True
    coordinator._start_load_forecast_source_listener(coordinator.entry_data)
    assert len(tracked) == 1


def test_start_listeners_closes_load_source_setup_race(monkeypatch: object) -> None:
    scheduled: list[float] = []
    unsubscribed: list[str] = []

    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_track_state_change_event",
        lambda hass, entity_ids, action: lambda: unsubscribed.append(entity_ids[0]),
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_call_later",
        lambda hass, delay, action: scheduled.append(delay) or (lambda: None),
    )
    coordinator = _listener_coordinator_double()
    coordinator.hass = FakeHass({"sensor.house_load": "1.2"})
    coordinator.entry = FakeEntry(
        {CONF_HOUSEHOLD_LOAD: "sensor.house_load"},
        {CONF_PLANNING_INTERVAL_MINUTES: 60},
    )
    coordinator._load_forecast_training_attempted = False
    coordinator._boundary_cancel = None
    coordinator._debounce_cancel = None
    coordinator._unsub_listeners = []
    coordinator._refresh_generation = 0
    coordinator._force_next_refresh = False

    coordinator.async_start_listeners()

    assert unsubscribed == ["sensor.house_load"]
    assert len(coordinator._unsub_listeners) == 2  # Recovery observer and retry cleanup.
    assert len(scheduled) == 2
    assert scheduled[-1] == 0
    assert coordinator._refresh_generation == 1
    assert coordinator._force_next_refresh is True


def test_coordinator_init_sets_runtime_state_without_real_data_update_coordinator(
    monkeypatch: object, caplog: object
) -> None:
    def fake_data_update_init(
        self: object, hass: object, *, logger: object, name: str, update_interval: object, config_entry: object
    ) -> None:
        self.hass = hass
        self.data = None

    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.DataUpdateCoordinator.__init__",
        fake_data_update_init,
    )
    store = FakeStore(
        {
            "overrides": [
                {
                    "kind": "manual_hvac",
                    "source": "store",
                    "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
                    "reason": "active",
                }
            ]
        }
    )
    entry = FakeEntry(
        {"amber_import_price_entity": "sensor.import"},
        {CONF_DEFAULT_READY_BY: "06:30", "ai_enabled": True},
    )

    coordinator = EnergyPlannerCoordinator(FakeHass(), entry, store)

    assert coordinator.entry is entry
    assert coordinator.store is store
    assert coordinator.ready_by == "06:30"
    assert coordinator.executor.entry_data == {"amber_import_price_entity": "sensor.import"}
    assert coordinator.executor.notification_grace_until is not None
    assert coordinator.executor.notification_grace_until > datetime.now(UTC)
    assert coordinator.planner_enabled is False
    assert coordinator.dry_run is True
    assert len(coordinator.overrides) == 1
    assert not any(record.levelno >= logging.WARNING for record in caplog.records)

    helper_coordinator = EnergyPlannerCoordinator(
        FakeHass({"input_boolean.override": "on"}),
        FakeEntry(
            {CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.override"},
            {"manual_hvac_override_minutes": 45},
        ),
        FakeStore(),
    )
    assert len(helper_coordinator.overrides) == 1
    helper_override = helper_coordinator.overrides[0]
    assert helper_override.kind == "manual_hvac"
    assert helper_override.source == "helper"
    assert helper_override.reason == "manual_override_helper_on"
    assert timedelta(minutes=44) < helper_override.expires_at - datetime.now(UTC) <= timedelta(minutes=45)

    legacy_helper_coordinator = EnergyPlannerCoordinator(
        FakeHass({"input_boolean.override": "on"}),
        FakeEntry(
            {CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.override"},
            {"manual_hvac_override_minutes": 30},
        ),
        FakeStore(
            {
                "overrides": [
                    {
                        "kind": "manual_hvac",
                        "source": "helper",
                        "expires_at": None,
                        "reason": "manual_override_helper_on",
                    }
                ]
            }
        ),
    )
    assert len(legacy_helper_coordinator.overrides) == 1
    assert legacy_helper_coordinator.overrides[0].expires_at is not None
    assert (
        timedelta(minutes=29)
        < (legacy_helper_coordinator.overrides[0].expires_at - datetime.now(UTC))
        <= timedelta(minutes=30)
    )

    expired_helper_coordinator = EnergyPlannerCoordinator(
        FakeHass({"input_boolean.override": "on"}),
        FakeEntry({CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.override"}),
        FakeStore(
            {
                "ownership": {
                    "manual_hvac_override_expires_at": "2000-01-01T00:00:00+00:00",
                }
            }
        ),
    )
    assert expired_helper_coordinator.overrides == []

    coordinator.entry.options["planner_enabled"] = "true"
    coordinator.entry.options["dry_run"] = "false"
    assert coordinator.planner_enabled is False
    assert coordinator.dry_run is True


def test_async_update_data_uses_lock_and_delay_save() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator._refresh_generation = 0
    coordinator._planner_lock = asyncio.Lock()
    coordinator.store = FakeStore()

    async def fake_locked(*, defer_execution: bool, defer_publication: bool) -> EnergyPlan:
        assert defer_execution and defer_publication
        return _plan("locked")

    coordinator._async_update_data_locked = fake_locked

    result = asyncio.run(coordinator._async_update_data())

    assert result.plan_id == "locked"
    assert coordinator.store.delay_entered is True
    assert coordinator.store.delay_exited is True


def test_async_update_data_schedules_device_execution_after_refresh_scopes_exit() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator._refresh_generation = 1
    coordinator._planner_lock = asyncio.Lock()
    coordinator.store = FakeStore()
    plan = _plan("deferred-execution")
    context = object()
    request = _PlanExecution(1, plan, context, {"planner_enabled": True})
    scheduled: list[object] = []

    async def fake_locked(*, defer_execution: bool, defer_publication: bool) -> EnergyPlan:
        assert defer_execution and defer_publication
        assert coordinator._planner_lock.locked() is True
        assert coordinator.store.delay_entered is True
        assert not hasattr(coordinator.store, "delay_exited")
        coordinator._deferred_plan_execution = request
        return plan

    def schedule(execution: object) -> None:
        assert coordinator._planner_lock.locked() is False
        assert coordinator.store.delay_exited is True
        scheduled.append(execution)

    coordinator._async_update_data_locked = fake_locked
    coordinator._schedule_plan_execution = schedule

    result = asyncio.run(coordinator._async_update_data())

    assert result is plan
    assert scheduled == [request]


def test_plan_execution_releases_refresh_lock_and_coalesces_newer_plans() -> None:
    async def scenario() -> list[str]:
        started = asyncio.Event()
        release = asyncio.Event()

        class TaskHass(FakeHass):
            def async_create_task(self, task: object) -> asyncio.Task[None]:
                return asyncio.create_task(task)  # type: ignore[arg-type]

        class BlockingExecutor(FakeExecutor):
            async def async_evaluate(
                self,
                plan: EnergyPlan,
                context: object,
                *,
                plan_is_current=None,
            ) -> PlanAction | None:
                self.evaluated.append((plan, context))
                if plan.plan_id == "first":
                    started.set()
                    await release.wait()
                return None

        coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
        coordinator.hass = TaskHass()
        coordinator.entry = FakeEntry({})
        coordinator.executor = BlockingExecutor()
        coordinator._planner_lock = asyncio.Lock()
        coordinator._command_lock = asyncio.Lock()
        coordinator._plan_execution_task = None
        coordinator._pending_plan_execution = None
        coordinator._tearing_down = False
        coordinator._refresh_generation = 1
        coordinator.async_update_listeners = lambda: None
        first = _plan("first")
        skipped = _plan("skipped")
        newest = _plan("newest")

        coordinator._schedule_plan_execution(_PlanExecution(1, first, object(), {}))
        execution_task = coordinator._plan_execution_task
        assert execution_task is not None
        await asyncio.wait_for(started.wait(), timeout=1)

        # Device confirmation may still be waiting, but input collection and
        # planning can immediately acquire the independent refresh lock.
        await asyncio.wait_for(coordinator._planner_lock.acquire(), timeout=0.1)
        coordinator._planner_lock.release()

        coordinator._refresh_generation = 2
        coordinator._schedule_plan_execution(_PlanExecution(2, skipped, object(), {}))
        coordinator._refresh_generation = 3
        coordinator._schedule_plan_execution(_PlanExecution(3, newest, object(), {}))
        release.set()
        await asyncio.wait_for(execution_task, timeout=1)
        return [plan.plan_id for plan, _context in coordinator.executor.evaluated]

    assert asyncio.run(scenario()) == ["first", "newest"]


def test_plan_execution_failure_does_not_strand_newer_plan_and_notifies() -> None:
    async def scenario() -> tuple[list[str], list[str]]:
        updates: list[str] = []

        class FailingExecutor(FakeExecutor):
            async def async_evaluate(
                self,
                plan: EnergyPlan,
                context: object,
                *,
                plan_is_current=None,
            ) -> PlanAction | None:
                self.evaluated.append((plan, context))
                if plan.plan_id == "failed":
                    coordinator._refresh_generation = 2
                    coordinator._pending_plan_execution = _PlanExecution(
                        2,
                        _plan("newer"),
                        object(),
                        {},
                    )
                    raise RuntimeError("unexpected executor failure")
                return None

        coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
        coordinator.entry = FakeEntry({})
        coordinator.executor = FailingExecutor()
        coordinator._command_lock = asyncio.Lock()
        coordinator._plan_execution_task = object()
        coordinator._pending_plan_execution = _PlanExecution(1, _plan("failed"), object(), {})
        coordinator._tearing_down = False
        coordinator._refresh_generation = 1
        coordinator.async_update_listeners = lambda: updates.append("updated")

        await coordinator._async_drain_plan_execution()
        evaluated = [plan.plan_id for plan, _context in coordinator.executor.evaluated]
        return evaluated, updates

    evaluated, updates = asyncio.run(scenario())

    assert evaluated == ["failed", "newer"]
    assert updates == ["updated", "updated"]


def test_start_listeners_handles_manual_ev_and_material_changes(monkeypatch: object) -> None:
    callbacks: list[object] = []
    scheduled: list[float] = []

    def fake_track(hass: object, entity_ids: list[str], callback: object) -> object:
        callbacks.append(callback)
        return lambda: scheduled.append(-1)

    def fake_call_later(hass: object, delay: float, action: object) -> object:
        scheduled.append(delay)
        return lambda: scheduled.append(-2)

    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_track_state_change_event",
        fake_track,
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_call_later",
        fake_call_later,
    )
    coordinator = _listener_coordinator_double()
    coordinator.hass = FakeHass({"input_boolean.scheduler": "off"})
    coordinator.entry = FakeEntry(
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_SOC: "sensor.ev_soc",
            "amber_import_price_entity": "sensor.price",
            CONF_ENPHASE_PROFILE: "select.system_profile",
        },
        {CONF_PLANNING_INTERVAL_MINUTES: 5},
    )
    coordinator.store = FakeStore(
        {
            "ownership": {},
            "execution_audit": [
                {
                    "result": "applied",
                    "asset": "daikin",
                    "attempted_at": datetime.now(UTC),
                    "desired_state": {"hvac_mode": "heat"},
                }
            ],
        }
    )
    coordinator._boundary_cancel = None
    coordinator._debounce_cancel = None
    coordinator._unsub_listeners = []
    coordinator._refresh_generation = 0

    synced = []
    coordinator.entry.data["ev_power_limit_entity"] = "number.limit"
    coordinator.executor = SimpleNamespace(
        hvac_mode_feedback=HvacModeFeedback(),
        sync_ev_grid_reservation=lambda **kwargs: synced.append(True),
    )
    coordinator.async_start_listeners()
    callback = callbacks[0]
    callback(FakeEvent("climate.daikin", "off", "heat"))
    assert coordinator.hass.created_tasks == []
    coordinator.store.data["execution_audit"] = []
    callback(FakeEvent("climate.daikin", "off", "heat"))
    callback(FakeEvent("sensor.ev_soc", "50", "51"))
    callback(
        FakeEvent(
            "sensor.price",
            "100",
            "100",
            old_attributes={"importPrice": {"2026-06-27T10:00:00+00:00": 0.2}},
            new_attributes={"importPrice": {"2026-06-27T10:00:00+00:00": 0.3}},
        )
    )

    assert len(coordinator.hass.created_tasks) == 1
    assert coordinator._refresh_generation == 1
    assert coordinator._debounce_cancel is not None
    assert len(scheduled) >= 2
    callback(FakeEvent("number.limit", "3", "4"))
    assert synced == [True]
    coordinator.pending_areas = ("hvac",)
    coordinator.executor.ev_start_limit_feedback = ("start", 6)
    confirmation = FakeEvent("number.limit", "4", "6")
    confirmation.data["new_state"] = SimpleNamespace(state="6", attributes={"ts": 1}, context=confirmation.context)
    generation = coordinator._refresh_generation
    pending = FakeEvent("number.limit", "4", "4")
    pending.data["new_state"] = SimpleNamespace(
        state="3.9999999",
        attributes={"pending": True},
        context=pending.context,
    )
    callback(pending)
    callback(confirmation)
    assert coordinator._refresh_generation == generation
    coordinator._last_non_manual_refresh_requested_at = coordinator_module.monotonic()
    coordinator._schedule_debounced_refresh("ai_provider_availability", debounce_seconds=0)
    assert coordinator._debounce_request.mode is coordinator_module._RefreshMode.IMMEDIATE
    coordinator._debounce_cancel()
    coordinator._debounce_cancel = None
    coordinator.pending_areas = ("ev",)
    coordinator.entry.options["material_change_threshold_percent"] = 10
    coordinator.data = _plan("stale-tariff")
    coordinator.data.input_issues = [f"{CONF_AMBER_IMPORT_PRICE}_stale"]
    generation = coordinator._refresh_generation
    callback(FakeEvent("sensor.ev_soc", "50", "51"))
    assert coordinator._refresh_generation == generation
    coordinator._last_non_manual_refresh_requested_at = coordinator_module.monotonic()
    callback(FakeEvent("sensor.ev_soc", "51", "51", old_attributes={"restored": True}))
    assert scheduled[-1] == 0
    assert coordinator._debounce_request.mode is coordinator_module._RefreshMode.IMMEDIATE
    coordinator.pending_areas = ()
    coordinator._schedule_debounced_refresh = Mock()
    coordinator.pending_areas = ("ev",)
    callback(FakeEvent("sensor.price", "100", "101"))
    coordinator._schedule_debounced_refresh.assert_called_once_with(
        "source_freshness",
        mode=coordinator_module._RefreshMode.IMMEDIATE,
        force=True,
        invalidate=False,
    )
    coordinator.pending_areas = ()
    coordinator._schedule_debounced_refresh.reset_mock()
    offered = {"options": ["AI Optimisation", "Full Backup", "Self-Consumption"]}
    callback(
        FakeEvent(
            "select.system_profile",
            "AI Optimisation",
            "AI Optimisation",
            old_attributes=offered,
            new_attributes=offered,
        )
    )
    coordinator._schedule_debounced_refresh.assert_not_called()
    callback(
        FakeEvent(
            "select.system_profile",
            "AI Optimisation",
            "AI Optimisation",
            old_attributes=offered,
            new_attributes={"options": ["AI Optimisation"]},
        )
    )
    coordinator._schedule_debounced_refresh.assert_called_once_with("enphase_profile_options_changed", force=True)


def test_start_listeners_queues_stop_for_unsolicited_ev_charging(
    monkeypatch: object,
) -> None:
    callbacks: list[object] = []
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_track_state_change_event",
        lambda hass, entity_ids, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_call_later",
        lambda hass, delay, action: lambda: None,
    )
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGING: "sensor.ev_charging"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
        },
        hass=FakeHass({"sensor.ev_charging": "connected"}),
        store_data={"production": {"armed": True}},
    )
    compensate = AsyncMock(return_value=None)
    coordinator._async_compensate_ev_auto_start = compensate

    coordinator.async_start_listeners()
    callbacks[0](FakeEvent("sensor.ev_charging", "connected", "charging"))

    compensate.assert_called_once_with(require_unowned=True, generation=0)
    assert len(coordinator.hass.created_tasks) == 1
    assert coordinator._ev_auto_start_compensation_pending is True


def test_start_listeners_queues_stop_for_initial_active_charging(
    monkeypatch: object,
) -> None:
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_track_state_change_event",
        lambda hass, entity_ids, callback: lambda: None,
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_call_later",
        lambda hass, delay, action: lambda: None,
    )
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGING: "sensor.ev_charging"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
        },
        hass=FakeHass({"sensor.ev_charging": "charging"}),
        store_data={"production": {"armed": True}},
    )
    compensate = AsyncMock(return_value=None)
    coordinator._async_compensate_ev_auto_start = compensate

    coordinator.async_start_listeners()

    compensate.assert_called_once_with(require_unowned=True, generation=0)
    assert len(coordinator.hass.created_tasks) == 1
    assert coordinator._ev_auto_start_compensation_pending is True


def test_start_listeners_initial_expected_start_clears_pending_retry(
    monkeypatch: object,
) -> None:
    cancelled: list[bool] = []
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_track_state_change_event",
        lambda hass, entity_ids, callback: lambda: None,
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_call_later",
        lambda hass, delay, action: lambda: None,
    )
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGING: "sensor.ev_charging"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
        },
        hass=FakeHass({"sensor.ev_charging": "charging"}),
        store_data={"production": {"armed": True}},
    )
    coordinator.executor.ev_start_feedback_expected_until = datetime.now(UTC) + timedelta(minutes=1)
    coordinator._ev_auto_start_compensation_pending = True
    coordinator._ev_auto_start_retry_cancel = lambda: cancelled.append(True)
    compensate = AsyncMock(return_value=None)
    coordinator._async_compensate_ev_auto_start = compensate

    coordinator.async_start_listeners()

    compensate.assert_not_called()
    assert coordinator.hass.created_tasks == []
    assert coordinator.executor.ev_start_feedback_expected_until is None
    assert coordinator._ev_auto_start_compensation_pending is False
    assert coordinator._ev_auto_start_retry_cancel is None
    assert cancelled == [True]


def test_start_listeners_does_not_stop_expected_planner_ev_start(
    monkeypatch: object,
) -> None:
    callbacks: list[object] = []
    cancelled: list[bool] = []
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_track_state_change_event",
        lambda hass, entity_ids, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_call_later",
        lambda hass, delay, action: lambda: None,
    )
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGING: "sensor.ev_charging", CONF_EV_CHARGER: "switch.ev"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
        },
        hass=FakeHass({"sensor.ev_charging": "connected"}),
        store_data={"production": {"armed": True}},
    )
    coordinator.executor.ev_start_feedback_expected_until = datetime.now(UTC) + timedelta(minutes=1)
    coordinator._ev_auto_start_compensation_pending = True
    coordinator._ev_auto_start_retry_cancel = lambda: cancelled.append(True)
    compensate = AsyncMock(return_value=None)
    coordinator._async_compensate_ev_auto_start = compensate

    coordinator.async_start_listeners()
    coordinator.pending_areas = ("hvac",)
    generation = coordinator._refresh_generation
    callbacks[0](FakeEvent("switch.ev", "off", "on"))
    callbacks[0](FakeEvent("sensor.ev_charging", "connected", "charging"))
    assert coordinator._refresh_generation == generation

    compensate.assert_not_called()
    assert coordinator.hass.created_tasks == []
    assert coordinator.executor.ev_start_feedback_expected_until is None
    assert coordinator._ev_auto_start_compensation_pending is False
    assert coordinator._ev_auto_start_retry_cancel is None
    assert cancelled == [True]


def test_start_listeners_stops_replug_auto_start_with_retained_ownership(
    monkeypatch: object,
) -> None:
    callbacks: list[object] = []
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_track_state_change_event",
        lambda hass, entity_ids, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_call_later",
        lambda hass, delay, action: lambda: None,
    )
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGING: "sensor.ev_charging"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
        },
        hass=FakeHass({"sensor.ev_charging": "connected"}),
        store_data={
            "production": {"armed": True},
            "ownership": {
                "ev_smart_charging_state": {CONF_EV_CHARGER: "off"},
                "ev_smart_charging_command_entity_id": "button.ev_start",
                "ev_smart_charging_control_topology": {CONF_EV_CHARGER: "button.ev_start"},
            },
        },
    )
    compensate = AsyncMock(return_value=None)
    coordinator._async_compensate_ev_auto_start = compensate

    coordinator.async_start_listeners()
    callbacks[0](FakeEvent("sensor.ev_charging", "connected", "charging"))

    compensate.assert_called_once_with(require_unowned=True, generation=0)
    assert len(coordinator.hass.created_tasks) == 1


@pytest.mark.parametrize("has_marker_callbacks", [True, False])
def test_start_listeners_handles_override_helper_and_takeover_zone_changes(
    monkeypatch: object,
    has_marker_callbacks: bool,
) -> None:
    callbacks: list[object] = []

    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_track_state_change_event",
        lambda hass, entity_ids, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_call_later",
        lambda hass, delay, action: (lambda: None),
    )
    coordinator = _listener_coordinator_double()
    coordinator.hass = FakeHass(
        {
            "input_boolean.override": "off",
            "switch.zone": "on",
            "climate.zone_temperature": FakeState(
                "heat",
                {"temperature": 20},
            ),
            "climate.daikin": "heat",
            "input_boolean.scheduler_change": "off",
        }
    )
    coordinator.entry = FakeEntry(
        {
            CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.override",
            CONF_CLIMATE_ZONES: ["switch.zone", "climate.zone_temperature"],
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
        },
        {CONF_PLANNING_INTERVAL_MINUTES: 5},
    )
    coordinator.store = FakeStore({"ownership": {"hvac_control": {"phase": "peak_coast"}}})
    coordinator.executor = FakeExecutor()
    if not has_marker_callbacks:
        coordinator.executor.mark_pending_hvac_manual_override = None
        coordinator.executor.mark_pending_hvac_zone_manual_override = None
    coordinator.overrides = []
    coordinator._boundary_cancel = None
    coordinator._debounce_cancel = None
    coordinator._unsub_listeners = []
    coordinator._refresh_generation = 0

    coordinator.async_start_listeners()
    callback = callbacks[0]
    callback(FakeEvent("input_boolean.override", "off", "on"))
    coordinator._manual_override_helper_guard = ("off", datetime.now(UTC) + timedelta(minutes=1))
    callback(FakeEvent("input_boolean.override", "on", "off"))
    assert coordinator._manual_override_helper_guard is None

    manual_changes: list[tuple[str, str | None, bool]] = []

    def capture_manual_change(
        reason: str,
        *,
        preserve_zone_entity_id: str | None = None,
        preserve_main_state: bool = False,
    ) -> object:
        manual_changes.append((reason, preserve_zone_entity_id, preserve_main_state))

        async def complete() -> None:
            return None

        return complete()

    coordinator._async_handle_manual_hvac_change = capture_manual_change
    callback(FakeEvent("switch.zone", "on", "off"))
    callback(
        FakeEvent(
            "climate.daikin",
            "heat",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 21},
        )
    )
    coordinator.executor.pending_hvac_desired_state = {
        "target_temperature": 21,
    }
    callback(
        FakeEvent(
            "climate.daikin",
            "heat",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 21},
        )
    )
    coordinator.executor.pending_hvac_desired_state.update(
        {
            "enable_zones": True,
            "configured_zones_only": True,
        }
    )
    callback(
        FakeEvent(
            "climate.zone_temperature",
            "heat",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 24},
        )
    )
    coordinator.executor.pending_hvac_desired_state = {
        "enable_zones": True,
        "configured_zones_only": False,
        "coupled_zone_feedback_expected": {
            "actuator_entity_id": "switch.zone",
            "context_id": "planner-context",
            "state": "on",
        },
    }
    callback(
        FakeEvent(
            "climate.zone_temperature",
            "off",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 20},
            context_id="planner-context",
        )
    )
    coordinator.hass.states.values["input_boolean.scheduler_change"] = "on"
    callback(
        FakeEvent(
            "climate.daikin",
            "heat",
            "heat",
            old_attributes={"temperature": 21},
            new_attributes={"temperature": 24},
        )
    )

    assert len(coordinator.hass.created_tasks) == 5
    assert coordinator.executor.pending_hvac_manual_overrides == (1 if has_marker_callbacks else 0)
    assert coordinator.executor.pending_hvac_manual_zone_overrides == (
        ["climate.zone_temperature"] if has_marker_callbacks else []
    )
    assert coordinator.executor.pending_hvac_desired_state == {
        "enable_zones": True,
        "configured_zones_only": False,
        "coupled_zone_feedback_expected": {
            "actuator_entity_id": "switch.zone",
            "context_id": "planner-context",
            "state": "on",
        },
        **({"manual_override_detected": True} if has_marker_callbacks else {}),
    }
    assert manual_changes == [
        ("climate_zone_changed", "switch.zone", False),
        ("daikin_state_changed", None, True),
        ("climate_zone_changed", "climate.zone_temperature", False),
        ("daikin_state_changed", None, True),
    ]

    startup = _listener_coordinator_double()
    startup.hass = FakeHass({"input_boolean.override": "on"})
    startup.entry = coordinator.entry
    startup.store = FakeStore({"ownership": {}})
    startup.executor = FakeExecutor()
    startup.overrides = []
    startup._boundary_cancel = None
    startup._debounce_cancel = None
    startup._unsub_listeners = []
    startup._refresh_generation = 0
    startup.async_start_listeners()
    assert len(startup.hass.created_tasks) == 1

    startup_off = _listener_coordinator_double()
    startup_off.hass = FakeHass({"input_boolean.override": "off"})
    startup_off.entry = coordinator.entry
    startup_off.store = FakeStore({"ownership": {}})
    startup_off.executor = FakeExecutor()
    startup_off.overrides = [
        Override(
            kind="manual_hvac",
            source="helper",
            expires_at=None,
            reason="manual_override_helper_on",
        )
    ]
    startup_off._boundary_cancel = None
    startup_off._debounce_cancel = None
    startup_off._unsub_listeners = []
    startup_off._refresh_generation = 0
    startup_off._async_handle_manual_override_helper = AsyncMock()
    startup_off.async_start_listeners()
    assert len(startup_off.hass.created_tasks) == 1
    startup_off._async_handle_manual_override_helper.assert_called_once_with(False)


def test_manual_override_and_zone_change_helpers_cover_invalid_events() -> None:
    entry_data = {
        CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.override",
        CONF_CLIMATE_ZONES: ["switch.zone"],
    }
    missing_new = FakeEvent("input_boolean.override", "off", "on")
    missing_new.data["new_state"] = None
    assert not _is_manual_override_helper_change(entry_data, missing_new)

    initial_on = FakeEvent("input_boolean.override", "off", "on")
    initial_on.data["old_state"] = None
    assert _is_manual_override_helper_change(entry_data, initial_on)
    assert not _is_manual_override_helper_change(entry_data, FakeEvent("input_boolean.override", "on", "on"))

    zone_event = FakeEvent("switch.zone", "on", "off")
    assert not _is_manual_hvac_zone_change(FakeHass(), entry_data, {"ownership": {}}, zone_event)
    assert _is_manual_hvac_zone_change(
        FakeHass(),
        entry_data,
        {"ownership": {"hvac_control": {"phase": "peak_coast"}}},
        zone_event,
    )
    assert not _is_manual_hvac_zone_change(
        FakeHass(),
        entry_data,
        {"ownership": {"hvac_control": {"phase": "peak_coast"}}},
        FakeEvent("switch.zone", "on", "on"),
    )
    zone_event.data["new_state"] = None
    assert not _is_manual_hvac_zone_change(
        FakeHass(),
        entry_data,
        {"ownership": {"hvac_control": {"phase": "peak_coast"}}},
        zone_event,
    )

    climate_entry_data = {CONF_CLIMATE_ZONES: ["climate.zone_temperature"]}
    climate_zone_event = FakeEvent(
        "climate.zone_temperature",
        "heat",
        "heat",
        old_attributes={"temperature": 21},
        new_attributes={"temperature": 22},
    )
    assert _is_manual_hvac_zone_change(
        FakeHass(),
        climate_entry_data,
        {"ownership": {"hvac_control": {"phase": "peak_coast"}}},
        climate_zone_event,
    )

    guarded_climate_entry_data = {
        **climate_entry_data,
        CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
    }
    assert _is_manual_hvac_zone_change(
        FakeHass({"input_boolean.scheduler_change": "on"}),
        guarded_climate_entry_data,
        {"ownership": {"hvac_control": {"phase": "peak_coast"}}},
        climate_zone_event,
    )


def test_obsolete_planner_result_does_not_save_or_execute() -> None:
    previous = _plan("previous")
    stale = _plan("stale")
    coordinator = _coordinator_for_commit(previous, current_generation=2)
    coordinator._load_recovery_pending = True
    coordinator._startup_recovery_wakeup = asyncio.Event()

    result = asyncio.run(
        coordinator._async_commit_plan_if_current(
            1,
            stale,
            SimpleNamespace(ev_evidence={"load_recovery_completed": True}),
            {"planner_enabled": True},
        )
    )

    assert result is previous
    assert coordinator.store.saved_plans == []
    assert coordinator.executor.evaluated == []
    assert coordinator._load_recovery_pending
    assert not coordinator._startup_recovery_wakeup.is_set()


def test_obsolete_planner_result_schedules_refresh_when_hass_present() -> None:
    previous = _plan("previous")
    stale = _plan("stale")
    coordinator = _coordinator_for_commit(previous, current_generation=2)
    coordinator.hass = FakeHass()

    result = asyncio.run(coordinator._async_commit_plan_if_current(1, stale, object(), {"planner_enabled": True}))

    assert result is previous
    assert len(coordinator.hass.created_tasks) == 1


def test_current_planner_result_saves_and_executes() -> None:
    plan = _plan("current")
    context = object()
    coordinator = _coordinator_for_commit(None, current_generation=3)

    result = asyncio.run(
        coordinator._async_commit_plan_if_current(
            3,
            plan,
            context,
            {"planner_enabled": True},
        )
    )

    assert result is plan
    assert coordinator.store.saved_plans == [plan]
    assert coordinator.executor.evaluated == [(plan, context)]
    assert coordinator.executor.options == {"planner_enabled": True}
    assert coordinator._last_decision_context is context


def test_current_planner_result_can_defer_execution_until_refresh_scopes_exit() -> None:
    plan = _plan("deferred-current")
    context = object()
    options = {"planner_enabled": True}
    coordinator = _coordinator_for_commit(None, current_generation=3)

    result = asyncio.run(
        coordinator._async_commit_plan_if_current(
            3,
            plan,
            context,
            options,
            execute=False,
        )
    )

    assert result is plan
    assert coordinator.store.saved_plans == [plan]
    assert coordinator.executor.evaluated == []
    assert coordinator._deferred_plan_execution == _PlanExecution(3, plan, context, options)


def test_plan_execution_scheduler_handles_teardown_and_tracks_admitted_task() -> None:
    plan = _plan("scheduled")
    request = _PlanExecution(1, plan, object(), {})
    coordinator = _coordinator_for_runtime_services()
    coordinator._plan_execution_task = None
    coordinator._pending_plan_execution = None
    coordinator._tearing_down = True

    coordinator._schedule_plan_execution(request)
    assert coordinator._pending_plan_execution is None

    coordinator._tearing_down = False
    coordinator._schedule_plan_execution(request)
    assert isinstance(coordinator._plan_execution_task, CompletedTask)
    assert coordinator._pending_plan_execution is request


def test_plan_execution_drain_and_executor_drop_stale_generations() -> None:
    coordinator = _coordinator_for_runtime_services()
    coordinator._plan_execution_task = object()
    coordinator._pending_plan_execution = _PlanExecution(1, _plan("stale-drain"), object(), {})
    coordinator._refresh_generation = 2

    asyncio.run(coordinator._async_drain_plan_execution())

    assert coordinator._plan_execution_task is None
    assert coordinator.executor.evaluated == []

    asyncio.run(
        coordinator._async_execute_plan_if_current(
            1,
            _plan("stale-direct"),
            object(),
            {},
        )
    )
    assert coordinator.executor.evaluated == []


@pytest.mark.parametrize("plan_uses_current_options", [False, True])
def test_queued_plan_rechecks_published_options_before_the_update_listener(plan_uses_current_options):
    async def run():
        owner = _coordinator_for_runtime_services(options={"grid_import_limit_kw": 10})
        plan = _plan("queued-before-config-listener")
        plan.actions = [_coordinated_action(plan, "ev-start", ActionAsset.EV, ActionKind.EV_START)]
        context = object()
        generation = owner._refresh_generation
        async with owner._command_lock:
            if plan_uses_current_options:
                owner.entry.options["grid_import_limit_kw"] = 2
            owner.data = await owner._async_commit_plan_if_current(
                generation,
                plan,
                context,
                owner.planner_options,
                execute=False,
            )
            owner._pending_plan_execution = owner._deferred_plan_execution
            drain = asyncio.create_task(owner._async_drain_plan_execution())
            await asyncio.sleep(0)
            assert not drain.done()
            owner.entry.options["grid_import_limit_kw"] = 2
            assert owner._refresh_generation == generation

        await drain
        assert owner.data is plan
        assert owner.executor.evaluated == ([(plan, context)] if plan_uses_current_options else [])

    asyncio.run(run())


@pytest.mark.parametrize("change", ["tariff_before_dispatch", "tariff_between_actions", "mapped_entity"])
def test_deferred_plan_rechecks_decision_inputs_before_device_actions(change):
    async def run():
        rows = [0.10, 0.20]
        tariff = FakeState("0.10", {"forecast": rows}, datetime.now(UTC))
        owner = _coordinator_for_runtime_services(
            entry_data={CONF_AMBER_IMPORT_PRICE: "sensor.tariff", CONF_EV_CHARGER: "switch.original_charger"},
            hass=FakeHass({"sensor.tariff": tariff}),
        )
        owner._schedule_debounced_refresh = Mock()
        generation = owner._refresh_generation
        manager = coordinator_module.InputManager(owner.hass, owner.entry_data, owner.planner_options)
        context = await manager.async_build_context()
        assert context is not None
        plan = _plan("deferred-inputs")
        first = _coordinated_action(plan, "ev-start", ActionAsset.EV, ActionKind.EV_START)
        second = _coordinated_action(plan, "hvac-start", ActionAsset.DAIKIN, ActionKind.SET_HVAC)
        plan.actions = [first, second]

        async def evaluate(action_plan, decision_context, *, plan_is_current=None):
            owner.executor.evaluated.append((action_plan, decision_context))
            rows[0] = 0.95
            return first

        if change == "tariff_between_actions":
            owner.executor.async_evaluate = evaluate
        async with owner._command_lock:
            owner.data = await owner._async_commit_plan_if_current(
                generation,
                plan,
                context,
                owner.planner_options,
                execute=False,
                mapped_entry_data=owner.entry_data,
                tariffs_current=manager.tariff_inputs_current,
            )
            assert owner.data is plan
            owner._pending_plan_execution = owner._deferred_plan_execution
            drain = asyncio.create_task(owner._async_drain_plan_execution())
            await asyncio.sleep(0)
            assert not drain.done()
            if change == "tariff_before_dispatch":
                rows[0] = 0.95
            if change == "mapped_entity":
                owner.entry.data[CONF_EV_CHARGER] = "switch.replacement_charger"
            assert owner.hass.states.get("sensor.tariff") is tariff
            assert owner._refresh_generation == generation

        await drain
        assert owner.executor.evaluated == ([(plan, context)] if change == "tariff_between_actions" else [])
        owner._schedule_debounced_refresh.assert_called_once_with("execution_inputs_changed", force=True)

    asyncio.run(run())


def test_startup_recovery_validation_commits_without_executing() -> None:
    plan = _plan("startup-validation")
    context = object()
    coordinator = _coordinator_for_commit(None, current_generation=3)
    coordinator._startup_auto_recovery_validation_active = True
    coordinator._last_startup_auto_recovery_validation = {
        "plan_id": plan.plan_id,
        "healthy": True,
        "safe": True,
        "violations": [],
        "committed": False,
    }

    result = asyncio.run(
        coordinator._async_commit_plan_if_current(
            3,
            plan,
            context,
            {"planner_enabled": True},
        )
    )

    assert result is plan
    assert coordinator.store.saved_plans == [plan]
    assert coordinator.executor.evaluated == []
    assert coordinator._last_startup_auto_recovery_validation["committed"] is True


def test_startup_recovery_validation_candidate_and_result_branches(monkeypatch: object) -> None:
    coordinator = _coordinator_for_runtime_services()
    plan = _plan("candidate")
    coordinator._startup_auto_recovery_validation_active = False
    coordinator._last_startup_auto_recovery_validation = None
    coordinator._record_startup_auto_recovery_validation_candidate(plan, [])
    assert coordinator._last_startup_auto_recovery_validation is None

    coordinator._startup_auto_recovery_validation_active = True
    coordinator._record_startup_auto_recovery_validation_candidate(plan, ["unsafe"])
    assert coordinator._last_startup_auto_recovery_validation == {
        "plan_id": "candidate",
        "healthy": True,
        "safe": True,
        "violations": ["unsafe"],
        "committed": False,
    }

    async def fail_refresh() -> None:
        raise RuntimeError("refresh failed")

    coordinator.async_refresh = fail_refresh
    coordinator.async_request_refresh = AsyncMock(side_effect=AssertionError("debounced refresh used"))
    assert asyncio.run(coordinator._async_run_startup_auto_recovery_validation()) == (
        False,
        "validation_refresh_failed",
    )

    async def no_commit() -> None:
        return None

    coordinator.async_refresh = no_commit
    assert asyncio.run(coordinator._async_run_startup_auto_recovery_validation()) == (
        False,
        "validation_plan_not_committed",
    )

    async def unsafe_commit() -> None:
        coordinator._last_startup_auto_recovery_validation = {
            "committed": True,
            "healthy": False,
            "safe": False,
            "violations": ["unsafe"],
        }

    coordinator.async_refresh = unsafe_commit
    assert asyncio.run(coordinator._async_run_startup_auto_recovery_validation()) == (
        False,
        "validation_plan_unsafe",
    )

    async def healthy_commit() -> None:
        coordinator._last_startup_auto_recovery_validation = {
            "committed": True,
            "healthy": True,
            "safe": True,
            "violations": [],
        }

    coordinator.async_refresh = healthy_commit
    blocked = {
        "entities": {"missing": [], "unavailable": []},
        "services": {"missing": [], "unavailable": []},
        "control_areas": {
            "required": ["ev"],
            "ready": ["ev"],
            "available": ["ev"],
            "confidence_eligible": ["ev"],
        },
        "discovery": {"ev": {"supported": True}},
        "recorder": {"available": True},
        "checks": [{"check": "control_not_paused", "ok": True}],
        "current_plan": {"safe": False},
    }
    monkeypatch.setattr(coordinator_module, "build_preflight_report", lambda hass, item: blocked)
    monkeypatch.setattr(startup_recovery_module, "build_preflight_report", lambda hass, item: blocked)
    assert asyncio.run(coordinator._async_run_startup_auto_recovery_validation()) == (
        False,
        "current_plan_unsafe",
    )
    blocked["current_plan"] = {"safe": True}
    assert asyncio.run(coordinator._async_run_startup_auto_recovery_validation()) == (
        True,
        "validation_succeeded",
    )
    coordinator.async_request_refresh.assert_not_awaited()


def test_teardown_discards_queued_current_planner_result() -> None:
    previous = _plan("previous")
    queued = _plan("queued-during-unload")
    coordinator = _coordinator_for_commit(previous, current_generation=3)
    coordinator._tearing_down = True

    result = asyncio.run(
        coordinator._async_commit_plan_if_current(
            3,
            queued,
            object(),
            {"planner_enabled": True},
        )
    )

    assert result is previous
    assert coordinator.store.saved_plans == []
    assert coordinator.executor.evaluated == []


def test_current_plan_evaluates_each_coordinated_action() -> None:
    plan = _plan("current-with-ev")
    now = plan.created_at
    higher_priority = PlanAction(
        action_id="hvac",
        plan_id=plan.plan_id,
        execute_not_before=now,
        execute_not_after=now + timedelta(minutes=5),
        asset=ActionAsset.DAIKIN,
        kind=ActionKind.SET_HVAC,
        desired_state={"hvac_mode": "heat"},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    ev_action = PlanAction(
        action_id="ev",
        plan_id=plan.plan_id,
        execute_not_before=now,
        execute_not_after=now + timedelta(minutes=5),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_SCHEDULE,
        desired_state={"charging_required_now": True},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan.actions = [higher_priority, ev_action]
    context = object()
    coordinator = _coordinator_for_commit(None, current_generation=3)

    result = asyncio.run(coordinator._async_commit_plan_if_current(3, plan, context, {"planner_enabled": True}))

    assert result is plan
    assert coordinator.executor.evaluated == [
        (plan, context),
        (replace(plan, actions=[ev_action]), context),
    ]


def test_current_plan_skips_safety_action_consumed_ahead_of_next_action() -> None:
    plan = _plan("current-with-release")
    now = plan.created_at
    ev_action = _coordinated_action(plan, "ev", ActionAsset.EV, ActionKind.EV_START)
    release_action = PlanAction(
        action_id="hvac-release",
        plan_id=plan.plan_id,
        execute_not_before=now,
        execute_not_after=now + timedelta(minutes=5),
        asset=ActionAsset.DAIKIN,
        kind=ActionKind.RELEASE_HVAC,
        desired_state={"release_reason": "comfort"},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan.actions = [ev_action, release_action]
    context = object()
    coordinator = _coordinator_for_commit(None, current_generation=3)

    class SafetySelectingExecutor(FakeExecutor):
        async def async_evaluate(
            self,
            evaluated_plan: EnergyPlan,
            evaluated_context: object,
            *,
            plan_is_current=None,
        ) -> PlanAction | None:
            await super().async_evaluate(evaluated_plan, evaluated_context)
            return release_action if len(evaluated_plan.actions) > 1 else None

    coordinator.executor = SafetySelectingExecutor()

    result = asyncio.run(coordinator._async_commit_plan_if_current(3, plan, context, {"planner_enabled": True}))

    assert result is plan
    assert coordinator.executor.evaluated == [
        (plan, context),
        (replace(plan, actions=[ev_action]), context),
    ]


def test_current_plan_stops_coordinated_actions_after_generation_changes() -> None:
    plan = _plan("current-with-follow-up")
    plan.actions = [
        _coordinated_action(plan, "first", ActionAsset.EV, ActionKind.EV_START),
        _coordinated_action(
            plan,
            "follow-up",
            ActionAsset.ENPHASE,
            ActionKind.SET_PROFILE,
        ),
    ]
    context = object()
    coordinator = _coordinator_for_commit(None, current_generation=3)
    coordinator.hass = FakeHass()

    class InvalidatingExecutor(FakeExecutor):
        async def async_evaluate(
            self,
            evaluated_plan: EnergyPlan,
            evaluated_context: object,
            *,
            plan_is_current=None,
        ) -> None:
            await super().async_evaluate(evaluated_plan, evaluated_context)
            coordinator._refresh_generation += 1

    coordinator.executor = InvalidatingExecutor()

    result = asyncio.run(
        coordinator._async_commit_plan_if_current(
            3,
            plan,
            context,
            {"planner_enabled": True},
        )
    )

    assert result is plan
    assert coordinator.executor.evaluated == [(plan, context)]
    assert len(coordinator.hass.created_tasks) == 1


def test_current_plan_stops_coordinated_actions_when_teardown_starts() -> None:
    plan = _plan("current-with-follow-up")
    plan.actions = [
        _coordinated_action(plan, "first", ActionAsset.EV, ActionKind.EV_START),
        _coordinated_action(
            plan,
            "follow-up",
            ActionAsset.ENPHASE,
            ActionKind.SET_PROFILE,
        ),
    ]
    context = object()
    coordinator = _coordinator_for_commit(None, current_generation=3)

    class TeardownExecutor(FakeExecutor):
        async def async_evaluate(
            self,
            evaluated_plan: EnergyPlan,
            evaluated_context: object,
            *,
            plan_is_current=None,
        ) -> None:
            await super().async_evaluate(evaluated_plan, evaluated_context)
            coordinator._tearing_down = True

    coordinator.executor = TeardownExecutor()

    result = asyncio.run(
        coordinator._async_commit_plan_if_current(
            3,
            plan,
            context,
            {"planner_enabled": True},
        )
    )

    assert result is plan
    assert coordinator.executor.evaluated == [(plan, context)]


def test_planner_options_include_runtime_ready_by_override() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.entry = FakeEntry({}, {CONF_DEFAULT_READY_BY: "07:00"})
    coordinator.ready_by = "08:30"

    assert coordinator.options[CONF_DEFAULT_READY_BY] == "07:00"
    assert coordinator.planner_options[CONF_DEFAULT_READY_BY] == "08:30"
    assert coordinator.entry.options[CONF_DEFAULT_READY_BY] == "07:00"


def test_ai_advice_is_rate_limited_to_five_minutes(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    monkeypatch.setattr(advice_runtime_module.dt_util, "utcnow", lambda: now)
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.store = FakeStore(
        {
            "ai_recommendations": [
                {
                    "created_at": (now - timedelta(seconds=120)).isoformat(),
                    "status": "accepted",
                    "service_called": "ai_task.generate_data",
                }
            ]
        }
    )
    context = SimpleNamespace(created_at=now)

    result, should_store = asyncio.run(coordinator._async_get_throttled_ai_advice(context, _plan("plan-1"), {}, {}))

    assert should_store is False
    assert result.status == "skipped"
    assert result.rejected_reason == "ai_rate_limited"
    assert result.service_called is None
    assert result.rejected_detail["retry_after_seconds"] == 180


def test_ai_advice_notification_messages_cover_each_result() -> None:
    assert (
        _ai_advice_notification_message(
            AIAdviceResult(
                "accepted",
                {"outcome": "no_action_needed", "summary": "The current plan is healthy."},
                None,
                "ai_task.generate_data",
            )
        )
        == "**No action needed.**\n\nThe current plan is healthy."
    )

    action_message = _ai_advice_notification_message(
        AIAdviceResult(
            "accepted",
            {
                "outcome": "action_required",
                "summary": "The PV forecast needs attention.",
                "affected_item": "pv_forecast_entity",
                "problem": "Forecast data is stale.",
                "next_step": "Check the mapped forecast entity.",
                "expected_benefit": "Planning can use current solar data.",
                "verification": "Run Explain again after the entity updates.",
            },
            None,
            "ai_task.generate_data",
        )
    )
    assert "**Affected item:** PV forecast input" in action_message
    assert "**Next step:** Check the mapped forecast entity." in action_message

    assert (
        _ai_advice_notification_message(
            AIAdviceResult(
                "rejected",
                {},
                "ai_response_not_json",
                "ai_task.generate_data",
                {"message": "The provider returned invalid data."},
            )
        )
        == "**No explanation available.**\n\nThe provider returned invalid data."
    )
    assert _ai_advice_notification_message(AIAdviceResult("rejected", {}, "unknown", None, {})).endswith(
        "The AI response was not usable. Try again."
    )


def test_ai_advice_notification_failure_does_not_discard_result(caplog: pytest.LogCaptureFixture) -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.hass = SimpleNamespace()
    asyncio.run(coordinator._async_notify_ai_advice("No notification service."))

    async def fail_notification(*args: object, **kwargs: object) -> None:
        raise RuntimeError("notification failed")

    coordinator.hass = SimpleNamespace(services=SimpleNamespace(async_call=fail_notification))
    coordinator.entry = FakeEntry({})
    with caplog.at_level(logging.WARNING):
        asyncio.run(coordinator._async_notify_ai_advice("Still preserve the result."))

    assert "Could not publish the Energy Planner explanation notification" in caplog.text


def test_ai_advice_notification_is_deferred_during_startup(monkeypatch: object) -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.hass = FakeHass()
    coordinator.hass.data = {}
    coordinator.hass.state = CoreState.starting
    coordinator.entry = FakeEntry({})
    start_callbacks: list[Any] = []
    monkeypatch.setattr(
        notifications_module,
        "async_at_started",
        lambda hass_arg, callback: start_callbacks.append(callback) or (lambda: None),
    )

    asyncio.run(coordinator._async_notify_ai_advice("Startup result."))

    assert coordinator.hass.services.calls == []
    coordinator.hass.state = CoreState.running
    asyncio.run(start_callbacks[0](coordinator.hass))
    assert coordinator.hass.services.calls[0][2]["message"] == "Startup result."


def test_manual_ai_advice_button_schedules_fresh_current_plan(monkeypatch: object) -> None:
    @dataclass
    class CurrentContext:
        created_at: datetime

    now = datetime(2026, 8, 8, tzinfo=UTC)
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.entry = FakeEntry(
        {CONF_AI_TASK_ENTITY: "ai_task.local"},
        {CONF_AI_ENABLED: False},
    )
    coordinator.hass = FakeHass()
    coordinator.store = FakeStore({"ai_recommendations": []})
    coordinator.data = _plan("manual-ai")
    coordinator._last_decision_context = CurrentContext(created_at=coordinator.data.created_at)
    coordinator._ai_advice_task = None
    coordinator._ai_advice_pending_fingerprint = None
    coordinator._ai_advice_pending_reason = None
    coordinator.async_update_listeners = lambda: None
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)

    asyncio.run(coordinator.async_request_ai_advice())

    assert len(coordinator.hass.created_tasks) == 1
    assert coordinator._ai_advice_pending_reason == "request_in_flight"
    assert coordinator._ai_current_plan_safe is True
    assert coordinator.hass.services.calls == [
        (
            "persistent_notification",
            "create",
            {
                "title": "Energy Planner: explanation",
                "message": "Preparing an explanation for the current plan…",
                "notification_id": "ha_energy_planner_ai_explanation_entry-1",
            },
            False,
        )
    ]

    coordinator._ai_advice_task = SimpleNamespace(done=lambda: False)
    asyncio.run(coordinator.async_request_ai_advice())
    assert len(coordinator.hass.created_tasks) == 1
    assert coordinator.hass.services.calls[-1][2]["message"] == "An explanation is already being prepared."


def test_manual_ai_advice_button_rejects_missing_config_unsafe_plan_and_rate_limit(
    monkeypatch: object,
) -> None:
    @dataclass
    class CurrentContext:
        created_at: datetime

    now = datetime(2026, 8, 8, tzinfo=UTC)
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.entry = FakeEntry({}, {})
    coordinator.hass = FakeHass()
    coordinator.store = FakeStore({"ai_recommendations": []})
    coordinator.data = _plan("manual-ai-errors")
    coordinator._last_decision_context = CurrentContext(created_at=now)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)

    with pytest.raises(HomeAssistantError, match="no AI Task entity"):
        asyncio.run(coordinator.async_request_ai_advice())

    coordinator.entry.data[CONF_AI_TASK_ENTITY] = "ai_task.local"
    coordinator.data = None
    with pytest.raises(HomeAssistantError, match="no current plan"):
        asyncio.run(coordinator.async_request_ai_advice())

    coordinator.data = _plan("manual-ai-errors")
    coordinator.data.health = InputHealth.UNSAFE
    with pytest.raises(HomeAssistantError, match="current plan is unsafe"):
        asyncio.run(coordinator.async_request_ai_advice())

    coordinator.data.health = InputHealth.HEALTHY
    coordinator.store.data["ai_recommendations"] = [
        {"created_at": now.isoformat(), "service_called": "ai_task.generate_data"}
    ]
    with pytest.raises(HomeAssistantError, match="rate limited"):
        asyncio.run(coordinator.async_request_ai_advice())

    messages = [call[2]["message"] for call in coordinator.hass.services.calls]
    assert messages == [
        "**Explanation unavailable.**\n\nNo AI Task entity is configured.",
        "**Explanation unavailable.**\n\nNo current plan is available.",
        "**Explanation unavailable.**\n\nThe current plan is unsafe or has zero confidence.",
        "**Explanation unavailable.**\n\nTry again in 300 seconds.",
    ]


def test_ai_advice_runs_after_rate_limit_window(monkeypatch: object) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    monkeypatch.setattr(advice_runtime_module.dt_util, "utcnow", lambda: now)
    calls = 0

    class FakeAIAdvisor:
        def __init__(self, hass: object, entry_data: dict[str, object], options: dict[str, object]) -> None:
            pass

        async def async_get_advice(self, context: object, plan: EnergyPlan) -> AIAdviceResult:
            nonlocal calls
            calls += 1
            return AIAdviceResult(
                status="accepted",
                accepted={"confidence": 0.8},
                rejected_reason=None,
                rejected_detail={},
                service_called="ai_task.generate_data",
            )

    monkeypatch.setattr("custom_components.ha_energy_planner.advice_runtime.LocalAIAdvisor", FakeAIAdvisor)
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.hass = FakeHass()
    coordinator.store = FakeStore(
        {
            "ai_recommendations": [
                {
                    "created_at": (now - timedelta(seconds=301)).isoformat(),
                    "status": "accepted",
                    "service_called": "ai_task.generate_data",
                }
            ]
        }
    )
    context = SimpleNamespace(created_at=now)

    result, should_store = asyncio.run(coordinator._async_get_throttled_ai_advice(context, _plan("plan-1"), {}, {}))

    assert calls == 1
    assert should_store is True
    assert result.status == "accepted"


def test_manual_ai_advice_forces_refresh_for_unchanged_plan(monkeypatch: object) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    monkeypatch.setattr(advice_runtime_module.dt_util, "utcnow", lambda: now)
    plan = _plan("force-ai")
    fingerprint = _material_plan_fingerprint(plan)
    calls = 0

    class FakeAIAdvisor:
        def __init__(self, hass: object, entry_data: dict[str, object], options: dict[str, object]) -> None:
            pass

        async def async_get_advice(self, context: object, built_plan: EnergyPlan) -> AIAdviceResult:
            nonlocal calls
            calls += 1
            return AIAdviceResult(
                "accepted",
                {"outcome": "no_action_needed", "summary": "The current plan needs no changes."},
                None,
                "ai_task.generate_data",
            )

    monkeypatch.setattr(advice_runtime_module, "LocalAIAdvisor", FakeAIAdvisor)
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.hass = FakeHass()
    coordinator.store = FakeStore(
        {
            "ai_recommendations": [
                {
                    "created_at": (now - timedelta(minutes=6)).isoformat(),
                    "status": "accepted",
                    "plan_fingerprint": fingerprint,
                    "service_called": "ai_task.generate_data",
                }
            ]
        }
    )

    reused, should_store = asyncio.run(
        coordinator._async_get_throttled_ai_advice(SimpleNamespace(created_at=now), plan, {}, {})
    )
    refreshed, forced_store = asyncio.run(
        coordinator._async_get_throttled_ai_advice(
            SimpleNamespace(created_at=now),
            plan,
            {},
            {},
            force_current_plan=True,
        )
    )

    assert reused.rejected_reason == "ai_plan_unchanged"
    assert should_store is False
    assert refreshed.status == "accepted"
    assert forced_store is True
    assert calls == 1

    now += timedelta(minutes=6)
    coordinator._ai_advice_fingerprint = fingerprint
    coordinator._ai_current_plan_fingerprint = fingerprint
    coordinator._ai_current_plan_safe = True
    coordinator._ai_advice_pending_fingerprint = fingerprint
    coordinator._ai_advice_pending_reason = "request_in_flight"
    coordinator._planner_lock = asyncio.Lock()
    coordinator._last_phase_durations = {}
    coordinator.async_update_listeners = lambda: None
    asyncio.run(
        coordinator._async_run_ai_advice(
            SimpleNamespace(created_at=now + timedelta(minutes=6)),
            plan,
            {},
            {},
            fingerprint,
            force_current_plan=True,
        )
    )
    assert coordinator.store.ai_recommendations[-1]["status"] == "accepted"
    assert calls == 2
    assert coordinator.hass.services.calls[-1][2]["message"] == (
        "**No action needed.**\n\nThe current plan needs no changes."
    )


def test_ai_advice_skips_unsafe_or_zero_confidence_plan() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.store = FakeStore({"ai_recommendations": []})
    plan = _plan("unsafe")
    plan.health = InputHealth.UNSAFE
    plan.confidence = 0

    result, should_store = asyncio.run(
        coordinator._async_get_throttled_ai_advice(SimpleNamespace(created_at=plan.created_at), plan, {}, {})
    )

    assert should_store is False
    assert result.rejected_reason == "ai_skipped_unsafe_plan"

    plan.health = InputHealth.HEALTHY
    plan.status = "unsafe"
    result, should_store = asyncio.run(
        coordinator._async_get_throttled_ai_advice(SimpleNamespace(created_at=plan.created_at), plan, {}, {})
    )
    assert should_store is False
    assert result.rejected_reason == "ai_skipped_unsafe_plan"


def test_plan_refresh_never_starts_ai_and_cancels_an_obsolete_manual_request() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    cancelled: list[bool] = []
    updates: list[str] = []
    current = _plan("current")
    coordinator._ai_advice_task = SimpleNamespace(
        done=lambda: False,
        cancel=lambda: cancelled.append(True),
    )
    coordinator._ai_advice_fingerprint = _material_plan_fingerprint(current)
    coordinator._ai_advice_pending_fingerprint = coordinator._ai_advice_fingerprint
    coordinator._ai_advice_pending_reason = "request_in_flight"
    coordinator.async_update_listeners = lambda: updates.append("updated")

    coordinator._sync_ai_request_to_plan(current)
    assert cancelled == []

    replacement = _plan("replacement")
    replacement.preview = [{"import_price": 0.42}]
    coordinator._sync_ai_request_to_plan(replacement)

    assert cancelled == [True]
    assert coordinator._ai_advice_pending_fingerprint is None
    assert coordinator._ai_current_plan_fingerprint == _material_plan_fingerprint(replacement)
    assert updates == []

    coordinator._ai_advice_task = None
    unsafe = _plan("unsafe")
    unsafe.health = InputHealth.UNSAFE
    coordinator._sync_ai_request_to_plan(unsafe)
    assert coordinator._ai_current_plan_safe is False
    assert coordinator._ai_current_plan_fingerprint is None


def test_background_ai_rechecks_committed_plan_under_planner_lock() -> None:
    async def scenario() -> None:
        coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
        coordinator.hass = FakeHass()
        coordinator.entry = FakeEntry({})
        coordinator.store = FakeStore({"ai_recommendations": []})
        coordinator._planner_lock = asyncio.Lock()
        coordinator._last_phase_durations = {}
        coordinator.async_update_listeners = lambda: None
        plan = _plan("safe-race")
        fingerprint = _material_plan_fingerprint(plan)
        coordinator._ai_advice_fingerprint = fingerprint
        coordinator._ai_current_plan_fingerprint = fingerprint
        coordinator._ai_current_plan_safe = True

        async def accepted(*args: object, **kwargs: object) -> tuple[AIAdviceResult, bool]:
            return AIAdviceResult("accepted", {"confidence": 0.8}, None, "ai_task.generate_data"), True

        coordinator._async_get_throttled_ai_advice = accepted
        async with coordinator._planner_lock:
            task = asyncio.create_task(
                coordinator._async_run_ai_advice(
                    SimpleNamespace(created_at=plan.created_at),
                    plan,
                    {},
                    {"ai_enabled": True},
                    fingerprint,
                    force_current_plan=True,
                )
            )
            await asyncio.sleep(0)
            coordinator._ai_current_plan_safe = False
            coordinator._ai_current_plan_fingerprint = None
        await task

        assert coordinator.store.ai_recommendations == []
        assert "plan changed" in coordinator.hass.services.calls[-1][2]["message"].lower()

    asyncio.run(scenario())


@pytest.mark.parametrize("provider_replaced", [False, True])
def test_cancelled_manual_ai_request_clears_only_its_own_pending_state(provider_replaced: bool) -> None:
    async def scenario() -> None:
        coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
        coordinator.hass = FakeHass()
        entry_data = {CONF_AI_TASK_ENTITY: "ai_task.original"}
        coordinator.entry = FakeEntry(dict(entry_data))
        coordinator._ai_advice_pending_fingerprint = "fingerprint"
        coordinator._ai_advice_pending_reason = "request_in_flight"
        coordinator._last_phase_durations = {}
        coordinator.async_update_listeners = lambda: None

        async def cancelled(*args: object, **kwargs: object) -> tuple[AIAdviceResult, bool]:
            if provider_replaced:
                coordinator.entry.data[CONF_AI_TASK_ENTITY] = "ai_task.replacement"
                coordinator._set_ai_advice_pending("fingerprint", "replacement_request")
            raise asyncio.CancelledError

        coordinator._async_get_throttled_ai_advice = cancelled
        task = asyncio.create_task(
            coordinator._async_run_ai_advice(
                SimpleNamespace(created_at=datetime(2026, 6, 27, tzinfo=UTC)),
                _plan("cancelled"),
                entry_data,
                {},
                "fingerprint",
                force_current_plan=True,
            )
        )
        coordinator._ai_advice_task = task
        with pytest.raises(asyncio.CancelledError):
            await task

        assert coordinator._ai_advice_task is None
        if provider_replaced:
            assert coordinator._ai_advice_pending_reason == "replacement_request"
            assert not coordinator.hass.services.calls
        else:
            assert coordinator._ai_advice_pending_fingerprint is None
            assert "plan changed" in coordinator.hass.services.calls[-1][2]["message"].lower()

    asyncio.run(scenario())


def test_planner_owned_control_feedback_uses_grace_evidence() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    daikin_event = FakeEvent("climate.daikin", "off", "heat", new_attributes={"temperature": 21})
    enphase_event = FakeEvent("select.enphase", "AI Optimisation", "Full Backup")
    entry_data = {
        "daikin_climate_entity": "climate.daikin",
        "climate_zone_entities": ["switch.zone", "climate.zone_temperature"],
        "enphase_profile_entity": "select.enphase",
    }
    assert not _coupled_zone_entity_ids_match("invalid", "climate.zone_temperature")
    assert not _coupled_zone_entity_ids_match("climate.zone", "switch.zone")

    assert not _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent(
            "climate.zone_temperature",
            "off",
            "heat",
            new_attributes={"temperature": 21},
        ),
        now,
        pending_hvac_desired_state={
            "enable_zones": True,
            "target_temperature": 21,
            "configured_zones_only": True,
        },
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {
            "execution_audit": [
                {
                    "result": "applied",
                    "asset": "daikin",
                    "attempted_at": now,
                    "desired_state": {
                        "enable_zones": True,
                        "target_temperature": 21,
                        "configured_zones_only": True,
                    },
                }
            ]
        },
        FakeEvent(
            "climate.zone_temperature",
            "heat",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 21},
        ),
        now,
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {
            "execution_audit": [
                {
                    "result": "applied",
                    "asset": "daikin",
                    "attempted_at": now,
                    "desired_state": {
                        "enable_zones": True,
                        "target_temperature": 21,
                        "configured_zones_only": True,
                    },
                }
            ]
        },
        FakeEvent(
            "climate.zone_temperature",
            "heat",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 21},
        ),
        now,
    )
    unsynchronized_zone_event = FakeEvent(
        "climate.zone_temperature",
        "heat",
        "heat",
        old_attributes={"temperature": 20},
        new_attributes={"temperature": 21},
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        unsynchronized_zone_event,
        now,
        pending_hvac_desired_state={
            "enable_zones": True,
            "target_temperature": 21,
            "configured_zones_only": False,
        },
    )
    assert (
        _pending_zone_hvac_manual_change_entity_id(
            entry_data,
            unsynchronized_zone_event,
            {
                "enable_zones": True,
                "target_temperature": 21,
                "configured_zones_only": False,
            },
        )
        == "climate.zone_temperature"
    )
    coupled_zone_on_event = FakeEvent(
        "climate.zone_temperature",
        "off",
        "heat",
        old_attributes={"temperature": 20},
        new_attributes={"temperature": 20},
        context_id="planner-context",
    )
    coupled_zone_pending = {
        "enable_zones": True,
        "configured_zones_only": False,
        "coupled_zone_feedback_expected": {
            "actuator_entity_id": "switch.zone",
            "context_id": "planner-context",
            "state": "on",
        },
    }
    assert _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        coupled_zone_on_event,
        now,
        pending_hvac_desired_state=coupled_zone_pending,
    )
    assert (
        _pending_zone_hvac_manual_change_entity_id(
            entry_data,
            coupled_zone_on_event,
            coupled_zone_pending,
        )
        is None
    )
    pair_only_coupled_event = FakeEvent(
        "climate.zone_temperature",
        "off",
        "heat",
        old_attributes={"temperature": 20},
        new_attributes={"temperature": 20},
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        pair_only_coupled_event,
        now,
        pending_hvac_desired_state=coupled_zone_pending,
    )
    ambiguous_entry_data = {
        **entry_data,
        "climate_zone_entities": [
            "switch.zone",
            "climate.zone_temperature",
            "climate.zone_bedrooms_temperature",
        ],
    }
    assert not _is_planner_owned_control_feedback(
        ambiguous_entry_data,
        {"execution_audit": []},
        pair_only_coupled_event,
        now,
        pending_hvac_desired_state=coupled_zone_pending,
    )
    assert (
        _pending_zone_hvac_manual_change_entity_id(
            ambiguous_entry_data,
            pair_only_coupled_event,
            coupled_zone_pending,
        )
        == "climate.zone_temperature"
    )
    assert _is_planner_owned_control_feedback(
        ambiguous_entry_data,
        {"execution_audit": []},
        coupled_zone_on_event,
        now,
        pending_hvac_desired_state=coupled_zone_pending,
    )
    missing_coupled_old_state = FakeEvent(
        "climate.zone_temperature",
        "off",
        "heat",
        context_id="planner-context",
    )
    missing_coupled_old_state.data["old_state"] = None
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        missing_coupled_old_state,
        now,
        pending_hvac_desired_state=coupled_zone_pending,
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        coupled_zone_on_event,
        now,
        pending_hvac_desired_state={
            "coupled_zone_feedback_expected": {
                "context_id": "planner-context",
                "state": "invalid",
            }
        },
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent(
            "climate.zone_temperature",
            "off",
            "off",
            context_id="planner-context",
        ),
        now,
        pending_hvac_desired_state=coupled_zone_pending,
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        coupled_zone_on_event,
        now,
        pending_hvac_desired_state={
            "enable_zones": True,
            "configured_zones_only": False,
        },
    )
    unrelated_manual_zone_event = FakeEvent(
        "climate.zone_temperature",
        "off",
        "heat",
        old_attributes={"temperature": 20},
        new_attributes={"temperature": 20},
        context_id="manual-context",
        context_user_id="user-1",
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        unrelated_manual_zone_event,
        now,
        pending_hvac_desired_state=coupled_zone_pending,
    )
    assert (
        _pending_zone_hvac_manual_change_entity_id(
            entry_data,
            unrelated_manual_zone_event,
            coupled_zone_pending,
        )
        == "climate.zone_temperature"
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent(
            "climate.zone_temperature",
            "heat",
            "off",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 20},
            parent_context_id="planner-context",
        ),
        now,
        pending_hvac_desired_state={
            "restore_zones": {
                "switch.zone": "off",
                "climate.zone_temperature": {"target_temperature": 20},
            },
            "configured_zones_only": False,
            "coupled_zone_feedback_expected": {
                "actuator_entity_id": "switch.zone",
                "context_id": "planner-context",
                "state": "off",
            },
        },
    )
    mismatched_coupled_feedback = FakeEvent(
        "climate.zone_temperature",
        "off",
        "heat",
        old_attributes={"temperature": 20, "fan_mode": "auto"},
        new_attributes={"temperature": 20, "fan_mode": "high"},
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        mismatched_coupled_feedback,
        now,
        pending_hvac_desired_state=coupled_zone_pending,
    )
    assert (
        _pending_zone_hvac_manual_change_entity_id(
            entry_data,
            mismatched_coupled_feedback,
            coupled_zone_pending,
        )
        == "climate.zone_temperature"
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent(
            "climate.zone_temperature",
            "off",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 19},
        ),
        now,
        pending_hvac_desired_state=coupled_zone_pending,
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {
            "execution_audit": [
                {
                    "result": "applied",
                    "asset": "daikin",
                    "attempted_at": now,
                    "desired_state": {
                        "enable_zones": True,
                        "target_temperature": 21,
                        "configured_zones_only": False,
                    },
                }
            ]
        },
        FakeEvent(
            "climate.zone_temperature",
            "heat",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 21},
        ),
        now,
    )

    assert _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent("switch.zone", "on", "off"),
        now,
        pending_hvac_desired_state={"restore_zones": {"switch.zone": "off"}},
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent(
            "climate.zone_temperature",
            "heat",
            "heat",
            old_attributes={"temperature": 23},
            new_attributes={"temperature": 20},
        ),
        now,
        pending_hvac_desired_state={
            "restore_zones": {
                "climate.zone_temperature": {"target_temperature": 20},
            }
        },
    )
    mismatched_zone_event = FakeEvent(
        "climate.zone_temperature",
        "heat",
        "heat",
        old_attributes={"temperature": 20},
        new_attributes={"temperature": 24},
    )
    pending_zone_restore = {
        "restore_zones": {
            "climate.zone_temperature": {"target_temperature": 20},
        }
    }
    assert not _matches_pending_zone_hvac_feedback(
        {"target_temperature": 20},
        mismatched_zone_event,
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        mismatched_zone_event,
        now,
        pending_hvac_desired_state=pending_zone_restore,
    )
    assert (
        _pending_zone_hvac_manual_change_entity_id(
            entry_data,
            mismatched_zone_event,
            pending_zone_restore,
        )
        == "climate.zone_temperature"
    )
    assert not _matches_pending_zone_hvac_feedback(
        {"target_temperature": 20},
        FakeEvent(
            "climate.zone_temperature",
            "heat",
            "heat",
            old_attributes={"temperature": 20, "fan_mode": "auto"},
            new_attributes={"temperature": 20, "fan_mode": "high"},
        ),
    )
    assert (
        _pending_zone_hvac_manual_change_entity_id(
            entry_data,
            SimpleNamespace(
                data={
                    "entity_id": "switch.zone",
                    "old_state": None,
                    "new_state": SimpleNamespace(state="on", attributes={}),
                }
            ),
            {"enable_zones": True},
        )
        is None
    )
    unchanged_switch_event = FakeEvent("switch.zone", "on", "on")
    assert (
        _pending_zone_hvac_manual_change_entity_id(
            entry_data,
            unchanged_switch_event,
            {"enable_zones": True},
        )
        is None
    )
    assert (
        _pending_zone_hvac_manual_change_entity_id(
            entry_data,
            FakeEvent("switch.zone", "on", "off"),
            {"restore_zones": {"switch.zone": "off"}},
        )
        is None
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent("switch.zone", "off", "on"),
        now,
        pending_hvac_desired_state={"enable_zones": True},
    )
    assert (
        _pending_zone_hvac_manual_change_entity_id(
            entry_data,
            FakeEvent("switch.zone", "off", "on"),
            {"enable_zones": False},
        )
        == "switch.zone"
    )
    assert (
        _pending_zone_hvac_manual_change_entity_id(
            entry_data,
            FakeEvent("switch.zone", "on", "off"),
            {"enable_zones": True},
        )
        == "switch.zone"
    )
    assert (
        _pending_zone_hvac_manual_change_entity_id(
            entry_data,
            FakeEvent("switch.zone", "off", "on"),
            {"enable_zones": True},
        )
        is None
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {
            "execution_audit": [
                {
                    "result": "applied",
                    "asset": "daikin",
                    "attempted_at": now,
                    "desired_state": {"enable_zones": True},
                }
            ]
        },
        FakeEvent("switch.zone", "off", "on"),
        now,
    )

    assert _is_planner_owned_control_feedback(
        entry_data,
        {
            "execution_audit": [
                {
                    "result": "applied",
                    "asset": "daikin",
                    "attempted_at": now - timedelta(seconds=30),
                    "desired_state": {"hvac_mode": "heat", "target_temperature": 21},
                }
            ]
        },
        daikin_event,
        now,
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {
            "execution_audit": [
                {
                    "result": "applied",
                    "asset": "daikin",
                    "attempted_at": now,
                    "desired_state": {
                        "hvac_mode": "heat",
                        "target_temperature": 21,
                        "configured_zones_only": True,
                    },
                }
            ]
        },
        FakeEvent(
            "climate.daikin",
            "off",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 21},
        ),
        now,
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {
            "execution_audit": [
                {
                    "result": "applied",
                    "asset": "daikin",
                    "attempted_at": now,
                    "desired_state": {
                        "target_temperature": 21,
                        "configured_zones_only": True,
                    },
                }
            ]
        },
        FakeEvent(
            "climate.daikin",
            "heat",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 21},
        ),
        now,
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent(
            "climate.daikin",
            "heat",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 21},
        ),
        now,
        pending_hvac_desired_state={
            "target_temperature": 21,
            "configured_zones_only": True,
        },
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent(
            "climate.daikin",
            "off",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 21},
        ),
        now,
        pending_hvac_desired_state={
            "hvac_mode": "heat",
            "target_temperature": 21,
            "configured_zones_only": True,
        },
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent(
            "climate.daikin",
            "heat",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 21},
        ),
        now,
        pending_hvac_desired_state={"target_temperature": 21},
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent(
            "climate.daikin",
            "heat",
            "heat",
            old_attributes={"temperature": 21},
            new_attributes={"temperature": 24},
        ),
        now,
        pending_hvac_desired_state={"target_temperature": 21},
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent(
            "climate.daikin",
            "heat",
            "heat",
            old_attributes={"temperature": 23},
            new_attributes={"temperature": 20},
        ),
        now,
        pending_hvac_desired_state={
            "restore_main": {
                "hvac_mode": "off",
                "target_temperature": 20,
            }
        },
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent(
            "climate.daikin",
            "off",
            "cool",
            new_attributes={"temperature": 20},
        ),
        now,
        pending_hvac_desired_state={
            "hvac_mode": "heat",
            "target_temperature": 21,
            "turn_on_feedback_expected": True,
        },
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent(
            "climate.daikin",
            "off",
            "cool",
            new_attributes={"temperature": 20},
        ),
        now,
        pending_hvac_desired_state={
            "hvac_mode": "heat",
            "target_temperature": 21,
        },
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent(
            "climate.daikin",
            "heat",
            "cool",
            new_attributes={"temperature": 21},
        ),
        now,
        pending_hvac_desired_state={
            "hvac_mode": "heat",
            "target_temperature": 21,
        },
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent(
            "climate.daikin",
            "heat",
            "off",
            new_attributes={"temperature": 21},
        ),
        now,
        pending_hvac_desired_state={
            "hvac_mode": "heat",
            "target_temperature": 21,
        },
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent(
            "climate.daikin",
            "cool",
            "heat",
            new_attributes={"temperature": 21},
        ),
        now,
        pending_hvac_desired_state={
            "hvac_mode": "heat",
            "target_temperature": 21,
        },
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        FakeEvent(
            "climate.daikin",
            "heat",
            "cool",
            new_attributes={"temperature": 20},
        ),
        now,
        pending_hvac_desired_state={
            "restore_main": {
                "hvac_mode": "off",
                "target_temperature": 20,
                "rollback_active_hvac_mode": "cool",
            }
        },
    )

    assert _matches_pending_main_hvac_feedback(
        {"target_temp_low": 20, "target_temp_high": 25},
        FakeEvent(
            "climate.daikin",
            "heat_cool",
            "heat_cool",
            old_attributes={"target_temp_low": 19, "target_temp_high": 24},
            new_attributes={"target_temp_low": 20.0, "target_temp_high": 25.0},
        ),
    )
    assert not _matches_pending_main_hvac_feedback(
        {"target_temp_low": 20, "target_temp_high": 25},
        FakeEvent(
            "climate.daikin",
            "heat_cool",
            "heat_cool",
            old_attributes={"target_temp_low": 19, "target_temp_high": 24},
            new_attributes={"target_temp_low": 20, "target_temp_high": 26},
        ),
    )
    assert not _matches_pending_main_hvac_feedback(
        {"target_temperature": 21},
        FakeEvent(
            "climate.daikin",
            "heat",
            "heat",
            old_attributes={"fan_mode": "auto"},
            new_attributes={"fan_mode": "high"},
        ),
    )
    missing_old_state = FakeEvent("climate.daikin", "heat", "heat")
    missing_old_state.data["old_state"] = None
    assert not _is_pending_main_hvac_manual_change(
        entry_data,
        missing_old_state,
        {"target_temperature": 21},
    )
    missing_new_state = FakeEvent("climate.daikin", "heat", "heat")
    missing_new_state.data["new_state"] = None
    assert not _matches_pending_main_hvac_feedback(
        {"target_temperature": 21},
        missing_new_state,
    )
    assert not _matches_pending_main_hvac_feedback(
        {"target_temperature": 21},
        FakeEvent("climate.daikin", "heat", "heat"),
    )
    assert not _matches_pending_main_hvac_feedback(
        {},
        FakeEvent(
            "climate.daikin",
            "heat",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 21},
        ),
    )
    assert not _matches_pending_main_hvac_feedback(
        {"target_temperature": 21},
        FakeEvent(
            "climate.daikin",
            "heat",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": "invalid"},
        ),
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {
            "execution_audit": [
                {
                    "result": "applied",
                    "asset": "daikin",
                    "attempted_at": now,
                    "desired_state": {"target_temperature": 21},
                }
            ]
        },
        FakeEvent(
            "climate.daikin",
            "heat",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 21},
        ),
        now,
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {
            "execution_audit": [
                {
                    "result": "applied",
                    "asset": "daikin",
                    "attempted_at": now,
                    "desired_state": {"hvac_mode": "heat"},
                }
            ]
        },
        FakeEvent(
            "climate.daikin",
            "heat",
            "heat",
            old_attributes={"temperature": 20},
            new_attributes={"temperature": 22},
        ),
        now,
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {
            "execution_audit": [
                {
                    "result": "applied",
                    "asset": "daikin",
                    "attempted_at": now,
                    "desired_state": {"target_temperature": 21},
                }
            ]
        },
        FakeEvent(
            "climate.daikin",
            "heat",
            "heat",
            old_attributes={"temperature": 20, "fan_mode": "auto"},
            new_attributes={"temperature": 21, "fan_mode": "quiet"},
        ),
        now,
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        {
            "execution_audit": [
                {
                    "result": "applied",
                    "asset": "enphase",
                    "attempted_at": now - timedelta(seconds=30),
                    "desired_state": {"profile": "Full Backup"},
                }
            ]
        },
        enphase_event,
        now,
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {
            "execution_audit": [
                {
                    "result": "failed",
                    "asset": "enphase",
                    "attempted_at": now - timedelta(seconds=10),
                    "desired_state": {"profile": "Full Backup"},
                }
            ],
            "command_rate_limits": {"enphase:set_profile": now},
        },
        enphase_event,
        now,
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {"execution_audit": []},
        SimpleNamespace(data={"entity_id": "climate.daikin", "new_state": None}),
        now,
    )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {
            "execution_audit": [
                {
                    "result": "applied",
                    "asset": "daikin",
                    "attempted_at": now - timedelta(minutes=5),
                    "desired_state": {"hvac_mode": "heat"},
                },
                {
                    "result": "applied",
                    "asset": "daikin",
                    "attempted_at": now,
                    "desired_state": "bad",
                },
            ]
        },
        daikin_event,
        now,
    )
    for observed_temperature in (22, "bad"):
        assert not _is_planner_owned_control_feedback(
            entry_data,
            {
                "execution_audit": [
                    {
                        "result": "applied",
                        "asset": "daikin",
                        "attempted_at": now,
                        "desired_state": {"hvac_mode": "heat", "target_temperature": 21},
                    }
                ]
            },
            FakeEvent(
                "climate.daikin",
                "off",
                "heat",
                new_attributes={"temperature": observed_temperature},
            ),
            now,
        )
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {
            "execution_audit": [
                {
                    "result": "applied",
                    "asset": "daikin",
                    "attempted_at": now - timedelta(seconds=10),
                    "desired_state": {"hvac_mode": "cool"},
                }
            ]
        },
        daikin_event,
        now,
    )


def test_manual_ai_cached_skip_and_failure_are_bounded() -> None:
    async def scenario() -> None:
        coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
        coordinator.hass = FakeHass()
        coordinator.entry = FakeEntry({})
        coordinator._ai_advice_task = None
        coordinator._ai_advice_fingerprint = None
        coordinator._last_phase_durations = {}
        coordinator._planner_lock = asyncio.Lock()
        coordinator.async_update_listeners = lambda: None
        plan = _plan("cached")
        fingerprint = _material_plan_fingerprint(plan)
        coordinator.store = FakeStore(
            {"ai_recommendations": [{"status": "accepted", "rejected_detail": {"plan_fingerprint": fingerprint}}]}
        )
        context = SimpleNamespace(created_at=plan.created_at)

        async def skipped(*args: object) -> tuple[AIAdviceResult, bool]:
            return AIAdviceResult("skipped", {}, "rate_limited", None), False

        coordinator._async_get_throttled_ai_advice = skipped
        coordinator._ai_advice_fingerprint = fingerprint
        await coordinator._async_run_ai_advice(context, plan, {}, {"ai_enabled": True}, fingerprint)
        assert coordinator.store.ai_recommendations == []

        async def failed(*args: object, **kwargs: object) -> tuple[AIAdviceResult, bool]:
            raise RuntimeError("provider failed")

        coordinator._async_get_throttled_ai_advice = failed
        await coordinator._async_run_ai_advice(
            context,
            plan,
            {},
            {"ai_enabled": True},
            fingerprint,
            force_current_plan=True,
        )
        assert coordinator.store.ai_recommendations == []
        assert "could not be completed" in coordinator.hass.services.calls[-1][2]["message"]

    asyncio.run(scenario())


def test_rate_limited_manual_ai_clears_pending_without_automatic_retry() -> None:
    async def scenario() -> None:
        coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
        coordinator.hass = FakeHass()
        coordinator.entry = FakeEntry({})
        coordinator.store = FakeStore({"ai_recommendations": []})
        coordinator._planner_lock = asyncio.Lock()
        coordinator._last_phase_durations = {}
        coordinator._ai_advice_task = None
        coordinator._ai_advice_pending_fingerprint = None
        coordinator._ai_advice_pending_reason = None
        updates: list[str] = []
        coordinator.async_update_listeners = lambda: updates.append("updated")
        plan = _plan("rate-limited")
        context = SimpleNamespace(created_at=plan.created_at)
        fingerprint = _material_plan_fingerprint(plan)
        coordinator.data = plan
        coordinator._last_decision_context = context
        coordinator._ai_advice_fingerprint = fingerprint
        coordinator._ai_current_plan_fingerprint = fingerprint
        coordinator._ai_current_plan_safe = True

        async def rate_limited(*args: object, **kwargs: object) -> tuple[AIAdviceResult, bool]:
            return (
                AIAdviceResult(
                    "skipped",
                    {},
                    "ai_rate_limited",
                    None,
                    {"retry_after_seconds": 42},
                ),
                False,
            )

        coordinator._async_get_throttled_ai_advice = rate_limited
        await coordinator._async_run_ai_advice(
            context,
            plan,
            {},
            {},
            fingerprint,
            force_current_plan=True,
        )

        assert coordinator._ai_advice_pending_fingerprint is None
        assert coordinator._ai_advice_pending_reason is None
        assert updates == ["updated"]
        assert "No explanation available" in coordinator.hass.services.calls[-1][2]["message"]

    asyncio.run(scenario())


def test_changed_plan_cancels_stale_manual_ai_request() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    cancelled: list[bool] = []
    coordinator._ai_advice_pending_fingerprint = "old"
    coordinator._ai_advice_pending_reason = "request_in_flight"
    coordinator._ai_advice_task = SimpleNamespace(done=lambda: False, cancel=lambda: cancelled.append(True))
    coordinator._ai_advice_fingerprint = "old"
    coordinator.async_update_listeners = lambda: None
    plan = _plan("changed")

    coordinator._sync_ai_request_to_plan(plan)

    assert cancelled == [True]
    assert coordinator._ai_advice_pending_fingerprint is None


def test_background_ai_discards_result_for_replaced_fingerprint() -> None:
    async def scenario() -> None:
        coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
        coordinator.hass = FakeHass()
        coordinator.entry = FakeEntry({})
        coordinator.store = FakeStore({"ai_recommendations": []})
        coordinator._planner_lock = asyncio.Lock()
        coordinator._last_phase_durations = {}
        coordinator._ai_advice_task = None
        coordinator.async_update_listeners = lambda: None
        plan = _plan("replaced")
        fingerprint = _material_plan_fingerprint(plan)
        coordinator._ai_advice_fingerprint = "newer"
        coordinator._ai_current_plan_fingerprint = fingerprint
        coordinator._ai_current_plan_safe = True
        coordinator._ai_advice_pending_fingerprint = fingerprint
        coordinator._ai_advice_pending_reason = "request_in_flight"

        async def accepted(*args: object, **kwargs: object) -> tuple[AIAdviceResult, bool]:
            return AIAdviceResult("accepted", {"confidence": 0.8}, None, "ai_task.generate_data"), True

        coordinator._async_get_throttled_ai_advice = accepted
        await coordinator._async_run_ai_advice(
            SimpleNamespace(created_at=plan.created_at),
            plan,
            {},
            {"ai_enabled": True},
            fingerprint,
            force_current_plan=True,
        )

        assert coordinator.store.ai_recommendations == []
        assert coordinator._ai_advice_pending_fingerprint is None
        assert "plan changed" in coordinator.hass.services.calls[-1][2]["message"].lower()

    asyncio.run(scenario())


def test_material_ai_fingerprint_changes_with_forecast_preview_and_cost() -> None:
    first = _plan("generated-1")
    first.preview = [{"import_price": 0.1, "pv_forecast_kw": 1.0}]
    first.estimated_daily_cost = 2.5
    second = _plan("generated-2")
    second.preview = [{"import_price": 0.2, "pv_forecast_kw": 1.0}]
    second.estimated_daily_cost = 2.5

    assert _material_plan_fingerprint(first) != _material_plan_fingerprint(second)
    second.preview = [{"valid_at": "2026-06-27T00:05:00+00:00", "import_price": 0.1, "pv_forecast_kw": 1.0}]
    first.preview = [{"valid_at": "2026-06-27T00:00:00+00:00", "import_price": 0.1, "pv_forecast_kw": 1.0}]
    assert _material_plan_fingerprint(first) == _material_plan_fingerprint(second)


def test_ai_advice_reuses_unchanged_material_plan() -> None:
    plan = _plan("new-generated-id")
    fingerprint = _material_plan_fingerprint(plan)
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.store = FakeStore(
        {"ai_recommendations": [{"status": "accepted", "rejected_detail": {"plan_fingerprint": fingerprint}}]}
    )

    result, should_store = asyncio.run(
        coordinator._async_get_throttled_ai_advice(SimpleNamespace(created_at=plan.created_at), plan, {}, {})
    )

    assert should_store is False
    assert result.rejected_reason == "ai_plan_unchanged"


def test_ai_fingerprint_lookup_and_decision_fingerprint_edges() -> None:
    assert _latest_ai_plan_fingerprint("bad") is None
    assert _latest_ai_plan_fingerprint([{"ignored": True}, "bad"]) is None
    assert _latest_ai_plan_fingerprint(["bad", {"status": "accepted", "plan_fingerprint": "top-level"}]) == "top-level"
    assert (
        _latest_ai_plan_fingerprint([{"status": "accepted", "rejected_detail": {"plan_fingerprint": "nested"}}])
        == "nested"
    )
    hass = FakeHass({"sensor.price": "0.25"})
    present = _decision_input_fingerprint(
        hass,
        {"amber_import_price_entity": "sensor.price"},
        {CONF_PLANNING_INTERVAL_MINUTES: 5},
        [],
        now=datetime(2026, 6, 27, tzinfo=UTC),
    )
    missing = _decision_input_fingerprint(
        FakeHass(),
        {"amber_import_price_entity": "sensor.price"},
        {CONF_PLANNING_INTERVAL_MINUTES: 5},
        [],
        now=datetime(2026, 6, 27, tzinfo=UTC),
    )
    assert present != missing


def test_decision_fingerprint_bounds_large_forecast_attributes() -> None:
    from custom_components.ha_energy_planner.forecasts import MAX_FORECAST_SOURCE_ROWS

    now = datetime(2026, 6, 27, tzinfo=UTC)
    origin = now - timedelta(minutes=5 * (MAX_FORECAST_SOURCE_ROWS + 10))
    rows = [
        {"valid_at": (origin + timedelta(minutes=5 * index)).isoformat(), "value": index}
        for index in range(MAX_FORECAST_SOURCE_ROWS + 300)
    ]
    state = FakeState("0", {"forecast": rows}, last_updated=now)
    hass = FakeHass({"sensor.price": state})
    entry_data = {CONF_PV_FORECAST: "sensor.price"}
    first = _decision_input_fingerprint(hass, entry_data, {}, [], now=now)
    rows[0]["value"] = "inside-fingerprint-limit"
    assert _decision_input_fingerprint(hass, entry_data, {}, [], now=now) != first
    first = _decision_input_fingerprint(hass, entry_data, {}, [], now=now)
    rows[MAX_FORECAST_SOURCE_ROWS + 10]["value"] = "outside-fingerprint-limit"
    assert _decision_input_fingerprint(hass, entry_data, {}, [], now=now) == first
    state.last_updated = now + timedelta(seconds=2)
    assert _decision_input_fingerprint(hass, entry_data, {}, [], now=now) != first
    nested: Any = "leaf"
    for _ in range(7):
        nested = {"forecast": nested}
    hass.states.values["sensor.price"] = FakeState("0", {"forecast": nested})
    assert _decision_input_fingerprint(hass, entry_data, {}, [], now=now)


def test_material_change_detects_changed_tail_outside_fingerprint_row_cap() -> None:
    from custom_components.ha_energy_planner.forecasts import MAX_FORECAST_SOURCE_ROWS

    rows = [{"value": index} for index in range(MAX_FORECAST_SOURCE_ROWS + 1)]
    old = FakeState("0", {"forecast": deepcopy(rows)})
    rows[-1]["value"] = "changed"
    new = FakeState("0", {"forecast": rows})
    assert coordinator_module._material_attributes_changed(old, new)


@pytest.mark.parametrize("layout", ["long_list", "long_time_map", "nested_list", "too_deep", "invalid_offset"])
def test_tariff_fingerprint_tracks_the_supported_nesting_and_bounds(monkeypatch, layout):
    from custom_components.ha_energy_planner.forecasts import MAX_FORECAST_SOURCE_ROWS

    now = datetime(2026, 6, 27, tzinfo=UTC)
    current = {"valid_at": now.isoformat(), "price": 0.2}
    if layout in {"nested_list", "too_deep", "invalid_offset"}:
        forecast: Any = [current]
        if layout == "invalid_offset":

            class BrokenOffset(tzinfo):
                def utcoffset(self, dt: datetime | None) -> timedelta:
                    raise ValueError("Invalid provider UTC offset")

            forecast = [{"value": {"start_time": now.replace(tzinfo=BrokenOffset())}}]
        for _ in range(7 if layout == "too_deep" else 4):
            forecast = {"data": forecast}
    else:
        history_times = [
            (now - timedelta(minutes=30 * offset)).isoformat() for offset in range(MAX_FORECAST_SOURCE_ROWS, 0, -1)
        ]
        if layout == "long_list":
            forecast = [{"valid_at": at, "price": 0.1} for at in history_times] + [current]
        else:
            forecast = {**dict.fromkeys(history_times, 0.1), now.isoformat(): current}

    entity = "sensor.import_tariff"
    attributes = {"forecast": forecast}
    if layout in {"too_deep", "invalid_offset"}:
        # Valid native rows take precedence over the malformed convenience forecast.
        attributes["detailedForecast"] = [current]
    provider_state = FakeState("0.2", attributes, now)
    owner = _coordinator_for_runtime_services(
        entry_data={CONF_AMBER_IMPORT_PRICE: entity},
        hass=FakeHass({entity: provider_state}),
    )
    owner._schedule_plan_execution = Mock()
    owner._schedule_tariff_validity_retry = Mock()
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)

    async def refresh_twice():
        owner.data = await owner._async_update_data()
        assert owner._last_decision_context.slots[0].import_price == pytest.approx(0.2)
        fingerprint = owner._last_decision_fingerprint
        assert (fingerprint is not None) == (layout == "nested_list")

        # The provider changes a live row without issuing a new State event.
        current["price"] = 0.6
        assert owner.hass.states.get(entity) is provider_state
        owner.data = await owner._async_update_data()
        assert owner._last_decision_context.slots[0].import_price == pytest.approx(0.6)
        assert owner._refresh_counters["computed"] == 2
        if layout == "nested_list":
            assert owner._last_decision_fingerprint != fingerprint

    asyncio.run(refresh_twice())


@pytest.mark.parametrize("excess", ["integer", "text", "fields"])
def test_refresh_validates_keyed_tariffs_beyond_the_fingerprint_budget(monkeypatch, excess):
    from custom_components.ha_energy_planner.forecasts import MAX_FORECAST_SOURCE_ROWS

    now = datetime(2026, 6, 27, tzinfo=UTC)
    entity = "sensor.import_tariff"

    def row(start):
        return {
            "valid_at": start.isoformat(),
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(minutes=30)).isoformat(),
            "duration": 30,
            "per_kwh": 0.2,
            "import_price": 0.2,
            "unit": "$/kWh",
            "unit_of_measurement": "$/kWh",
        }

    current = row(now)
    rows = [current]
    if excess == "fields":
        rows.extend(row(now - timedelta(minutes=30 * offset)) for offset in range(1, MAX_FORECAST_SOURCE_ROWS))
    else:
        current["duration"] = 1 << 15_000 if excess == "integer" else "9" * 257
    state = FakeState("0.2", {"import_price": rows}, now)
    owner = _coordinator_for_runtime_services(
        entry_data={CONF_AMBER_IMPORT_PRICE: entity},
        hass=FakeHass({entity: state}),
    )
    owner._schedule_plan_execution = Mock()
    owner._schedule_tariff_validity_retry = Mock()
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)

    async def refresh():
        owner.data = await owner._async_update_data()
        assert owner.data is not None
        assert owner._last_decision_fingerprint is None
        expected_price = 0.2 if excess == "fields" else None
        assert owner._last_decision_context.slots[0].import_price == expected_price

    asyncio.run(refresh())


class _ProviderTariffField(StrEnum):
    DETAILED_FORECAST = "detailedForecast"


@pytest.mark.parametrize("alias", ["detailedForecast", "detailed_forecast", _ProviderTariffField.DETAILED_FORECAST])
def test_tariff_fingerprint_diagnostic_uses_canonical_field_name(alias: str) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    entity = "sensor.import_tariff"
    hass = FakeHass({entity: FakeState("0.2", {alias: [{"per_kwh": "9" * 257}]}, now)})
    issues: dict[str, dict[str, str]] = {}
    _decision_input_fingerprint(
        hass,
        {CONF_AMBER_IMPORT_PRICE: entity},
        {},
        [],
        now=now,
        tariff_fingerprint_issues=issues,
    )
    field, native_type, reason = (
        ("detailed_forecast", "_ProviderTariffField", "unsupported_type")
        if type(alias) is _ProviderTariffField
        else ("detailed_forecast[0].per_kwh", "str", "scalar_size_limit")
    )
    assert issues == {entity: {"entity_id": entity, "field": field, "type": native_type, "reason": reason}}


def test_refresh_replans_when_native_tariff_price_becomes_an_enum(monkeypatch: pytest.MonkeyPatch) -> None:
    class PriceCode(IntEnum):
        PRICE = 1

    now = datetime(2026, 6, 27, tzinfo=UTC)
    entity = "sensor.import_tariff"
    row = {
        "start_time": now,
        "end_time": (now + timedelta(minutes=30)).isoformat(),
        "duration": 30,
        "per_kwh": 1,
    }
    state = FakeState("1", {"forecast": [row]}, now)
    owner = _coordinator_for_runtime_services(
        entry_data={CONF_AMBER_IMPORT_PRICE: entity},
        hass=FakeHass({entity: state}),
    )
    owner._schedule_plan_execution = Mock()
    owner._schedule_tariff_validity_retry = Mock()
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)

    async def refresh() -> None:
        owner.data = await owner._async_update_data()
        assert owner._last_decision_context.slots[0].import_price == 1
        assert await owner._async_update_data() is owner.data

        # JSON serializes an IntEnum as its integer, but native tariff rows
        # require an exact numeric type. The provider changed the row in place.
        row["per_kwh"] = PriceCode.PRICE
        owner.data = await owner._async_update_data()
        assert owner._last_decision_context.slots[0].import_price is None
        assert owner._last_decision_fingerprint is None
        assert owner._refresh_counters["computed"] == 2

    asyncio.run(refresh())


def test_decision_fingerprint_preserves_the_type_of_tariff_timestamp_keys() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    entity = "sensor.import_tariff"
    state = FakeState("0.2", {"forecast": {now: 0.2}}, now)
    hass = FakeHass({entity: state})
    entry_data = {CONF_AMBER_IMPORT_PRICE: entity}

    datetime_key = _decision_input_fingerprint(hass, entry_data, {}, [], now=now)
    state.attributes["forecast"] = {str(now): 0.2}
    string_key = _decision_input_fingerprint(hass, entry_data, {}, [], now=now)

    assert datetime_key is not None
    assert string_key is not None
    assert datetime_key != string_key


def test_refresh_fingerprint_replans_when_unchanged_tariff_expires(monkeypatch):
    now = datetime(2026, 6, 27, tzinfo=UTC)
    entity = "sensor.import_tariff"
    state = FakeState("0.2", {"forecast": [{"valid_at": now.isoformat(), "price": 0.2}]}, now - timedelta(seconds=59))
    owner = _coordinator_for_runtime_services(
        entry_data={CONF_AMBER_IMPORT_PRICE: entity},
        hass=FakeHass({entity: state}),
        options={CONF_PRICE_FRESHNESS_MINUTES: 1},
    )
    owner._schedule_plan_execution = Mock()
    owner._schedule_tariff_validity_retry = Mock()
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    stale_issue = f"{CONF_AMBER_IMPORT_PRICE}_stale"

    async def refresh():
        nonlocal now
        owner.data = await owner._async_update_data()
        assert stale_issue not in owner.data.input_issues
        now += timedelta(seconds=1)
        assert await owner._async_update_data() is owner.data

        now += timedelta(seconds=1)
        assert owner.hass.states.get(entity) is state
        owner.data = await owner._async_update_data()
        assert stale_issue in owner.data.input_issues
        assert owner._refresh_counters["computed"] == 2
        assert await owner._async_update_data() is owner.data
        assert owner._refresh_counters["fingerprint_skipped"] == 2

    asyncio.run(refresh())


@pytest.mark.parametrize("oversized", [False, True])
def test_refresh_fingerprint_matches_the_tariff_sampled_after_preparation(
    monkeypatch: pytest.MonkeyPatch,
    oversized: bool,
) -> None:
    from custom_components.ha_energy_planner.forecasts import MAX_FORECAST_SOURCE_ROWS

    now = datetime(2026, 6, 27, tzinfo=UTC)
    row = {"valid_at": now.isoformat(), "price": 0.2}
    entity = "sensor.import_tariff"
    provider_state = FakeState("0.2", {"forecast": [row]}, now)
    owner = _coordinator_for_runtime_services(
        entry_data={CONF_AMBER_IMPORT_PRICE: entity},
        hass=FakeHass({entity: provider_state}),
    )
    owner._schedule_plan_execution = Mock()
    owner._schedule_tariff_validity_retry = Mock()
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)

    async def refresh_three_times() -> None:
        entered, resume = asyncio.Event(), asyncio.Event()
        save_discovery = owner.store.async_save_discovery

        async def pause_discovery(report: dict[str, object]) -> None:
            entered.set()
            await resume.wait()
            await save_discovery(report)

        owner.store.async_save_discovery = pause_discovery
        first = asyncio.create_task(owner._async_update_data())
        await asyncio.wait_for(entered.wait(), timeout=2)
        row["price"] = 0.6
        if oversized:
            provider_state.attributes["forecast"] = [row] * (MAX_FORECAST_SOURCE_ROWS + 1)
        resume.set()
        owner.data = await first
        assert owner._last_decision_context.slots[0].import_price == pytest.approx(0.6)

        # Changing the original State in place leaves its timestamp and generation intact.
        row["price"] = 0.2
        provider_state.attributes["forecast"] = [row]
        owner.data = await owner._async_update_data()
        assert owner._last_decision_context.slots[0].import_price == pytest.approx(0.2)
        assert owner._refresh_counters["computed"] == 2
        assert await owner._async_update_data() is owner.data
        assert owner._refresh_counters["fingerprint_skipped"] == 1

    asyncio.run(refresh_three_times())


@pytest.mark.parametrize("mutation", [None, "notification", "save", "stamp", "replace_nan"])
def test_refresh_checks_tariffs_at_worker_and_publication_boundaries(monkeypatch, mutation):
    from custom_components.ha_energy_planner import inputs, storage

    now = datetime(2026, 6, 27, tzinfo=UTC)
    row = {"valid_at": now.isoformat(), "price": float("nan") if mutation == "replace_nan" else 0.2}
    import_id, export_id = "sensor.import_tariff", "sensor.export_tariff"
    provider_state = FakeState("0.2", {"forecast": [row]}, now)
    owner = _coordinator_for_runtime_services(
        entry_data={CONF_AMBER_IMPORT_PRICE: import_id, CONF_AMBER_EXPORT_PRICE: export_id},
        hass=FakeHass({import_id: provider_state, export_id: FakeState("0.1", {"forecast": [dict(row)]}, now)}),
    )
    previous = owner.data = _plan("published")
    owner._async_create_listener_task = lambda coro: coro.close()
    owner._schedule_plan_execution = Mock()
    owner._schedule_debounced_refresh = Mock()
    owner._schedule_tariff_validity_retry = Mock()
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    guard_compare = Mock(wraps=inputs.tariff_snapshot_matches)
    fingerprint_compare = Mock(wraps=coordinator_module.tariff_snapshot_matches)
    monkeypatch.setattr(inputs, "tariff_snapshot_matches", guard_compare)
    monkeypatch.setattr(coordinator_module, "tariff_snapshot_matches", fingerprint_compare)

    async def notify(*_args):
        if mutation == "notification":
            row["price"] = 0.6

    async def save(data):
        if "_pending_plan_publication" in data and mutation == "save":
            row["price"] = 0.6
        if "_pending_plan_publication" in data and mutation == "replace_nan":
            row["price"] = float("nan")
        if "_pending_plan_publication" in data and mutation == "stamp":
            # Keep the new update within the fresh band at the sampling clock.
            provider_state.last_updated = now - timedelta(seconds=1)

    owner.executor.async_notify_plan_fallback = notify
    monkeypatch.setattr(storage, "Store", lambda *_args, **_kwargs: SimpleNamespace(async_save=save))
    owner.store = storage.PlannerStore(owner.hass)

    async def refresh():
        owner.data = await owner._async_update_data()
        if mutation in {"notification", "save", "replace_nan"}:
            assert owner.data is previous
            assert not owner.store.data["active_plan"]
            owner._schedule_plan_execution.assert_not_called()
            return

        assert owner.data is not previous
        assert owner.store.data["active_plan"]["plan_id"] == owner.data.plan_id
        assert (guard_compare.call_count, fingerprint_compare.call_count) == (12, 0)
        if mutation == "stamp":
            assert owner._last_decision_fingerprint is None
            return

        guard_compare.reset_mock()
        fingerprint_compare.reset_mock()
        assert await owner._async_update_data() is owner.data
        assert (guard_compare.call_count, fingerprint_compare.call_count) == (0, 2)
        guard_compare.reset_mock()
        fingerprint_compare.reset_mock()
        owner._force_next_refresh = True
        owner.data = await owner._async_update_data()
        assert (guard_compare.call_count, fingerprint_compare.call_count) == (12, 2)

    asyncio.run(refresh())


@pytest.mark.parametrize("through_refresh,disabled_export_mapping", [(False, False), (True, False), (True, True)])
def test_unchanged_decision_fingerprint_short_circuits_refresh_pipeline(
    caplog: Any,
    through_refresh: bool,
    disabled_export_mapping: bool,
) -> None:
    entry_data = {"amber_import_price_entity": "sensor.price"}
    if disabled_export_mapping:
        entry_data["enphase_export_limit_entity"] = "sensor.export_limit"
    coordinator = _coordinator_for_runtime_services(entry_data=entry_data)
    coordinator.data = _plan("existing")
    coordinator.data.input_issues = ["amber_import_price_entity_unavailable"]
    caplog.set_level(logging.INFO, logger=coordinator_module.__name__)
    coordinator._last_decision_fingerprint = _decision_input_fingerprint(
        coordinator.hass,
        coordinator.entry_data,
        coordinator.planner_options,
        coordinator.overrides,
        now=coordinator.data.created_at,
    )
    # Keep the interval bucket stable for this focused short-circuit test.
    original = coordinator_module.dt_util.utcnow
    coordinator_module.dt_util.utcnow = lambda: coordinator.data.created_at
    try:
        result = asyncio.run(
            coordinator._async_update_data() if through_refresh else coordinator._async_update_data_locked()
        )
    finally:
        coordinator_module.dt_util.utcnow = original

    assert result is coordinator.data
    assert coordinator._refresh_counters["fingerprint_skipped"] == 1
    assert "required_evidence_missing" in caplog.text

    if through_refresh:
        assert coordinator.last_refresh_metadata["phases"]["fingerprint_ms"] >= 0
        assert "planner_ms" not in coordinator.last_refresh_metadata["exclusive_phases_ms"]
        assert not getattr(coordinator, "_export_reconcile_pending", False)
        assert getattr(coordinator, "_export_reconcile_task", None) is None


@pytest.mark.parametrize(
    ("invalidation", "forced", "through_refresh"),
    [
        ("generation", True, True),
        ("generation", False, True),
        ("generation", False, False),
        ("teardown", True, True),
        ("tariff", False, True),
        ("first_tariff", False, True),
    ],
)
def test_tariff_worker_completion_does_not_plan_from_invalidated_context(invalidation, forced, through_refresh):
    owner = _coordinator_for_runtime_services(
        entry_data={CONF_AMBER_IMPORT_PRICE: "sensor.price"},
        hass=FakeHass({"sensor.price": FakeState("0.20", last_updated=datetime.now(UTC))}),
    )
    owner.data = _plan("existing") if invalidation != "first_tariff" else None
    owner._last_decision_fingerprint = None
    owner._schedule_tariff_validity_retry = Mock()
    followup = owner.async_request_refresh = AsyncMock()
    direct_followup = owner.async_refresh = AsyncMock()
    schedule_refresh = owner._schedule_debounced_refresh = Mock()
    owner._force_next_refresh = forced

    async def executor(function, *args):
        assert function.__name__ == "_prepare_tariff_sources"
        if invalidation == "teardown":
            owner._tearing_down = True
        elif invalidation in {"tariff", "first_tariff"}:
            # The scalar and event generation remain the same. This attribute
            # can change the parsed evidence without being a material event.
            replacement = FakeState("0.20", {"per_kwh": [0.2, "bad"]}, last_updated=datetime.now(UTC))
            owner.hass.states.values["sensor.price"] = replacement
        else:
            owner._mark_replan_requested()
        return function(*args)

    owner.hass.async_add_executor_job = executor
    refresh = owner._async_update_data if through_refresh else owner._async_update_data_locked
    if invalidation == "first_tariff":
        with pytest.raises(UpdateFailed, match="before the first plan was ready"):
            asyncio.run(refresh())
    else:
        assert asyncio.run(refresh()) is owner.data
    if through_refresh:
        assert not owner.last_refresh_metadata["succeeded"]
    owner._schedule_tariff_validity_retry.assert_not_called()
    followup.assert_not_called()
    assert direct_followup.call_count == int(not through_refresh)
    if through_refresh and invalidation in {"generation", "tariff"}:
        schedule_refresh.assert_called_once_with(
            "refresh_superseded",
            mode=coordinator_module._RefreshMode.IMMEDIATE,
            force=True,
        )
    else:
        schedule_refresh.assert_not_called()
    assert owner._force_next_refresh is (invalidation != "teardown" and (forced or through_refresh))
    assert owner._refresh_generation == (0 if invalidation == "teardown" else 1)


@pytest.mark.parametrize(
    ("has_plan", "stage"),
    [
        (False, "worker"),
        (True, "worker"),
        (True, "notification"),
        (False, "flush"),
        (True, "flush"),
        (True, "shutdown"),
        (True, "calendar"),
    ],
)
def test_superseded_planner_result_does_not_certify_freshness(monkeypatch, has_plan, stage):
    owner = _coordinator_for_runtime_services()
    previous = _plan("published") if has_plan else None
    owner.data = previous
    owner.store.calendar_plan = previous
    if has_plan:
        owner.store.data["active_plan"] = {"plan_id": previous.plan_id}
    previous_context = owner._last_decision_context = object()
    owner._schedule_plan_execution = Mock()
    clock = datetime(2026, 11, 21, 8, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock)
    invalidated = False
    schedule_refresh = owner._schedule_debounced_refresh = Mock()
    record_plan = owner.store.record_plan

    def save_candidate(plan, *, calendar_events):
        owner.store.data["active_plan"] = {"plan_id": plan.plan_id}
        record_plan(plan, calendar_events=calendar_events)

    async def notify(plan, violations):
        if stage == "notification":
            owner._mark_replan_requested()

    async def worker(function, *args):
        assert function.__name__ == "create_plan"
        plan = function(*args)
        if stage == "worker":
            owner._mark_replan_requested()
        return plan

    publish_plan = owner.store.async_publish_plan

    async def pause_publication(stage_plan, is_current):
        nonlocal invalidated
        if stage in {"flush", "shutdown"} and not invalidated:
            await asyncio.sleep(0)
            invalidated = True
            assert owner._last_decision_context is previous_context
            assert owner.store.calendar_plan is previous
            assert not owner.store.production_saves
            if stage == "shutdown":
                owner._begin_shutdown()
            else:
                owner._mark_replan_requested()
            owner.store.data["execution_audit"] = [{"reason": "confirmation_during_flush"}]
        return await publish_plan(stage_plan, is_current)

    owner.hass.async_add_executor_job = worker
    owner.store.async_publish_plan = pause_publication
    owner.store.record_plan = save_candidate
    owner.executor.async_notify_plan_fallback = notify
    if stage == "calendar":
        from custom_components.ha_energy_planner import calendar

        def invalidate_calendar(*_args):
            owner._mark_replan_requested()
            return []

        monkeypatch.setattr(calendar, "calendar_event_records", invalidate_calendar)
    if has_plan:
        assert asyncio.run(owner._async_update_data()) is previous
    else:
        with pytest.raises(UpdateFailed, match="before the first plan was ready"):
            asyncio.run(owner._async_update_data())
    assert not owner.last_refresh_metadata["succeeded"]
    assert owner._force_next_refresh is (stage != "shutdown")
    assert owner._last_decision_context is previous_context
    assert owner.store.calendar_plan is previous
    assert owner.store.data.get("active_plan") == ({"plan_id": previous.plan_id} if has_plan else None)
    assert not owner.store.production_saves
    if has_plan and stage != "shutdown":
        schedule_refresh.assert_called_once_with(
            "refresh_superseded",
            mode=coordinator_module._RefreshMode.IMMEDIATE,
            force=True,
        )
    else:
        schedule_refresh.assert_not_called()
    owner._schedule_plan_execution.assert_not_called()
    assert not owner.store.forecast_snapshots
    assert not owner.store.dry_run_comparisons
    if stage in {"flush", "shutdown"}:
        assert owner.store.data["execution_audit"] == [{"reason": "confirmation_during_flush"}]
    if stage == "flush":
        assert asyncio.run(owner._async_update_data()) is not previous
        assert owner.last_refresh_metadata["succeeded"]


@pytest.mark.parametrize("timed", [False, True])
def test_direct_refresh_keeps_fingerprint_if_inputs_change_during_save(timed):
    owner = _coordinator_for_runtime_services()
    owner.data = _plan("published")
    owner._last_decision_fingerprint = ("previous",)
    previous_context = owner._last_decision_context = object()
    owner._async_create_listener_task = lambda coroutine: coroutine.close()

    publish_plan = owner.store.async_publish_plan

    async def invalidate(stage_plan, is_current):
        await asyncio.sleep(0)
        owner._mark_replan_requested()
        return await publish_plan(stage_plan, is_current)

    async def refresh():
        token = coordinator_module.CURRENT_REFRESH.set(coordinator_module.RefreshTiming()) if timed else None
        try:
            return await owner._async_update_data_locked(defer_execution=True)
        finally:
            if token is not None:
                coordinator_module.CURRENT_REFRESH.reset(token)

    owner.store.async_publish_plan = AsyncMock(side_effect=invalidate)
    assert asyncio.run(refresh()) is owner.data
    owner.store.async_publish_plan.assert_awaited_once()
    assert owner._last_decision_fingerprint == ("previous",)
    assert owner._last_decision_context is previous_context
    assert not owner.store.saved_plans
    assert not owner.store.forecast_snapshots
    assert not owner.store.production_saves


def test_retained_plan_refresh_is_invalidated_during_operational_flush():
    owner = _coordinator_for_runtime_services()
    previous = owner.data = _plan("retained")
    owner._async_update_data_locked = AsyncMock(return_value=previous)
    owner._schedule_debounced_refresh = Mock()

    async def flush():
        owner._mark_replan_requested()

    owner.store.async_flush_deferred = flush
    assert asyncio.run(owner._async_update_data()) is previous
    assert owner.last_refresh_metadata["succeeded"] is False
    owner._schedule_debounced_refresh.assert_called_once_with(
        "refresh_superseded",
        mode=coordinator_module._RefreshMode.IMMEDIATE,
        force=True,
    )


@pytest.mark.parametrize("forced", [False, True])
def test_fingerprint_cannot_certify_generation_changed_during_preparation(monkeypatch, forced):
    owner = _coordinator_for_runtime_services()
    previous = owner.data = _plan("retained")
    owner._force_next_refresh = forced
    owner._last_decision_fingerprint = "unchanged"
    owner._schedule_debounced_refresh = Mock()
    fingerprint = Mock(return_value="unchanged")
    monkeypatch.setattr(coordinator_module, "_decision_input_fingerprint", fingerprint)

    async def prepare_outage(_outage):
        owner._mark_replan_requested()

    owner._async_save_load_source_outage = prepare_outage
    assert asyncio.run(owner._async_update_data()) is previous
    assert owner.last_refresh_metadata["succeeded"] is False
    fingerprint.assert_not_called()
    owner._schedule_debounced_refresh.assert_called_once_with(
        "refresh_superseded",
        mode=coordinator_module._RefreshMode.IMMEDIATE,
        force=True,
    )


def test_tariff_worker_drops_overrides_expired_at_context_time(monkeypatch):
    clock = datetime(2026, 11, 21, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock)
    owner = _coordinator_for_runtime_services(
        entry_data={CONF_AMBER_IMPORT_PRICE: "sensor.price"},
        hass=FakeHass({"sensor.price": FakeState("0.20", last_updated=clock)}),
    )
    expiry = clock + timedelta(seconds=1)
    expired = Override("manual_ev_charging", "user", expiry, "start")
    retained = Override("manual_ev_charging", "user", expiry + timedelta(minutes=1), "stop")
    owner.overrides = [expired, retained]

    async def worker(function, *args):
        nonlocal clock
        if function.__name__ == "_prepare_tariff_sources":
            clock = expiry
        return function(*args)

    owner.hass.async_add_executor_job = worker
    asyncio.run(owner._async_update_data_locked(defer_execution=True))
    assert owner._last_decision_context.active_overrides == [retained]


@pytest.mark.parametrize("recovered", [False, True])
def test_active_load_outage_bypasses_unchanged_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
    recovered: bool,
) -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={
            "amber_import_price_entity": "sensor.price",
            CONF_HOUSEHOLD_LOAD: "sensor.house",
        },
        hass=FakeHass(
            {
                "sensor.price": "0.20",
                "sensor.house": "unavailable",
            }
        ),
    )
    coordinator.data = _plan("existing-outage")
    coordinator._load_recovery_pending = not recovered
    if recovered:
        now = coordinator.data.created_at
        coordinator.hass.states.values["sensor.house"] = FakeState(
            "1.0",
            {"sampled_at_utc": now.isoformat(), "unit_of_measurement": "kW"},
        )
        coordinator.store.data["load_source_outage"] = {
            "entity_id": "sensor.house",
            "started_at": (now - timedelta(minutes=5)).isoformat(),
            "recovery_first_sample": (now - timedelta(minutes=2)).isoformat(),
        }
    coordinator._last_decision_fingerprint = _decision_input_fingerprint(
        coordinator.hass,
        coordinator.entry_data,
        coordinator.planner_options,
        coordinator.overrides,
        now=coordinator.data.created_at,
    )

    def reached_discovery(_self: object, **_kwargs: Any) -> None:
        raise RuntimeError("outage_was_replanned")

    monkeypatch.setattr(coordinator_module.CapabilityDiscovery, "inspect", reached_discovery)
    original = coordinator_module.dt_util.utcnow
    coordinator_module.dt_util.utcnow = lambda: coordinator.data.created_at
    try:
        with pytest.raises(RuntimeError, match="outage_was_replanned"):
            asyncio.run(coordinator._async_update_data_locked())
        if recovered:
            # The first refresh consumed the persisted outage, but failed to
            # build a plan. Retrying identical inputs must still replan and
            # retain the recovery wake-up until a healthy plan commits.
            assert coordinator.store.data["load_source_outage"] == {}
            assert coordinator._load_recovery_pending
            with pytest.raises(RuntimeError, match="outage_was_replanned"):
                asyncio.run(coordinator._async_update_data_locked())
            assert coordinator._load_recovery_pending
    finally:
        coordinator_module.dt_util.utcnow = original

    if recovered:
        assert coordinator.store.data["load_source_outage"] == {}
    else:
        assert coordinator.store.data["load_source_outage"]["entity_id"] == "sensor.house"
        assert not coordinator._load_recovery_pending


def test_green_cap_refresh_preserves_generation_until_a_material_change():
    coordinator = _coordinator_for_runtime_services()
    coordinator.executor.green_start_in_progress = True
    generation = coordinator._refresh_generation
    asyncio.run(coordinator.async_request_replan())
    assert coordinator._refresh_generation == generation
    assert coordinator.refresh_requested == 1
    coordinator._mark_forced_refresh("tariff_validity_boundary")
    assert coordinator._refresh_generation == generation + 1


def test_explicit_replan_marks_next_refresh_as_forced() -> None:
    coordinator = _coordinator_for_runtime_services()

    asyncio.run(coordinator.async_request_replan())

    assert coordinator._force_next_refresh is True
    assert coordinator.refresh_requested == 1
    assert coordinator._pending_refresh_trigger == "manual_replan"


def test_latest_ai_service_call_and_datetime_helpers_cover_edge_cases() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)

    assert _latest_ai_service_call_at("bad") is None
    assert _latest_ai_service_call_at([{"created_at": now, "service_called": "ai_task.generate_data"}]) == now
    assert _latest_ai_service_call_at([{"created_at": "bad", "service_called": "ai_task.generate_data"}]) is None
    assert _parse_datetime_or_none(now) is now
    assert _parse_datetime_or_none(None) is None
    assert _parse_datetime_or_none(123) is None


def test_expired_manual_hvac_state_handles_malformed_and_active_overrides() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)

    assert _expired_manual_hvac_state({"overrides": "bad"}, now) is False
    assert (
        _expired_manual_hvac_state(
            {
                "overrides": [
                    "bad",
                    {"kind": "manual_ev_charging"},
                    {
                        "kind": "manual_hvac",
                        "expires_at": (now + timedelta(minutes=5)).isoformat(),
                    },
                ]
            },
            now,
        )
        is False
    )
    assert (
        _expired_manual_hvac_state(
            {"overrides": [{"kind": "manual_hvac"}]},
            now,
        )
        is True
    )
    assert (
        _expired_manual_hvac_state(
            {
                "overrides": [
                    {"kind": "manual_hvac", "source": "helper", "expires_at": None},
                    {"kind": "manual_hvac", "source": "service", "expires_at": None},
                ]
            },
            now,
        )
        is True
    )


@pytest.mark.parametrize("mapped_power", [False, True])
@pytest.mark.parametrize("cycle_entity", ["climate.daikin", "climate.previous", None])
def test_update_data_locked_records_dry_run_comparison(
    monkeypatch: object,
    mapped_power: bool,
    cycle_entity: str | None,
) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    capture_load = Mock(return_value=1.0)
    context = SimpleNamespace(
        created_at=now,
        plan_id="plan-dry",
        current_ev_soc_percent=None,
        ev_connected=None,
        ev_charging=None,
        ev_evidence={},
        slots=[DecisionSlot(now, 0.2, 0.05, 0, 1)],
        input_health=InputHealth.HEALTHY,
        input_issues=[],
        occupancy_state=OccupancyState.OCCUPIED,
        climate_inputs={},
        climate_engine={},
        active_overrides=[],
        climate_zone_entities=[],
        current_hvac_temperature_c=None,
        current_outdoor_temperature_c=None,
        current_hvac_power_kw=None,
        occupied_temperature_low_c=None,
        occupied_temperature_high_c=None,
        current_hvac_mode=None,
    )

    class FakePlanner:
        mode = PlannerMode.DRY_RUN

        def __init__(
            self,
            options: dict[str, object],
            thermal_model: dict[str, object],
            ev_charge_calibration: dict[str, object],
            ev_charging_entity_id: str | None,
            ev_soc_entity_id: str | None,
        ) -> None:
            pass

        def create_plan(self, built_context: object) -> EnergyPlan:
            plan = _plan("plan-dry")
            plan.created_at = now
            plan.mode = self.mode
            return plan

    async def fake_update_ev_charge_calibration(
        hass: object,
        data: dict[str, object],
        model: dict[str, object],
        *,
        charge_rate_kw: float,
        now: datetime,
    ) -> tuple[dict[str, object], bool, str]:
        return {"status": "ready", "soc_per_kwh": 1.8}, True, "trained"

    async def fake_update_load_forecast(
        *args: object,
        **kwargs: object,
    ) -> tuple[dict[str, object], bool, str]:
        return {"status": "ready"}, True, "trained"

    class FakeConstraintValidator:
        violations: list[str] = []

        def __init__(self, options: dict[str, object]) -> None:
            pass

        def validate_plan(self, built_context: object, plan: EnergyPlan) -> list[str]:
            return list(self.violations)

    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.CapabilityDiscovery",
        lambda hass, data, options: SimpleNamespace(
            hvac_evidence_in_dry=lambda: None,
            inspect=lambda **_: SimpleNamespace(
                as_dict=lambda: {},
                hvac=SimpleNamespace(issues=["climate_zone_unavailable"]),
            ),
        ),
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.InputManager",
        lambda *args, **kwargs: SimpleNamespace(
            current_forecast_observations=lambda: {},
            async_build_context=AsyncMock(return_value=context),
            retained_hvac_tariff_slots=lambda context: None,
            thermal_sample=lambda built_context: {},
            forecast_training_slots=[],
            forecast_calibration={},
            ai_evidence=lambda *_: AIEvidence(),
            sampled_household_power_kw=capture_load,
            sampled_ev_power_with_load=(lambda _: 0.5) if capture_load else None,
            ai_power_snapshot=lambda at: {"solar": 2.5, "grid": -1.5} if capture_load else {},
        ),
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.training.async_update_ev_charge_calibration",
        fake_update_ev_charge_calibration,
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.training.async_update_builtin_load_forecast",
        fake_update_load_forecast,
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.update_forecast_calibration",
        lambda *args, **kwargs: ({"enabled": True}, True),
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.update_zone_thermal_model",
        lambda *args, **kwargs: {"enabled": True},
    )
    monkeypatch.setattr("custom_components.ha_energy_planner.coordinator.DryRunPlanner", FakePlanner)
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.ConstraintValidator",
        FakeConstraintValidator,
    )

    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.data = None
    coordinator.hass = FakeHass()
    coordinator.entry = FakeEntry(
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            **({"ev_power_limit_entity": "number.unavailable"} if mapped_power else {}),
        },
        {"ai_enabled": False},
    )
    coordinator.store = FakeStore(
        {
            "ev_charge_calibration": {},
            "active_plan": {
                "actions": [{"asset": "enphase"}, {"asset": "ev", "desired_state": {"allocated_slots": []}}]
            },
            "forecast_snapshots": [],
            "overrides": [{"kind": "other"}],
            "ownership": {"hvac_control": {"phase": "preconditioning"}},
            "hvac_cycle": {"entity_id": cycle_entity, "changed_at": now.isoformat(), "mode": "off"},
        }
    )
    coordinator.executor = FakeExecutor()
    coordinator.overrides = [
        Override(
            kind="manual_hvac",
            source="service",
            expires_at=now - timedelta(minutes=1),
            reason="expired",
        )
    ]
    coordinator.ready_by = "07:00"
    coordinator._refresh_generation = 0

    coordinator._planner_lock = asyncio.Lock()
    coordinator._tearing_down = False
    coordinator._load_forecast_training_attempted = False
    coordinator._schedule_debounced_refresh = lambda *args, **kwargs: None

    async def refresh_and_train() -> EnergyPlan:
        result = await coordinator._async_update_data_locked()
        await coordinator.history_training.task
        return result

    result = asyncio.run(refresh_and_train())

    expected_cycle = coordinator.store.data["hvac_cycle"] if cycle_entity == "climate.daikin" else {}
    assert getattr(context, "hvac_cycle", {}) == expected_cycle
    assert "hvac_cycle" not in context.hvac_control
    if mapped_power:
        assert "ev_power_feedback_unavailable" in context.input_issues
        assert coordinator.store.data["ev_telemetry"]["version"] == 1
    assert result.mode == PlannerMode.DRY_RUN
    assert coordinator.store.dry_run_comparisons[0]["plan_id"] == "plan-dry"
    assert coordinator.store.ev_charge_calibrations
    assert coordinator.store.load_forecasts
    assert coordinator.store.forecast_calibrations
    assert coordinator.store.thermal_models
    assert context.hvac_control["required_evidence_lost"] == "climate_zone_unavailable"

    FakePlanner.mode = PlannerMode.ACTIVE_HEALTHY
    FakeConstraintValidator.violations = ["input_health_unsafe"]
    context.plan_id = "plan-active"
    coordinator._force_next_refresh = True

    active_result = asyncio.run(refresh_and_train())

    assert active_result.status == "unsafe"
    assert active_result.mode == PlannerMode.ACTIVE_DEGRADED

    FakeConstraintValidator.violations = ["grid_import_limit_exceeded"]
    coordinator._force_next_refresh = True
    active_result = asyncio.run(refresh_and_train())
    assert active_result.status != "unsafe"
    assert active_result.mode == PlannerMode.ACTIVE_DEGRADED

    if mapped_power or cycle_entity != "climate.daikin":
        return

    from custom_components.ha_energy_planner.ai_schedule import Schedule, ScheduleError

    # Drive the normal refresh and Store publication path for each provider
    # state. Keep device services outside this test.
    context.export_limit = {}
    context.ev_vehicle_id = None
    context.ev_session_generation = None
    context.current_battery_soc_percent = 64
    context.current_enphase_profile = "Self Consumption"
    context.forecast_confidence = 1.0
    context.forecast_confidence_by_source = {}
    coordinator.executor._ownership_from_store = lambda: None
    coordinator.executor.ai_grid_capacity = lambda: (0.0, 0.0, 10.0)
    coordinator._schedule_next_boundary_refresh = lambda **_: None
    coordinator.entry.options.update(
        {
            "planner_enabled": True,
            "dry_run": True,
            "decision_source": "ai",
            "ai_planning_provider": "ai_task.test",
            "enphase_control_enabled": True,
        }
    )
    from custom_components.ha_energy_planner.ai_runtime import Decision

    response = Decision(3, Schedule((), "no_opportunity"), now + timedelta(hours=1))
    runtime = coordinator_module.AIPlanningRuntime(None, Mock(), Mock())
    runtime.pending = True
    runtime.provider = "ai_task.test"
    runtime.reject = Mock()
    runtime.accepted = Mock()
    runtime.reset = Mock()
    runtime.valid = lambda revision, _, **__: runtime.decision is not None and runtime.decision.revision == revision
    runtime.consider = lambda *_, **__: runtime.decision
    coordinator.__dict__["ai_planning"] = runtime
    available = False
    targets = {"charge_ev": "vehicle"}
    monkeypatch.setattr(coordinator_module, "provider_available", lambda *_: available)
    monkeypatch.setattr(coordinator_module, "permitted_targets", lambda *_: targets)
    monkeypatch.setattr(coordinator_module, "ev_power_kw", lambda *_: 7.0)
    FakeConstraintValidator.violations = []
    FakePlanner.mode = PlannerMode.DRY_RUN
    fault = None
    superseded = False

    projected_as_new = []

    def ai_projection(planner, built_context, schedule, *, status, revision=None, **kwargs):
        projected_as_new.append(kwargs.get("new_response"))
        if schedule is not None and fault is not None:
            if superseded:
                runtime.decision = None
            raise fault
        plan = _plan(built_context.plan_id)
        plan.mode = PlannerMode.DRY_RUN
        plan.created_at = built_context.created_at
        plan.decision_audit.update(source="ai", ai_status=status, ai_revision=revision)
        return plan, built_context

    monkeypatch.setattr("custom_components.ha_energy_planner.coordinator.project_ai_schedule", ai_projection)
    unavailable = asyncio.run(refresh_and_train())
    assert unavailable.decision_audit["ai_revision"] is None
    runtime.reset.assert_called_once_with("ai_provider_unavailable")
    assert context.ai_power_kw == {"solar": 2.5, "grid": -1.5}
    assert context.ev_evidence["ai_load_at_capture_kw"] == 1.0
    assert context.ev_evidence["ai_ev_at_capture_kw"] == 0.5
    assert context.ev_evidence["ai_grid_limit_kw"] == 10.0
    assert context.ev_evidence["ai_soc_per_kwh"] > 0

    available = True
    pending = asyncio.run(refresh_and_train())
    assert pending.decision_audit["ai_status"] == "ai_pending"
    assert pending.decision_audit["ai_refresh_pending"] is True

    runtime.pending = False
    runtime.status = "ai_response_ready"
    runtime.decision = response
    accepted = asyncio.run(refresh_and_train())
    assert accepted.decision_audit["ai_revision"] == 3
    assert accepted.decision_audit["ai_valid_until"] == response.expires.isoformat()
    runtime.accepted.assert_called_once_with(3)

    # Losing provider availability alone cannot invalidate a published schedule.
    available = False
    assert projected_as_new[-1] is True
    runtime.published = response
    runtime.decision = Decision(4, response.schedule, response.expires)
    runtime.valid = lambda revision, *_args, **_kwargs: revision in {3, 4}
    runtime.identity = "same"
    runtime._targets = dict(targets)
    runtime._health = context.input_health
    with monkeypatch.context() as stable:
        stable.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
        stable.setattr(coordinator_module, "_digest_decision_inputs", lambda _: "same")
        assert asyncio.run(refresh_and_train()).decision_audit["ai_revision"] == 3
        assert projected_as_new[-1] is False
        runtime.identity = "different"
        assert asyncio.run(refresh_and_train()).decision_audit["ai_change"] == "inputs_changed"
        runtime.identity = "same"
        runtime._targets = {**targets, "cool": "climate"}
        assert asyncio.run(refresh_and_train()).decision_audit["ai_revision"] is None
        runtime._targets = dict(targets)
        runtime._health = InputHealth.DEGRADED
        assert asyncio.run(refresh_and_train()).decision_audit["ai_revision"] is None
    runtime.decision = response
    available = True
    for problem, reason in ((ScheduleError("ai_bad_action"), "ai_bad_action"), (OSError(), "ai_projection_failed")):
        fault = problem
        rejected = asyncio.run(refresh_and_train())
        assert rejected.decision_audit["ai_status"] == reason
        assert rejected.decision_audit["ai_revision"] is None
        runtime.reject.assert_called_with(
            reason,
            clear_provider_backoff=isinstance(problem, ScheduleError),
        )

    superseded = True
    runtime.reject.reset_mock()
    asyncio.run(refresh_and_train())
    runtime.reject.assert_not_called()

    # Without an eligible area or optional source evidence, no EV metrics
    # should be supplied to an AI request.
    targets = {}
    capture_load = None
    del coordinator.executor.ai_grid_capacity
    context.ev_evidence = {}
    runtime.consider = Mock(return_value=None)
    no_targets = asyncio.run(refresh_and_train())
    assert no_targets.decision_audit["ai_revision"] is None
    runtime.consider.assert_called_once()
    assert runtime.consider.call_args.args[3] == {}
    sampled = runtime.consider.call_args.args[1].ev_evidence
    assert {"ai_soc_per_kwh", "ai_load_at_capture_kw", "ai_grid_limit_kw"}.isdisjoint(sampled)

    targets = {"charge_ev": "vehicle"}
    coordinator.entry.options["enphase_export_limit_control_enabled"] = True
    coordinator._schedule_export_boundary = Mock()
    context.export_limit = {"ready": True}
    coordinator._export_reconcile_pending = True
    asyncio.run(refresh_and_train())
    assert runtime.consider.call_args.kwargs["request_allowed"] is False
    assert runtime.consider.call_args.args[3] == targets

    coordinator._export_reconcile_pending = False
    context.export_limit = {"ready": True}
    asyncio.run(refresh_and_train())
    assert runtime.consider.call_args.kwargs["request_allowed"] is True

    targets = {"export_limit": "export"}
    context.export_limit.update(
        feedback_ready=True,
        feedback={"watts": 0},
        blocks=[
            {
                "start": now.isoformat(),
                "end": (now + timedelta(minutes=30)).isoformat(),
                "watts": 0,
                "price": -0.1,
            }
        ],
    )
    coordinator.entry.options[CONF_DRY_RUN] = True
    asyncio.run(refresh_and_train())
    review_identity = runtime.consider.call_args.args[0]
    assert review_identity is not None
    coordinator.entry.options[CONF_DRY_RUN] = False
    asyncio.run(refresh_and_train())
    assert runtime.consider.call_args.args[0] == review_identity

    coordinator.entry.options["decision_source"] = "deterministic"
    asyncio.run(refresh_and_train())
    runtime.reset.assert_called_with("ai_disabled")


def test_snapshot_actions_are_bounded_and_auditable() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    action = PlanAction(
        action_id="plan-1-ev-minimum-soc",
        plan_id="plan-1",
        execute_not_before=now,
        execute_not_after=now + timedelta(minutes=5),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_SCHEDULE,
        desired_state={
            "target_soc_percent": 80,
            "ready_by": "07:00",
            "allocated_slots": [
                {
                    "valid_at": (now + timedelta(minutes=5 * index)).isoformat(),
                    "charge_kw": 7.0,
                }
                for index in range(20)
            ],
        },
        hard_constraints=["ready_by"],
        reason_codes=["ev_soc_below_target", "fallback_target"],
        expected_cost_delta=None,
        confidence=0.93,
    )
    plan = _plan("plan-1")
    plan.actions = [action]

    snapshot = _snapshot_actions(plan)

    assert snapshot == [
        {
            "action_id": "plan-1-ev-minimum-soc",
            "asset": "ev",
            "kind": "ev_schedule",
            "execute_not_before": "2026-06-27T00:00:00+00:00",
            "execute_not_after": "2026-06-27T00:05:00+00:00",
            "desired_state": {
                "target_soc_percent": 80,
                "ready_by": "07:00",
                "allocated_slots": [
                    {
                        "valid_at": "2026-06-27T00:00:00+00:00",
                        "charge_kw": 7.0,
                    },
                    {
                        "valid_at": "2026-06-27T00:05:00+00:00",
                        "charge_kw": 7.0,
                    },
                    {
                        "valid_at": "2026-06-27T00:10:00+00:00",
                        "charge_kw": 7.0,
                    },
                    {
                        "valid_at": "2026-06-27T00:15:00+00:00",
                        "charge_kw": 7.0,
                    },
                    {
                        "valid_at": "2026-06-27T00:20:00+00:00",
                        "charge_kw": 7.0,
                    },
                    {
                        "valid_at": "2026-06-27T00:25:00+00:00",
                        "charge_kw": 7.0,
                    },
                    {
                        "valid_at": "2026-06-27T00:30:00+00:00",
                        "charge_kw": 7.0,
                    },
                    {
                        "valid_at": "2026-06-27T00:35:00+00:00",
                        "charge_kw": 7.0,
                    },
                    {
                        "valid_at": "2026-06-27T00:40:00+00:00",
                        "charge_kw": 7.0,
                    },
                    {
                        "valid_at": "2026-06-27T00:45:00+00:00",
                        "charge_kw": 7.0,
                    },
                    {
                        "valid_at": "2026-06-27T00:50:00+00:00",
                        "charge_kw": 7.0,
                    },
                    {
                        "valid_at": "2026-06-27T00:55:00+00:00",
                        "charge_kw": 7.0,
                    },
                    {"truncated_count": 8},
                ],
            },
            "hard_constraints": ["ready_by"],
            "reason_codes": ["ev_soc_below_target", "fallback_target"],
            "expected_cost_delta": None,
            "confidence": 0.93,
        }
    ]

    context = DecisionContext(
        created_at=now,
        plan_id=plan.plan_id,
        slots=[
            DecisionSlot(
                valid_at=now,
                import_price=0.2,
                export_price=0.05,
                pv_forecast_kw=1.0,
                baseline_load_forecast_kw=1.2,
                baseline_load_forecast_upper_kw=1.6,
            )
        ],
        current_battery_soc_percent=50,
        current_ev_soc_percent=50,
        occupancy_state=OccupancyState.OCCUPIED,
        input_health=InputHealth.HEALTHY,
    )
    assert _snapshot_action_load_forecasts(plan, context) == [
        {
            "action_id": action.action_id,
            "valid_at": now,
            "expected_kw": 1.2,
            "conservative_kw": 1.6,
        }
    ]
    context.slots.append(
        DecisionSlot(
            valid_at=now + timedelta(minutes=15),
            import_price=0.3,
            export_price=0.05,
            pv_forecast_kw=1.0,
            baseline_load_forecast_kw=2.4,
            baseline_load_forecast_upper_kw=2.8,
        )
    )
    plan.actions[0] = replace(
        action,
        execute_not_before=now + timedelta(minutes=10),
        execute_not_after=now + timedelta(minutes=14),
    )
    assert _snapshot_action_load_forecasts(plan, context)[0]["expected_kw"] == 1.2
    context.slots = []
    assert _snapshot_action_load_forecasts(plan, context) == []


def test_restore_safe_state_refreshes_by_default() -> None:
    coordinator = _coordinator_for_restore()

    asyncio.run(coordinator.async_restore_safe_state("manual_service_call"))

    assert coordinator.executor.restored == ["manual_service_call"]
    assert coordinator.refresh_requested == 1
    assert coordinator._refresh_generation == 1


def test_restore_safe_state_can_skip_refresh_for_teardown() -> None:
    coordinator = _coordinator_for_restore()

    asyncio.run(coordinator.async_restore_safe_state("entry_unload", refresh=False))

    assert coordinator.executor.restored == ["entry_unload"]
    assert coordinator.refresh_requested == 0
    assert coordinator._refresh_generation == 0


def test_manual_ev_and_restore_share_command_lock_without_blocking_refresh_lock() -> None:
    async def scenario() -> None:
        coordinator = _coordinator_for_runtime_services()
        lock_observations: list[tuple[str, bool, bool]] = []

        async def save_overrides(overrides: list[object]) -> None:
            lock_observations.append(
                (
                    "save_override",
                    coordinator._command_lock.locked(),
                    coordinator._planner_lock.locked(),
                )
            )

        async def request_refresh() -> None:
            lock_observations.append(
                (
                    "refresh",
                    coordinator._command_lock.locked(),
                    coordinator._planner_lock.locked(),
                )
            )

        coordinator.store.async_save_overrides = save_overrides
        coordinator.async_request_refresh = request_refresh

        await coordinator._command_lock.acquire()
        manual_task = asyncio.create_task(coordinator.async_manual_ev_charging(True))
        await asyncio.sleep(0)
        assert coordinator.executor.manual_ev_commands == []
        await asyncio.wait_for(coordinator._planner_lock.acquire(), timeout=0.1)
        coordinator._planner_lock.release()
        coordinator._command_lock.release()
        await manual_task

        await coordinator._command_lock.acquire()
        restore_task = asyncio.create_task(coordinator.async_restore_safe_state("serialized_restore"))
        await asyncio.sleep(0)
        assert coordinator.executor.restored == []
        await asyncio.wait_for(coordinator._planner_lock.acquire(), timeout=0.1)
        coordinator._planner_lock.release()
        coordinator._command_lock.release()
        await restore_task

        assert lock_observations == [
            ("save_override", True, False),
            ("refresh", False, False),
            ("refresh", False, False),
        ]

    asyncio.run(scenario())


def test_request_replan_and_ready_by_mark_generation_and_refresh() -> None:
    coordinator = _coordinator_for_runtime_services()

    asyncio.run(coordinator.async_request_replan())
    asyncio.run(coordinator.async_set_ready_by("09:15"))

    assert coordinator.ready_by == "09:15"
    assert coordinator.refresh_requested == 2
    assert coordinator._refresh_generation == 2
    assert coordinator._pending_refresh_trigger == "ready_by_changed"


def test_set_ready_by_updates_configured_ev_helper(monkeypatch: object) -> None:
    calls: list[tuple[object, dict[str, object], str]] = []

    class FakeEVAdapter:
        def __init__(self, hass: object, entry_data: dict[str, object]) -> None:
            self.hass = hass
            self.entry_data = entry_data

        async def async_set_ready_by(self, ready_by: str) -> None:
            calls.append((self.hass, self.entry_data, ready_by))

    monkeypatch.setattr(coordinator_module, "EVChargerAdapter", FakeEVAdapter)
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_SMART_CHARGING_READY_BY: "input_datetime.ev_ready_by"}
    )

    coordinator.forced_areas = ("ev",)
    asyncio.run(coordinator.async_set_ready_by("23:45"))
    assert not coordinator.forced_areas

    assert coordinator.ready_by == "23:45"
    assert coordinator.refresh_requested == 1
    assert calls == [(coordinator.hass, coordinator.entry_data, "23:45")]
    coordinator.forced_areas = ("ev",)
    asyncio.run(coordinator.async_set_ready_by("23:45"))
    assert coordinator.forced_areas == ("ev",)


def test_native_ev_settings_persist_and_manual_control_replans() -> None:
    updates: list[dict[str, Any]] = []
    refreshes: list[str] = []

    class ConfigEntries:
        def async_update_entry(self, entry: object, *, options: dict[str, Any]) -> None:
            entry.options = options
            updates.append(options)

    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.entry = SimpleNamespace(entry_id="entry", data={"ev_charger_entity": "switch.ev"}, options={})
    coordinator.hass = SimpleNamespace(config_entries=ConfigEntries())
    coordinator.ready_by = "07:00"
    coordinator.overrides = []
    coordinator.store = SimpleNamespace(data={}, async_save_overrides=AsyncMock(), async_save_production=AsyncMock())
    coordinator.executor = FakeExecutor()
    coordinator._last_decision_context = SimpleNamespace(plan_id="latest-context")
    coordinator._refresh_generation = 0
    coordinator._force_next_refresh = False
    coordinator._planner_lock = asyncio.Lock()
    coordinator._command_lock = asyncio.Lock()
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_handled_options = {}
    coordinator._last_control_mode_state = (coordinator.planner_enabled, coordinator.dry_run)

    async def request_refresh() -> None:
        refreshes.append("refresh")

    coordinator.async_request_refresh = request_refresh
    coordinator.async_refresh = request_refresh
    asyncio.run(coordinator.async_set_ready_by("08:10"))
    asyncio.run(coordinator.async_set_ev_low_price_threshold(0.07))
    asyncio.run(coordinator.async_manual_ev_charging(True))

    async def queued_stop():
        async with coordinator._command_lock:
            stop = asyncio.create_task(coordinator.async_manual_ev_charging(False))
            await asyncio.sleep(0)
            assert coordinator._ev_start_blockers == 1
        await stop
        assert coordinator._ev_start_blockers == 0

    asyncio.run(queued_stop())

    assert coordinator.ready_by == "08:10"
    assert updates[0]["default_ready_by"] == "08:10"
    assert updates[1]["ev_low_price_threshold"] == 0.07
    assert [item[0] for item in coordinator.executor.manual_ev_commands] == [True, False]
    assert all(item[1] is coordinator._last_decision_context for item in coordinator.executor.manual_ev_commands)
    assert all("ev_connected_helper" not in item[2] for item in coordinator.executor.manual_ev_commands)
    assert coordinator.overrides[0].reason == "manual_stop"
    assert coordinator.store.async_save_overrides.await_count == 2
    assert refreshes == ["refresh"] * 4


def test_active_ev_control_compensates_current_auto_started_charging() -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGING: "sensor.ev_charging"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
        },
        hass=FakeHass({"sensor.ev_charging": "charging"}),
        store_data={"production": {"armed": True}},
    )
    coordinator._last_decision_context = SimpleNamespace(plan_id="latest")
    coordinator.async_update_listeners = lambda: None

    result = asyncio.run(coordinator._async_compensate_ev_auto_start(require_unowned=False))

    assert result.applied is True
    assert coordinator.executor.ev_auto_start_compensations == [coordinator._last_decision_context]
    assert coordinator.refresh_requested == 1
    assert coordinator._pending_refresh_trigger == "ev_auto_start_compensation"
    assert coordinator._ev_auto_start_compensation_pending is False


def test_failed_ev_auto_start_compensation_retries_until_applied(
    monkeypatch: object,
) -> None:
    scheduled: list[tuple[float, object]] = []
    queued_tasks: list[object] = []
    cancelled: list[bool] = []

    def fake_async_call_later(hass: object, delay: float, action: object) -> object:
        scheduled.append((delay, action))
        return lambda: cancelled.append(True)

    monkeypatch.setattr(coordinator_module, "async_call_later", fake_async_call_later)
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGING: "sensor.ev_charging"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
        },
        hass=FakeHass({"sensor.ev_charging": "charging"}),
        store_data={"production": {"armed": True}},
    )
    coordinator.async_update_listeners = lambda: None
    coordinator._async_create_listener_task = lambda task: queued_tasks.append(task)
    coordinator.executor.async_compensate_ev_auto_start = AsyncMock(
        side_effect=[
            SimpleNamespace(applied=False),
            SimpleNamespace(applied=False),
            SimpleNamespace(applied=True),
        ]
    )

    first = asyncio.run(coordinator._async_compensate_ev_auto_start(require_unowned=False))

    assert first.applied is False
    assert coordinator._ev_auto_start_compensation_pending is True
    assert scheduled[0][0] == coordinator_module.EV_AUTO_START_COMPENSATION_RETRY_SECONDS
    coordinator._schedule_ev_auto_start_compensation_retry()
    assert len(scheduled) == 1

    coordinator._clear_ev_auto_start_compensation()
    assert cancelled == [True]
    scheduled[0][1](None)
    assert queued_tasks == []

    second = asyncio.run(coordinator._async_compensate_ev_auto_start(require_unowned=False))
    assert second.applied is False
    scheduled[1][1](None)
    assert len(queued_tasks) == 1

    asyncio.run(queued_tasks.pop())

    assert coordinator.executor.async_compensate_ev_auto_start.await_count == 3
    assert coordinator._ev_auto_start_compensation_pending is False
    assert coordinator._ev_auto_start_retry_cancel is None
    assert coordinator.refresh_requested == 3


def test_queued_ev_auto_start_retry_is_invalidated_when_compensation_clears(
    monkeypatch: object,
) -> None:
    scheduled: list[tuple[float, object]] = []
    queued_tasks: list[object] = []
    monkeypatch.setattr(
        coordinator_module,
        "async_call_later",
        lambda hass, delay, action: scheduled.append((delay, action)) or (lambda: None),
    )
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGING: "sensor.ev_charging"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
        },
        hass=FakeHass({"sensor.ev_charging": "charging"}),
        store_data={"production": {"armed": True}},
    )
    coordinator.async_update_listeners = lambda: None
    coordinator._async_create_listener_task = lambda task: queued_tasks.append(task)
    coordinator.executor.async_compensate_ev_auto_start = AsyncMock(return_value=SimpleNamespace(applied=False))

    asyncio.run(coordinator._async_compensate_ev_auto_start(require_unowned=False))
    scheduled[0][1](None)
    assert len(queued_tasks) == 1

    coordinator.executor.ev_start_feedback_expected_until = datetime.now(UTC) + timedelta(minutes=1)
    assert _consume_expected_ev_start_feedback(
        coordinator.executor,
        datetime.now(UTC),
    )
    coordinator._clear_ev_auto_start_compensation()
    asyncio.run(queued_tasks.pop())

    assert coordinator.executor.async_compensate_ev_auto_start.await_count == 1
    assert coordinator._ev_auto_start_compensation_pending is False
    assert coordinator._ev_auto_start_retry_cancel is None


def test_inactive_ev_feedback_cancels_pending_auto_start_retry(
    monkeypatch: object,
) -> None:
    callbacks: list[object] = []
    cancelled: list[bool] = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entity_ids, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(
        coordinator_module,
        "async_call_later",
        lambda hass, delay, action: lambda: None,
    )
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGING: "sensor.ev_charging"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
        },
        hass=FakeHass({"sensor.ev_charging": "connected"}),
        store_data={"production": {"armed": True}},
    )
    coordinator._ev_auto_start_compensation_pending = True
    coordinator._ev_auto_start_retry_cancel = lambda: cancelled.append(True)

    coordinator.async_start_listeners()
    callbacks[0](FakeEvent("sensor.ev_charging", "charging", "unavailable"))

    assert coordinator._ev_auto_start_compensation_pending is True
    assert coordinator._ev_auto_start_retry_cancel is not None
    assert cancelled == []

    callbacks[0](FakeEvent("sensor.ev_charging", "charging", "connected"))

    assert coordinator._ev_auto_start_compensation_pending is False
    assert coordinator._ev_auto_start_retry_cancel is None
    assert cancelled == [True]

    coordinator._ev_auto_start_compensation_pending = True
    coordinator._ev_auto_start_retry_cancel = lambda: cancelled.append(True)
    result = asyncio.run(coordinator._async_compensate_ev_auto_start(require_unowned=False))

    assert result is None
    assert coordinator._ev_auto_start_compensation_pending is False
    assert cancelled == [True, True]


@pytest.mark.parametrize("feedback_state", ["unknown", "unavailable"])
def test_pending_ev_auto_start_compensation_retries_with_indeterminate_feedback(
    monkeypatch: object,
    feedback_state: str,
) -> None:
    scheduled: list[tuple[float, object]] = []
    monkeypatch.setattr(
        coordinator_module,
        "async_call_later",
        lambda hass, delay, action: scheduled.append((delay, action)) or (lambda: None),
    )
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGING: "sensor.ev_charging"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
        },
        hass=FakeHass({"sensor.ev_charging": feedback_state}),
        store_data={"production": {"armed": True}},
    )
    coordinator.async_update_listeners = lambda: None
    coordinator.executor.async_compensate_ev_auto_start = AsyncMock(return_value=SimpleNamespace(applied=False))
    coordinator._ev_auto_start_compensation_pending = True

    result = asyncio.run(coordinator._async_compensate_ev_auto_start(require_unowned=False))

    assert result.applied is False
    coordinator.executor.async_compensate_ev_auto_start.assert_awaited_once_with(None)
    assert coordinator._ev_auto_start_compensation_pending is True
    assert scheduled[0][0] == coordinator_module.EV_AUTO_START_COMPENSATION_RETRY_SECONDS


def test_ev_auto_start_compensation_exception_schedules_retry(
    monkeypatch: object,
) -> None:
    scheduled: list[tuple[float, object]] = []
    monkeypatch.setattr(
        coordinator_module,
        "async_call_later",
        lambda hass, delay, action: scheduled.append((delay, action)) or (lambda: None),
    )
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGING: "sensor.ev_charging"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
        },
        hass=FakeHass({"sensor.ev_charging": "charging"}),
        store_data={"production": {"armed": True}},
    )
    coordinator.executor.async_compensate_ev_auto_start = AsyncMock(side_effect=RuntimeError("store unavailable"))

    with pytest.raises(RuntimeError, match="store unavailable"):
        asyncio.run(coordinator._async_compensate_ev_auto_start(require_unowned=False))

    assert coordinator._ev_auto_start_compensation_pending is True
    assert scheduled[0][0] == coordinator_module.EV_AUTO_START_COMPENSATION_RETRY_SECONDS
    assert coordinator.refresh_requested == 0


def test_ev_auto_start_compensation_requires_armed_master_control() -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGING: "sensor.ev_charging"},
        options={CONF_EV_CONTROL_ENABLED: True},
        hass=FakeHass({"sensor.ev_charging": "charging"}),
    )

    result = asyncio.run(coordinator._async_compensate_ev_auto_start(require_unowned=False))

    assert result is None
    assert coordinator.executor.ev_auto_start_compensations == []
    assert coordinator.refresh_requested == 0


def test_ev_auto_start_compensation_preserves_expected_start_feedback() -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGING: "sensor.ev_charging"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
        },
        hass=FakeHass({"sensor.ev_charging": "charging"}),
        store_data={"production": {"armed": True}},
    )
    coordinator.executor.ev_start_feedback_expected_until = datetime.now(UTC) + timedelta(minutes=1)

    result = asyncio.run(coordinator._async_compensate_ev_auto_start(require_unowned=True))

    assert result is None
    assert coordinator.executor.ev_auto_start_compensations == []
    assert coordinator.refresh_requested == 0


def _owned_charging_coordinator(now: datetime) -> EnergyPlannerCoordinator:
    mapping = {CONF_EV_CHARGER: "switch.ev", CONF_EV_CHARGING: "sensor.ev_charging"}
    coordinator = _coordinator_for_runtime_services(
        entry_data=mapping,
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False, CONF_EV_CONTROL_ENABLED: True},
        hass=FakeHass({"switch.ev": "on", "sensor.ev_charging": "charging"}),
        store_data={
            "production": {"armed": True},
            "ownership": {
                "ev_smart_charging_state": {CONF_EV_CHARGER: "off"},
                "ev_smart_charging_control_topology": dict(mapping),
            },
        },
    )
    coordinator.data = replace(
        _plan("owned"),
        created_at=now,
        actions=[
            PlanAction(
                "charge",
                "owned",
                now - timedelta(minutes=4),
                now + timedelta(minutes=1),
                ActionAsset.EV,
                ActionKind.EV_SCHEDULE,
                {"charging_required_now": True},
                [],
                [],
                0,
                1,
            )
        ],
    )
    coordinator.async_update_listeners = lambda: None
    return coordinator


@pytest.mark.parametrize("require_unowned", [False, True])
@pytest.mark.parametrize("expected", ["expired", "consumed", "fresh"])
def test_auto_start_compensation_preserves_current_owned_charging(require_unowned, expected) -> None:
    now = dt_util.utcnow()
    coordinator = _owned_charging_coordinator(now)
    coordinator.executor.ev_start_feedback_expected_until = (
        None if expected == "consumed" else now + timedelta(minutes=1 if expected == "fresh" else -1)
    )
    coordinator._ev_auto_start_compensation_pending = True
    cancelled = []
    coordinator._ev_auto_start_retry_cancel = lambda: cancelled.append(True)

    assert asyncio.run(coordinator._async_compensate_ev_auto_start(require_unowned=require_unowned)) is None
    assert coordinator.executor.ev_auto_start_compensations == []
    assert not coordinator._ev_auto_start_compensation_pending
    assert cancelled == [True]


@pytest.mark.parametrize(
    "blocked",
    [
        "no_ownership",
        "other_topology",
        "off",
        "unknown",
        "missing_charger",
        "no_charger_mapping",
        "no_plan",
        "unsafe",
        "disabled",
        "paused",
        "capacity_issue",
        "stop",
        "idle_schedule",
        "expired",
        "future",
        "other_asset",
    ],
)
def test_auto_start_compensation_requires_current_owned_intent(blocked) -> None:
    now = dt_util.utcnow()
    coordinator = _owned_charging_coordinator(now)
    plan = coordinator.data
    action = plan.actions[0]
    if blocked == "no_ownership":
        coordinator.store.data["ownership"] = {}
    elif blocked == "other_topology":
        coordinator.store.data["ownership"]["ev_smart_charging_control_topology"] = {CONF_EV_CHARGER: "switch.old"}
    elif blocked in {"off", "unknown", "missing_charger"}:
        coordinator.hass.states.values["switch.ev"] = None if blocked == "missing_charger" else blocked
    elif blocked == "no_charger_mapping":
        coordinator.entry.data.pop(CONF_EV_CHARGER)
        coordinator.store.data["ownership"]["ev_smart_charging_control_topology"].pop(CONF_EV_CHARGER)
    elif blocked == "no_plan":
        coordinator.data = None
    elif blocked == "unsafe":
        plan.health = InputHealth.UNSAFE
    elif blocked == "disabled":
        plan.mode = PlannerMode.DISABLED
    elif blocked == "paused":
        coordinator.store.data["control_pause"] = {"active": True, "assets": ["ev"]}
    elif blocked == "capacity_issue":
        plan.input_issues = ["grid_import_limit_exceeded"]
    elif blocked == "stop":
        action.kind = ActionKind.EV_STOP
    elif blocked == "idle_schedule":
        action.desired_state["charging_required_now"] = False
    elif blocked == "expired":
        action.execute_not_after = now
    elif blocked == "future":
        action.execute_not_before = now + timedelta(minutes=1)
    elif blocked == "other_asset":
        action.asset = ActionAsset.DAIKIN
    assert asyncio.run(coordinator._async_compensate_ev_auto_start(require_unowned=True)).applied
    assert len(coordinator.executor.ev_auto_start_compensations) == 1


def test_recovered_charging_feedback_does_not_stop_owned_current_charge(monkeypatch) -> None:
    async def run():
        callbacks = []
        monkeypatch.setattr(
            coordinator_module,
            "async_track_state_change_event",
            lambda hass, ids, callback: callbacks.append(callback) or (lambda: None),
        )
        monkeypatch.setattr(coordinator_module, "async_call_later", lambda hass, delay, callback: lambda: None)
        coordinator = _owned_charging_coordinator(dt_util.utcnow())
        tasks = []
        coordinator._async_create_listener_task = lambda coro: tasks.append(asyncio.create_task(coro))
        coordinator.async_start_listeners()
        await asyncio.gather(*tasks)
        for old in ["unavailable", "unknown", "connected"]:
            callbacks[0](FakeEvent("sensor.ev_charging", old, "charging"))
            await asyncio.gather(*tasks)
        assert coordinator.executor.ev_auto_start_compensations == []
        assert coordinator.refresh_requested == 0

    asyncio.run(run())


def test_control_activation_preserves_just_issued_owned_start_without_committed_plan() -> None:
    now = dt_util.utcnow()
    coordinator = _owned_charging_coordinator(now)
    coordinator.data = None
    coordinator.executor.ev_start_feedback_expected_until = now + timedelta(minutes=1)
    assert asyncio.run(coordinator._async_compensate_ev_auto_start(require_unowned=False)) is None
    assert coordinator.executor.ev_auto_start_compensations == []


@pytest.mark.parametrize("running", [False, True])
def test_manual_hvac_override_replaces_existing_override_and_turns_on_helper(running: bool) -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.manual_override"},
        hass=FakeHass({"input_boolean.manual_override": "on"}),
    )
    coordinator.hass.is_running = running
    coordinator.overrides = [
        SimpleNamespace(kind="manual_hvac", reason="old"),
        SimpleNamespace(kind="other", reason="kept"),
    ]

    async def release_while_serialized(reason: str) -> None:
        assert coordinator._planner_lock.locked()
        assert coordinator._refresh_generation == 1
        coordinator.executor.hvac_releases.append(reason)

    coordinator.executor.async_release_hvac_control = release_while_serialized

    asyncio.run(coordinator.async_set_manual_hvac_override(15, "user_change"))

    assert [override.kind for override in coordinator.overrides] == ["other", "manual_hvac"]
    assert coordinator.overrides[-1].reason == "user_change"
    assert coordinator.store.data["overrides"] == coordinator.overrides
    assert "manual_hvac_override_expires_at" in coordinator.store.data["ownership"]
    assert coordinator.hass.services.calls == [
        (
            "input_boolean",
            "turn_on",
            {"entity_id": "input_boolean.manual_override"},
            True,
        )
    ]
    assert coordinator.executor.hvac_releases == ["user_change"]
    assert coordinator.refresh_requested == 1
    assert coordinator._refresh_generation == 1


def test_manual_hvac_override_releases_control_when_helper_service_fails() -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.manual_override"},
        hass=FakeHass({"input_boolean.manual_override": "on"}),
    )

    async def fail_helper(*args: object, **kwargs: object) -> None:
        raise RuntimeError("helper unavailable")

    coordinator.hass.services.async_call = fail_helper

    with pytest.raises(RuntimeError, match="helper unavailable"):
        asyncio.run(coordinator.async_set_manual_hvac_override(15, "user_change"))

    assert coordinator.overrides[-1].reason == "user_change"
    assert coordinator.executor.hvac_releases == ["user_change"]
    assert coordinator.refresh_requested == 1
    assert coordinator._manual_override_helper_guard is None


def test_manual_override_helper_uses_configured_timeout_and_can_be_cleared() -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.manual_override"},
        options={"manual_hvac_override_minutes": 45},
    )
    before = datetime.now(UTC)

    asyncio.run(coordinator._async_handle_manual_override_helper(True))

    assert coordinator.overrides[0].source == "helper"
    assert (
        before + timedelta(minutes=45)
        <= coordinator.overrides[0].expires_at
        <= datetime.now(UTC) + timedelta(minutes=45)
    )
    assert coordinator.executor.hvac_releases == ["manual_override_helper_on"]
    assert coordinator.store.data["ownership"]["manual_hvac_override_expires_at"] == (
        coordinator.overrides[0].expires_at
    )

    coordinator.store.data["ownership"]["ev_smart_charging_state"] = "off"
    original_save_overrides = coordinator.store.async_save_overrides
    original_save_ownership = coordinator.store.async_save_ownership

    async def save_overrides_while_serialized(overrides: list[Override]) -> None:
        assert coordinator._planner_lock.locked()
        await original_save_overrides(overrides)

    async def save_ownership_while_serialized(ownership: dict[str, object]) -> None:
        assert coordinator._planner_lock.locked()
        await original_save_ownership(ownership)

    coordinator.store.async_save_overrides = save_overrides_while_serialized
    coordinator.store.async_save_ownership = save_ownership_while_serialized
    asyncio.run(coordinator._async_handle_manual_override_helper(False))

    assert coordinator.overrides == []
    assert "manual_hvac_override_expires_at" not in coordinator.store.data["ownership"]
    assert coordinator.store.data["ownership"]["ev_smart_charging_state"] == "off"
    assert coordinator.refresh_requested == 2


def test_manual_override_helper_off_preserves_timed_override() -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.manual_override"},
        hass=FakeHass({"input_boolean.manual_override": "on"}),
    )
    expires_at = datetime.now(UTC) + timedelta(minutes=30)
    coordinator.overrides = [
        Override(
            kind="manual_hvac",
            source="service",
            expires_at=expires_at,
            reason="timed_service_override",
        )
    ]
    coordinator.store.data["ownership"] = {
        "manual_hvac_override_expires_at": expires_at,
    }

    asyncio.run(coordinator._async_handle_manual_override_helper(False))

    assert coordinator.overrides[0].source == "service"
    assert coordinator.overrides[0].expires_at == expires_at
    assert coordinator.store.data["ownership"]["manual_hvac_override_expires_at"] == expires_at


def test_detected_manual_override_does_not_replace_authoritative_helper() -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.manual_override"},
        hass=FakeHass({"input_boolean.manual_override": "on"}),
    )
    helper_override = Override(
        kind="manual_hvac",
        source="helper",
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
        reason="manual_override_helper_on",
    )
    coordinator.overrides = [helper_override]

    asyncio.run(
        coordinator.async_set_manual_hvac_override(
            15,
            "daikin_state_changed",
        )
    )

    assert coordinator.overrides[0] == helper_override
    assert coordinator.overrides[1].source == "service"
    assert coordinator.overrides[1].expires_at is not None
    assert coordinator.store.data["ownership"]["manual_hvac_override_expires_at"] == helper_override.expires_at

    asyncio.run(coordinator._async_handle_manual_override_helper(False))

    assert len(coordinator.overrides) == 1
    assert coordinator.overrides[0].source == "service"
    assert coordinator.store.data["ownership"]["manual_hvac_override_expires_at"] == (
        coordinator.overrides[0].expires_at
    )


def test_hvac_control_from_ownership_normalizes_legacy_records() -> None:
    started_at = datetime.now(UTC) - timedelta(minutes=10)
    assert _hvac_control_from_ownership(
        {
            "climate_automations": {"automation.hvac": "on"},
            "planner_takeover_started_at": started_at,
        }
    ) == {"legacy_ownership": True}
    assert _hvac_control_from_ownership(
        {
            "hvac_control": {"phase": "peak_coast"},
            "hvac_release_hold_until": started_at,
        }
    ) == {"phase": "peak_coast", "released_until": started_at}
    assert _hvac_control_from_ownership(
        {
            "hvac_control": {"phase": "away_off", "started_at": "not-a-date"},
            "planner_takeover_started_at": started_at,
        }
    ) == {"phase": "away_off", "started_at": started_at}


def test_expired_manual_hvac_helper_cleanup_retries_after_service_failure() -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.manual_override"},
        hass=FakeHass({"input_boolean.manual_override": "on"}),
    )
    coordinator.store.data["ownership"] = {
        "manual_hvac_override_expires_at": "2000-01-01T00:00:00+00:00",
    }

    async def fail_service(*args: object, **kwargs: object) -> None:
        raise RuntimeError("helper unavailable")

    coordinator.hass.services.async_call = fail_service

    asyncio.run(coordinator._async_clear_expired_manual_hvac_state())

    assert "manual_hvac_override_expires_at" in coordinator.store.data["ownership"]
    assert coordinator._manual_override_helper_guard is None


def test_expired_manual_hvac_state_removes_persisted_expiry() -> None:
    coordinator = _coordinator_for_runtime_services()
    coordinator.store.data["ownership"] = {
        "manual_hvac_override_expires_at": "2000-01-01T00:00:00+00:00",
        "unrelated": True,
    }

    assert asyncio.run(coordinator._async_clear_expired_manual_hvac_state()) is True
    assert coordinator.store.data["ownership"] == {"unrelated": True}


def test_expired_manual_hvac_cleanup_preserves_ownership_added_during_helper_call() -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.manual_override"},
        hass=FakeHass({"input_boolean.manual_override": "on"}),
    )
    coordinator.store.data["ownership"] = {
        "manual_hvac_override_expires_at": "2000-01-01T00:00:00+00:00",
    }

    async def helper_call(*args: object, **kwargs: object) -> None:
        coordinator.store.data["ownership"] = {
            **coordinator.store.data["ownership"],
            "ev_smart_charging_state": {"switch.ev": "off"},
        }

    coordinator.hass.services.async_call = helper_call

    assert asyncio.run(coordinator._async_clear_expired_manual_hvac_state()) is True
    assert coordinator.store.data["ownership"] == {
        "ev_smart_charging_state": {"switch.ev": "off"},
    }


def test_expired_manual_hvac_cleanup_keeps_override_until_helper_turns_off() -> None:
    coordinator = _coordinator_for_runtime_services()
    coordinator._async_clear_expired_manual_hvac_state = AsyncMock(return_value=False)

    asyncio.run(coordinator._async_reconcile_expired_manual_hvac_state(True))

    assert coordinator.overrides == [
        Override(
            kind="manual_hvac",
            source="helper",
            expires_at=None,
            reason="manual_hvac_helper_cleanup_failed",
        )
    ]

    coordinator._async_clear_expired_manual_hvac_state = AsyncMock(return_value=True)
    asyncio.run(coordinator._async_reconcile_expired_manual_hvac_state(True))

    assert coordinator.overrides == []


def test_manual_hvac_change_handler_uses_configured_duration() -> None:
    coordinator = _coordinator_for_runtime_services(options={"manual_hvac_override_minutes": 45})

    asyncio.run(
        coordinator._async_handle_manual_hvac_change(
            "climate_zone_changed",
            preserve_zone_entity_id="climate.bedrooms",
        )
    )

    assert coordinator.overrides[-1].reason == "climate_zone_changed"
    assert coordinator.executor.hvac_release_preserved_zones == ["climate.bedrooms"]
    assert coordinator.executor.hvac_release_preserved_main == [False]
    assert coordinator.refresh_requested == 1


@pytest.mark.parametrize("save_failed", [False, True])
def test_manual_main_hvac_change_handler_preserves_user_state(save_failed: bool) -> None:
    coordinator = _coordinator_for_runtime_services(options={"manual_hvac_override_minutes": 45})
    if save_failed:
        coordinator.store.async_save_overrides = AsyncMock(side_effect=HomeAssistantError("save failed"))
        with pytest.raises(HomeAssistantError, match="save failed"):
            asyncio.run(coordinator._async_handle_manual_hvac_change("daikin_state_changed", preserve_main_state=True))
        assert coordinator.store.async_save_overrides.await_count == 2
        assert not coordinator.executor.hvac_releases
        return

    asyncio.run(
        coordinator._async_handle_manual_hvac_change(
            "daikin_state_changed",
            preserve_main_state=True,
        )
    )

    assert coordinator.overrides[-1].reason == "daikin_state_changed"
    assert coordinator.executor.hvac_release_preserved_main == [True]
    assert coordinator.refresh_requested == 1


def test_production_control_runtime_methods_update_store_and_refresh() -> None:
    coordinator = _coordinator_for_runtime_services(
        store_data={
            "production": {"dry_run_ready_cycles": 3},
            "ownership": {"hvac_control": {"phase": "peak_coast"}},
        }
    )

    asyncio.run(coordinator.async_arm_production_control("operator_ack"))
    asyncio.run(coordinator.async_disarm_production_control("operator_stop"))
    asyncio.run(coordinator.async_pause_control(30, "maintenance", "ev"))
    asyncio.run(coordinator.async_resume_control("maintenance_done"))

    assert coordinator.store.production_saves[0]["armed"] is True
    assert coordinator.store.production_saves[0]["armed_reason"] == "operator_ack"
    assert coordinator.store.production_saves[1]["armed"] is False
    assert coordinator.store.production_saves[1]["disarmed_reason"] == "operator_stop"
    assert coordinator.executor.hvac_releases == ["production_control_disarmed"]
    assert coordinator.store.control_pause_saves[0]["assets"] == ["ev"]
    assert coordinator.store.control_pause_saves[0]["reason"] == "maintenance"
    assert coordinator.store.control_pause_saves[1]["active"] is False
    assert coordinator.store.control_pause_saves[1]["reason"] == "maintenance_done"
    assert coordinator.refresh_requested == 2
    assert coordinator._refresh_generation == 2
    assert coordinator._pending_refresh_trigger == "control_resumed"


@pytest.mark.parametrize("permission", [None, "battery_charge_enabled", "battery_preserve_enabled"])
def test_combined_active_control_respects_selected_areas_and_arms(monkeypatch: object, permission: str | None) -> None:
    class ConfigEntries:
        def async_update_entry(self, entry: FakeEntry, *, options: dict[str, object]) -> None:
            entry.options = options

    coordinator = _coordinator_for_runtime_services(
        entry_data={
            CONF_DAIKIN_CLIMATE: "climate.home",
            CONF_EV_CHARGER: "switch.ev",
            CONF_ENPHASE_PROFILE: "select.profile",
        },
        options={
            CONF_PLANNER_ENABLED: False,
            CONF_DRY_RUN: True,
            CONF_EV_CONTROL_ENABLED: permission is None,
            CONF_CLIMATE_CONTROL_ENABLED: False,
            CONF_ENPHASE_CONTROL_ENABLED: permission is None,
            **({"enphase_battery_import_control_enabled": True, permission: True} if permission else {}),
        },
    )
    coordinator.hass.config_entries = ConfigEntries()
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_control_mode_state = (False, True)
    monkeypatch.setattr(
        coordinator_module,
        "build_preflight_report",
        lambda hass, coordinator_arg: {"safe_to_activate_now": True},
    )
    monkeypatch.setattr(
        startup_recovery_module,
        "build_preflight_report",
        lambda hass, coordinator_arg: {"safe_to_activate_now": True},
    )

    asyncio.run(coordinator.async_set_active_control(True))

    assert coordinator.entry.options[CONF_PLANNER_ENABLED] is True
    assert coordinator.entry.options[CONF_DRY_RUN] is False
    assert coordinator.entry.options[CONF_EV_CONTROL_ENABLED] is (permission is None)
    assert coordinator.entry.options[CONF_CLIMATE_CONTROL_ENABLED] is False
    assert coordinator.entry.options[CONF_ENPHASE_CONTROL_ENABLED] is (permission is None)
    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.store.data["production"]["armed_reason"] == "automatic_control_enabled"
    assert coordinator.active_control is True


def test_enabling_master_control_compensates_running_ev(
    monkeypatch: object,
) -> None:
    class ConfigEntries:
        def async_update_entry(self, entry: FakeEntry, *, options: dict[str, object]) -> None:
            entry.options = options

    coordinator = _coordinator_for_runtime_services(
        entry_data={
            CONF_EV_CHARGER: "switch.ev",
            CONF_EV_CHARGING: "sensor.ev_charging",
        },
        options={
            CONF_PLANNER_ENABLED: False,
            CONF_DRY_RUN: True,
            CONF_EV_CONTROL_ENABLED: True,
        },
        hass=FakeHass({"sensor.ev_charging": "charging"}),
    )
    coordinator.hass.config_entries = ConfigEntries()
    monkeypatch.setattr(
        coordinator_module,
        "build_preflight_report",
        lambda hass, coordinator_arg: {"safe_to_activate_now": True},
    )
    monkeypatch.setattr(
        startup_recovery_module,
        "build_preflight_report",
        lambda hass, coordinator_arg: {"safe_to_activate_now": True},
    )
    compensate = AsyncMock(return_value=None)
    coordinator._async_compensate_ev_auto_start = compensate

    asyncio.run(coordinator.async_set_active_control(True))

    compensate.assert_awaited_once_with(require_unowned=False)


def test_effective_control_requires_active_intent_and_current_preflight(monkeypatch: object) -> None:
    coordinator = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False},
        store_data={"production": {"armed": True}},
    )
    report = {"active_control_ready": True}
    monkeypatch.setattr(
        coordinator_module,
        "build_preflight_report",
        lambda hass, coordinator_arg, **kwargs: report,
    )
    monkeypatch.setattr(
        startup_recovery_module,
        "build_preflight_report",
        lambda hass, coordinator_arg: report,
    )

    assert coordinator.effective_control is True

    coordinator._export_operator_arm = coordinator_module._ExportOperatorArm({"armed": False})
    assert coordinator.effective_control is False
    coordinator._export_operator_arm = coordinator_module._ExportOperatorArm({"armed": True})
    assert coordinator.effective_control is True
    coordinator._export_operator_arm = None

    report["active_control_ready"] = False
    assert coordinator.effective_control is False

    coordinator.entry.options[CONF_DRY_RUN] = True
    report["active_control_ready"] = True
    assert coordinator.effective_control is False


def test_combined_active_control_stays_pending_until_evidence_is_ready(monkeypatch: object) -> None:
    class ConfigEntries:
        def async_update_entry(self, entry: FakeEntry, *, options: dict[str, object]) -> None:
            entry.options = options

    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_DAIKIN_CLIMATE: "climate.home"},
        options={
            CONF_PLANNER_ENABLED: False,
            CONF_DRY_RUN: True,
            CONF_CLIMATE_CONTROL_ENABLED: True,
        },
    )
    coordinator.hass.config_entries = ConfigEntries()
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_control_mode_state = (False, True)
    monkeypatch.setattr(
        coordinator_module,
        "build_preflight_report",
        lambda hass, coordinator_arg: {
            "safe_to_activate_now": False,
            "production": {"dry_run_ready_cycles": 1, "dry_run_evidence_complete": False},
            "checks": [],
        },
    )
    monkeypatch.setattr(
        startup_recovery_module,
        "build_preflight_report",
        lambda hass, coordinator_arg: {
            "safe_to_activate_now": False,
            "production": {"dry_run_ready_cycles": 1, "dry_run_evidence_complete": False},
            "checks": [],
        },
    )

    coordinator.async_start_startup_auto_recovery = Mock()
    asyncio.run(coordinator.async_set_active_control(True))
    assert coordinator.automatic_control_requested
    assert coordinator.store.data["production"]["startup_auto_recovery"]["status"] == "waiting_for_safe"
    coordinator.async_start_startup_auto_recovery.assert_called_once()
    assert coordinator.entry.options[CONF_CLIMATE_CONTROL_ENABLED] is True
    assert coordinator.store.data.get("production", {}).get("armed") is not True


def test_combined_active_control_requires_a_selected_device(monkeypatch: object) -> None:
    class ConfigEntries:
        def async_update_entry(self, entry: FakeEntry, *, options: dict[str, object]) -> None:
            entry.options = options

    coordinator = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: False, CONF_DRY_RUN: True},
    )
    coordinator.hass.config_entries = ConfigEntries()
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_control_mode_state = (False, True)
    monkeypatch.setattr(
        coordinator_module,
        "build_preflight_report",
        lambda hass, coordinator_arg: {
            "safe_to_activate_now": True,
            "production": {
                "device_controls": {"ev": False, "climate": False, "enphase": False},
            },
        },
    )
    monkeypatch.setattr(
        startup_recovery_module,
        "build_preflight_report",
        lambda hass, coordinator_arg: {
            "safe_to_activate_now": True,
            "production": {
                "device_controls": {"ev": False, "climate": False, "enphase": False},
            },
        },
    )

    with pytest.raises(HomeAssistantError) as error:
        asyncio.run(coordinator.async_set_active_control(True))

    assert error.value.translation_key == "active_control_no_device_selected"
    assert coordinator.entry.options[CONF_DRY_RUN] is True
    assert coordinator.store.data.get("production", {}).get("armed") is not True


@pytest.mark.parametrize(
    ("option_key", "executor_asset", "reason"),
    [
        (CONF_EV_CONTROL_ENABLED, "ev", "ev_control_disabled"),
        (CONF_CLIMATE_CONTROL_ENABLED, "daikin", "hvac_control_disabled"),
        (CONF_ENPHASE_CONTROL_ENABLED, "enphase", "enphase_control_disabled"),
    ],
)
def test_device_control_disable_while_active_restores_only_selected_asset(
    option_key: str,
    executor_asset: str,
    reason: str,
) -> None:
    class ConfigEntries:
        def async_update_entry(self, entry: FakeEntry, *, options: dict[str, object]) -> None:
            entry.options = options

    coordinator = _coordinator_for_runtime_services(
        entry_data={
            CONF_EV_CHARGER: "switch.ev",
            CONF_DAIKIN_CLIMATE: "climate.home",
            CONF_ENPHASE_PROFILE: "select.profile",
        },
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
            CONF_CLIMATE_CONTROL_ENABLED: True,
            CONF_ENPHASE_CONTROL_ENABLED: True,
        },
        store_data={"production": {"armed": True}},
    )
    coordinator.hass.config_entries = ConfigEntries()
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_control_mode_state = (True, False)

    asyncio.run(coordinator.async_set_device_control(option_key, False))

    assert coordinator.entry.options[option_key] is False
    assert (
        sum(
            bool(coordinator.entry.options[key])
            for key in (
                CONF_EV_CONTROL_ENABLED,
                CONF_CLIMATE_CONTROL_ENABLED,
                CONF_ENPHASE_CONTROL_ENABLED,
            )
        )
        == 2
    )
    assert coordinator.entry.options[CONF_DRY_RUN] is False
    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.executor.device_restores == [(executor_asset, reason)]
    assert coordinator.executor.restored == []
    assert coordinator.active_control is True


def test_device_control_restore_failure_still_turns_switch_off_and_keeps_master_armed() -> None:
    class ConfigEntries:
        def async_update_entry(self, entry: FakeEntry, *, options: dict[str, object]) -> None:
            entry.options = options

    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_ENPHASE_PROFILE: "select.profile"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_ENPHASE_CONTROL_ENABLED: True,
        },
        store_data={"production": {"armed": True}},
    )
    coordinator.hass.config_entries = ConfigEntries()
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_control_mode_state = (True, False)
    coordinator.executor.device_restore_result = SimpleNamespace(result=OutcomeResult.FAILED)

    asyncio.run(coordinator.async_set_device_control(CONF_ENPHASE_CONTROL_ENABLED, False))

    assert coordinator.entry.options[CONF_ENPHASE_CONTROL_ENABLED] is False
    assert coordinator.entry.options[CONF_DRY_RUN] is False
    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.executor.device_restores == [("enphase", "enphase_control_disabled")]
    assert coordinator.refresh_requested == 1


def test_device_control_disable_remains_off_when_restore_fails_while_master_is_off() -> None:
    class ConfigEntries:
        def async_update_entry(self, entry: FakeEntry, *, options: dict[str, object]) -> None:
            entry.options = options

    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_ENPHASE_PROFILE: "select.profile"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: True,
            CONF_ENPHASE_CONTROL_ENABLED: True,
        },
        store_data={"production": {"armed": False}},
    )
    coordinator.hass.config_entries = ConfigEntries()
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_control_mode_state = (True, True)
    coordinator.executor.device_restore_result = SimpleNamespace(result=OutcomeResult.FAILED)

    asyncio.run(coordinator.async_set_device_control(CONF_ENPHASE_CONTROL_ENABLED, False))

    assert coordinator.entry.options[CONF_ENPHASE_CONTROL_ENABLED] is False
    assert coordinator.executor.device_restores == [("enphase", "enphase_control_disabled")]
    assert coordinator.refresh_requested == 1


def test_device_control_disable_remains_off_after_unexpected_restore_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class ConfigEntries:
        def async_update_entry(self, entry: FakeEntry, *, options: dict[str, object]) -> None:
            entry.options = options

    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGER: "switch.ev"},
        options={CONF_EV_CONTROL_ENABLED: True},
    )
    coordinator.hass.config_entries = ConfigEntries()
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_control_mode_state = (False, True)

    async def fail_restore(asset: str, reason: str) -> object:
        raise RuntimeError(f"{asset}:{reason}")

    coordinator.executor.async_restore_device_control = fail_restore

    with caplog.at_level(logging.ERROR):
        asyncio.run(coordinator.async_set_device_control(CONF_EV_CONTROL_ENABLED, False))

    assert coordinator.entry.options[CONF_EV_CONTROL_ENABLED] is False
    assert coordinator.refresh_requested == 1
    assert "Unexpected error while restoring ev" in caplog.text


def test_device_control_disable_remains_successful_when_options_listener_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class ConfigEntries:
        def async_update_entry(self, entry: FakeEntry, *, options: dict[str, object]) -> None:
            entry.options = options

    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGER: "switch.ev"},
        options={CONF_EV_CONTROL_ENABLED: True},
    )
    coordinator.hass.config_entries = ConfigEntries()
    listener_updates = 0

    async def fail_options_update() -> None:
        raise RuntimeError("options listener failed")

    def update_listeners() -> None:
        nonlocal listener_updates
        listener_updates += 1

    coordinator.async_handle_options_update = fail_options_update
    coordinator.async_update_listeners = update_listeners

    with caplog.at_level(logging.ERROR):
        asyncio.run(coordinator.async_set_device_control(CONF_EV_CONTROL_ENABLED, False))

    assert coordinator.entry.options[CONF_EV_CONTROL_ENABLED] is False
    assert coordinator.executor.options[CONF_EV_CONTROL_ENABLED] is False
    assert listener_updates == 1
    assert "Unexpected error while applying the disabled ev control option" in caplog.text


def test_concurrent_device_control_changes_preserve_every_selector() -> None:
    class ConfigEntries:
        def async_update_entry(self, entry: FakeEntry, *, options: dict[str, object]) -> None:
            entry.options = options

    coordinator = _coordinator_for_runtime_services(
        entry_data={
            CONF_EV_CHARGER: "switch.ev",
            CONF_DAIKIN_CLIMATE: "climate.home",
            CONF_ENPHASE_PROFILE: "select.profile",
        },
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: True,
            CONF_EV_CONTROL_ENABLED: True,
            CONF_CLIMATE_CONTROL_ENABLED: True,
            CONF_ENPHASE_CONTROL_ENABLED: True,
        },
    )
    coordinator.hass.config_entries = ConfigEntries()
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_control_mode_state = (True, True)
    restores: list[tuple[str, str]] = []

    async def restore_after_yield(asset: str, reason: str) -> object:
        await asyncio.sleep(0)
        restores.append((asset, reason))
        return SimpleNamespace(result=OutcomeResult.RESTORED)

    coordinator.executor.async_restore_device_control = restore_after_yield

    async def disable_all() -> None:
        await asyncio.gather(
            coordinator.async_set_device_control(CONF_CLIMATE_CONTROL_ENABLED, False),
            coordinator.async_set_device_control(CONF_EV_CONTROL_ENABLED, False),
            coordinator.async_set_device_control(CONF_ENPHASE_CONTROL_ENABLED, False),
        )

    asyncio.run(disable_all())

    assert coordinator.entry.options[CONF_CLIMATE_CONTROL_ENABLED] is False
    assert coordinator.entry.options[CONF_EV_CONTROL_ENABLED] is False
    assert coordinator.entry.options[CONF_ENPHASE_CONTROL_ENABLED] is False
    assert {asset for asset, _reason in restores} == {"daikin", "ev", "enphase"}


def test_device_control_enable_while_active_preflights_without_disarming(monkeypatch: object) -> None:
    class ConfigEntries:
        def async_update_entry(self, entry: FakeEntry, *, options: dict[str, object]) -> None:
            entry.options = options

    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGER: "switch.ev", CONF_DAIKIN_CLIMATE: "climate.home"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
            CONF_CLIMATE_CONTROL_ENABLED: False,
        },
        store_data={"production": {"armed": True}},
    )
    coordinator.hass.config_entries = ConfigEntries()
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_control_mode_state = (True, False)
    reports: list[dict[str, object]] = []

    def preflight(hass: object, coordinator_arg: object, *, options_override: dict[str, object]) -> dict[str, object]:
        reports.append(options_override)
        return {
            "safe_to_activate_now": True,
            "control_areas": {
                "ready": ["ev", "hvac"],
                "available": ["ev", "hvac"],
                "confidence_eligible": ["ev", "hvac"],
            },
        }

    monkeypatch.setattr(coordinator_module, "build_preflight_report", preflight)
    monkeypatch.setattr(startup_recovery_module, "build_preflight_report", preflight)

    asyncio.run(coordinator.async_set_device_control(CONF_CLIMATE_CONTROL_ENABLED, True))

    assert reports[0][CONF_CLIMATE_CONTROL_ENABLED] is True
    assert coordinator.entry.options[CONF_CLIMATE_CONTROL_ENABLED] is True
    assert coordinator.entry.options[CONF_DRY_RUN] is False
    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.executor.device_restores == []
    assert coordinator.active_control is True


def test_enabling_ev_control_while_active_compensates_running_charger(
    monkeypatch: object,
) -> None:
    class ConfigEntries:
        def async_update_entry(self, entry: FakeEntry, *, options: dict[str, object]) -> None:
            entry.options = options

    coordinator = _coordinator_for_runtime_services(
        entry_data={
            CONF_EV_CHARGER: "switch.ev",
            CONF_EV_CHARGING: "sensor.ev_charging",
        },
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: False,
        },
        hass=FakeHass({"sensor.ev_charging": "charging"}),
        store_data={"production": {"armed": True}},
    )
    coordinator.hass.config_entries = ConfigEntries()
    monkeypatch.setattr(
        coordinator_module,
        "_control_area_report",
        lambda entry_data, options: {"details": {"ev": {"configured": True}}},
    )
    monkeypatch.setattr(
        coordinator_module,
        "build_preflight_report",
        lambda hass, coordinator_arg, *, options_override: {
            "safe_to_activate_now": True,
            "control_areas": {
                "ready": ["ev"],
                "available": ["ev"],
                "confidence_eligible": ["ev"],
            },
        },
    )
    monkeypatch.setattr(
        startup_recovery_module,
        "build_preflight_report",
        lambda hass, coordinator_arg, *, options_override: {
            "safe_to_activate_now": True,
            "control_areas": {
                "ready": ["ev"],
                "available": ["ev"],
                "confidence_eligible": ["ev"],
            },
        },
    )
    compensate = AsyncMock(return_value=None)
    coordinator._async_compensate_ev_auto_start = compensate

    asyncio.run(coordinator.async_set_device_control(CONF_EV_CONTROL_ENABLED, True))

    compensate.assert_awaited_once_with(require_unowned=False)


@pytest.mark.parametrize(
    ("control_areas", "reason_fragment"),
    [
        (
            {
                "ready": ["ev"],
                "available": ["ev"],
                "confidence_eligible": ["ev"],
            },
            "not ready",
        ),
        (
            {
                "ready": ["ev", "hvac"],
                "available": ["ev"],
                "confidence_eligible": ["ev"],
            },
            "paused",
        ),
        (
            {
                "ready": ["ev", "hvac"],
                "available": ["ev", "hvac"],
                "confidence_eligible": ["ev"],
            },
            "does not meet confidence thresholds",
        ),
    ],
)
def test_device_control_enable_while_active_requires_selected_area_readiness(
    monkeypatch: object,
    control_areas: dict[str, list[str]],
    reason_fragment: str,
) -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGER: "switch.ev", CONF_DAIKIN_CLIMATE: "climate.home"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
            CONF_CLIMATE_CONTROL_ENABLED: False,
        },
        store_data={"production": {"armed": True}},
    )
    monkeypatch.setattr(
        coordinator_module,
        "build_preflight_report",
        lambda hass, coordinator_arg, *, options_override: {
            "safe_to_activate_now": True,
            "control_areas": control_areas,
        },
    )
    monkeypatch.setattr(
        startup_recovery_module,
        "build_preflight_report",
        lambda hass, coordinator_arg, *, options_override: {
            "safe_to_activate_now": True,
            "control_areas": control_areas,
        },
    )

    with pytest.raises(HomeAssistantError) as error:
        asyncio.run(coordinator.async_set_device_control(CONF_CLIMATE_CONTROL_ENABLED, True))

    assert error.value.translation_key == "device_control_not_ready"
    assert reason_fragment in str(error.value)
    assert coordinator.entry.options[CONF_CLIMATE_CONTROL_ENABLED] is False
    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.refresh_requested == 0


def test_device_control_enable_while_active_rejects_failed_preflight(monkeypatch: object) -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGER: "switch.ev", CONF_DAIKIN_CLIMATE: "climate.home"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
            CONF_CLIMATE_CONTROL_ENABLED: False,
        },
        store_data={"production": {"armed": True}},
    )
    monkeypatch.setattr(
        coordinator_module,
        "build_preflight_report",
        lambda hass, coordinator_arg, *, options_override: {
            "safe_to_activate_now": False,
            "production": {"dry_run_ready_cycles": 2, "dry_run_evidence_complete": False},
        },
    )
    monkeypatch.setattr(
        startup_recovery_module,
        "build_preflight_report",
        lambda hass, coordinator_arg, *, options_override: {
            "safe_to_activate_now": False,
            "production": {"dry_run_ready_cycles": 2, "dry_run_evidence_complete": False},
        },
    )

    with pytest.raises(HomeAssistantError) as error:
        asyncio.run(coordinator.async_set_device_control(CONF_CLIMATE_CONTROL_ENABLED, True))

    assert error.value.translation_key == "device_control_not_ready"
    assert coordinator.entry.options[CONF_CLIMATE_CONTROL_ENABLED] is False
    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.refresh_requested == 0


def test_device_control_cannot_enable_unconfigured_area() -> None:
    coordinator = _coordinator_for_runtime_services()

    with pytest.raises(HomeAssistantError) as error:
        asyncio.run(coordinator.async_set_device_control(CONF_EV_CONTROL_ENABLED, True))

    assert error.value.translation_key == "device_control_not_configured"
    assert coordinator.entry.options.get(CONF_EV_CONTROL_ENABLED) is None


def test_device_control_rejects_unknown_option() -> None:
    coordinator = _coordinator_for_runtime_services()

    with pytest.raises(ValueError, match="Unsupported device control option"):
        asyncio.run(coordinator.async_set_device_control("unknown", True))


def test_device_control_unchanged_is_a_noop() -> None:
    coordinator = _coordinator_for_runtime_services(
        options={CONF_EV_CONTROL_ENABLED: True},
    )

    asyncio.run(coordinator.async_set_device_control(CONF_EV_CONTROL_ENABLED, True))

    assert coordinator.refresh_requested == 0
    assert coordinator.store.production_saves == []


def test_combined_active_control_off_restores_review_mode_and_disarms() -> None:
    class ConfigEntries:
        def async_update_entry(self, entry: FakeEntry, *, options: dict[str, object]) -> None:
            entry.options = options

    coordinator = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False},
        store_data={"production": {"armed": True}},
    )
    coordinator.hass.config_entries = ConfigEntries()
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._last_control_mode_state = (True, False)

    asyncio.run(coordinator.async_set_active_control(False))

    assert coordinator.entry.options[CONF_PLANNER_ENABLED] is True
    assert coordinator.entry.options[CONF_DRY_RUN] is True
    assert coordinator.store.data["production"]["armed"] is False
    assert coordinator.store.data["production"]["disarmed_reason"] == "automatic_control_disabled"
    assert coordinator.executor.restored == ["dry_run_enabled"]
    assert coordinator.active_control is False


def test_combined_active_control_is_a_noop_when_already_active() -> None:
    coordinator = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False},
        store_data={"production": {"armed": True}},
    )

    asyncio.run(coordinator.async_set_active_control(True))

    assert coordinator.refresh_requested == 0
    assert coordinator.store.production_saves == []


def test_combined_active_control_reports_blocking_or_current_plan_reason() -> None:
    blocking = _active_control_not_ready_reason(
        {
            "production": {"dry_run_ready_cycles": 3, "dry_run_evidence_complete": True},
            "checks": [{"blocking": True, "ok": False, "message": "A mapped entity is unavailable."}],
        }
    )
    fallback = _active_control_not_ready_reason(
        {
            "production": {"dry_run_ready_cycles": 3, "dry_run_evidence_complete": True},
            "checks": [],
            "current_plan": {},
        }
    )

    assert blocking == "A mapped entity is unavailable."
    assert fallback == "a safety check failed"


def test_production_pause_persists_through_store_contract() -> None:
    coordinator = _coordinator_for_runtime_services()
    coordinator.store = FakeStore()

    asyncio.run(coordinator.async_arm_production_control("ack"))
    asyncio.run(coordinator.async_pause_control(10, "pause", "invalid"))
    asyncio.run(coordinator._async_record_dry_run_comparison(_plan("plan-1")))

    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.store.data["control_pause"]["assets"] == ["all"]
    assert coordinator.store.data["dry_run_comparisons"][0]["plan_id"] == "plan-1"


def test_production_evidence_and_dry_run_comparison_are_recorded() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    action = PlanAction(
        action_id="ev",
        plan_id="plan-1",
        execute_not_before=now,
        execute_not_after=now + timedelta(minutes=5),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    coordinator = _coordinator_for_runtime_services(
        store_data={"execution_audit": [{"result": "applied", "action_id": "previous"}]}
    )
    dry_run = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.DRY_RUN,
        summary="test",
        confidence=1.0,
        estimated_daily_cost=1.23,
        actions=[action],
        preview=[],
    )
    unsafe = _plan("unsafe")
    unsafe.health = InputHealth.UNSAFE

    coordinator._export_reconcile_pending = True
    asyncio.run(coordinator._async_update_production_evidence(dry_run, []))
    coordinator._export_reconcile_pending = False
    asyncio.run(coordinator._async_update_production_evidence(dry_run, []))
    asyncio.run(coordinator._async_record_dry_run_comparison(dry_run))
    asyncio.run(coordinator._async_update_production_evidence(unsafe, []))

    assert coordinator.store.data["production"]["dry_run_ready_cycles"] == 1
    assert coordinator.store.data["production"]["last_blocking_reason"] == "input_health_unsafe"
    comparison = coordinator.store.dry_run_comparisons[0]
    assert comparison["planned_action_count"] == 1
    assert comparison["next_action"]["action_id"] == "ev"
    assert comparison["recent_outcome_count"] == 1


def test_asset_safe_degraded_plan_records_production_evidence() -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={
            CONF_EV_CHARGER: "switch.ev",
            CONF_EV_SOC: "sensor.ev_soc",
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
            CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.ev_target",
        },
        options={CONF_EV_CONTROL_ENABLED: True},
        hass=FakeHass(
            {
                "switch.ev": "off",
                "sensor.ev_soc": "60",
                "binary_sensor.ev_charging": "off",
                "sensor.ev_target": "80",
            }
        ),
    )
    plan = _plan("degraded-review")
    plan.mode = PlannerMode.DRY_RUN
    plan.health = InputHealth.DEGRADED
    plan.confidence = 0.65
    plan.confidence_breakdown = {
        "tariff": 0.65,
        "solar": 0.65,
        "load": 0.65,
        "climate": 0.4,
        "ev": 0.65,
        "enphase": 0.4,
    }

    asyncio.run(coordinator._async_update_production_evidence(plan, []))

    production = coordinator.store.data["production"]
    assert production["dry_run_ready_cycles"] == 1
    assert production["dry_run_evidence_fingerprint"] == production_evidence_fingerprint(
        coordinator.entry_data,
        coordinator.options,
    )


def test_production_evidence_resets_when_control_contract_changes() -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={"ev_charger_entity": "button.ev_start"},
        options={"ev_control_enabled": True},
    )
    dry_run = _plan("dry-run")
    dry_run.mode = PlannerMode.DRY_RUN

    asyncio.run(coordinator._async_update_production_evidence(dry_run, []))
    asyncio.run(coordinator._async_update_production_evidence(dry_run, []))
    first_fingerprint = coordinator.store.data["production"]["dry_run_evidence_fingerprint"]
    coordinator.entry.data["enphase_profile_entity"] = "select.enphase"
    coordinator.entry.options["enphase_control_enabled"] = True
    asyncio.run(coordinator._async_update_production_evidence(dry_run, []))

    assert coordinator.store.data["production"]["dry_run_ready_cycles"] == 1
    assert coordinator.store.data["production"]["dry_run_evidence_fingerprint"] != first_fingerprint


def test_changed_production_contract_disarms_and_preserves_startup_recovery() -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_HOUSEHOLD_LOAD: "sensor.house_b"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
        },
        store_data={
            "production": {
                "armed": True,
                "dry_run_ready_cycles": 3,
                "dry_run_evidence_fingerprint": production_evidence_fingerprint(
                    {CONF_HOUSEHOLD_LOAD: "sensor.house_a"},
                    {},
                ),
            }
        },
    )

    changed = asyncio.run(coordinator.async_reconcile_production_evidence_contract())

    assert changed is True
    assert coordinator.executor.restored == ["production_evidence_contract_changed"]
    assert coordinator.store.data["production"]["armed"] is False
    assert coordinator.store.data["production"]["disarmed_reason"] == "production_evidence_contract_changed"
    recovery = coordinator.store.data["production"]["startup_auto_recovery"]
    assert recovery["status"] == "waiting_for_safe"
    assert recovery["successful_runs"] == 0
    assert recovery["last_reason"] == "production_evidence_contract_changed"
    assert coordinator._startup_auto_recovery_authorized is True

    # A restart between disarming and post-startup validation must retain the
    # handoff and reset the consecutive-validation counter.
    coordinator._startup_auto_recovery_authorized = False
    assert asyncio.run(coordinator.async_reconcile_production_evidence_contract()) is True
    recovery = coordinator.store.data["production"]["startup_auto_recovery"]
    assert recovery["status"] == "waiting_for_home_assistant"
    assert recovery["successful_runs"] == 0
    assert recovery["last_reason"] == "startup_safe_recovery_pending"
    assert coordinator._startup_auto_recovery_authorized is True


def test_changed_production_contract_in_review_disarms_without_auto_recovery() -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_HOUSEHOLD_LOAD: "sensor.house_b"},
        store_data={
            "production": {
                "armed": True,
                "dry_run_ready_cycles": 3,
                "dry_run_evidence_fingerprint": production_evidence_fingerprint(
                    {CONF_HOUSEHOLD_LOAD: "sensor.house_a"},
                    {},
                ),
            }
        },
    )

    assert asyncio.run(coordinator.async_reconcile_production_evidence_contract()) is True

    production = coordinator.store.data["production"]
    assert production["armed"] is False
    assert production["disarmed_reason"] == "production_evidence_contract_changed"
    assert "startup_auto_recovery" not in production
    assert getattr(coordinator, "_startup_auto_recovery_authorized", False) is False
    assert coordinator.executor.restored == ["production_evidence_contract_changed"]


def test_previously_active_startup_preserves_arming_and_intent() -> None:
    entry_data = {CONF_EV_CHARGER: "switch.ev"}
    options = {
        CONF_PLANNER_ENABLED: True,
        CONF_DRY_RUN: False,
        CONF_EV_CONTROL_ENABLED: True,
    }
    coordinator = _coordinator_for_runtime_services(
        entry_data=entry_data,
        options=options,
        store_data={
            "production": {
                "armed": True,
                "dry_run_ready_cycles": 3,
                "dry_run_evidence_fingerprint": production_evidence_fingerprint(
                    entry_data,
                    options,
                ),
                "startup_auto_recovery": {
                    "status": "grace",
                    "successful_runs": 0,
                    "deadline": "2026-08-15T01:00:00+00:00",
                },
            },
            "ownership": {"ev_smart_charging_state": {"state": "on"}},
            "ev_grid_reservation": {"active": True, "load_kw": 7.2},
        },
    )
    coordinator._startup_auto_recovery_authorized = False
    coordinator.store.data["production"]["dry_run_evidence_fingerprint"] = production_evidence_fingerprint(
        coordinator.entry_data,
        coordinator.options,
    )

    assert asyncio.run(coordinator.async_reconcile_production_evidence_contract()) is True

    production = coordinator.store.data["production"]
    assert coordinator.automatic_control_requested is True
    assert coordinator.active_control is True
    assert production["armed"] is True
    assert production["startup_auto_recovery"]["status"] == "waiting_for_home_assistant"
    assert production["startup_auto_recovery"]["required_runs"] == 1
    assert "deadline" not in production["startup_auto_recovery"]
    assert coordinator.executor.notification_grace_until == datetime.max.replace(tzinfo=UTC)
    assert coordinator.executor.restored == []
    assert coordinator.store.data["ownership"]["ev_smart_charging_state"]["state"] == "on"
    assert coordinator.store.data["ev_grid_reservation"]["active"] is True


def test_paused_startup_disarms_and_preserves_auto_recovery() -> None:
    coordinator = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False, CONF_EV_CONTROL_ENABLED: True},
        store_data={
            "production": {"armed": True},
            "control_pause": {
                "active": True,
                "until": datetime.now(UTC) + timedelta(hours=1),
                "reason": "operator_pause",
            },
        },
    )
    coordinator._startup_auto_recovery_authorized = False

    assert asyncio.run(coordinator.async_reconcile_production_evidence_contract()) is True

    assert coordinator.store.data["production"]["armed"] is False
    assert coordinator.store.data["production"]["disarmed_reason"] == "startup_control_paused"
    recovery = coordinator.store.data["production"]["startup_auto_recovery"]
    assert recovery["status"] == "waiting_for_safe"
    assert recovery["successful_runs"] == 0
    assert recovery["last_reason"] == "startup_control_paused"
    assert coordinator.executor.restored == ["startup_control_paused"]
    assert coordinator._startup_auto_recovery_authorized is True

    # If Home Assistant stops before the pause clears, the persisted handoff
    # must authorize a fresh recovery task on the next setup.
    coordinator.store.data["control_pause"]["until"] = datetime.now(UTC) - timedelta(seconds=1)
    restarted = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False, CONF_EV_CONTROL_ENABLED: True},
        store_data=coordinator.store.data,
    )
    restarted._startup_auto_recovery_authorized = False

    assert asyncio.run(restarted.async_reconcile_production_evidence_contract()) is True

    restarted_recovery = restarted.store.data["production"]["startup_auto_recovery"]
    assert restarted_recovery["status"] == "waiting_for_home_assistant"
    assert restarted_recovery["successful_runs"] == 0
    assert restarted_recovery["last_reason"] == "startup_safe_recovery_pending"
    assert restarted._startup_auto_recovery_authorized is True
    assert restarted.store.data["production"]["armed"] is False


@pytest.mark.parametrize("during", ["flush", "restore"])
def test_operator_disarm_supersedes_resumed_startup_restoration(monkeypatch, during):
    coordinator = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False},
        store_data={
            "production": {
                "armed": False,
                "startup_auto_recovery": {
                    "status": "waiting_for_safe",
                    "last_reason": "startup_control_paused",
                },
            },
            "ownership": {"ev_smart_charging_state": {"state": "on"}},
        },
    )

    async def supersede(*_args, **_kwargs):
        coordinator._operator_disarm_request = object()
        coordinator._startup_auto_recovery_authorized = False

    flush = AsyncMock(side_effect=supersede if during == "flush" else None)
    restore = AsyncMock(side_effect=supersede if during == "restore" else None)
    monkeypatch.setattr(coordinator.store, "async_flush", flush)
    monkeypatch.setattr(coordinator, "async_restore_safe_state", restore)
    monkeypatch.setattr(coordinator, "_async_update_startup_auto_recovery", AsyncMock())

    assert asyncio.run(coordinator.async_reconcile_production_evidence_contract()) is True
    flush.assert_awaited_once()
    assert restore.await_count == int(during == "restore")
    coordinator._async_update_startup_auto_recovery.assert_not_awaited()


def test_scoped_pause_preserves_unaffected_control_area_at_startup() -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={
            CONF_EV_CHARGER: "switch.ev",
            CONF_DAIKIN_CLIMATE: "climate.daikin",
        },
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
            CONF_CLIMATE_CONTROL_ENABLED: True,
        },
        store_data={
            "production": {"armed": True},
            "control_pause": {
                "active": True,
                "until": datetime.now(UTC) + timedelta(hours=1),
                "assets": ["ev"],
                "reason": "ev_backoff",
            },
        },
    )
    coordinator._startup_auto_recovery_authorized = False
    coordinator.store.data["production"].update(
        {
            "dry_run_ready_cycles": 3,
            "dry_run_evidence_fingerprint": production_evidence_fingerprint(
                coordinator.entry_data,
                coordinator.options,
            ),
        }
    )

    assert asyncio.run(coordinator.async_reconcile_production_evidence_contract()) is True

    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.executor.restored == []
    assert coordinator._startup_auto_recovery_authorized is True


def test_scoped_pause_does_not_approve_a_changed_production_contract() -> None:
    entry_data = {
        CONF_EV_CHARGER: "switch.ev_new",
        CONF_DAIKIN_CLIMATE: "climate.daikin",
    }
    options = {
        CONF_PLANNER_ENABLED: True,
        CONF_DRY_RUN: False,
        CONF_EV_CONTROL_ENABLED: True,
        CONF_CLIMATE_CONTROL_ENABLED: True,
    }
    coordinator = _coordinator_for_runtime_services(
        entry_data=entry_data,
        options=options,
        store_data={
            "production": {
                "armed": True,
                "dry_run_ready_cycles": 3,
                "dry_run_evidence_fingerprint": production_evidence_fingerprint(
                    {
                        CONF_EV_CHARGER: "switch.ev_old",
                        CONF_DAIKIN_CLIMATE: "climate.daikin",
                    },
                    options,
                ),
            },
            "control_pause": {
                "active": True,
                "until": datetime.now(UTC) + timedelta(hours=1),
                "assets": ["ev"],
                "reason": "ev_backoff",
            },
        },
    )

    assert asyncio.run(coordinator.async_reconcile_production_evidence_contract()) is True

    production = coordinator.store.data["production"]
    assert production["armed"] is False
    assert production["disarmed_reason"] == "production_evidence_contract_changed"
    assert production["startup_auto_recovery"]["status"] == "waiting_for_safe"
    assert coordinator._startup_auto_recovery_authorized is True
    assert coordinator.executor.restored == ["production_evidence_contract_changed"]


@pytest.mark.parametrize(
    "options",
    [
        {CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: True, CONF_EV_CONTROL_ENABLED: True},
        {CONF_PLANNER_ENABLED: False, CONF_DRY_RUN: False, CONF_EV_CONTROL_ENABLED: True},
    ],
)
def test_previously_non_active_startup_never_auto_arms(options: dict[str, object]) -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGER: "switch.ev"},
        options=options,
        store_data={
            "production": {
                "armed": False,
                "startup_auto_recovery": {"status": "grace", "successful_runs": 2},
            }
        },
    )
    coordinator._startup_auto_recovery_authorized = False

    assert asyncio.run(coordinator.async_reconcile_production_evidence_contract()) is True

    production = coordinator.store.data["production"]
    assert production["armed"] is False
    assert production["startup_auto_recovery"]["status"] == "interrupted"
    assert coordinator._startup_auto_recovery_authorized is False


def test_disarmed_safe_recovery_resumes_after_restart_with_counter_reset() -> None:
    coordinator = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False, CONF_EV_CONTROL_ENABLED: True},
        store_data={
            "production": {
                "armed": False,
                "startup_auto_recovery": {
                    "status": "waiting_for_safe",
                    "successful_runs": 2,
                },
            }
        },
    )
    coordinator._startup_auto_recovery_authorized = False

    assert asyncio.run(coordinator.async_reconcile_production_evidence_contract()) is True

    recovery = coordinator.store.data["production"]["startup_auto_recovery"]
    assert recovery["status"] == "waiting_for_home_assistant"
    assert recovery["successful_runs"] == 0
    assert coordinator._startup_auto_recovery_authorized is True
    assert coordinator.store.data["production"]["armed"] is False


def test_safe_startup_keeps_control_armed_and_silent() -> None:
    coordinator = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False, CONF_EV_CONTROL_ENABLED: True},
        store_data={"production": {"armed": True}},
    )
    coordinator._startup_auto_recovery_authorized = True
    coordinator._async_run_startup_auto_recovery_validation = AsyncMock(return_value=(True, "validation_succeeded"))

    assert asyncio.run(coordinator._async_validate_armed_startup()) == (
        True,
        "startup_grace_completed_healthy",
    )

    production = coordinator.store.data["production"]
    assert production["armed"] is True
    assert production["startup_auto_recovery"]["status"] == "recovered"
    assert production["startup_auto_recovery"]["required_runs"] == 1
    assert coordinator.executor.restored == []
    assert coordinator.executor.startup_recovery_notifications == []
    assert coordinator.executor.startup_recovery_dismissals == 1
    assert coordinator.executor.notification_grace_until is None


def test_degraded_ready_area_passes_armed_startup_validation(monkeypatch: object) -> None:
    coordinator = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False, CONF_EV_CONTROL_ENABLED: True},
        store_data={"production": {"armed": True}},
    )
    coordinator._startup_auto_recovery_authorized = True
    plan = _plan("degraded-startup")
    plan.health = InputHealth.DEGRADED

    async def commit_degraded_refresh() -> None:
        coordinator._record_startup_auto_recovery_validation_candidate(plan, [])
        coordinator._last_startup_auto_recovery_validation["committed"] = True

    coordinator.async_refresh = commit_degraded_refresh
    report = {
        "control_areas": {
            "required": ["ev", "hvac"],
            "ready": ["hvac"],
            "available": ["hvac"],
            "confidence_eligible": ["hvac"],
        },
        "recorder": {"available": True},
        "current_plan": {"safe": True},
    }
    monkeypatch.setattr(coordinator_module, "build_preflight_report", lambda hass, item: report)
    monkeypatch.setattr(startup_recovery_module, "build_preflight_report", lambda hass, item: report)

    assert asyncio.run(coordinator._async_validate_armed_startup()) == (
        True,
        "startup_grace_completed_healthy",
    )
    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.executor.restored == []


def test_unsafe_startup_disarms_restores_notifies_and_retains_intent() -> None:
    coordinator = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False, CONF_EV_CONTROL_ENABLED: True},
        store_data={"production": {"armed": True}},
    )
    coordinator._startup_auto_recovery_authorized = True
    coordinator._async_run_startup_auto_recovery_validation = AsyncMock(
        return_value=(False, "configured_entities_unavailable")
    )

    safe, reason = asyncio.run(coordinator._async_validate_armed_startup())
    assert safe is False
    asyncio.run(coordinator._async_enter_startup_safe_recovery(reason))

    production = coordinator.store.data["production"]
    assert coordinator.automatic_control_requested is True
    assert coordinator.active_control is False
    assert production["armed"] is False
    assert production["startup_auto_recovery"]["status"] == "waiting_for_safe"
    assert coordinator.executor.restored == ["startup_grace_unsafe"]
    assert coordinator.executor.startup_recovery_notifications == ["configured_entities_unavailable"]
    assert coordinator.executor.notification_grace_until is None


def test_interrupted_unsafe_transition_resumes_disarmed_recovery_after_restart() -> None:
    coordinator = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False, CONF_EV_CONTROL_ENABLED: True},
        store_data={
            "production": {
                "armed": True,
                "startup_auto_recovery": {"status": "grace", "successful_runs": 0},
            }
        },
    )
    coordinator._startup_auto_recovery_authorized = True
    coordinator.async_restore_safe_state = AsyncMock(side_effect=asyncio.CancelledError)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(coordinator._async_enter_startup_safe_recovery("current_plan_unsafe"))

    production = coordinator.store.data["production"]
    assert production["armed"] is False
    assert production["startup_auto_recovery"]["status"] == "restoring"

    coordinator._startup_auto_recovery_authorized = False
    assert asyncio.run(coordinator.async_reconcile_production_evidence_contract()) is True
    recovery = coordinator.store.data["production"]["startup_auto_recovery"]
    assert recovery["status"] == "waiting_for_home_assistant"
    assert coordinator._startup_auto_recovery_authorized is True


def test_startup_safe_recovery_rearms_after_one_awaited_safe_check(
    monkeypatch: object,
) -> None:
    coordinator = _startup_recovery_test_coordinator()
    validations = AsyncMock(return_value=(True, "validation_succeeded"))
    coordinator._async_run_startup_auto_recovery_validation = validations
    coordinator.async_refresh = AsyncMock()
    coordinator.async_restore_safe_state = AsyncMock(return_value=SimpleNamespace(result=OutcomeResult.RESTORED))
    monkeypatch.setattr(
        coordinator_module,
        "build_preflight_report",
        lambda hass, item: _startup_recovery_report(item),
    )
    monkeypatch.setattr(
        startup_recovery_module,
        "build_preflight_report",
        lambda hass, item: _startup_recovery_report(item),
    )
    monkeypatch.setattr(startup_recovery_module, "STARTUP_AUTO_RECOVERY_VALIDATION_INTERVAL_SECONDS", 0)

    asyncio.run(coordinator._async_retry_startup_safe_recovery())

    production = coordinator.store.data["production"]
    assert validations.await_count == 1
    coordinator.async_refresh.assert_awaited_once_with()
    assert production["armed"] is True
    assert production["armed_reason"] == "startup_auto_recovered"
    assert production["startup_auto_recovery"]["status"] == "recovered"
    assert production["startup_auto_recovery"]["successful_runs"] == 1
    assert coordinator.executor.startup_recovery_dismissals == 1


def test_startup_recovery_rearms_with_disabled_unowned_profile(monkeypatch: object) -> None:
    from test_executor import FakeHass as ExecutorHass
    from test_executor import FakeStore as ExecutorStore

    from custom_components.ha_energy_planner.const import CONF_ENPHASE_AI_PROFILE
    from custom_components.ha_energy_planner.executor import Executor

    coordinator = _startup_recovery_test_coordinator()
    coordinator.options[CONF_ENPHASE_CONTROL_ENABLED] = False
    coordinator.entry_data.update(
        {
            CONF_ENPHASE_PROFILE: "select.enphase",
            CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
        }
    )
    # Exercise the real restoration boundary: an unavailable mapped profile
    # must not prevent an otherwise qualified recovery from re-arming.
    hass = ExecutorHass()
    executor = Executor(
        ExecutorStore(),
        hass=hass,
        entry_data=coordinator.entry_data,
        options=coordinator.options,
    )

    async def restore(reason: str, **kwargs: object) -> object:
        return await executor.async_restore_safe_state(reason)

    coordinator.async_restore_safe_state = AsyncMock(side_effect=restore)
    coordinator._async_run_startup_auto_recovery_validation = AsyncMock(return_value=(True, "validation_succeeded"))
    coordinator.async_refresh = AsyncMock()
    for module in (coordinator_module, startup_recovery_module):
        monkeypatch.setattr(module, "build_preflight_report", lambda hass, item: _startup_recovery_report(item))
    monkeypatch.setattr(startup_recovery_module, "STARTUP_AUTO_RECOVERY_VALIDATION_INTERVAL_SECONDS", 0)

    asyncio.run(coordinator._async_retry_startup_safe_recovery())

    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.store.data["production"]["startup_auto_recovery"]["status"] == "recovered"
    coordinator.async_restore_safe_state.assert_awaited_once_with("startup_auto_recovery", refresh=False)
    assert all(
        domain == "persistent_notification" and service == "dismiss" for domain, service, _ in hass.services.calls
    )


def test_startup_safe_recovery_retries_unsafe_before_rearming(
    monkeypatch: object,
) -> None:
    coordinator = _startup_recovery_test_coordinator()
    results = iter(
        (
            (False, "validation_plan_unsafe"),
            (True, "validation_succeeded"),
        )
    )
    validations = AsyncMock(side_effect=lambda: next(results))
    coordinator._async_run_startup_auto_recovery_validation = validations
    coordinator.async_refresh = AsyncMock()
    coordinator.async_restore_safe_state = AsyncMock(return_value=SimpleNamespace(result=OutcomeResult.RESTORED))
    monkeypatch.setattr(
        coordinator_module,
        "build_preflight_report",
        lambda hass, item: _startup_recovery_report(item),
    )
    monkeypatch.setattr(
        startup_recovery_module,
        "build_preflight_report",
        lambda hass, item: _startup_recovery_report(item),
    )
    monkeypatch.setattr(startup_recovery_module, "STARTUP_AUTO_RECOVERY_VALIDATION_INTERVAL_SECONDS", 0)

    asyncio.run(coordinator._async_retry_startup_safe_recovery())

    assert validations.await_count == 2
    assert coordinator.executor.startup_recovery_notifications == ["validation_plan_unsafe"]
    assert coordinator.store.data["production"]["startup_auto_recovery"]["successful_runs"] == 1
    assert coordinator.store.data["production"]["armed"] is True


def test_reactivation_failure_stays_disarmed_then_retries_automatically(
    monkeypatch: object,
) -> None:
    coordinator = _startup_recovery_test_coordinator()
    coordinator._async_run_startup_auto_recovery_validation = AsyncMock(return_value=(True, "validation_succeeded"))
    coordinator.async_refresh = AsyncMock()
    restore_results = iter(
        (
            SimpleNamespace(result=OutcomeResult.FAILED, reason="restore_failed"),
            SimpleNamespace(result=OutcomeResult.RESTORED),
        )
    )
    coordinator.async_restore_safe_state = AsyncMock(side_effect=lambda *args, **kwargs: next(restore_results))
    monkeypatch.setattr(
        coordinator_module,
        "build_preflight_report",
        lambda hass, item: _startup_recovery_report(item),
    )
    monkeypatch.setattr(
        startup_recovery_module,
        "build_preflight_report",
        lambda hass, item: _startup_recovery_report(item),
    )
    monkeypatch.setattr(startup_recovery_module, "STARTUP_AUTO_RECOVERY_VALIDATION_INTERVAL_SECONDS", 0)

    asyncio.run(coordinator._async_retry_startup_safe_recovery())

    assert coordinator._async_run_startup_auto_recovery_validation.await_count == 2
    assert coordinator.executor.startup_recovery_notifications == ["restore_failed"]
    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.store.data["production"]["startup_auto_recovery"]["status"] == "recovered"


def test_startup_recovery_cancellation_is_immediately_authoritative() -> None:
    coordinator = _startup_recovery_test_coordinator()
    coordinator.store.data["production"].update(
        {
            "armed": True,
            "startup_auto_recovery": {"status": "grace", "successful_runs": 0},
        }
    )
    coordinator._startup_auto_recovery_start_unsub = None
    coordinator._startup_auto_recovery_task = None

    asyncio.run(coordinator.async_cancel_startup_auto_recovery("options_changed"))

    production = coordinator.store.data["production"]
    assert production["armed"] is False
    assert production["startup_auto_recovery"]["status"] == "cancelled"
    assert coordinator.executor.restored == ["startup_auto_recovery_cancelled:options_changed"]


def test_operator_disarm_cancels_recovery_without_rearming_or_restoring() -> None:
    coordinator = _startup_recovery_test_coordinator()
    coordinator.store.data["production"].update(
        {
            "armed": True,
            "startup_auto_recovery": {"status": "grace", "successful_runs": 0},
        }
    )
    coordinator._startup_auto_recovery_task = None

    asyncio.run(coordinator.async_operator_disarm_production_control("button_pressed"))

    production = coordinator.store.data["production"]
    assert production["armed"] is False
    assert production["disarmed_reason"] == "button_pressed"
    assert production["startup_auto_recovery"]["status"] == "cancelled"
    assert coordinator._startup_auto_recovery_authorized is False
    assert coordinator.executor.restored == []
    assert coordinator.executor.startup_recovery_dismissals == 1


def test_operator_arm_cancels_disarmed_recovery_before_granting_authority(
    monkeypatch: object,
) -> None:
    coordinator = _startup_recovery_test_coordinator()
    coordinator.store.data["production"]["startup_auto_recovery"] = {
        "status": "waiting_for_safe",
        "successful_runs": 1,
    }
    coordinator._startup_auto_recovery_task = None
    monkeypatch.setattr(
        coordinator_module,
        "build_preflight_report",
        lambda hass, coordinator_arg: {"safe_to_activate_now": True},
    )
    monkeypatch.setattr(
        startup_recovery_module,
        "build_preflight_report",
        lambda hass, coordinator_arg: {"safe_to_activate_now": True},
    )
    compensate = AsyncMock(return_value=None)
    coordinator._async_compensate_ev_auto_start = compensate

    asyncio.run(coordinator.async_operator_arm_production_control("button_pressed"))

    production = coordinator.store.data["production"]
    assert production["armed"] is True
    assert production["armed_reason"] == "button_pressed"
    assert production["startup_auto_recovery"]["status"] == "cancelled"
    assert coordinator._startup_auto_recovery_authorized is False
    assert coordinator.executor.restored == []
    assert coordinator.executor.startup_recovery_dismissals == 1
    compensate.assert_awaited_once_with(require_unowned=False)


def test_operator_arm_rejects_stale_evidence_without_cancelling_recovery(
    monkeypatch: object,
) -> None:
    coordinator = _startup_recovery_test_coordinator()
    coordinator.store.data["production"].update(
        {
            "armed": False,
            "dry_run_ready_cycles": 3,
            "dry_run_evidence_fingerprint": "stale-contract",
            "startup_auto_recovery": {
                "status": "waiting_for_safe",
                "successful_runs": 1,
            },
        }
    )
    coordinator._startup_auto_recovery_task = None
    monkeypatch.setattr(
        coordinator_module,
        "build_preflight_report",
        lambda hass, coordinator_arg: {
            "safe_to_activate_now": False,
            "production": {
                "dry_run_ready_cycles": 3,
                "dry_run_evidence_complete": False,
            },
            "checks": [],
        },
    )
    monkeypatch.setattr(
        startup_recovery_module,
        "build_preflight_report",
        lambda hass, coordinator_arg: {
            "safe_to_activate_now": False,
            "production": {
                "dry_run_ready_cycles": 3,
                "dry_run_evidence_complete": False,
            },
            "checks": [],
        },
    )

    with pytest.raises(HomeAssistantError) as error:
        asyncio.run(coordinator.async_operator_arm_production_control("button_pressed"))

    production = coordinator.store.data["production"]
    assert error.value.translation_key == "active_control_not_ready"
    assert production["armed"] is False
    assert production["startup_auto_recovery"]["status"] == "waiting_for_safe"
    assert coordinator._startup_auto_recovery_authorized is True
    assert coordinator.executor.startup_recovery_dismissals == 0


@pytest.mark.parametrize("wait_at", ["startup_cancellation", "arming_save"])
def test_operator_disarm_wins_after_arming_preflight_has_passed(monkeypatch, wait_at):
    async def run():
        coordinator = _coordinator_for_runtime_services(
            options={
                CONF_PLANNER_ENABLED: True,
                CONF_DRY_RUN: True,
                CONF_EV_CONTROL_ENABLED: True,
            }
        )
        coordinator.hass.config_entries = SimpleNamespace(
            async_update_entry=lambda entry, options: setattr(entry, "options", options),
        )
        monkeypatch.setattr(coordinator_module, "build_preflight_report", lambda *args: {"safe_to_activate_now": True})
        coordinator._async_compensate_ev_auto_start = AsyncMock()
        paused, resume = asyncio.Event(), asyncio.Event()
        cancel_startup = coordinator.async_cancel_startup_auto_recovery
        save_production = coordinator._async_save_production

        async def wait_before_cancel(reason, **kwargs):
            if reason == "operator_armed":
                paused.set()
                await resume.wait()
            await cancel_startup(reason, **kwargs)

        async def wait_after_save(production):
            await save_production(production)
            if production.get("armed"):
                paused.set()
                await resume.wait()

        if wait_at == "startup_cancellation":
            coordinator.async_cancel_startup_auto_recovery = wait_before_cancel
            arm = asyncio.create_task(coordinator.async_operator_arm_production_control())
        else:
            coordinator._async_save_production = wait_after_save
            arm = asyncio.create_task(coordinator.async_set_active_control(True))
        try:
            await asyncio.wait_for(paused.wait(), 1)
            await coordinator.async_operator_disarm_production_control("later_stop")
        finally:
            resume.set()
            await arm

        assert coordinator.store.data["production"]["armed"] is False
        assert coordinator.store.data["production"]["disarmed_reason"] == "later_stop"
        assert coordinator.dry_run
        coordinator._async_compensate_ev_auto_start.assert_not_awaited()

    asyncio.run(run())


def test_home_assistant_shutdown_preserves_persisted_recovery_state() -> None:
    coordinator = _startup_recovery_test_coordinator()
    coordinator.store.data["production"]["startup_auto_recovery"] = {
        "status": "waiting_for_safe",
        "successful_runs": 2,
        "required_runs": 3,
    }
    coordinator._startup_auto_recovery_start_unsub = None
    coordinator._startup_auto_recovery_task = None

    asyncio.run(
        coordinator.async_cancel_startup_auto_recovery(
            "home_assistant_shutdown",
            preserve_control=True,
        )
    )

    assert coordinator.store.data["production"]["startup_auto_recovery"] == {
        "status": "waiting_for_safe",
        "successful_runs": 2,
        "required_runs": 3,
    }
    assert coordinator.executor.restored == []


def test_pause_preserves_disarmed_startup_recovery_until_resume() -> None:
    coordinator = _startup_recovery_test_coordinator()
    coordinator.store.data["production"]["startup_auto_recovery"] = {
        "status": "waiting_for_safe",
        "successful_runs": 0,
        "required_runs": 3,
    }

    class RunningTask:
        cancelled = False

        def done(self) -> bool:
            return False

        def cancel(self) -> None:
            self.cancelled = True

    task = RunningTask()
    coordinator._startup_auto_recovery_task = task

    asyncio.run(coordinator.async_pause_control(30, "maintenance"))
    asyncio.run(coordinator.async_resume_control("maintenance_complete"))

    recovery = coordinator.store.data["production"]["startup_auto_recovery"]
    assert coordinator._startup_auto_recovery_authorized is True
    assert coordinator._startup_auto_recovery_task is task
    assert task.cancelled is False
    assert recovery["status"] == "waiting_for_safe"
    assert coordinator.store.data["control_pause"]["active"] is False


def test_configuration_reload_persists_disarmed_recovery_handoff() -> None:
    coordinator = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False, CONF_EV_CONTROL_ENABLED: True},
        store_data={"production": {"armed": True}},
    )
    coordinator._startup_auto_recovery_authorized = False
    coordinator._startup_auto_recovery_task = None
    coordinator._startup_auto_recovery_start_unsub = None

    asyncio.run(coordinator.async_prepare_configuration_reload())

    production = coordinator.store.data["production"]
    assert production["armed"] is False
    assert production["startup_auto_recovery"]["status"] == "waiting_for_safe"
    assert production["startup_auto_recovery"]["successful_runs"] == 0
    assert coordinator.executor.restored == ["configuration_changed"]
    assert coordinator._configuration_reload_handoff is True


def test_configuration_reload_restarts_an_existing_disarmed_recovery() -> None:
    coordinator = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False, CONF_EV_CONTROL_ENABLED: True},
        store_data={
            "production": {
                "armed": False,
                "startup_auto_recovery": {
                    "status": "waiting_for_safe",
                    "successful_runs": 1,
                },
            }
        },
    )
    coordinator._startup_auto_recovery_authorized = True
    coordinator._startup_auto_recovery_task = None
    coordinator._startup_auto_recovery_start_unsub = None

    asyncio.run(coordinator.async_prepare_configuration_reload())

    recovery = coordinator.store.data["production"]["startup_auto_recovery"]
    assert recovery["status"] == "waiting_for_safe"
    assert recovery["successful_runs"] == 0
    assert coordinator.executor.restored == ["configuration_changed"]
    assert coordinator._configuration_reload_handoff is True


def test_configuration_reload_blocks_failed_restore_with_remaining_ownership() -> None:
    coordinator = _coordinator_for_runtime_services(
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
        },
        store_data={
            "production": {"armed": True},
            "ownership": {"ev_smart_charging_state": {"state": "on"}},
            "ev_grid_reservation": {"active": True, "load_kw": 7.2},
        },
    )
    coordinator._startup_auto_recovery_authorized = False
    coordinator._startup_auto_recovery_task = None
    coordinator._startup_auto_recovery_start_unsub = None
    coordinator.async_restore_safe_state = AsyncMock(
        return_value=SimpleNamespace(
            result=OutcomeResult.FAILED,
            reason="ev_restore_failed",
        )
    )

    with pytest.raises(HomeAssistantError, match="ev_restore_failed"):
        asyncio.run(coordinator.async_prepare_configuration_reload())

    production = coordinator.store.data["production"]
    assert production["armed"] is False
    assert production["startup_auto_recovery"]["status"] == "failed"
    assert coordinator._configuration_reload_handoff is False


def test_startup_recovery_start_callback_and_shutdown_edge_paths(monkeypatch: object) -> None:
    callbacks: list[object] = []
    unsubscribed: list[bool] = []

    def at_started(hass: object, action: object) -> object:
        callbacks.append(action)
        return lambda: unsubscribed.append(True)

    monkeypatch.setattr(startup_recovery_module, "async_at_started", at_started)
    coordinator = _startup_recovery_test_coordinator()
    coordinator._startup_auto_recovery_start_unsub = None
    coordinator.executor.notification_grace_until = None

    class RunningTask:
        def done(self) -> bool:
            return False

    coordinator._startup_auto_recovery_task = RunningTask()
    coordinator.async_start_startup_auto_recovery()
    assert callbacks == []

    coordinator._startup_auto_recovery_task = None
    coordinator.async_start_startup_auto_recovery()
    coordinator._startup_auto_recovery_authorized = False
    asyncio.run(callbacks[-1](coordinator.hass))

    coordinator._startup_auto_recovery_authorized = True
    coordinator.async_start_startup_auto_recovery()
    asyncio.run(callbacks[-1](coordinator.hass))
    assert coordinator.store.data["production"]["startup_auto_recovery"]["status"] == "waiting_for_safe"

    coordinator._tearing_down = False
    coordinator._debounce_cancel = None
    coordinator._boundary_cancel = None
    coordinator._ai_advice_task = None
    coordinator._startup_auto_recovery_task = None
    coordinator._startup_auto_recovery_start_unsub = lambda: unsubscribed.append(True)
    coordinator._unsub_listeners = []
    coordinator._begin_shutdown()
    assert unsubscribed


def test_startup_recovery_ignores_queued_callback_from_retired_subscription(monkeypatch):
    callbacks = []

    def at_started(_hass, action):
        callbacks.append(action)
        return lambda: None

    monkeypatch.setattr(startup_recovery_module, "async_at_started", at_started)
    coordinator = _startup_recovery_test_coordinator()
    coordinator._async_update_startup_auto_recovery = AsyncMock()

    async def run():
        coordinator.async_start_startup_auto_recovery()
        await coordinator.async_cancel_startup_auto_recovery("entry_unload", preserve_control=True)
        coordinator._startup_auto_recovery_authorized = True
        coordinator.async_start_startup_auto_recovery()
        await callbacks[0](coordinator.hass)
        coordinator._async_update_startup_auto_recovery.assert_not_awaited()
        await callbacks[1](coordinator.hass)
        coordinator._async_update_startup_auto_recovery.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("armed", "failed_writes", "disarm_fails"),
    [
        (False, 1, False),
        (False, 2, False),
        (True, 1, False),
        (True, 2, False),
        (True, 2, True),
    ],
)
def test_startup_recovery_retries_first_save_or_fails_closed(monkeypatch, armed, failed_writes, disarm_fails):
    callbacks = []

    def at_started(_hass, action):
        callbacks.append(action)
        return lambda: None

    monkeypatch.setattr(startup_recovery_module, "async_at_started", at_started)
    coordinator = _startup_recovery_test_coordinator()
    coordinator.store.data["production"]["armed"] = armed
    update_recovery = coordinator._async_update_startup_auto_recovery
    coordinator._schedule_export_retry = Mock()
    coordinator._async_run_startup_auto_recovery = AsyncMock()
    coordinator.async_disarm_production_control = AsyncMock(side_effect=OSError if disarm_fails else None)
    monkeypatch.setattr(coordinator.hass, "async_create_task", asyncio.create_task)

    async def save_progress(status, **kwargs):
        if status == "failed":
            await update_recovery(status, **kwargs)
        elif coordinator._async_update_startup_auto_recovery.await_count <= failed_writes:
            raise OSError("progress store unavailable")

    coordinator._async_update_startup_auto_recovery = AsyncMock(side_effect=save_progress)

    async def run():
        coordinator.async_start_startup_auto_recovery()
        await callbacks[0](coordinator.hass)
        if (task := coordinator._startup_auto_recovery_task) is not None:
            await task

    asyncio.run(run())
    terminal_attempts = int(failed_writes == 2) + int(disarm_fails)
    assert coordinator._async_update_startup_auto_recovery.await_count == 2 + terminal_attempts
    assert coordinator._startup_auto_recovery_authorized is (failed_writes == 1)
    assert coordinator._async_run_startup_auto_recovery.await_count == int(failed_writes == 1)
    assert coordinator.async_disarm_production_control.await_count == (terminal_attempts if armed else 0)


def test_startup_recovery_cancellation_covers_task_and_restore_failure() -> None:
    coordinator = _startup_recovery_test_coordinator()
    coordinator.store.data["production"].update(
        {"armed": True, "startup_auto_recovery": {"status": "grace", "successful_runs": "bad"}}
    )
    coordinator._startup_auto_recovery_start_unsub = lambda: None
    coordinator.async_restore_safe_state = AsyncMock(side_effect=RuntimeError("restore failed"))

    async def cancel() -> asyncio.Task[object]:
        task = asyncio.create_task(asyncio.Event().wait())
        coordinator._startup_auto_recovery_task = task
        await coordinator.async_cancel_startup_auto_recovery("options_changed")
        return task

    task = asyncio.run(cancel())

    assert task.cancelled() is True
    assert coordinator.store.data["production"]["armed"] is False
    assert coordinator.store.data["production"]["startup_auto_recovery"]["status"] == "cancelled"


def test_startup_recovery_orchestration_safe_unsafe_cancelled_and_error_paths(monkeypatch: object) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(startup_recovery_module.asyncio, "sleep", sleep)
    safe = _startup_recovery_test_coordinator()
    safe.store.data["production"]["armed"] = True
    safe._async_validate_armed_startup = AsyncMock(return_value=(True, "healthy"))
    safe._async_retry_startup_safe_recovery = AsyncMock()
    asyncio.run(safe._async_run_startup_auto_recovery())
    safe._async_retry_startup_safe_recovery.assert_not_awaited()

    unsafe = _startup_recovery_test_coordinator()
    unsafe.store.data["production"]["armed"] = True
    unsafe._async_validate_armed_startup = AsyncMock(return_value=(False, "unsafe"))
    unsafe._async_enter_startup_safe_recovery = AsyncMock()
    unsafe._async_retry_startup_safe_recovery = AsyncMock()
    asyncio.run(unsafe._async_run_startup_auto_recovery())
    unsafe._async_enter_startup_safe_recovery.assert_awaited_once_with("unsafe")
    unsafe._async_retry_startup_safe_recovery.assert_awaited_once_with()

    cancelled_after_check = _startup_recovery_test_coordinator()
    cancelled_after_check.store.data["production"]["armed"] = True
    cancelled_after_check._async_validate_armed_startup = AsyncMock(return_value=(False, "cancelled"))
    cancelled_after_check._startup_auto_recovery_authorized = False
    cancelled_after_check._async_enter_startup_safe_recovery = AsyncMock()
    asyncio.run(cancelled_after_check._async_run_startup_auto_recovery())
    cancelled_after_check._async_enter_startup_safe_recovery.assert_not_awaited()

    propagates = _startup_recovery_test_coordinator()
    propagates.store.data["production"]["armed"] = True
    propagates._async_validate_armed_startup = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(propagates._async_run_startup_auto_recovery())

    unexpected = _startup_recovery_test_coordinator()
    unexpected._async_retry_startup_safe_recovery = AsyncMock(side_effect=RuntimeError("unexpected"))
    unexpected._async_enter_startup_safe_recovery = AsyncMock()
    asyncio.run(unexpected._async_run_startup_auto_recovery())
    unexpected._async_enter_startup_safe_recovery.assert_awaited_once_with("unexpected_recovery_error")
    sleep.assert_awaited_once_with(30)
    assert unexpected.hass.created_tasks

    nested_failure = _startup_recovery_test_coordinator()
    nested_failure._async_retry_startup_safe_recovery = AsyncMock(side_effect=RuntimeError("unexpected"))
    nested_failure._async_enter_startup_safe_recovery = AsyncMock(side_effect=RuntimeError("persist failed"))
    nested_failure.async_disarm_production_control = AsyncMock(side_effect=RuntimeError("disarm failed"))
    asyncio.run(nested_failure._async_run_startup_auto_recovery())
    nested_failure.async_disarm_production_control.assert_awaited_once_with("unexpected_recovery_error")


@pytest.mark.parametrize("stop_reason", ["teardown", "disabled", "cancelled"])
def test_startup_recovery_failure_backoff_respects_stop(monkeypatch: object, stop_reason: str) -> None:
    coordinator = _startup_recovery_test_coordinator()
    coordinator._async_retry_startup_safe_recovery = AsyncMock(side_effect=RuntimeError("disk full"))
    coordinator._async_enter_startup_safe_recovery = AsyncMock()

    async def stop_during_backoff(delay: float) -> None:
        assert delay == 30
        if stop_reason == "teardown":
            coordinator._tearing_down = True
        elif stop_reason == "disabled":
            coordinator.entry.options[CONF_PLANNER_ENABLED] = False
        else:
            raise asyncio.CancelledError

    monkeypatch.setattr(startup_recovery_module.asyncio, "sleep", stop_during_backoff)
    if stop_reason == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(coordinator._async_run_startup_auto_recovery())
    else:
        asyncio.run(coordinator._async_run_startup_auto_recovery())
    assert not coordinator.hass.created_tasks


def test_armed_startup_validates_without_sleep_and_honours_cancellation(monkeypatch: object) -> None:
    coordinator = _startup_recovery_test_coordinator()
    coordinator.store.data["production"]["armed"] = True
    coordinator._async_run_startup_auto_recovery_validation = AsyncMock(return_value=(True, "validation_succeeded"))
    sleep = AsyncMock()
    monkeypatch.setattr(coordinator_module.asyncio, "sleep", sleep)
    monkeypatch.setattr(startup_recovery_module, "STARTUP_AUTO_RECOVERY_TIMEOUT_SECONDS", 1)

    assert asyncio.run(coordinator._async_validate_armed_startup())[0] is True
    sleep.assert_not_awaited()

    cancelled = _startup_recovery_test_coordinator()
    cancelled._startup_auto_recovery_authorized = False
    assert asyncio.run(cancelled._async_validate_armed_startup()) == (
        False,
        "startup_recovery_cancelled",
    )


def test_startup_restore_watch_can_retire_without_a_main_subscription() -> None:
    cancel = Mock()
    coordinator = SimpleNamespace(_failed_startup_restore_watch_cancel=cancel)

    startup_recovery_module._retire_failed_startup_restore_watch(coordinator)

    cancel.assert_called_once_with()


def test_startup_safe_recovery_restore_failure_paths() -> None:
    failed = _startup_recovery_test_coordinator()
    failed.async_restore_safe_state = AsyncMock(
        return_value=SimpleNamespace(result=OutcomeResult.FAILED, reason="restore_failed")
    )
    asyncio.run(failed._async_enter_startup_safe_recovery("unsafe"))
    assert failed.executor.startup_recovery_notifications == ["restore_failed"]

    raised = _startup_recovery_test_coordinator()
    raised.async_restore_safe_state = AsyncMock(side_effect=RuntimeError("restore raised"))
    asyncio.run(raised._async_enter_startup_safe_recovery("unsafe"))
    assert raised.executor.startup_recovery_notifications == ["safe_state_restore_failed"]


def test_startup_safe_recovery_stops_if_cancelled_during_interval(monkeypatch: object) -> None:
    coordinator = _startup_recovery_test_coordinator()

    async def cancel_on_wait() -> None:
        coordinator._startup_auto_recovery_authorized = False

    monkeypatch.setattr(coordinator._startup_recovery_wakeup, "wait", cancel_on_wait)
    coordinator._async_run_startup_auto_recovery_validation = AsyncMock()

    asyncio.run(coordinator._async_retry_startup_safe_recovery())

    coordinator._async_run_startup_auto_recovery_validation.assert_not_awaited()


def test_startup_reactivation_failure_branches(monkeypatch: object) -> None:
    restore_raises = _startup_recovery_test_coordinator()
    restore_raises.async_restore_safe_state = AsyncMock(side_effect=RuntimeError("restore raised"))
    assert asyncio.run(restore_raises._async_reactivate_after_startup_recovery(3)) == (
        False,
        "safe_state_restore_failed",
    )

    blocked = _startup_recovery_test_coordinator()
    blocked.async_restore_safe_state = AsyncMock(return_value=SimpleNamespace(result=OutcomeResult.RESTORED))
    monkeypatch.setattr(
        coordinator_module,
        "build_preflight_report",
        lambda hass, item: {
            **_startup_recovery_report(item),
            "current_plan": {"safe": False},
        },
    )
    monkeypatch.setattr(
        startup_recovery_module,
        "build_preflight_report",
        lambda hass, item: {
            **_startup_recovery_report(item),
            "current_plan": {"safe": False},
        },
    )
    assert asyncio.run(blocked._async_reactivate_after_startup_recovery(3)) == (
        False,
        "current_plan_unsafe",
    )

    preflight_blocked = _startup_recovery_test_coordinator()
    preflight_blocked.async_restore_safe_state = AsyncMock(return_value=SimpleNamespace(result=OutcomeResult.RESTORED))
    monkeypatch.setattr(
        coordinator_module,
        "build_preflight_report",
        lambda hass, item: {**_startup_recovery_report(item), "safe_to_activate_now": False},
    )
    monkeypatch.setattr(
        startup_recovery_module,
        "build_preflight_report",
        lambda hass, item: {**_startup_recovery_report(item), "safe_to_activate_now": False},
    )
    assert asyncio.run(preflight_blocked._async_reactivate_after_startup_recovery(3)) == (
        False,
        "final_preflight_failed",
    )

    refresh_failed = _startup_recovery_test_coordinator()
    refresh_failed.async_restore_safe_state = AsyncMock(
        side_effect=(SimpleNamespace(result=OutcomeResult.RESTORED), RuntimeError("second restore failed"))
    )
    refresh_failed.async_refresh = AsyncMock(side_effect=RuntimeError("refresh failed"))
    monkeypatch.setattr(
        coordinator_module,
        "build_preflight_report",
        lambda hass, item: _startup_recovery_report(item),
    )
    monkeypatch.setattr(
        startup_recovery_module,
        "build_preflight_report",
        lambda hass, item: _startup_recovery_report(item),
    )
    assert asyncio.run(refresh_failed._async_reactivate_after_startup_recovery(3)) == (
        False,
        "active_replan_failed",
    )
    assert refresh_failed.store.data["production"]["armed"] is False

    active_unsafe = _startup_recovery_test_coordinator()
    active_unsafe.async_restore_safe_state = AsyncMock(
        side_effect=(SimpleNamespace(result=OutcomeResult.RESTORED), RuntimeError("second restore failed"))
    )
    active_unsafe.async_refresh = AsyncMock()

    def active_unsafe_preflight(hass: object, item: EnergyPlannerCoordinator) -> dict[str, object]:
        report = _startup_recovery_report(item)
        if item.store.data.get("production", {}).get("armed") is True:
            report["active_control_ready"] = False
        return report

    monkeypatch.setattr(coordinator_module, "build_preflight_report", active_unsafe_preflight)
    monkeypatch.setattr(startup_recovery_module, "build_preflight_report", active_unsafe_preflight)
    assert asyncio.run(active_unsafe._async_reactivate_after_startup_recovery(3)) == (
        False,
        "active_replan_unsafe",
    )
    assert active_unsafe.store.data["production"]["armed"] is False


def test_startup_recovery_started_metadata_and_policy_change_lifecycle(monkeypatch: object) -> None:
    coordinator = _startup_recovery_test_coordinator()
    coordinator.store.data["production"]["startup_auto_recovery"] = {"completed_at": "old"}
    asyncio.run(
        coordinator._async_update_startup_auto_recovery(
            "grace",
            successful_runs=0,
            reason="started",
            started=True,
        )
    )
    recovery = coordinator.store.data["production"]["startup_auto_recovery"]
    assert recovery["started_at"]
    assert recovery["deadline"]
    assert "completed_at" not in recovery

    policy = _coordinator_for_runtime_services(
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
            CONF_PLANNING_INTERVAL_MINUTES: 15,
        },
        store_data={"production": {"armed": True}},
    )
    policy._last_handled_options = dict(policy.entry.options)
    policy.entry.options = {**policy.entry.options, CONF_PLANNING_INTERVAL_MINUTES: 20}
    policy._last_control_mode_state = (True, False)
    policy._startup_auto_recovery_authorized = False
    policy._startup_auto_recovery_task = None
    policy._startup_auto_recovery_start_unsub = None
    monkeypatch.setattr(policy, "async_start_startup_auto_recovery", lambda: None)

    asyncio.run(policy.async_handle_options_update())

    assert policy.store.data["production"]["armed"] is False
    assert policy.executor.restored == ["configuration_changed"]
    assert policy.store.data["production"]["startup_auto_recovery"]["status"] == ("waiting_for_home_assistant")

    recovering = _coordinator_for_runtime_services(
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            CONF_EV_CONTROL_ENABLED: True,
            CONF_PLANNING_INTERVAL_MINUTES: 15,
        },
        store_data={
            "production": {
                "armed": False,
                "startup_auto_recovery": {
                    "status": "waiting_for_safe",
                    "successful_runs": 2,
                },
            }
        },
    )
    recovering._last_handled_options = dict(recovering.entry.options)
    recovering.entry.options = {
        **recovering.entry.options,
        CONF_PLANNING_INTERVAL_MINUTES: 20,
    }
    recovering._last_control_mode_state = (True, False)
    recovering._startup_auto_recovery_authorized = True
    recovering._startup_auto_recovery_task = None
    recovering._startup_auto_recovery_start_unsub = None
    recovery_starts: list[bool] = []
    monkeypatch.setattr(
        recovering,
        "async_start_startup_auto_recovery",
        lambda: recovery_starts.append(True),
    )

    asyncio.run(recovering.async_handle_options_update())

    recovery = recovering.store.data["production"]["startup_auto_recovery"]
    assert recovery["status"] == "waiting_for_home_assistant"
    assert recovery["successful_runs"] == 0
    assert recovering._startup_auto_recovery_authorized is True
    assert recovery_starts == [True]


def test_production_evidence_rejects_malformed_counters_and_saturates() -> None:
    dry_run = _plan("dry-run")
    dry_run.mode = PlannerMode.DRY_RUN

    for corrupt in ("3", True, 3.0, -1, 10_001):
        coordinator = _coordinator_for_runtime_services(store_data={"production": {"dry_run_ready_cycles": corrupt}})
        asyncio.run(coordinator._async_update_production_evidence(dry_run, []))
        assert coordinator.store.data["production"]["dry_run_ready_cycles"] == 1

    coordinator = _coordinator_for_runtime_services()
    for _index in range(5):
        asyncio.run(coordinator._async_update_production_evidence(dry_run, []))
    assert coordinator.store.data["production"]["dry_run_ready_cycles"] == 1


@pytest.mark.parametrize(
    ("mode", "export_pending"),
    [
        (PlannerMode.ACTIVE_HEALTHY, False),
        (PlannerMode.DRY_RUN, True),
    ],
)
@pytest.mark.parametrize("health", [InputHealth.HEALTHY, InputHealth.UNSAFE])
def test_production_evidence_skips_discovery_when_a_plan_cannot_earn_credit(monkeypatch, mode, export_pending, health):
    coordinator = _coordinator_for_runtime_services(store_data={"production": {"dry_run_ready_cycles": 2}})
    coordinator._export_reconcile_pending = export_pending
    plan = _plan("no-review-credit")
    plan.mode, plan.health = mode, health
    discovery = Mock()
    monkeypatch.setattr(coordinator_module, "_runtime_control_area_report", discovery)

    production = coordinator._production_evidence_for_plan(plan, [], coordinator.entry_data, coordinator.options)

    discovery.assert_not_called()
    assert production["dry_run_ready_cycles"] == 2
    assert production.get("last_blocking_reason") == ("input_health_unsafe" if health == InputHealth.UNSAFE else None)


def test_runtime_ready_by_does_not_change_production_evidence_contract() -> None:
    coordinator = _coordinator_for_runtime_services(
        options={CONF_DEFAULT_READY_BY: "07:00", "ev_control_enabled": True},
        entry_data={"ev_charger_entity": "button.ev_start"},
    )
    dry_run = _plan("dry-run")
    dry_run.mode = PlannerMode.DRY_RUN

    asyncio.run(coordinator._async_update_production_evidence(dry_run, []))
    fingerprint = coordinator.store.data["production"]["dry_run_evidence_fingerprint"]
    coordinator.ready_by = "23:45"

    assert production_evidence_fingerprint(coordinator.entry_data, coordinator.planner_options) == fingerprint


def test_shutdown_cancels_advisory_work_but_preserves_inflight_execution(monkeypatch: object) -> None:
    calls: list[str] = []
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.hass = SimpleNamespace(data={})
    coordinator._ev_allocation_cancel = lambda: calls.append("ev_deadline")
    coordinator._debounce_cancel = lambda: calls.append("debounce")
    coordinator._boundary_cancel = lambda: calls.append("boundary")
    coordinator._ai_advice_task = SimpleNamespace(
        done=lambda: False,
        cancel=lambda: calls.append("ai"),
    )
    execution_task = SimpleNamespace(
        done=lambda: False,
        cancel=lambda: calls.append("execution"),
    )
    coordinator._plan_execution_task = execution_task
    coordinator._pending_plan_execution = _PlanExecution(1, _plan("pending"), object(), {})
    coordinator._deferred_plan_execution = _PlanExecution(1, _plan("deferred"), object(), {})
    coordinator._unsub_listeners = [
        lambda: calls.append("listener_1"),
        lambda: calls.append("listener_2"),
    ]

    async def base_shutdown(_coordinator: object) -> None:
        calls.append("base")

    monkeypatch.setattr(coordinator_module.DataUpdateCoordinator, "async_shutdown", base_shutdown)
    asyncio.run(coordinator.async_shutdown())

    assert calls == ["ev_deadline", "debounce", "boundary", "ai", "listener_2", "listener_1", "base"]
    assert coordinator._debounce_cancel is None
    assert coordinator._boundary_cancel is None
    assert coordinator._ai_advice_task is None
    assert coordinator._plan_execution_task is execution_task
    assert coordinator._pending_plan_execution is None
    assert coordinator._deferred_plan_execution is None
    assert coordinator._unsub_listeners == []


def test_wait_for_plan_execution_reaches_safe_boundary_and_handles_failure() -> None:
    async def scenario() -> tuple[bool, bool]:
        release = asyncio.Event()

        async def complete_at_safe_boundary() -> None:
            await release.wait()

        coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
        coordinator._plan_execution_task = asyncio.create_task(complete_at_safe_boundary())
        waiter = asyncio.create_task(coordinator.async_wait_for_plan_execution())
        await asyncio.sleep(0)
        waiting_before_release = not waiter.done()
        release.set()
        await waiter

        async def fail() -> None:
            raise RuntimeError("background failure")

        coordinator._plan_execution_task = asyncio.create_task(fail())
        await coordinator.async_wait_for_plan_execution()
        failure_consumed = coordinator._plan_execution_task.done()
        coordinator._plan_execution_task = None
        await coordinator.async_wait_for_plan_execution()
        return waiting_before_release, failure_consumed

    waiting_before_release, failure_consumed = asyncio.run(scenario())

    assert waiting_before_release is True
    assert failure_consumed is True


def test_debounced_and_boundary_refresh_callbacks_schedule_refresh(monkeypatch: object) -> None:
    scheduled: list[tuple[float, object]] = []

    def fake_async_call_later(hass: object, delay: float, action: object) -> object:
        scheduled.append((delay, action))
        return lambda: scheduled.append((-1, "cancelled"))

    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_call_later",
        fake_async_call_later,
    )
    coordinator = _coordinator_for_runtime_services()
    coordinator._debounce_cancel = lambda: scheduled.append((-2, "old_debounce_cancelled"))
    coordinator._boundary_cancel = lambda: scheduled.append((-3, "old_boundary_cancelled"))

    coordinator._schedule_debounced_refresh()
    debounce_callback = scheduled[-1][1]
    debounce_callback(None)
    coordinator.async_update_listeners = Mock()
    coordinator._schedule_next_boundary_refresh()
    boundary_callback = scheduled[-1][1]
    boundary_callback(None)
    coordinator.async_update_listeners.assert_called_once()
    # Boundary scheduling bypasses the 20-second state debounce but still uses
    # the coalescing/minimum-interval callback.
    scheduled[-2][1](None)

    assert coordinator._refresh_generation == 2
    assert len(coordinator.hass.created_tasks) == 2
    assert scheduled[0] == (-2, "old_debounce_cancelled")
    assert scheduled[2] == (-3, "old_boundary_cancelled")


@pytest.mark.parametrize("early", [datetime.resolution, timedelta(hours=1)])
def test_planning_boundary_rearms_after_clock_correction(monkeypatch, early):
    clock = datetime(2026, 11, 21, 10, tzinfo=UTC)
    owner = _coordinator_for_runtime_services()
    owner.async_update_listeners = Mock()
    owner._schedule_debounced_refresh = Mock()
    callbacks = []

    def schedule(_, delay, callback):
        callbacks.append(callback)
        return lambda: None

    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock)
    monkeypatch.setattr(coordinator_module, "async_call_later", schedule)
    owner._schedule_next_boundary_refresh()
    deadline = clock + timedelta(minutes=5)
    clock = deadline - early
    callbacks[0](clock)

    expected = deadline + timedelta(minutes=5) if early == datetime.resolution else clock + timedelta(minutes=5)
    assert owner._planning_boundary_at == expected
    owner._schedule_debounced_refresh.assert_called_once_with("interval_boundary", debounce_seconds=0)


def test_planning_boundary_keeps_its_deadline_during_material_events(monkeypatch):
    clock = 290
    timers = {}
    requests = []
    owner = _coordinator_for_runtime_services()
    owner._last_non_manual_refresh_requested_at = clock

    def schedule(hass, delay, callback):
        token = object()
        timers[token] = (clock + delay, callback)
        return lambda: timers.pop(token)

    def request(coroutine):
        requests.append((clock, owner._pending_refresh_trigger))
        coroutine.close()

    owner._async_create_listener_task = request
    monkeypatch.setattr(coordinator_module, "monotonic", lambda: clock)
    monkeypatch.setattr(coordinator_module, "async_call_later", schedule)
    for clock in range(292, 421, 2):
        for token, (deadline, callback) in list(timers.items()):
            if deadline <= clock:
                del timers[token]
                callback(None)
        if clock == 300:
            owner._schedule_debounced_refresh("interval_boundary", debounce_seconds=0)
        if clock <= 400:
            owner._schedule_debounced_refresh("state_change")
    assert requests[0] == (350, "interval_boundary")


def _coordinator_for_commit(previous: EnergyPlan | None, *, current_generation: int) -> EnergyPlannerCoordinator:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.store = FakeStore()
    coordinator.executor = FakeExecutor()
    coordinator.entry = FakeEntry({"battery_soc_entity": "sensor.battery"})
    coordinator.data = previous
    coordinator._refresh_generation = current_generation
    return coordinator


def _coordinated_action(
    plan: EnergyPlan,
    action_id: str,
    asset: ActionAsset,
    kind: ActionKind,
) -> PlanAction:
    """Return one due action for coordinator commit-order tests."""
    return PlanAction(
        action_id=action_id,
        plan_id=plan.plan_id,
        execute_not_before=plan.created_at,
        execute_not_after=plan.created_at + timedelta(minutes=5),
        asset=asset,
        kind=kind,
        desired_state={},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )


def _coordinator_for_restore() -> EnergyPlannerCoordinator:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.executor = FakeExecutor()
    coordinator._planner_lock = asyncio.Lock()
    coordinator._command_lock = asyncio.Lock()
    coordinator._device_control_lock = asyncio.Lock()
    coordinator._refresh_generation = 0
    coordinator.refresh_requested = 0

    async def request_refresh() -> None:
        coordinator.refresh_requested += 1

    coordinator.async_request_refresh = request_refresh
    return coordinator


def _initialize_listener_double(owner, hass=None, **kwargs):
    owner.data = None
    owner.async_add_listener = Mock(return_value=Mock())
    owner._startup_recovery_wakeup = asyncio.Event()


def _listener_coordinator_double():
    owner = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    _initialize_listener_double(owner)
    return owner


def _coordinator_for_runtime_services(
    *,
    entry_data: dict[str, object] | None = None,
    options: dict[str, object] | None = None,
    hass: FakeHass | None = None,
    store_data: dict[str, object] | None = None,
) -> EnergyPlannerCoordinator:
    coordinator = _listener_coordinator_double()
    coordinator.data = None
    coordinator.hass = hass or FakeHass()
    coordinator.entry = FakeEntry(entry_data or {}, options or {})
    coordinator.store = FakeStore(store_data or {})
    coordinator.executor = FakeExecutor()
    coordinator._planner_lock = asyncio.Lock()
    coordinator._command_lock = asyncio.Lock()
    coordinator._options_update_lock = asyncio.Lock()
    coordinator._device_control_lock = asyncio.Lock()
    coordinator._last_handled_options = dict(options or {})
    coordinator._last_control_mode_state = (coordinator.planner_enabled, coordinator.dry_run)
    coordinator.overrides = []
    coordinator.ready_by = "07:00"
    coordinator._refresh_generation = 0
    coordinator._listeners = {}
    coordinator.refresh_requested = 0
    coordinator.last_update_success = True
    coordinator._debounce_cancel = None
    coordinator._boundary_cancel = None
    coordinator._calendar_feedback_flush_needed = False
    coordinator._calendar_feedback_flush_pending = False
    coordinator._ev_allocation_deadline = None
    coordinator._ev_auto_start_retry_cancel = None
    coordinator._ev_auto_start_compensation_pending = False
    coordinator._ev_auto_start_compensation_generation = 0
    coordinator._unsub_listeners = []

    async def request_refresh() -> None:
        coordinator.refresh_requested += 1

    coordinator.async_request_refresh = request_refresh
    coordinator.async_refresh = request_refresh
    return coordinator


def _startup_recovery_test_coordinator() -> EnergyPlannerCoordinator:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGER: "switch.ev"},
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False, CONF_EV_CONTROL_ENABLED: True},
        store_data={"production": {"armed": False}},
    )
    coordinator._startup_auto_recovery_authorized = True
    coordinator._startup_auto_recovery_task = None
    return coordinator


def _startup_recovery_report(coordinator: EnergyPlannerCoordinator) -> dict[str, object]:
    production = coordinator.store.data.get("production", {})
    evidence_complete = production.get("dry_run_ready_cycles") == 1
    armed = production.get("armed") is True
    return {
        "entities": {"missing": [], "unavailable": []},
        "services": {"missing": [], "unavailable": []},
        "control_areas": {
            "required": ["ev"],
            "ready": ["ev"],
            "available": ["ev"],
            "confidence_eligible": ["ev"],
        },
        "discovery": {"ev": {"supported": True}},
        "recorder": {"available": True},
        "checks": [{"check": "control_not_paused", "ok": True}],
        "current_plan": {"safe": True},
        "safe_to_activate_now": evidence_complete,
        "active_control_ready": evidence_complete and armed,
    }


def _plan(plan_id: str) -> EnergyPlan:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    return EnergyPlan(
        plan_id=plan_id,
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="test",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[],
        preview=[],
    )


def test_shutdown_waits_for_started_listener_transaction_without_cancelling() -> None:
    async def run() -> None:
        coordinator = object.__new__(EnergyPlannerCoordinator)
        coordinator.hass = SimpleNamespace(async_create_task=asyncio.create_task)
        coordinator._listener_tasks = set()
        entered = asyncio.Event()
        release = asyncio.Event()
        effects: list[str] = []

        async def transaction() -> None:
            effects.append("device_command")
            entered.set()
            await release.wait()
            effects.append("durable_ownership")

        coordinator._async_create_listener_task(transaction())
        await entered.wait()
        coordinator._tearing_down = True
        waiter = asyncio.create_task(coordinator.async_wait_for_plan_execution())
        await asyncio.sleep(0)
        assert not waiter.done()
        release.set()
        await waiter
        assert effects == ["device_command", "durable_ownership"]
        assert not coordinator._listener_tasks

    asyncio.run(run())


def test_weather_deadline_respects_elapsed_cache_age_and_cancellation(monkeypatch: Any) -> None:
    from custom_components.ha_energy_planner import weather as weather_module

    async def run() -> None:
        now = datetime(2026, 9, 5, tzinfo=UTC)

        async def hung(*args: Any, **kwargs: Any) -> None:
            await asyncio.Event().wait()

        hass = SimpleNamespace(
            services=SimpleNamespace(async_call=hung),
            states=SimpleNamespace(get=lambda _entity_id: SimpleNamespace(state="sunny")),
        )
        cache = {
            "identity": ("weather.home", 5, 1, "UTC"),
            "entity_id": "weather.home",
            "fetched_at": now - timedelta(seconds=59),
            "forecast": [{"datetime": now.isoformat(), "temperature": 20}],
        }
        owner = SimpleNamespace(hass=hass, _weather_forecast_cache=cache, weather_forecast_diagnostics={})
        options = {"forecast_freshness_minutes": 1, "planning_interval_minutes": 5}
        monkeypatch.setattr(weather_module, "WEATHER_FORECAST_TIMEOUT_SECONDS", 0.001)
        times = iter((0.0, 2.0))
        monkeypatch.setattr(weather_module, "monotonic", lambda: next(times))
        forecast, details = await owner_fetch(owner, options, now)
        assert forecast == {}
        assert details["failure_reason"] == "TimeoutError"
        assert details["cache_age_seconds"] == 61
        times = iter((0.0, 0.1))
        forecast, details = await owner_fetch(owner, options, now)
        assert forecast["forecast"] == cache["forecast"]
        assert details["fetch_status"] == "cached_after_error"
        owner._weather_forecast_cache = {**cache, "entity_id": "weather.other"}
        times = iter((0.0, 0.1))
        assert (await owner_fetch(owner, options, now))[0] == {}
        owner._weather_forecast_cache = cache
        monkeypatch.setattr(weather_module, "monotonic", lambda: 0.0)
        monkeypatch.setattr(weather_module, "WEATHER_FORECAST_TIMEOUT_SECONDS", 60)
        task = asyncio.create_task(owner_fetch(owner, options, now))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert owner._weather_forecast_cache is cache

    async def owner_fetch(owner: Any, options: dict, now: datetime) -> Any:
        return await EnergyPlannerCoordinator._async_weather_forecast(
            owner, {"weather_entity": "weather.home"}, options, now=now, force=True
        )

    asyncio.run(run())
    assert _bounded_reason(RuntimeError("api_key=private raw provider content")) == "RuntimeError"
    assert _bounded_reason(ValueError("secret provider data")) == "ValueError"
    assert (
        _bounded_reason(ValueError("weather_forecast_response_invalid"))
        == "ValueError:weather_forecast_response_invalid"
    )


def test_cancelled_ai_attempt_is_persisted_and_rate_limited(monkeypatch: Any) -> None:
    now = datetime(2026, 9, 5, tzinfo=UTC)
    monkeypatch.setattr(advice_runtime_module.dt_util, "utcnow", lambda: now)
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.hass = FakeHass()
    coordinator.store = FakeStore()
    calls = 0

    class CancelledAdvisor:
        def __init__(self, *args: Any) -> None:
            pass

        async def async_get_advice(self, *args: Any) -> None:
            nonlocal calls
            calls += 1
            raise asyncio.CancelledError

    monkeypatch.setattr(advice_runtime_module, "LocalAIAdvisor", CancelledAdvisor)

    async def run() -> None:
        with pytest.raises(asyncio.CancelledError):
            await coordinator._async_get_throttled_ai_advice(SimpleNamespace(created_at=now), _plan("ai"), {}, {})
        result, save = await coordinator._async_get_throttled_ai_advice(
            SimpleNamespace(created_at=now + timedelta(seconds=1)),
            _plan("ai"),
            {},
            {},
            force_current_plan=True,
        )
        assert result.rejected_reason == "ai_rate_limited"
        assert not save and calls == 1
        assert set(coordinator.store.data["ai_last_attempt"]) == {"created_at"}

    asyncio.run(run())
    assert advice_runtime_module._latest_ai_attempt_at({"ai_last_attempt": {"created_at": "bad"}}) is None


def test_training_publication_rechecks_source_generation_and_lifetime() -> None:
    from custom_components.ha_energy_planner.training import TrainingResult

    coordinator = _coordinator_for_runtime_services()
    coordinator._planner_lock = asyncio.Lock()
    coordinator._tearing_down = False
    coordinator._load_forecast_training_attempted = False
    scheduled: list[str] = []
    coordinator._schedule_debounced_refresh = lambda trigger, **kwargs: scheduled.append(trigger)
    request = coordinator._training_request()
    result = TrainingResult({"status": "ready"}, {"status": "ready"}, True, True, "ev_ready", "load_ready")

    async def run() -> None:
        await coordinator._async_publish_training(0, request, result)
        assert scheduled == ["history_training"]
        await coordinator._async_publish_training(1, request, result)
        assert len(scheduled) == 1
        coordinator.entry.data[CONF_HOUSEHOLD_LOAD] = "sensor.changed"
        await coordinator._async_publish_training(0, request, result)
        assert len(scheduled) == 1
        coordinator._tearing_down = True
        await coordinator._async_publish_training(0, request, result)
        assert len(scheduled) == 1
        coordinator._tearing_down = False
        unchanged = TrainingResult({}, {}, False, False, "recent", "load_forecast_household_load_unavailable")
        await coordinator._async_publish_training(0, coordinator._training_request(), unchanged)
        assert len(scheduled) == 1

    asyncio.run(run())


def test_planner_availability_logs_only_transitions_without_private_data(caplog: Any) -> None:
    coordinator = _coordinator_for_runtime_services()
    caplog.set_level(logging.INFO)
    coordinator._log_availability_transition([])
    coordinator._log_availability_transition(["private_entity_unavailable_token=secret"])
    coordinator._log_availability_transition(["private_entity_unavailable_token=secret"])
    coordinator._log_availability_transition([])
    coordinator._log_availability_transition([])
    assert len(caplog.records) == 2
    assert "required_evidence_missing" in caplog.records[0].message
    assert "required_evidence_restored" in caplog.records[1].message
    assert "secret" not in caplog.text


def test_ai_provider_suppressing_cancellation_cannot_publish_after_shutdown() -> None:
    async def run() -> None:
        coordinator = _coordinator_for_runtime_services()
        coordinator._tearing_down = False
        coordinator._ai_current_plan_safe = True
        coordinator._ai_current_plan_fingerprint = "fingerprint"
        coordinator._ai_advice_fingerprint = "fingerprint"
        started, release = asyncio.Event(), asyncio.Event()
        listeners: list[bool] = []
        coordinator.async_update_listeners = lambda: listeners.append(True)

        async def suppressing_provider(*args: Any, **kwargs: Any) -> Any:
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return AIAdviceResult("accepted", {"summary": "late"}, None, "ai_task.generate_data"), True

        coordinator._async_get_throttled_ai_advice = suppressing_provider
        task = asyncio.create_task(
            coordinator._async_run_ai_advice(
                SimpleNamespace(created_at=datetime.now(UTC)),
                _plan("ai"),
                {},
                {},
                "fingerprint",
                force_current_plan=True,
            )
        )
        coordinator._ai_advice_task = task
        await started.wait()
        coordinator._begin_shutdown()
        await asyncio.sleep(0)
        release.set()
        await task
        await coordinator._async_notify_ai_advice("late notification")
        await coordinator.async_request_ai_advice()
        assert coordinator.store.ai_recommendations == []
        assert coordinator.hass.services.calls == []
        assert listeners == []

    asyncio.run(run())


def test_ai_waiting_for_planner_lock_rechecks_teardown() -> None:
    async def run() -> None:
        coordinator = _coordinator_for_runtime_services()
        coordinator._tearing_down = False
        coordinator._ai_current_plan_safe = True
        coordinator._ai_current_plan_fingerprint = "fingerprint"
        coordinator._ai_advice_fingerprint = "fingerprint"
        coordinator._async_get_throttled_ai_advice = AsyncMock(
            return_value=(
                AIAdviceResult("accepted", {}, None, "ai_task.generate_data"),
                True,
            )
        )
        await coordinator._planner_lock.acquire()
        task = asyncio.create_task(
            coordinator._async_run_ai_advice(
                SimpleNamespace(created_at=datetime.now(UTC)),
                _plan("ai"),
                {},
                {},
                "fingerprint",
            )
        )
        await asyncio.sleep(0)
        coordinator._tearing_down = True
        coordinator._planner_lock.release()
        await task
        assert coordinator.store.ai_recommendations == []

    asyncio.run(run())


def test_ai_admission_stops_before_or_during_durable_attempt_save() -> None:
    async def run() -> None:
        coordinator = _coordinator_for_runtime_services()
        coordinator._tearing_down = True
        args = (SimpleNamespace(created_at=datetime.now(UTC)), _plan("ai"), {}, {})
        result, save = await coordinator._async_get_throttled_ai_advice(*args)
        assert result.rejected_reason == "ai_entry_unloading" and not save
        assert "ai_last_attempt" not in coordinator.store.data
        coordinator._tearing_down = False

        async def save_while_unloading(attempt: dict) -> None:
            coordinator.store.data["ai_last_attempt"] = attempt
            coordinator._tearing_down = True

        coordinator.store.async_save_ai_attempt = save_while_unloading
        result, save = await coordinator._async_get_throttled_ai_advice(*args)
        assert result.rejected_reason == "ai_entry_unloading" and not save
        assert coordinator.hass.services.calls == []

    asyncio.run(run())


def test_ai_provider_change_during_durable_attempt_save_prevents_dispatch() -> None:
    async def run() -> None:
        entry_data = {CONF_AI_TASK_ENTITY: "ai_task.original"}
        coordinator = _coordinator_for_runtime_services(entry_data=dict(entry_data))

        async def save_while_switching_provider(attempt: dict) -> None:
            coordinator.store.data["ai_last_attempt"] = attempt
            coordinator.entry.data[CONF_AI_TASK_ENTITY] = "ai_task.replacement"

        coordinator.store.async_save_ai_attempt = save_while_switching_provider
        result, save = await coordinator._async_get_throttled_ai_advice(
            SimpleNamespace(created_at=datetime.now(UTC)),
            _plan("ai"),
            entry_data,
            {},
        )
        assert result.rejected_reason == "ai_provider_changed" and not save
        assert not coordinator.hass.services.calls

    asyncio.run(run())


@pytest.mark.parametrize("transition", ["provider_changed", "provider_restored", "unloaded"])
def test_ai_request_cannot_launch_after_notification_yields_to_configuration_change(transition: str) -> None:
    @dataclass
    class RequestContext:
        created_at: datetime

    async def run() -> None:
        coordinator = _coordinator_for_runtime_services(entry_data={CONF_AI_TASK_ENTITY: "ai_task.local"})
        coordinator._tearing_down = False
        coordinator.data = _plan("ai")
        coordinator._last_decision_context = RequestContext(datetime.now(UTC))

        async def notification(message: str) -> None:
            if transition == "unloaded":
                coordinator._tearing_down = True
            else:
                coordinator.entry.data[CONF_AI_TASK_ENTITY] = "ai_task.replacement"
                if transition == "provider_restored":
                    coordinator._clear_ai_advice_pending()
                    coordinator.entry.data[CONF_AI_TASK_ENTITY] = "ai_task.local"

        coordinator._async_notify_ai_advice = notification
        await coordinator.async_request_ai_advice()
        assert coordinator.hass.created_tasks == []

    asyncio.run(run())


@pytest.mark.parametrize("change_at", ["before_dispatch", "provider_reply", "planner_lock", "snapshot_save"])
def test_explanation_from_replaced_provider_cannot_publish(change_at: str) -> None:
    async def run() -> None:
        request_mapping = {CONF_AI_TASK_ENTITY: "ai_task.original"}
        coordinator = _coordinator_for_runtime_services(entry_data=dict(request_mapping))
        coordinator._ai_current_plan_safe = True
        coordinator._ai_current_plan_fingerprint = "fingerprint"
        coordinator._ai_advice_fingerprint = "fingerprint"
        coordinator.async_update_listeners = Mock()
        provider_called = asyncio.Event()

        def replace_provider() -> None:
            coordinator.entry.data[CONF_AI_TASK_ENTITY] = "ai_task.replacement"

        async def provider(*args: object, **kwargs: object) -> tuple[AIAdviceResult, bool]:
            provider_called.set()
            if change_at == "provider_reply":
                replace_provider()
            return AIAdviceResult("accepted", {"summary": "Former provider"}, None, "ai_task.generate_data"), True

        async def save_snapshot(*args: object) -> None:
            replace_provider()

        coordinator._async_get_throttled_ai_advice = provider
        if change_at == "before_dispatch":
            replace_provider()
        if change_at == "snapshot_save":
            coordinator.store.async_attach_ai_to_forecast_snapshot = save_snapshot
        await coordinator._planner_lock.acquire()
        task = asyncio.create_task(
            coordinator._async_run_ai_advice(
                SimpleNamespace(created_at=datetime.now(UTC)),
                _plan("ai"),
                request_mapping,
                {},
                "fingerprint",
                force_current_plan=True,
            )
        )
        if change_at == "planner_lock":
            await asyncio.wait_for(provider_called.wait(), timeout=1)
            replace_provider()
        coordinator._planner_lock.release()
        await task

        assert provider_called.is_set() is (change_at != "before_dispatch")
        if change_at == "snapshot_save":
            assert coordinator.store.ai_recommendations[-1][CONF_AI_TASK_ENTITY] == "ai_task.original"
        else:
            assert coordinator.store.ai_recommendations == []
        assert not coordinator.hass.services.calls
        coordinator.async_update_listeners.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["save", "provider_error"])
def test_ai_resumed_during_teardown_does_not_update_entities_or_notify(phase: str, caplog: Any) -> None:
    async def run() -> None:
        coordinator = _coordinator_for_runtime_services()
        coordinator._tearing_down = False
        coordinator._ai_current_plan_safe = True
        coordinator._ai_current_plan_fingerprint = "fingerprint"
        coordinator._ai_advice_fingerprint = "fingerprint"
        updated: list[bool] = []
        coordinator.async_update_listeners = lambda: updated.append(True)

        async def provider(*args: Any, **kwargs: Any) -> Any:
            if phase == "provider_error":
                coordinator._tearing_down = True
                raise RuntimeError("provider cancelled during unload")
            return AIAdviceResult("accepted", {}, None, "ai_task.generate_data"), True

        async def attach(*args: Any) -> None:
            coordinator._tearing_down = True

        coordinator._async_get_throttled_ai_advice = provider
        coordinator.store.async_attach_ai_to_forecast_snapshot = attach
        await coordinator._async_run_ai_advice(
            SimpleNamespace(created_at=datetime.now(UTC)),
            _plan("ai"),
            {},
            {},
            "fingerprint",
            force_current_plan=True,
        )
        assert updated == []
        assert coordinator.hass.services.calls == []
        assert "provider cancelled during unload" not in caplog.text

    asyncio.run(run())


def test_failed_unload_restarts_training_with_same_shared_entry_lock() -> None:
    from custom_components.ha_energy_planner import weather as weather_module

    coordinator = _coordinator_for_runtime_services()
    old = coordinator.history_training
    old.stop()
    coordinator._schedule_next_boundary_refresh = lambda: None
    coordinator._start_load_forecast_source_listener = lambda data: None
    coordinator.async_start_listeners()
    assert coordinator.history_training is not old
    assert coordinator.history_training._lock is old._lock
    assert weather_module._parse_datetime_or_none(object()) is None


@pytest.mark.parametrize(("resumed", "flush_fails"), [(False, False), (True, False), (True, True)])
def test_permanently_removed_coordinator_cannot_restart_training(monkeypatch, resumed, flush_fails):
    from custom_components import ha_energy_planner as integration
    from custom_components.ha_energy_planner import notifications, storage, training

    owner = _coordinator_for_runtime_services()
    owner.entry = EntryWithRuntime(owner.entry.data, owner.entry.options)
    owner.entry.runtime_data = owner
    previous = owner.data = _plan("previous")
    trainer = owner.history_training
    owner._schedule_next_boundary_refresh = lambda: None
    owner._start_load_forecast_source_listener = lambda _data: None
    monkeypatch.setattr(integration, "async_clear_migration_issue", Mock())
    monkeypatch.setattr(notifications, "async_dismiss_entry_notifications", AsyncMock())
    remove_store = AsyncMock(return_value=True)
    flush = owner.store.async_flush = AsyncMock()
    if flush_fails:
        flush.side_effect = OSError("recovery write failed")
    monkeypatch.setattr(storage, "PlannerStore", lambda *_: SimpleNamespace(async_remove_if_safe=remove_store))

    async def remove():
        owner._begin_shutdown()
        if resumed:
            # A failed unload reattaches listeners before Core removes the entry.
            owner.async_start_listeners()
            assert not owner._tearing_down and "history_training" not in owner.__dict__
            started, resume = asyncio.Event(), asyncio.Event()

            async def save_discovery(_report):
                started.set()
                await resume.wait()

            async def refresh():
                async with owner._planner_lock:
                    return await owner._async_update_data_locked()

            owner.store.async_save_discovery = save_discovery
            running_refresh = asyncio.create_task(refresh())
            await started.wait()
            removal = asyncio.create_task(integration.async_remove_entry(owner.hass, owner.entry))
            await asyncio.sleep(0)
            assert owner._tearing_down and owner.entry_removing
            remove_store.assert_not_awaited()
            resume.set()
            assert await running_refresh is previous
            assert "history_training" not in owner.__dict__
            if flush_fails:
                with pytest.raises(OSError, match="recovery write failed"):
                    await removal
            else:
                await removal
            flush.assert_awaited_once()
        else:
            await integration.async_remove_entry(owner.hass, owner.entry)
        assert remove_store.await_count == int(not flush_fails)
        assert owner._tearing_down and trainer.closed
        assert await owner._async_update_data_locked() is previous
        assert owner.entry.entry_id not in owner.hass.data[training._LOCKS_KEY]

    asyncio.run(remove())


@pytest.mark.parametrize("admitted", [False, True])
def test_removal_blocks_queued_options_and_drains_admitted_options(monkeypatch, admitted):
    from custom_components import ha_energy_planner as integration
    from custom_components.ha_energy_planner import notifications, storage

    owner = _coordinator_for_runtime_services(options={"max_daily_ev_actions": 4})
    owner.entry = EntryWithRuntime(owner.entry.data, {"max_daily_ev_actions": 5})
    owner.entry.runtime_data = owner
    owner.entry_update_lock = asyncio.Lock()
    owner._tearing_down = False
    owner.async_handle_zone_mapping_update = AsyncMock()
    owner.async_handle_vehicle_settings_update = AsyncMock()
    owner.async_request_replan = AsyncMock()
    monkeypatch.setattr(integration, "async_clear_migration_issue", Mock())
    monkeypatch.setattr(notifications, "async_dismiss_entry_notifications", AsyncMock())

    async def run():
        started, resume = asyncio.Event(), asyncio.Event()
        events = []

        async def save_production(_state):
            started.set()
            await resume.wait()
            events.append("save production")

        async def remove_store():
            events.append("remove store")
            return True

        owner._async_save_production = save_production
        monkeypatch.setattr(storage, "PlannerStore", lambda *_: SimpleNamespace(async_remove_if_safe=remove_store))
        if admitted:
            update = asyncio.create_task(integration._async_update_listener(owner.hass, owner.entry))
            await started.wait()
            removal = asyncio.create_task(integration.async_remove_entry(owner.hass, owner.entry))
            await asyncio.sleep(0)
            assert owner.entry_removing and not events
            resume.set()
            await asyncio.gather(update, removal)
            await owner.async_handle_options_update()
            assert events == ["save production", "remove store"]
        else:
            async with owner.entry_update_lock:
                update = asyncio.create_task(integration._async_update_listener(owner.hass, owner.entry))
                await asyncio.sleep(0)
                await integration.async_remove_entry(owner.hass, owner.entry)
            await update
            await owner.async_handle_options_update()
            assert events == ["remove store"]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("stage", "platform_ok"),
    [
        ("options", True),
        ("zone", False),
        ("queued", True),
        ("queued", False),
    ],
)
def test_unload_orders_settings_before_detaching_runtime(monkeypatch, stage, platform_ok):
    from custom_components import ha_energy_planner as integration
    from custom_components.ha_energy_planner import notifications, storage

    owner = _coordinator_for_runtime_services(options={"max_daily_ev_actions": 4})
    entry = owner.entry = EntryWithRuntime(owner.entry.data, {"max_daily_ev_actions": 5})
    entry.runtime_data = owner
    owner.entry_update_lock = asyncio.Lock()
    owner._tearing_down = False
    owner.async_cancel_startup_auto_recovery = AsyncMock()
    owner.async_restore_safe_state = AsyncMock()
    owner.async_disarm_production_control = AsyncMock()
    owner.async_handle_zone_mapping_update = AsyncMock()
    owner.async_handle_vehicle_settings_update = AsyncMock()
    owner.async_request_replan = AsyncMock()
    owner._schedule_next_boundary_refresh = lambda: None
    owner._start_load_forecast_source_listener = lambda _data: None
    monkeypatch.setattr(integration, "async_clear_migration_issue", Mock())
    monkeypatch.setattr(notifications, "async_dismiss_entry_notifications", AsyncMock())

    async def run():
        platform_started, release_platform = asyncio.Event(), asyncio.Event()
        settings_started, release_settings = asyncio.Event(), asyncio.Event()
        save_started = asyncio.Event()
        events = []

        async def unload_platforms(*_args):
            platform_started.set()
            await release_platform.wait()
            return platform_ok

        async def save_production(_state):
            save_started.set()
            if stage == "options":
                settings_started.set()
                await release_settings.wait()
            events.append("save production")

        async def change_zones():
            if stage == "zone":
                settings_started.set()
                await release_settings.wait()

        async def remove_store():
            events.append("remove store")
            return True

        owner.hass.config_entries = SimpleNamespace(async_unload_platforms=unload_platforms)
        owner.async_handle_zone_mapping_update = change_zones
        owner._async_save_production = save_production
        monkeypatch.setattr(storage, "PlannerStore", lambda *_: SimpleNamespace(async_remove_if_safe=remove_store))
        if stage != "queued":
            update = asyncio.create_task(integration._async_update_listener(owner.hass, entry))
            await settings_started.wait()
            unload = asyncio.create_task(integration.async_unload_entry(owner.hass, entry))
            await asyncio.sleep(0)
            assert not owner._tearing_down and not platform_started.is_set()
            release_settings.set()
        else:
            unload = asyncio.create_task(integration.async_unload_entry(owner.hass, entry))
            await platform_started.wait()
            update = asyncio.create_task(integration._async_update_listener(owner.hass, entry))
            await asyncio.sleep(0)
            assert not save_started.is_set()

        await platform_started.wait()
        release_platform.set()
        assert await unload is platform_ok
        if platform_ok:
            await integration.async_remove_entry(owner.hass, entry)
            await update
            assert not hasattr(entry, "runtime_data")
            assert events == (["save production", "remove store"] if stage == "options" else ["remove store"])
        else:
            await update
            assert entry.runtime_data is owner and events == ["save production"]

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["preparing", "reloading", "detached", "unknown_entry"])
def test_entry_removal_drain_excludes_core_reload(monkeypatch, phase):
    from homeassistant.config_entries import UnknownEntry

    from custom_components import ha_energy_planner as integration
    from custom_components.ha_energy_planner import notifications, storage

    owner = _coordinator_for_runtime_services()
    owner.entry = EntryWithRuntime({"household_load_entity": "sensor.new"})
    owner.entry.runtime_data = owner
    owner.entry_update_lock = asyncio.Lock()
    owner.entry_topology_signature = ()
    owner._tearing_down = False
    monkeypatch.setattr(integration, "async_clear_migration_issue", Mock())
    monkeypatch.setattr(notifications, "async_dismiss_entry_notifications", AsyncMock())
    monkeypatch.setattr(
        storage,
        "PlannerStore",
        lambda *_: SimpleNamespace(
            async_remove_if_safe=AsyncMock(return_value=True),
        ),
    )

    async def run():
        started, resume = asyncio.Event(), asyncio.Event()
        reloads = []

        async def prepare():
            if phase == "preparing":
                started.set()
                await resume.wait()

        async def reload(entry_id):
            reloads.append(entry_id)
            started.set()
            await resume.wait()
            raise UnknownEntry(entry_id)

        owner.async_prepare_configuration_reload = prepare
        owner.hass.config_entries = SimpleNamespace(async_reload=reload)
        update = asyncio.create_task(integration._async_update_listener(owner.hass, owner.entry))
        await started.wait()
        if phase == "unknown_entry":
            resume.set()
            with pytest.raises(UnknownEntry):
                await update
        elif phase == "detached":
            del owner.entry.runtime_data
            resume.set()
            await update
        elif phase == "preparing":
            removal = asyncio.create_task(integration.async_remove_entry(owner.hass, owner.entry))
            await asyncio.sleep(0)
            assert owner.entry_removing and not removal.done()
            resume.set()
            await asyncio.gather(removal, update)
            assert not reloads
        else:
            await asyncio.wait_for(integration.async_remove_entry(owner.hass, owner.entry), timeout=1)
            resume.set()
            await update
            assert reloads == [owner.entry.entry_id]

    asyncio.run(run())


@pytest.mark.parametrize("fault_moves", [False, True])
def test_mixed_dry_availability_warning_names_only_faulty_zones(monkeypatch, caplog, fault_moves: bool) -> None:
    head, dry_zone, malformed, offline = (
        "climate.daikin",
        "climate.expected_dry",
        "climate.malformed",
        "switch.offline",
    )
    hass = FakeHass(
        {
            head: FakeState("dry", {"temperature": 21}),
            dry_zone: FakeState("dry", {"zone_id": 0}),
            malformed: FakeState("dry", {"zone_id": 1, "temperature": "malformed"}),
            offline: FakeState("unavailable"),
        }
    )
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, dry_zone, malformed, offline), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    entry_data = {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [dry_zone, malformed, offline]}
    discovery = coordinator_module.CapabilityDiscovery(
        hass,
        entry_data,
        {
            CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True,
        },
    )
    coordinator = _coordinator_for_runtime_services(entry_data=entry_data, hass=hass)
    caplog.set_level(logging.INFO, logger=EnergyPlannerCoordinator.__module__)
    dry_evidence = discovery.inspect().hvac
    coordinator._log_availability_transition(dry_evidence.issues, hvac_details=dry_evidence.details)
    hass.states.values[head] = FakeState("cool", {"temperature": 21})
    hass.states.values[dry_zone] = FakeState("cool", {"zone_id": 0, "temperature": None if fault_moves else 21})
    hass.states.values[malformed] = FakeState("cool", {"zone_id": 1, "temperature": 21 if fault_moves else "malformed"})
    cool_evidence = discovery.inspect().hvac
    coordinator._log_availability_transition(cool_evidence.issues, hvac_details=cool_evidence.details)
    coordinator._log_availability_transition(cool_evidence.issues, hvac_details=cool_evidence.details)

    warnings = [
        record.message.split("required_evidence_missing ", 1)[1]
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]
    expected = [
        f"issue=climate_zone_target_unavailable entities={malformed}",
        f"issue=climate_zone_unavailable entities={offline}",
    ]
    if fault_moves:
        expected.append(f"issue=climate_zone_target_unavailable entities={dry_zone}")
        assert f"required_evidence_restored issue=climate_zone_target_unavailable entities={malformed}" in caplog.text
    assert warnings == expected
    assert "required_evidence_changed" not in caplog.text


def test_zone_warning_falls_back_to_configured_entities_without_zone_evidence(caplog) -> None:
    zones = ["climate.zone_a", "climate.zone_b"]
    coordinator = _coordinator_for_runtime_services(entry_data={CONF_CLIMATE_ZONES: zones})

    coordinator._log_availability_transition(["climate_zone_unavailable"], hvac_details={})

    assert f"issue=climate_zone_unavailable entities={','.join(zones)}" in caplog.text


@pytest.mark.parametrize(
    ("plug", "charging", "power", "warn"),
    [
        ("off", "off", "0", False),
        ("disconnected", "idle", "0", False),
        ("on", "off", "0", True),
        ("off", "charging", "0", True),
        ("on", "on", "0", True),
        ("unknown", "off", "0", True),
        ("off", "unavailable", "0", True),
        ("off", "off", "unavailable", True),
        ("restored", "off", "0", True),
        ("stale", "off", "0", True),
        ("off", "stale", "0", True),
    ],
)
def test_disconnected_ev_power_warning(monkeypatch, caplog, plug, charging, power, warn):
    now = datetime(2026, 12, 23, 8, 26, 55, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    stale = now - timedelta(seconds=605)
    connected = FakeState(
        "off" if plug in {"restored", "stale"} else plug,
        {"restored": plug == "restored"},
        stale if plug == "stale" else now,
    )
    hass = FakeHass(
        {
            "binary_sensor.plug": connected,
            "binary_sensor.charging": FakeState("off", {}, stale)
            if charging == "stale"
            else FakeState(charging, {}, now),
            "sensor.power": FakeState(power, {"unit_of_measurement": "W", "sampled_at_utc": stale.isoformat()}, now),
        }
    )
    coordinator = _coordinator_for_runtime_services(
        hass=hass,
        entry_data={
            "ev_connected_entity": "binary_sensor.plug",
            "ev_charging_entity": "binary_sensor.charging",
            "ev_power_entity": "sensor.power",
        },
    )
    issues = ["ev_power_feedback_unavailable", "pv_forecast_entity_stale"]
    coordinator._log_availability_transition(issues)
    assert ("issue=ev_power_feedback_unavailable" in caplog.text) is warn
    assert "issue=pv_forecast_entity_stale" in caplog.text
    assert issues == ["ev_power_feedback_unavailable", "pv_forecast_entity_stale"]
    connected.state = "on"
    coordinator._log_availability_transition(issues)
    assert caplog.text.count("issue=ev_power_feedback_unavailable") == 1


@pytest.mark.parametrize("sample", [None, "invalid", "future", "restored", "missing_charging"])
def test_disconnected_ev_still_warns_on_invalid_feedback(monkeypatch, caplog, sample):
    now = datetime(2026, 12, 23, 8, 26, 55, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    stamp = now + timedelta(seconds=1) if sample == "future" else now - timedelta(minutes=11)
    power = FakeState(
        "0",
        {
            "unit_of_measurement": "W",
            "sampled_at_utc": "invalid" if sample == "invalid" else stamp.isoformat(),
            "restored": sample == "restored",
        },
        now,
    )
    coordinator = _coordinator_for_runtime_services(
        hass=FakeHass(
            {
                "binary_sensor.plug": FakeState("off", {}, now),
                "binary_sensor.charging": FakeState("off", {}, now),
                "sensor.power": power,
            }
        ),
        entry_data={
            "ev_connected_entity": "binary_sensor.plug",
            "ev_charging_entity": None if sample == "missing_charging" else "binary_sensor.charging",
            "ev_power_entity": "sensor.power" if sample else None,
        },
    )
    coordinator._log_availability_transition(["ev_power_feedback_unavailable"])
    assert "issue=ev_power_feedback_unavailable" in caplog.text


def test_availability_logs_per_input_recovery_duration_and_mapping_changes(caplog: Any, monkeypatch: Any) -> None:
    coordinator = _coordinator_for_runtime_services()
    coordinator.entry.data["household_load_entity"] = "sensor.house"
    coordinator.entry.data["pv_forecast_entity"] = "sensor.pv"
    clock = [100.0]
    monkeypatch.setattr("custom_components.ha_energy_planner.coordinator.monotonic", lambda: clock[0])
    caplog.set_level(logging.INFO)
    coordinator._log_availability_transition(["household_load_entity_unavailable"])
    clock[0] = 130.0
    coordinator._log_availability_transition(["household_load_entity_unavailable", "pv_forecast_entity_stale"])
    coordinator._log_availability_transition(["pv_forecast_entity_stale", "household_load_entity_unavailable"])
    clock[0] = 160.0
    coordinator._log_availability_transition(["pv_forecast_entity_stale"])
    clock[0] = 190.0
    coordinator._log_availability_transition([])
    coordinator._log_availability_transition([])
    assert len(caplog.records) == 4
    assert "household_load_entity_unavailable entities=sensor.house" in caplog.records[0].message
    assert "pv_forecast_entity_stale entities=sensor.pv" in caplog.records[1].message
    assert "outage_seconds=60.0" in caplog.records[2].message
    assert "outage_seconds=60.0" in caplog.records[3].message
    # A reconfiguration produces a new source transition, not a repeated warning.
    coordinator._log_availability_transition(["household_load_entity_unavailable"])
    coordinator.entry.data["household_load_entity"] = "sensor.replacement"
    coordinator._log_availability_transition(["household_load_entity_unavailable"])
    assert "entities=sensor.replacement" in caplog.records[-2].message
    assert "entities=sensor.house" in caplog.records[-1].message


def test_availability_reason_changes_preserve_one_continuous_input_outage(caplog: Any, monkeypatch: Any) -> None:
    coordinator = _coordinator_for_runtime_services()
    coordinator.entry.data["household_load_entity"] = "sensor.house"
    coordinator.entry.data["pv_forecast_entity"] = "sensor.pv"
    clock = [100.0]
    monkeypatch.setattr("custom_components.ha_energy_planner.coordinator.monotonic", lambda: clock[0])
    caplog.set_level(logging.INFO)
    coordinator._log_availability_transition(["household_load_entity_stale", "pv_forecast_entity_stale"])
    clock[0] = 400.0
    coordinator._log_availability_transition(["household_load_entity_unavailable", "pv_forecast_entity_stale"])
    clock[0] = 420.0
    coordinator._log_availability_transition(
        [
            "household_load_entity_unavailable",
            "household_load_entity_non_numeric",
            "pv_forecast_entity_stale",
        ]
    )
    clock[0] = 440.0
    coordinator._log_availability_transition(["household_load_entity_non_numeric", "pv_forecast_entity_stale"])
    coordinator._log_availability_transition(["pv_forecast_entity_stale", "household_load_entity_non_numeric"])
    assert not any("required_evidence_restored" in record.message for record in caplog.records)
    assert len([record for record in caplog.records if record.levelno == logging.WARNING]) == 2
    assert len([record for record in caplog.records if "required_evidence_changed" in record.message]) == 3
    clock[0] = 460.0
    coordinator._log_availability_transition(["pv_forecast_entity_stale"])
    assert "household_load_entity_non_numeric entities=sensor.house outage_seconds=360.0" in caplog.records[-1].message
    clock[0] = 500.0
    coordinator._log_availability_transition([])
    assert "pv_forecast_entity_stale entities=sensor.pv outage_seconds=400.0" in caplog.records[-1].message
    assert len([record for record in caplog.records if "required_evidence_restored" in record.message]) == 2


def test_startup_availability_grace_warns_once_for_persistent_outage(caplog: Any, monkeypatch: Any) -> None:
    coordinator = _coordinator_for_runtime_services()
    coordinator.entry.data["household_load_entity"] = "sensor.house"
    coordinator.entry.data["pv_forecast_entity"] = "sensor.pv"
    coordinator._availability_startup_deadline = 700.0
    clock = [100.0]
    monkeypatch.setattr("custom_components.ha_energy_planner.coordinator.monotonic", lambda: clock[0])
    caplog.set_level(logging.INFO)
    coordinator._log_availability_transition(["household_load_entity_unavailable", "pv_forecast_entity_unavailable"])
    clock[0] = 130.0
    coordinator._log_availability_transition(["household_load_entity_unavailable"])
    assert not caplog.records
    clock[0] = 700.0
    coordinator._log_availability_transition(["household_load_entity_unavailable"])
    coordinator._log_availability_transition(["household_load_entity_unavailable"])
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.WARNING
    clock[0] = 720.0
    coordinator._log_availability_transition([])
    assert "outage_seconds=620.0" in caplog.records[-1].message
    coordinator._log_availability_transition(["pv_forecast_entity_unavailable"])
    assert caplog.records[-1].levelno == logging.WARNING


def test_zone_bound_changes_trigger_replanning_without_manual_override() -> None:
    old = SimpleNamespace(state="heat", attributes={"temperature": 24, "min_temp": 22, "max_temp": 26})
    new = SimpleNamespace(state="heat", attributes={"temperature": 24, "min_temp": 16, "max_temp": 30})
    assert coordinator_module._material_attributes_changed(old, new)
    assert not ({"min_temp", "max_temp"} & coordinator_module._HVAC_CONTROL_ATTRIBUTE_KEYS)


def test_startup_warning_grace_ends_when_inputs_recover(caplog: Any, monkeypatch: Any) -> None:
    coordinator = _coordinator_for_runtime_services()
    coordinator.entry.data["household_load_entity"] = "sensor.house"
    coordinator._availability_startup_deadline = 700.0
    monkeypatch.setattr("custom_components.ha_energy_planner.coordinator.monotonic", lambda: 100.0)
    caplog.set_level(logging.INFO)
    coordinator._log_availability_transition(["household_load_entity_unavailable"])
    coordinator._log_availability_transition([])
    assert not caplog.records
    coordinator._log_availability_transition(["household_load_entity_unavailable"])
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.WARNING


@pytest.mark.parametrize("initial_load_unavailable", [False, True])
def test_runtime_outage_warns_while_another_input_is_still_starting(
    caplog: Any,
    monkeypatch: Any,
    initial_load_unavailable: bool,
) -> None:
    coordinator = _coordinator_for_runtime_services()
    coordinator.entry.data.update({"household_load_entity": "sensor.house", "pv_forecast_entity": "sensor.pv"})
    coordinator._availability_startup_deadline = 700.0
    monkeypatch.setattr("custom_components.ha_energy_planner.coordinator.monotonic", lambda: 100.0)
    caplog.set_level(logging.INFO)
    initial = ["pv_forecast_entity_unavailable"]
    if initial_load_unavailable:
        initial.append("household_load_entity_unavailable")
    coordinator._log_availability_transition(initial)
    coordinator._log_availability_transition(["pv_forecast_entity_unavailable"])
    coordinator._log_availability_transition(["pv_forecast_entity_unavailable", "household_load_entity_unavailable"])
    coordinator._log_availability_transition(["pv_forecast_entity_unavailable", "household_load_entity_unavailable"])
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.WARNING
    assert "sensor.house" in caplog.records[0].message


def test_climate_training_publication_and_nested_input_listeners() -> None:
    from custom_components.ha_energy_planner.training import TrainingResult

    coordinator = _coordinator_for_runtime_services()
    coordinator._planner_lock = asyncio.Lock()
    coordinator._tearing_down = False
    coordinator._load_forecast_training_attempted = False
    request = coordinator._training_request()
    identity = request.climate_state["identity"]
    coordinator.store.data["climate_engine"] = {"identity": identity}
    request = coordinator._training_request()
    result = TrainingResult({}, {}, False, False, "unchanged", "unchanged", {"identity": identity})

    async def run() -> None:
        await coordinator._async_publish_training(0, request, result)
        assert coordinator.store.data["climate_engine"]["model"] == {"identity": identity}
        mismatched = TrainingResult({}, {}, False, False, "unchanged", "unchanged", {"identity": "other"})
        await coordinator._async_publish_training(0, request, mismatched)
        assert coordinator.store.data["climate_engine"]["model"] == {"identity": identity}
        for changed in ({"power_source_type": "measured"}, {"power_evidence_after": "new-source-epoch"}):
            obsolete = TrainingResult({}, {}, False, False, "unchanged", "unchanged", {"identity": identity, **changed})
            await coordinator._async_publish_training(0, request, obsolete)
            assert coordinator.store.data["climate_engine"]["model"] == {"identity": identity}

    asyncio.run(run())
    values = coordinator_module._decision_input_groups(
        {
            "hvac_zone_mappings": {
                "climate.room": {"temperature": "sensor.room", "maximum_humidity": 60},
                "invalid": None,
            }
        }
    )
    assert values.all_ids == ["sensor.room"]


def test_ev_allocation_deadline_is_serialized_and_stale_callbacks_cannot_stop_new_plan(monkeypatch) -> None:
    async def run():
        coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
        coordinator.hass = SimpleNamespace()
        coordinator._ev_allocation_cancel = None
        coordinator._ev_allocation_deadline = None
        coordinator._tearing_down = False
        coordinator._command_lock = asyncio.Lock()
        coordinator.executor = SimpleNamespace(async_restore_device_control=AsyncMock())
        coordinator.async_request_refresh = AsyncMock()
        coordinator._mark_forced_refresh = lambda *_: None
        pending = []
        callbacks = []
        cancelled = []
        coordinator._async_create_listener_task = lambda coroutine: pending.append(asyncio.create_task(coroutine))

        def later(hass, seconds, callback):
            callbacks.append(callback)
            return lambda: cancelled.append(seconds)

        monkeypatch.setattr(coordinator_module, "async_call_later", later)
        now = coordinator_module.dt_util.utcnow()
        coordinator._schedule_ev_allocation_deadline(now + timedelta(minutes=1))
        coordinator._schedule_ev_allocation_deadline(now + timedelta(minutes=2))
        assert cancelled
        callbacks[0](now)
        await pending.pop()
        coordinator.executor.async_restore_device_control.assert_not_awaited()
        callbacks[1](now)
        await pending.pop()
        coordinator.executor.async_restore_device_control.assert_awaited_once_with("ev", "ev_allocation_expired")
        coordinator.async_request_refresh.assert_awaited_once()
        coordinator._schedule_ev_allocation_deadline(None)
        assert coordinator._ev_allocation_cancel is None

    asyncio.run(run())


def test_policy_options_preserve_owned_climate_and_armed_state():
    coordinator = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False, "max_daily_ev_actions": 4},
        store_data={"production": {"armed": True}, "ownership": {"hvac_control": {"phase": "preconditioning"}}},
    )
    coordinator.entry.options = {**coordinator.entry.options, "max_daily_ev_actions": 10}
    asyncio.run(coordinator.async_handle_options_update())
    assert coordinator.store.data["production"]["armed"]
    assert coordinator.store.data["ownership"]["hvac_control"]["phase"] == "preconditioning"
    assert not coordinator.executor.hvac_releases
    assert "dry_run_evidence_fingerprint" not in coordinator.store.data["production"]
    assert coordinator.refresh_requested == 1


@pytest.mark.parametrize("helper_fails", [False, True])
def test_resume_climate_clears_all_manual_sources_but_keeps_other_overrides(helper_fails):
    coordinator = _coordinator_for_runtime_services()
    coordinator.data = None
    coordinator.overrides = [
        Override("manual_hvac", "helper", None, "manual"),
        Override("manual_hvac", "service", None, "zone_changed"),
        Override("ev", "service", None, "unrelated"),
    ]

    async def clear():
        assert coordinator._command_lock.locked() and coordinator._planner_lock.locked()
        return not helper_fails

    async def flush():
        pass

    coordinator._async_clear_expired_manual_hvac_state = clear
    coordinator.store.async_flush = flush
    if helper_fails:
        with pytest.raises(HomeAssistantError):
            asyncio.run(coordinator.async_resume_climate_planning())
        assert len(coordinator.overrides) == 3
    else:
        result = asyncio.run(coordinator.async_resume_climate_planning())
        assert [o.kind for o in coordinator.overrides] == ["ev"]
        assert coordinator.refresh_requested == 1
        assert "action_budget" in result


def test_resume_waits_for_deferred_execution_before_reporting_blocker():
    async def run():
        coordinator = _coordinator_for_runtime_services()
        coordinator.data = SimpleNamespace(plan_id="resume", device_plans={})

        async def clear():
            return True

        async def flush():
            pass

        async def execute():
            await asyncio.sleep(0)
            coordinator.store.data["preconditioning_history"] = {
                "pending": {
                    "last_outcome": {
                        "plan_id": "resume",
                        "result": "rejected",
                        "reason": "device_control_paused",
                    }
                }
            }

        async def refresh():
            coordinator._plan_execution_task = asyncio.create_task(execute())

        coordinator._async_clear_expired_manual_hvac_state = clear
        coordinator.store.async_flush = flush
        coordinator.async_refresh = refresh
        result = await coordinator.async_resume_climate_planning()
        await coordinator._plan_execution_task
        assert result["status"] == "blocked"
        assert result["reason"] == "device_control_paused"

    asyncio.run(run())


def test_charge_now_persists_bounded_intent_and_clears_delayed_compensation() -> None:
    from unittest.mock import AsyncMock

    coordinator = _coordinator_for_runtime_services()
    refresh = coordinator.async_refresh

    async def refresh_context():
        await refresh()
        coordinator._last_decision_context = SimpleNamespace(plan_id="fresh")
        coordinator._last_decision_generation = coordinator._refresh_generation

    coordinator.async_refresh = refresh_context
    coordinator._async_reconcile_vehicle_ownership = AsyncMock()
    coordinator.executor.async_manual_ev_charging = AsyncMock(return_value=SimpleNamespace(applied=True))
    coordinator.store.async_save_overrides = AsyncMock()
    before = dt_util.utcnow()
    result = asyncio.run(coordinator.async_charge_now(30))
    assert result.applied
    assert coordinator.overrides[0].reason == "charge_now"
    assert (
        before + timedelta(minutes=30)
        <= coordinator.overrides[0].expires_at
        <= dt_util.utcnow() + timedelta(minutes=30)
    )
    assert coordinator.executor.async_manual_ev_charging.call_args.kwargs["charge_now_until"] == (
        coordinator.overrides[0].expires_at
    )
    assert coordinator.refresh_requested == 2
    assert not coordinator._ev_auto_start_compensation_pending
    coordinator.executor.async_manual_ev_charging.return_value = SimpleNamespace(applied=False)
    asyncio.run(coordinator.async_charge_now(15))
    assert len(coordinator.overrides) == 1
    assert coordinator.store.async_save_overrides.await_count == 1
    with pytest.raises(ValueError):
        asyncio.run(coordinator.async_charge_now(241))
    coordinator.async_manual_ev_charging = AsyncMock(return_value=SimpleNamespace(applied=True))
    assert asyncio.run(coordinator.async_cancel_charge_now()).applied
    coordinator.async_manual_ev_charging.assert_awaited_once_with(False)


def test_charge_now_does_not_allow_queued_auto_start_compensation_to_reverse_intent() -> None:
    from unittest.mock import AsyncMock

    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_EV_CHARGING: "sensor.ev_charging"},
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False, CONF_EV_CONTROL_ENABLED: True},
        hass=FakeHass({"sensor.ev_charging": "charging"}),
        store_data={"production": {"armed": True}},
    )
    coordinator._async_reconcile_vehicle_ownership = AsyncMock()
    coordinator.overrides = [
        Override("manual_ev_charging", "charge_now", dt_util.utcnow() + timedelta(minutes=30), "charge_now")
    ]
    coordinator.store.data["ownership"] = {"ev_smart_charging_state": {"ev_charger_entity": "off"}}
    coordinator.executor.async_compensate_ev_auto_start = AsyncMock(return_value=SimpleNamespace(applied=True))
    assert asyncio.run(coordinator._async_compensate_ev_auto_start(require_unowned=False)) is None
    coordinator.executor.async_compensate_ev_auto_start.assert_not_called()

    # A safety stop revokes ownership. A still-live economic override must not
    # authorise an external restart after the safe state was restored.
    coordinator.store.data["ownership"] = {}
    coordinator.async_update_listeners = lambda: None
    assert asyncio.run(coordinator._async_compensate_ev_auto_start(require_unowned=False)).applied
    coordinator.executor.async_compensate_ev_auto_start.assert_awaited_once()


def test_restored_reading_retains_outage_age_and_power_ceiling() -> None:
    now = datetime(2026, 9, 22, tzinfo=UTC)
    states = {"sensor.load": SimpleNamespace(state="unavailable", attributes={}, last_changed=now)}
    hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    data = {CONF_HOUSEHOLD_LOAD: "sensor.load"}
    outage = _updated_load_source_outage(hass, data, {}, now=now)
    outage["ev_power_ceiling_kw"] = 4.6
    states["sensor.load"] = SimpleNamespace(
        state="1000", attributes={"unit_of_measurement": "W", "restored": True, "sampled_at_utc": now.isoformat()}
    )
    recovering = _updated_load_source_outage(hass, data, outage, now=now + timedelta(minutes=10))
    assert recovering["started_at"] == outage["started_at"]
    states["sensor.load"] = SimpleNamespace(
        state="unavailable", attributes={}, last_changed=now + timedelta(minutes=11)
    )
    flapped = _updated_load_source_outage(hass, data, recovering, now=now + timedelta(minutes=11))
    assert flapped["started_at"] == outage["started_at"]
    assert flapped["ev_power_ceiling_kw"] == 4.6
    assert "recovery_first_sample" not in flapped
    assert "recovering" not in flapped


def test_committed_full_load_recovery_wakes_validation_but_degraded_plan_does_not():
    async def run():
        coordinator = _coordinator_for_runtime_services()
        coordinator._startup_recovery_wakeup = asyncio.Event()
        coordinator._load_recovery_pending = True
        context = SimpleNamespace(ev_evidence={"load_recovery_completed": True})
        plan = _plan("recovering")
        plan.health = InputHealth.DEGRADED
        await coordinator._async_commit_plan_if_current(0, plan, context, {}, execute=False)
        assert not coordinator._startup_recovery_wakeup.is_set()
        assert coordinator._load_recovery_pending
        waiter = asyncio.create_task(startup_recovery_module._wait_for_recovery_wakeup(coordinator, 60))
        await asyncio.sleep(0)
        assert not waiter.done()
        plan.health = InputHealth.HEALTHY
        await coordinator._async_commit_plan_if_current(0, plan, context, {}, execute=False)
        await asyncio.wait_for(waiter, 1)
        assert not coordinator._startup_recovery_wakeup.is_set()
        assert not coordinator._load_recovery_pending
        # A wake-up never arms or dispatches a device; the existing full
        # validation and restore/preflight boundaries still decide authority.
        assert not coordinator.store.data.get("production", {}).get("armed")
        assert coordinator._deferred_plan_execution.plan is plan
        await startup_recovery_module._wait_for_recovery_wakeup(coordinator, 0.001)
        assert not coordinator._startup_recovery_wakeup.is_set()

    asyncio.run(run())


def test_startup_validates_before_any_meter_wakeup():
    async def run():
        coordinator = _startup_recovery_test_coordinator()
        coordinator._startup_recovery_wakeup = asyncio.Event()
        coordinator._async_run_startup_auto_recovery_validation = AsyncMock(return_value=(False, "still_unsafe"))
        result = await asyncio.wait_for(coordinator._async_validate_armed_startup(), 1)
        assert result == (False, "still_unsafe")
        assert not coordinator._startup_recovery_wakeup.is_set()
        coordinator._async_run_startup_auto_recovery_validation.assert_awaited_once()
        assert coordinator.store.data["production"]["armed"] is False

    asyncio.run(run())


def test_first_valid_reading_ends_outage_and_next_outage_has_own_budget():
    now = datetime(2026, 9, 22, tzinfo=UTC)
    states = {"sensor.load": SimpleNamespace(state="unavailable", attributes={}, last_changed=now)}
    hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    data = {CONF_HOUSEHOLD_LOAD: "sensor.load"}
    prior = _updated_load_source_outage(hass, data, {}, now=now)
    states["sensor.load"] = SimpleNamespace(
        state="1", attributes={"unit_of_measurement": "kW", "sampled_at_utc": (now + timedelta(minutes=1)).isoformat()}
    )
    first = _updated_load_source_outage(hass, data, prior, now=now + timedelta(minutes=1))
    stable = _updated_load_source_outage(hass, data, first, now=now + timedelta(minutes=3))
    assert first == stable == {}
    states["sensor.load"] = SimpleNamespace(state="unavailable", attributes={}, last_changed=now + timedelta(minutes=4))
    flapped = _updated_load_source_outage(hass, data, stable, now=now + timedelta(minutes=4))
    assert flapped["started_at"] != prior["started_at"]
    assert "recovery_observed_since" not in flapped
    assert "recovery_first_sample" not in flapped


@pytest.mark.parametrize("weather_state", [None, "unavailable"])
@pytest.mark.parametrize("cache_age_minutes", [None, 10, 121])
def test_weather_waits_for_available_entity_and_preserves_cache_freshness(
    weather_state: str | None,
    cache_age_minutes: int | None,
) -> None:
    now = datetime(2026, 9, 26, tzinfo=UTC)
    forecast = [{"datetime": now.isoformat(), "temperature": 12}]
    service = AsyncMock(return_value={"weather.home": {"forecast": forecast}})
    state = None if weather_state is None else SimpleNamespace(state=weather_state)
    owner = SimpleNamespace(
        hass=SimpleNamespace(
            services=SimpleNamespace(async_call=service),
            states=SimpleNamespace(get=lambda _entity_id: state),
        ),
        _weather_forecast_cache={}
        if cache_age_minutes is None
        else {
            "identity": ("weather.home", None, None, "UTC"),
            "entity_id": "weather.home",
            "fetched_at": now - timedelta(minutes=cache_age_minutes),
            "forecast": forecast,
        },
    )

    async def fetch() -> Any:
        return await EnergyPlannerCoordinator._async_weather_forecast(
            owner,
            {"weather_entity": "weather.home"},
            {},
            now=now,
            force=True,
        )

    result, details = asyncio.run(fetch())
    service.assert_not_awaited()
    assert details["failure_reason"] == "ValueError:weather_entity_unavailable"
    assert result == ({"forecast": forecast} if cache_age_minutes == 10 else {})
    state = SimpleNamespace(state="sunny")
    result, details = asyncio.run(fetch())
    service.assert_awaited_once()
    assert result == ({"forecast": forecast} if cache_age_minutes != 121 else {})
    assert details["fetch_status"] == ("fetched" if cache_age_minutes != 121 else "failed")


def test_startup_validation_does_not_wait_for_notification_grace(monkeypatch: Any) -> None:
    coordinator = _startup_recovery_test_coordinator()
    coordinator.store.data["production"]["armed"] = True
    coordinator._async_run_startup_auto_recovery_validation = AsyncMock(return_value=(True, "healthy"))
    wait = AsyncMock()
    monkeypatch.setattr(startup_recovery_module, "_wait_for_recovery_wakeup", wait)
    assert asyncio.run(coordinator._async_validate_armed_startup()) == (True, "startup_grace_completed_healthy")
    wait.assert_not_awaited()
    coordinator._async_run_startup_auto_recovery_validation.assert_awaited_once()
    assert coordinator.executor.startup_recovery_notifications == []


@pytest.mark.parametrize("state", [None, "unknown", "unavailable"])
def test_expired_helper_waits_silently_and_retains_cleanup_until_available(state: str | None, caplog: Any) -> None:
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.manual_override"},
        hass=FakeHass({} if state is None else {"input_boolean.manual_override": state}),
        store_data={"ownership": {"manual_hvac_override_expires_at": "2000-01-01T00:00:00+00:00"}},
    )
    assert asyncio.run(coordinator._async_clear_expired_manual_hvac_state()) is False
    assert not coordinator.hass.services.calls
    assert "manual_hvac_override_expires_at" in coordinator.store.data["ownership"]
    assert not caplog.records
    coordinator.hass.states.values["input_boolean.manual_override"] = "on"
    assert asyncio.run(coordinator._async_clear_expired_manual_hvac_state()) is True
    assert "manual_hvac_override_expires_at" not in coordinator.store.data["ownership"]
    assert len(coordinator.hass.services.calls) == 1


def test_available_weather_with_unknown_conditions_still_fetches_forecasts() -> None:
    now = datetime(2026, 9, 26, tzinfo=UTC)
    forecast = [{"datetime": now.isoformat(), "temperature": 12}]
    service = AsyncMock(return_value={"weather.home": {"forecast": forecast}})
    owner = SimpleNamespace(
        hass=SimpleNamespace(
            states=SimpleNamespace(get=lambda _: SimpleNamespace(state="unknown")),
            services=SimpleNamespace(async_call=service),
        ),
        _weather_forecast_cache={},
    )
    result, details = asyncio.run(
        EnergyPlannerCoordinator._async_weather_forecast(
            owner,
            {"weather_entity": "weather.home"},
            {},
            now=now,
            force=True,
        )
    )
    assert result == {"forecast": forecast}
    assert details["fetch_status"] == "fetched"
    service.assert_awaited_once()


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("guard", ["off", "on"])
@pytest.mark.parametrize("attribution", [None, "parent", "event", "state"])
@pytest.mark.parametrize("entity", ["climate.daikin", "climate.zone", "switch.zone"])
def test_startup_hvac_manual_detection(
    monkeypatch: object,
    pending: bool,
    guard: str,
    attribution: str | None,
    entity: str,
) -> None:
    callbacks = []
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_track_state_change_event",
        lambda hass, entity_ids, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_call_later",
        lambda *args: lambda: None,
    )
    coordinator = _coordinator_for_runtime_services(
        entry_data={
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["climate.zone", "switch.zone"],
            CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.override",
            CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.guard",
        },
        hass=FakeHass({"input_boolean.guard": guard, "input_boolean.override": "off"}),
        store_data={"ownership": {"hvac_control": {"phase": "peak_coast"}}},
    )
    coordinator.hass.is_running = False
    coordinator.executor.pending_hvac_desired_state = {"target_temperature": 20} if pending else None
    coordinator._async_handle_manual_hvac_change = AsyncMock()
    coordinator._schedule_debounced_refresh = Mock()
    coordinator.async_start_listeners()
    event = FakeEvent(
        entity,
        "on" if entity.startswith("switch.") else "heat",
        "off",
        old_attributes={"temperature": 24},
        new_attributes={"temperature": 20},
        context_user_id="user" if attribution == "event" else None,
        parent_context_id="parent" if attribution == "parent" else None,
    )
    if attribution == "state":
        event.data["new_state"] = SimpleNamespace(
            state="off",
            attributes={"temperature": 20},
            context=SimpleNamespace(user_id="user"),
        )
    callbacks[0](event)
    explicit = attribution in {"event", "state"}
    if explicit:
        coordinator._async_handle_manual_hvac_change.assert_called_once_with(
            "daikin_state_changed" if entity == "climate.daikin" else "climate_zone_changed",
            **({"preserve_main_state": True} if entity == "climate.daikin" else {"preserve_zone_entity_id": entity}),
        )
    else:
        coordinator._async_handle_manual_hvac_change.assert_not_called()
        coordinator._schedule_debounced_refresh.assert_called_once_with("state_change")
        assert coordinator.overrides == []
        assert coordinator.hass.services.calls == []
        assert coordinator.executor.hvac_releases == []
    assert coordinator.executor.pending_hvac_manual_overrides == int(
        explicit and pending and entity == "climate.daikin"
    )
    assert coordinator.executor.pending_hvac_manual_zone_overrides == (
        [entity] if explicit and pending and entity != "climate.daikin" else []
    )


def test_startup_hvac_sequence_and_running_transition(monkeypatch: object) -> None:
    callbacks = []
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_track_state_change_event",
        lambda hass, entity_ids, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_call_later",
        lambda *args: lambda: None,
    )
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: ["climate.zone"]},
        store_data={"ownership": {"hvac_control": {"phase": "peak_coast"}}},
    )
    coordinator.hass.is_running = False
    existing = SimpleNamespace(kind="manual_hvac", source="service", reason="existing")
    coordinator.overrides = [existing]
    coordinator.executor.pending_hvac_desired_state = {"target_temperature": 20}
    coordinator._async_handle_manual_hvac_change = AsyncMock()
    coordinator._schedule_debounced_refresh = Mock()
    coordinator.async_start_listeners()
    events = [
        FakeEvent("climate.zone", "off", "off", old_attributes={"temperature": 24}, new_attributes={"temperature": 20}),
        FakeEvent("climate.zone", "off", "off", old_attributes={"temperature": 20}),
        FakeEvent("climate.daikin", "heat", "off"),
        FakeEvent("climate.daikin", "heat", "heat", context_user_id="user"),
    ]
    missing = FakeEvent("climate.zone", "off", "off", context_user_id="user")
    missing.data["old_state"] = None
    events.append(missing)
    for event in events:
        callbacks[0](event)
    coordinator._async_handle_manual_hvac_change.assert_not_called()
    assert coordinator.overrides == [existing]
    assert coordinator.hass.services.calls == []
    assert coordinator.executor.hvac_releases == []
    assert coordinator.executor.pending_hvac_manual_overrides == 0
    assert coordinator.executor.pending_hvac_manual_zone_overrides == []
    coordinator.hass.is_running = True
    coordinator.executor.pending_hvac_desired_state = None
    callbacks[0](events[1])
    coordinator._async_handle_manual_hvac_change.assert_called_once_with(
        "climate_zone_changed",
        preserve_zone_entity_id="climate.zone",
    )
    coordinator._async_handle_manual_hvac_change.reset_mock()
    coordinator.async_start_listeners()  # Reloading listeners adds no startup window.
    callbacks[-1](events[1])
    coordinator._async_handle_manual_hvac_change.assert_called_once()


def test_startup_hvac_helper_remains_authoritative(monkeypatch: object) -> None:
    callbacks = []
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_track_state_change_event",
        lambda hass, entity_ids, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_call_later",
        lambda *args: lambda: None,
    )
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.override"},
        hass=FakeHass({"input_boolean.override": "off"}),
    )
    coordinator.hass.is_running = False
    coordinator.async_start_listeners()
    tasks = []
    coordinator._async_create_listener_task = tasks.append
    callbacks[0](FakeEvent("input_boolean.override", "off", "on"))
    assert len(tasks) == 1
    asyncio.run(tasks[0])
    assert len(coordinator.overrides) == 1
    assert coordinator.overrides[0].source == "helper"
    assert coordinator.store.data["overrides"] == coordinator.overrides
    assert coordinator.executor.hvac_releases == ["manual_override_helper_on"]


def test_current_commit_snapshots_calendar_but_obsolete_commit_does_not(monkeypatch):
    from custom_components.ha_energy_planner import calendar as calendar_module

    previous = _plan("previous")
    coordinator = _coordinator_for_commit(previous, current_generation=2)
    new = _plan("new")
    record = {"uid": "new-window", "summary": "EV: Charge"}
    snapshots = []

    def snapshot(target, plan):
        assert target is coordinator
        snapshots.append(plan.plan_id)
        return [record]

    monkeypatch.setattr(calendar_module, "calendar_event_records", snapshot)
    asyncio.run(coordinator._async_commit_plan_if_current(1, _plan("stale"), object(), {}, execute=False))
    assert snapshots == []
    asyncio.run(coordinator._async_commit_plan_if_current(2, new, object(), {}, execute=False))
    assert snapshots == ["new"]
    assert coordinator.store.data["saved_calendar_events"] == [record]
    assert coordinator.data is previous


def test_calendar_observation_captures_queued_start_and_stop_without_replanning(monkeypatch):
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, ids, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
    clock = [datetime(2026, 9, 30, 12, tzinfo=UTC)]
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock[0])

    monkeypatch.setattr(coordinator_module.DataUpdateCoordinator, "__init__", _initialize_listener_double)

    async def run():
        hass = FakeHass({"sensor.charging": "off"})
        tasks = []

        def create_task(coroutine):
            task = asyncio.create_task(coroutine)
            tasks.append(task)
            return task

        hass.async_create_task = create_task
        entry = FakeEntry({CONF_EV_CHARGING: "sensor.charging"}, {CONF_EV_CONTROL_ENABLED: True})
        coordinator = EnergyPlannerCoordinator(hass, entry, FakeStore())
        coordinator.executor = FakeExecutor()
        plan = _plan("observed")
        plan.created_at = clock[0] - timedelta(minutes=1)
        plan.actions = [_coordinated_action(plan, "charging-window", ActionAsset.EV, ActionKind.EV_START)]
        coordinator.data = plan
        coordinator.async_start_listeners()
        start = FakeEvent("sensor.charging", "off", "on")
        start.data["new_state"] = SimpleNamespace(state="on", last_changed=clock[0], attributes={})
        callbacks[0](start)
        clock[0] += timedelta(seconds=10)
        stop = FakeEvent("sensor.charging", "on", "off")
        stop.data["new_state"] = SimpleNamespace(state="off", last_changed=clock[0], attributes={})
        callbacks[0](stop)
        # Both callbacks were delivered with hass.states already reporting off.
        await asyncio.gather(*tasks)
        history = coordinator.store.data["calendar_history"]["history"]
        assert len(history) == 1
        assert history[0]["confirmed_start"] == (clock[0] - timedelta(seconds=10)).isoformat()
        assert history[0]["end"] == clock[0].isoformat()
        assert "End time is estimated" in history[0]["description"]

    asyncio.run(run())


@pytest.mark.parametrize("assumed_transition", [False, True])
def test_equivalent_calendar_feedback_merges_once_and_flushes_only_changes(monkeypatch, assumed_transition):
    from custom_components.ha_energy_planner import calendar as calendar_module
    from custom_components.ha_energy_planner import storage as storage_module

    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, ids, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
    monkeypatch.setattr(coordinator_module.DataUpdateCoordinator, "__init__", _initialize_listener_double)
    started = datetime(2026, 9, 30, 12, tzinfo=UTC)
    clock = [started + timedelta(seconds=10)]
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock[0])
    save = AsyncMock()
    monkeypatch.setattr(storage_module, "Store", Mock(return_value=SimpleNamespace(async_save=save)))
    merge = Mock(wraps=storage_module.update_calendar_history)
    monkeypatch.setattr(storage_module, "update_calendar_history", merge)
    render = Mock(wraps=calendar_module.calendar_event_records)
    monkeypatch.setattr(calendar_module, "calendar_event_records", render)

    async def run():
        hass = FakeHass({"climate.main": "cool"})
        get_state = hass.states.get
        charging = SimpleNamespace(state="on", last_changed=started, attributes={})
        read_state = Mock(side_effect=lambda entity: charging if entity == "sensor.charging" else get_state(entity))
        hass.states.get = read_state
        tasks = []

        def create_task(coroutine):
            task = asyncio.create_task(coroutine)
            tasks.append(task)
            return task

        hass.async_create_task = create_task
        store = storage_module.PlannerStore(hass)
        coordinator = EnergyPlannerCoordinator(
            hass,
            FakeEntry(
                {CONF_DAIKIN_CLIMATE: "climate.main", CONF_EV_CHARGING: "sensor.charging"},
                {CONF_CLIMATE_CONTROL_ENABLED: True, CONF_EV_CONTROL_ENABLED: True},
            ),
            store,
        )
        coordinator.executor = FakeExecutor()
        plan = _plan("running-climate")
        plan.created_at = started
        action = _coordinated_action(plan, "phase", ActionAsset.DAIKIN, ActionKind.SET_HVAC)
        action.desired_state = {"phase": "preconditioning", "hvac_mode": "cool"}
        plan.actions = [action, _coordinated_action(plan, "charging", ActionAsset.EV, ActionKind.EV_START)]
        coordinator.data = plan
        store.data["ownership"] = {
            "hvac_control": {
                "main_state_committed": True,
                "phase": "preconditioning",
                "phase_started_at": started.isoformat(),
            }
        }
        coordinator.async_start_listeners()
        read_state.reset_mock()

        if assumed_transition:
            callbacks[0](FakeEvent("climate.main", "cool", "cool", new_attributes={"assumed_state": True}))
            await asyncio.gather(*tasks)
            assert render.call_count == 2
            calendar_history = store.data["calendar_history"]
            records = calendar_history["pending"] + calendar_history["history"]
            assert len(records) == 1 and records[0]["confirmed_start"] == started.isoformat()
            return

        def feedback():
            callbacks[0](
                FakeEvent(
                    "climate.main",
                    "cool",
                    "cool",
                    old_attributes={"current_temperature": 24.1},
                    new_attributes={"current_temperature": 24.2},
                )
            )

        feedback()
        assert ("sensor.charging",) not in [call.args for call in read_state.call_args_list]
        assert render.call_count == 1
        assert merge.call_count == 1
        assert len(tasks) == 1
        await asyncio.gather(*tasks)
        assert save.await_count == 1
        pending = store.data["calendar_history"]["pending"]
        assert len(pending) == 1
        assert pending[0]["location"] == "Climate"
        assert pending[0]["confirmed_start"] == started.isoformat()

        for _ in range(5):
            clock[0] += timedelta(seconds=1)
            feedback()
        assert render.call_count == 6
        assert merge.call_count == 2  # One unchanged merge establishes the no-op cache.
        assert len(tasks) == 1
        assert save.await_count == 1

        clock[0] = started + timedelta(seconds=10)
        feedback()
        assert merge.call_count == 3  # A rollback before the cached check needs a fresh merge.

        # Publication can replace the history with an equivalent snapshot.
        store.data["calendar_history"] = deepcopy(store.data["calendar_history"])
        feedback()
        assert merge.call_count == 4
        assert len(tasks) == 1

        clock[0] = action.execute_not_after
        feedback()
        assert merge.call_count == 5
        assert len(tasks) == 2
        await asyncio.gather(*tasks)
        assert save.await_count == 2
        assert not store.data["calendar_history"]["pending"]
        assert store.data["calendar_history"]["history"][0]["confirmed_start"] == started.isoformat()

    asyncio.run(run())


def test_calendar_confirmation_is_saved_after_adapter_execution(monkeypatch):
    now = datetime.now(UTC)
    coordinator = _coordinator_for_commit(None, current_generation=1)
    coordinator.entry = FakeEntry({CONF_EV_CHARGING: "sensor.charging"}, {CONF_EV_CONTROL_ENABLED: True})
    state = SimpleNamespace(state="off", last_changed=now, attributes={})
    coordinator.hass = SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: state))
    plan = _plan("execution")
    plan.created_at = now - timedelta(seconds=1)
    plan.actions = [_coordinated_action(plan, "window", ActionAsset.EV, ActionKind.EV_START)]
    coordinator._async_reconcile_vehicle_ownership = AsyncMock()

    async def evaluate(plan, context, *, plan_is_current=None):
        state.state = "on"
        return None

    coordinator.executor.async_evaluate = evaluate
    asyncio.run(coordinator._async_execute_plan_if_current(1, plan, object(), {}))
    pending = coordinator.store.data["calendar_history"]["pending"]
    assert len(pending) == 1
    assert pending[0]["confirmed_start"] == now.isoformat()


def test_noop_actions_do_not_rebuild_calendar_history():
    now = datetime.now(UTC)
    owner = _coordinator_for_commit(None, current_generation=1)
    owner.entry = FakeEntry({CONF_EV_CHARGING: "sensor.charging"}, {CONF_EV_CONTROL_ENABLED: True})
    read = Mock(return_value=SimpleNamespace(state="off", last_changed=now, attributes={}))
    owner.hass = SimpleNamespace(states=SimpleNamespace(get=read))
    owner._async_reconcile_vehicle_ownership = AsyncMock()
    owner.executor.async_evaluate = AsyncMock()
    owner.store.record_calendar_events = Mock()
    plan = _plan("no-op")
    plan.created_at = now
    plan.actions = [_coordinated_action(plan, str(i), ActionAsset.EV, ActionKind.EV_START) for i in range(4)]
    owner.executor.async_evaluate.return_value = None

    asyncio.run(owner._async_execute_plan_if_current(1, plan, object(), {}))
    assert owner.executor.async_evaluate.await_count == 4
    assert read.call_count == 4  # One observation per transaction.
    owner.store.record_calendar_events.assert_not_called()


@pytest.mark.parametrize("retry_on_shutdown", [False, True])
def test_calendar_confirmation_retries_failed_background_save(monkeypatch, retry_on_shutdown):
    from custom_components.ha_energy_planner import storage as storage_module

    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, ids, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
    monkeypatch.setattr(coordinator_module.DataUpdateCoordinator, "__init__", _initialize_listener_double)
    started = datetime(2026, 9, 30, 12, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: started + timedelta(seconds=10))

    async def run():
        hass = FakeHass({"climate.main": "cool"})
        first_write_started = asyncio.Event()
        allow_failure = asyncio.Event()
        persisted = {}

        async def save(payload):
            if not first_write_started.is_set():
                first_write_started.set()
                await allow_failure.wait()
                raise OSError("transient Store write failure")
            persisted.update(deepcopy(payload))

        save_calls = AsyncMock(side_effect=save)
        monkeypatch.setattr(storage_module, "Store", Mock(return_value=SimpleNamespace(async_save=save_calls)))
        tasks = []

        def create_task(coroutine):
            task = asyncio.create_task(coroutine)
            tasks.append(task)
            return task

        hass.async_create_task = create_task
        store = storage_module.PlannerStore(hass)
        coordinator = EnergyPlannerCoordinator(
            hass,
            FakeEntry(
                {CONF_DAIKIN_CLIMATE: "climate.main"},
                {CONF_CLIMATE_CONTROL_ENABLED: True},
            ),
            store,
        )
        coordinator.executor = FakeExecutor()
        plan = _plan("retry-calendar-confirmation")
        plan.created_at = started
        action = _coordinated_action(plan, "phase", ActionAsset.DAIKIN, ActionKind.SET_HVAC)
        action.desired_state = {"phase": "preconditioning", "hvac_mode": "cool"}
        plan.actions = [action]
        coordinator.data = plan
        store.data["ownership"] = {
            "hvac_control": {
                "main_state_committed": True,
                "phase": "preconditioning",
                "phase_started_at": started.isoformat(),
            }
        }
        coordinator.async_start_listeners()

        def feedback():
            callbacks[0](
                FakeEvent(
                    "climate.main",
                    "cool",
                    "cool",
                    old_attributes={"current_temperature": 24.1},
                    new_attributes={"current_temperature": 24.2},
                )
            )

        feedback()
        await asyncio.wait_for(first_write_started.wait(), 2)
        for _ in range(5):
            feedback()
        assert len(tasks) == 1
        allow_failure.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert not persisted
        assert store.data["calendar_history"]["pending"][0]["confirmed_start"] == started.isoformat()

        if retry_on_shutdown:
            coordinator._begin_shutdown()
            await coordinator.async_wait_for_plan_execution()
            await coordinator.async_wait_for_refresh_shutdown()
        else:
            for _ in range(5):
                feedback()
            await asyncio.gather(*tasks[1:])
            feedback()
            assert len(tasks) == 2

        assert save_calls.await_count == 2
        assert persisted["calendar_history"] == store.data["calendar_history"]

    asyncio.run(run())


def test_audited_noop_actions_do_not_rebuild_a_confirmed_calendar_window(monkeypatch):
    from custom_components.ha_energy_planner import storage as storage_module
    from custom_components.ha_energy_planner.models import ActionOutcome, OutcomeResult

    now = datetime.now(UTC)
    owner = _coordinator_for_commit(None, current_generation=1)
    owner.entry = FakeEntry({CONF_EV_CHARGING: "sensor.charging"}, {CONF_EV_CONTROL_ENABLED: True})
    state = SimpleNamespace(state="on", last_changed=now, attributes={})
    owner.hass = SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: state))
    owner._async_reconcile_vehicle_ownership = AsyncMock()
    monkeypatch.setattr(storage_module, "Store", Mock(return_value=SimpleNamespace(async_save=AsyncMock())))
    owner.store = storage_module.PlannerStore(owner.hass)
    count_calendar_updates = Mock(wraps=owner.store.record_calendar_events)
    owner.store.record_calendar_events = count_calendar_updates
    plan = _plan("audited-no-op")
    plan.created_at = now - timedelta(seconds=1)
    plan.actions = [
        _coordinated_action(plan, "running", ActionAsset.EV, ActionKind.EV_START),
        *[_coordinated_action(plan, str(i), ActionAsset.EV, ActionKind.EV_STOP) for i in range(3)],
    ]

    async def skip(action_plan, context, *, plan_is_current=None):
        action = action_plan.next_action
        await owner.store.async_add_outcome(
            ActionOutcome(
                action.action_id,
                now,
                OutcomeResult.SKIPPED,
                "test_skip",
                {},
                {},
                plan.plan_id,
                action.asset,
                action.kind,
            )
        )

    owner.executor.async_evaluate = AsyncMock(side_effect=skip)
    asyncio.run(owner._async_execute_plan_if_current(1, plan, object(), {}))
    assert owner.executor.async_evaluate.await_count == 4
    assert owner.store.data["execution_audit"][-1]["result"] == "skipped"
    assert owner.store.data["calendar_history"]["pending"][0]["confirmed_start"] == now.isoformat()
    count_calendar_updates.assert_called_once()


def test_commit_drops_result_invalidated_during_calendar_vehicle_resolution():
    from test_vehicles import make_coordinator, setup

    hass, data = setup()
    coordinator = make_coordinator(hass, data)
    coordinator.entry.options[CONF_EV_CONTROL_ENABLED] = True
    coordinator._update_vehicle_session()
    previous = _plan("previous-vehicle")
    coordinator.data = previous
    old_context = coordinator._last_decision_context = object()
    coordinator.store = FakeStore()
    coordinator._async_create_listener_task = lambda coroutine: coroutine.close()
    started_generation = coordinator._refresh_generation
    hass.states.values.update({"sensor.a_port": "DISCONNECTED", "sensor.b_port": "CONNECTED"})
    new = _plan("obsolete-vehicle")
    new.actions = [_coordinated_action(new, "ev-next", ActionAsset.EV, ActionKind.EV_START)]
    result = asyncio.run(
        coordinator._async_commit_plan_if_current(started_generation, new, object(), {}, execute=False)
    )
    assert result is previous
    assert coordinator._refresh_generation > started_generation
    assert coordinator._last_decision_context is old_context
    assert not coordinator.store.saved_plans


@pytest.mark.parametrize("raise_after_confirmation", [False, True])
def test_committed_activity_survives_generation_change_and_execution_exception(raise_after_confirmation):
    now = datetime.now(UTC)
    coordinator = _coordinator_for_commit(None, current_generation=1)
    coordinator.entry = FakeEntry({CONF_DAIKIN_CLIMATE: "climate.main"}, {CONF_CLIMATE_CONTROL_ENABLED: True})
    state = SimpleNamespace(state="cool", attributes={})
    coordinator.hass = SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: state))
    plan = _plan("confirmed-phase")
    plan.created_at = now - timedelta(seconds=1)
    action = _coordinated_action(plan, "phase", ActionAsset.DAIKIN, ActionKind.SET_HVAC)
    action.desired_state = {"phase": "preconditioning", "hvac_mode": "cool"}
    plan.actions = [action]
    coordinator._async_reconcile_vehicle_ownership = AsyncMock()

    async def evaluate(plan, context, *, plan_is_current=None):
        # New acquisition feedback cannot confirm while ownership is provisional.
        coordinator.store.data["ownership"] = {
            "hvac_control": {
                "main_state_committed": True,
                "phase": "preconditioning",
                "phase_started_at": now.isoformat(),
            }
        }
        coordinator._refresh_generation += 1
        if raise_after_confirmation:
            raise RuntimeError("later execution failure")
        return None

    coordinator.executor.async_evaluate = evaluate
    if raise_after_confirmation:
        with pytest.raises(RuntimeError, match="later execution failure"):
            asyncio.run(coordinator._async_execute_plan_if_current(1, plan, object(), {}))
    else:
        asyncio.run(coordinator._async_execute_plan_if_current(1, plan, object(), {}))
    pending = coordinator.store.data["calendar_history"]["pending"]
    assert len(pending) == 1
    assert pending[0]["confirmed_start"] == now.isoformat()


@pytest.mark.parametrize("old_ev_schedule", [False, True])
def test_old_plan_completion_preserves_newer_confirmed_activity_absent_from_old_windows(old_ev_schedule):
    now = datetime.now(UTC)
    coordinator = _coordinator_for_commit(None, current_generation=1)
    coordinator.entry = FakeEntry(
        {CONF_EV_CHARGING: "sensor.charging"},
        {
            CONF_ENPHASE_CONTROL_ENABLED: True,
            CONF_EV_CONTROL_ENABLED: True,
        },
    )
    state = SimpleNamespace(state="on", last_changed=now - timedelta(minutes=1), attributes={})
    coordinator.hass = SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: state))
    plan = _plan("old-profile")
    plan.actions = [_coordinated_action(plan, "profile", ActionAsset.ENPHASE, ActionKind.SET_PROFILE)]
    if old_ev_schedule:
        expired = _coordinated_action(plan, "old-ev", ActionAsset.EV, ActionKind.EV_SCHEDULE)
        expired.desired_state = {
            "allocated_slots": [
                {
                    "valid_at": (now - timedelta(minutes=20)).isoformat(),
                    "charge_kw": 7,
                }
            ]
        }
        plan.actions.append(expired)
    coordinator._async_reconcile_vehicle_ownership = AsyncMock()
    coordinator._async_create_listener_task = lambda coroutine: coroutine.close()
    newer = {
        "uid": "newer-confirmed-ev",
        "summary": "EV: Charging window",
        "location": "EV",
        "start": (now - timedelta(minutes=1)).isoformat(),
        "confirmed_start": (now - timedelta(minutes=1)).isoformat(),
        "end": (now + timedelta(minutes=10)).isoformat(),
        "description": "Charging in progress.",
    }

    async def evaluate(plan, context, *, plan_is_current=None):
        # A newer EV plan committed while the older Enphase service was awaiting.
        coordinator.store.data["calendar_history"] = {"history": [], "pending": [newer]}
        coordinator._refresh_generation += 1
        return None

    coordinator.executor.async_evaluate = evaluate
    asyncio.run(coordinator._async_execute_plan_if_current(1, plan, object(), {}))
    assert coordinator.store.data["calendar_history"] == {"history": [], "pending": [newer]}


@pytest.mark.parametrize("already_charging", [False, True])
@pytest.mark.parametrize("accepted_plan", ["none", "unrelated", "overlap"])
def test_calendar_feedback_during_plan_proposal_keeps_confirmed_history(monkeypatch, already_charging, accepted_plan):
    from custom_components.ha_energy_planner import calendar as calendar_module
    from custom_components.ha_energy_planner import storage as storage_module

    callbacks = []
    export_status = Mock(return_value={"blocks": []})
    monkeypatch.setattr(calendar_module, "export_limit_status", export_status)
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, ids, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
    clock = [datetime(2026, 9, 30, 12, tzinfo=UTC)]
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock[0])
    monkeypatch.setattr(coordinator_module.DataUpdateCoordinator, "__init__", _initialize_listener_double)

    async def run():
        hass = FakeHass({"sensor.charging": "off"})
        tasks = []
        entered, release = asyncio.Event(), asyncio.Event()
        saved = {}

        async def save(payload):
            saved.clear()
            saved.update(deepcopy(payload))
            if "_pending_plan_publication" in payload:
                entered.set()
                await release.wait()

        def create_task(coroutine):
            task = asyncio.create_task(coroutine)
            tasks.append(task)
            return task

        hass.async_create_task = create_task
        monkeypatch.setattr(storage_module, "Store", lambda *args, **kwargs: SimpleNamespace(async_save=save))
        coordinator = EnergyPlannerCoordinator(
            hass,
            FakeEntry(
                {CONF_EV_CHARGING: "sensor.charging"},
                {
                    CONF_EV_CONTROL_ENABLED: True,
                    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED: True,
                },
            ),
            storage_module.PlannerStore(hass, "calendar-feedback"),
        )
        coordinator.executor = FakeExecutor()
        coordinator.async_refresh = AsyncMock()
        previous = _plan("previous")
        coordinator.data = None if accepted_plan == "none" else previous
        if accepted_plan == "overlap":
            previous.created_at = clock[0] - timedelta(minutes=1)
            old_action = _coordinated_action(previous, "previous-window", ActionAsset.EV, ActionKind.EV_SCHEDULE)
            old_action.desired_state = {
                "allocated_slots": [
                    {"valid_at": (clock[0] + timedelta(minutes=offset)).isoformat(), "charge_kw": 7}
                    for offset in (0, 5)
                ]
            }
            previous.actions = [old_action]
        if coordinator.data is not None:
            await coordinator.store.async_save_plan(previous, calendar_events=[])
        coordinator.async_start_listeners()
        start = FakeEvent("sensor.charging", "on" if already_charging else "off", "on")
        start.data["new_state"] = SimpleNamespace(
            state="on",
            last_changed=clock[0] - timedelta(seconds=5) if already_charging else clock[0],
            attributes={},
        )
        if already_charging:
            start.data["old_state"] = start.data["new_state"]
            if accepted_plan == "unrelated":
                # Cache the no-op when this same feedback had no matching window.
                callbacks[0](start)
                assert not coordinator.store.data["calendar_history"]["pending"]
        newer = _plan("newer-ev-window")
        newer.created_at = clock[0] - timedelta(minutes=1)
        action = _coordinated_action(newer, "newer-window", ActionAsset.EV, ActionKind.EV_SCHEDULE)
        action.desired_state = {"allocated_slots": [{"valid_at": clock[0].isoformat(), "charge_kw": 7}]}
        newer.actions = [action]
        accepted = coordinator.data
        publication = asyncio.create_task(
            coordinator._async_commit_plan_if_current(
                coordinator._refresh_generation,
                newer,
                object(),
                {},
                execute=False,
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert coordinator.store.calendar_plan is accepted
            callbacks[0](start)
            pending = coordinator.store.data["calendar_history"].get("pending", [])
            confirmed = [event for event in pending if "confirmed_start" in event]
            assert len(confirmed) == 1
            expected_end = clock[0] + timedelta(minutes=10 if accepted_plan == "overlap" else 5)
            assert confirmed[0]["end"] == expected_end.isoformat()
            clock[0] += timedelta(seconds=10)
            stop = FakeEvent("sensor.charging", "on", "off")
            callbacks[0](stop)
        finally:
            release.set()
            result = await publication
            await asyncio.gather(*tasks)
        history = coordinator.store.data["calendar_history"]["history"]
        assert len(history) == 1
        assert history[0]["end"] == clock[0].isoformat()
        assert coordinator.data is result is coordinator.store.calendar_plan is accepted
        assert coordinator.store.pending_calendar_plan is None
        assert coordinator._deferred_plan_execution is None
        assert (saved.get("active_plan") or {}).get("plan_id") == (accepted.plan_id if accepted else None)
        assert saved["calendar_history"] == coordinator.store.data["calendar_history"]
        export_status.assert_called_once()

    asyncio.run(run())


@pytest.mark.parametrize("fail_first_refresh", [False, True])
def test_setup_observes_calendar_feedback_during_first_plan_save(monkeypatch, fail_first_refresh):
    from custom_components.ha_energy_planner import async_setup_entry
    from custom_components.ha_energy_planner import storage as storage_module

    class SetupEntry(FakeEntry):
        add_update_listener = Mock()
        async_on_unload = Mock()

    async def run():
        now = datetime.now(UTC)
        clock = [now]
        entered, release = asyncio.Event(), asyncio.Event()
        subscriptions = {}
        saved = {}
        timers = []
        plan = _plan("initial-calendar-window")
        plan.created_at = now - timedelta(minutes=1)
        action = _coordinated_action(plan, "initial-window", ActionAsset.EV, ActionKind.EV_SCHEDULE)
        action.desired_state = {"allocated_slots": [{"valid_at": now.isoformat(), "charge_kw": 7}]}
        plan.actions = [action]

        def listen(hass, entity_ids, callback):
            subscriptions[callback] = set(entity_ids)
            return lambda: subscriptions.pop(callback)

        def emit(event):
            for callback, entity_ids in list(subscriptions.items()):
                if event.data["entity_id"] in entity_ids:
                    callback(event)

        async def save(payload):
            if "_pending_plan_publication" in payload:
                entered.set()
                await release.wait()
            saved.clear()
            saved.update(deepcopy(payload))

        async def first_refresh(coordinator):
            await coordinator._async_commit_plan_if_current(
                coordinator._refresh_generation,
                plan,
                object(),
                {},
                execute=False,
            )
            if fail_first_refresh:
                raise RuntimeError("first refresh failed")

        entry = SetupEntry(
            {CONF_EV_CHARGING: "sensor.charging", CONF_EV_SOC: "sensor.soc"},
            {
                CONF_EV_CONTROL_ENABLED: True,
            },
        )
        hass = FakeHass({"sensor.charging": "off"})
        hass.async_create_task = asyncio.create_task
        hass.config_entries = SimpleNamespace(async_entries=lambda _: [entry], async_forward_entry_setups=AsyncMock())
        monkeypatch.setattr(coordinator_module, "async_track_state_change_event", listen)
        monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: timers.append(args) or (lambda: None))
        monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock[0])
        monkeypatch.setattr(coordinator_module.DataUpdateCoordinator, "__init__", _initialize_listener_double)
        monkeypatch.setattr(coordinator_module.DataUpdateCoordinator, "async_shutdown", AsyncMock())
        monkeypatch.setattr(coordinator_module.DataUpdateCoordinator, "async_config_entry_first_refresh", first_refresh)
        monkeypatch.setattr(EnergyPlannerCoordinator, "async_reconcile_production_evidence_contract", AsyncMock())
        monkeypatch.setattr(EnergyPlannerCoordinator, "async_start_startup_auto_recovery", Mock())
        monkeypatch.setattr(EnergyPlannerCoordinator, "async_cancel_startup_auto_recovery", AsyncMock())
        monkeypatch.setattr(EnergyPlannerCoordinator, "async_disarm_production_control", AsyncMock())
        monkeypatch.setattr(EnergyPlannerCoordinator, "async_restore_safe_state", AsyncMock())
        monkeypatch.setattr(
            storage_module,
            "Store",
            lambda *args, **kwargs: SimpleNamespace(async_save=save, async_load=AsyncMock(return_value=None)),
        )
        monkeypatch.setattr("custom_components.ha_energy_planner._async_sync_planner_device", Mock())
        monkeypatch.setattr("custom_components.ha_energy_planner.async_clear_migration_issue", Mock())

        setup = asyncio.create_task(async_setup_entry(hass, entry))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            coordinator = entry.runtime_data
            start = FakeEvent("sensor.charging", "off", "on")
            start.data["new_state"] = SimpleNamespace(state="on", attributes={}, last_changed=now)
            emit(start)
            clock[0] = now + timedelta(seconds=10)
            stop = FakeEvent("sensor.charging", "on", "off")
            stop.data["old_state"] = start.data["new_state"]
            emit(stop)
            assert list(subscriptions.values()) == [{"sensor.charging"}]
            assert timers == []
        finally:
            release.set()
            if fail_first_refresh:
                with pytest.raises(RuntimeError, match="first refresh failed"):
                    await setup
            else:
                assert await setup is True
                await coordinator.async_wait_for_plan_execution()
        assert list(subscriptions.values()) == ([] if fail_first_refresh else [{"sensor.charging", "sensor.soc"}])
        assert len(saved["calendar_history"]["history"]) == 1
        assert saved["calendar_history"]["history"][0]["end"] == clock[0].isoformat()

    asyncio.run(run())


@pytest.mark.parametrize("startup", [False, True])
@pytest.mark.parametrize("feedback_kind", ["attribute_poll", "optimistic_transition", "assumed_flap"])
def test_hvac_listener_captures_observed_stop_before_later_attribute_poll(monkeypatch, startup, feedback_kind):
    entity = "climate.daikin"
    sent_at = datetime(2026, 11, 28, tzinfo=UTC)
    optimistic_transition = feedback_kind == "optimistic_transition"
    observed_at = sent_at + timedelta(minutes=22) if optimistic_transition else sent_at
    now = observed_at + timedelta(minutes=1 if optimistic_transition else 21)
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    coordinator = _coordinator_for_runtime_services(entry_data={CONF_DAIKIN_CLIMATE: entity})
    coordinator._schedule_debounced_refresh = Mock()
    coordinator.executor = Executor(coordinator.store, hass=coordinator.hass, entry_data=coordinator.entry_data)
    coordinator.store.data["hvac_cycle"] = record_cycle(
        {},
        {
            "entity_id": entity,
            "stage": "intent",
            "service": "turn_off",
            "previous_mode": "heat",
            "context_id": "stop",
            "issued_at": sent_at.isoformat(),
            "deadline": (sent_at + timedelta(minutes=3)).isoformat(),
        },
        sent_at,
    )

    async def capture_and_reconcile(instance):
        assumed = SimpleNamespace(
            state="off", attributes={"assumed_state": True}, last_changed=sent_at, last_updated=sent_at
        )
        observed = SimpleNamespace(state="off", attributes={}, last_changed=sent_at, last_updated=observed_at)
        polled = SimpleNamespace(
            state="off",
            attributes={"current_temperature": 20},
            last_changed=sent_at,
            last_updated=now,
            last_reported=now,
        )
        feedback = []
        if optimistic_transition:
            feedback.append((assumed, observed))
        elif feedback_kind == "assumed_flap":
            feedback.append((observed, assumed))
            observed = SimpleNamespace(
                state="off", attributes={}, last_changed=sent_at, last_updated=now - timedelta(minutes=1)
            )
            feedback.append((assumed, observed))
        for before, after in [*feedback, (observed, polled)]:
            event = FakeEvent(entity, "off", "off")
            event.data.update(old_state=before, new_state=after)
            callbacks[0](event)
        monkeypatch.setattr(instance.hass.states, "get", lambda entity_id: polled if entity_id == entity else None)
        await instance.executor.async_reconcile_hvac_cycle()

    async def save_cycle(cycle):
        coordinator.store.data["hvac_cycle"] = cycle

    coordinator.store.async_save_hvac_cycle = save_cycle
    monkeypatch.setattr(
        coordinator_module.DataUpdateCoordinator, "async_config_entry_first_refresh", capture_and_reconcile
    )
    if startup:
        asyncio.run(coordinator.async_config_entry_first_refresh())
    else:
        coordinator.async_start_listeners()
        asyncio.run(capture_and_reconcile(coordinator))
    assert coordinator.store.data["hvac_cycle"]["changed_at"] == observed_at.isoformat()
    assert coordinator.executor._hvac_cycle_active("heat", now) is optimistic_transition


@pytest.mark.parametrize("entity", ["climate.daikin", "climate.zone"])
@pytest.mark.parametrize("during_first_refresh", [False, True])
@pytest.mark.parametrize("control", ["outage_off", "direct_off", "concrete_target_first", "legacy_off"])
def test_first_refresh_preserves_manual_off_during_hvac_outage(
    monkeypatch,
    entity,
    during_first_refresh,
    control,
):
    subscriptions = {}
    tasks = []

    def listen(hass, entity_ids, callback):
        subscriptions[callback] = set(entity_ids)
        return lambda: subscriptions.pop(callback)

    def emit(event):
        for callback, entity_ids in list(subscriptions.items()):
            if event.data["entity_id"] in entity_ids:
                callback(event)

    monkeypatch.setattr(coordinator_module, "async_track_state_change_event", listen)
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
    legacy = control == "legacy_off"
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: ["climate.zone"]},
        store_data={
            "ownership": {"climate_automations": {"automation.climate": "on"}}
            if legacy
            else {
                "hvac_control": {"phase": "preconditioning"},
            }
        },
    )
    coordinator.hass.is_running = True
    if not legacy:
        coordinator.executor.pending_hvac_desired_state = {"target_temperature": 25}
    coordinator._async_create_listener_task = lambda coroutine: tasks.append(asyncio.create_task(coroutine))
    coordinator._schedule_debounced_refresh = Mock()
    request_refresh = coordinator.async_request_refresh

    async def refresh_while_listening():
        assert any(entity in watched for watched in subscriptions.values())
        await request_refresh()

    coordinator.async_request_refresh = refresh_while_listening

    async def manual_off_and_recovery():
        attrs = {"temperature": 21}
        if control == "concrete_target_first":
            emit(
                FakeEvent(
                    entity,
                    "unavailable",
                    "unavailable",
                    old_attributes=attrs,
                    new_attributes={"temperature": 23},
                    context_id="off-command",
                    context_user_id="operator",
                )
            )
            attrs = {"temperature": 23}
            assert coordinator.executor.pending_hvac_manual_overrides == int(entity == "climate.daikin")
            assert coordinator.executor.pending_hvac_manual_zone_overrides == (
                [entity] if entity == "climate.zone" else []
            )
        optimistic_attrs = {**attrs, "assumed_state": True}
        emit(
            FakeEvent(
                entity,
                "heat" if control == "direct_off" else "unavailable",
                "off",
                old_attributes=attrs,
                new_attributes=optimistic_attrs,
                context_id="off-command",
                context_user_id="operator",
            )
        )
        assert coordinator.executor.pending_hvac_manual_overrides == int(not legacy and entity == "climate.daikin")
        assert coordinator.executor.pending_hvac_manual_zone_overrides == (
            [entity] if not legacy and entity == "climate.zone" else []
        )
        await asyncio.gather(*tasks)
        expected = int(not during_first_refresh)
        assert len(coordinator.overrides) == len(coordinator.executor.hvac_releases) == expected
        override = deepcopy(coordinator.overrides)
        emit(FakeEvent(entity, "off", "off", old_attributes=optimistic_attrs, new_attributes=attrs, context_id="poll"))
        await asyncio.gather(*tasks)
        assert coordinator.overrides == override
        assert len(coordinator.executor.hvac_releases) == expected

    async def first_refresh(_instance):
        emit(
            FakeEvent(
                entity,
                "heat",
                "heat",
                old_attributes={"temperature": 21},
                new_attributes={"current_temperature": 20},
                context_id="incomplete-report",
                context_user_id="operator",
            )
        )
        inherited = FakeEvent(
            entity,
            "heat",
            "heat",
            new_attributes={"temperature": 22},
            context_id="existing-context",
            context_user_id="operator",
        )
        inherited.data["old_state"] = SimpleNamespace(
            state="heat", attributes={"temperature": 21}, context=inherited.context
        )
        emit(inherited)
        assert not coordinator.executor.pending_hvac_manual_overrides
        assert not coordinator.executor.pending_hvac_manual_zone_overrides
        if control != "direct_off":
            emit(
                FakeEvent(
                    entity,
                    "heat",
                    "unavailable",
                    old_attributes={"temperature": 21},
                    new_attributes={"temperature": 21},
                    context_id="provider",
                )
            )
        assert not tasks
        if during_first_refresh:
            await manual_off_and_recovery()

    monkeypatch.setattr(coordinator_module.DataUpdateCoordinator, "async_config_entry_first_refresh", first_refresh)

    async def run():
        await coordinator.async_config_entry_first_refresh()
        coordinator.async_start_listeners()
        if not during_first_refresh:
            await manual_off_and_recovery()
        await asyncio.gather(*tasks)
        assert len(coordinator.overrides) == len(coordinator.executor.hvac_releases) == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    "setup_outcome",
    [
        "success",
        "success_with_ev",
        "refresh_error",
        "late_edit",
        "cancelled_save",
        "failed_save",
        "cancelled_helper",
        "helper_error",
        "retry_save",
        "during_release_edit",
    ],
)
def test_first_refresh_persists_all_user_hvac_edits_before_release_or_cleanup(monkeypatch, setup_outcome):
    head, zone = "climate.daikin", "climate.zone"
    ownership = {
        "hvac_control": {
            "main_state": {"hvac_mode": "heat", "target_temperature": 20},
            "zone_states": {zone: {"hvac_mode": "heat", "target_temperature": 20}},
        }
    }
    entry_data = {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone]}
    if setup_outcome in {"cancelled_helper", "helper_error"}:
        entry_data[CONF_CLIMATE_MANUAL_OVERRIDE] = "input_boolean.override"
    coordinator = _coordinator_for_runtime_services(
        entry_data=entry_data,
        store_data={"ownership": ownership},
    )
    coordinator.executor = Executor(coordinator.store, hass=coordinator.hass, entry_data=coordinator.entry_data)
    coordinator.executor.async_evaluate = AsyncMock()
    coordinator.executor.hvac_restore_guard = lambda: not coordinator.hvac_handoff_unresolved
    coordinator._async_reconcile_vehicle_ownership = AsyncMock()
    monkeypatch.setattr("custom_components.ha_energy_planner.calendar.calendar_event_records", Mock(return_value=[]))
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: callbacks.pop()),
    )

    def assert_superseded():
        control = coordinator.store.data["ownership"]["hvac_control"]
        assert "main_state" not in control and zone not in control["zone_states"]

    async def release(_reason):
        if setup_outcome == "during_release_edit":
            edit(zone)
            coordinator.store.data["ownership"].pop("hvac_control")
        else:
            assert_superseded()

    coordinator.executor.async_release_hvac_control = AsyncMock(side_effect=release)

    def edit(entity_id):
        callbacks[0](
            FakeEvent(
                entity_id,
                "heat",
                "unavailable",
                old_attributes={"temperature": 21},
                new_attributes={"temperature": 21},
                context_id=f"gap-{entity_id}",
            )
        )
        callbacks[0](
            FakeEvent(
                entity_id,
                "unavailable",
                "off",
                old_attributes={"temperature": 21},
                new_attributes={"temperature": 21, "assumed_state": True},
                context_id=f"edit-{entity_id}",
                context_user_id="operator",
            )
        )

    async def run():
        captured = asyncio.Event()
        saving = asyncio.Event()
        finish_save = asyncio.Event()
        execution = None
        blocked_save = setup_outcome in {"cancelled_save", "failed_save", "retry_save"}
        cancelled = setup_outcome in {"cancelled_save", "cancelled_helper"}
        persist = coordinator.executor.async_persist_hvac_manual_supersessions
        queued_late_edit = False
        main_save_attempts = 0

        async def flush():
            nonlocal queued_late_edit
            if coordinator.overrides and not queued_late_edit:
                queued_late_edit = True
                asyncio.get_running_loop().call_soon(edit, zone)

        if setup_outcome == "late_edit":
            coordinator.store.async_flush = flush

        async def save(main, zones):
            nonlocal main_save_attempts
            if main:
                main_save_attempts += 1
                saving.set()
                await finish_save.wait()
                if setup_outcome == "failed_save" or (setup_outcome == "retry_save" and main_save_attempts == 1):
                    raise coordinator_module.HomeAssistantError(
                        translation_domain=coordinator_module.DOMAIN,
                        translation_key="storage_write_failed",
                    )
            await persist(main, zones)

        async def set_helper(*args, **kwargs):
            if setup_outcome == "helper_error":
                raise RuntimeError("test helper update failed")
            saving.set()
            await finish_save.wait()

        if blocked_save:
            coordinator.executor.async_persist_hvac_manual_supersessions = save
        elif setup_outcome in {"cancelled_helper", "helper_error"}:
            monkeypatch.setattr(coordinator_module, "async_call_device_service", set_helper)

        async def first_refresh(_instance):
            nonlocal execution
            edit(head)
            if setup_outcome in {"success", "success_with_ev"}:
                plan = _plan("first")
                plan.actions = [_coordinated_action(plan, "hvac", ActionAsset.DAIKIN, ActionKind.SET_HVAC)]
                if setup_outcome == "success_with_ev":
                    plan.actions.append(_coordinated_action(plan, "ev", ActionAsset.EV, ActionKind.EV_STOP))
                coordinator._pending_plan_execution = _PlanExecution(
                    generation=coordinator._refresh_generation,
                    plan=plan,
                    context=object(),
                    options=coordinator.options,
                )
                execution = asyncio.create_task(coordinator._async_drain_plan_execution())
                await asyncio.sleep(0)  # Queue the plan ahead of the handoff under the command lock.
            captured.set()
            if setup_outcome in {"refresh_error", "late_edit"}:
                raise RuntimeError("first refresh failed")

        monkeypatch.setattr(coordinator_module.DataUpdateCoordinator, "async_config_entry_first_refresh", first_refresh)
        async with coordinator._command_lock:
            refresh = asyncio.create_task(coordinator.async_config_entry_first_refresh())
            await captured.wait()
            assert not refresh.done()
            assert len(coordinator.overrides) == 0
            if setup_outcome in {"success", "success_with_ev", "refresh_error", "helper_error"}:
                edit(zone)
        if blocked_save or cancelled:
            await saving.wait()
            edit(zone)
            if cancelled:
                refresh.cancel()
                await asyncio.sleep(0)
            finish_save.set()
        if setup_outcome == "failed_save":
            with pytest.raises(ConfigEntryNotReady, match="initial manual HVAC handoff"):
                await refresh
            await coordinator.async_wait_for_refresh_shutdown()
            coordinator._async_save_production = AsyncMock()
            await coordinator.async_disarm_production_control("setup_entry_failed")
            coordinator.executor.async_release_hvac_control.assert_not_awaited()
            coordinator.executor._async_restore_safe_state = AsyncMock()
            await coordinator.async_restore_safe_state("setup_entry_failed", refresh=False)
            assert not coordinator.executor.hvac_restore_guard()
            coordinator.executor._async_restore_safe_state.assert_awaited_once_with(
                "setup_entry_failed",
                assets=None,
                preserve_export_retry=False,
            )
            assert not callbacks
            replacement = _coordinator_for_runtime_services(
                entry_data=entry_data,
                hass=coordinator.hass,
                store_data=coordinator.store.data,
            )
            replacement.executor = Executor(replacement.store, hass=replacement.hass, entry_data=replacement.entry_data)
            persist_replacement = replacement.executor.async_persist_hvac_manual_supersessions
            replacement.executor.async_persist_hvac_manual_supersessions = AsyncMock(
                side_effect=asyncio.CancelledError,
            )
            with pytest.raises(asyncio.CancelledError):
                await replacement.async_retry_initial_hvac_handoff()
            replacement.executor.async_persist_hvac_manual_supersessions = persist_replacement
            await replacement.async_retry_initial_hvac_handoff()
            assert "main_state" not in replacement.store.data["ownership"]["hvac_control"]
            assert not replacement.store.data["ownership"]["hvac_control"]["zone_states"]
            assert len(replacement.overrides) == 1
            assert not replacement.hvac_handoff_unresolved
            assert not replacement.hass.data[coordinator_module.DOMAIN]["initial_hvac_handoffs"]
            return
        if cancelled:
            with pytest.raises(asyncio.CancelledError):
                await refresh
            coordinator.executor.async_release_hvac_control.assert_not_awaited()
        elif setup_outcome in {"refresh_error", "late_edit"}:
            with pytest.raises(RuntimeError, match="first refresh failed"):
                await refresh
            coordinator.executor.async_release_hvac_control.assert_not_awaited()
        else:
            await refresh
            if execution is not None:
                await execution
                coordinator.executor.async_evaluate.assert_awaited_once()
                evaluated = coordinator.executor.async_evaluate.await_args.args[0]
                assert [action.asset for action in evaluated.actions] == (
                    [ActionAsset.EV] if setup_outcome == "success_with_ev" else []
                )
            coordinator.executor.async_release_hvac_control.assert_awaited_once()
        if setup_outcome == "during_release_edit":
            assert "hvac_control" not in coordinator.store.data["ownership"]
        else:
            assert_superseded()
        assert len(coordinator.overrides) == 1
        assert not callbacks

    asyncio.run(run())


@pytest.mark.parametrize("start_at_deadline", [False, True])
@pytest.mark.parametrize("later_action_delays_capture", [False, True])
def test_confirmed_phase_survives_capture_after_execution_deadline(
    monkeypatch,
    start_at_deadline,
    later_action_delays_capture,
):
    deadline = datetime(2026, 9, 30, 12, tzinfo=UTC)
    started = deadline if start_at_deadline else deadline - timedelta(seconds=1)
    clock = [started]
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock[0])
    coordinator = _coordinator_for_commit(None, current_generation=1)
    coordinator.entry = FakeEntry(
        {CONF_DAIKIN_CLIMATE: "climate.main"},
        {
            CONF_CLIMATE_CONTROL_ENABLED: True,
            CONF_ENPHASE_CONTROL_ENABLED: True,
        },
    )
    coordinator.hass = SimpleNamespace(
        states=SimpleNamespace(
            get=lambda entity_id: SimpleNamespace(state="cool", attributes={}),
        )
    )
    coordinator._async_reconcile_vehicle_ownership = AsyncMock()
    plan = _plan("late-confirmed-phase")
    phase = _coordinated_action(plan, "phase", ActionAsset.DAIKIN, ActionKind.SET_HVAC)
    phase.execute_not_before = deadline - timedelta(minutes=1)
    phase.execute_not_after = deadline
    phase.desired_state = {"phase": "preconditioning", "hvac_mode": "cool"}
    plan.actions = [phase]
    if later_action_delays_capture:
        plan.actions.append(_coordinated_action(plan, "profile", ActionAsset.ENPHASE, ActionKind.SET_PROFILE))

    async def evaluate(target, context, *, plan_is_current=None):
        if target.next_action.kind == ActionKind.SET_HVAC:
            coordinator.store.data["ownership"] = {
                "hvac_control": {
                    "main_state_committed": True,
                    "phase": "preconditioning",
                    "phase_started_at": started.isoformat(),
                }
            }
            if not later_action_delays_capture:
                clock[0] = deadline + timedelta(seconds=2)
            return phase
        clock[0] = deadline + timedelta(seconds=2)
        return None

    coordinator.executor.async_evaluate = evaluate
    asyncio.run(coordinator._async_execute_plan_if_current(1, plan, object(), {}))
    state = coordinator.store.data["calendar_history"]
    assert len(state["history"]) == 1
    assert state["history"][0]["confirmed_start"] == started.isoformat()
    assert "End time is estimated" in state["history"][0]["description"]
    assert datetime.fromisoformat(state["history"][0]["end"]) > started


@pytest.mark.parametrize(
    "committed,old_mode,expected",
    [
        (True, "cool", 1),
        (False, "cool", 0),
        (True, "unavailable", 0),
    ],
)
def test_stop_feedback_captures_old_state_only_with_committed_phase_proof(monkeypatch, committed, old_mode, expected):
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, ids, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
    started = datetime(2026, 9, 30, 12, tzinfo=UTC)
    now = started + timedelta(seconds=30)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(coordinator_module.DataUpdateCoordinator, "__init__", _initialize_listener_double)

    async def run():
        hass = FakeHass({"climate.main": "off"})
        tasks = []

        def create_task(coroutine):
            task = asyncio.create_task(coroutine)
            tasks.append(task)
            return task

        hass.async_create_task = create_task
        coordinator = EnergyPlannerCoordinator(
            hass,
            FakeEntry(
                {CONF_DAIKIN_CLIMATE: "climate.main"},
                {
                    CONF_CLIMATE_CONTROL_ENABLED: True,
                },
            ),
            FakeStore(),
        )
        coordinator.executor = FakeExecutor()
        coordinator.async_request_refresh = AsyncMock()
        plan = _plan("phase-in-ownership-flush")
        plan.created_at = started
        action = _coordinated_action(plan, "phase", ActionAsset.DAIKIN, ActionKind.SET_HVAC)
        action.desired_state = {"phase": "preconditioning", "hvac_mode": "cool"}
        plan.actions = [action]
        coordinator.data = plan
        coordinator.async_start_listeners()
        # The ownership mutation is installed, but executor persistence has not returned.
        coordinator.store.data["ownership"] = {
            "hvac_control": {
                "main_state_committed": committed,
                "phase": "preconditioning",
                "phase_started_at": started.isoformat(),
            }
        }
        callbacks[0](FakeEvent("climate.main", old_mode, "off"))
        await asyncio.gather(*tasks)
        history = coordinator.store.data["calendar_history"]["history"]
        assert len(history) == expected
        if expected:
            assert history[0]["confirmed_start"] == started.isoformat()
            assert history[0]["end"] == now.isoformat()

    asyncio.run(run())


@pytest.mark.parametrize("later_action_fails", [False, True])
def test_committed_phase_is_recorded_before_a_later_device_action_stops_it(monkeypatch, later_action_fails):
    started = datetime.now(UTC)
    clock = [started]
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock[0])
    coordinator = _coordinator_for_commit(None, current_generation=1)
    coordinator.entry = FakeEntry(
        {CONF_DAIKIN_CLIMATE: "climate.main"},
        {
            CONF_CLIMATE_CONTROL_ENABLED: True,
            CONF_ENPHASE_CONTROL_ENABLED: True,
        },
    )
    state = SimpleNamespace(state="cool", attributes={})
    coordinator.hass = SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: state))
    coordinator._async_reconcile_vehicle_ownership = AsyncMock()
    plan = _plan("phase-before-other-action")
    plan.created_at = started
    phase = _coordinated_action(plan, "phase", ActionAsset.DAIKIN, ActionKind.SET_HVAC)
    phase.desired_state = {"phase": "preconditioning", "hvac_mode": "cool"}
    plan.actions = [phase, _coordinated_action(plan, "profile", ActionAsset.ENPHASE, ActionKind.SET_PROFILE)]

    async def evaluate(target, context, *, plan_is_current=None):
        if target.next_action.kind == ActionKind.SET_HVAC:
            coordinator.store.data["ownership"] = {
                "hvac_control": {
                    "main_state_committed": True,
                    "phase": "preconditioning",
                    "phase_started_at": started.isoformat(),
                }
            }
            return phase
        # Confirmation must already be retained before the second adapter awaits.
        assert coordinator.store.data["calendar_history"]["pending"][0]["confirmed_start"] == started.isoformat()
        clock[0] += timedelta(seconds=30)
        state.state = "off"
        coordinator.store.record_calendar_events([], now=clock[0], location="Climate")
        if later_action_fails:
            raise RuntimeError("other device failed")
        return None

    coordinator.executor.async_evaluate = evaluate
    if later_action_fails:
        with pytest.raises(RuntimeError, match="other device failed"):
            asyncio.run(coordinator._async_execute_plan_if_current(1, plan, object(), {}))
    else:
        asyncio.run(coordinator._async_execute_plan_if_current(1, plan, object(), {}))
    history = coordinator.store.data["calendar_history"]["history"]
    assert len(history) == 1
    assert history[0]["end"] == clock[0].isoformat()


@pytest.mark.parametrize("source", ["user", "parent", "unattributed"])
def test_owned_climate_conflict_records_attribution_even_when_scheduler_guard_is_on(monkeypatch, source):
    callbacks = []
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr("custom_components.ha_energy_planner.coordinator.async_call_later", lambda *args: lambda: None)
    coordinator = _coordinator_for_runtime_services(
        entry_data={
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["climate.zone"],
            CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.guard",
        },
        hass=FakeHass({"input_boolean.guard": "on"}),
        store_data={"ownership": {"hvac_control": {"phase": "peak_coast", "lifecycle_id": "cycle"}}},
    )
    records = []
    coordinator.store.record_climate_event = lambda record, **kwargs: records.append(record)
    coordinator._async_handle_manual_hvac_change = AsyncMock()
    coordinator.executor.hvac_feedback_commands = [
        {
            "context_id": "our-command",
            "issued_at": datetime.now(UTC),
            "deadline": datetime.now(UTC) + timedelta(minutes=2),
            "entity_id": "climate.zone",
            "service": "set_temperature",
            "requested": {"temperature": 24},
        }
    ]
    coordinator.async_start_listeners()
    event = FakeEvent(
        "climate.zone",
        "heat",
        "heat",
        old_attributes={"temperature": 24},
        new_attributes={"temperature": 22},
        context_id="observed-context",
        context_user_id="user" if source == "user" else None,
        parent_context_id="other-command" if source == "parent" else None,
    )
    callbacks[0](event)
    assert (
        records[0]["override_source"]
        == {"user": "user", "parent": "context_linked_external", "unattributed": "unattributed"}[source]
    )
    assert records[0]["supporting_command_context"] == "our-command"
    assert records[0]["lifecycle_id"] == "cycle"
    assert records[0]["observed"]["temperature"] == 22
    coordinator._async_handle_manual_hvac_change.assert_called_once_with(
        "climate_zone_changed", preserve_zone_entity_id="climate.zone"
    )


def test_missing_scheduler_guard_does_not_hide_unowned_manual_changes():
    assert _is_manual_hvac_change(
        FakeHass(),
        {CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.absent"},
        {"ownership": {}},
        FakeEvent("climate.daikin", "heat", "off"),
        datetime.now(UTC),
    )


@pytest.mark.parametrize("entity", ["climate.daikin", "climate.zone"])
def test_manual_change_during_settling_retires_completed_command_expectations(monkeypatch, entity):
    callbacks = []
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr("custom_components.ha_energy_planner.coordinator.async_call_later", lambda *args: lambda: None)
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: ["climate.zone"]},
        store_data={"ownership": {"hvac_control": {"phase": "peak_coast"}}},
    )
    coordinator._async_handle_manual_hvac_change = AsyncMock()
    now = datetime.now(UTC)
    coordinator.executor.hvac_feedback_commands = [
        {
            "entity_id": entity,
            "service": "set_temperature",
            "context_id": "completed",
            "issued_at": now,
            "deadline": now + timedelta(minutes=2),
            "requested": {"temperature": 22},
        }
    ]
    coordinator.store.data["execution_audit"] = [
        {
            "asset": "daikin",
            "result": "applied",
            "attempted_at": now.isoformat(),
            "desired_state": {"hvac_mode": "heat", "target_temperature": 22, "configured_zones_only": True},
        }
    ]
    coordinator.async_start_listeners()
    callbacks[0](
        FakeEvent(
            entity,
            "heat",
            "heat",
            old_attributes={"temperature": 22},
            new_attributes={"temperature": 24},
            context_user_id="human",
        )
    )
    assert coordinator.executor.hvac_feedback_commands == []
    callbacks[0](
        FakeEvent(entity, "heat", "heat", old_attributes={"temperature": 24}, new_attributes={"temperature": 22})
    )
    assert coordinator._async_handle_manual_hvac_change.call_count == 2


def test_explicit_manual_override_retires_completed_command_expectations():
    coordinator = _coordinator_for_runtime_services()
    coordinator.executor.hvac_feedback_commands = [{"context_id": "completed-command"}]
    asyncio.run(coordinator.async_set_manual_hvac_override(45, "operator_request"))
    assert coordinator.executor.hvac_feedback_commands == []
    assert coordinator.executor.hvac_releases == ["operator_request"]


@pytest.mark.parametrize("fail_helper", [False, True])
def test_manual_hvac_override_refresh_and_export_resume_complete_without_command_deadlock(fail_helper):
    async def run():
        coordinator = _coordinator_for_runtime_services()
        plan = _plan("lock-regression")

        async def refresh():
            assert not coordinator._command_lock.locked()
            await coordinator._async_update_data()

        async def update_locked(**kwargs):
            return plan

        coordinator._async_update_data_locked = update_locked
        coordinator.async_request_refresh = refresh
        if fail_helper:
            coordinator._async_set_manual_hvac_override = AsyncMock(return_value=(None, HomeAssistantError("helper")))
            with pytest.raises(HomeAssistantError):
                await asyncio.wait_for(coordinator.async_set_manual_hvac_override(60, "manual"), 1)
        else:
            await asyncio.wait_for(coordinator.async_set_manual_hvac_override(60, "manual"), 1)
        await asyncio.wait_for(coordinator.async_resume_control(asset="enphase_export_limit"), 1)
        assert coordinator.last_refresh_metadata["succeeded"] is True

    asyncio.run(run())


def test_export_reconciliation_does_not_hold_planner_lock_while_waiting_for_command(monkeypatch):
    async def run():
        coordinator = _coordinator_for_runtime_services(
            entry_data={"enphase_export_limit_entity": "select.export"},
            options={"enphase_export_limit_control_enabled": True},
        )
        coordinator.hass.async_create_task = asyncio.create_task
        coordinator._schedule_debounced_refresh = Mock()
        coordinator._async_update_data_locked = AsyncMock(return_value=_plan("unblocked"))
        started = asyncio.Event()

        async def reconcile(_self, now):
            assert not coordinator._planner_lock.locked()
            started.set()

        monkeypatch.setattr(coordinator_module.ExportLimitControl, "reconcile", reconcile)
        await coordinator._command_lock.acquire()
        result = await coordinator._async_update_data()
        assert result.plan_id == "unblocked"
        assert not coordinator._planner_lock.locked()
        assert not started.is_set()
        deferred = coordinator._export_reconcile_task
        coordinator._command_lock.release()
        await asyncio.wait_for(deferred, 1)
        assert started.is_set()
        assert coordinator._export_reconcile_pending is False

    asyncio.run(run())


def test_export_reconciliation_rechecks_mapping_after_waiting_for_command(monkeypatch):
    async def run():
        coordinator = _coordinator_for_runtime_services(entry_data={"enphase_export_limit_entity": "select.old"})
        reconcile = AsyncMock()
        monkeypatch.setattr(coordinator_module.ExportLimitControl, "reconcile", reconcile)
        await coordinator._command_lock.acquire()
        task = asyncio.create_task(coordinator._async_reconcile_export_limit())
        await asyncio.sleep(0)
        coordinator.entry.data.clear()
        coordinator._command_lock.release()
        await asyncio.wait_for(task, 1)
        reconcile.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["none", "reconfigure", "after_completion", "cancel", "fail"])
def test_slow_export_reconciliation_does_not_block_refresh_with_idle_command_lock(monkeypatch, change):
    async def run():
        coordinator = _coordinator_for_runtime_services(
            entry_data={"enphase_export_limit_entity": "select.export"},
            options={"enphase_export_limit_control_enabled": True},
        )
        coordinator.hass.async_create_task = asyncio.create_task
        coordinator._schedule_debounced_refresh = Mock()
        coordinator._async_update_data_locked = AsyncMock(return_value=_plan("unblocked"))
        started, finish = asyncio.Event(), asyncio.Event()

        async def reconcile(_self, now):
            started.set()
            await finish.wait()
            if change == "fail":
                raise OSError("synthetic write failure")

        monkeypatch.setattr(coordinator_module.ExportLimitControl, "reconcile", reconcile)
        refresh = asyncio.create_task(coordinator._async_update_data())
        worker = None
        try:
            await started.wait()
            assert (await asyncio.wait_for(asyncio.shield(refresh), 1)).plan_id == "unblocked"
            assert coordinator._export_reconcile_pending
            worker = coordinator._export_reconcile_task
            await coordinator._async_update_data()
            assert coordinator._export_reconcile_task is worker
            if change == "reconfigure":
                coordinator.entry.data["enphase_export_limit_entity"] = "select.replacement"
            elif change == "cancel":
                worker.cancel()
        finally:
            finish.set()
            await refresh
            if worker is not None:
                await asyncio.gather(worker, return_exceptions=True)
        stable = change in {"none", "after_completion"}
        assert coordinator._export_reconcile_pending != stable
        assert not coordinator._command_lock.locked()
        assert coordinator._export_reconcile_task is None
        if stable:
            coordinator._schedule_debounced_refresh.assert_called_once_with(
                "export_reconciled",
                debounce_seconds=0,
                force=True,
                mode=coordinator_module._RefreshMode.DEBOUNCED,
            )
            if change == "after_completion":
                coordinator.entry.data["enphase_export_limit_entity"] = "select.replacement"
            coordinator._pending_refresh_trigger = "export_reconciled"
            await coordinator._async_update_data()
            if change == "none":
                assert coordinator._export_reconcile_task is None  # No reconciliation loop.
            else:
                assert coordinator._export_reconcile_pending
                await coordinator._export_reconcile_task
        elif change == "reconfigure":
            coordinator._schedule_debounced_refresh.assert_called_once_with(
                "export_reconciliation_changed",
                debounce_seconds=0,
                force=True,
                mode=coordinator_module._RefreshMode.DEBOUNCED,
            )
        else:
            coordinator._schedule_debounced_refresh.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("release_due", [False, True])
def test_failed_export_preflight_keeps_other_device_actions_eligible(release_due):
    coordinator = _coordinator_for_runtime_services()
    coordinator._export_reconcile_pending = True
    coordinator._async_execute_plan_if_current = AsyncMock()
    plan = _plan("release")
    export = _coordinated_action(plan, "export", ActionAsset.ENPHASE_EXPORT_LIMIT, ActionKind.RESTORE_EXPORT_LIMIT)
    release = _coordinated_action(plan, "release", ActionAsset.DAIKIN, ActionKind.RELEASE_HVAC)
    ev = _coordinated_action(plan, "ev", ActionAsset.EV, ActionKind.EV_START)
    plan.actions = [export, ev, release] if release_due else [export, ev]
    coordinator._pending_plan_execution = _PlanExecution(coordinator._refresh_generation, plan, object(), {})
    asyncio.run(coordinator._async_drain_plan_execution())
    execute = coordinator._async_execute_plan_if_current
    execute.assert_awaited_once()
    assert execute.await_args.args[1].actions == ([ev, release] if release_due else [ev])


@pytest.mark.parametrize("export_change", ["pending", "superseded"])
def test_unsettled_export_projection_filters_economic_ev_starts(export_change: str) -> None:
    coordinator = _coordinator_for_runtime_services()
    coordinator._async_execute_plan_if_current = AsyncMock()
    generation = coordinator._refresh_generation
    if export_change == "pending":
        coordinator._export_reconcile_pending = True
    else:
        coordinator._refresh_generation += 1
        coordinator._export_replan_generations = (generation, coordinator._refresh_generation)
    plan = _plan("export-change")
    economic = _coordinated_action(plan, "economic", ActionAsset.EV, ActionKind.EV_SCHEDULE)
    economic.hard_constraints.append("ev_current_export_projection")
    readiness = _coordinated_action(plan, "readiness", ActionAsset.EV, ActionKind.EV_SCHEDULE)
    plan.actions = [economic, readiness]
    coordinator._pending_plan_execution = _PlanExecution(generation, plan, object(), {})

    asyncio.run(coordinator._async_drain_plan_execution())

    execute = coordinator._async_execute_plan_if_current
    execute.assert_awaited_once()
    assert execute.await_args.args[1].actions == [readiness]


@pytest.mark.parametrize("mapping_key", ["ev_charger_entity", "ev_smart_charging_entity"])
def test_ev_continuation_switch_is_visible_to_the_input_fingerprint(mapping_key: str) -> None:
    charger = "switch.charger"
    now = datetime.now(UTC)
    data = {mapping_key: charger}
    hass = FakeHass({charger: FakeState("on")})
    fingerprint = _decision_input_fingerprint(hass, data, {}, [], now=now)
    hass.states.values[charger] = FakeState("off")

    assert charger in _decision_input_groups(data).all_ids
    assert _decision_input_fingerprint(hass, data, {}, [], now=now) != fingerprint


@pytest.mark.parametrize("blocked_action", ["pending_export", "off_charger"])
def test_unavailable_actions_do_not_suppress_owned_ev_safety_stop(blocked_action: str) -> None:
    from test_executor import FakeHass as ExecutorHass
    from test_executor import FakeStore as ExecutorStore
    from test_executor import _context

    from custom_components.ha_energy_planner.executor import Executor

    async def run():
        now = datetime.now(UTC)
        hass = ExecutorHass({"binary_sensor.ev_connected": "on", "input_boolean.ev_charger": "off"})
        hass.data = {"entity_registry": SimpleNamespace(async_get=lambda _: None)}
        entry_data = {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "input_boolean.ev_charger",
            "enphase_export_limit_entity": "select.export",
        }
        owner = _coordinator_for_runtime_services(entry_data=entry_data, hass=hass)
        owner.store = ExecutorStore()
        owner.store.async_save_calendar_events = AsyncMock()
        owner.executor = Executor(owner.store, hass=hass, entry_data=entry_data, options=owner.options)
        context = _context(now)
        assert (await owner.executor.async_manual_ev_charging(True, context)).applied
        assert hass.states.values["input_boolean.ev_charger"] == "on"
        hass.states.values["binary_sensor.ev_connected"] = "off"
        context.ev_connected = False
        plan = _plan("owned-stop")
        plan.created_at = now
        if blocked_action == "off_charger":
            hass.states.values["input_boolean.ev_charger"] = "off"
            context.ev_evidence.update(start_control_off=True, measured_charging=True)
            continuation = _coordinated_action(plan, "continuation", ActionAsset.EV, ActionKind.EV_SCHEDULE)
            continuation.desired_state["charging_required_now"] = True
            continuation.hard_constraints.append("ev_control_still_on")
            release = _coordinated_action(plan, "release", ActionAsset.DAIKIN, ActionKind.RELEASE_HVAC)
            plan.actions = [continuation, release]
        else:
            owner._export_reconcile_pending = True
        owner._pending_plan_execution = _PlanExecution(owner._refresh_generation, plan, context, owner.planner_options)
        await owner._async_drain_plan_execution()
        assert hass.states.values["input_boolean.ev_charger"] == "off"
        assert owner.executor._ev_safety_stop_attempted_plan_id == plan.plan_id
        if blocked_action == "off_charger":
            assert any(outcome.asset == ActionAsset.DAIKIN for outcome in owner.store.data["outcomes"])

    asyncio.run(run())


@pytest.mark.parametrize(
    "ordering",
    [
        "completion_first",
        "release_first",
        "new_input",
        "control_disabled",
        "control_disabled_before_completion",
        "control_disabled_during_prepare",
    ],
)
def test_completed_export_reconciliation_preserves_queued_hvac_release(monkeypatch, ordering):
    async def run():
        coordinator = _coordinator_for_runtime_services(
            entry_data={"enphase_export_limit_entity": "select.export"},
            options={
                "enphase_export_limit_control_enabled": True,
                CONF_EV_CONTROL_ENABLED: True,
                CONF_PLANNER_ENABLED: True,
                CONF_DRY_RUN: False,
            },
            store_data={"production": {"armed": True}},
        )
        coordinator.hass.async_create_task = asyncio.create_task
        monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
        started, finish = asyncio.Event(), asyncio.Event()

        async def reconcile(_self, now):
            started.set()
            await finish.wait()

        monkeypatch.setattr(coordinator_module.ExportLimitControl, "reconcile", reconcile)
        worker = coordinator._admit_export_reconciliation()
        await asyncio.wait_for(started.wait(), 1)
        plan = _plan("queued-release")
        monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: plan.created_at)
        release = _coordinated_action(plan, "release", ActionAsset.DAIKIN, ActionKind.RELEASE_HVAC)
        export = _coordinated_action(plan, "export", ActionAsset.ENPHASE_EXPORT_LIMIT, ActionKind.RESTORE_EXPORT_LIMIT)
        disabled = ordering.startswith("control_disabled")
        ev_start = _coordinated_action(plan, "ev", ActionAsset.EV, ActionKind.EV_START)
        plan.actions = [export, ev_start if disabled else release]
        coordinator._pending_plan_execution = _PlanExecution(
            coordinator._refresh_generation,
            plan,
            object(),
            coordinator.planner_options,
        )
        drain = asyncio.create_task(coordinator._async_drain_plan_execution())
        await asyncio.sleep(0)
        assert not drain.done()  # Reconciliation still owns the command lock.
        if ordering == "new_input":
            coordinator._mark_replan_requested()
        if disabled and ordering != "control_disabled_during_prepare":
            # ConfigEntry options are published before the disable handler can
            # take command authority and restore the device.
            coordinator.entry.options[CONF_EV_CONTROL_ENABLED] = False
        if ordering == "control_disabled_before_completion":
            async with coordinator._planner_lock:
                finish.set()
                await asyncio.wait_for(drain, 1)
        elif ordering in {"release_first", "control_disabled_during_prepare"}:
            preparing, resume = asyncio.Event(), asyncio.Event()

            async def prepare_release():
                preparing.set()
                await resume.wait()

            coordinator._async_reconcile_vehicle_ownership = prepare_release
            async with coordinator._planner_lock:
                # Let execution take command authority while completion is
                # waiting to publish its result under the planner lock.
                finish.set()
                await asyncio.wait_for(preparing.wait(), 1)
            await asyncio.wait_for(worker, 1)
            if disabled:
                coordinator.entry.options[CONF_EV_CONTROL_ENABLED] = False
            resume.set()
        else:
            finish.set()
        await asyncio.wait_for(asyncio.gather(worker, drain), 1)
        assert not coordinator._export_reconcile_pending
        evaluated = [item.actions for item, _ in coordinator.executor.evaluated]
        assert evaluated == ([] if disabled or ordering == "new_input" else [[release]])

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["before", "queued", "inflight"])
def test_export_reconciliation_is_noncommanding_during_teardown(monkeypatch, stage):
    async def run():
        coordinator = _coordinator_for_runtime_services(
            entry_data={"enphase_export_limit_entity": "select.export"},
            options={"enphase_export_limit_control_enabled": True},
        )
        coordinator.data = _plan("shutdown")
        reconcile = AsyncMock()
        restore = AsyncMock()
        monkeypatch.setattr(coordinator_module.ExportLimitControl, "reconcile", reconcile)
        monkeypatch.setattr(coordinator_module.ExportLimitControl, "restore", restore)
        coordinator.store.data["ownership"] = {"enphase_export_limit": {"restoring": True}}
        if stage == "inflight":
            started = asyncio.Event()
            finish = asyncio.Event()

            async def in_progress(now):
                started.set()
                await finish.wait()

            reconcile.side_effect = in_progress
            coordinator.hass.async_create_task = asyncio.create_task
            coordinator._async_update_data_locked = AsyncMock(return_value=coordinator.data)
            await coordinator._async_update_data()
            await started.wait()
            task = coordinator._export_reconcile_task
            coordinator._begin_shutdown()
            shutdown = asyncio.create_task(coordinator.async_wait_for_refresh_shutdown())
            await asyncio.sleep(0)
            assert not shutdown.done()
            finish.set()
            await asyncio.wait_for(asyncio.gather(task, shutdown), 1)
            reconcile.assert_awaited_once()
        elif stage == "queued":
            await coordinator._command_lock.acquire()
            task = asyncio.create_task(coordinator._async_reconcile_export_limit())
            await asyncio.sleep(0)
            coordinator._begin_shutdown()
            coordinator._command_lock.release()
            await asyncio.wait_for(task, 1)
        else:
            coordinator._begin_shutdown()
            await coordinator._async_reconcile_export_limit()
        if stage != "inflight":
            reconcile.assert_not_awaited()
        restore.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(
    "scenario",
    [
        "main",
        "zone",
        "late_main",
        "late_zone",
        "user",
        "external",
        "out_of_bounds",
        "expired",
        "target_only",
        "auxiliary",
        "superseded",
        "zone_without_head",
    ],
)
def test_live_daikin_mode_recall_does_not_create_false_manual_override(monkeypatch, scenario):
    payload = json.loads((Path(__file__).parent / "fixtures/climate/daikin_mode_recall_oct_17_2026.json").read_text())
    issued = datetime.fromisoformat(payload["issued_at"])
    clock = [issued]
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])
    entry_data = {CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: "climate.zone"}
    coordinator = _coordinator_for_runtime_services(entry_data=entry_data)
    executor = Executor(coordinator.store, hass=coordinator.hass, entry_data=entry_data)
    coordinator.executor = executor
    pending = {"hvac_mode": "cool", "target_temperature": 19}
    executor.pending_hvac_desired_state = pending
    adapter = DaikinHVACAdapter(coordinator.hass, entry_data)
    executor._configure_pending_hvac_adapter(adapter, pending)
    command = {
        "entity_id": "climate.daikin",
        "domain": "climate",
        "service": "set_hvac_mode",
        "requested": {"hvac_mode": payload["requested_mode"]},
        "observed": {"hvac_mode": "heat", "target_temperature": 19},
        "target_bounds": {"min_temp": 7, "max_temp": 35},
        "context_id": "mode-command",
        "stage": "issued",
        "coupled_zones": {"climate.zone": {"mode": "heat", "target_temperature": 20}},
    }
    adapter._command_callback(command)
    adapter._command_callback({**command, "stage": "readback_pending"})
    clock[0] = datetime.fromisoformat(payload["feedback_at"])
    if scenario == "expired":
        clock[0] = issued + timedelta(seconds=180)
    if scenario in {"late_main", "late_zone"}:
        clock[0] = issued + timedelta(seconds=179)
    if scenario == "superseded":
        adapter._command_callback(
            {**command, "service": "set_temperature", "requested": {"temperature": 19}, "context_id": "target-command"}
        )
    entity = "climate.zone" if scenario in {"zone", "zone_without_head", "late_zone"} else "climate.daikin"
    new_attributes = {"temperature": 36 if scenario == "out_of_bounds" else payload["reported_target"]}
    old_mode = "cool" if scenario == "target_only" else payload["old_mode"]
    if scenario == "auxiliary":
        new_attributes["fan_mode"] = "high"
    event = FakeEvent(
        entity,
        old_mode,
        payload["reported_mode"],
        old_attributes={"temperature": payload["old_target"]},
        new_attributes=new_attributes,
        context_user_id="operator" if scenario == "user" else None,
        parent_context_id="other-automation" if scenario == "external" else None,
    )
    coordinator.hass.states.values["climate.daikin"] = FakeState(
        "heat" if scenario == "zone_without_head" else "cool",
        {"temperature": 24},
    )
    assert _is_planner_owned_control_feedback(
        entry_data,
        coordinator.store.data,
        event,
        clock[0],
        pending_hvac_desired_state=pending,
        feedback_commands=executor.hvac_feedback_commands,
        hass=coordinator.hass,
    ) is (scenario in {"main", "zone", "late_main", "late_zone"})


@pytest.mark.parametrize(
    "feedback_source",
    ["retry_context", "fresh_context", "explicit_user", "other_automation", "conflicting_target", "expired"],
)
def test_climate_confirmation_timeout_keeps_delayed_feedback_without_creating_manual_hold(monkeypatch, feedback_source):
    """Replay accepted 24 C feedback arriving during a mode retry after a 5 s timeout."""
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
    now = datetime(2026, 10, 15, 4, 0, 12, tzinfo=UTC)
    clock = [now]
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin"},
        store_data={
            "ownership": {
                "hvac_control": {
                    "phase": "preconditioning",
                    "main_state": {"hvac_mode": "off", "target_temperature": 19},
                }
            }
        },
    )
    executor = Executor(coordinator.store, hass=coordinator.hass, entry_data=coordinator.entry_data)
    coordinator.executor = executor
    pending = {"hvac_mode": "heat", "target_temperature": 24}
    executor.pending_hvac_desired_state = pending
    adapter = DaikinHVACAdapter(coordinator.hass, coordinator.entry_data)
    executor._configure_pending_hvac_adapter(adapter, pending)
    coordinator._async_handle_manual_hvac_change = AsyncMock()
    coordinator._schedule_debounced_refresh = Mock()
    coordinator.async_start_listeners()
    target_command = {
        "entity_id": "climate.daikin",
        "domain": "climate",
        "service": "set_temperature",
        "requested": {"temperature": 24},
        "observed": {"hvac_mode": "heat", "target_temperature": 19},
        "context_id": "target-command",
        "stage": "issued",
    }
    adapter._command_callback(target_command)
    clock[0] += timedelta(seconds=5.6)
    adapter._command_callback({**target_command, "stage": "readback_failed", "failure_category": "ConfirmationTimeout"})
    adapter._command_callback(
        {
            **target_command,
            "service": "set_hvac_mode",
            "requested": {"hvac_mode": "heat"},
            "context_id": "retry-mode-command",
            "stage": "issued",
        }
    )
    clock[0] += timedelta(seconds=0.6)
    if feedback_source == "expired":
        clock[0] = now + timedelta(minutes=3)
    event = FakeEvent(
        "climate.daikin",
        "heat",
        "heat",
        old_attributes={"temperature": 19},
        new_attributes={"temperature": 23 if feedback_source == "conflicting_target" else 24},
        context_id="retry-mode-command" if feedback_source == "retry_context" else "device-feedback",
        context_user_id="operator" if feedback_source == "explicit_user" else None,
        parent_context_id="other-automation" if feedback_source == "other_automation" else None,
    )
    callbacks[0](event)
    if feedback_source in {"retry_context", "fresh_context"}:
        coordinator._async_handle_manual_hvac_change.assert_not_called()
        assert not pending.get("manual_override_requested")
        assert coordinator.store.data["ownership"]["hvac_control"]["main_state"]["target_temperature"] == 19
        coordinator._schedule_debounced_refresh.assert_not_called()
    else:
        coordinator._async_handle_manual_hvac_change.assert_called_once_with(
            "daikin_state_changed",
            preserve_main_state=True,
        )
        assert executor.hvac_feedback_commands == []


@pytest.mark.parametrize("retirement", ["service_failed", "cancelled", "superseded"])
def test_timed_out_climate_expectation_still_retires_on_failure_cancellation_or_new_target(monkeypatch, retirement):
    """Retaining a timed-out readback must not authorize obsolete targets."""
    now = datetime(2026, 10, 15, 4, tzinfo=UTC)
    clock = [now]
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])
    coordinator = _coordinator_for_runtime_services(entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin"})
    executor = Executor(coordinator.store)
    pending = {"hvac_mode": "heat", "target_temperature": 24}
    adapter = DaikinHVACAdapter(coordinator.hass, coordinator.entry_data)
    executor._configure_pending_hvac_adapter(adapter, pending)
    command = {
        "entity_id": "climate.daikin",
        "domain": "climate",
        "service": "set_temperature",
        "requested": {"temperature": 24},
        "observed": {"hvac_mode": "heat", "target_temperature": 19},
        "context_id": "target-command",
        "stage": "issued",
    }
    adapter._command_callback(command)
    deadline = executor.hvac_feedback_commands[0]["deadline"]
    clock[0] += timedelta(seconds=6)
    adapter._command_callback({**command, "stage": "readback_failed", "failure_category": "ConfirmationTimeout"})
    assert executor.hvac_feedback_commands[0]["deadline"] == deadline
    if retirement == "superseded":
        adapter._command_callback({**command, "context_id": "replacement", "requested": {"temperature": 21}})
    else:
        adapter._command_callback(
            {
                **command,
                "stage": "service_failed",
                "failure_category": "CancelledError" if retirement == "cancelled" else "RuntimeError",
            }
        )
    event = FakeEvent(
        "climate.daikin",
        "heat",
        "heat",
        old_attributes={"temperature": 19},
        new_attributes={"temperature": 24},
    )
    assert not _is_planner_owned_control_feedback(
        coordinator.entry_data,
        coordinator.store.data,
        event,
        clock[0],
        pending_hvac_desired_state=pending,
        feedback_commands=executor.hvac_feedback_commands,
    )
    assert all(item["context_id"] != "target-command" for item in executor.hvac_feedback_commands)


@pytest.mark.parametrize(
    "scenario",
    [
        "delayed_clamp",
        "user",
        "external_parent",
        "wrong_target",
        "auxiliary",
        "mode",
        "state_only",
        "range_target",
        "expired",
        "unconfirmed",
        "readback_failed",
        "superseded",
        "cancelled",
        "direct_head",
        "repeated_confirmation",
        "no_op_refresh",
        "absolute_cap",
        "late_confirmation",
        "assumed_head",
        "assumed_zone",
    ],
)
def test_confirmed_head_command_retains_only_delayed_zone_clamp(monkeypatch, scenario):
    """Replay the source-timed 121.4 s clamp through the executor and listener."""
    from pathlib import Path

    payload = json.loads((Path(__file__).parent / "fixtures/hvac/delayed_zone_clamp.json").read_text())
    issued = datetime.fromisoformat(payload["issued_at"])
    confirmed = datetime.fromisoformat(payload["confirmed_at"])
    clock = [issued]
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: ["climate.zone"]},
        store_data={
            "ownership": {
                "hvac_control": {
                    "phase": "preconditioning",
                    "main_state": {"hvac_mode": "off", "target_temperature": 19},
                }
            }
        },
    )
    executor = Executor(coordinator.store, hass=coordinator.hass, entry_data=coordinator.entry_data)
    coordinator.executor = executor
    pending = {"hvac_mode": "heat", "target_temperature": payload["head_target"]}
    adapter = DaikinHVACAdapter(coordinator.hass, coordinator.entry_data)
    executor._configure_pending_hvac_adapter(adapter, pending)
    command = {
        "entity_id": "climate.daikin",
        "domain": "climate",
        "service": "set_temperature",
        "requested": {"temperature": payload["head_target"]},
        "observed": {"hvac_mode": "heat", "target_temperature": payload["head_before"]},
        "context_id": "head-target",
        "stage": "issued",
    }
    adapter._command_callback(command)
    clock[0] = confirmed if scenario != "absolute_cap" else issued + timedelta(seconds=100)
    if scenario == "late_confirmation":
        clock[0] = issued + timedelta(minutes=2)
    if scenario != "unconfirmed":
        adapter._command_callback(
            {
                **command,
                "stage": "readback_failed" if scenario == "readback_failed" else "confirmed",
            }
        )
    executor.pending_hvac_desired_state = None
    coordinator._async_handle_manual_hvac_change = AsyncMock()
    coordinator._schedule_debounced_refresh = Mock()
    coordinator.async_start_listeners()
    if scenario == "superseded":
        clock[0] = issued + timedelta(seconds=70)
        adapter._command_callback({**command, "context_id": "new-target", "requested": {"temperature": 21}})
    elif scenario == "cancelled":
        adapter._command_callback({**command, "stage": "service_failed", "failure_category": "CancelledError"})
    elif scenario == "repeated_confirmation":
        clock[0] = confirmed + timedelta(seconds=60)
        adapter._command_callback({**command, "stage": "confirmed"})
    elif scenario == "no_op_refresh":
        clock[0] = issued + timedelta(seconds=121)
        executor._configure_pending_hvac_adapter(DaikinHVACAdapter(coordinator.hass, coordinator.entry_data), pending)
    clock[0] = datetime.fromisoformat(payload["feedback_at"])
    if scenario in {"expired", "repeated_confirmation"}:
        clock[0] = confirmed + timedelta(seconds=150)
    elif scenario == "absolute_cap":
        clock[0] = issued + timedelta(minutes=3)
    entity = "climate.daikin" if scenario == "direct_head" else "climate.zone"
    event = FakeEvent(
        entity,
        "off" if scenario == "state_only" else "heat",
        "off" if scenario == "mode" else "heat",
        old_attributes={"temperature": 19 if scenario == "direct_head" else payload["zone_before"]},
        new_attributes={
            "temperature": payload["head_target"]
            if scenario == "direct_head"
            else 23
            if scenario == "wrong_target"
            else 20
            if scenario == "state_only"
            else payload["zone_after"],
            **({"fan_mode": "high"} if scenario == "auxiliary" else {}),
            **({"target_temp_low": 19} if scenario == "range_target" else {}),
        },
        context_id="zone-feedback",
        context_user_id="operator" if scenario == "user" else None,
        parent_context_id="external-command" if scenario == "external_parent" else None,
    )
    states = {
        "climate.daikin": FakeState("heat", {"temperature": payload["head_target"]}),
        entity: FakeState(event.data["new_state"].state, dict(event.data["new_state"].attributes)),
    }
    if scenario in {"assumed_head", "assumed_zone"}:
        states["climate.daikin" if scenario == "assumed_head" else entity].attributes["assumed_state"] = True
    coordinator.hass.states = SimpleNamespace(get=states.get)
    callbacks[0](event)
    if scenario in {"delayed_clamp", "no_op_refresh", "late_confirmation"}:
        coordinator._async_handle_manual_hvac_change.assert_not_called()
        coordinator._schedule_debounced_refresh.assert_not_called()
        assert coordinator.store.data["ownership"]["hvac_control"]["main_state"]["target_temperature"] == 19
    else:
        coordinator._async_handle_manual_hvac_change.assert_called_once_with(
            "daikin_state_changed" if scenario == "direct_head" else "climate_zone_changed",
            **(
                {"preserve_main_state": True}
                if scenario == "direct_head"
                else {"preserve_zone_entity_id": "climate.zone"}
            ),
        )


@pytest.mark.parametrize(("head_target", "old_zone_target"), [(17, 21), (21, 17)])
@pytest.mark.parametrize("elapsed", [60, 121.408])
@pytest.mark.parametrize(
    "scenario",
    [
        "clamp",
        "sibling_write",
        "user",
        "external_parent",
        "wrong_target",
        "uncaptured_target",
        "actuator_on",
        "actuator_assumed",
        "unpaired",
        "wrong_mode",
        "newer_alias_write",
        "failed_actuator_write",
        "failed_head_write",
        "activation_then_failed_alias_write",
        "activation_parent",
        "stale_head",
        "unconfirmed",
        "expired",
        "reload",
        "reload_stale_head",
        "reload_legacy",
        "reload_legacy_stale_head",
        "reload_legacy_unphased",
        "reload_legacy_unphased_stale_head",
    ],
)
def test_delayed_paused_cooling_zone_clamp_preserves_owned_preconditioning(
    monkeypatch,
    head_target,
    old_zone_target,
    elapsed,
    scenario,
):
    issued = datetime(2026, 10, 16, 4, tzinfo=UTC)
    clock = [issued]
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
    pair = {"switch.paused": "climate.paused", "switch.active": "climate.active"}
    coordinator = _coordinator_for_runtime_services(
        entry_data={
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: [*pair, *pair.values()],
            **(
                {}
                if scenario == "unpaired"
                else {
                    "hvac_zone_control": {
                        "pairs": pair,
                        "safe_open_sets": [[*pair], ["switch.active"], ["switch.paused"]],
                    }
                }
            ),
        },
        store_data={
            "ownership": {
                "hvac_control": {
                    "phase": "preconditioning",
                    "main_state": {
                        "hvac_mode": "off",
                        "target_temperature": 19,
                    },
                }
            }
        },
    )
    executor = Executor(coordinator.store, hass=coordinator.hass, entry_data=coordinator.entry_data)
    coordinator.executor = executor
    adapter = DaikinHVACAdapter(coordinator.hass, coordinator.entry_data)
    executor._configure_pending_hvac_adapter(adapter, {"hvac_mode": "cool", "phase": "preconditioning"})
    command = {
        "entity_id": "climate.daikin",
        "domain": "climate",
        "service": "set_temperature",
        "requested": {"temperature": head_target},
        "main_mode": "heat" if scenario == "wrong_mode" else "cool",
        "observed": {"hvac_mode": "cool", "target_temperature": 19},
        "coupled_zones": {
            "climate.paused": {
                "mode": "off",
                "target_temperature": 19 if scenario == "uncaptured_target" else old_zone_target,
            }
        },
        "context_id": "shared-head-target",
        "stage": "issued",
    }
    if scenario in {"activation_then_failed_alias_write", "activation_parent"}:
        activation = {
            **command,
            "service": "set_hvac_mode",
            "requested": {"hvac_mode": "cool"},
            "context_id": "activation",
        }
        clock[0] = issued - timedelta(seconds=5)
        adapter._command_callback(activation)
        clock[0] = issued - timedelta(seconds=3)
        adapter._command_callback({**activation, "stage": "confirmed"})
    clock[0] = issued
    reloading = scenario.startswith("reload")
    if reloading:
        command.update(issued_at=issued.isoformat(), deadline=(issued + timedelta(seconds=180)).isoformat())
        asyncio.run(adapter._async_save_confirmation(command))
    adapter._command_callback(command)
    clock[0] = issued + timedelta(seconds=2)
    if reloading:
        ownership = json.loads(json.dumps(coordinator.store.data["ownership"]))
        durable = ownership["hvac_control"]["command_confirmation"]
        if scenario.startswith("reload_legacy"):
            durable.pop("phase", None)
        else:
            assert durable["phase"] == "preconditioning"
        unphased = scenario.startswith("reload_legacy_unphased")
        if unphased:
            ownership["hvac_control"].pop("phase")
        coordinator.store.data["ownership"] = ownership
        executor = Executor(coordinator.store, hass=coordinator.hass, entry_data=coordinator.entry_data)
        coordinator.executor = executor
        assert executor.hvac_feedback_commands[0]["phase"] == (None if unphased else "preconditioning")
    elif scenario != "unconfirmed":
        adapter._command_callback({**command, "stage": "confirmed"})
    later_writes = {
        "sibling_write": ("climate.active", "set_temperature"),
        "newer_alias_write": ("climate.paused", "set_temperature"),
        "activation_then_failed_alias_write": ("climate.paused", "set_temperature"),
        "failed_actuator_write": ("switch.paused", "turn_on"),
        "failed_head_write": ("climate.daikin", "set_hvac_mode"),
    }
    if scenario in later_writes:
        entity, service = later_writes[scenario]
        later = {**command, "entity_id": entity, "service": service, "context_id": "later-command"}
        if service == "set_hvac_mode":
            later["requested"] = {"hvac_mode": "heat"}
        clock[0] = issued + timedelta(seconds=10)
        adapter._command_callback(later)
        if scenario.startswith("failed_") or scenario == "activation_then_failed_alias_write":
            adapter._command_callback({**later, "stage": "service_failed"})
    executor.pending_hvac_desired_state = None
    coordinator._async_handle_manual_hvac_change = AsyncMock()
    coordinator._schedule_debounced_refresh = Mock()
    coordinator.async_start_listeners()
    clock[0] = issued + timedelta(seconds=152 if scenario == "expired" else elapsed)
    event = FakeEvent(
        "climate.paused",
        "off",
        "off",
        old_attributes={"temperature": old_zone_target},
        new_attributes={"temperature": 20 if scenario == "wrong_target" else 19},
        context_id="zone-feedback",
        context_user_id="operator" if scenario == "user" else None,
        parent_context_id={"external_parent": "external-command", "activation_parent": "activation"}.get(scenario),
    )
    states = {
        "climate.daikin": FakeState("cool", {"temperature": 19 if scenario.endswith("stale_head") else head_target}),
        "climate.paused": FakeState("off", dict(event.data["new_state"].attributes)),
        "switch.paused": FakeState(
            "on" if scenario == "actuator_on" else "off",
            {
                "assumed_state": scenario == "actuator_assumed",
            },
        ),
    }
    coordinator.hass.states = SimpleNamespace(get=states.get)
    callbacks[0](event)
    match_before_confirmation = scenario in {"unconfirmed", "reload", "reload_legacy", "reload_legacy_unphased"}
    if scenario in {"clamp", "sibling_write"} or (match_before_confirmation and elapsed == 60):
        coordinator._async_handle_manual_hvac_change.assert_not_called()
        assert coordinator.store.data["ownership"]["hvac_control"]["main_state"]["target_temperature"] == 19
    else:
        coordinator._async_handle_manual_hvac_change.assert_called_once_with(
            "climate_zone_changed",
            preserve_zone_entity_id="climate.paused",
        )


@pytest.mark.parametrize(
    "scenario",
    [
        "jitter",
        "downward",
        "lost_target",
        "unavailable",
        "unavailable_retained",
        "unknown_before_issue",
        "baseline_recovery",
        "unavailable_clamped",
        "unavailable_conflict",
        "early_loss",
        "combined",
        "split",
        "target_first",
        "target_first_missing",
        "target_first_no_activation",
        "target_first_conflict",
        "target_first_wrong_mode",
        "target_first_user",
        "target_first_expired",
        "activation_parent",
        "head_activation_parent",
        "current_activation_parent",
        "unrelated_activation_parent",
        "head_activation",
        "switch_activation",
        "activation_failed",
        "activation_unconfirmed",
        "activation_superseded",
        "no_activation",
        "wrong_recovery",
        "no_previous",
        "head_changed",
        "head_missing",
        "head_mode_changed",
        "stale_event",
        "measurement_update",
        "current_user",
        "current_parent",
        "head_user",
        "user",
        "external_parent",
        "auxiliary",
        "range",
        "missing_expired",
        "missing_off",
        "unknown_target",
        "unconfirmed",
        "no_live_state",
    ],
)
def test_confirmed_zone_settling_requires_captured_and_current_evidence(monkeypatch, scenario):
    """Recover missing/split feedback only with exact targets and actual command evidence."""
    now = datetime(2026, 10, 16, 4, tzinfo=UTC)
    clock = [now]
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
    head_target, previous = (20, 24) if scenario == "downward" else (24, 20)
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: ["climate.zone"]},
        store_data={
            "ownership": {
                "hvac_control": {
                    "phase": "preconditioning",
                    "main_state": {"hvac_mode": "off", "target_temperature": 19},
                    "zone_states": {"climate.zone": {"target_temperature": previous}}
                    if scenario == "baseline_recovery"
                    else {},
                }
            }
        },
    )
    if scenario == "switch_activation":
        coordinator.entry_data[CONF_CLIMATE_ZONES] = ["climate.zone", "switch.zone"]
    executor = Executor(coordinator.store, hass=coordinator.hass, entry_data=coordinator.entry_data)
    coordinator.executor = executor
    adapter = DaikinHVACAdapter(coordinator.hass, coordinator.entry_data)
    pending = {"hvac_mode": "heat", "target_temperature": head_target}
    executor._configure_pending_hvac_adapter(adapter, pending)
    callback = adapter._command_callback
    target_first = scenario.startswith("target_first")
    activation = {
        "entity_id": "climate.daikin"
        if scenario in {"head_activation", "head_activation_parent"} or target_first
        else "climate.other"
        if scenario == "unrelated_activation_parent"
        else "switch.zone"
        if scenario == "switch_activation"
        else "climate.zone",
        "service": "turn_on"
        if target_first
        or scenario
        in {
            "head_activation",
            "head_activation_parent",
            "switch_activation",
        }
        else "set_hvac_mode",
        "requested": {}
        if target_first
        or scenario
        in {
            "head_activation",
            "head_activation_parent",
            "switch_activation",
        }
        else {"hvac_mode": "heat"},
        "context_id": "activation",
        "observed": {"hvac_mode": "off"},
        "stage": "issued",
    }
    activation_scenarios = {
        "combined",
        "split",
        "target_first",
        "activation_parent",
        "head_activation_parent",
        "current_activation_parent",
        "unrelated_activation_parent",
        "head_activation",
        "switch_activation",
        "activation_failed",
        "activation_unconfirmed",
        "activation_superseded",
    }
    if target_first and scenario != "target_first_no_activation":
        activation_scenarios.add(scenario)
    snapshot_mode = "off" if target_first or scenario in activation_scenarios or scenario == "no_activation" else "heat"
    if scenario in activation_scenarios:
        callback(activation)
    command = {
        "entity_id": "climate.daikin",
        "service": "set_temperature",
        "context_id": "target",
        "stage": "issued",
        "requested": {"temperature": head_target},
        "observed": {"hvac_mode": "heat"},
        "coupled_zones": {"climate.zone": {"mode": snapshot_mode, "target_temperature": previous}},
    }
    if scenario in {"unknown_before_issue", "baseline_recovery", "no_previous"}:
        command["coupled_zones"]["climate.zone"]["target_temperature"] = None
    callback(command)
    clock[0] += timedelta(seconds=2)
    if scenario != "unconfirmed":
        callback({**command, "stage": "confirmed"})
    if scenario in activation_scenarios - {"activation_unconfirmed"}:
        callback({**activation, "stage": "confirmed", "observed": {"hvac_mode": "heat"}})
    if scenario == "activation_failed":
        callback({**activation, "stage": "service_failed"})
    if scenario == "activation_superseded":
        callback({**activation, "context_id": "replacement", "requested": {"hvac_mode": "cool"}})
    coordinator._async_handle_manual_hvac_change = AsyncMock()
    coordinator._schedule_debounced_refresh = Mock()
    coordinator.async_start_listeners()
    states = {"climate.daikin": FakeState("heat", {"temperature": head_target})}
    coordinator.hass.states = SimpleNamespace(get=states.get)
    clock[0] = now + timedelta(seconds=5 if scenario == "early_loss" else 125)

    def emit(old_mode, new_mode, old_target, new_target, **kwargs):
        event = FakeEvent(
            "climate.zone",
            old_mode,
            new_mode,
            old_attributes={"temperature": old_target},
            new_attributes={"temperature": new_target},
            **kwargs,
        )
        states["climate.zone"] = event.data["new_state"]
        callbacks[0](event)

    if scenario in {"lost_target", "unavailable", "unavailable_retained", "unavailable_clamped", "early_loss"}:
        emit(
            "heat",
            "heat" if scenario in {"lost_target", "early_loss"} else "unavailable",
            previous,
            previous if scenario == "unavailable_retained" else 22 if scenario == "unavailable_clamped" else None,
        )
        coordinator._async_handle_manual_hvac_change.assert_not_called()
        assert executor.hvac_feedback_commands
    if scenario == "split":
        emit("off", "heat", previous, previous)
        coordinator._async_handle_manual_hvac_change.assert_not_called()
    if scenario in {"target_first", "target_first_missing"}:
        emit("off", "off", previous, None if scenario == "target_first_missing" else 22)
        coordinator._async_handle_manual_hvac_change.assert_not_called()
    if scenario == "head_changed":
        states["climate.daikin"].attributes["temperature"] = 23
    elif scenario == "head_mode_changed":
        states["climate.daikin"].state = "cool"
    elif scenario == "head_missing":
        states.pop("climate.daikin")
    elif scenario in {"missing_expired", "target_first_expired"}:
        clock[0] = now + timedelta(seconds=152)
    old_mode = "off" if scenario in activation_scenarios - {"split"} or scenario == "no_activation" else "heat"
    old_target = previous
    if scenario in {
        "lost_target",
        "unavailable",
        "unknown_before_issue",
        "baseline_recovery",
        "no_previous",
        "early_loss",
        "target_first_missing",
    }:
        old_target = None
    if scenario in {"unavailable", "unavailable_retained", "unavailable_clamped", "unknown_before_issue"}:
        old_mode = "unavailable"
    new_mode, new_target = "heat", 23 if scenario == "wrong_recovery" else 22
    if scenario in {"unavailable_clamped", "target_first"}:
        old_target = 22
    if scenario == "unavailable_conflict":
        new_mode, new_target = "unavailable", 23
    if target_first and scenario not in {"target_first", "target_first_missing"}:
        old_mode, new_mode = "off", "cool" if scenario == "target_first_wrong_mode" else "off"
        if scenario == "target_first_conflict":
            new_target = 23
    if scenario in {"missing_expired", "missing_off", "unknown_target"}:
        new_mode = "off" if scenario == "missing_off" else "heat"
        new_target = None if scenario != "unknown_target" else "unknown"
    event = FakeEvent(
        "climate.zone",
        old_mode,
        new_mode,
        old_attributes={"temperature": old_target},
        new_attributes={
            "temperature": new_target,
            **({"fan_mode": "high"} if scenario == "auxiliary" else {}),
            **({"target_temp_low": 20} if scenario == "range" else {}),
        },
        context_user_id="operator" if scenario in {"user", "target_first_user"} else None,
        parent_context_id="external"
        if scenario == "external_parent"
        else "activation"
        if scenario in {"activation_parent", "head_activation_parent", "unrelated_activation_parent"}
        else None,
    )
    states["climate.zone"] = event.data["new_state"]
    if scenario in {"stale_event", "measurement_update", "current_user", "current_parent"}:
        states["climate.zone"] = SimpleNamespace(
            state="heat",
            attributes={"temperature": 23 if scenario == "stale_event" else 22, "current_temperature": 21.5},
            context=SimpleNamespace(
                user_id="operator" if scenario == "current_user" else None,
                parent_id="external" if scenario == "current_parent" else None,
            ),
        )
    if scenario == "current_activation_parent":
        states["climate.zone"] = SimpleNamespace(
            state="heat",
            attributes={"temperature": 22},
            context=SimpleNamespace(user_id=None, parent_id="activation"),
        )
    if scenario == "head_user":
        states["climate.daikin"] = SimpleNamespace(
            state="heat",
            attributes={"temperature": head_target},
            context=SimpleNamespace(user_id="operator", parent_id=None),
        )
    if scenario == "no_live_state":
        assert not coordinator_module._matches_climate_transaction(
            coordinator.entry_data,
            executor.hvac_feedback_commands,
            event,
            clock[0],
        )
        return
    callbacks[0](event)
    accepted = {
        "jitter",
        "downward",
        "lost_target",
        "unavailable",
        "unavailable_retained",
        "baseline_recovery",
        "combined",
        "split",
        "target_first",
        "target_first_missing",
        "activation_parent",
        "head_activation_parent",
        "current_activation_parent",
        "unavailable_clamped",
        "early_loss",
        "head_activation",
        "switch_activation",
        "measurement_update",
    }
    if scenario in {"unknown_before_issue", "unavailable_conflict"}:
        # An unattributed gap is neither manual intent nor proof of a command.
        assert not coordinator_module._matches_climate_transaction(
            coordinator.entry_data,
            executor.hvac_feedback_commands,
            event,
            clock[0],
            coordinator.hass,
        )
        coordinator._async_handle_manual_hvac_change.assert_not_called()
        coordinator._schedule_debounced_refresh.assert_called_with(
            "hvac_availability",
            debounce_seconds=0,
            force=True,
        )
        assert coordinator.store.data["ownership"]["hvac_control"]["main_state"]["target_temperature"] == 19
    elif scenario in accepted:
        coordinator._async_handle_manual_hvac_change.assert_not_called()
        assert coordinator.store.data["ownership"]["hvac_control"]["main_state"]["target_temperature"] == 19
    else:
        coordinator._async_handle_manual_hvac_change.assert_called_once_with(
            "climate_zone_changed",
            preserve_zone_entity_id="climate.zone",
        )


@pytest.mark.parametrize(
    "scenario",
    [
        "zone_off",
        "switch_off",
        "zone_mode_off",
        "zone_mode_cool",
        "unconfirmed_off",
        "failed_off",
        "other_transaction_off",
        "other_transaction_switch_off",
        "other_transaction_mode",
        "head_reactivation",
        "other_zone_off",
        "unconfirmed_zone_reactivation",
        "confirmed_zone_reactivation",
        "unconfirmed_head_reactivation",
        "head_reactivation_after_new_transaction",
        "failed_on",
        "history_bounded",
    ],
)
def test_newer_mode_intent_retires_retained_zone_activation(monkeypatch, scenario):
    """A saved-off zone restored after the head cannot inherit its old activation."""
    now = datetime(2026, 10, 16, 4, tzinfo=UTC)
    clock = [now]
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
    coordinator = _coordinator_for_runtime_services(
        entry_data={
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["climate.zone", "switch.zone", "climate.other"],
        },
        store_data={
            "ownership": {
                "hvac_control": {
                    "phase": "restoration",
                    "main_state": {
                        "hvac_mode": "heat",
                        "target_temperature": 24,
                    },
                }
            }
        },
    )
    executor = Executor(coordinator.store, hass=coordinator.hass, entry_data=coordinator.entry_data)
    coordinator.executor = executor
    adapter = DaikinHVACAdapter(coordinator.hass, coordinator.entry_data)
    executor._configure_pending_hvac_adapter(adapter, {"restore_main": {"hvac_mode": "heat"}})
    callback = adapter._command_callback

    def mode_command(entity, service, context_id, requested=None, *, confirmed=True):
        record = {
            "entity_id": entity,
            "service": service,
            "context_id": context_id,
            "stage": "issued",
            "requested": requested or {},
            "observed": {"hvac_mode": "off"},
        }
        callback(record)
        if confirmed:
            callback(
                {
                    **record,
                    "stage": "confirmed",
                    "observed": {
                        "hvac_mode": "off" if service == "turn_off" else (requested or {}).get("hvac_mode", "heat"),
                    },
                }
            )
        return record

    mode_command("climate.daikin", "turn_on", "head-on")
    mode_command("climate.zone", "set_hvac_mode", "zone-on", {"hvac_mode": "heat"})
    command = {
        "entity_id": "climate.daikin",
        "service": "set_temperature",
        "context_id": "target",
        "stage": "issued",
        "requested": {"temperature": 24},
        "observed": {"hvac_mode": "heat"},
        "coupled_zones": {"climate.zone": {"mode": "off", "target_temperature": 20}},
    }
    callback(command)
    clock[0] += timedelta(seconds=2)
    callback({**command, "stage": "confirmed"})
    if scenario.startswith("other_transaction"):
        adapter = DaikinHVACAdapter(coordinator.hass, coordinator.entry_data)
        executor._configure_pending_hvac_adapter(adapter, {"restore_main": {"hvac_mode": "heat"}})
        callback = adapter._command_callback
    # Equal timestamps deliberately exercise issued order when a later head-on
    # follows zone-off in the same transaction.
    entity = (
        "switch.zone" if "switch" in scenario else ("climate.other" if scenario == "other_zone_off" else "climate.zone")
    )
    requested = {
        "hvac_mode": "cool"
        if scenario == "zone_mode_cool"
        else "heat"
        if scenario == "other_transaction_mode"
        else "off"
    }
    off = mode_command(
        entity,
        "set_hvac_mode" if "mode" in scenario else "turn_off",
        "later-mode",
        requested if "mode" in scenario else None,
        confirmed=scenario not in {"unconfirmed_off", "failed_off"},
    )
    if scenario == "failed_off":
        callback({**off, "stage": "service_failed"})
    if scenario == "failed_on":
        failed = mode_command("climate.zone", "set_hvac_mode", "zone-on-failed", {"hvac_mode": "heat"}, confirmed=False)
        callback({**failed, "stage": "service_failed"})
    if scenario == "history_bounded":
        for index in range(35):
            mode_command("climate.other", "set_hvac_mode", f"other-mode-{index}", {"hvac_mode": "heat"})
        targets = [item for item in executor.hvac_feedback_commands if item["service"] == "set_temperature"]
        assert len(targets[0]["mode_commands"]) == 30
    if scenario in {"head_reactivation", "unconfirmed_head_reactivation", "head_reactivation_after_new_transaction"}:
        if scenario == "head_reactivation_after_new_transaction":
            adapter = DaikinHVACAdapter(coordinator.hass, coordinator.entry_data)
            executor._configure_pending_hvac_adapter(adapter, {"restore_main": {"hvac_mode": "heat"}})
            callback = adapter._command_callback
        mode_command(
            "climate.daikin", "turn_on", "head-on-again", confirmed=scenario != "unconfirmed_head_reactivation"
        )
    if scenario in {"unconfirmed_zone_reactivation", "confirmed_zone_reactivation"}:
        mode_command(
            "climate.zone",
            "set_hvac_mode",
            "zone-on-again",
            {"hvac_mode": "heat"},
            confirmed=scenario == "confirmed_zone_reactivation",
        )
    executor.pending_hvac_desired_state = None
    coordinator._async_handle_manual_hvac_change = AsyncMock()
    coordinator._schedule_debounced_refresh = Mock()
    coordinator.async_start_listeners()
    clock[0] = now + timedelta(seconds=125)
    event = FakeEvent(
        "climate.zone", "off", "heat", old_attributes={"temperature": 20}, new_attributes={"temperature": 22}
    )
    coordinator.hass.states = SimpleNamespace(
        get=lambda entity_id: event.data["new_state"]
        if entity_id == "climate.zone"
        else FakeState("heat", {"temperature": 24})
    )
    callbacks[0](event)
    if scenario in {"head_reactivation", "other_zone_off", "confirmed_zone_reactivation"}:
        coordinator._async_handle_manual_hvac_change.assert_not_called()
    else:
        coordinator._async_handle_manual_hvac_change.assert_called_once_with(
            "climate_zone_changed",
            preserve_zone_entity_id="climate.zone",
        )
        assert not executor.hvac_feedback_commands


@pytest.mark.parametrize(
    "scenario",
    [
        "increase",
        "stale",
        "lower",
        "persist_failure",
        "stopped_while_queued",
        "shutdown_before_report",
        "shutdown_while_queued",
        "shutdown_during_persist",
        "burst",
        "increase_during_persist",
        "increase_during_refresh",
        "shutdown_during_refresh",
        "sustained_persistence",
    ],
)
def test_ev_capacity_listener_persists_and_replans_below_material_threshold(monkeypatch, scenario):
    """A small physical increase can cross a hard limit and must bypass the percentage debounce."""

    async def run():
        callbacks = []
        monkeypatch.setattr(
            coordinator_module,
            "async_track_state_change_event",
            lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
        )
        monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
        now = datetime(2026, 10, 15, 4, tzinfo=UTC)
        monkeypatch.setattr(dt_util, "utcnow", lambda: now)
        coordinator = _coordinator_for_runtime_services(
            entry_data={"ev_power_entity": "sensor.ev_power"},
            options={"ev_charge_rate_kw": 7, "grid_import_limit_kw": 14.05, "material_change_threshold_percent": 5},
        )
        coordinator._listener_tasks = set()
        coordinator.hass.async_create_task = asyncio.create_task
        state = SimpleNamespace(
            state="6900" if scenario == "lower" else "7100",
            attributes={
                "unit_of_measurement": "W",
                "sampled_at_utc": (now - timedelta(minutes=11) if scenario == "stale" else now).isoformat(),
            },
            last_updated=now,
            last_reported=now,
        )
        coordinator.hass.states = SimpleNamespace(get=lambda entity: state if entity == "sensor.ev_power" else None)
        executor = Executor(
            coordinator.store,
            hass=coordinator.hass,
            entry_data=coordinator.entry_data,
            options=coordinator.options,
            entry_id=coordinator.entry.entry_id,
        )
        coordinator.executor = executor
        reservations = executor._ev_grid_reservations()
        reservations[executor.entry_id] = {"load_kw": 7, "limit_kw": 14.05}
        saved = []
        refresh_started = asyncio.Event()
        latest_saved = asyncio.Event()
        overlap_observed = False
        while_refreshing = scenario in {"increase_during_refresh", "shutdown_during_refresh"}
        while_persisting = scenario in {"increase_during_persist", "sustained_persistence"}

        def report_power(watts: int) -> None:
            old = state.state
            state.state = str(watts)
            event = FakeEvent("sensor.ev_power", old, state.state, old_attributes=dict(state.attributes))
            event.data["new_state"] = state
            callbacks[0](event)

        async def save(reservation):
            nonlocal overlap_observed
            assert coordinator._command_lock.locked()
            assert not coordinator._planner_lock.locked()
            saved.append(dict(reservation))
            if scenario == "persist_failure":
                raise OSError("transient reservation save failure")
            coordinator.store.data["ev_grid_reservation"] = dict(reservation)
            if while_persisting and len(saved) == 1:
                await asyncio.sleep(0)
                report_power(7200)
                assert len(coordinator._listener_tasks) == 1
            if len(saved) == 2:
                if scenario == "sustained_persistence":
                    await asyncio.wait_for(refresh_started.wait(), timeout=3)
                    overlap_observed = True
                latest_saved.set()
            if scenario == "shutdown_during_persist":
                coordinator._tearing_down = True

        coordinator.store.async_save_ev_grid_reservation = save
        issues = []
        context = SimpleNamespace(
            slots=[
                SimpleNamespace(
                    baseline_load_forecast_kw=7,
                    baseline_load_forecast_upper_kw=7,
                    projected_ev_load_kw=7,
                    projected_hvac_load_kw=0,
                    pv_forecast_kw=0,
                    pv_forecast_lower_kw=0,
                )
            ]
        )

        async def refresh():
            nonlocal overlap_observed
            assert saved
            issues.append(executor._ev_reservation_safety_issue(context))
            if scenario == "sustained_persistence":
                refresh_started.set()
            else:
                assert not coordinator._command_lock.locked()
            if while_refreshing and len(issues) == 1:
                report_power(7200)
                await asyncio.wait_for(latest_saved.wait(), timeout=3)
                overlap_observed = True
                if scenario == "shutdown_during_refresh":
                    coordinator._tearing_down = True
                    return
                raise RuntimeError("transient coordinator refresh request failure")

        coordinator.async_request_refresh = refresh
        coordinator._schedule_debounced_refresh = Mock()
        coordinator.async_start_listeners()
        event = FakeEvent("sensor.ev_power", "7000", state.state, old_attributes=dict(state.attributes))
        event.data["new_state"] = state
        assert not _is_material_state_change(event, coordinator.options)
        await coordinator._command_lock.acquire()
        generation = coordinator._refresh_generation
        if scenario == "shutdown_before_report":
            coordinator._tearing_down = True
        callbacks[0](event)
        ignored = scenario in {"stale", "lower", "shutdown_before_report"}
        increases = int(not ignored)
        if scenario == "burst":
            for watts in range(7101, 7221):
                report_power(watts)
            increases += 120
            assert len(coordinator._listener_tasks) == 1
        assert coordinator._refresh_generation == generation + increases
        await asyncio.sleep(0)
        assert saved == []
        if scenario == "stopped_while_queued":
            executor._release_ev_grid_reservation()
        elif scenario == "shutdown_while_queued":
            coordinator._tearing_down = True
        coordinator._command_lock.release()
        while coordinator._listener_tasks:
            await asyncio.gather(*coordinator._listener_tasks)
        during_worker = while_persisting or while_refreshing
        assert coordinator._refresh_generation == generation + increases + int(during_worker)
        coordinator._schedule_debounced_refresh.assert_not_called()
        if ignored:
            assert saved == []
            assert issues == []
        elif scenario == "stopped_while_queued":
            assert saved == [{"active": False}]
            assert issues == [None]
        elif scenario == "burst" or during_worker:
            expected = [7.22] if scenario == "burst" else [7.1, 7.2]
            assert [record["load_kw"] for record in saved] == pytest.approx(expected)
            refreshes = 2 if scenario in {"increase_during_refresh", "sustained_persistence"} else 1
            assert issues == ["grid_import_limit_exceeded"] * refreshes
            if while_refreshing or scenario == "sustained_persistence":
                assert overlap_observed
            assert not coordinator._listener_tasks
        else:
            assert saved[0]["load_kw"] == pytest.approx(7.1)
            assert saved[0]["active"] is True
            if scenario in {"shutdown_during_persist", "shutdown_while_queued"}:
                assert issues == []
            else:
                assert coordinator._force_next_refresh is True
                assert issues == ["grid_import_limit_exceeded"]

    asyncio.run(run())


@pytest.mark.parametrize("missing_previous", [False, True])
@pytest.mark.parametrize("scenario", ["valid", "user", "external_parent", "wrong_target", "expired", "new_off"])
def test_review_pending_feedback_survives_json_reload_with_activation_proof(monkeypatch, missing_previous, scenario):
    from custom_components.ha_energy_planner.models import to_jsonable

    async def run():
        issued = datetime(2026, 10, 17, tzinfo=UTC)
        clock = [issued]
        monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])
        entry = {CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: ["climate.zone"]}
        coordinator = _coordinator_for_runtime_services(
            entry_data=entry,
            store_data={
                "ownership": {
                    "hvac_control": {
                        "main_state": {"hvac_mode": "off"},
                        "zone_states": {"climate.zone": {"target_temperature": 20}},
                    }
                }
            },
        )
        executor = Executor(coordinator.store, hass=coordinator.hass, entry_data=entry)
        adapter = DaikinHVACAdapter(coordinator.hass, entry)
        pending = {"hvac_mode": "heat", "target_temperature": 24}
        executor._configure_pending_hvac_adapter(adapter, pending)
        activation = {
            "entity_id": "climate.daikin",
            "domain": "climate",
            "service": "turn_on",
            "requested": {},
            "observed": {"hvac_mode": "off"},
            "context_id": "activation",
            "stage": "issued",
        }
        adapter._command_callback(activation)
        clock[0] += timedelta(seconds=0.2)
        adapter._command_callback({**activation, "stage": "confirmed", "observed": {"hvac_mode": "heat"}})
        clock[0] = issued + timedelta(seconds=1)
        command = {
            "entity_id": "climate.daikin",
            "domain": "climate",
            "service": "set_temperature",
            "context_id": "target",
            "requested": {"temperature": 24},
            "observed": {"hvac_mode": "heat"},
            "coupled_zones": {"climate.zone": {"mode": "off", "target_temperature": None if missing_previous else 20}},
            "issued_at": clock[0].isoformat(),
            "deadline": (issued + timedelta(seconds=181)).isoformat(),
        }
        await adapter._async_save_confirmation(command)
        adapter._command_callback({**command, "stage": "issued"})
        coordinator.store.data["ownership"] = json.loads(json.dumps(to_jsonable(coordinator.store.data["ownership"])))
        clock[0] = issued + timedelta(seconds=125)
        confirmed = {**command, "stage": "confirmed", "observed": {"hvac_mode": "heat", "target_temperature": 24}}
        adapter._command_callback(confirmed)

        def event_for(*, user=None, parent="activation", target=22):
            return FakeEvent(
                "climate.zone",
                "off",
                "heat",
                old_attributes={
                    "temperature": None if missing_previous else 20,
                },
                new_attributes={"temperature": target},
                context_user_id=user,
                parent_context_id=parent,
            )

        event = event_for()
        states = {"climate.daikin": FakeState("heat", {"temperature": 24}), "climate.zone": event.data["new_state"]}
        coordinator.hass.states = SimpleNamespace(get=states.get)
        assert _is_planner_owned_control_feedback(
            entry,
            coordinator.store.data,
            event,
            clock[0],
            feedback_commands=executor.hvac_feedback_commands,
            hass=coordinator.hass,
        )
        restarted = Executor(coordinator.store, hass=coordinator.hass, entry_data=entry)
        restored_activation = restarted.hvac_feedback_commands[0]["mode_commands"][0]
        assert restored_activation["confirmed_at"] == issued + timedelta(seconds=0.2)
        assert isinstance(
            coordinator.store.data["ownership"]["hvac_control"]["command_confirmation"]["mode_commands"][0][
                "confirmed_at"
            ],
            str,
        )
        recovery = DaikinHVACAdapter(coordinator.hass, entry)
        restarted._configure_pending_hvac_adapter(recovery, {"restore_main": {"hvac_mode": "off"}})
        recovery._command_callback(confirmed)
        if scenario == "user":
            event = event_for(user="operator")
        elif scenario == "external_parent":
            event = event_for(parent="other-automation")
        elif scenario == "wrong_target":
            event = event_for(target=23)
        elif scenario == "expired":
            clock[0] = issued + timedelta(seconds=181)
        elif scenario == "new_off":
            recovery._command_callback({**activation, "context_id": "off", "service": "turn_off"})
        states["climate.zone"] = event.data["new_state"]
        assert _is_planner_owned_control_feedback(
            entry,
            coordinator.store.data,
            event,
            clock[0],
            feedback_commands=restarted.hvac_feedback_commands,
            hass=coordinator.hass,
        ) is (scenario == "valid")

    asyncio.run(run())


def test_head_target_feedback_uses_current_restoration_stage():
    entry_data = {CONF_DAIKIN_CLIMATE: "climate.daikin"}
    coordinator = _coordinator_for_runtime_services(
        entry_data=entry_data,
        store_data={"ownership": {"hvac_control": {"main_state": {"hvac_mode": "off"}}}},
    )
    executor = Executor(coordinator.store, hass=coordinator.hass, entry_data=entry_data)
    adapter = DaikinHVACAdapter(coordinator.hass, entry_data)
    executor._configure_pending_hvac_adapter(adapter, {"restore_main": {"hvac_mode": "off"}})
    adapter._set_pending_main_restore({"hvac_mode": "cool", "target_temperature": 24})
    command = {
        "entity_id": "climate.daikin",
        "domain": "climate",
        "service": "set_temperature",
        "context_id": "restoring-cooling-target",
        "stage": "issued",
        "requested": {"temperature": 24},
    }
    asyncio.run(adapter._async_save_confirmation(command))
    adapter._command_callback(command)
    durable = coordinator.store.data["ownership"]["hvac_control"]["command_confirmation"]
    feedback = executor.hvac_feedback_commands[-1]
    assert durable["transaction_id"] == feedback["transaction_id"]
    assert durable["phase"] == feedback["phase"] == "restoration"
    assert durable["requested_hvac_mode"] == feedback["requested_hvac_mode"] == "cool"


@pytest.mark.parametrize(
    "key,value",
    [
        ("hvac_precondition_lead_minutes", 120),
        ("hvac_precondition_lead_minutes", 240),
        ("hvac_precondition_max_lead_minutes", 240),
        ("precondition_resume_lead_minutes", 210),
        ("hvac_thermal_learning_enabled", False),
        ("hvac_precondition_min_price_delta", 0.15),
        ("hvac_suppression_min_price_delta", 0.15),
        ("hvac_precondition_while_away", True),
        ("hvac_precondition_configured_zones_only", True),
        ("ev_low_price_threshold", 0.12),
        ("ev_low_price_charging_enabled", True),
        ("priority_weights", "ev_readiness,comfort,cost,battery_reserve,solar_self_consumption,carbon"),
    ],
)
def test_policy_edits_preserve_export_ownership_and_pending_confirmation(key, value):
    export = {
        "baseline": {"watts": None},
        "expected": {"watts": 0},
        "pending": {"action_id": "existing", "sent_at": 123},
    }
    coordinator = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False, "hvac_precondition_max_lead_minutes": 360},
        store_data={"production": {"armed": True}, "ownership": {"enphase_export_limit": export}},
    )
    coordinator.entry.options = {**coordinator.entry.options, key: value}
    asyncio.run(coordinator.async_handle_options_update())
    assert coordinator.store.data["ownership"]["enphase_export_limit"] == export
    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.executor.device_restores == []
    assert coordinator.executor.restored == []
    assert coordinator.refresh_requested == int(key != "precondition_resume_lead_minutes")


@pytest.mark.parametrize("has_listener", [True, False])
def test_zone_feedback_mapping_change_releases_only_hvac_and_refreshes_sensor_listener(has_listener):
    coordinator = _coordinator_for_runtime_services(
        entry_data={"hvac_zone_mappings": {"climate.room": {"temperature": "sensor.new"}}},
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False},
        store_data={"production": {"armed": True}, "ownership": {"enphase_export_limit": {"baseline": {"watts": 0}}}},
    )
    coordinator._last_zone_settings = {"hvac_zone_mappings": {"climate.room": {"temperature": "sensor.old"}}}
    refreshed = []
    if has_listener:
        coordinator._refresh_input_subscription = lambda: refreshed.append(True)
    coordinator.forced_areas = ("hvac",)
    asyncio.run(coordinator.async_handle_zone_mapping_update())
    assert not coordinator.forced_areas
    asyncio.run(coordinator.async_handle_zone_mapping_update())
    assert coordinator.executor.hvac_releases == ["hvac_configuration_changed"]
    assert coordinator.executor.restored == []
    assert coordinator.executor.device_restores == []
    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.store.data["ownership"]["enphase_export_limit"]["baseline"]["watts"] == 0
    assert refreshed == ([True] if has_listener else [])


@pytest.mark.parametrize("feedback_available", [True, False])
def test_zone_mapping_refresh_rebinds_new_sensor_and_matching_production_evidence(monkeypatch, feedback_available):
    old = {"climate.room": {"temperature": "sensor.old"}}
    coordinator = _coordinator_for_runtime_services(
        entry_data={"hvac_zone_mappings": old, "enphase_export_limit_entity": "select.export"},
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False},
        store_data={"production": {"armed": True}},
    )
    coordinator.hass.bus = SimpleNamespace(async_listen=lambda *_: lambda: None)
    monkeypatch.setattr(
        coordinator_module,
        "export_limit_feedback_entity_id",
        lambda *_: "sensor.export_feedback" if feedback_available else None,
    )
    coordinator._last_zone_settings = {"hvac_zone_mappings": old}
    coordinator.store.data["production"]["dry_run_evidence_fingerprint"] = production_evidence_fingerprint(
        coordinator.entry_data, coordinator.options
    )
    tracked = []
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *_: lambda: None)
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entities, callback: tracked.append(list(entities)) or (lambda: None),
    )
    coordinator.async_start_listeners()
    coordinator.entry.data["hvac_zone_mappings"] = {"climate.room": {"temperature": "sensor.new"}}
    asyncio.run(coordinator.async_handle_zone_mapping_update())
    assert "sensor.new" in tracked[-1] and "sensor.old" not in tracked[-1]
    assert ("sensor.export_feedback" in tracked[-1]) is feedback_available
    assert coordinator.store.data["production"]["dry_run_evidence_fingerprint"] == production_evidence_fingerprint(
        coordinator.entry_data, coordinator.options
    )


@pytest.mark.parametrize("entity", ["climate.daikin", "climate.zone", "switch.zone"])
@pytest.mark.parametrize("missing", [None, "unknown", "unavailable", "assumed"])
@pytest.mark.parametrize("lifecycle", ["released", "owned", "pending", "restoring"])
@pytest.mark.parametrize("startup", [False, True])
@pytest.mark.parametrize("override_active", [False, True])
def test_hvac_availability_sequence_preserves_manual_and_recovery_state(
    monkeypatch,
    entity,
    missing,
    lifecycle,
    startup,
    override_active,
):
    """The sanitized 28 October outage must not become an operator command."""
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)

    async def run():
        baseline = {"hvac_mode": "off", "target_temperature": 19}
        ownership = (
            {}
            if lifecycle == "released"
            else {
                "hvac_control": {
                    "phase": "restoring" if lifecycle == "restoring" else "preconditioning",
                    "main_state": baseline,
                    "zone_states": {entity: {"target_temperature": 20}},
                    "pending_command": {"service": "set_temperature", "requested": {"temperature": 23}},
                }
            }
        )
        coordinator = _coordinator_for_runtime_services(
            entry_data={
                CONF_DAIKIN_CLIMATE: "climate.daikin",
                CONF_CLIMATE_ZONES: ["climate.zone", "switch.zone"],
                CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.override",
                CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.guard",
            },
            hass=FakeHass({"input_boolean.guard": "off", "input_boolean.override": "off"}),
            store_data={"ownership": ownership},
        )
        coordinator.hass.is_running = not startup
        pending = (
            {
                "restore_main": baseline,
                "restore_zones": {entity: "off"},
                "uncertain_command": {"service": "set_temperature"},
            }
            if lifecycle
            in {
                "pending",
                "restoring",
            }
            else None
        )
        coordinator.executor.pending_hvac_desired_state = pending
        commands = [
            {
                "entity_id": "climate.daikin",
                "service": "set_temperature",
                "requested": {"temperature": 23},
                "context_id": "planner-command",
                "issued_at": dt_util.utcnow() - timedelta(seconds=5),
                "deadline": dt_util.utcnow() + timedelta(minutes=2),
            }
        ]
        coordinator.executor.hvac_feedback_commands = deepcopy(commands)
        existing = Override("manual_hvac", "service", dt_util.utcnow() + timedelta(minutes=30), "earlier_user")
        original_overrides = [existing] if override_active else []
        coordinator.overrides = list(original_overrides)
        original_ownership, original_pending = deepcopy(ownership), deepcopy(pending)
        coordinator.store.record_climate_event = Mock()
        coordinator._schedule_debounced_refresh = Mock()
        tasks = []
        coordinator._async_create_listener_task = lambda coroutine: tasks.append(asyncio.create_task(coroutine))
        coordinator.async_start_listeners()
        valid = "on" if entity.startswith("switch.") else "off"
        attrs = {} if entity.startswith("switch.") else {"temperature": 23}
        loss = FakeEvent(entity, valid, missing, old_attributes=attrs)
        # Recovered settings may differ from before the gap. No continuous
        # observation exists to attribute that difference to an operator.
        recovery = FakeEvent(entity, missing, "off" if entity.startswith("switch.") else "heat", new_attributes=attrs)
        if missing is None:
            loss.data["new_state"] = None
            recovery.data["old_state"] = None
        elif missing == "assumed":
            assumed = FakeState(valid, {**attrs, "assumed_state": True})
            loss.data["new_state"] = assumed
            recovery.data["old_state"] = assumed
        for event in (loss, recovery):
            coordinator.hass.states.values[entity] = event.data["new_state"]
            callbacks[0](event)
            if tasks:
                await asyncio.gather(*tasks)
            assert coordinator.overrides == original_overrides
            assert coordinator.store.data["ownership"] == original_ownership
            assert coordinator.executor.pending_hvac_desired_state == original_pending
            assert not coordinator.hass.services.calls
            assert not coordinator.executor.hvac_releases
            assert coordinator.executor.pending_hvac_manual_overrides == 0
            assert coordinator.executor.pending_hvac_manual_zone_overrides == []
            assert coordinator.executor.hvac_feedback_commands == commands
            if event is loss and entity == "climate.daikin":
                action = _coordinated_action(_plan("outage"), "acquire", ActionAsset.DAIKIN, ActionKind.SET_HVAC)
                action.desired_state = {"hvac_mode": "heat", "target_temperature": 23}
                result = await DaikinHVACAdapter(coordinator.hass, coordinator.entry_data).async_execute(action)
                assert not result.applied
                assert result.reason == "daikin_climate_unavailable"
                assert coordinator.hass.services.calls == []
        assert coordinator._schedule_debounced_refresh.call_count == 2
        assert [call.args[0]["stage"] for call in coordinator.store.record_climate_event.call_args_list] == [
            "availability_feedback",
            "availability_feedback",
        ]

    asyncio.run(run())


@pytest.mark.parametrize("entity", ["climate.daikin", "climate.zone", "switch.zone"])
@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("attribution", [None, "user", "parent"])
def test_hvac_availability_is_not_manual_in_any_classifier(entity, recovery, attribution):
    """Availability alone grants no manual intent, even with a context."""
    valid = "on" if entity.startswith("switch.") else "heat"
    event = FakeEvent(
        entity,
        "unavailable" if recovery else valid,
        valid if recovery else "unknown",
        old_attributes={} if recovery else {"temperature": 21},
        new_attributes={"temperature": 21} if recovery else {},
        context_user_id="user" if attribution == "user" else None,
        parent_context_id="external" if attribution == "parent" else None,
    )
    entry = {CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: ["climate.zone", "switch.zone"]}
    store = {"ownership": {"hvac_control": {"phase": "preconditioning"}}}
    assert not _is_manual_hvac_change(FakeHass(), entry, store, event, dt_util.utcnow())
    assert not _is_manual_hvac_zone_change(FakeHass(), entry, store, event)
    assert not _is_pending_main_hvac_manual_change(entry, event, {"target_temperature": 23})
    assert _pending_zone_hvac_manual_change_entity_id(entry, event, {"target_temperature": 23}) is None
    assert not coordinator_module._is_explicit_startup_hvac_change(event)


@pytest.mark.parametrize("entity", ["climate.daikin", "climate.zone"])
@pytest.mark.parametrize("attribution", [None, "user", "state_user", "parent"])
@pytest.mark.parametrize(
    "attribute,old_value,new_value",
    [
        ("temperature", 21, 23),
        ("fan_mode", "low", "high"),
        ("temperature", 21, "unknown"),
        ("temperature", 21, float("nan")),
    ],
)
def test_explicit_concrete_controls_remain_manual_during_hvac_outage(
    entity,
    attribution,
    attribute,
    old_value,
    new_value,
):
    event = FakeEvent(
        entity,
        "heat",
        "unavailable",
        old_attributes={attribute: old_value},
        new_attributes={attribute: new_value},
        context_user_id="operator" if attribution == "user" else None,
        parent_context_id="service" if attribution == "parent" else None,
    )
    if attribution == "state_user":
        event.data["new_state"] = SimpleNamespace(
            state="unavailable",
            attributes={attribute: new_value},
            context=SimpleNamespace(user_id="operator"),
        )
    entry = {CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: ["climate.zone"]}
    store = {"ownership": {"hvac_control": {"phase": "preconditioning"}}}
    expected = attribution is not None and (attribute == "fan_mode" or new_value == 23)
    assert _is_manual_hvac_change(FakeHass(), entry, store, event, dt_util.utcnow()) == (
        expected and entity == "climate.daikin"
    )
    assert _is_manual_hvac_zone_change(FakeHass(), entry, store, event) == (expected and entity == "climate.zone")
    assert _is_pending_main_hvac_manual_change(entry, event, {"target_temperature": 20}) == (
        expected and entity == "climate.daikin"
    )
    assert _pending_zone_hvac_manual_change_entity_id(entry, event, {"target_temperature": 20}) == (
        entity if expected and entity == "climate.zone" else None
    )


def test_sanitized_hvac_outage_replay_keeps_later_control_change_authoritative(monkeypatch):
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
    fixture = json.loads((Path(__file__).parent / "fixtures/climate_feedback/unavailable_recovery.json").read_text())

    async def run():
        coordinator = _coordinator_for_runtime_services(
            entry_data={
                CONF_DAIKIN_CLIMATE: "climate.daikin",
                CONF_CLIMATE_ZONES: [
                    "climate.zone_main",
                    "climate.zone_other",
                    "switch.zone_main",
                    "switch.zone_other",
                ],
                CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.override",
                CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.guard",
            },
            hass=FakeHass({"input_boolean.override": "off", "input_boolean.guard": "off"}),
            store_data={"ownership": {}},
        )
        coordinator._schedule_debounced_refresh = Mock()
        coordinator.store.record_climate_event = Mock()
        tasks = []
        coordinator._async_create_listener_task = lambda coroutine: tasks.append(asyncio.create_task(coroutine))
        coordinator.async_start_listeners()
        for row in fixture["events"]:
            now = datetime.fromisoformat(f"{fixture['date']}T{row['at']}+11:00").astimezone(UTC)
            monkeypatch.setattr(dt_util, "utcnow", lambda now=now: now)
            callbacks[0](
                FakeEvent(
                    row["entity"],
                    row["old"],
                    row["new"],
                    old_attributes={"temperature": row["old_target"]} if "old_target" in row else {},
                    new_attributes={"temperature": row["target"]} if "target" in row else {},
                )
            )
            if tasks:
                await asyncio.gather(*tasks)
            assert len(coordinator.overrides) == int(row.get("manual", False))
            assert len(coordinator.hass.services.calls) == int(row.get("manual", False))
            if not row.get("manual"):
                assert coordinator.store.data["ownership"] == {}
                assert not coordinator.executor.hvac_releases
        assert coordinator.hass.services.calls[0][:3] == (
            "input_boolean",
            "turn_on",
            {"entity_id": "input_boolean.override"},
        )
        assert coordinator.executor.hvac_releases == ["daikin_state_changed"]
        stages = [call.args[0]["stage"] for call in coordinator.store.record_climate_event.call_args_list]
        assert stages == ["availability_feedback"] * 10 + ["unmatched_feedback"]

    asyncio.run(run())


@pytest.mark.parametrize("control", ["helper", "service", "head_target", "zone_target"])
@pytest.mark.parametrize("startup", [False, True])
def test_explicit_override_during_hvac_outage_still_releases_control(monkeypatch, control, startup):
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)

    async def run():
        coordinator = _coordinator_for_runtime_services(
            entry_data={
                CONF_DAIKIN_CLIMATE: "climate.daikin",
                CONF_CLIMATE_ZONES: ["climate.zone"],
                CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.override",
            },
            hass=FakeHass({"input_boolean.override": "off", "climate.daikin": "unavailable"}),
            store_data={"ownership": {"hvac_control": {"phase": "preconditioning"}}},
        )
        coordinator.hass.is_running = not startup
        coordinator.executor.pending_hvac_desired_state = {"target_temperature": 20}
        coordinator._schedule_debounced_refresh = Mock()
        tasks = []
        coordinator._async_create_listener_task = lambda coroutine: tasks.append(asyncio.create_task(coroutine))
        coordinator.async_start_listeners()
        callbacks[0](FakeEvent("climate.daikin", "heat", "unavailable", old_attributes={"temperature": 21}))
        assert not coordinator.overrides and not tasks
        if control == "service":
            await coordinator.async_set_manual_hvac_override(30, "operator_request")
        else:
            event = (
                FakeEvent("input_boolean.override", "off", "on")
                if control == "helper"
                else FakeEvent(
                    "climate.daikin" if control == "head_target" else "climate.zone",
                    "unavailable",
                    "unavailable",
                    old_attributes={"temperature": 21},
                    new_attributes={"temperature": 23},
                    context_user_id="operator",
                )
            )
            callbacks[0](event)
            if control in {"head_target", "zone_target"}:
                assert coordinator.executor.pending_hvac_manual_overrides == int(control == "head_target")
                assert coordinator.executor.pending_hvac_manual_zone_overrides == (
                    ["climate.zone"] if control == "zone_target" else []
                )
            await asyncio.gather(*tasks)
        assert len(coordinator.overrides) == 1
        assert len(coordinator.executor.hvac_releases) == 1
        assert len(coordinator.hass.services.calls) == int(control != "helper")

    asyncio.run(run())


@pytest.mark.parametrize("entity", ["climate.daikin", "climate.zone"])
@pytest.mark.parametrize(
    "recovery",
    [
        "provider",
        "same_user",
        "fresh_user",
        "first_concrete_change",
        "intermediate_optimistic_change",
        "already_optimistic_at_reload",
        "inherited_user",
        "outage_manual_off",
        "removed_manual_off",
        "outage_missing_setpoint",
        "outage_retained_setpoint",
        "outage_sparse_assumed_setpoint",
    ],
)
def test_optimistic_user_intent_supersedes_pending_work_once(monkeypatch, entity, recovery):
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)

    async def run():
        coordinator = _coordinator_for_runtime_services(
            entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: ["climate.zone"]},
            hass=FakeHass({entity: "heat"}),
            store_data={"ownership": {"hvac_control": {"phase": "preconditioning"}}},
        )
        coordinator.hass.is_running = True
        coordinator.executor.pending_hvac_desired_state = {"target_temperature": 23}
        coordinator._schedule_debounced_refresh = Mock()
        tasks = []

        def schedule(coroutine):
            task = asyncio.create_task(coroutine)
            tasks.append(task)
            return task

        coordinator._async_create_listener_task = schedule
        coordinator.async_start_listeners()
        intermediate = recovery in {"intermediate_optimistic_change", "already_optimistic_at_reload"}
        first_event_is_availability = recovery == "first_concrete_change" or intermediate
        inherited_or_unchanged = recovery in {"inherited_user", "outage_retained_setpoint"}
        has_optimistic_intent = not first_event_is_availability and not inherited_or_unchanged
        manual_off = recovery in {"outage_manual_off", "removed_manual_off"}
        sparse_setpoint = recovery == "outage_sparse_assumed_setpoint"
        outage = (
            manual_off
            or sparse_setpoint
            or recovery
            in {
                "inherited_user",
                "outage_missing_setpoint",
                "outage_retained_setpoint",
            }
        )
        if outage:
            loss = FakeEvent(
                entity,
                "heat",
                "unavailable",
                old_attributes={"temperature": 21},
                new_attributes={"temperature": 21},
                context_id="provider",
            )
            loss.data["old_state"] = SimpleNamespace(
                state="heat",
                attributes={"temperature": 21},
                context=SimpleNamespace(
                    id="fresh-user" if recovery == "inherited_user" else "previous-user", user_id="operator"
                ),
            )
            if recovery == "removed_manual_off":
                loss.data["new_state"] = None
            elif recovery == "outage_missing_setpoint" or sparse_setpoint:
                loss.data["new_state"].attributes = {}
            elif recovery == "outage_retained_setpoint":
                loss.data["new_state"].attributes = {"temperature": 23}
            callbacks[0](loss)
            if sparse_setpoint:
                loss = FakeEvent(
                    entity,
                    "unavailable",
                    "heat",
                    new_attributes={"assumed_state": True},
                    context_id="another-provider-poll",
                )
                callbacks[0](loss)
            assert not tasks and not coordinator.overrides
        optimistic_mode = "off" if manual_off else "heat"
        optimistic = {
            "temperature": 21 if first_event_is_availability or manual_off else 23,
            "assumed_state": True,
        }
        old_attributes = {"temperature": 21}
        if recovery == "already_optimistic_at_reload":
            old_attributes.update(assumed_state=True, vendor_sequence=1)
        first_optimistic = FakeEvent(
            entity,
            "unavailable" if outage else "heat",
            optimistic_mode,
            old_attributes=old_attributes,
            new_attributes=optimistic,
            context_id="fresh-user",
            context_user_id="operator",
        )
        if outage:
            first_optimistic.data["old_state"] = loss.data["new_state"]
        callbacks[0](first_optimistic)
        assert coordinator._automatic_hvac_command_allowed() is not has_optimistic_intent
        assert coordinator.executor.pending_hvac_manual_overrides == int(
            has_optimistic_intent and entity == "climate.daikin"
        )
        assert coordinator.executor.pending_hvac_manual_zone_overrides == (
            [entity] if has_optimistic_intent and entity == "climate.zone" else []
        )
        if manual_off:
            await asyncio.gather(*tasks)
            assert len(coordinator.overrides) == len(coordinator.executor.hvac_releases) == 1
            override = deepcopy(coordinator.overrides)
        coordinator._schedule_debounced_refresh.reset_mock()
        callbacks[0](
            FakeEvent(
                entity,
                optimistic_mode,
                optimistic_mode,
                old_attributes=optimistic,
                new_attributes={**optimistic, "vendor_sequence": 2},
                context_id="provider-poll",
            )
        )
        coordinator._schedule_debounced_refresh.assert_not_called()
        if intermediate:
            changed = {**optimistic, "temperature": 23}
            event = FakeEvent(
                entity,
                "heat",
                "heat",
                old_attributes=optimistic,
                new_attributes=changed,
                context_id="fresh-user",
                context_user_id="operator",
            )
            event.data["old_state"] = SimpleNamespace(
                state="heat", attributes=optimistic, context=first_optimistic.context
            )
            callbacks[0](event)
            optimistic = changed
            assert coordinator.executor.pending_hvac_manual_overrides == int(entity == "climate.daikin")
            assert coordinator.executor.pending_hvac_manual_zone_overrides == (
                [entity] if entity == "climate.zone" else []
            )
        provider_recovery = recovery == "provider" or outage and recovery != "inherited_user"
        callbacks[0](
            FakeEvent(
                entity,
                optimistic_mode,
                optimistic_mode,
                old_attributes=optimistic,
                new_attributes={"temperature": 21 if manual_off else 24 if recovery == "fresh_user" else 23},
                context_id="provider"
                if provider_recovery
                else "different-user-command"
                if recovery == "fresh_user"
                else "fresh-user",
                context_user_id=None if provider_recovery else "operator",
            )
        )
        await asyncio.gather(*tasks)
        assert coordinator._automatic_hvac_command_allowed()
        expected = 2 if recovery == "fresh_user" else int(not inherited_or_unchanged)
        assert len(coordinator.executor.hvac_releases) == expected
        assert len(coordinator.overrides) == bool(expected)
        if manual_off:
            assert coordinator.overrides == override
            assert coordinator.executor.pending_hvac_manual_overrides == int(entity == "climate.daikin")
            assert coordinator.executor.pending_hvac_manual_zone_overrides == (
                [entity] if entity == "climate.zone" else []
            )

    asyncio.run(run())


@pytest.mark.parametrize(
    "transition",
    [
        "head",
        "zone",
        "save_failed",
        "retry",
        "service",
        "overlapping",
        "during_ev_restore",
        "stale_guard_no_baseline",
        "first_refresh_restore",
        "transient_override",
        "resume_after_failed_override",
    ],
)
def test_shutdown_persists_queued_manual_hvac_handoff_before_restoration(monkeypatch, transition):
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)

    async def run():
        head, zone = "climate.daikin", "climate.zone"
        entity = zone if transition == "zone" else head
        coordinator = _coordinator_for_runtime_services(
            entry_data={CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone]},
            store_data={
                "ownership": {
                    "hvac_control": {
                        "phase": "preconditioning",
                        "main_state": {"hvac_mode": "heat"},
                        "zone_states": {zone: {"hvac_mode": "heat"}},
                    }
                }
            },
        )
        coordinator.hass.is_running = True
        coordinator.hass.async_create_task = asyncio.create_task
        coordinator._listener_tasks = set()
        coordinator._schedule_debounced_refresh = Mock()
        executor = Executor(coordinator.store, hass=coordinator.hass, entry_data=coordinator.entry_data)
        coordinator.executor = executor
        coordinator.store.async_add_outcome = AsyncMock()
        executor.hvac_restore_guard = lambda: not coordinator.hvac_handoff_unresolved
        executor._async_notify_restore = AsyncMock()
        if transition in {"transient_override", "resume_after_failed_override"}:
            save_overrides = coordinator.store.async_save_overrides
            failures = 2 if transition == "resume_after_failed_override" else 1

            async def save_after_retry(overrides):
                if coordinator.store.async_save_overrides.await_count <= failures:
                    raise HomeAssistantError("temporary save failure")
                await save_overrides(overrides)

            coordinator.store.async_save_overrides = AsyncMock(side_effect=save_after_retry)
            coordinator.hass.states.values[zone] = FakeState("heat", {"temperature": 21})
        if transition in {"save_failed", "retry"}:
            persist_supersessions = executor.async_persist_hvac_manual_supersessions

            async def save_supersessions(main, zones):
                if transition == "save_failed" or executor.async_persist_hvac_manual_supersessions.await_count <= 2:
                    raise HomeAssistantError("save")
                await persist_supersessions(main, zones)

            executor.async_persist_hvac_manual_supersessions = AsyncMock(side_effect=save_supersessions)
        if transition != "first_refresh_restore":
            coordinator.async_start_listeners()

        def manual_off(target, attributes, assumed):
            callbacks[0](FakeEvent(target, "heat", "unavailable", old_attributes=attributes))
            callbacks[0](
                FakeEvent(
                    target,
                    "unavailable",
                    "off",
                    new_attributes=assumed,
                    context_id=f"manual-off-{target}",
                    context_user_id="operator",
                )
            )
            callbacks[0](FakeEvent(target, "off", "off", old_attributes=assumed, new_attributes=attributes))
            coordinator.hass.states.values[target] = FakeState("off", attributes)

        if transition == "stale_guard_no_baseline":
            coordinator._hvac_handoff_failed = True
            coordinator.store.data["ownership"] = {}
            outcome = await coordinator.async_restore_safe_state("entry_unload", refresh=False)
            assert outcome.result == OutcomeResult.RESTORED
            return
        if transition in {"during_ev_restore", "first_refresh_restore"}:

            async def restore_ev(*args, **kwargs):
                manual_off(head, {"temperature": 21}, {"temperature": 21, "assumed_state": True})
                return EVCommandResult(True, "ev_restored", {}, {})

            coordinator.store.data["ownership"]["ev_smart_charging_state"] = {"switch.ev": "off"}
            coordinator.hass.states.values[zone] = FakeState("heat", {"temperature": 21})
            monkeypatch.setattr(EVChargerAdapter, "async_restore", restore_ev)

            async def assert_guarded_restore(_instance):
                outcome = await coordinator.async_restore_safe_state("manual_restore", refresh=False)
                assert outcome.result == OutcomeResult.FAILED
                assert "ev_smart_charging_state" not in coordinator.store.data["ownership"]

            if transition == "first_refresh_restore":
                monkeypatch.setattr(
                    coordinator_module.DataUpdateCoordinator, "async_config_entry_first_refresh", assert_guarded_restore
                )
                await coordinator.async_config_entry_first_refresh()
            else:
                await assert_guarded_restore(coordinator)
            await coordinator.async_wait_for_plan_execution()
            assert not any(call[0] == "climate" for call in coordinator.hass.services.calls)
            assert len(coordinator.overrides) == 1
            return

        async with coordinator._command_lock:
            attributes = {"temperature": 21}
            assumed = {**attributes, "assumed_state": True}
            if transition == "service":
                coordinator._async_create_listener_task(coordinator.async_set_manual_hvac_override(30, "service"))
            else:
                for target in (zone, head) if transition == "overlapping" else (entity,):
                    manual_off(target, attributes, assumed)
                assert not coordinator._automatic_hvac_command_allowed()
            assert len(coordinator._listener_tasks) == (2 if transition == "overlapping" else 1)
            await asyncio.sleep(0)
            if transition not in {"overlapping", "transient_override", "resume_after_failed_override"}:
                coordinator._begin_shutdown()

        await coordinator.async_wait_for_plan_execution()
        if transition == "overlapping":
            assert "hvac_control" not in coordinator.store.data["ownership"]
            assert not any(call[0] == "climate" for call in coordinator.hass.services.calls)
            assert coordinator.store.async_add_outcome.await_count == 2
            return
        if transition == "transient_override":
            assert coordinator.store.async_save_overrides.await_count == 2
            assert coordinator._automatic_hvac_command_allowed()
            assert len(coordinator.overrides) == coordinator.store.async_add_outcome.await_count == 1
            return
        if transition == "resume_after_failed_override":
            assert coordinator.hvac_handoff_unresolved
            assert "main_state" in coordinator.store.data["ownership"]["hvac_control"]
            await coordinator.async_resume_climate_planning()
            assert coordinator._automatic_hvac_command_allowed()
            assert "main_state" not in coordinator.store.data["ownership"]["hvac_control"]
            assert not coordinator.overrides
            assert not coordinator.hass.services.calls
            return
        await coordinator.async_wait_for_refresh_shutdown()
        control = coordinator.store.data["ownership"]["hvac_control"]
        if transition in {"head", "zone", "retry"}:
            assert ("main_state" in control) is (transition == "zone")
            assert (zone in control["zone_states"]) is (transition != "zone")
            assert len(coordinator.overrides) == 1
            assert coordinator.store.data["overrides"] == coordinator.overrides
        else:
            assert "main_state" in control and zone in control["zone_states"]
            assert len(coordinator.overrides) == (0 if transition == "service" else 1)
        assert not coordinator.hass.services.calls
        assert coordinator.refresh_requested == 0
        if transition == "save_failed":
            assert executor.async_persist_hvac_manual_supersessions.await_count == 4
            outcome = await coordinator.async_restore_safe_state("entry_unload", refresh=False)
            assert outcome.result == OutcomeResult.FAILED
            assert "manual_hvac_handoff_pending" in outcome.reason
            scoped = await executor.async_restore_device_control("daikin", "configuration_changed")
            assert scoped.result == OutcomeResult.FAILED
            release = await executor.async_release_hvac_control("hvac_configuration_changed")
            assert release.result == OutcomeResult.FAILED
            assert not coordinator.hass.services.calls

    asyncio.run(run())


@pytest.mark.parametrize("entity", ["climate.daikin", "climate.zone"])
@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize(
    "later_report",
    [
        "assumed_off",
        "unavailable_edit",
        "inherited_edit",
        "post_recovery_echo",
        "post_recovery_inherited_echo",
        "post_recovery_twice_inherited_echo",
        "post_recovery_observed_echo",
        "loss_context_echo",
        "loss_context_observed",
        "later_sentinel_echo",
        "later_sentinel_edit",
        "linked_sentinel_edit",
        "linked_unavailable_edit",
        "post_recovery_linked_inherited_echo",
    ],
)
def test_outage_feedback_does_not_reuse_old_user_context(monkeypatch, entity, pending, later_report):
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)

    async def run():
        coordinator = _coordinator_for_runtime_services(
            entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: ["climate.zone"]},
            hass=FakeHass({entity: "heat"}),
            store_data={"ownership": {"hvac_control": {"phase": "preconditioning"}}},
        )
        coordinator.hass.is_running = True
        if pending:
            coordinator.executor.pending_hvac_desired_state = {"target_temperature": 20}
        coordinator._schedule_debounced_refresh = Mock()
        tasks = []
        coordinator._async_create_listener_task = lambda coroutine: tasks.append(asyncio.create_task(coroutine))
        coordinator.async_start_listeners()
        loss = FakeEvent(
            entity,
            "heat",
            "unavailable",
            old_attributes={"temperature": 21},
            new_attributes={"temperature": 21},
            context_id="provider",
        )
        if later_report in {
            "loss_context_echo",
            "loss_context_observed",
            "later_sentinel_echo",
            "later_sentinel_edit",
            "linked_sentinel_edit",
        }:
            attributes = {"temperature": 21}
            assumed = {**attributes, "assumed_state": True}
            previous_mode = "unavailable"
            if later_report in {"later_sentinel_echo", "later_sentinel_edit", "linked_sentinel_edit"}:
                callbacks[0](loss)
                loss = FakeEvent(entity, "unavailable", "unknown", old_attributes=attributes, new_attributes=attributes)
                previous_mode = "unknown"
            linked = later_report == "linked_sentinel_edit"
            loss.context.id = "user-command"
            loss.context.user_id = None if linked else "operator"
            loss.context.parent_id = "parent" if linked else None
            callbacks[0](loss)
            if later_report in {"later_sentinel_edit", "linked_sentinel_edit"}:
                callbacks[0](
                    FakeEvent(
                        entity,
                        "unknown",
                        "unavailable",
                        old_attributes=attributes,
                        new_attributes={"temperature": 19},
                        context_id="user-command",
                        context_user_id=loss.context.user_id,
                        parent_context_id=loss.context.parent_id,
                    )
                )
                assert not tasks and not coordinator.overrides
                return
            callbacks[0](
                FakeEvent(
                    entity,
                    previous_mode,
                    "off",
                    old_attributes=attributes,
                    new_attributes=assumed,
                    context_id="user-command",
                    context_user_id="operator",
                )
            )
            assert not tasks and not coordinator.overrides
            attributed = later_report == "loss_context_observed"
            callbacks[0](
                FakeEvent(
                    entity,
                    "off",
                    "off",
                    old_attributes=assumed,
                    new_attributes=attributes,
                    context_id="user-command" if attributed else "poll",
                    context_user_id="operator" if attributed else None,
                )
            )
            await asyncio.gather(*tasks)
            assert len(coordinator.overrides) == len(coordinator.executor.hvac_releases) == int(attributed)
            return
        linked_old = later_report == "post_recovery_linked_inherited_echo"
        inherited_echo = linked_old or later_report in {
            "post_recovery_inherited_echo",
            "post_recovery_twice_inherited_echo",
        }
        inherited = later_report == "inherited_edit" or inherited_echo
        if inherited:
            loss.data["old_state"] = SimpleNamespace(
                state="heat",
                attributes={"temperature": 21},
                context=SimpleNamespace(
                    id="user-command",
                    user_id=None if linked_old else "operator",
                    parent_id="parent" if linked_old else None,
                ),
            )
        callbacks[0](loss)
        if inherited_echo:
            attrs = {"temperature": 21}
            recovered = FakeEvent(
                entity,
                "unavailable",
                "heat",
                old_attributes=attrs,
                new_attributes=attrs,
                context_id="provider-recovery",
            )
            second_loss = FakeEvent(
                entity, "heat", "unavailable", old_attributes=attrs, new_attributes=attrs, context_id="provider-again"
            )
            if later_report == "post_recovery_twice_inherited_echo":
                recovered.data["new_state"] = second_loss.data["old_state"] = loss.data["old_state"]
            callbacks[0](recovered)
            callbacks[0](second_loss)
            callbacks[0](
                FakeEvent(
                    entity,
                    "unavailable",
                    "unknown" if linked_old else "off",
                    old_attributes=attrs,
                    new_attributes={"temperature": 19} if linked_old else {**attrs, "assumed_state": True},
                    context_id="user-command",
                    context_user_id=None if linked_old else "operator",
                    parent_context_id="parent" if linked_old else None,
                )
            )
            assert not tasks and not coordinator.overrides
            return
        linked = later_report == "linked_unavailable_edit"
        callbacks[0](
            FakeEvent(
                entity,
                "unavailable",
                "unavailable",
                old_attributes={"temperature": 21},
                new_attributes={"temperature": 23},
                context_id="user-command",
                context_user_id=None if linked else "operator",
                parent_context_id="parent" if linked else None,
            )
        )
        if inherited:
            assert not tasks and not coordinator.overrides
            return
        assert len(tasks) == 1
        await asyncio.gather(*tasks)
        assert len(coordinator.overrides) == len(coordinator.executor.hvac_releases) == 1
        override = deepcopy(coordinator.overrides)
        recovered = later_report in {"post_recovery_echo", "post_recovery_observed_echo"}
        old_mode = "unavailable"
        attrs = {"temperature": 23}
        if recovered:
            callbacks[0](
                FakeEvent(
                    entity,
                    "unavailable",
                    "off",
                    old_attributes=attrs,
                    new_attributes={"temperature": 19},
                    context_id="provider-recovery",
                )
            )
            old_mode, attrs = "off", {"temperature": 19}
        if later_report == "post_recovery_observed_echo":
            coordinator._schedule_debounced_refresh.reset_mock()
            callbacks[0](
                FakeEvent(
                    entity,
                    "off",
                    "off",
                    old_attributes=attrs,
                    new_attributes={**attrs, "vendor_sequence": 1},
                    context_id="user-command",
                    context_user_id="operator",
                )
            )
            coordinator._schedule_debounced_refresh.assert_not_called()
        assumed_off = later_report in {"assumed_off", "post_recovery_echo"}
        callbacks[0](
            FakeEvent(
                entity,
                old_mode,
                "off" if assumed_off or recovered else "unavailable",
                old_attributes=attrs,
                new_attributes={"temperature": 23, "assumed_state": True} if assumed_off else {"temperature": 24},
                context_id="user-command",
                context_user_id=None if linked else "operator",
                parent_context_id="parent" if linked else None,
            )
        )
        await asyncio.gather(*tasks)
        assert len(coordinator.executor.hvac_releases) == 1
        assert coordinator.overrides == override
        assert coordinator.executor.pending_hvac_manual_overrides == int(pending and entity == "climate.daikin")
        assert coordinator.executor.pending_hvac_manual_zone_overrides == (
            [entity] if pending and entity == "climate.zone" else []
        )

    asyncio.run(run())


@pytest.mark.parametrize("entity", ["climate.daikin", "climate.zone", "switch.zone"])
@pytest.mark.parametrize("startup", [False, True])
@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize(
    "source",
    [
        "fresh_user",
        "state_user",
        "target_user",
        "inherited_user",
        "outage_context",
        "unattributed",
        "same_mode",
        "no_baseline",
        "missing_context_id",
        "inherited_target",
    ],
)
@pytest.mark.parametrize("sentinel", [None, "unknown", "unavailable", "assumed"])
@pytest.mark.parametrize("owned", [False, True])
def test_fresh_user_recovery_controls_supersede_pending_hvac(
    monkeypatch,
    entity,
    startup,
    pending,
    source,
    sentinel,
    owned,
):
    """A user stopping an offline head/zone must not be lost as recovery noise."""
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)

    async def run():
        coordinator = _coordinator_for_runtime_services(
            entry_data={
                CONF_DAIKIN_CLIMATE: "climate.daikin",
                CONF_CLIMATE_ZONES: ["climate.zone", "switch.zone"],
                CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.override",
            },
            hass=FakeHass({"input_boolean.override": "off"}),
            store_data={"ownership": {"hvac_control": {"phase": "preconditioning"}} if owned else {}},
        )
        coordinator.hass.is_running = not startup
        coordinator.executor.pending_hvac_desired_state = (
            {
                "hvac_mode": "heat",
                "target_temperature": 21,
                "enable_zones": True,
            }
            if pending
            else None
        )
        coordinator._schedule_debounced_refresh = Mock()
        coordinator.store.record_climate_event = Mock()
        tasks = []
        coordinator._async_create_listener_task = lambda coroutine: tasks.append(asyncio.create_task(coroutine))
        coordinator.async_start_listeners()
        mode = "on" if entity.startswith("switch.") else "heat"
        attrs = {} if entity.startswith("switch.") else {"temperature": 21}
        loss = FakeEvent(entity, mode, sentinel, old_attributes=attrs, new_attributes=attrs, context_id="outage")
        loss.data["old_state"] = SimpleNamespace(
            state=mode,
            attributes=attrs,
            context=SimpleNamespace(id="old-user", user_id="operator"),
        )
        if sentinel is None:
            loss.data["new_state"] = None
        elif sentinel == "assumed":
            loss.data["new_state"] = FakeState(mode, {**attrs, "assumed_state": True})
        if source != "no_baseline":
            callbacks[0](loss)
        assert not tasks
        context_id = {
            "inherited_user": "old-user",
            "inherited_target": "old-user",
            "outage_context": "outage",
        }.get(source, "fresh-user")
        if source == "missing_context_id":
            context_id = None
        recovered = FakeEvent(
            entity,
            sentinel,
            mode if source in {"same_mode", "target_user"} else "off",
            old_attributes=attrs,
            new_attributes=attrs,
            context_id=context_id,
            context_user_id=None if source == "unattributed" else "operator",
        )
        recovered.data["old_state"] = SimpleNamespace(
            state=sentinel,
            attributes=attrs,
            context=loss.context,
        )
        if sentinel is None:
            recovered.data["old_state"] = None
        elif sentinel == "assumed":
            recovered.data["old_state"] = SimpleNamespace(
                state=mode,
                attributes={**attrs, "assumed_state": True},
                context=loss.context,
            )
        if source == "state_user":
            recovered.data["new_state"] = SimpleNamespace(
                state="off",
                attributes=attrs,
                context=recovered.context,
            )
            recovered.context = None
        if source == "target_user" and entity.startswith("climate."):
            recovered.data["new_state"].attributes = {"temperature": 23}
            if sentinel != "assumed":
                recovered.data["old_state"] = None if sentinel is None else FakeState(sentinel)
        if source == "inherited_target" and entity.startswith("climate."):
            recovered.data["new_state"].attributes = {"temperature": 23}
        callbacks[0](recovered)
        explicit = source in {"fresh_user", "state_user"} or (source == "target_user" and entity.startswith("climate."))
        explicit = explicit and (owned or startup or pending or entity == "climate.daikin")
        assert coordinator.executor.pending_hvac_manual_overrides == int(
            explicit and pending and entity == "climate.daikin"
        )
        assert coordinator.executor.pending_hvac_manual_zone_overrides == (
            [entity] if explicit and pending and entity != "climate.daikin" else []
        )
        if tasks:
            await asyncio.gather(*tasks)
        assert len(coordinator.overrides) == int(explicit)
        assert len(coordinator.hass.services.calls) == int(explicit)
        assert len(coordinator.executor.hvac_releases) == int(explicit)
        if explicit:
            assert coordinator.store.record_climate_event.call_args.args[0]["stage"] == "manual_recovery"

    asyncio.run(run())


def test_explicit_hvac_recovery_classifier_rejects_continuous_available_events():
    event = FakeEvent("climate.daikin", "heat", "off", context_id="user-command", context_user_id="operator")
    assert not coordinator_module._is_explicit_hvac_recovery_change(event, event.data["old_state"], {"outage"})


@pytest.mark.parametrize(
    "scenario",
    [
        "issued",
        "confirmed",
        "pending_readback",
        "completed",
        "delayed",
        "cooling",
        "reload",
        "user",
        "state_user",
        "external_parent",
        "head_user",
        "head_parent",
        "current_user",
        "current_parent",
        "wrong_target",
        "wrong_previous",
        "uncaptured",
        "no_transaction",
        "not_restoration",
        "same_mode",
        "head_missing",
        "head_pending",
        "head_target_changed",
        "stale_zone",
        "assumed_head",
        "assumed_zone",
        "zone_enabled",
        "auxiliary",
        "range",
        "expired",
        "future",
        "failed",
        "cancelled",
        "uncertain_compensation",
        "superseded_head",
        "superseded_zone",
        "superseded_alias",
        "repeat_edit",
        "refresh_expired",
        "reload_expired",
        "own_parent",
        "repeat_sample",
        "replayed_edit",
        "no_hass",
        "superseded_zone_failed",
        "superseded_alias_failed",
        "superseded_head_target_failed",
        "superseded_zone_target_failed",
        "superseded_zone_failed_refresh",
        "superseded_zone_failed_new_transaction",
        "unrelated_zone_failed",
    ],
)
def test_disabled_zone_remembered_target_during_owned_restoration(monkeypatch, scenario):
    """Valid off-to-off numeric feedback must pass the actual pending/owned listener path."""
    fixture = Path(__file__).parent / "fixtures/climate_feedback/disabled_zone_mode_recall.json"
    payload = json.loads(fixture.read_text())
    issued = datetime.fromisoformat(payload["issued_at"])
    clock = [issued]
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])
    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, entities, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
    baseline = {
        "phase": "restoration",
        "lifecycle_id": "owned-lifecycle",
        "main_state": {"hvac_mode": "off", "target_temperature": 19},
        "zone_states": {"climate.zone": {"target_temperature": 19}},
    }
    coordinator = _coordinator_for_runtime_services(
        entry_data={
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["climate.zone", "switch.zone", "climate.other"],
        },
        store_data={"ownership": {"hvac_control": deepcopy(baseline)}},
    )
    executor = Executor(coordinator.store, hass=coordinator.hass, entry_data=coordinator.entry_data)
    coordinator.executor = executor
    pending = {"restore_main": baseline["main_state"], "restore_zones": baseline["zone_states"]}
    adapter = DaikinHVACAdapter(coordinator.hass, coordinator.entry_data)
    executor._configure_pending_hvac_adapter(adapter, pending)
    executor.pending_hvac_desired_state = pending
    mode, before = ("cool", "heat") if scenario == "cooling" else ("heat", "cool")
    command = {
        "entity_id": "climate.daikin",
        "domain": "climate",
        "service": "set_hvac_mode",
        "context_id": "restore-mode",
        "stage": "issued",
        "restoration": scenario != "not_restoration",
        "uncertainty_compensation": scenario == "uncertain_compensation",
        "requested": {"hvac_mode": mode},
        "observed": {"hvac_mode": mode if scenario == "same_mode" else before, "target_temperature": 17},
        "coupled_zones": {"climate.zone": {"mode": "off", "target_temperature": 19}},
    }
    adapter._command_callback(command)
    clock[0] = datetime.fromisoformat(payload["head_feedback_at"])
    if scenario not in {"issued", "pending_readback"}:
        adapter._command_callback(
            {
                **command,
                "stage": "confirmed",
                "observed": {
                    "hvac_mode": mode,
                    "target_temperature": 19,
                },
            }
        )
    if scenario == "pending_readback":
        adapter._command_callback({**command, "stage": "readback_pending"})
    if scenario in {"failed", "cancelled"}:
        adapter._command_callback(
            {
                **command,
                "stage": "service_failed",
                "failure_category": "CancelledError" if scenario == "cancelled" else "RuntimeError",
            }
        )
    if scenario in {"reload", "reload_expired"}:
        record = {
            **command,
            "transaction_id": pending["transaction_id"],
            "issued_at": issued.isoformat(),
            "deadline": (issued + timedelta(seconds=180)).isoformat(),
        }
        coordinator.store.data["ownership"]["hvac_control"]["command_confirmation"] = json.loads(json.dumps(record))
        executor = Executor(coordinator.store, hass=coordinator.hass, entry_data=coordinator.entry_data)
        coordinator.executor = executor
        baseline = deepcopy(coordinator.store.data["ownership"]["hvac_control"])
        pending = None
    if scenario in {"completed", "delayed", "refresh_expired", "reload_expired"}:
        executor.pending_hvac_desired_state = None
    if scenario.startswith("superseded_") or scenario == "unrelated_zone_failed":
        if scenario.endswith("new_transaction"):
            pending = {"restore_main": baseline["main_state"], "restore_zones": baseline["zone_states"]}
            adapter = DaikinHVACAdapter(coordinator.hass, coordinator.entry_data)
            executor._configure_pending_hvac_adapter(adapter, pending)
            executor.pending_hvac_desired_state = pending
        entity = (
            "climate.daikin"
            if scenario.startswith("superseded_head")
            else (
                "switch.zone"
                if scenario.startswith("superseded_alias")
                else "climate.other"
                if scenario == "unrelated_zone_failed"
                else "climate.zone"
            )
        )
        later = {
            "entity_id": entity,
            "service": "set_temperature" if "target_failed" in scenario else "turn_off",
            "context_id": "later-command",
            "requested": {"temperature": 21} if "target_failed" in scenario else {},
            "stage": "issued",
        }
        adapter._command_callback(later)
        if "failed" in scenario:
            adapter._command_callback({**later, "stage": "service_failed", "failure_category": "RuntimeError"})
            assert all(item["context_id"] != "later-command" for item in executor.hvac_feedback_commands)
        if scenario.endswith("refresh"):
            executor._configure_pending_hvac_adapter(DaikinHVACAdapter(coordinator.hass, coordinator.entry_data), {})
    if scenario == "uncaptured":
        executor.hvac_feedback_commands[0]["coupled_zones"] = {}
    if scenario == "no_transaction":
        executor.hvac_feedback_commands[0].pop("transaction_id")
    coordinator._async_handle_manual_hvac_change = AsyncMock()
    coordinator._schedule_debounced_refresh = Mock()
    coordinator.async_start_listeners()
    clock[0] = datetime.fromisoformat(payload["zone_feedback_at"])
    if scenario == "delayed":
        clock[0] = issued + timedelta(seconds=90)
    if scenario in {"expired", "refresh_expired", "reload_expired"}:
        clock[0] = issued + timedelta(seconds=120)
    if scenario == "future":
        clock[0] = issued - timedelta(seconds=1)
    if scenario == "refresh_expired":
        executor._configure_pending_hvac_adapter(DaikinHVACAdapter(coordinator.hass, coordinator.entry_data), {})
        adapter._command_callback({**command, "stage": "confirmed"})
    event = FakeEvent(
        "climate.zone",
        "off",
        before if scenario == "zone_enabled" else "off",
        old_attributes={"temperature": 18 if scenario == "wrong_previous" else 19},
        new_attributes={
            "temperature": 25 if scenario == "wrong_target" else 20,
            **({"fan_mode": "high"} if scenario == "auxiliary" else {}),
            **({"target_temp_low": 18} if scenario == "range" else {}),
        },
        context_id="zone-feedback",
        context_user_id="operator" if scenario == "user" else None,
        parent_context_id="unrelated"
        if scenario == "external_parent"
        else "restore-mode"
        if scenario == "own_parent"
        else None,
    )

    def live_state(state, *, user=False, parent=False):
        return SimpleNamespace(
            state=state.state,
            attributes=dict(state.attributes),
            context=SimpleNamespace(user_id="operator" if user else None, parent_id="unrelated" if parent else None),
        )

    if scenario == "state_user":
        event.data["new_state"] = live_state(event.data["new_state"], user=True)
    head = live_state(
        FakeState(
            before if scenario == "head_pending" else mode,
            {"temperature": 18 if scenario == "head_target_changed" else 19},
        ),
        user=scenario == "head_user",
        parent=scenario == "head_parent",
    )
    current = live_state(event.data["new_state"], user=scenario == "current_user", parent=scenario == "current_parent")
    if scenario in {"assumed_head", "assumed_zone"}:
        (head if scenario == "assumed_head" else current).attributes["assumed_state"] = True
    if scenario == "stale_zone":
        current.attributes["temperature"] = 21
    states = {"climate.daikin": head, "climate.zone": current}
    if scenario == "head_missing":
        states.pop("climate.daikin")
    coordinator.hass.states = SimpleNamespace(get=states.get)
    if scenario == "no_hass":
        assert not coordinator_module._matches_climate_transaction(
            coordinator.entry_data,
            executor.hvac_feedback_commands,
            event,
            clock[0],
        )
        return
    if scenario in {"repeat_edit", "repeat_sample", "replayed_edit"}:
        callbacks[0](event)
        coordinator._async_handle_manual_hvac_change.assert_not_called()
        event = FakeEvent(
            "climate.zone",
            "off",
            "off",
            old_attributes={
                "temperature": 20 if scenario == "repeat_edit" else 19,
            },
            new_attributes={"temperature": 20 if scenario == "repeat_sample" else 21},
        )
        states["climate.zone"] = event.data["new_state"]
    callbacks[0](event)
    accepted = {
        "issued",
        "confirmed",
        "pending_readback",
        "completed",
        "delayed",
        "cooling",
        "reload",
        "own_parent",
        "repeat_sample",
        "unrelated_zone_failed",
    }
    if scenario in accepted:
        coordinator._async_handle_manual_hvac_change.assert_not_called()
        coordinator._schedule_debounced_refresh.assert_not_called()
        assert not (executor.pending_hvac_desired_state or {}).get("manual_zone_entity_ids")
        assert coordinator.store.data["ownership"]["hvac_control"] == baseline
        assert executor.hvac_feedback_commands
    else:
        coordinator._async_handle_manual_hvac_change.assert_called_once_with(
            "climate_zone_changed",
            preserve_zone_entity_id="climate.zone",
        )
        assert not executor.hvac_feedback_commands


def test_tariff_validity_retry_is_one_shot_bounded_and_cancelled_on_reload(monkeypatch):
    from custom_components.ha_energy_planner import task_lifecycle

    async def run():
        now = datetime(2026, 11, 4, 8, tzinfo=UTC)
        monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
        monkeypatch.setattr(coordinator_module, "monotonic", lambda: now.timestamp())
        callbacks, cancelled = [], []
        monkeypatch.setattr(
            coordinator_module,
            "async_call_later",
            lambda hass, delay, cb: (callbacks.append((delay, cb)) or (lambda: cancelled.append(True))),
        )
        coordinator = _coordinator_for_runtime_services()
        coordinator._tearing_down = False
        coordinator._listener_tasks = set()
        coordinator.hass.async_create_task = asyncio.create_task
        deadline = now + timedelta(seconds=0.8)
        details = [{"next_retry_at": deadline.isoformat()}] * 2
        coordinator._schedule_tariff_validity_retry(details)
        assert callbacks[0][0] == 0.8
        for _ in range(10):
            coordinator._schedule_tariff_validity_retry(details)
        assert len(callbacks) == 1
        callbacks[0][1](deadline)
        callbacks[0][1](deadline)
        await asyncio.sleep(0)
        assert coordinator.refresh_requested == 1
        assert coordinator._pending_refresh_trigger == "tariff_validity_boundary"
        assert coordinator._force_next_refresh
        # Old evidence and a moving boundary cannot cause repeated immediate work.
        coordinator._schedule_tariff_validity_retry(details)
        coordinator._schedule_tariff_validity_retry([{"next_retry_at": (deadline + timedelta(seconds=1)).isoformat()}])
        assert len(callbacks) == 1
        now += timedelta(minutes=5)
        coordinator._schedule_tariff_validity_retry([{"next_retry_at": (now + timedelta(seconds=1)).isoformat()}])
        assert len(callbacks) == 2
        task_lifecycle._begin_shutdown(coordinator)
        assert cancelled == [True]
        assert coordinator._tariff_retry_at is None
        assert coordinator._tariff_retry_cancel is None
        callbacks[-1][1](now)
        assert coordinator.refresh_requested == 1
        coordinator._schedule_tariff_validity_retry([{"next_retry_at": (now + timedelta(seconds=1)).isoformat()}])
        assert len(callbacks) == 2
        # Setup after teardown owns a new callback; an old callback stays inert.
        coordinator._tearing_down = False
        coordinator._schedule_tariff_validity_retry([{"next_retry_at": (now + timedelta(seconds=1)).isoformat()}])
        callbacks[-2][1](now)
        assert len(callbacks) == 3
        assert coordinator.refresh_requested == 1
        callbacks[-1][1](now)
        await asyncio.sleep(0)
        assert coordinator.refresh_requested == 2

    asyncio.run(run())


def test_tariff_validity_retry_cancels_on_recovery_and_ignores_unbounded_evidence(monkeypatch):
    now = datetime(2026, 11, 4, 8, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    callbacks, cancelled = [], []
    monkeypatch.setattr(
        coordinator_module,
        "async_call_later",
        lambda hass, delay, cb: (callbacks.append((delay, cb)) or (lambda: cancelled.append(True))),
    )
    coordinator = _coordinator_for_runtime_services()
    coordinator._tearing_down = False
    coordinator._schedule_tariff_validity_retry([{"next_retry_at": (now + timedelta(seconds=1)).isoformat()}])
    coordinator._schedule_tariff_validity_retry([])
    assert cancelled == [True]
    callbacks[0][1](now)
    assert coordinator.refresh_requested == 0
    for raw in [
        None,
        "bad",
        "2026-11-04T08:00:01",
        (now + timedelta(seconds=3)).isoformat(),
        (now - timedelta(seconds=3)).isoformat(),
    ]:
        coordinator._schedule_tariff_validity_retry([{"next_retry_at": raw}])
    assert len(callbacks) == 1
    # A refresh that crossed a just-advertised deadline gets one immediate retry.
    coordinator._tariff_retry_at = None
    coordinator._schedule_tariff_validity_retry([{"next_retry_at": (now - timedelta(seconds=1)).isoformat()}])
    assert callbacks[-1][0] == 0


def test_tariff_validity_retry_refreshes_during_home_assistant_debounce_cooldown(monkeypatch):
    from homeassistant.helpers.debounce import Debouncer
    from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

    async def run():
        now = datetime(2026, 11, 4, 8, tzinfo=UTC)
        monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
        callbacks = []
        monkeypatch.setattr(
            coordinator_module, "async_call_later", lambda hass, delay, cb: (callbacks.append(cb) or (lambda: None))
        )
        owner = _coordinator_for_runtime_services()
        owner._tearing_down = False
        owner._listener_tasks = set()
        owner.hass.async_create_task = asyncio.create_task
        owner._async_refresh = AsyncMock()
        # Use Core's real coordinator methods and Debouncer, including an active
        # cooldown from the refresh that just observed the leading gap.
        owner._debounced_refresh = Debouncer(
            owner.hass, logging.getLogger(__name__), cooldown=10, immediate=True, function=owner._async_refresh
        )
        owner.async_request_refresh = DataUpdateCoordinator.async_request_refresh.__get__(owner)
        owner.async_refresh = DataUpdateCoordinator.async_refresh.__get__(owner)
        timer = asyncio.get_running_loop().call_later(10, lambda: None)
        owner._debounced_refresh._timer_task = timer
        try:
            owner._schedule_tariff_validity_retry([{"next_retry_at": (now + timedelta(seconds=1)).isoformat()}])
            callbacks[0](now + timedelta(seconds=1))
            await asyncio.gather(*owner._listener_tasks)
            owner._async_refresh.assert_awaited_once_with(log_failures=True)
        finally:
            timer.cancel()

    asyncio.run(run())


def test_tariff_retry_waits_for_all_known_sources_and_coalesces_pending_updates(monkeypatch):
    now = datetime(2026, 11, 4, 8, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    callbacks, cancelled = [], []
    monkeypatch.setattr(
        coordinator_module,
        "async_call_later",
        lambda hass, delay, cb: (callbacks.append((delay, cb)) or (lambda: cancelled.append(True))),
    )
    owner = _coordinator_for_runtime_services()
    owner._tearing_down = False
    owner._schedule_tariff_validity_retry(
        [
            {"next_retry_at": (now + timedelta(seconds=0.5)).isoformat()},
            {"next_retry_at": (now + timedelta(seconds=1.5)).isoformat()},
        ]
    )
    assert callbacks[-1][0] == 1.5
    owner._schedule_tariff_validity_retry([{"next_retry_at": (now + timedelta(seconds=1.8)).isoformat()}])
    assert callbacks[-1][0] == 1.8
    assert cancelled == [True]
    # A provider cannot keep extending the original pending retry window.
    now += timedelta(seconds=1)
    owner._schedule_tariff_validity_retry([{"next_retry_at": (now + timedelta(seconds=1.5)).isoformat()}])
    assert len(callbacks) == 2
    callbacks[0][1](now)
    assert owner.refresh_requested == 0


def test_tariff_retry_uses_snapshot_time_after_slow_build_and_bounds_actual_requests(monkeypatch):
    async def run():
        observed = datetime(2026, 11, 4, 8, tzinfo=UTC)
        now = observed + timedelta(seconds=4)
        elapsed = [100.0]
        monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
        monkeypatch.setattr(coordinator_module, "monotonic", lambda: elapsed[0])
        callbacks = []
        monkeypatch.setattr(
            coordinator_module,
            "async_call_later",
            lambda hass, delay, cb: (callbacks.append((delay, cb)) or (lambda: None)),
        )
        owner = _coordinator_for_runtime_services()
        owner._tearing_down = False
        owner._listener_tasks = set()
        owner.hass.async_create_task = asyncio.create_task
        owner._schedule_tariff_validity_retry(
            [{"next_retry_at": (observed + timedelta(seconds=0.8)).isoformat()}],
            observed_at=observed,
        )
        assert callbacks[-1][0] == 0
        callbacks[-1][1](now)
        await asyncio.gather(*owner._listener_tasks)
        assert owner.refresh_requested == 1
        # Deadline separation exceeds 30s, but the actual attempts do not.
        now += timedelta(seconds=29)
        elapsed[0] += 29
        details = [{"next_retry_at": (now + timedelta(seconds=1)).isoformat()}]
        owner._schedule_tariff_validity_retry(details, observed_at=now)
        assert len(callbacks) == 1
        now += timedelta(seconds=1)
        elapsed[0] += 1
        owner._schedule_tariff_validity_retry(
            [{"next_retry_at": (now + timedelta(seconds=1)).isoformat()}],
            observed_at=now,
        )
        assert len(callbacks) == 2

    asyncio.run(run())


def test_cancelled_tariff_retry_can_be_replaced_without_consuming_an_attempt(monkeypatch):
    async def run():
        now = datetime(2026, 11, 4, 8, tzinfo=UTC)
        monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
        callbacks = []
        monkeypatch.setattr(
            coordinator_module, "async_call_later", lambda hass, delay, cb: (callbacks.append(cb) or (lambda: None))
        )
        owner = _coordinator_for_runtime_services()
        owner._tearing_down = False
        owner._listener_tasks = set()
        owner.hass.async_create_task = asyncio.create_task
        details = [{"next_retry_at": (now + timedelta(seconds=1)).isoformat()}]
        owner._schedule_tariff_validity_retry(details)
        owner._schedule_tariff_validity_retry([])
        owner._schedule_tariff_validity_retry(details)
        assert len(callbacks) == 2
        callbacks[0](now)
        assert not owner._listener_tasks
        callbacks[1](now)
        await asyncio.gather(*owner._listener_tasks)
        assert owner.refresh_requested == 1

    asyncio.run(run())


@pytest.mark.parametrize("zone_evidence", ["unowned_assumed", "owned_assumed", "unavailable"])
def test_away_off_refresh_does_not_release_for_unowned_assumed_zone(monkeypatch, zone_evidence):
    from custom_components.ha_energy_planner.const import CONF_HVAC_POLICY, CONF_PERSON_ENTITIES

    head, zone, person = "climate.daikin", "climate.zone", "person.member"
    hass = FakeHass(
        {
            head: FakeState("off", {"temperature": 21}),
            zone: FakeState(
                "unavailable" if zone_evidence == "unavailable" else "cool",
                {
                    "zone_id": 0,
                    "temperature": 21,
                    "assumed_state": zone_evidence != "unavailable",
                },
            ),
            person: "not_home",
        }
    )
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    monkeypatch.setattr(
        coordinator_module.InputManager,
        "_health_from_issues",
        staticmethod(lambda _: InputHealth.HEALTHY),
    )
    coordinator = _coordinator_for_runtime_services(
        hass=hass,
        entry_data={CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone], CONF_PERSON_ENTITIES: [person]},
        options={
            CONF_CLIMATE_CONTROL_ENABLED: True,
            CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True,
            CONF_HVAC_POLICY: "legacy",
            "planner_enabled": True,
            "dry_run": False,
        },
        store_data={
            "ownership": {
                "hvac_control": {
                    "phase": "away_off",
                    "main_state_committed": True,
                    "main_state": {"hvac_mode": "cool", "target_temperature": 21},
                    "zone_states": {zone: {"target_temperature": 21}} if zone_evidence == "owned_assumed" else {},
                }
            }
        },
    )

    plan = asyncio.run(coordinator._async_update_data_locked(defer_execution=True))
    assert "climate_zone_unavailable" in plan.input_issues
    releases = [action for action in plan.actions if action.kind == ActionKind.RELEASE_HVAC]
    if zone_evidence == "unowned_assumed":
        assert not releases
    else:
        assert len(releases) == 1
        assert releases[0].desired_state["release_reason"] == "hvac_required_evidence_lost"


def test_dry_zone_registry_changes_refresh_fingerprint_with_identical_states(monkeypatch: pytest.MonkeyPatch) -> None:
    head, main, bedroom = "climate.daikin", "climate.main", "climate.bedroom"
    hass = FakeHass(
        {
            head: FakeState("dry", {"temperature": 22}),
            main: FakeState("dry", {"zone_id": 0}),
            bedroom: FakeState("dry", {"zone_id": 1}),
        }
    )
    daikin = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    other = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="other")
    registry = dict.fromkeys((head, main, bedroom), daikin)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    entry_data = {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [main, bedroom]}
    options = {CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)

    def fingerprint() -> str:
        capabilities = coordinator_module.CapabilityDiscovery(hass, entry_data, options)
        dry_hvac = capabilities.hvac_evidence_in_dry()
        assert capabilities.inspect(hvac=dry_hvac).hvac is dry_hvac
        return _decision_input_fingerprint(hass, entry_data, options, [], now=now, dry_hvac=dry_hvac)

    both_zones = fingerprint()
    assert fingerprint() == both_zones
    registry[bedroom] = other
    main_only = fingerprint()
    registry[main] = other
    no_zones = fingerprint()
    assert len({both_zones, main_only, no_zones}) == 3
    registry[bedroom] = daikin
    assert fingerprint() not in {both_zones, main_only, no_zones}
    registry[main] = daikin
    assert fingerprint() == both_zones


def test_dry_registry_verification_refreshes_rollback_faults_without_state_changes(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    head, main, bedroom = "climate.daikin", "climate.main", "climate.bedroom"
    switches = ["switch.main", "switch.bedroom"]
    hass = FakeHass(
        {
            head: FakeState("dry", {"temperature": 22}),
            main: FakeState("dry", {"zone_id": 0, "temperature": 10**5000}),
            bedroom: FakeState("dry", {"zone_id": 1, "temperature": "malformed"}),
            **dict.fromkeys(switches, "on"),
        }
    )
    daikin = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys([head, main, bedroom, switches[0]], daikin)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    coordinator = _coordinator_for_runtime_services(
        hass=hass,
        entry_data={
            CONF_DAIKIN_CLIMATE: head,
            CONF_CLIMATE_ZONES: [main, bedroom, *switches],
            "hvac_zone_control": {
                "pairs": {switches[0]: main, switches[1]: bedroom},
                "safe_open_sets": [switches],
            },
        },
        options={CONF_CLIMATE_CONTROL_ENABLED: True, CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: False},
    )

    async def run() -> None:
        coordinator.data = await coordinator._async_update_data_locked()
        assert "climate_zone_target_unavailable" not in coordinator.data.input_issues
        assert coordinator.store.discovery[-1]["hvac"]["details"]["zone_targets_absent_in_dry_mode"] == []

        registry[switches[1]] = daikin
        plan = await coordinator._async_update_data_locked()
        assert "climate_zone_target_unavailable" in plan.input_issues
        assert HVAC_DRY_ZONE_TARGETS_ABSENT not in plan.input_issues
        assert coordinator.store.discovery[-1]["hvac"]["details"]["zone_targets_unavailable"] == [main, bedroom]
        assert coordinator.executor.fallback[0] is plan

    asyncio.run(run())
    assert f"issue=climate_zone_target_unavailable entities={main}" in caplog.text
    assert f"issue=climate_zone_target_unavailable entities={bedroom}" in caplog.text


@pytest.mark.parametrize(
    ("stored_loss", "completion_during_refresh"),
    [(None, False), (None, True), ("hvac_acquisition_rollback_failed", False)],
)
def test_refresh_queues_recheck_of_provisional_dry_only_release(
    monkeypatch: pytest.MonkeyPatch,
    stored_loss: str | None,
    completion_during_refresh: bool,
) -> None:
    head, zone = "climate.daikin", "climate.zone"
    hass = FakeHass({head: FakeState("dry", {"temperature": 22}), zone: FakeState("dry", {"zone_id": 0})})
    native = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), native)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(
        coordinator_module.InputManager,
        "_health_from_issues",
        staticmethod(lambda _: InputHealth.HEALTHY),
    )
    main = {"hvac_mode": "off", "target_temperature": 22}
    control = {"main_state": main, "attempt_snapshot": {"main_state": main, "zone_states": {}}}
    if stored_loss:
        control["required_evidence_lost"] = stored_loss
    coordinator = _coordinator_for_runtime_services(
        hass=hass,
        entry_data={CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone]},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_CLIMATE_CONTROL_ENABLED: True,
            CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True,
        },
        store_data={"ownership": {"hvac_control": control}},
    )

    def confirm_off_start() -> None:
        hass.states.values[head] = FakeState("cool", {"temperature": 21})
        hass.states.values[zone] = FakeState("cool", {"zone_id": 0, "temperature": 21})
        coordinator.store.data["ownership"]["hvac_control"] = {"main_state": main, "main_state_committed": True}

    save_discovery = coordinator.store.async_save_discovery

    async def save_discovery_then_confirm(discovery: dict[str, Any]) -> None:
        await save_discovery(discovery)
        confirm_off_start()

    if completion_during_refresh:
        monkeypatch.setattr(coordinator.store, "async_save_discovery", save_discovery_then_confirm)

    async def run() -> None:
        plan = await coordinator._async_update_data_locked(defer_execution=True)
        release = next(action for action in plan.actions if action.kind == ActionKind.RELEASE_HVAC)
        assert HVAC_DRY_ZONE_TARGETS_ABSENT in plan.input_issues
        assert release.desired_state.get(HVAC_DRY_RELEASE_DURING_OFF_START, False) is (stored_loss is None)
        assert control.get("required_evidence_lost") == stored_loss

        # The earlier transaction can finish under the command lock before
        # this release reaches the executor. Keep unrelated release reasons.
        if not completion_during_refresh:
            confirm_off_start()
        executor = coordinator_module.Executor(
            coordinator.store,
            hass=hass,
            entry_data=coordinator.entry_data,
            options=coordinator.options,
        )
        executor.async_release_hvac_control = AsyncMock()
        coordinator.store.async_add_outcome = AsyncMock()
        assert await executor.async_evaluate(plan) is release
        if stored_loss is None:
            executor.async_release_hvac_control.assert_not_awaited()
            outcome = coordinator.store.async_add_outcome.await_args.args[0]
            assert outcome.reason == "hvac_off_start_confirmed"
        else:
            executor.async_release_hvac_control.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("execution_observes_exit", [False, True])
def test_transient_dry_refusal_invalidates_an_unchanged_plan(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    execution_observes_exit: bool,
) -> None:
    from custom_components.ha_energy_planner.preconditioning import current_status

    head, zone = "climate.daikin", "climate.zone"
    cool_states = {
        head: FakeState("cool", {"temperature": 22}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 22}),
    }
    hass = FakeHass(dict(cool_states))
    daikin = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys(cool_states, daikin)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    coordinator = _coordinator_for_runtime_services(
        hass=hass,
        entry_data={CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone]},
        options={CONF_CLIMATE_CONTROL_ENABLED: True, CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True},
    )
    caplog.set_level(logging.INFO, logger=coordinator_module.__name__)

    def observe_execution() -> None:
        discovery = coordinator_module.CapabilityDiscovery(hass, coordinator.entry_data, coordinator.options)
        coordinator._log_dry_takeover_transition(bool(discovery.dry_takeover_issues()))

    async def run() -> None:
        original = await coordinator._async_update_data_locked()
        coordinator.data = original
        original.device_plans.setdefault("climate", {})["preconditioning"] = {
            "status": "scheduled",
            "reason": "preconditioning_planned",
        }
        hass.states.values[head] = FakeState("dry", {"temperature": 22})
        hass.states.values[zone] = FakeState("dry", {"zone_id": 0})
        observe_execution()
        refusal = {
            "plan_id": original.plan_id,
            "asset": "daikin",
            "kind": "set_hvac",
            "result": "rejected",
            "reason": HVAC_DRY_ZONE_TARGETS_ABSENT,
            "capability_issues": [HVAC_DRY_ZONE_TARGETS_ABSENT],
        }
        coordinator.store.data["execution_audit"] = [refusal]
        assert current_status(coordinator.store.data, original)["reason"] == HVAC_DRY_ZONE_TARGETS_ABSENT

        hass.states.values.update(cool_states)
        if execution_observes_exit:
            observe_execution()
        recovered = await coordinator._async_update_data_locked()
        assert recovered.plan_id != original.plan_id
        assert current_status(coordinator.store.data, recovered)["reason"] != HVAC_DRY_ZONE_TARGETS_ABSENT
        assert refusal in coordinator.store.data["execution_audit"]
        coordinator.data = recovered
        assert await coordinator._async_update_data_locked() is recovered

    asyncio.run(run())
    assert caplog.messages.count("Daikin Dry mode no longer blocks HVAC takeover") == 1


@pytest.mark.parametrize("already_charging", [False, True])
@pytest.mark.parametrize("first_plan", [False, True])
def test_calendar_feedback_uses_newest_plan_while_commit_flush_is_pending(monkeypatch, already_charging, first_plan):
    from custom_components.ha_energy_planner.calendar import calendar_event_records

    callbacks = []
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda hass, ids, callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *args: lambda: None)
    clock = [datetime(2026, 9, 30, 12, tzinfo=UTC)]
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock[0])
    monkeypatch.setattr(coordinator_module.DataUpdateCoordinator, "__init__", _initialize_listener_double)

    async def run():
        hass = FakeHass({"sensor.charging": "off"})
        tasks = []

        def create_task(coroutine):
            task = asyncio.create_task(coroutine)
            tasks.append(task)
            return task

        hass.async_create_task = create_task
        coordinator = EnergyPlannerCoordinator(
            hass,
            FakeEntry(
                {CONF_EV_CHARGING: "sensor.charging"},
                {
                    CONF_EV_CONTROL_ENABLED: True,
                },
            ),
            FakeStore(),
        )
        coordinator.executor = FakeExecutor()
        previous = _plan("previous-without-ev-window")
        previous.actions = []
        coordinator.data = None if first_plan else previous
        coordinator.async_start_listeners()
        newer = _plan("newer-ev-window")
        newer.created_at = clock[0] - timedelta(minutes=1)
        action = _coordinated_action(newer, "newer-window", ActionAsset.EV, ActionKind.EV_SCHEDULE)
        action.desired_state = {"allocated_slots": [{"valid_at": clock[0].isoformat(), "charge_kw": 7}]}
        newer.actions = [action]
        # Simulate the atomic in-memory publication before the Store's disk flush returns.
        overrides = (
            {
                "sensor.charging": SimpleNamespace(
                    state="on",
                    last_changed=clock[0] - timedelta(seconds=5),
                    attributes={},
                )
            }
            if already_charging
            else None
        )
        records = calendar_event_records(coordinator, newer, state_overrides=overrides)
        await coordinator.store.async_save_plan(newer, calendar_events=records)
        assert coordinator.store.calendar_plan is newer
        start = FakeEvent("sensor.charging", "on" if already_charging else "off", "on")
        start.data["new_state"] = SimpleNamespace(
            state="on",
            last_changed=clock[0] - timedelta(seconds=5) if already_charging else clock[0],
            attributes={},
        )
        callbacks[0](start)
        pending = coordinator.store.data["calendar_history"]["pending"]
        assert any("confirmed_start" in event for event in pending)
        clock[0] += timedelta(seconds=10)
        stop = FakeEvent("sensor.charging", "on", "off")
        callbacks[0](stop)
        await asyncio.gather(*tasks)
        history = coordinator.store.data["calendar_history"]["history"]
        assert len(history) == 1
        assert history[0]["end"] == clock[0].isoformat()
        assert coordinator.data is (None if first_plan else previous)

    asyncio.run(run())


def test_ai_effective_control_requires_a_current_published_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _coordinator_for_runtime_services(
        options={"decision_source": "ai", CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False},
        store_data={"production": {"armed": True}},
    )
    preflight = Mock(return_value={"active_control_ready": True})
    monkeypatch.setattr(coordinator_module, "build_preflight_report", preflight)
    assert not owner.effective_control
    owner.data = _plan("obsolete")
    assert not owner.effective_control
    preflight.assert_not_called()


def test_ai_state_listener_rebinds_and_reacts_to_provider_availability(monkeypatch: pytest.MonkeyPatch) -> None:
    provider_id = "ai_task.schedule"
    watched = []
    monkeypatch.setattr(coordinator_module, "async_track_state_report_event", Mock(return_value=Mock()))
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *_: lambda: None)
    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        lambda _, ids, callback: (watched.append((ids, callback)) or (lambda: None)),
    )
    owner = _coordinator_for_runtime_services(
        entry_data={CONF_HOUSEHOLD_LOAD: "sensor.house", "daikin_power_entity": "sensor.climate_power"},
        options={"decision_source": "ai", "ai_planning_provider": provider_id},
    )
    owner.hass.bus = Mock()
    old = owner.ai_planning
    old.stop()
    owner._schedule_debounced_refresh = Mock()
    owner.async_start_listeners()
    assert owner.ai_planning is not old
    ids, listener = next((ids, listener) for ids, listener in watched if provider_id in ids)
    assert {provider_id, "sensor.house", "sensor.climate_power"} <= set(ids)
    listener(FakeEvent(provider_id, "unknown", "idle"))
    owner._schedule_debounced_refresh.assert_not_called()
    owner._startup_auto_recovery_authorized = True
    owner._startup_recovery_wakeup = asyncio.Event()
    listener(FakeEvent(provider_id, "idle", "unavailable"))
    assert owner._startup_recovery_wakeup.is_set()
    assert owner.ai_planning.status == "ai_provider_unavailable"
    listener(FakeEvent(provider_id, "unavailable", "idle"))
    assert owner._schedule_debounced_refresh.call_count == 2
    owner._schedule_debounced_refresh.assert_called_with("ai_provider_availability", debounce_seconds=0)
    registered = owner.hass.bus.async_listen.call_args.args[1]
    service = SimpleNamespace(data={"domain": "ai_task", "service": "generate_data"})
    owner._startup_recovery_wakeup.clear()
    registered(SimpleNamespace(data={"domain": "other"}))
    assert not owner._startup_recovery_wakeup.is_set()
    registered(service)
    assert owner._startup_recovery_wakeup.is_set()
    owner._startup_auto_recovery_authorized = False
    owner._schedule_debounced_refresh.reset_mock()
    registered(service)
    owner._schedule_debounced_refresh.assert_not_called()
    owner.pending_areas = ("ev",)
    registered(service)
    owner._schedule_debounced_refresh.assert_called_once_with(
        "service_registered",
        mode=coordinator_module._RefreshMode.IMMEDIATE,
        force=True,
    )
    owner.entry.options["decision_source"] = "deterministic"
    registered(service)
    owner._schedule_debounced_refresh.assert_called_once()
    owner.entry.options["enphase_export_limit_control_enabled"] = True
    for service_name in ("set_export_limit", "disable_export_limit"):
        registered(SimpleNamespace(data={"domain": "enphase_ev", "service": service_name}))
    assert owner._schedule_debounced_refresh.call_count == 3


def _decision_input_listener(monkeypatch, entry_data, decision_source="ai", threshold=10):
    from ai_schedule_test_helpers import start_state_listener

    monkeypatch.setattr(coordinator_module, "async_track_state_report_event", Mock(return_value=Mock()))
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *_: lambda: None)
    owner = _coordinator_for_runtime_services(
        entry_data=entry_data,
        options={"decision_source": decision_source, "material_change_threshold_percent": threshold},
    )
    owner._schedule_debounced_refresh = Mock()
    return owner, start_state_listener(owner, monkeypatch)


@pytest.mark.parametrize(
    ("keys", "old", "new", "refresh"),
    [
        (("battery_soc_entity",), "10", "9.9", True),
        (("battery_soc_entity",), "51", "52", False),
        (("ev_soc_entity",), "79", "80", True),
        (("ev_soc_entity",), "51", "52", False),
        (("ev_smart_charging_target_soc_entity",), "80", "79", True),
        (("hvac_humidity_entity",), "99", "101", True),
        (("battery_soc_entity", "hvac_humidity_entity"), "10", "9.9", True),
        (("ev_soc_entity", "hvac_humidity_entity"), "79", "80", True),
    ],
)
def test_ai_sensor_safety_boundaries_bypass_threshold(monkeypatch, keys, old, new, refresh):
    sensor = "sensor.reading"
    mapping = {"ev_smart_charging_target_soc_entity": "sensor.target", **dict.fromkeys(keys, sensor)}
    owner, listener = _decision_input_listener(monkeypatch, mapping)
    owner.hass.states = FakeStates({"sensor.target": "80"})
    attrs = {"unit_of_measurement": "%"}
    listener(FakeEvent(sensor, old, new, old_attributes=attrs, new_attributes=attrs))
    assert owner._schedule_debounced_refresh.called == refresh


@pytest.mark.parametrize("source", ["ai", "deterministic"])
@pytest.mark.parametrize("meter", [None, "ev_power_entity", "ev_energy_entity"])
def test_irradiance_forecast_reissue_only_refreshes_ai(monkeypatch, source, meter):
    fixture = Path(__file__).parent / "fixtures/climate/irradiance_reissue.json"
    previous, current = json.loads(fixture.read_text())
    mapping = {CONF_HVAC_IRRADIANCE_FORECAST: "sensor.sun"}
    if meter:
        mapping[meter] = "sensor.sun"
    owner, listener = _decision_input_listener(monkeypatch, mapping, source)
    owner.executor.sync_ev_grid_reservation = Mock(return_value=False)
    listener(
        FakeEvent(
            "sensor.sun",
            previous["state"],
            current["state"],
            old_attributes=previous["attributes"],
            new_attributes=current["attributes"],
        )
    )
    if source == "ai":
        owner._schedule_debounced_refresh.assert_called_once_with("state_change")
    else:
        owner._schedule_debounced_refresh.assert_not_called()


@pytest.mark.parametrize(("before", "after"), [(210, 180), (0, False), (1, True)])
def test_shared_tariff_listener_rechecks_irradiance_row_change(monkeypatch, before, after):
    mapping = {CONF_HVAC_IRRADIANCE_FORECAST: "sensor.sun", CONF_AMBER_IMPORT_PRICE: "sensor.sun"}
    owner, listener = _decision_input_listener(monkeypatch, mapping)
    listener(
        FakeEvent(
            "sensor.sun",
            "0.2",
            "0.2",
            old_attributes={"forecast": [{"valid_at": "2026-12-13T03:00:00Z", "irradiance": before}], "poll": 1},
            new_attributes={"forecast": [{"valid_at": "2026-12-13T03:00:00Z", "irradiance": after}], "poll": 2},
        )
    )
    owner._schedule_debounced_refresh.assert_called_once_with("state_change")


@pytest.mark.parametrize(
    ("threshold", "readings", "final_attributes"),
    [
        pytest.param(0, ("200", "200", "199"), {}, id="metadata-only-then-change"),
        pytest.param(5, ("200", "194", "188"), {}, id="cumulative-decrease"),
        pytest.param(5, ("200", "194", "204", "205"), {"unit_of_measurement": "W/m2"}, id="reversal-then-unit-change"),
    ],
)
def test_ai_irradiance_changes_accumulate_from_the_admitted_reading(monkeypatch, threshold, readings, final_attributes):
    sensor = "sensor.sun"
    owner, listener = _decision_input_listener(monkeypatch, {CONF_HVAC_IRRADIANCE: sensor}, threshold=threshold)
    owner._ai_material_values = {sensor: float(readings[0])}
    units = {"unit_of_measurement": "W/m²"}
    for index in range(1, len(readings) - 1):
        listener(
            FakeEvent(
                sensor,
                readings[index - 1],
                readings[index],
                old_attributes=units,
                new_attributes={**units, "poll": index},
            )
        )
    owner._schedule_debounced_refresh.assert_not_called()
    assert owner._ai_material_values[sensor] == float(readings[0])
    listener(
        FakeEvent(
            sensor,
            readings[-2],
            readings[-1],
            old_attributes=units,
            new_attributes={**units, **final_attributes},
        )
    )
    owner._schedule_debounced_refresh.assert_called_once_with("state_change")
    assert sensor not in owner._ai_material_values


@pytest.mark.parametrize("meter", ["ev_power_entity", "ev_energy_entity"])
def test_shared_forecast_and_target_never_use_ev_telemetry_shortcut(monkeypatch, meter):
    sensor = "sensor.target"
    mapping = {CONF_HVAC_IRRADIANCE_FORECAST: sensor, "climate_target_high_entity": sensor, meter: sensor}
    owner, listener = _decision_input_listener(monkeypatch, mapping)
    owner.executor.sync_ev_grid_reservation = Mock(return_value=False)
    listener(FakeEvent(sensor, "21", "24"))
    owner._schedule_debounced_refresh.assert_called_once_with("state_change")


@pytest.mark.parametrize(
    "target",
    [
        {"climate_target_high_entity": "sensor.target"},
        {"hvac_zone_mappings": {"climate.room": {"low": "sensor.target"}}},
    ],
)
def test_irradiance_anchor_does_not_override_shared_target_changes(monkeypatch, target):
    sensor = "sensor.target"
    mapping = {CONF_HVAC_IRRADIANCE: sensor, **target}
    owner, listener = _decision_input_listener(monkeypatch, mapping, threshold=5)
    owner._ai_material_values = {sensor: 21.0}
    listener(FakeEvent(sensor, "21", "22"))
    owner._schedule_debounced_refresh.assert_called_once_with("state_change")


def test_ai_material_change_checks_the_last_admitted_load_anchor(monkeypatch: pytest.MonkeyPatch) -> None:
    owner, listener = _decision_input_listener(
        monkeypatch,
        {CONF_HOUSEHOLD_LOAD: "sensor.house", "ev_energy_entity": "sensor.energy"},
    )
    owner._ai_material_values = {"sensor.house": 100.0}
    listener(FakeEvent("sensor.house", "104", "108"))
    owner._schedule_debounced_refresh.assert_not_called()
    listener(FakeEvent("sensor.house", "108", "112"))
    owner._schedule_debounced_refresh.assert_called_once_with("state_change")
    assert "sensor.house" not in owner._ai_material_values
    listener(FakeEvent("sensor.energy", "1", "2"))
    owner._schedule_debounced_refresh.assert_called_with("ev_meter_telemetry", invalidate=False)
    listener(FakeEvent("sensor.energy", "2", "unavailable"))
    owner._schedule_debounced_refresh.assert_called_with("state_change")


def test_ai_refresh_callbacks_invalidate_only_when_evidence_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _coordinator_for_runtime_services(options={"decision_source": "ai"})
    owner._tearing_down = False
    runtime = owner.ai_planning
    observed = []
    monkeypatch.setattr(
        coordinator_module, "async_call_later", lambda _, delay, cb: (observed.append((delay, cb)) or (lambda: None))
    )
    generation = owner._refresh_generation
    runtime.status = "ai_response_ready"
    owner._ai_result_ready()
    assert owner._refresh_generation == generation
    assert not getattr(owner, "_force_next_refresh", False)
    assert observed[-1][0] == 0
    runtime.status = "ai_provider_failed"
    owner._ai_result_ready()
    assert owner._refresh_generation == generation
    assert not getattr(owner, "_force_next_refresh", False)

    owner._startup_auto_recovery_validation_active = True
    owner._ai_result_ready()
    assert owner._refresh_generation == generation
    owner._startup_auto_recovery_validation_active = False
    owner._schedule_debounced_refresh("state_change")
    assert runtime.status == "ai_provider_failed"
    owner._schedule_debounced_refresh("export_limit_feedback")
    assert runtime.status == "ai_inputs_changed"
    asyncio.run(owner.async_request_replan())
    assert owner._refresh_generation == generation + 2
    assert owner._pending_refresh_trigger == "manual_replan"
    assert owner.refresh_requested == 1
    owner._schedule_debounced_refresh("interval_boundary", invalidate=False)
    assert owner._refresh_generation == generation + 2
    owner._force_next_refresh = False
    owner._schedule_debounced_refresh("source_freshness", force=True, invalidate=False)
    assert owner._force_next_refresh and owner._refresh_generation == generation + 2


@pytest.mark.parametrize("context_available", [False, True])
def test_ai_owned_end_timer_closes_control_without_refresh(
    monkeypatch: pytest.MonkeyPatch,
    context_available: bool,
) -> None:
    async def run() -> None:
        from test_executor import _context

        now = datetime(2026, 11, 4, 8, tzinfo=UTC)
        deadline = now + timedelta(seconds=4)
        clock = [now]
        monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock[0])
        timers = []
        monkeypatch.setattr(
            coordinator_module, "async_call_later", lambda _, delay, cb: (timers.append((delay, cb)) or (lambda: None))
        )
        close = AsyncMock()
        monkeypatch.setattr(coordinator_module, "async_finish_ends", close)
        owner = _coordinator_for_runtime_services(
            options={"decision_source": "ai"},
            store_data={"ownership": {"ai_control_ends": {"ev": {"end": deadline.isoformat()}}}},
        )
        owner._tearing_down = False
        owner._schedule_debounced_refresh = Mock()
        owner.async_update_listeners = Mock()
        owner._async_reconcile_vehicle_ownership = AsyncMock()
        owner._listener_tasks = set()
        owner.hass.async_create_task = asyncio.create_task
        owner._last_decision_context = _context(now) if context_available else None
        owner._schedule_next_boundary_refresh()
        assert timers[-1][0] == 4
        clock[0] = deadline
        timers[-1][1](deadline)
        await asyncio.gather(*owner._listener_tasks)
        owner._schedule_debounced_refresh.assert_called_once_with(
            "interval_boundary",
            mode=coordinator_module._RefreshMode.IMMEDIATE,
            invalidate=False,
        )
        assert close.await_args.kwargs == {"due_only": True}
        closed_context = close.await_args.args[2]
        if context_available:
            assert closed_context.active_overrides == owner.overrides
        else:
            assert closed_context is None
        owner._tearing_down = True
        await owner._async_close_due_ai_controls()
        close.assert_awaited_once()

    asyncio.run(run())


def test_ai_provider_wake_and_future_action_can_precede_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 11, 4, 8, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    delays = []
    monkeypatch.setattr(
        coordinator_module, "async_call_later", lambda _, delay, cb: (delays.append(delay) or (lambda: None))
    )
    owner = _coordinator_for_runtime_services(options={"decision_source": "ai"})
    wake = Mock(return_value=now + timedelta(seconds=12))
    owner.ai_planning = SimpleNamespace(wake_at=wake)
    owner._schedule_next_boundary_refresh()
    plan = _plan("upcoming")
    plan.decision_audit = {"source": "ai"}
    plan.actions = [
        replace(
            _coordinated_action(plan, "start", ActionAsset.EV, ActionKind.EV_SCHEDULE),
            execute_not_before=now + timedelta(seconds=6),
        )
    ]
    wake.return_value = None
    owner._schedule_next_boundary_refresh(plan=plan)
    assert delays == [12.0, 6.0]


@pytest.mark.parametrize("provider_in_flight", [False, True])
def test_ai_shutdown_detaches_provider_wait_from_device_drain(provider_in_flight: bool) -> None:
    from custom_components.ha_energy_planner import task_lifecycle

    async def run() -> None:
        owner = _coordinator_for_runtime_services(options={"decision_source": "ai"})
        owner.hass.async_create_task = asyncio.create_task
        owner._listener_tasks = set()
        provider_task = None
        runtime = owner.ai_planning
        if provider_in_flight:
            provider_task = asyncio.create_task(asyncio.Event().wait())
            runtime._task = provider_task
            owner._listener_tasks.add(provider_task)
        task_lifecycle._begin_shutdown(owner)
        assert runtime.closed
        assert runtime.status == "ai_disabled"
        assert not owner._listener_tasks
        if provider_task is not None:
            with pytest.raises(asyncio.CancelledError):
                await provider_task

    asyncio.run(run())


@pytest.mark.parametrize("retired_after_arm", [False, True])
def test_ai_startup_refuses_missing_or_retired_schedule(
    monkeypatch: pytest.MonkeyPatch,
    retired_after_arm: bool,
) -> None:
    owner = _startup_recovery_test_coordinator()
    owner.entry.options["decision_source"] = "ai"
    owner.data = _plan("startup")
    owner._ai_plan_current = Mock(side_effect=[True, False] if retired_after_arm else [False])
    owner.async_restore_safe_state = AsyncMock(return_value=SimpleNamespace(result=OutcomeResult.RESTORED))
    owner._async_compensate_ev_auto_start = AsyncMock()
    owner.async_arm_production_control = AsyncMock()
    owner.async_disarm_production_control = AsyncMock()
    owner._async_refresh_with_export_preflight = AsyncMock()
    monkeypatch.setattr(startup_recovery_module, "build_preflight_report", lambda *_: _startup_recovery_report(owner))
    assert asyncio.run(owner._async_reactivate_after_startup_recovery(3)) == (
        False,
        "validation_ai_schedule_unavailable",
    )
    if retired_after_arm:
        owner.async_arm_production_control.assert_awaited_once()
        owner.async_disarm_production_control.assert_awaited_once_with("startup_auto_recovery_replan_unsafe")
        assert owner.async_restore_safe_state.await_count == 2
    else:
        owner.async_arm_production_control.assert_not_awaited()


def test_ai_startup_waits_for_provider_then_validates_a_second_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _startup_recovery_test_coordinator()
    wait = AsyncMock(return_value=True)
    owner.ai_planning = SimpleNamespace(async_wait_for_response=wait)
    refresh_reasons = []

    async def refresh() -> None:
        assert owner._startup_auto_recovery_validation_active
        refresh_reasons.append(owner._pending_refresh_trigger)
        owner._last_startup_auto_recovery_validation = {"committed": True, "safe": True}

    owner.async_refresh = refresh
    monkeypatch.setattr(startup_recovery_module, "build_preflight_report", lambda *_: _startup_recovery_report(owner))
    assert asyncio.run(owner._async_run_startup_auto_recovery_validation()) == (True, "validation_succeeded")
    wait.assert_awaited_once()
    assert refresh_reasons == ["startup_auto_recovery_validation", "startup_ai_schedule_validation"]


@pytest.mark.parametrize("has_subscription", [False, True])
def test_ai_options_switch_closes_inherited_control_and_refreshes_inputs(
    monkeypatch: pytest.MonkeyPatch,
    has_subscription: bool,
) -> None:
    owner = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False},
        store_data={"production": {"armed": True}},
    )
    owner._last_decision_context = None
    owner._schedule_export_retry = Mock()
    reserve = AsyncMock()
    close = AsyncMock()
    monkeypatch.setattr(coordinator_module, "async_schedule_inherited_release", reserve)
    monkeypatch.setattr(coordinator_module, "async_finish_ends", close)
    if has_subscription:
        owner._refresh_input_subscription = Mock()
    owner.entry.options.update(decision_source="ai", ai_planning_provider="ai_task.schedule")
    asyncio.run(owner.async_handle_options_update())
    assert reserve.await_args.args[0] is owner.executor
    assert close.await_args.args[0] is owner.executor
    assert owner.store.data["production"]["armed"] is True
    assert owner.refresh_requested == 1
    if has_subscription:
        owner._refresh_input_subscription.assert_called_once_with()


def test_ai_selection_change_detected_before_lock_still_requests_replan() -> None:
    async def run() -> None:
        owner = _coordinator_for_runtime_services(options={"decision_source": "deterministic"})
        owner.entry.options.update(decision_source="ai", ai_planning_provider="ai_task.schedule")
        owner.async_request_replan = AsyncMock()
        async with owner._options_update_lock:
            changed = asyncio.create_task(owner.async_handle_options_update())
            await asyncio.sleep(0)
            assert owner._refresh_generation == 1
            owner._last_handled_options = dict(owner.entry.options)
        await changed
        owner.async_request_replan.assert_awaited_once_with()

    asyncio.run(run())


@pytest.mark.parametrize("save_fails", [False, True])
def test_ai_export_action_becomes_retry_authority_only_after_plan_commit(save_fails: bool) -> None:
    owner = _coordinator_for_runtime_services(options={"decision_source": "ai"})
    owner._ai_plan_current = Mock(return_value=True)
    owner.ai_planning = SimpleNamespace(accepted=Mock(), reject=Mock())
    owner._schedule_next_boundary_refresh = Mock()
    plan = _plan("export")
    plan.decision_audit = {"source": "ai", "ai_revision": 2}
    plan.actions = [_coordinated_action(plan, "export", ActionAsset.ENPHASE_EXPORT_LIMIT, ActionKind.SET_EXPORT_LIMIT)]

    async def commit() -> EnergyPlan | None:
        return await owner._async_commit_plan_if_current(0, plan, object(), owner.options, execute=False)

    if save_fails:
        owner.store.async_publish_plan = AsyncMock(side_effect=OSError("write failed"))
        with pytest.raises(OSError, match="write failed"):
            asyncio.run(commit())
        owner.ai_planning.reject.assert_called_once_with("ai_plan_save_failed")
        owner.ai_planning.accepted.assert_not_called()
        assert getattr(owner, "_ai_export_admission", None) is None
    else:
        assert asyncio.run(commit()) is plan
        owner.ai_planning.accepted.assert_called_once_with(2)
        assert owner._ai_export_admission.plan is plan


@pytest.mark.parametrize("has_context", [False, True])
def test_ai_execution_rechecks_owned_end_and_reschedules_after_evaluation(
    monkeypatch: pytest.MonkeyPatch,
    has_context: bool,
) -> None:
    from test_executor import _context

    plan = _plan("local-closeout")
    context = _context(plan.created_at) if has_context else None
    owner = _coordinator_for_runtime_services(
        store_data={"ownership": {"ai_control_ends": {"ev": {"end": plan.created_at.isoformat()}}}},
    )
    owner._schedule_next_boundary_refresh = Mock()
    owner._schedule_export_retry = Mock()
    close = AsyncMock()
    monkeypatch.setattr(coordinator_module, "async_finish_ends", close)
    result = asyncio.run(owner._async_execute_plan_if_current(0, plan, context, owner.options))
    assert result is True
    close.assert_awaited_once()
    assert (close.await_args.args[2] is not None) is has_context
    owner._schedule_next_boundary_refresh.assert_called_once_with(plan=plan)


def test_ai_tariff_fingerprint_accepts_a_new_report_with_same_payload() -> None:
    now = datetime(2026, 11, 4, 8, tzinfo=UTC)
    tariff = "sensor.tariff"
    hass = FakeHass({tariff: FakeState("0.20", {}, last_updated=now)})
    fingerprints = {}
    options = {"decision_source": "ai"}
    _decision_input_fingerprint(
        hass,
        {CONF_AMBER_IMPORT_PRICE: tariff},
        options,
        [],
        now=now,
        tariff_fingerprints=fingerprints,
        include_time_bucket=False,
    )
    hass.states.values[tariff] = FakeState("0.20", {}, last_updated=now + timedelta(seconds=1))
    assert coordinator_module._tariff_fingerprints_current(
        hass,
        fingerprints,
        now=now + timedelta(seconds=1),
        options=options,
        export_entity=None,
    )


def test_dedicated_ready_by_options_change_replans_without_releasing_devices():
    export = {"baseline": {"watts": 0}}
    coordinator = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False, "default_ready_by": "07:00"},
        store_data={"production": {"armed": True}, "ownership": {"enphase_export_limit": export}},
    )
    coordinator.ready_by = "07:00"
    coordinator.entry.options = {**coordinator.entry.options, "default_ready_by": "05:30"}
    asyncio.run(coordinator.async_handle_options_update())
    assert coordinator.planner_options["default_ready_by"] == "05:30"
    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.store.data["ownership"]["enphase_export_limit"] == export
    assert coordinator.executor.restored == []
    assert coordinator.refresh_requested == 1


@pytest.mark.parametrize(
    ("has_subscription", "change_metadata", "change_explain", "task_finished"),
    [
        (True, False, True, False),
        (False, True, True, True),
        (False, True, False, False),
    ],
)
def test_explain_provider_changes_preserve_the_separate_scheduled_plan(
    has_subscription,
    change_metadata,
    change_explain,
    task_finished,
):
    from custom_components.ha_energy_planner import _entry_topology_signature
    from custom_components.ha_energy_planner.const import DEFAULT_OPTIONS

    baseline = {"baseline": {"watts": 0}}
    coordinator = _coordinator_for_runtime_services(
        entry_data={CONF_AI_TASK_ENTITY: "ai_task.original"},
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: False,
            "decision_source": "ai",
            "ai_planning_provider": "ai_task.schedule",
        },
        store_data={"production": {"armed": True}, "ownership": {"enphase_export_limit": baseline}},
    )
    coordinator._last_explain_provider = "ai_task.original"
    coordinator._ai_advice_task = Mock()
    coordinator._ai_advice_task.done.return_value = task_finished
    coordinator._ai_advice_fingerprint = "current-plan"
    coordinator._set_ai_advice_pending("current-plan", "request_in_flight")
    published = object()
    coordinator.ai_planning = SimpleNamespace(provider="ai_task.schedule", published=published, reset=Mock())
    coordinator.async_request_replan = AsyncMock()
    if has_subscription:
        coordinator._refresh_input_subscription = Mock()
    old_signature = _entry_topology_signature(coordinator.entry)
    old_mapping = coordinator_module._decision_mapping(coordinator.entry_data)
    old_options = coordinator.planner_options
    admitted_data = dict(coordinator.entry.data)
    admitted_options = dict(coordinator.entry.options)
    if change_explain:
        coordinator.entry.data[CONF_AI_TASK_ENTITY] = "ai_task.replacement"
    if change_metadata:
        coordinator.entry.options = {
            **DEFAULT_OPTIONS,
            **coordinator.entry.options,
            "ai_planning_provider_inherited": False,
        }
    assert _entry_topology_signature(coordinator.entry) == old_signature
    assert coordinator_module._decision_mapping(coordinator.entry_data) == old_mapping
    assert coordinator.planner_options == old_options
    assert coordinator._plan_input_snapshot_matches(admitted_data, None, entry_options=admitted_options)
    asyncio.run(coordinator.async_handle_options_update())
    assert coordinator._ai_advice_task.cancel.call_count == int(change_explain and not task_finished)
    expected_advice = None if change_explain else "current-plan"
    assert coordinator._ai_advice_fingerprint == expected_advice
    assert coordinator._ai_advice_pending_fingerprint == expected_advice
    if has_subscription:
        coordinator._refresh_input_subscription.assert_called_once()
    assert coordinator.refresh_requested == int(change_explain)
    coordinator.async_request_replan.assert_not_awaited()
    coordinator.ai_planning.reset.assert_not_called()
    assert coordinator.ai_planning.published is published
    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.store.data["ownership"]["enphase_export_limit"] == baseline
    assert coordinator.executor.restored == []
    coordinator.entry.options["ai_planning_provider"] = "ai_task.other_schedule"
    assert not coordinator._plan_input_snapshot_matches(admitted_data, None, entry_options=admitted_options)


def test_deterministic_timing_edit_does_not_accelerate_or_retire_the_ai_schedule():
    from custom_components.ha_energy_planner.climate_inputs import climate_identity

    lead = "hvac_precondition_lead_minutes"
    initial = {"decision_source": "ai", "ai_planning_provider": "ai_task.schedule", lead: 90}
    coordinator = _coordinator_for_runtime_services(options=initial)
    coordinator.ai_planning = SimpleNamespace(provider="ai_task.schedule", reset=Mock())
    coordinator.async_request_replan = AsyncMock()
    now = datetime(2026, 11, 4, 8, tzinfo=UTC)
    previous = _decision_input_fingerprint(
        coordinator.hass,
        {},
        {**initial, "_ev_shared_options": initial},
        [],
        now=now,
        include_time_bucket=False,
    )
    replacement = {**initial, lead: 120}
    coordinator.entry.options = replacement
    assert climate_identity({}, initial) == climate_identity({}, replacement)
    assert (
        _decision_input_fingerprint(
            coordinator.hass,
            {},
            {**replacement, "_ev_shared_options": replacement},
            [],
            now=now,
            include_time_bucket=False,
        )
        == previous
    )
    assert coordinator._plan_input_snapshot_matches(None, None, entry_options=initial)
    asyncio.run(coordinator.async_handle_options_update())
    coordinator.async_request_replan.assert_not_awaited()
    coordinator.ai_planning.reset.assert_not_called()
    assert coordinator.refresh_requested == 1


def test_refresh_rebinds_the_legacy_climate_model_for_the_same_equipment(monkeypatch):
    from custom_components.ha_energy_planner.climate_inputs import climate_identity

    coordinator = _coordinator_for_runtime_services(options={"hvac_precondition_lead_minutes": 120})
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: datetime(2026, 11, 4, 8, tzinfo=UTC))

    async def run() -> None:
        coordinator.data = await coordinator._async_update_data()
        saved = coordinator.store.data["climate_engine"]
        current = saved["identity"]
        legacy = climate_identity(
            coordinator.entry_data,
            coordinator.planner_options,
            include_deterministic_timing=True,
        )
        assert current != legacy
        saved["identity"] = legacy
        saved["model"] = {"identity": legacy}
        coordinator._force_next_refresh = True

        await coordinator._async_update_data()

        updated = coordinator.store.data["climate_engine"]
        assert updated["identity"] == current
        assert updated["model"]["identity"] == current

    asyncio.run(run())


@pytest.mark.parametrize("shared_charger", [False, True])
def test_zone_mode_changes_release_only_hvac_and_rebind_production_evidence(shared_charger):
    from custom_components.ha_energy_planner import _entry_topology_signature
    from custom_components.ha_energy_planner.vehicles import VEHICLES, VehicleSession

    stored_layout = {"pairs": {"switch.main": "climate.main"}, "safe_open_sets": [["switch.main"]]}
    entry_data = {"hvac_zone_control": stored_layout}
    if shared_charger:
        entry_data[VEHICLES] = [{"id": "tracked", "name": "Vehicle", "default_ready_by": "06:30"}]
    coordinator = _coordinator_for_runtime_services(
        entry_data=entry_data,
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False},
        store_data={"production": {"armed": True}, "ownership": {"enphase_export_limit": {"baseline": {"watts": 0}}}},
    )
    if shared_charger:
        coordinator.vehicle_session = VehicleSession()
        coordinator._update_vehicle_session = Mock()
        assert "_ev_configuration" in coordinator.entry_data
    coordinator._last_zone_settings = {"hvac_zone_control": stored_layout}
    old_signature = _entry_topology_signature(coordinator.entry)
    coordinator.store.data["production"]["dry_run_evidence_fingerprint"] = production_evidence_fingerprint(
        coordinator.entry_data,
        coordinator.options,
    )
    coordinator.entry.data["hvac_zone_control"] = {**stored_layout, "enabled": False}
    assert _entry_topology_signature(coordinator.entry) == old_signature
    asyncio.run(coordinator.async_handle_zone_mapping_update())
    assert coordinator.executor.hvac_releases == ["hvac_configuration_changed"]
    assert coordinator.executor.restored == []
    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.store.data["production"]["dry_run_evidence_fingerprint"] == production_evidence_fingerprint(
        coordinator.entry_data,
        coordinator.options,
    )
    coordinator.entry.data["hvac_zone_control"] = {
        **stored_layout,
        "enabled": False,
        "safe_open_sets": [["switch.main", "switch.bedroom"]],
    }
    assert _entry_topology_signature(coordinator.entry) != old_signature
    coordinator.entry.data["hvac_zone_control"] = {"enabled": False}
    assert _entry_topology_signature(coordinator.entry) != old_signature


@pytest.mark.parametrize("missing", [True, False])
def test_pre_outage_meter_sample_cannot_recover_missing_or_invalid_reading(missing):
    now = datetime.now(UTC)
    hass = FakeHass({} if missing else {"sensor.house": "invalid"})
    data = {CONF_HOUSEHOLD_LOAD: "sensor.house"}
    outage = _updated_load_source_outage(hass, data, {}, now=now)
    assert not outage["fallback_eligible"]
    hass.states.values["sensor.house"] = FakeState("1", {"unit_of_measurement": "kW"}, now - timedelta(seconds=1))
    assert _updated_load_source_outage(hass, data, outage, now=now)["recovering"]
    hass.states.values["sensor.house"].last_updated = now
    assert _updated_load_source_outage(hass, data, outage, now=now) == {}


def test_operator_and_command_failure_pauses_expire_independently(monkeypatch):
    from custom_components.ha_energy_planner.executor import Executor
    from custom_components.ha_energy_planner.safety import control_pause_reason

    now = datetime(2026, 12, 12, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    owner = _coordinator_for_runtime_services()
    executor = Executor(owner.store, options={})

    async def run():
        await owner.async_pause_control(60, "maintenance", "ev")
        await owner.async_pause_control(25, "filter change", "daikin")
        await executor._async_pause_asset_control(ActionAsset.ENPHASE, now, "timeout", timedelta(minutes=10))
        pause = owner.store.data["control_pause"]
        assert control_pause_reason(pause, now, asset="enphase")
        assert not control_pause_reason(pause, now + timedelta(minutes=10), asset="enphase")
        assert control_pause_reason(pause, now + timedelta(minutes=15), asset="daikin")
        await owner.async_resume_control(asset="daikin")
        pause = owner.store.data["control_pause"]
        assert control_pause_reason(pause, now + timedelta(minutes=59), asset="ev")
        assert not control_pause_reason(pause, now, asset="daikin")

    asyncio.run(run())


@pytest.mark.parametrize("asset,late", [(ActionAsset.DAIKIN, False), (ActionAsset.EV, True)])
def test_native_action_boundary_forces_refresh_inside_fingerprint_bucket(monkeypatch, asset, late):
    start = datetime(2026, 12, 12, 16, 4, 55, tzinfo=UTC)
    change = start + timedelta(seconds=5)
    clock = [change + timedelta(seconds=1) if late else start]
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock[0])
    timers = []
    monkeypatch.setattr(
        coordinator_module, "async_call_later", lambda _, delay, cb: (timers.append((delay, cb)) or (lambda: None))
    )
    owner = _coordinator_for_runtime_services(options={"planning_interval_minutes": 15})
    owner._schedule_debounced_refresh = Mock()
    owner.async_update_listeners = Mock()
    plan = owner.data = _plan("native")
    plan.created_at = start
    action = _coordinated_action(plan, "native", asset, ActionKind.EV_SCHEDULE if late else ActionKind.SET_HVAC)
    plan.actions = [replace(action, **{"execute_not_after" if late else "execute_not_before": change})]
    owner._schedule_next_boundary_refresh(plan=plan)
    assert timers[0][0] == (0 if late else 5)
    clock[0] = max(clock[0], change)
    timers[0][1](clock[0])
    owner._schedule_debounced_refresh.assert_called_once_with(
        "action_boundary",
        mode=coordinator_module._RefreshMode.IMMEDIATE,
        force=True,
    )
    assert timers[1][0] > 0
    owner.weather_forecast_diagnostics = {
        "ownership_retained": True,
        "grace_expires_at": (change + timedelta(seconds=30)).isoformat(),
    }
    owner._schedule_next_boundary_refresh()
    assert owner._planning_boundary_at == change + timedelta(seconds=30)


def test_ai_owned_ev_feedback_survives_projection_without_a_second_start() -> None:
    now = dt_util.utcnow()
    coordinator = _owned_charging_coordinator(now)
    plan = coordinator.data
    plan.actions = []
    plan.decision_audit = {"source": "ai", "ai_status": "ai_accepted"}
    coordinator._ai_plan_current = lambda plan: True
    coordinator.entry.data.update(
        {
            CONF_EV_CONNECTED: "binary_sensor.connected",
            CONF_EV_SOC: "sensor.soc",
            CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.target",
        }
    )
    readings = coordinator.hass.states.values
    readings.update({"binary_sensor.connected": "on", "sensor.soc": "72", "sensor.target": "80"})
    live_reserved = 7.0
    coordinator.executor.ai_grid_capacity = lambda: (live_reserved, 0, 10)
    context = coordinator._last_decision_context = DecisionContext(
        created_at=now,
        plan_id=plan.plan_id,
        current_battery_soc_percent=60,
        current_ev_soc_percent=72,
        ev_target_soc_percent=80,
        ev_connected=True,
        ev_charging=True,
        input_health=InputHealth.HEALTHY,
        occupancy_state=OccupancyState.OCCUPIED,
        slots=[DecisionSlot(now, 0.045, -0.01, 4, 1, projected_ev_load_kw=7)],
        ev_evidence={"ai_reserved_ev_kw": 7},
    )
    record = {
        "start": (now - timedelta(minutes=8)).isoformat(),
        "end": (now + timedelta(minutes=20)).isoformat(),
        "intent": {"ai_vehicle_session": None, "projected_load_kw_now": 7, "target_soc_percent": 80},
    }
    coordinator.store.data["ownership"].update(
        ev_smart_charging_command_entity_id="switch.ev",
        ai_control_ends={"ev": record},
    )
    assert asyncio.run(coordinator._async_compensate_ev_auto_start(require_unowned=True)) is None
    assert not coordinator.executor.ev_auto_start_compensations
    for entity, changed in (("binary_sensor.connected", "off"), ("sensor.soc", "80"), ("sensor.target", "90")):
        initial = readings[entity]
        readings[entity] = changed
        assert not coordinator._ev_charging_matches_owned_plan(now)
        readings[entity] = initial
    context.ev_session_generation = record["intent"]["ai_vehicle_session"] = 3
    coordinator.entry.data["ev_session_generation"] = 3
    live_reserved = 0
    assert not coordinator._ev_charging_matches_owned_plan(now)
    live_reserved = 7.1
    coordinator.entry.data["ev_session_generation"] = 4
    assert not coordinator._ev_charging_matches_owned_plan(now)
    coordinator.entry.data["ev_session_generation"] = 3
    context.ev_evidence["ai_reserved_ev_kw"] = 7.1
    assert not coordinator._ev_charging_matches_owned_plan(now)
    context.slots[0].projected_ev_load_kw = 7.1
    assert coordinator._ev_charging_matches_owned_plan(now)
    assert not coordinator._ev_charging_matches_owned_plan(now + timedelta(minutes=6))
    coordinator._ai_plan_current = lambda plan: False
    assert not coordinator._ev_charging_matches_owned_plan(now)
    coordinator._ai_plan_current = lambda plan: True
    context.ev_session_generation = 4
    assert not coordinator._ev_charging_matches_owned_plan(now)
    coordinator.entry.data["ev_session_generation"] = 4
    context.current_ev_soc_percent = 73
    assert coordinator._ev_charging_matches_owned_plan(now)
    coordinator._ev_unplug_generation = 1
    assert not coordinator._ev_charging_matches_owned_plan(now)
    coordinator._ev_reconciled_unplug_generation = 1
    coordinator._ev_restore_allowed = lambda: False
    assert not coordinator._ev_charging_matches_owned_plan(now)
    coordinator._ev_restore_allowed = lambda: True
    record["end"] = now.isoformat()
    assert not coordinator._ev_charging_matches_owned_plan(now)


@pytest.mark.parametrize("successor_minutes", [4, 30])
def test_owned_local_price_forces_expiry_and_grace_checks(monkeypatch, successor_minutes):
    from test_executor import _context

    now = datetime(2026, 11, 4, 12, tzinfo=UTC)
    boundary = now + timedelta(minutes=2)
    clock = [now]
    timers = []
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock[0])
    monkeypatch.setattr(
        coordinator_module, "async_call_later", lambda _, delay, cb: (timers.append((delay, cb)) or (lambda: None))
    )
    owner = _coordinator_for_runtime_services(
        options={"decision_source": "ai", "planning_interval_minutes": 5},
        store_data={
            "ownership": {
                "ai_control_ends": {
                    "daikin": {
                        "end": (now + timedelta(hours=1)).isoformat(),
                        "estimated_hvac_kw": 3,
                    }
                }
            }
        },
    )
    owner._schedule_debounced_refresh = Mock()
    owner.async_update_listeners = Mock()
    owner._last_decision_context = _context(now)
    owner._last_decision_context.climate_inputs.update(
        import_interval={"start_time": now.isoformat(), "end_time": boundary.isoformat(), "price": 0.1},
        tariff_intervals=[
            {
                "start": boundary.isoformat(),
                "price": 0.1,
                "end": (boundary + timedelta(minutes=successor_minutes)).isoformat(),
            }
        ],
    )
    owner._schedule_next_boundary_refresh()
    for minute in (2, 5, 2 + min(5, successor_minutes)):
        expected = now + timedelta(minutes=minute)
        assert timers[-1][0] == (expected - clock[0]).total_seconds()
        clock[0] = expected
        timers[-1][1](expected)
        if minute != 5:
            owner._schedule_debounced_refresh.assert_called_with(
                "interval_boundary",
                mode=coordinator_module._RefreshMode.IMMEDIATE,
                force=True,
            )
    assert owner._local_tariff_check_at is None

    # A final write confirmed after expiry with no successor requires immediate review.
    owner._last_decision_context.climate_inputs["tariff_intervals"] = []
    owner._schedule_next_boundary_refresh(plan=SimpleNamespace(created_at=now))
    assert timers[-1][0] == 0
    owner._schedule_debounced_refresh.reset_mock()
    timers[-1][1](clock[0])
    owner._schedule_debounced_refresh.assert_called_once_with(
        "interval_boundary",
        mode=coordinator_module._RefreshMode.IMMEDIATE,
        force=True,
    )
    assert timers[-1][0] > 0


def test_battery_export_toggle_changes_only_advisory_permission():
    key = "enphase_battery_export_control_enabled"
    coordinator = _coordinator_for_runtime_services(entry_data={}, options={CONF_DRY_RUN: True})
    coordinator.hass.config_entries = SimpleNamespace(
        async_update_entry=lambda entry, options: setattr(entry, "options", options),
    )

    original = dict(coordinator.entry.options)
    for requested in (True, False):
        asyncio.run(coordinator.async_set_device_control(key, requested))
        assert coordinator.entry.options == {**original, key: requested}
        assert coordinator.dry_run and not coordinator.active_control
        assert not coordinator.executor.device_restores
    assert coordinator.refresh_requested == 2


def test_local_battery_refresh_observes_other_ev_reservations(monkeypatch):
    now = datetime(2026, 6, 27, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    owner = _coordinator_for_runtime_services(
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: True,
            "enphase_battery_export_control_enabled": True,
        }
    )
    owner._schedule_plan_execution = Mock()
    owner.store.data["built_in_load_forecast"] = {"cleaning": {"ev_clean_all_chunks": True}}
    owner.executor.ai_grid_capacity = Mock(return_value=(1, 2, 5))

    async def refresh():
        owner.data = await owner._async_update_data()
        assert owner._last_decision_context.battery_export_evidence["other_ev_kw"] == 2
        assert owner._last_decision_context.battery_export_evidence["load_excludes_ev"]
        assert await owner._async_update_data() is owner.data
        owner.executor.ai_grid_capacity.return_value = (1, 4, 3)
        owner.data = await owner._async_update_data()
        assert owner._last_decision_context.battery_export_evidence["grid_limit_kw"] == 3
        assert owner._refresh_counters["computed"] == 2
        owner.data.decision_audit["battery_export"]["windows"] = [
            {
                "start": (now + timedelta(minutes=1)).isoformat(),
                "end": (now + timedelta(minutes=2)).isoformat(),
            }
        ]
        assert await owner._async_update_data() is owner.data
        monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now + timedelta(minutes=3))
        refreshed = await owner._async_update_data()
        assert refreshed is not owner.data
        assert not refreshed.decision_audit["battery_export"]["windows"]
        assert owner._refresh_counters["computed"] == 3

    asyncio.run(refresh())


@pytest.mark.parametrize("source", ["deterministic", "ai"])
def test_update_clock_rearms_without_changing_household_or_ai_policy(monkeypatch, source):
    now = datetime(2026, 10, 3, 15, 1, 42, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    cancel = Mock()
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *_: cancel)
    owner = _coordinator_for_runtime_services(
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_PLANNING_INTERVAL_MINUTES: 15,
            "decision_source": source,
        }
    )
    policy = owner.planner_options
    evidence = coordinator_module.production_evidence_fingerprint({}, owner.options)
    owner._schedule_next_boundary_refresh()
    assert owner._planning_boundary_at == now.replace(minute=15, second=0)
    for value, minute in ((2, 2), (30, 30), (0, 15)):
        owner.entry.options = {**owner.entry.options, "update_interval_minutes": value}
        asyncio.run(owner.async_handle_options_update())
        assert owner._planning_boundary_at == now.replace(minute=minute, second=0)
        assert owner.planner_options == policy
        assert coordinator_module.production_evidence_fingerprint({}, owner.options) == evidence
    assert cancel.call_count == 3
    assert not owner.executor.device_restores
    owner.entry.options["enphase_battery_export_control_enabled"] = True
    owner._schedule_next_boundary_refresh()
    assert owner._planning_boundary_at == now.replace(minute=5, second=0)
    owner.entry.options["update_interval_minutes"] = 2
    owner._schedule_next_boundary_refresh()
    assert owner._planning_boundary_at == now.replace(minute=2, second=0)


@pytest.mark.parametrize(("battery", "minutes"), [(True, 5), (False, 2)])
def test_refresh_clock_recomputes_inside_household_bucket(monkeypatch, battery, minutes):
    now = datetime(2026, 6, 27, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    owner = _coordinator_for_runtime_services(
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_PLANNING_INTERVAL_MINUTES: 15,
            CONF_DRY_RUN: True,
            "enphase_battery_export_control_enabled": battery,
            "update_interval_minutes": 30 if battery else minutes,
        }
    )
    owner._schedule_plan_execution = Mock()
    owner.executor.ai_grid_capacity = Mock(return_value=(1, 2, 5))

    async def refresh():
        owner.data = await owner._async_update_data()
        assert await owner._async_update_data() is owner.data
        monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now + timedelta(minutes=minutes))
        assert await owner._async_update_data() is not owner.data
        assert owner._refresh_counters["computed"] == 2
        if battery:
            owner.entry.options[CONF_PLANNER_ENABLED] = False
            owner.data = await owner._async_update_data()
            monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now + timedelta(minutes=10))
            assert await owner._async_update_data() is owner.data

    asyncio.run(refresh())


@pytest.mark.parametrize("source", ["ai", "deterministic"])
def test_battery_clock_catches_trade_crossed_during_initial_plan_once(monkeypatch, source):
    now = datetime(2026, 12, 22, 19, 5, 1, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    timers = []

    def later(_, delay, callback):
        timers.append((delay, callback))
        return Mock()

    monkeypatch.setattr(coordinator_module, "async_call_later", later)
    owner = _coordinator_for_runtime_services(
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_PLANNING_INTERVAL_MINUTES: 15,
            "decision_source": source,
            "enphase_battery_export_control_enabled": True,
        }
    )
    owner.data = SimpleNamespace(created_at=now - timedelta(seconds=2), actions=[], decision_audit={})
    owner._schedule_debounced_refresh = Mock()
    owner.async_update_listeners = Mock()
    owner._schedule_next_boundary_refresh()
    assert timers[0][0] == 0
    timers[0][1](now)
    owner._schedule_debounced_refresh.assert_called_once()
    assert timers[-1][0] == 299


def test_discharge_startup_recovers_owned_request_and_stops_timer(monkeypatch):
    owner = _coordinator_for_runtime_services(store_data={"battery_dispatch": {"request": {"id": "old"}}})
    cancel = Mock()
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *_: Mock())
    monkeypatch.setattr(coordinator_module.battery_discharge, "async_call_later", lambda *_: cancel)
    owner.async_start_listeners()
    assert owner.battery_stop_required
    owner._begin_shutdown()
    cancel.assert_called_once()
    assert owner.battery_check_cancel is None


@pytest.mark.parametrize(("pending", "released"), [(True, True), (True, False), (False, False)])
def test_discharge_fences_conflicting_actions_until_release(monkeypatch, pending, released):
    owner = _coordinator_for_runtime_services(options={"battery_discharge_enabled": True})
    plan = _plan("discharge")
    if pending:
        owner.store.data["battery_dispatch"] = {"request": {"id": "old"}}
        plan.actions = [_coordinated_action(plan, "profile", ActionAsset.ENPHASE, ActionKind.SET_PROFILE)]
    owner._schedule_export_retry = Mock()

    async def reconcile(*_):
        if released:
            owner.store.data["battery_dispatch"]["request"] = None

    run = AsyncMock(side_effect=reconcile)
    monkeypatch.setattr(coordinator_module.battery_discharge, "run", run)
    asyncio.run(owner._async_execute_plan_if_current(0, plan, object(), owner.options))
    run.assert_awaited_once()
    assert bool(owner.executor.evaluated[0][0].actions) is released
    assert not owner.battery_tariffs_current()


def test_discharge_refresh_preserves_native_deadline(monkeypatch):
    now = datetime(2026, 6, 27, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    end = now + timedelta(minutes=4, seconds=45)
    owner = _coordinator_for_runtime_services(
        options={CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: True, "enphase_battery_export_control_enabled": True},
        store_data={"battery_dispatch": {"request": {"end": end.isoformat()}}},
    )
    owner.executor.ai_grid_capacity = Mock(return_value=(1, 2, 5))
    owner._schedule_plan_execution = Mock()
    asyncio.run(owner._async_update_data())
    assert owner._last_decision_context.battery_export_evidence["active_discharge_end"] == end


def test_discharge_rejects_export_only_generation_change(monkeypatch):
    owner = _coordinator_for_runtime_services(options={"battery_discharge_enabled": True})
    owner._schedule_export_retry = Mock()
    owner._generation_changed_only_by_export_replan = Mock(return_value=True)

    async def check_guard(coordinator, plan, current):
        assert current()
        coordinator._refresh_generation += 1
        assert not current()

    run = AsyncMock(side_effect=check_guard)
    monkeypatch.setattr(coordinator_module.battery_discharge, "run", run)
    asyncio.run(owner._async_execute_plan_if_current(0, _plan("sale"), object(), owner.options))
    run.assert_awaited_once()


def test_discharge_fence_still_allows_zero_export_protection(monkeypatch):
    owner = _coordinator_for_runtime_services(store_data={"battery_dispatch": {"status": "unresolved"}})
    owner._schedule_export_retry = Mock()
    plan = _plan("protect")
    protect = _coordinated_action(plan, "zero", ActionAsset.ENPHASE_EXPORT_LIMIT, ActionKind.SET_EXPORT_LIMIT)
    protect.desired_state["watts"] = 0
    lift = _coordinated_action(plan, "lift", ActionAsset.ENPHASE_EXPORT_LIMIT, ActionKind.DISABLE_EXPORT_LIMIT)
    plan.actions = [lift, protect]
    asyncio.run(owner._async_execute_plan_if_current(0, plan, object(), owner.options))
    assert owner.executor.evaluated[0][0].actions == [protect]


def test_battery_schedule_coordinator_lifecycle(monkeypatch):
    owner = _coordinator_for_runtime_services(
        options={
            CONF_PLANNER_ENABLED: True,
            CONF_DRY_RUN: True,
            "enphase_battery_import_control_enabled": True,
            "battery_charge_enabled": True,
        }
    )
    owner.executor.ai_grid_capacity = Mock(return_value=(1, 0, 10))
    owner._schedule_plan_execution = Mock()
    manager = coordinator_module.battery_runtime
    runner = AsyncMock()
    monkeypatch.setattr(manager, "run", runner)
    asyncio.run(owner._async_update_data())
    assert "schedule_blocker" in owner._last_decision_context.battery_export_evidence
    owner.store.data["battery_schedule"] = {"manual": True}
    asyncio.run(owner.async_resume_control(asset="enphase"))
    runner.assert_awaited_with(owner, resume=True)
    owner._schedule_export_retry = Mock()
    plan = _plan("schedule")
    asyncio.run(owner._async_execute_plan_if_current(owner._refresh_generation, plan, object(), owner.options))
    assert runner.await_args.args[1] is plan
    owner.hass.config_entries = SimpleNamespace(
        async_update_entry=lambda entry, options: setattr(entry, "options", options),
    )
    owner.store.data["battery_schedule"] = {"operation": {"schedule_type": "cfg"}}
    runner.reset_mock()
    owner.entry.options = {**owner.entry.options, "battery_preserve_enabled": True}
    asyncio.run(owner.async_handle_options_update())
    runner.assert_not_awaited()
    asyncio.run(owner.async_set_device_control("enphase_battery_import_control_enabled", False))
    runner.assert_awaited_with(owner, release=True)
    wake = Mock()
    owner._battery_wake = wake
    owner._begin_shutdown()
    wake.assert_called_once()


@pytest.mark.parametrize("source", ["ai", "deterministic"])
@pytest.mark.parametrize(
    "mapping",
    [
        {"hvac_zone_mappings": {"switch.room": {"temperature": "sensor.reading"}}},
        {"hvac_zone_mappings": {"switch.room": {"high": "sensor.reading"}}},
        {"climate_target_high_entity": "sensor.reading"},
    ],
)
def test_small_room_or_limit_change_fences_queued_preconditioning(monkeypatch, source, mapping):
    from ai_schedule_test_helpers import start_state_listener

    async def run():
        monkeypatch.setattr(coordinator_module, "async_call_later", lambda *_: lambda: None)
        owner = _coordinator_for_runtime_services(
            entry_data=mapping,
            options={
                "decision_source": source,
                "material_change_threshold_percent": 5,
                "climate_control_enabled": True,
            },
        )
        listener = start_state_listener(owner, monkeypatch)
        generation = owner._refresh_generation
        plan = _plan("pending-room-cooling")
        start = _coordinated_action(plan, "cool", ActionAsset.DAIKIN, ActionKind.SET_HVAC)
        start.desired_state.update(phase="preconditioning", hvac_mode="cool", target_temperature=21)
        plan.actions = [start]
        async with owner._command_lock:
            owner.data = await owner._async_commit_plan_if_current(
                generation,
                plan,
                object(),
                owner.planner_options,
                execute=False,
            )
            owner._pending_plan_execution = owner._deferred_plan_execution
            drain = asyncio.create_task(owner._async_drain_plan_execution())
            await asyncio.sleep(0)
            assert not drain.done()
            # Either the room cooled below 24 or the comfort limit rose above it.
            room_sensor = "temperature" in mapping.get("hvac_zone_mappings", {}).get("switch.room", {})
            old, new = ("24.1", "23.9") if room_sensor else ("23.9", "24.1")
            listener(FakeEvent("sensor.reading", old, old))
            assert owner._refresh_generation == generation
            listener(FakeEvent("sensor.reading", old, new))
            assert owner._refresh_generation > generation
        await drain
        assert not owner.executor.evaluated
        owner._debounce_cancel()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["missing", "recovered", "lease", "stale"])
def test_startup_meter_deadline(monkeypatch, case):
    async def run():
        now = coordinator_module.dt_util.utcnow()
        coordinator = _coordinator_for_runtime_services(entry_data={"ev_power_entity": "sensor.power"})
        coordinator._ev_allocation_cancel = None
        coordinator._ev_allocation_deadline = now + timedelta(seconds=10 if case == "lease" else 330)
        coordinator._tearing_down = False
        coordinator.async_request_refresh = AsyncMock()
        coordinator._mark_forced_refresh = lambda *_: None
        coordinator.executor = Executor(coordinator.store)
        executor = coordinator.executor
        executor.async_restore_device_control = AsyncMock()
        executor.ev_meter_deadline_callback = coordinator._schedule_ev_meter_deadline
        executor._ev_meter_waiting = True
        pending = []
        callbacks = []
        coordinator._async_create_listener_task = lambda coroutine: pending.append(asyncio.create_task(coroutine))

        def later(hass, seconds, callback):
            callbacks.append((seconds, callback))
            return lambda: None

        monkeypatch.setattr(coordinator_module, "async_call_later", later)
        monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
        coordinator._schedule_ev_meter_deadline(now + timedelta(minutes=5))
        seconds, due = callbacks[0]
        assert seconds == (10 if case == "lease" else 300)
        now += timedelta(seconds=seconds)
        if case == "stale":
            executor._clear_meter_start()
        if case == "recovered":
            coordinator.hass.states.values["sensor.power"] = FakeState(
                "6200", {"unit_of_measurement": "W", "sampled_at_utc": now.isoformat()}, now
            )
        due(now)
        await pending.pop()
        if case in {"stale", "recovered"}:
            executor.async_restore_device_control.assert_not_awaited()
            assert callbacks[-1][0] == 30
        else:
            reason = "ev_allocation_expired" if case == "lease" else "ev_power_feedback_unavailable"
            executor.async_restore_device_control.assert_awaited_once_with("ev", reason)

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    [
        "queued",
        "expired",
        "manual",
        "wrong_car",
        "wrong_amps",
        "no_export",
        "safety",
        "later",
        "deficit",
        "no_lease",
        "unhealthy",
        "provider",
        "target",
    ],
)
def test_green_wait_queued_during_meter_confirmation(monkeypatch, case):
    """Replay the 6 A receipt, then dispatch the wait captured 528 ms earlier."""
    from test_ev_modes import CAP, GREEN, context

    ctx = context(green_net_solar_kw=1.699)
    ctx.ev_charging = ctx.ev_connected = True
    ctx.ev_vehicle_id = "car"
    ctx.input_health = InputHealth.HEALTHY
    ctx.ev_evidence["power_capability"] = replace(CAP, current=6, kw_per_unit=0.24)
    confirmed = ctx.created_at + timedelta(milliseconds=528)
    now = confirmed + timedelta(milliseconds=495)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    held = {"key": "car", "entity": CAP.entity_id, "amps": 6, "until": (confirmed + timedelta(minutes=30)).isoformat()}
    owner = _coordinator_for_runtime_services(
        entry_data={"ev_power_limit_entity": CAP.entity_id},
        options={"green_hold_minutes": 30},
        hass=FakeHass({CAP.entity_id: "6"}),
        store_data={"ev_green_runtime": held},
    )
    owner._ev_allocation_deadline = confirmed + timedelta(minutes=31)
    owner._schedule_debounced_refresh = Mock()
    plan = replace(_plan("queued-solar"), created_at=ctx.created_at)
    action = _coordinated_action(plan, "wait", ActionAsset.EV, ActionKind.EV_SCHEDULE)
    action.desired_state.update(
        vehicle_mode=GREEN, vehicle_key="car", charging_required_now=False, charging_reason="green_waiting_for_solar"
    )
    plan.actions = [action]
    if case == "expired":
        held["until"] = now.isoformat()
    if case == "manual":
        held["manual"] = True
    if case == "wrong_car":
        held["key"] = "another"
    if case == "wrong_amps":
        owner.hass.states.values[CAP.entity_id] = "32"
    if case == "no_export":
        ctx.ev_evidence.pop("green_net_solar_kw")
    if case == "safety":
        action.desired_state["ev_safety_stop"] = True
    if case == "later":
        ctx.created_at = now
    if case == "deficit":
        ctx.ev_evidence["green_deficit_kw"] = 2
    if case == "no_lease":
        owner._ev_allocation_deadline = None
    if case == "unhealthy":
        ctx.input_health = InputHealth.UNSAFE
    if case == "provider":
        plan.decision_audit["source"] = "ai"
    if case == "target":
        action.desired_state["charging_reason"] = "ev_target_reached"
    asyncio.run(owner._async_execute_plan_if_current(0, plan, ctx, owner.planner_options))
    evaluated, original = owner.executor.evaluated[0]
    assert original is ctx and plan.actions == [action]
    assert evaluated.actions == ([] if case == "queued" else [action])
    if case == "queued":
        owner._schedule_debounced_refresh.assert_called_once_with(
            "green_hold_confirmed",
            mode=coordinator_module._RefreshMode.IMMEDIATE,
            force=True,
            invalidate=False,
        )
