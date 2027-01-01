"""Tests for Home Assistant input normalization."""

from __future__ import annotations

import json
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest

from custom_components.ha_energy_planner import inputs as inputs_module
from custom_components.ha_energy_planner.const import (
    CONF_AMBER_EXPORT_PRICE,
    CONF_AMBER_IMPORT_PRICE,
    CONF_BATTERY_SOC,
    CONF_CARBON_INTENSITY_FORECAST,
    CONF_CLIMATE_TARGET_HIGH,
    CONF_CLIMATE_TARGET_LOW,
    CONF_DAIKIN_CLIMATE,
    CONF_DAIKIN_POWER,
    CONF_ENPHASE_AI_PROFILE,
    CONF_ENPHASE_FULL_BACKUP_PROFILE,
    CONF_ENPHASE_PROFILE,
    CONF_ENPHASE_SELF_CONSUMPTION_PROFILE,
    CONF_EV_CHARGER,
    CONF_EV_CHARGING,
    CONF_EV_CONNECTED,
    CONF_EV_SMART_CHARGING_READY_BY,
    CONF_EV_SMART_CHARGING_TARGET_SOC,
    CONF_EV_SOC,
    CONF_HOUSEHOLD_LOAD,
    CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES,
    CONF_PERSON_ENTITIES,
    CONF_PRICE_FRESHNESS_MINUTES,
    CONF_PV_FORECAST,
    CONF_PV_FORECAST_SECONDARY,
    CONF_PV_OBSERVED,
    CONF_WEATHER,
    DEFAULT_OPTIONS,
)
from custom_components.ha_energy_planner.forecasts import cacheable_tariff_snapshot
from custom_components.ha_energy_planner.inputs import (
    InputManager as _RawInputManager,
)
from custom_components.ha_energy_planner.inputs import (
    _attribute_value,
    _combined_confidence,
    _daylight_windows,
    _forecast_source_issued_at,
    _forecast_training_indices,
    _percent_float_or_none,
    _ready_by_time_or_none,
    _series_value,
    _state_confidence,
)
from custom_components.ha_energy_planner.load_forecast import BUCKETS_PER_DAY, FORECAST_CONTRACT_VERSION, MODEL_VERSION
from custom_components.ha_energy_planner.models import InputHealth, OccupancyState
from custom_components.ha_energy_planner.planner import DryRunPlanner

# Existing normalization scenarios use this local name for the load slot; the
# public entity contract is now the measured whole-home sensor.
CONF_BASELINE_LOAD_FORECAST = CONF_HOUSEHOLD_LOAD


def test_daylight_windows_use_local_solar_events_and_horizon(monkeypatch: Any) -> None:
    hass = FakeHass({}, "Australia/Melbourne")
    start = datetime(2026, 6, 26, 22, 0, tzinfo=UTC)
    horizon_end = datetime(2026, 6, 27, 10, 0, tzinfo=UTC)

    def event(_hass: Any, kind: str, day: Any) -> datetime:
        hour = 21 if kind == inputs_module.SUN_EVENT_SUNRISE else 7
        event_day = day - timedelta(days=1) if hour == 21 else day
        return datetime.combine(event_day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=hour)

    monkeypatch.setattr(inputs_module, "get_astral_event_date", event)

    windows = _daylight_windows(hass, start, horizon_end)

    assert windows == [
        inputs_module.DaylightWindow(
            start=datetime(2026, 6, 26, 21, 0, tzinfo=UTC),
            end=datetime(2026, 6, 27, 7, 0, tzinfo=UTC),
        )
    ]


def test_daylight_windows_skip_dates_without_solar_events(monkeypatch: Any) -> None:
    hass = FakeHass({}, "UTC")
    monkeypatch.setattr(inputs_module, "get_astral_event_date", lambda *_args: None)

    assert (
        _daylight_windows(
            hass,
            datetime(2026, 6, 27, tzinfo=UTC),
            datetime(2026, 6, 28, tzinfo=UTC),
        )
        == []
    )


def test_daylight_windows_handle_invalid_timezone_and_solar_error(monkeypatch: Any) -> None:
    hass = FakeHass({}, "Invalid/Timezone")

    def failed_event(*_args: Any) -> datetime:
        raise ValueError("solar event unavailable")

    monkeypatch.setattr(inputs_module, "get_astral_event_date", failed_event)

    assert (
        _daylight_windows(
            hass,
            datetime(2026, 6, 27, tzinfo=UTC),
            datetime(2026, 6, 28, tzinfo=UTC),
        )
        == []
    )


@dataclass(slots=True)
class FakeState:
    """Minimal HA state."""

    state: str
    attributes: dict[str, Any] = field(default_factory=dict)
    last_updated: datetime = field(default_factory=lambda: inputs_module.dt_util.utcnow())
    last_changed: datetime | None = None


class FakeStates:
    """Minimal HA state registry."""

    def __init__(self, values: dict[str, FakeState]) -> None:
        self.values = values

    def get(self, entity_id: str) -> FakeState | None:
        return self.values.get(entity_id)


class FakeHass:
    """Minimal HA object."""

    def __init__(self, values: dict[str, FakeState], time_zone: str = "UTC") -> None:
        self.states = FakeStates(values)
        self.config = SimpleNamespace(time_zone=time_zone)


def _constant_load_model(
    entity_id: str,
    value: float,
    trained_at: datetime,
    *,
    status: str = "ready",
    timezone: str = "UTC",
) -> dict[str, Any]:
    profile = [value] * BUCKETS_PER_DAY
    return {
        "model_version": MODEL_VERSION,
        "contract_version": FORECAST_CONTRACT_VERSION,
        "status": status,
        "quality_ready": status == "ready",
        "quality_failures": [] if status == "ready" else ["insufficient_training_days"],
        "safety_gates_bypassed": False,
        "source_entity_id": entity_id,
        "timezone": timezone,
        "trained_at": trained_at.isoformat(),
        "history_days": 10,
        "training_days": 9,
        "complete_days": 9,
        "fully_observed_days": 9,
        "minimum_training_day_coverage": 0.8,
        "history_coverage": 1.0,
        "validation": {
            "origin_count": 2,
            "sample_count": 192,
            "mae_kw": 0.0,
            "rmse_kw": 0.0,
            "persistence_mae_kw": 0.0,
            "upper_coverage": 1.0,
            "positive_residual_p90_kw": 0.0,
            "calibration_buffer_kw": 0.0,
        },
        "cleaning": {},
        "profiles": {
            "weekday": {"expected": profile, "upper": profile},
            "weekend": {"expected": profile, "upper": profile},
        },
    }


def InputManager(
    hass: FakeHass,
    entry_data: dict[str, Any],
    options: dict[str, Any],
    **kwargs: Any,
) -> _RawInputManager:
    """Return an input manager with a ready built-in model unless a test overrides it."""
    entity_id = entry_data.get(CONF_HOUSEHOLD_LOAD)
    state = hass.states.get(entity_id) if entity_id else None
    if "load_forecast_model" not in kwargs and state is not None:
        state.attributes.setdefault("unit_of_measurement", "kW")
        unit = str(state.attributes.get("unit_of_measurement", "kW"))
        value = inputs_module.normalize_power_kw(state.state, unit)
        if value is not None:
            now = inputs_module.dt_util.utcnow()
            kwargs["load_forecast_model"] = _constant_load_model(
                entity_id,
                value,
                now,
                timezone=hass.config.time_zone,
            )
    return _RawInputManager(hass, entry_data, options, **kwargs)


def test_builtin_load_controls_without_external_load_forecast(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, 12, tzinfo=UTC)
    monkeypatch.setattr("custom_components.ha_energy_planner.inputs.dt_util.utcnow", lambda: now)
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15}
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_HOUSEHOLD_LOAD: "sensor.house",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_PERSON_ENTITIES: "person.home",
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState("0.2", {"forecast": [0.2] * 4}, now),
            "sensor.export": FakeState("0.05", {"forecast": [0.05] * 4}, now),
            "sensor.pv": FakeState("1", {"forecast": [1.0] * 4}, now),
            "sensor.house": FakeState("1500", {"unit_of_measurement": "W"}, now),
            "sensor.battery": FakeState("50", last_updated=now),
            "person.home": FakeState("home", last_updated=now),
        }
    )

    ready = _RawInputManager(
        hass,
        entry_data,
        options,
        load_forecast_model=_constant_load_model("sensor.house", 1.5, now),
    ).build_context()
    degraded = _RawInputManager(
        hass,
        entry_data,
        options,
        load_forecast_model=_constant_load_model("sensor.house", 1.5, now - timedelta(hours=25)),
    ).build_context()
    learning = _RawInputManager(
        hass,
        entry_data,
        options,
        load_forecast_model=_constant_load_model("sensor.house", 1.5, now, status="learning"),
    ).build_context()
    stale = _RawInputManager(
        hass,
        entry_data,
        options,
        load_forecast_model=_constant_load_model("sensor.house", 1.5, now - timedelta(hours=73)),
    ).build_context()

    assert ready.input_health == InputHealth.HEALTHY
    assert ready.slots[0].baseline_load_forecast_kw == 1.5
    assert ready.slots[0].baseline_load_forecast_upper_kw == 1.5
    assert degraded.input_health == InputHealth.HEALTHY
    assert "advisory_household_load_entity_forecast_degraded" in degraded.input_issues
    assert learning.input_health == InputHealth.UNSAFE
    assert stale.input_health == InputHealth.UNSAFE


def test_builtin_load_mapping_and_recorder_failures_are_explicit(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, 12, tzinfo=UTC)
    monkeypatch.setattr("custom_components.ha_energy_planner.inputs.dt_util.utcnow", lambda: now)
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15}
    missing = _RawInputManager(FakeHass({}), {}, options)
    unavailable = _RawInputManager(
        FakeHass({"sensor.house": FakeState("unavailable")}),
        {CONF_HOUSEHOLD_LOAD: "sensor.house"},
        options,
    )
    invalid = _RawInputManager(
        FakeHass({"sensor.house": FakeState("1", {"unit_of_measurement": "kWh"})}),
        {CONF_HOUSEHOLD_LOAD: "sensor.house"},
        options,
    )
    retained_while_unavailable = _RawInputManager(
        FakeHass({"sensor.house": FakeState("unavailable")}),
        {CONF_HOUSEHOLD_LOAD: "sensor.house"},
        options,
        load_forecast_model=_constant_load_model("sensor.house", 1.0, now),
    )
    stale_model = _constant_load_model("sensor.house", 1.0, now - timedelta(hours=73))
    recorder_failed = _RawInputManager(
        FakeHass({"sensor.house": FakeState("1", {"unit_of_measurement": "kW"})}),
        {CONF_HOUSEHOLD_LOAD: "sensor.house"},
        options,
        load_forecast_model=stale_model,
        load_forecast_update_reason="load_forecast_recorder_unavailable:RuntimeError",
    )
    fresh_failed_model = _constant_load_model("sensor.house", 1.0, now, status="failed")
    fresh_failed_model["unusable_since"] = (now - timedelta(hours=1)).isoformat()
    prolonged_failed_model = {**fresh_failed_model, "unusable_since": (now - timedelta(hours=73)).isoformat()}
    fresh_failed = _RawInputManager(
        FakeHass({"sensor.house": FakeState("1", {"unit_of_measurement": "kW"})}),
        {CONF_HOUSEHOLD_LOAD: "sensor.house"},
        options,
        load_forecast_model=fresh_failed_model,
    )
    prolonged_failed = _RawInputManager(
        FakeHass({"sensor.house": FakeState("1", {"unit_of_measurement": "kW"})}),
        {CONF_HOUSEHOLD_LOAD: "sensor.house"},
        options,
        load_forecast_model=prolonged_failed_model,
    )
    history_limited = _RawInputManager(
        FakeHass({"sensor.house": FakeState("1", {"unit_of_measurement": "kW"})}),
        {CONF_HOUSEHOLD_LOAD: "sensor.house"},
        options,
        load_forecast_model=fresh_failed_model,
        load_forecast_update_reason="load_forecast_history_limit_exceeded:LoadForecastHistoryLimitError",
    )

    assert missing._built_in_load_series(now, 1, 15)[1] == "household_load_entity_not_configured"
    assert unavailable._built_in_load_series(now, 1, 15)[1] == "household_load_entity_unavailable"
    assert invalid._built_in_load_series(now, 1, 15)[1] == "household_load_entity_non_numeric"
    retained_values, retained_issue = retained_while_unavailable._built_in_load_series(now, 1, 15)
    assert retained_values == [1.0] * 4
    assert retained_issue == "household_load_entity_unavailable"
    assert retained_while_unavailable.load_forecast_details["status"] == "ready"
    assert recorder_failed._built_in_load_series(now, 1, 15)[1] == "household_load_entity_recorder_unavailable"
    assert fresh_failed._built_in_load_series(now, 1, 15)[1] == "household_load_entity_forecast_unusable"
    assert prolonged_failed._built_in_load_series(now, 1, 15)[1] == "household_load_entity_forecast_failed"
    assert history_limited._built_in_load_series(now, 1, 15)[1] == "household_load_entity_history_limit_exceeded"

    unclean_recent = _RawInputManager(
        FakeHass(
            {
                "sensor.house": FakeState("2", {"unit_of_measurement": "kW"}),
                "sensor.ev": FakeState("unavailable"),
                "sensor.hvac": FakeState("unavailable"),
            }
        ),
        {
            CONF_HOUSEHOLD_LOAD: "sensor.house",
            CONF_EV_CHARGING: "sensor.ev",
            CONF_DAIKIN_POWER: "sensor.hvac",
        },
        options,
        load_forecast_model=_constant_load_model("sensor.house", 1.0, now),
    )
    unclean_recent._built_in_load_series(now, 1, 15)
    assert unclean_recent.load_forecast_details["recent_correction_factor"] == 1.0

    normalized_hvac = _RawInputManager(
        FakeHass(
            {
                "sensor.house": FakeState("2", {"unit_of_measurement": "kW"}),
                "sensor.hvac": FakeState("1500", {"unit_of_measurement": "W"}),
            }
        ),
        {
            CONF_HOUSEHOLD_LOAD: "sensor.house",
            CONF_DAIKIN_POWER: "sensor.hvac",
        },
        options,
        load_forecast_model=_constant_load_model("sensor.house", 1.0, now),
    )
    normalized_hvac._built_in_load_series(now, 1, 15)
    assert normalized_hvac.load_forecast_details["recent_correction_factor"] == 0.75


@pytest.mark.parametrize("outage_seconds", [0, 599])
def test_builtin_load_uses_ready_model_during_short_known_outage(
    outage_seconds: int,
) -> None:
    now = datetime(2026, 8, 25, tzinfo=UTC)
    manager = _RawInputManager(
        FakeHass(
            {
                "sensor.house": FakeState(
                    "unavailable",
                    last_changed=now - timedelta(seconds=outage_seconds),
                )
            }
        ),
        {CONF_HOUSEHOLD_LOAD: "sensor.house"},
        {
            **DEFAULT_OPTIONS,
            CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES: 10,
            "planning_horizon_hours": 1,
            "planning_interval_minutes": 15,
        },
        load_forecast_model=_constant_load_model("sensor.house", 1.0, now),
    )

    values, issue = manager._built_in_load_series(now, 1, 15)

    assert values == [1.0] * 4
    assert issue == "household_load_model_fallback_active"
    assert manager.load_forecast_details["fallback_applied"] is True
    assert manager.load_forecast_details["current_correction_applied"] is False
    assert manager.load_forecast_details["live_source_outage_seconds"] == outage_seconds
    assert manager.load_forecast_details["fallback_status"] == "active"
    assert manager.load_forecast_details["fallback_reason"] == "model_covering_outage"
    assert manager.load_forecast_details["fallback_remaining_seconds"] == 600 - outage_seconds
    assert "covering a temporary" in manager.load_forecast_details["fallback_summary"]
    assert manager.forecast_confidence_details[-1]["confidence"] == 0.65
    assert manager._health_from_issues([issue]) == InputHealth.DEGRADED


def test_builtin_load_fails_closed_at_grace_boundary_and_for_wrong_model() -> None:
    now = datetime(2026, 8, 25, tzinfo=UTC)
    options = {
        **DEFAULT_OPTIONS,
        CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES: 10,
    }
    expired = _RawInputManager(
        FakeHass({"sensor.house": FakeState("unknown", last_changed=now - timedelta(minutes=10))}),
        {CONF_HOUSEHOLD_LOAD: "sensor.house"},
        options,
        load_forecast_model=_constant_load_model("sensor.house", 1.0, now),
    )
    wrong_timezone = _RawInputManager(
        FakeHass({"sensor.house": FakeState("unavailable", last_changed=now)}),
        {CONF_HOUSEHOLD_LOAD: "sensor.house"},
        options,
        load_forecast_model=_constant_load_model("sensor.house", 1.0, now, timezone="Australia/Sydney"),
    )

    assert expired._built_in_load_series(now, 1, 15)[1] == "household_load_entity_unavailable"
    assert wrong_timezone._built_in_load_series(now, 1, 15)[1] == "household_load_entity_unavailable"


def test_builtin_load_fallback_requires_outage_state_and_normalizes_naive_transition() -> None:
    now = datetime(2026, 8, 25, tzinfo=UTC)
    manager = _RawInputManager(
        FakeHass({}),
        {},
        {**DEFAULT_OPTIONS, CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES: 10},
    )

    invalid_state = manager._load_model_fallback_status(
        FakeState("bad", last_changed=now),
        now=now,
        source_issue="household_load_entity_unavailable",
        model_status="ready",
        expected=[1.0],
        upper=[1.2],
    )
    naive_transition = manager._load_model_fallback_status(
        FakeState("unavailable", last_changed=now.replace(tzinfo=None)),
        now=now,
        source_issue="household_load_entity_unavailable",
        model_status="ready",
        expected=[1.0],
        upper=[1.2],
    )
    future_transition = manager._load_model_fallback_status(
        FakeState("unavailable", last_changed=now + timedelta(seconds=1)),
        now=now,
        source_issue="household_load_entity_unavailable",
        model_status="ready",
        expected=[1.0],
        upper=[1.2],
    )

    assert invalid_state == (False, None, "source_non_numeric")
    assert naive_transition == (True, 0.0, "model_covering_outage")
    assert future_transition == (False, None, "outage_start_in_future")


def test_builtin_load_fallback_uses_persisted_continuous_outage_start() -> None:
    now = datetime(2026, 8, 25, tzinfo=UTC)
    manager = _RawInputManager(
        FakeHass(
            {
                "sensor.house": FakeState(
                    "unknown",
                    last_changed=now,
                )
            }
        ),
        {CONF_HOUSEHOLD_LOAD: "sensor.house"},
        {
            **DEFAULT_OPTIONS,
            CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES: 10,
        },
        load_forecast_model=_constant_load_model("sensor.house", 1.0, now),
        load_source_outage={
            "entity_id": "sensor.house",
            "started_at": (now - timedelta(minutes=11)).isoformat(),
            "last_observed_state": "unavailable",
        },
    )

    _values, issue = manager._built_in_load_series(now, 1, 15)

    assert issue == "household_load_entity_unavailable"
    assert manager.load_forecast_details["fallback_applied"] is False
    assert manager.load_forecast_details["live_source_outage_seconds"] == 660
    assert manager.load_forecast_details["fallback_status"] == "unavailable"
    assert manager.load_forecast_details["fallback_reason"] == "grace_expired"
    assert manager.load_forecast_details["fallback_remaining_seconds"] == 0

    malformed = _RawInputManager(
        manager.hass,
        manager.entry_data,
        manager.options,
        load_source_outage={
            "entity_id": "sensor.house",
            "started_at": "invalid",
        },
    )
    assert malformed._load_model_fallback_status(
        manager.hass.states.get("sensor.house"),
        now=now,
        source_issue="household_load_entity_unavailable",
        model_status="ready",
        expected=[1.0],
        upper=[1.2],
    ) == (False, None, "outage_start_unknown")

    invalidated = _RawInputManager(
        manager.hass,
        manager.entry_data,
        manager.options,
        load_source_outage={
            "entity_id": "sensor.house",
            "started_at": (now - timedelta(minutes=2)).isoformat(),
            "fallback_eligible": False,
            "invalid_reason": "household_load_non_numeric",
        },
    )
    assert invalidated._load_model_fallback_status(
        manager.hass.states.get("sensor.house"),
        now=now,
        source_issue="household_load_entity_unavailable",
        model_status="ready",
        expected=[1.0],
        upper=[1.2],
    ) == (False, None, "outage_ineligible")


def test_forecast_source_issue_time_parses_string_attribute() -> None:
    fallback = datetime(2026, 6, 27, 12, tzinfo=UTC)
    state = FakeState("1", {"issued_at": "2026-06-27T10:00:00+00:00"}, fallback)

    assert _forecast_source_issued_at(state, fallback) == datetime(2026, 6, 27, 10, tzinfo=UTC)


def _forecast_state(now: datetime, hours: int, value_key: str, value: float) -> FakeState:
    """Return an hourly timestamped forecast for coverage integration tests."""
    return FakeState(
        str(value),
        {
            "forecast_interval_minutes": 60,
            "forecast": [
                {"period_start": (now + timedelta(hours=index)).isoformat(), value_key: value} for index in range(hours)
            ],
        },
        last_updated=now,
    )


@pytest.mark.parametrize(
    ("covered_hours", "expected_health"),
    [
        (7, InputHealth.UNSAFE),
        (8, InputHealth.DEGRADED),
        (12, InputHealth.HEALTHY),
        (16, InputHealth.HEALTHY),
        (24, InputHealth.HEALTHY),
    ],
)
def test_input_manager_applies_forecast_coverage_health_thresholds(
    monkeypatch: Any,
    covered_hours: int,
    expected_health: InputHealth,
) -> None:
    now = datetime(2026, 7, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr("custom_components.ha_energy_planner.inputs.dt_util.utcnow", lambda: now)
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_PERSON_ENTITIES: "person.home",
    }
    hass = FakeHass(
        {
            "sensor.import": _forecast_state(now, covered_hours, "price", 0.2),
            "sensor.export": _forecast_state(now, covered_hours, "price", 0.05),
            "sensor.pv": _forecast_state(now, covered_hours, "power", 1.0),
            "sensor.load": _forecast_state(now, covered_hours, "load_kw", 2.0),
            "sensor.battery": FakeState("60", last_updated=now),
            "person.home": FakeState("home", last_updated=now),
        }
    )

    context = InputManager(
        hass,
        entry_data,
        {**DEFAULT_OPTIONS, "planning_horizon_hours": 24, "planning_interval_minutes": 60},
    ).build_context()

    assert context.input_health == expected_health
    if covered_hours == 7:
        from custom_components.ha_energy_planner.safety import FORCED_AREAS

        options = {
            **DEFAULT_OPTIONS,
            "planning_horizon_hours": 24,
            "planning_interval_minutes": 60,
            FORCED_AREAS: ("ev",),
        }
        forced = InputManager(hass, entry_data, options).build_context()
        assert forced.input_health != InputHealth.UNSAFE
        assert any(issue.endswith("_incomplete_horizon") for issue in forced.input_issues)
        for entity in ("sensor.import", "sensor.export", "sensor.pv"):
            series = hass.states.values[entity].attributes["forecast"]
            first = series.pop(0)
            missing = InputManager(hass, entry_data, options).build_context()
            assert missing.input_health == InputHealth.UNSAFE, entity
            series.insert(0, first)
        manager = InputManager(hass, entry_data, options)
        monkeypatch.setattr(manager, "_built_in_load_series", lambda *_: ([None] + [1.0] * 23, None))
        assert manager.build_context().input_health == InputHealth.UNSAFE
        hass.states.values["sensor.import"].attributes["restored"] = True
        assert InputManager(hass, entry_data, options).build_context().input_health == InputHealth.UNSAFE


def test_twelve_hour_coverage_in_longer_context_never_schedules_in_missing_tail(monkeypatch: Any) -> None:
    now = datetime(2026, 7, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr("custom_components.ha_energy_planner.inputs.dt_util.utcnow", lambda: now)
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_EV_SOC: "sensor.ev_soc",
        CONF_EV_CONNECTED: "binary_sensor.ev_connected",
        CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.ev_target",
        CONF_PERSON_ENTITIES: "person.home",
    }
    hass = FakeHass(
        {
            "sensor.import": _forecast_state(now, 12, "price", 0.2),
            "sensor.export": _forecast_state(now, 12, "price", 0.05),
            "sensor.pv": _forecast_state(now, 12, "power", 0.0),
            "sensor.load": _forecast_state(now, 12, "load_kw", 2.0),
            "sensor.battery": FakeState("60", last_updated=now),
            "sensor.ev_soc": FakeState("40", last_updated=now),
            "binary_sensor.ev_connected": FakeState("on", last_updated=now),
            "sensor.ev_target": FakeState("80", last_updated=now),
            "person.home": FakeState("home", last_updated=now),
        }
    )
    options = {
        **DEFAULT_OPTIONS,
        "planning_horizon_hours": 24,
        "planning_interval_minutes": 60,
        "planner_enabled": True,
        "dry_run": True,
    }
    context = InputManager(hass, entry_data, options).build_context()

    plan = DryRunPlanner(options).create_plan(context)

    assert context.input_health == InputHealth.HEALTHY
    assert all(slot.import_price is None for slot in context.slots[12:])
    charging = [entry for entry in plan.device_plans["ev"]["timeline"] if entry["state"] == "charging"]
    assert charging
    assert all(datetime.fromisoformat(entry["start"]) < now + timedelta(hours=12) for entry in charging)


def test_input_manager_uses_forecast_attributes_for_slot_values() -> None:
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15}
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_CLIMATE_TARGET_LOW: "input_number.low",
        CONF_CLIMATE_TARGET_HIGH: "input_number.high",
        CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
        CONF_ENPHASE_SELF_CONSUMPTION_PROFILE: "Self-Consumption",
        CONF_ENPHASE_FULL_BACKUP_PROFILE: "Full Backup",
        CONF_ENPHASE_PROFILE: "select.enphase_profile",
        CONF_DAIKIN_CLIMATE: "climate.daikin",
        CONF_DAIKIN_POWER: "sensor.daikin_power",
        CONF_WEATHER: "weather.home",
        CONF_PERSON_ENTITIES: "person.james,person.cath",
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState(
                "0.99",
                {"forecast": [{"price": 0.10}, {"price": 0.20}, {"price": 0.30}, {"price": 0.40}]},
            ),
            "sensor.export": FakeState("0.05", {"forecast": [0.01, 0.02, 0.03, 0.04]}),
            "sensor.pv": FakeState(
                "0",
                {"forecast": [{"watts": 500, "unit": "W"}, {"watts": 1000, "unit": "W"}]},
            ),
            "sensor.load": FakeState("1.2"),
            "sensor.battery": FakeState("55"),
            "input_number.low": FakeState("18"),
            "input_number.high": FakeState("24"),
            "select.enphase_profile": FakeState("AI Optimisation"),
            "climate.daikin": FakeState("heat", {"currentTemperature": 21.5}),
            "sensor.daikin_power": FakeState("1.7"),
            "weather.home": FakeState(
                "sunny",
                {
                    "temperature": 13.2,
                    "forecast": [
                        {"temperature": 14.0},
                        {"temperature": 16.0},
                    ],
                },
            ),
            "person.james": FakeState("home"),
            "person.cath": FakeState("not_home"),
        },
        time_zone="Australia/Melbourne",
    )

    manager = InputManager(hass, entry_data, options)
    context = manager.build_context()

    assert [slot.import_price for slot in context.slots] == [0.10, 0.20, 0.30, 0.40]
    assert [slot.export_price for slot in context.slots] == [0.01, 0.02, 0.03, 0.04]
    assert [slot.pv_forecast_kw for slot in context.slots] == [0.5, 1.0, None, None]
    assert context.input_health == InputHealth.UNSAFE
    assert "pv_forecast_entity_incomplete_horizon" in context.input_issues
    assert context.forecast_confidence == 0.5
    assert [slot.baseline_load_forecast_kw for slot in context.slots] == [1.2, 1.2, 1.2, 1.2]
    assert context.current_enphase_profile == "AI Optimisation"
    assert context.enphase_ai_profile == "AI Optimisation"
    assert context.enphase_self_consumption_profile == "Self-Consumption"
    assert context.enphase_full_backup_profile == "Full Backup"
    assert context.current_hvac_mode == "heat"
    assert context.current_hvac_temperature_c == 21.5
    assert context.current_hvac_power_kw == 1.7
    assert context.current_outdoor_temperature_c == 13.2
    assert context.local_timezone == "Australia/Melbourne"
    assert [slot.outdoor_temperature_forecast_c for slot in context.slots] == [14.0, 16.0, None, None]
    assert manager.thermal_sample(context)["hvac_power_kw"] == 1.7


def test_required_forecast_coverage_thresholds_for_amber_windows() -> None:
    now = datetime(2026, 7, 12, 0, 0, tzinfo=UTC)
    expected = {
        8: ("degraded", "amber_import_price_entity_forecast_coverage_degraded"),
        12: ("healthy", None),
        16: ("healthy", None),
        24: ("healthy", None),
    }

    for covered_hours, (classification, expected_issue) in expected.items():
        state = FakeState(
            "0.20",
            {
                "unit_of_measurement": "$/kWh",
                "forecast": [
                    {"period_start": (now + timedelta(hours=index)).isoformat(), "price": 0.1 + index / 100}
                    for index in range(covered_hours)
                ],
            },
        )
        manager = InputManager(
            FakeHass({"sensor.import": state}),
            {CONF_AMBER_IMPORT_PRICE: "sensor.import"},
            {**DEFAULT_OPTIONS, "planning_horizon_hours": 24, "planning_interval_minutes": 60},
        )

        _series, issue = manager._required_series(
            CONF_AMBER_IMPORT_PRICE,
            ("import_price", "price", "value"),
            "price",
            now,
            24,
            60,
        )

        assert issue == expected_issue
        assert manager.forecast_coverage_details[-1]["classification"] == classification
        assert manager.forecast_coverage_details[-1]["covered_hours"] == covered_hours


def test_required_forecast_under_eight_hours_remains_unsafe() -> None:
    now = datetime(2026, 7, 12, 0, 0, tzinfo=UTC)
    state = FakeState(
        "0.20",
        {
            "forecast": [
                {"period_start": (now + timedelta(hours=index)).isoformat(), "price": 0.2} for index in range(7)
            ]
        },
    )
    manager = InputManager(
        FakeHass({"sensor.import": state}),
        {CONF_AMBER_IMPORT_PRICE: "sensor.import"},
        {**DEFAULT_OPTIONS, "planning_horizon_hours": 24, "planning_interval_minutes": 60},
    )

    _series, issue = manager._required_series(
        CONF_AMBER_IMPORT_PRICE,
        ("price", "value"),
        "price",
        now,
        24,
        60,
    )

    assert issue == "amber_import_price_entity_incomplete_horizon"
    assert manager.forecast_coverage_details[-1]["classification"] == "unsafe"


@pytest.mark.parametrize(
    ("config_key", "value_keys", "value_kind"),
    [
        (CONF_AMBER_IMPORT_PRICE, ("price", "value"), "price"),
        (CONF_AMBER_EXPORT_PRICE, ("price", "value"), "price"),
        (CONF_PV_FORECAST, ("power", "value"), "power"),
    ],
)
def test_required_point_values_do_not_bypass_forecast_coverage(
    config_key: str,
    value_keys: tuple[str, ...],
    value_kind: str,
) -> None:
    now = datetime(2026, 7, 12, 0, 0, tzinfo=UTC)
    manager = InputManager(
        FakeHass({"sensor.point": FakeState("2.0", last_updated=now)}),
        {config_key: "sensor.point"},
        {**DEFAULT_OPTIONS, "planning_horizon_hours": 12, "planning_interval_minutes": 60},
    )

    series, issue = manager._required_series(config_key, value_keys, value_kind, now, 12, 60)

    assert series == [2.0, *([None] * 11)]
    assert issue == f"{config_key}_incomplete_horizon"
    assert manager.forecast_confidence_details[-1]["source"] == "point_value_only"
    assert manager.forecast_coverage_details[-1]["classification"] == "unsafe"
    assert manager.forecast_coverage_details[-1]["covered_hours"] == 1


def test_optional_carbon_point_value_retains_legacy_repeated_fallback() -> None:
    now = datetime(2026, 7, 12, 0, 0, tzinfo=UTC)
    manager = InputManager(
        FakeHass({"sensor.carbon": FakeState("450", last_updated=now)}),
        {CONF_CARBON_INTENSITY_FORECAST: "sensor.carbon"},
        {**DEFAULT_OPTIONS, "planning_horizon_hours": 2, "planning_interval_minutes": 60},
    )

    series, issue = manager._required_series(
        CONF_CARBON_INTENSITY_FORECAST,
        ("carbon_intensity", "value"),
        "carbon_intensity",
        now,
        2,
        60,
    )

    assert issue is None
    assert series == [450.0, 450.0]
    assert manager.forecast_confidence_details[-1]["source"] == "point_value_repeated"


def test_pv_today_and_tomorrow_are_stitched_across_dst_boundary() -> None:
    now = datetime(2026, 10, 3, 14, 0, tzinfo=UTC)
    manager = InputManager(
        FakeHass(
            {
                "sensor.pv_today": FakeState(
                    "0",
                    {
                        "unit_of_measurement": "kWh",
                        "detailedForecast": [
                            {"period_start": "2026-10-04T00:00:00+10:00", "pv_estimate": 1.0},
                            {"period_start": "2026-10-04T01:00:00+10:00", "pv_estimate": 2.0},
                        ],
                    },
                    last_updated=now - timedelta(hours=2),
                ),
                "sensor.pv_tomorrow": FakeState(
                    "0",
                    {
                        "unit_of_measurement": "kWh",
                        "detailedForecast": [
                            {"period_start": "2026-10-04T03:00:00+11:00", "pv_estimate": 3.0},
                            {"period_start": "2026-10-04T04:00:00+11:00", "pv_estimate": 4.0},
                        ],
                    },
                    last_updated=now - timedelta(hours=1),
                ),
            },
            time_zone="Australia/Melbourne",
        ),
        {
            CONF_PV_FORECAST: "sensor.pv_today",
            CONF_PV_FORECAST_SECONDARY: "sensor.pv_tomorrow",
        },
        {**DEFAULT_OPTIONS, "planning_horizon_hours": 4, "planning_interval_minutes": 60},
    )

    series, issue = manager._required_series(
        CONF_PV_FORECAST,
        ("pv_estimate", "value"),
        "power",
        now,
        4,
        60,
        secondary_config_key=CONF_PV_FORECAST_SECONDARY,
    )

    assert issue is None
    assert series == [1.0, 2.0, 3.0, 4.0]
    assert manager.forecast_confidence_details[-1]["source"] == "forecast_series_stitched"
    details = manager.forecast_coverage_details[-1]
    assert details["source_count"] == 2
    assert details["continuous_hours"] == 4
    assert manager._raw_forecast_series["pv_forecast_kw"] == [1.0, 2.0, None, None]
    assert manager._forecast_source_issued_at["pv_forecast_kw"] == now - timedelta(hours=2)


@pytest.mark.parametrize(
    ("secondary_attributes", "expected_status"),
    [
        ({"forecast": [3.0, 4.0]}, "untimestamped"),
        ({"forecast": [{"period_start": "0001-01-01T00:00:00+01:00", "power": 1.0}, 8, 8, 8]}, "untimestamped"),
        ({"forecast": [{"period_start": "2026-07-12T02:00:00+00:00", "power": "unknown"}, 8, 8, 8]}, "untimestamped"),
        (
            {
                "forecast": [
                    {"period_start": "2026-07-12T02:00:00", "power": 3.0},
                    {"period_start": "2026-07-12T03:00:00", "power": 4.0},
                ]
            },
            "naive_timestamps",
        ),
    ],
)
def test_secondary_pv_requires_timezone_aware_timestamps(
    secondary_attributes: dict[str, Any],
    expected_status: str,
) -> None:
    now = datetime(2026, 7, 12, 0, 0, tzinfo=UTC)
    manager = InputManager(
        FakeHass(
            {
                "sensor.primary": FakeState(
                    "1.0",
                    {
                        "forecast": [
                            {"period_start": "2026-07-12T00:00:00+00:00", "power": 1.0},
                            {"period_start": "2026-07-12T01:00:00+00:00", "power": 2.0},
                        ]
                    },
                    last_updated=now,
                ),
                "sensor.secondary": FakeState("3.0", secondary_attributes, last_updated=now),
            }
        ),
        {
            CONF_PV_FORECAST: "sensor.primary",
            CONF_PV_FORECAST_SECONDARY: "sensor.secondary",
        },
        {**DEFAULT_OPTIONS, "planning_horizon_hours": 4, "planning_interval_minutes": 60},
    )

    series, issue = manager._required_series(
        CONF_PV_FORECAST,
        ("power", "value"),
        "power",
        now,
        4,
        60,
        secondary_config_key=CONF_PV_FORECAST_SECONDARY,
    )

    assert series == [1.0, 2.0, None, None]
    assert issue == "pv_forecast_entity_incomplete_horizon"
    assert manager.forecast_coverage_details[0]["classification"] == expected_status


def test_secondary_pv_slots_are_excluded_from_primary_calibration() -> None:
    now = datetime(2026, 7, 12, 0, 0, tzinfo=UTC)
    calibration = {
        "pv_forecast_kw": {
            "model_version": 4,
            "buckets": {
                str(index): {
                    "enabled": True,
                    "uncertainty_enabled": True,
                    "factor": 0.8,
                    "lower_factor": 0.7,
                }
                for index in range(8)
            },
        }
    }
    manager = InputManager(
        FakeHass(
            {
                "sensor.primary": FakeState(
                    "1.0",
                    {
                        "forecast": [
                            {"period_start": "2026-07-12T00:00:00+00:00", "power": 1.0},
                            {"period_start": "2026-07-12T01:00:00+00:00", "power": 2.0},
                        ]
                    },
                    last_updated=now,
                ),
                "sensor.secondary": FakeState(
                    "3.0",
                    {
                        "forecast": [
                            {"period_start": "2026-07-12T02:00:00+00:00", "power": 3.0},
                            {"period_start": "2026-07-12T03:00:00+00:00", "power": 4.0},
                        ]
                    },
                    last_updated=now,
                ),
            }
        ),
        {
            CONF_PV_FORECAST: "sensor.primary",
            CONF_PV_FORECAST_SECONDARY: "sensor.secondary",
        },
        {**DEFAULT_OPTIONS, "planning_horizon_hours": 4, "planning_interval_minutes": 60},
        forecast_calibration=calibration,
    )

    series, issue = manager._required_series(
        CONF_PV_FORECAST,
        ("power", "value"),
        "power",
        now,
        4,
        60,
        secondary_config_key=CONF_PV_FORECAST_SECONDARY,
    )

    assert issue is None
    assert series == [0.8, 1.6, 3.0, 4.0]
    assert manager._conservative_forecast_series["pv_forecast_kw"] == [0.7, 1.4, 3.0, 4.0]
    assert manager._raw_forecast_series["pv_forecast_kw"] == [1.0, 2.0, None, None]


@pytest.mark.parametrize(("state", "status"), [(None, "unavailable"), ("stale", "stale")])
def test_unusable_secondary_pv_is_diagnosed_without_penalizing_healthy_primary(
    state: str | None,
    status: str,
) -> None:
    now = datetime(2026, 7, 12, 0, 0, tzinfo=UTC)
    values = {"sensor.primary": _forecast_state(now, 12, "power", 1.0)}
    if state == "stale":
        values["sensor.secondary"] = FakeState(
            "1.0",
            {"forecast": [1.0]},
            last_updated=now - timedelta(hours=4),
        )
    manager = InputManager(
        FakeHass(values),
        {
            CONF_PV_FORECAST: "sensor.primary",
            CONF_PV_FORECAST_SECONDARY: "sensor.secondary",
        },
        {
            **DEFAULT_OPTIONS,
            "planning_horizon_hours": 12,
            "planning_interval_minutes": 60,
            "forecast_freshness_minutes": 60,
        },
    )

    series, issue = manager._required_series(
        CONF_PV_FORECAST,
        ("power", "value"),
        "power",
        now,
        12,
        60,
        secondary_config_key=CONF_PV_FORECAST_SECONDARY,
    )

    assert issue is None
    assert series == [1.0] * 12
    assert manager.forecast_coverage_details[0]["config_key"] == CONF_PV_FORECAST_SECONDARY
    assert manager.forecast_coverage_details[0]["classification"] == status


def test_input_manager_reads_ev_target_sensor_and_ready_by_select(monkeypatch) -> None:
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: datetime(2026, 6, 27, tzinfo=UTC))
    options = {
        **DEFAULT_OPTIONS,
        "planner_enabled": True,
        "dry_run": False,
        "planning_horizon_hours": 1,
        "planning_interval_minutes": 15,
    }
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_EV_SOC: "sensor.ev_soc",
        CONF_EV_CONNECTED: "binary_sensor.ev_connected",
        CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.ev_target",
        CONF_EV_SMART_CHARGING_READY_BY: "select.ev_ready_by",
        CONF_PERSON_ENTITIES: ["person.james"],
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState("0.20", {"forecast": [0.20] * 4}),
            "sensor.export": FakeState("0.05", {"forecast": [0.05] * 4}),
            "sensor.pv": FakeState("1.0", {"forecast": [1.0] * 4}),
            "sensor.load": FakeState("2.0", {"forecast": [2.0] * 4}),
            "sensor.battery": FakeState("55"),
            "sensor.ev_soc": FakeState("72"),
            "binary_sensor.ev_connected": FakeState("on"),
            "sensor.ev_target": FakeState("80", {"device_class": "battery", "unit_of_measurement": "%"}),
            "select.ev_ready_by": FakeState("08:00", {"options": ["07:00", "08:00"]}),
            "person.james": FakeState("home"),
        }
    )

    context = InputManager(hass, entry_data, options).build_context()

    assert context.current_ev_soc_percent == 72
    assert context.ev_connected is True
    assert context.ev_target_soc_percent == 80
    assert context.ev_ready_by == "08:00"
    assert context.input_health == InputHealth.HEALTHY
    assert len(context.slots) > 4
    assert context.slots[-1].import_price is None
    assert context.ev_evidence["extended_forecast_issues"]

    hass.states.values["sensor.ev_target"] = FakeState("unavailable")
    unavailable_context = InputManager(hass, entry_data, options).build_context()
    unavailable_plan = DryRunPlanner(options).create_plan(unavailable_context)

    assert unavailable_context.ev_target_soc_percent is None
    assert unavailable_context.input_health == InputHealth.DEGRADED
    assert "ev_smart_charging_target_soc_entity_unavailable" in unavailable_context.input_issues
    assert not any(action.asset.value == "ev" for action in unavailable_plan.actions)


def test_input_manager_leaves_connection_unknown_without_external_entity() -> None:
    options = {
        **DEFAULT_OPTIONS,
        "planning_horizon_hours": 1,
        "planning_interval_minutes": 15,
    }
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        CONF_BATTERY_SOC: "sensor.battery",
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState("0.20", {"forecast": [0.20] * 4}),
            "sensor.export": FakeState("0.05", {"forecast": [0.05] * 4}),
            "sensor.pv": FakeState("1.0", {"forecast": [1.0] * 4}),
            "sensor.load": FakeState("2.0", {"forecast": [2.0] * 4}),
            "sensor.battery": FakeState("55"),
        }
    )

    context = InputManager(hass, entry_data, options).build_context()

    assert context.ev_connected is None


def test_input_manager_ev_helper_state_edge_cases() -> None:
    manager = InputManager(
        FakeHass(
            {
                "sensor.unavailable": FakeState("unavailable"),
                "sensor.bad_soc": FakeState("bad"),
                "sensor.high_soc": FakeState("101"),
                "select.unavailable": FakeState("unavailable"),
                "select.none": FakeState("None"),
                "select.bad_time": FakeState("25:99"),
            }
        ),
        {},
        DEFAULT_OPTIONS,
    )

    assert manager._optional_soc_state(CONF_EV_SMART_CHARGING_TARGET_SOC) == (None, None)
    manager.entry_data[CONF_EV_SMART_CHARGING_TARGET_SOC] = "sensor.unavailable"
    assert manager._optional_soc_state(CONF_EV_SMART_CHARGING_TARGET_SOC) == (
        None,
        "ev_smart_charging_target_soc_entity_unavailable",
    )
    manager.entry_data[CONF_EV_SMART_CHARGING_TARGET_SOC] = "sensor.bad_soc"
    assert manager._optional_soc_state(CONF_EV_SMART_CHARGING_TARGET_SOC) == (
        None,
        "ev_smart_charging_target_soc_entity_non_numeric",
    )
    manager.entry_data[CONF_EV_SMART_CHARGING_TARGET_SOC] = "sensor.high_soc"
    assert manager._optional_soc_state(CONF_EV_SMART_CHARGING_TARGET_SOC) == (
        None,
        "ev_smart_charging_target_soc_entity_out_of_range",
    )

    assert manager._optional_ready_by_state(CONF_EV_SMART_CHARGING_READY_BY) == (None, None)
    manager.entry_data[CONF_EV_SMART_CHARGING_READY_BY] = "select.unavailable"
    assert manager._optional_ready_by_state(CONF_EV_SMART_CHARGING_READY_BY) == (
        None,
        "ev_smart_charging_ready_by_entity_unavailable",
    )
    manager.entry_data[CONF_EV_SMART_CHARGING_READY_BY] = "select.none"
    assert manager._optional_ready_by_state(CONF_EV_SMART_CHARGING_READY_BY) == (None, None)
    manager.entry_data[CONF_EV_SMART_CHARGING_READY_BY] = "select.bad_time"
    assert manager._optional_ready_by_state(CONF_EV_SMART_CHARGING_READY_BY) == (
        None,
        "ev_smart_charging_ready_by_entity_invalid_time",
    )


def test_ev_helper_value_parsers_handle_supported_formats() -> None:
    assert _percent_float_or_none("80%") == 80
    assert _percent_float_or_none("80,5%") == 80.5
    assert _ready_by_time_or_none("") is None
    assert _ready_by_time_or_none("2026-07-05T08:15:00+10:00") == "08:15"
    assert _ready_by_time_or_none("2026-07-05Tbad") is None
    assert _ready_by_time_or_none("7:05") == "07:05"
    assert _ready_by_time_or_none("07:05:30") == "07:05"
    assert _ready_by_time_or_none("not a time") is None


def test_input_manager_converts_cent_price_point_sensors_to_dollars() -> None:
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15}
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_PERSON_ENTITIES: "person.james",
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState("12", {"unit_of_measurement": "c/kWh"}),
            "sensor.export": FakeState("5", {"unit": "c/kWh"}),
            "sensor.pv": FakeState("1.0"),
            "sensor.load": FakeState("2.0"),
            "sensor.battery": FakeState("55"),
            "person.james": FakeState("home"),
        }
    )

    context = InputManager(hass, entry_data, options).build_context()

    assert [slot.import_price for slot in context.slots] == [0.12, None, None, None]
    assert [slot.export_price for slot in context.slots] == [0.05, None, None, None]
    assert context.input_health == InputHealth.UNSAFE


def test_input_manager_normalizes_optional_power_point_sensors() -> None:
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15}
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        CONF_PV_OBSERVED: "sensor.pv_observed",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_DAIKIN_POWER: "sensor.daikin_power",
        CONF_PERSON_ENTITIES: "person.james",
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState("0.20"),
            "sensor.export": FakeState("0.05"),
            "sensor.pv": FakeState("0.002", {"unitOfMeasurement": "MW"}),
            "sensor.load": FakeState("1500", {"unitOfMeasurement": "W"}),
            "sensor.pv_observed": FakeState("0.002", {"unitOfMeasurement": "MW"}),
            "sensor.battery": FakeState("55"),
            "sensor.daikin_power": FakeState("1700", {"unitOfMeasurement": "W"}),
            "person.james": FakeState("home"),
        }
    )

    manager = InputManager(hass, entry_data, options)
    context = manager.build_context()

    assert context.current_hvac_power_kw == 1.7
    assert manager.thermal_sample(context)["hvac_power_kw"] == 1.7
    observations = manager.current_forecast_observations()
    assert observations["pv_forecast_kw"]["value"] == 2.0  # type: ignore[index]


def test_input_manager_accepts_mini_like_ev_connected_state() -> None:
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15}
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_EV_CONNECTED: "sensor.ev_connection",
        CONF_PERSON_ENTITIES: "person.james",
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState("0.20", {"forecast": [0.20] * 4}),
            "sensor.export": FakeState("0.05", {"forecast": [0.05] * 4}),
            "sensor.pv": FakeState("1.0", {"forecast": [1.0] * 4}),
            "sensor.load": FakeState("2.0", {"forecast": [2.0] * 4}),
            "sensor.battery": FakeState("55"),
            "sensor.ev_connection": FakeState("connected_not_charging"),
            "person.james": FakeState("home"),
        }
    )

    context = InputManager(hass, entry_data, options).build_context()

    assert context.ev_connected is True
    assert context.input_health == InputHealth.HEALTHY


def test_input_manager_converts_weather_current_temperature_from_fahrenheit() -> None:
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15}
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_WEATHER: "weather.home",
        CONF_PERSON_ENTITIES: "person.james",
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState("0.20", {"forecast": [0.20] * 4}),
            "sensor.export": FakeState("0.05", {"forecast": [0.05] * 4}),
            "sensor.pv": FakeState("1.0", {"forecast": [1.0] * 4}),
            "sensor.load": FakeState("2.0", {"forecast": [2.0] * 4}),
            "sensor.battery": FakeState("55"),
            "weather.home": FakeState(
                "sunny",
                {
                    "temperature": 68,
                    "temperature_unit": "F",
                    "forecast": [{"temperature": 77}],
                },
            ),
            "person.james": FakeState("home"),
        }
    )

    context = InputManager(hass, entry_data, options).build_context()

    assert context.current_outdoor_temperature_c == 20.0
    assert [slot.outdoor_temperature_forecast_c for slot in context.slots] == [25.0, None, None, None]
    assert context.input_health == InputHealth.HEALTHY


def test_input_manager_prefers_hourly_weather_service_response() -> None:
    now = datetime(2026, 8, 25, tzinfo=UTC)
    manager = _RawInputManager(
        FakeHass(
            {
                "weather.home": FakeState(
                    "sunny",
                    {"temperature": 10, "temperature_unit": "°C"},
                )
            }
        ),
        {CONF_WEATHER: "weather.home"},
        {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15},
        weather_forecast={
            "forecast": [
                {"datetime": now.isoformat(), "temperature": 14},
                {
                    "datetime": (now + timedelta(hours=1)).isoformat(),
                    "temperature": 15,
                },
            ]
        },
        weather_forecast_details={"fetch_status": "fetched"},
    )

    current, forecast, _issue = manager._optional_weather_temperatures(
        CONF_WEATHER,
        now,
        1,
        15,
    )

    assert current == 10
    assert forecast[0] == 14
    assert manager.forecast_confidence_details[-1]["source"].startswith("weather_service_hourly")


def test_input_manager_weather_fallback_diagnostics_report_actual_source_and_coverage() -> None:
    now = datetime(2026, 8, 25, tzinfo=UTC)
    failure_details = {
        "fetch_status": "failed",
        "source_type": "legacy_attributes_or_point_value",
        "failure_reason": "HomeAssistantError:unavailable",
    }
    legacy = _RawInputManager(
        FakeHass(
            {
                "weather.home": FakeState(
                    "sunny",
                    {
                        "temperature": 10,
                        "temperature_unit": "°C",
                        "forecast": [
                            {"datetime": now.isoformat(), "temperature": 14},
                            {
                                "datetime": (now + timedelta(hours=1)).isoformat(),
                                "temperature": 15,
                            },
                        ],
                    },
                )
            }
        ),
        {CONF_WEATHER: "weather.home"},
        {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15},
        weather_forecast_details=failure_details,
    )

    legacy._optional_weather_temperatures(CONF_WEATHER, now, 1, 15)

    assert legacy.weather_forecast_details["source_type"] == "legacy_entity_attributes"
    assert legacy.weather_forecast_details["point_count"] > 0
    assert legacy.weather_forecast_details["coverage_start"] == now.isoformat()
    assert legacy.weather_forecast_details["coverage_end"] is not None
    assert legacy.weather_forecast_details["failure_reason"] == "HomeAssistantError:unavailable"

    point = _RawInputManager(
        FakeHass(
            {
                "weather.home": FakeState(
                    "sunny",
                    {"temperature": 10, "temperature_unit": "°C"},
                )
            }
        ),
        {CONF_WEATHER: "weather.home"},
        {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15},
        weather_forecast_details=failure_details,
    )

    point._optional_weather_temperatures(CONF_WEATHER, now, 1, 15)

    assert point.weather_forecast_details["source_type"] == "point_value_repeated"
    assert point.weather_forecast_details["point_count"] == 1
    assert point.weather_forecast_details["covered_hours"] == 0.0


def test_input_manager_parses_camel_case_current_weather_temperature() -> None:
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15}
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_WEATHER: "weather.home",
        CONF_PERSON_ENTITIES: "person.james",
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState("0.20", {"forecast": [0.20] * 4}),
            "sensor.export": FakeState("0.05", {"forecast": [0.05] * 4}),
            "sensor.pv": FakeState("1.0", {"forecast": [1.0] * 4}),
            "sensor.load": FakeState("2.0", {"forecast": [2.0] * 4}),
            "sensor.battery": FakeState("55"),
            "weather.home": FakeState(
                "sunny",
                {
                    "nativeTemperature": 68,
                    "temperatureUnit": "F",
                    "forecast": [{"nativeTemperature": 77}],
                },
            ),
            "person.james": FakeState("home"),
        }
    )

    context = InputManager(hass, entry_data, options).build_context()

    assert context.current_outdoor_temperature_c == 20.0
    assert [slot.outdoor_temperature_forecast_c for slot in context.slots] == [25.0, None, None, None]
    assert context.input_health == InputHealth.HEALTHY


def test_input_manager_applies_enabled_forecast_calibration_to_planning_slots() -> None:
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15}
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_PERSON_ENTITIES: "person.james",
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState("0.20"),
            "sensor.export": FakeState("0.05"),
            "sensor.pv": FakeState("1.0", {"forecast": [1.0, 2.0]}),
            "sensor.load": FakeState("2.0", {"forecast": [2.0, 3.0]}),
            "sensor.battery": FakeState("55"),
            "person.james": FakeState("home"),
        }
    )
    calibration = {
        "pv_forecast_kw": {
            "model_version": 4,
            "buckets": {
                "0": {"enabled": True, "factor": 1.2, "lower_factor": 0.7},
                "1": {"enabled": True, "factor": 1.2, "lower_factor": 0.8},
            },
        },
        "baseline_load_forecast_kw": {
            "model_version": 4,
            "buckets": {
                "0": {"enabled": True, "factor": 0.8, "upper_factor": 1.3},
                "1": {"enabled": True, "factor": 0.8, "upper_factor": 1.2},
            },
        },
    }
    manager = InputManager(hass, entry_data, options, forecast_calibration=calibration)

    context = manager.build_context()

    assert [slot.pv_forecast_kw for slot in context.slots] == [1.2, 2.4, None, None]
    assert [slot.baseline_load_forecast_kw for slot in context.slots] == [2.0, 2.0, 2.0, 2.0]
    assert [slot.pv_forecast_lower_kw for slot in context.slots] == [0.7, 1.4, None, None]
    assert [slot.baseline_load_forecast_upper_kw for slot in context.slots] == [2.0, 2.0, 2.0, 2.0]
    assert context.input_health == InputHealth.UNSAFE
    assert all(slot["pv_forecast_kw_issued_at"] <= slot["valid_at"] for slot in manager.forecast_training_slots)
    assert all(
        slot["baseline_load_forecast_kw_issued_at"] <= slot["valid_at"] for slot in manager.forecast_training_slots
    )


def test_forecast_observations_use_dedicated_measured_entities_with_timestamps() -> None:
    observed_at = datetime(2026, 6, 27, 1, 2, 3, tzinfo=UTC)
    entry_data = {
        CONF_PV_FORECAST: "sensor.pv_forecast",
        CONF_PV_OBSERVED: "sensor.pv_power",
    }
    hass = FakeHass(
        {
            "sensor.pv_forecast": FakeState("99", last_updated=observed_at),
            "sensor.pv_power": FakeState("1200", {"unit_of_measurement": "W"}, observed_at),
        }
    )

    observations = InputManager(hass, entry_data, DEFAULT_OPTIONS).current_forecast_observations()

    assert observations == {"pv_forecast_kw": {"value": 1.2, "observed_at": observed_at}}


def test_forecast_observations_do_not_fall_back_to_forecast_entities() -> None:
    hass = FakeHass(
        {
            "sensor.pv_forecast": FakeState("99"),
            "sensor.load_forecast": FakeState("88"),
        }
    )
    entry_data = {
        CONF_PV_FORECAST: "sensor.pv_forecast",
    }

    assert InputManager(hass, entry_data, DEFAULT_OPTIONS).current_forecast_observations() == {
        "pv_forecast_kw": None,
    }


def test_training_slots_keep_per_source_issue_times_across_refreshes(monkeypatch: Any) -> None:
    first_now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    second_now = first_now + timedelta(minutes=5)
    pv_issued = first_now - timedelta(hours=2)
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 5}
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_HOUSEHOLD_LOAD: "sensor.load",
        CONF_BATTERY_SOC: "sensor.battery",
    }
    values = [1.0] * 12
    hass = FakeHass(
        {
            "sensor.import": FakeState("0.2", {"forecast": [0.2] * 12}, first_now),
            "sensor.export": FakeState("0.05", {"forecast": [0.05] * 12}, first_now),
            "sensor.pv": FakeState("1", {"forecast": values}, pv_issued),
            "sensor.load": FakeState("1", {"unit_of_measurement": "kW"}, first_now),
            "sensor.battery": FakeState("50", last_updated=first_now),
        }
    )
    monkeypatch.setattr("custom_components.ha_energy_planner.inputs.dt_util.utcnow", lambda: first_now)
    first = InputManager(hass, entry_data, options)
    first.build_context()
    monkeypatch.setattr("custom_components.ha_energy_planner.inputs.dt_util.utcnow", lambda: second_now)
    second = InputManager(hass, entry_data, options, load_forecast_model=first.load_forecast_model)
    second.build_context()

    second_by_time = {slot["valid_at"]: slot for slot in second.forecast_training_slots}
    first_common = next(slot for slot in first.forecast_training_slots if slot["valid_at"] in second_by_time)
    second_common = second_by_time[first_common["valid_at"]]
    assert first_common["valid_at"] == second_common["valid_at"]
    assert first_common["pv_forecast_kw_issued_at"] == second_common["pv_forecast_kw_issued_at"] == pv_issued
    assert first_common["baseline_load_forecast_kw_issued_at"] == first_now
    assert second_common["baseline_load_forecast_kw_issued_at"] == first_now


def test_forecast_training_indices_span_full_horizon_sparsely() -> None:
    indices = _forecast_training_indices(24, 5)

    assert len(indices) <= 20
    assert indices[0] == 0
    assert indices[-1] == 287
    assert 144 in indices


def test_forecast_training_indices_handles_empty_horizon() -> None:
    assert _forecast_training_indices(0, 5) == []
    assert _forecast_training_indices(1, 5, []) == []


def test_input_manager_normalizes_optional_carbon_forecast_without_making_it_required() -> None:
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15}
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        CONF_CARBON_INTENSITY_FORECAST: "sensor.carbon",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_PERSON_ENTITIES: "person.james",
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState("0.20"),
            "sensor.export": FakeState("0.05"),
            "sensor.pv": FakeState("1.0"),
            "sensor.load": FakeState("2.0"),
            "sensor.carbon": FakeState(
                "0.5",
                {"unit_of_measurement": "kgCO₂/kWh", "forecast": [0.5, 0.3, 0.2, 0.4]},
            ),
            "sensor.battery": FakeState("55"),
            "person.james": FakeState("home"),
        }
    )

    context = InputManager(hass, entry_data, options).build_context()

    assert [slot.carbon_intensity_g_per_kwh for slot in context.slots] == [500, 300, 200, 400]
    assert not any("carbon_intensity" in issue for issue in context.input_issues)


def test_unavailable_optional_forecasts_are_advisory_and_keep_source_confidence() -> None:
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15}
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        CONF_CARBON_INTENSITY_FORECAST: "sensor.carbon",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_WEATHER: "weather.home",
        CONF_PERSON_ENTITIES: "person.james",
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState("0.20", {"forecast": [0.20] * 4}),
            "sensor.export": FakeState("0.05", {"forecast": [0.05] * 4}),
            "sensor.pv": FakeState("1.0", {"forecast": [1.0] * 4}),
            "sensor.load": FakeState("2.0", {"forecast": [2.0] * 4}),
            "sensor.carbon": FakeState("unavailable"),
            "sensor.battery": FakeState("55"),
            "weather.home": FakeState("unavailable"),
            "person.james": FakeState("home"),
        }
    )

    context = InputManager(hass, entry_data, options).build_context()

    assert context.input_health == InputHealth.HEALTHY
    assert f"advisory_{CONF_CARBON_INTENSITY_FORECAST}_unavailable" in context.input_issues
    assert f"advisory_{CONF_WEATHER}_unavailable" in context.input_issues
    assert context.forecast_confidence_by_source[CONF_CARBON_INTENSITY_FORECAST] == 0.0
    assert context.forecast_confidence_by_source[CONF_WEATHER] == 0.0


def test_stale_optional_carbon_forecast_is_advisory() -> None:
    options = {
        **DEFAULT_OPTIONS,
        "planning_horizon_hours": 1,
        "planning_interval_minutes": 15,
        "forecast_freshness_minutes": 30,
    }
    old = datetime.now(UTC) - timedelta(hours=2)
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        CONF_CARBON_INTENSITY_FORECAST: "sensor.carbon",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_PERSON_ENTITIES: "person.james",
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState("0.20", {"forecast": [0.20] * 4}),
            "sensor.export": FakeState("0.05", {"forecast": [0.05] * 4}),
            "sensor.pv": FakeState("1.0", {"forecast": [1.0] * 4}),
            "sensor.load": FakeState("2.0", {"forecast": [2.0] * 4}),
            "sensor.carbon": FakeState("300", last_updated=old),
            "sensor.battery": FakeState("55"),
            "person.james": FakeState("home"),
        }
    )

    context = InputManager(hass, entry_data, options).build_context()

    assert context.input_health == InputHealth.HEALTHY
    assert f"advisory_{CONF_CARBON_INTENSITY_FORECAST}_stale" in context.input_issues


def test_forecast_source_issue_time_accepts_datetime_and_naive_fallback() -> None:
    fallback = datetime(2026, 6, 27, 12, 0)
    issued = datetime(2026, 6, 27, 9, 0, tzinfo=UTC)

    assert _forecast_source_issued_at(FakeState("1", {"issued_at": issued}), fallback) == issued
    assert _forecast_source_issued_at(FakeState("1", last_updated=fallback), fallback) == fallback.replace(tzinfo=UTC)


def test_input_manager_combines_forecast_confidence_metadata() -> None:
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15}
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_WEATHER: "weather.home",
        CONF_PERSON_ENTITIES: "person.james",
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState("0.20", {"forecast": [0.20, 0.21, 0.22, 0.23], "confidence": 0.91}),
            "sensor.export": FakeState("0.05", {"forecast": [0.05, 0.06, 0.07, 0.08], "confidence_percent": 84}),
            "sensor.pv": FakeState("1.0", {"forecast": [1.0, 2.0, 3.0, 4.0], "forecast_confidence": 0.62}),
            "sensor.load": FakeState(
                "2.0",
                {"forecast": [2.0, 2.1, 2.2, 2.3], "forecast_confidence_percent": 77},
            ),
            "sensor.battery": FakeState("55"),
            "weather.home": FakeState("sunny", {"temperature": 13.2, "forecast": [13.2, 14.0], "confidence": 0.88}),
            "person.james": FakeState("home"),
        }
    )

    manager = InputManager(hass, entry_data, options)
    context = manager.build_context()

    assert context.input_health == InputHealth.HEALTHY
    assert context.forecast_confidence == 0.44
    assert context.forecast_confidence_by_source == {
        CONF_AMBER_IMPORT_PRICE: 0.91,
        CONF_AMBER_EXPORT_PRICE: 0.84,
        CONF_PV_FORECAST: 0.62,
        CONF_BASELINE_LOAD_FORECAST: 1.0,
        CONF_WEATHER: 0.44,
    }
    assert manager.forecast_confidence_details == [
        {
            "config_key": CONF_AMBER_IMPORT_PRICE,
            "entity_id": "sensor.import",
            "source": "forecast_series",
            "confidence": 0.91,
        },
        {
            "config_key": CONF_AMBER_EXPORT_PRICE,
            "entity_id": "sensor.export",
            "source": "forecast_series",
            "confidence": 0.84,
        },
        {
            "config_key": CONF_PV_FORECAST,
            "entity_id": "sensor.pv",
            "source": "forecast_series",
            "confidence": 0.62,
        },
        {
            "config_key": CONF_BASELINE_LOAD_FORECAST,
            "entity_id": "sensor.load",
            "source": "built_in_recorder_history",
            "confidence": 1.0,
        },
        {
            "config_key": CONF_WEATHER,
            "entity_id": "weather.home",
            "source": "forecast_series_partial",
            "confidence": 0.44,
        },
    ]


def test_input_manager_marks_required_non_finite_numeric_state_unsafe() -> None:
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15}
    entry_data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_PERSON_ENTITIES: "person.james",
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState("0.20"),
            "sensor.export": FakeState("0.05"),
            "sensor.pv": FakeState("1.0"),
            "sensor.load": FakeState("2.0"),
            "sensor.battery": FakeState("nan"),
            "person.james": FakeState("home"),
        }
    )

    context = InputManager(hass, entry_data, options).build_context()

    assert context.current_battery_soc_percent is None
    assert context.input_health == InputHealth.UNSAFE
    assert "battery_soc_entity_non_numeric" in context.input_issues


def test_input_manager_reports_missing_unavailable_and_unknown_occupancy() -> None:
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15}
    hass = FakeHass(
        {
            "sensor.import": FakeState("unknown"),
            "sensor.export": FakeState("0.05"),
            "sensor.pv": FakeState("1.0"),
            "sensor.load": FakeState("2.0"),
            "sensor.battery": FakeState("55"),
            "person.james": FakeState("unavailable"),
        }
    )

    context = InputManager(
        hass,
        {
            CONF_AMBER_IMPORT_PRICE: "sensor.import",
            CONF_AMBER_EXPORT_PRICE: "sensor.export",
            CONF_PV_FORECAST: "sensor.pv",
            CONF_BASELINE_LOAD_FORECAST: "sensor.load",
            CONF_BATTERY_SOC: "sensor.battery",
            CONF_PERSON_ENTITIES: "person.james",
        },
        options,
    ).build_context()

    assert context.input_health == InputHealth.UNSAFE
    assert context.occupancy_state == OccupancyState.UNKNOWN
    assert "amber_import_price_entity_unavailable" in context.input_issues
    assert "occupancy_unknown" in context.input_issues


@pytest.mark.parametrize(
    ("status", "observed", "power_kw", "planning_state"),
    [
        ("Finishing", True, 0, False),
        ("unavailable", None, 0, False),
        ("off", False, 6, True),
    ],
)
def test_input_manager_captures_off_charger_when_charging_feedback_is_inconclusive(
    status: str,
    observed: bool | None,
    power_kw: int,
    planning_state: bool,
) -> None:
    manager = InputManager(
        FakeHass(
            {
                "switch.charger": FakeState("off"),
                "sensor.ev": FakeState(status),
                "sensor.ev_power": FakeState(str(power_kw), {"unit_of_measurement": "kW"}),
            }
        ),
        {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.ev", "ev_power_entity": "sensor.ev_power"},
        {**DEFAULT_OPTIONS, "planning_horizon_hours": 1},
    )

    context = manager.build_context()

    assert context.ev_charging is observed
    assert context.ev_charging_for_planning is planning_state


def test_input_manager_optional_state_edge_cases() -> None:
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 15}
    manager = InputManager(
        FakeHass(
            {
                "sensor.unavailable": FakeState("unavailable"),
                "sensor.bad": FakeState("bad"),
                "sensor.power": FakeState("1000", {"unitOfMeasurement": "W"}),
                "binary_sensor.no": FakeState("off"),
                "binary_sensor.unsupported": FakeState("standby"),
                "sensor.ev_connector_status": FakeState("SUSPENDED_EV"),
                "select.unavailable": FakeState("unknown"),
                "climate.unavailable": FakeState("unavailable"),
                "weather.unavailable": FakeState("unknown"),
                "weather.bad": FakeState("cloudy"),
                "person.away": FakeState("not_home"),
            }
        ),
        {
            "sensor_key": "sensor.unavailable",
            "bad_sensor_key": "sensor.bad",
            CONF_DAIKIN_POWER: "sensor.power",
            "bool_key": "binary_sensor.no",
            "bad_bool_key": "binary_sensor.unsupported",
            CONF_EV_CHARGING: "sensor.ev_connector_status",
            "string_key": "select.unavailable",
            "climate_key": "climate.unavailable",
            "weather_key": "weather.unavailable",
            "bad_weather_key": "weather.bad",
            CONF_PERSON_ENTITIES: ["person.away"],
        },
        options,
    )

    assert manager._optional_numeric_state("missing") == (None, None)
    assert manager._optional_numeric_state("sensor_key") == (None, "sensor_key_unavailable")
    assert manager._optional_numeric_state("bad_sensor_key") == (None, "bad_sensor_key_non_numeric")
    assert manager._optional_numeric_state(CONF_DAIKIN_POWER) == (1.0, None)
    assert manager._optional_bool_state("bool_key") == (False, None)
    assert manager._optional_bool_state("bad_bool_key") == (None, "bad_bool_key_unsupported_state")
    assert manager._optional_bool_state(CONF_EV_CHARGING) == (False, None)
    assert manager._optional_string_state("missing") == (None, None)
    assert manager._optional_string_state("string_key") == (None, "string_key_unavailable")
    assert manager._optional_climate_state("missing") == (None, None, None)
    assert manager._optional_climate_state("climate_key") == (None, None, "climate_key_unavailable")
    assert (
        manager._optional_weather_temperatures("weather_key", datetime(2026, 6, 27, tzinfo=UTC), 1, 15)[2]
        == "weather_key_unavailable"
    )
    bad_weather = manager._optional_weather_temperatures("bad_weather_key", datetime(2026, 6, 27, tzinfo=UTC), 1, 15)
    assert bad_weather[0] is None
    assert bad_weather[2] == "bad_weather_key_non_numeric_temperature"
    assert manager._occupancy_state() == OccupancyState.AWAY
    assert manager._list_from_config("missing") == []


def test_input_manager_required_series_and_freshness_edge_cases() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    options = {
        **DEFAULT_OPTIONS,
        "planning_horizon_hours": 1,
        "planning_interval_minutes": 15,
        "price_freshness_minutes": 30,
        "forecast_freshness_minutes": 60,
    }
    old_price = now - timedelta(hours=2)
    manager = InputManager(
        FakeHass(
            {
                "sensor.import": FakeState("bad", last_updated=old_price),
                "sensor.export": FakeState("0.05", last_updated=old_price),
                "sensor.pv": FakeState("unknown", last_updated=old_price),
                "sensor.load": FakeState("2.0", last_updated=old_price),
                "sensor.battery": FakeState("unavailable"),
            }
        ),
        {
            CONF_AMBER_IMPORT_PRICE: "sensor.import",
            CONF_AMBER_EXPORT_PRICE: "sensor.export",
            CONF_PV_FORECAST: "sensor.pv",
            CONF_BASELINE_LOAD_FORECAST: "sensor.load",
            CONF_BATTERY_SOC: "sensor.battery",
        },
        options,
    )

    assert manager._numeric_state("missing") == (None, "missing_not_configured")
    assert manager._numeric_state(CONF_BATTERY_SOC) == (None, "battery_soc_entity_unavailable")
    assert manager._required_series("missing", ("value",), "price", now, 1, 15)[1] == "missing_not_configured"
    assert (
        manager._required_series(CONF_PV_FORECAST, ("value",), "power", now, 1, 15)[1]
        == "pv_forecast_entity_unavailable"
    )
    assert (
        manager._required_series(CONF_AMBER_IMPORT_PRICE, ("value",), "price", now, 1, 15)[1]
        == "amber_import_price_entity_non_numeric"
    )
    assert "amber_import_price_entity_stale" in manager._freshness_issues(now)
    assert "pv_forecast_entity_stale" in manager._freshness_issues(now)


def test_input_manager_does_not_mark_timestamped_future_forecast_stale() -> None:
    now = datetime(2026, 6, 27, 9, 0, tzinfo=UTC)
    options = {
        **DEFAULT_OPTIONS,
        "forecast_freshness_minutes": 60,
    }
    old_update = now - timedelta(hours=4)
    manager = InputManager(
        FakeHass(
            {
                "sensor.pv": FakeState(
                    "3.0",
                    {
                        "unit_of_measurement": "kWh",
                        "detailedForecast": [
                            {"period_start": "2026-06-27T00:00:00+00:00", "pv_estimate": 0.5},
                            {"period_start": "2026-06-27T23:30:00+00:00", "pv_estimate": 0.0},
                        ],
                    },
                    last_updated=old_update,
                ),
                "sensor.load": FakeState("2.0", last_updated=old_update),
            }
        ),
        {
            CONF_PV_FORECAST: "sensor.pv",
            CONF_BASELINE_LOAD_FORECAST: "sensor.load",
        },
        options,
    )

    issues = manager._freshness_issues(now)

    assert "pv_forecast_entity_stale" not in issues
    assert "household_load_entity_stale" in issues


def test_input_manager_state_cache_and_small_helpers() -> None:
    hass = FakeHass({"sensor.value": FakeState("1", {"camelCase": 2})})
    manager = InputManager(hass, {}, DEFAULT_OPTIONS)

    first = manager._state("sensor.value")
    hass.states.values["sensor.value"] = FakeState("2")
    second = manager._state("sensor.value")

    assert first is second
    assert _series_value([], 0) is None
    assert _series_value([1.0], 3) == 1.0
    assert _attribute_value({}, "missing") is None
    assert _attribute_value({"camelCase": 2}, "camel_case") == 2
    assert _state_confidence(FakeState("0", {"confidence": "bad"}), default=0.5) == 0.5
    assert _state_confidence(FakeState("0", {"confidence_percent": 150}), default=0.5) == 1.0
    assert _combined_confidence([]) == 1.0
    assert _RawInputManager._health_from_issues(["weather_entity_unavailable"]) == InputHealth.DEGRADED
    assert _RawInputManager._health_from_issues([]) == InputHealth.HEALTHY


@pytest.mark.parametrize(
    ("at", "secondary", "stale", "series_issue"),
    [
        ("2026-09-06T23:30:00.001+10:00", "valid", False, None),
        ("2026-09-06T23:59:59+10:00", "valid", False, None),
        ("2026-09-07T00:00:00+10:00", "valid", False, None),
        ("2026-09-07T00:01:00+10:00", "valid", False, None),
        ("2026-09-06T23:45:00+10:00", "missing", False, "pv_forecast_entity_incomplete_horizon"),
        ("2026-09-07T00:00:00+10:00", "missing", True, "pv_forecast_entity_incomplete_horizon"),
        ("2026-09-07T00:00:00+10:00", "expired", True, "pv_forecast_entity_incomplete_horizon"),
        ("2026-09-07T00:00:00+10:00", "naive", True, "pv_forecast_entity_incomplete_horizon"),
        ("2026-09-07T00:00:00+10:00", "gap", True, "pv_forecast_entity_incomplete_horizon"),
        ("2026-09-07T00:00:00+10:00", "invalid", True, "pv_forecast_entity_incomplete_horizon"),
    ],
)
def test_solar_freshness_tracks_stitched_intervals_at_midnight(
    at: str,
    secondary: str,
    stale: bool,
    series_issue: str | None,
) -> None:
    now = datetime.fromisoformat(at)
    start = datetime.fromisoformat("2026-09-06T00:00:00+10:00")

    def source(day: int) -> FakeState:
        return FakeState(
            "0",
            {
                "unit_of_measurement": "kW",
                "detailedForecast": [
                    {"period_start": (start + timedelta(days=day, minutes=30 * i)).isoformat(), "pv_estimate": 0.0}
                    for i in range(48)
                ],
            },
            last_updated=start,
        )

    today, tomorrow = source(0), source(1)
    if secondary == "expired":
        tomorrow = source(0)
    elif secondary == "naive":
        for row in tomorrow.attributes["detailedForecast"]:
            row["period_start"] = row["period_start"].replace("+10:00", "")
    elif secondary == "gap":
        tomorrow.attributes["detailedForecast"] = tomorrow.attributes["detailedForecast"][2:]
    elif secondary == "invalid":
        for row in tomorrow.attributes["detailedForecast"]:
            row["pv_estimate"] = "bad"
    states = {"sensor.today": today}
    if secondary != "missing":
        states["sensor.tomorrow"] = tomorrow
    manager = _RawInputManager(
        FakeHass(states, "Australia/Melbourne"),
        {
            CONF_PV_FORECAST: "sensor.today",
            CONF_PV_FORECAST_SECONDARY: "sensor.tomorrow",
        },
        {**DEFAULT_OPTIONS, "planning_interval_minutes": 15},
    )
    values, issue = manager._required_series(
        CONF_PV_FORECAST,
        ("pv_estimate", "value"),
        "power",
        now,
        12,
        15,
        secondary_config_key=CONF_PV_FORECAST_SECONDARY,
    )
    assert issue == series_issue
    assert ("pv_forecast_entity_stale" in manager._freshness_issues(now)) is stale
    if series_issue is None:
        assert values == [0.0] * 48
    else:
        assert any(value is None for value in values)


@pytest.mark.parametrize(
    ("state_value", "elapsed", "grace", "model_status", "expected", "reason"),
    [
        (None, 0, 10, "ready", [1.0], "source_missing"),
        ("2.0", 0, 10, "ready", [1.0], "live_source_available"),
        ("bad", 0, 10, "ready", [1.0], "source_non_numeric"),
        ("unavailable", 0, 0, "ready", [1.0], "grace_disabled"),
        ("unavailable", 600, 10, "ready", [1.0], "grace_expired"),
        ("unavailable", 30, 10, "degraded", [1.0], "model_not_ready"),
        ("unavailable", 30, 10, "stale", [1.0], "model_not_ready"),
        ("unavailable", 30, 10, "ready", [None], "forecast_incomplete"),
        ("unknown", 599.9999, 10, "ready", [1.0], "model_covering_outage"),
    ],
)
def test_load_fallback_reason_preserves_safety_decision(
    state_value: str | None,
    elapsed: float,
    grace: int,
    model_status: str,
    expected: list[float | None],
    reason: str,
) -> None:
    now = datetime(2026, 9, 6, tzinfo=UTC)
    state = None if state_value is None else FakeState(state_value, last_changed=now - timedelta(seconds=elapsed))
    manager = _RawInputManager(
        FakeHass({}),
        {},
        {
            **DEFAULT_OPTIONS,
            CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES: grace,
        },
    )
    active, _age, actual_reason = manager._load_model_fallback_status(
        state,
        now=now,
        source_issue=(
            None
            if state_value == "2.0"
            else "household_load_entity_non_numeric"
            if state_value == "bad"
            else "household_load_entity_unavailable"
        ),
        model_status=model_status,
        expected=expected,
        upper=[1.2],
    )
    assert actual_reason == reason
    assert active is (reason == "model_covering_outage")


def test_load_fallback_requires_verifiable_transition_time() -> None:
    now = datetime(2026, 9, 6, tzinfo=UTC)
    manager = _RawInputManager(FakeHass({}), {}, DEFAULT_OPTIONS)
    state = SimpleNamespace(state="unavailable", last_changed=None)
    assert manager._load_model_fallback_status(
        state,
        now=now,
        source_issue="household_load_entity_unavailable",
        model_status="ready",
        expected=[1.0],
        upper=[1.2],
    ) == (False, None, "outage_start_unknown")


@pytest.mark.parametrize("invalid_value", ["invalid", "nan", None])
def test_old_ordered_forecast_with_invalid_dated_record_stays_stale(invalid_value: Any) -> None:
    now = datetime(2026, 9, 6, 14, tzinfo=UTC)
    old = now - timedelta(days=2)
    state = FakeState(
        "1.0",
        {
            "unit_of_measurement": "kW",
            "forecast": [1.0] * 48 + [{"period_start": old.isoformat(), "pv_estimate": invalid_value}],
        },
        last_updated=old,
    )
    manager = _RawInputManager(
        FakeHass({"sensor.pv": state}),
        {
            CONF_PV_FORECAST: "sensor.pv",
        },
        {**DEFAULT_OPTIONS, "planning_interval_minutes": 15},
    )
    values, issue = manager._required_series(
        CONF_PV_FORECAST,
        ("pv_estimate", "value"),
        "power",
        now,
        12,
        15,
    )
    # Ordered forecasts retain normal planning support, but cannot manufacture
    # current temporal evidence to bypass their entity freshness timeout.
    assert values == [1.0] * 48
    assert issue is None
    assert "pv_forecast_entity_stale" in manager._freshness_issues(now)
    assert "pv_forecast_entity_stale" in manager._freshness_issues(now + timedelta(days=1))
    state.last_updated = now
    assert "pv_forecast_entity_stale" not in manager._freshness_issues(now)


def test_old_mixed_secondary_forecast_cannot_supply_midnight_coverage() -> None:
    now = datetime(2026, 9, 6, 14, tzinfo=UTC)
    old = now - timedelta(days=2)
    manager = _RawInputManager(
        FakeHass(
            {
                "sensor.today": FakeState(
                    "0",
                    {
                        "forecast": [
                            {"period_start": (old + timedelta(minutes=30 * i)).isoformat(), "pv_estimate": 0.0}
                            for i in range(48)
                        ]
                    },
                    last_updated=old,
                ),
                "sensor.tomorrow": FakeState(
                    "1",
                    {
                        "forecast": [1.0] * 48
                        + [
                            {"period_start": old.isoformat(), "pv_estimate": "invalid"},
                        ]
                    },
                    last_updated=old,
                ),
            }
        ),
        {
            CONF_PV_FORECAST: "sensor.today",
            CONF_PV_FORECAST_SECONDARY: "sensor.tomorrow",
        },
        {**DEFAULT_OPTIONS, "planning_interval_minutes": 15},
    )
    _values, issue = manager._required_series(
        CONF_PV_FORECAST,
        ("pv_estimate", "value"),
        "power",
        now,
        12,
        15,
        secondary_config_key=CONF_PV_FORECAST_SECONDARY,
    )
    assert issue == "pv_forecast_entity_incomplete_horizon"
    assert "pv_forecast_entity_stale" in manager._freshness_issues(now)
    assert manager.forecast_coverage_details[0]["classification"] == "stale"


@pytest.mark.parametrize("elapsed", [11, 901, 1800, 2700])
def test_owned_climate_tariffs_keep_original_grid_across_refresh_and_restart(elapsed: int) -> None:
    """An unchanged forecast must not cancel an owned cycle when wall time moves."""
    import json

    from custom_components.ha_energy_planner.models import DecisionContext, DecisionSlot
    from custom_components.ha_energy_planner.planner_hvac import _persisted_hvac_period_qualifies

    start = datetime(2026, 9, 17, 5, 0, 18, tzinfo=UTC)
    source_start = start.replace(second=0)
    forecast = [
        {
            "time": (source_start + timedelta(minutes=30 * index)).isoformat(),
            "value": 0.05 if index < 2 or index >= 12 else 0.35,
        }
        for index in range(30)
    ]
    state = FakeState("0.05", {"forecast": forecast, "unit_of_measurement": "AUD/kWh"})
    manager = _RawInputManager(
        FakeHass({"sensor.tariff": state}),
        {CONF_AMBER_IMPORT_PRICE: "sensor.tariff"},
        {**DEFAULT_OPTIONS, "planning_interval_minutes": 15},
    )
    peak = start + timedelta(hours=1)
    end = start + timedelta(hours=6)
    context = DecisionContext(
        start + timedelta(seconds=elapsed), "refresh", [], None, None, OccupancyState.OCCUPIED, InputHealth.HEALTHY
    )
    # Ownership round-trips through JSON on restart; it cannot rely on old Python objects.
    context.hvac_control = json.loads(json.dumps({"period_start": peak.isoformat()}))
    context.slots = [DecisionSlot(context.created_at, 0.05, None, None, None)]
    context.hvac_tariff_slots = manager.retained_hvac_tariff_slots(context)
    assert context.hvac_tariff_slots
    assert _persisted_hvac_period_qualifies(context, peak, end, 0.05, 0.2, 0.2)
    # Always use newly fetched evidence: a real price change must still cancel.
    forecast[2]["value"] = 0.10
    context.hvac_tariff_slots = manager.retained_hvac_tariff_slots(context)
    assert not _persisted_hvac_period_qualifies(context, peak, end, 0.05, 0.2, 0.2)
    # Nor may missing future source intervals be bridged by a remembered value.
    forecast[2]["value"] = 0.35
    forecast.pop(4)
    context.hvac_tariff_slots = manager.retained_hvac_tariff_slots(context)
    assert not _persisted_hvac_period_qualifies(context, peak, end, 0.05, 0.2, 0.2)


def test_retained_climate_tariff_evidence_fails_closed() -> None:
    from custom_components.ha_energy_planner.models import DecisionContext, DecisionSlot

    now = datetime(2026, 9, 17, 5, 0, tzinfo=UTC)
    hass = FakeHass({})
    manager = _RawInputManager(hass, {CONF_AMBER_IMPORT_PRICE: "sensor.tariff"}, DEFAULT_OPTIONS)
    context = DecisionContext(now, "test", [], None, None, OccupancyState.OCCUPIED, InputHealth.HEALTHY)
    assert manager.retained_hvac_tariff_slots(context) is None
    for peak in ["bad", "2026-09-17T05:00:00", now.isoformat()]:
        context.hvac_control = {"period_start": peak}
        assert manager.retained_hvac_tariff_slots(context) == []
    hass.states.values["sensor.tariff"] = FakeState("0.1", {"forecast": [0.1, 0.4]})
    manager = _RawInputManager(hass, {CONF_AMBER_IMPORT_PRICE: "sensor.tariff"}, DEFAULT_OPTIONS)
    assert manager.retained_hvac_tariff_slots(context) == []
    context.hvac_control["economic_policy_version"] = 1
    assert manager.retained_hvac_tariff_slots(context) is None
    context.hvac_control.pop("economic_policy_version")
    context.created_at += timedelta(minutes=1)
    context.slots = [DecisionSlot(context.created_at, 0.1, None, None, None)]
    hass.states.values["sensor.tariff"].attributes = {
        "unit_of_measurement": "AUD/kWh",
        "forecast": [
            {"time": context.created_at.isoformat(), "value": 0.1},
            {"time": (context.created_at + timedelta(minutes=30)).isoformat(), "value": 0.4},
        ],
    }
    manager = _RawInputManager(hass, {CONF_AMBER_IMPORT_PRICE: "sensor.tariff"}, DEFAULT_OPTIONS)
    slots = manager.retained_hvac_tariff_slots(context)
    assert slots and slots[0].import_price == 0.1


@pytest.mark.parametrize("worker", [False, True])
def test_retained_climate_reuses_parsed_import_forecast(monkeypatch, worker):
    import asyncio

    now = datetime(2026, 9, 17, 5, 4, tzinfo=UTC)
    valid_at = now.replace(minute=0)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    forecast = [
        {"valid_at": valid_at, "importPrice": 30, "general_price": 60},
        {"valid_at": valid_at + timedelta(minutes=30), "importPrice": 40, "general_price": 70},
    ]
    hass = FakeHass(
        {
            "sensor.tariff": FakeState(
                "0.30",
                {
                    "detailedForecast": forecast,
                    "forecast": [1.0],
                    "unit": "c/kWh",
                },
                last_updated=now,
            )
        }
    )
    hass.async_add_executor_job = asyncio.to_thread
    manager = _RawInputManager(
        hass,
        {CONF_AMBER_IMPORT_PRICE: "sensor.tariff"},
        {**DEFAULT_OPTIONS, "planning_interval_minutes": 5},
    )
    source_calls = []
    source = inputs_module.TariffForecast.source

    def count_source(tariff, interval, keys, *, boundaries=False):
        source_calls.append(boundaries)
        return source(tariff, interval, keys, boundaries=boundaries)

    monkeypatch.setattr(inputs_module.TariffForecast, "source", count_source)
    context = asyncio.run(manager.async_build_context()) if worker else manager.build_context()
    assert context is not None
    assert context.slots[0].import_price == 0.30
    assert source_calls == [True, False]
    context.hvac_control = {"period_start": valid_at.isoformat()}
    context.climate_inputs["tariff_intervals"] = []

    slots = manager.retained_hvac_tariff_slots(context)

    assert slots and slots[0].valid_at == valid_at
    assert slots[0].import_price == 0.30
    assert source_calls == [True, False]


def test_default_outage_covers_six_hours_with_added_capacity_margin_and_expires() -> None:
    now = datetime(2026, 9, 22, tzinfo=UTC)
    manager = _RawInputManager(
        FakeHass({"sensor.house": FakeState("unavailable", last_changed=now - timedelta(minutes=18))}),
        {CONF_HOUSEHOLD_LOAD: "sensor.house"},
        dict(DEFAULT_OPTIONS),
        load_forecast_model=_constant_load_model("sensor.house", 1.0, now),
    )
    _, issue = manager._built_in_load_series(now, 1, 15)
    assert issue == "household_load_model_fallback_active"
    assert manager.load_forecast_details["uncertainty_margin_kw"] == 1.0
    assert manager.load_forecast_details["fallback_remaining_seconds"] == 342 * 60
    assert min(manager._conservative_forecast_series["baseline_load_forecast_kw"]) >= 2.0
    for micros in (490, 510):
        observed = now + timedelta(minutes=341, microseconds=micros)
        _, issue = manager._built_in_load_series(observed, 1, 15)
        assert issue == "household_load_model_fallback_active"
        evidence = manager.ai_evidence(SimpleNamespace(created_at=observed), {"charge_ev": "vehicle"})
        assert evidence.fixed_until == now + timedelta(minutes=342)
    _, issue = manager._built_in_load_series(now + timedelta(minutes=342), 1, 15)
    assert issue == "household_load_entity_unavailable"
    assert manager.load_forecast_details["fallback_reason"] == "grace_expired"


def test_restored_reading_requires_live_report_even_when_load_is_unchanged() -> None:
    from homeassistant.core import State

    from custom_components.ha_energy_planner.coordinator import _updated_load_source_outage

    fixture = Path(__file__).parent / "fixtures/load_forecast/restored_then_live.json"
    restored, live = (State.from_dict(row) for row in json.loads(fixture.read_text()))
    entry = {CONF_HOUSEHOLD_LOAD: "sensor.house"}
    hass = FakeHass({"sensor.house": restored})
    outage = _updated_load_source_outage(hass, entry, {}, now=restored.last_reported)
    assert outage["started_at"] == restored.last_reported.isoformat()
    assert _RawInputManager(hass, entry, DEFAULT_OPTIONS).sampled_household_power_kw() is None
    hass.states.values["sensor.house"] = live
    now = live.last_reported
    assert _updated_load_source_outage(hass, entry, outage, now=now) == {}
    manager = _RawInputManager(
        hass, entry, DEFAULT_OPTIONS, load_forecast_model=_constant_load_model("sensor.house", 1.0, now)
    )
    assert manager._built_in_load_series(now, 1, 15)[1] is None
    assert manager._freshness_issues(now) == []
    assert manager.sampled_household_power_kw() == 1.2
    assert manager.ai_evidence(SimpleNamespace(created_at=now), {"charge_ev": "vehicle"}).meter_until == (
        now + timedelta(minutes=15)
    )


def test_meter_sample_bounds_ai_authority_despite_newer_ha_reports() -> None:
    now = datetime(2026, 10, 17, 4, tzinfo=UTC)
    sample = now - timedelta(minutes=9)
    state = FakeState("1200", {"unit_of_measurement": "W", "sampled_at_utc": sample.isoformat()}, last_updated=now)
    hass = FakeHass({"sensor.house": state, "sensor.pv": FakeState("1", last_updated=now - timedelta(days=1))})
    manager = _RawInputManager(
        hass,
        {CONF_HOUSEHOLD_LOAD: "sensor.house", CONF_PV_FORECAST: "sensor.pv"},
        {**DEFAULT_OPTIONS, "load_recovery_max_age_minutes": 10},
    )
    # An optional stale PV source contributes no fixed deadline.
    assert manager.ai_evidence(SimpleNamespace(created_at=now), {"charge_ev": "vehicle"}).fixed_until is None
    assert manager.ai_evidence(SimpleNamespace(created_at=now), {"charge_ev": "vehicle"}).meter_until == (
        now + timedelta(minutes=1)
    )


@pytest.mark.parametrize("sample_kind", ["missing", "invalid", "future"])
def test_numeric_source_without_a_valid_clock_keeps_original_fallback_deadline(sample_kind):
    from custom_components.ha_energy_planner.coordinator import _updated_load_source_outage

    now = datetime(2026, 10, 17, 4, tzinfo=UTC)
    clock = {"missing": None, "invalid": "invalid", "future": (now + timedelta(days=1)).isoformat()}[sample_kind]
    state = FakeState("1200", {"unit_of_measurement": "W", "sampled_at_utc": clock}, last_updated=now)
    hass = FakeHass({"sensor.house": state})
    entry_data = {CONF_HOUSEHOLD_LOAD: "sensor.house"}
    outage = _updated_load_source_outage(hass, entry_data, {}, now=now, options=DEFAULT_OPTIONS)
    assert outage["started_at"] == now.isoformat()
    later = now + timedelta(hours=5)
    outage = _updated_load_source_outage(hass, entry_data, dict(outage), now=later, options=DEFAULT_OPTIONS)
    manager = _RawInputManager(
        hass,
        entry_data,
        dict(DEFAULT_OPTIONS),
        load_source_outage=outage,
        load_forecast_model=_constant_load_model("sensor.house", 1.0, now),
    )
    _, issue = manager._built_in_load_series(later, 12, 15)
    assert issue == "household_load_model_fallback_active"
    assert manager.load_forecast_details["fallback_remaining_seconds"] == 3600
    assert manager.load_forecast_details["current_correction_applied"] is False


@pytest.mark.parametrize("source_state", ["unavailable", "unknown", "1200"])
def test_six_hour_fallback_survives_stale_publications_and_reload(monkeypatch, source_state):
    from custom_components.ha_energy_planner.coordinator import _updated_load_source_outage

    now = datetime(2026, 10, 17, 4, tzinfo=UTC)
    started = now - timedelta(hours=5, minutes=59)
    sample = started - timedelta(minutes=15)
    state = FakeState(
        source_state,
        {"unit_of_measurement": "W", "sampled_at_utc": sample.isoformat()},
        last_updated=now,
        last_changed=started,
    )
    hass = FakeHass({"sensor.house": state})
    entry_data = {CONF_HOUSEHOLD_LOAD: "sensor.house"}
    outage = _updated_load_source_outage(hass, entry_data, {}, now=now, options=DEFAULT_OPTIONS)
    assert outage["started_at"] == started.isoformat()
    for tick in [now, now + timedelta(seconds=59), now + timedelta(seconds=60)]:
        monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda tick=tick: tick)
        outage = _updated_load_source_outage(hass, entry_data, dict(outage), now=tick, options=DEFAULT_OPTIONS)
        manager = _RawInputManager(
            hass,
            entry_data,
            dict(DEFAULT_OPTIONS),
            load_source_outage=dict(outage),
            load_forecast_model=_constant_load_model("sensor.house", 1.0, now),
        )
        manager._built_in_load_series(tick, 12, 15)
        active = tick < started + timedelta(hours=6)
        assert manager.load_forecast_details["fallback_applied"] is active
        assert manager.load_forecast_details["current_correction_applied"] is False
        assert manager.load_forecast_details["fallback_remaining_seconds"] == max(60 - (tick - now).total_seconds(), 0)
        if active:
            assert manager._freshness_issues(tick) == []
        assert outage["started_at"] == started.isoformat()


def test_unconfirmed_numeric_sample_keeps_fallback_until_freshness_is_verified() -> None:
    now = datetime(2026, 9, 22, tzinfo=UTC)
    manager = _RawInputManager(
        FakeHass({"sensor.house": FakeState("1", attributes={"unit_of_measurement": "kW"})}),
        {CONF_HOUSEHOLD_LOAD: "sensor.house"},
        dict(DEFAULT_OPTIONS),
        load_forecast_model=_constant_load_model("sensor.house", 1.0, now),
        load_source_outage={
            "entity_id": "sensor.house",
            "started_at": (now - timedelta(minutes=18)).isoformat(),
            "fallback_eligible": True,
            "recovering": True,
        },
    )
    _, issue = manager._built_in_load_series(now, 1, 15)
    assert issue == "household_load_model_fallback_active"
    assert manager.load_forecast_details["recovery_pending"]
    assert manager.load_forecast_details["current_correction_applied"] is False


def test_single_sample_recovery_ends_fallback_immediately():
    from custom_components.ha_energy_planner.ev_resilience import recovering_load_source

    now = datetime(2026, 9, 22, tzinfo=UTC)
    state = FakeState("1", attributes={"unit_of_measurement": "kW", "sampled_at_utc": now.isoformat()})
    prior = {
        "entity_id": "sensor.house",
        "started_at": (now - timedelta(minutes=20)).isoformat(),
        "fallback_eligible": True,
        "ev_power_ceiling_kw": 4.6,
    }
    first = recovering_load_source(state, prior, "sensor.house", now)
    assert first == {}
    manager = _RawInputManager(
        FakeHass({"sensor.house": state}),
        {CONF_HOUSEHOLD_LOAD: "sensor.house"},
        {**DEFAULT_OPTIONS, CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES: 30},
        load_forecast_model=_constant_load_model("sensor.house", 1, now),
        load_source_outage=first,
    )
    _, issue = manager._built_in_load_series(now, 1, 15)
    assert issue is None
    details = manager.load_forecast_details
    assert details["recovery_stage"] == "normal"
    assert details["fallback_remaining_seconds"] is None
    assert details["uncertainty_margin_kw"] == 0
    assert not details["cost_estimates_degraded"]


def test_native_grid_retains_partial_intervals_and_exact_horizon(monkeypatch):
    now = datetime(2026, 10, 19, 9, 3, tzinfo=UTC)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    origin = now.replace(hour=9, minute=0)
    native = [
        {"start_time": (origin + timedelta(minutes=m)).isoformat(), "per_kwh": 0.1} for m in range(0, 13 * 60, 30)
    ]
    data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_HOUSEHOLD_LOAD: "sensor.house",
        CONF_BATTERY_SOC: "sensor.battery",
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState(".1", {"forecast": native}, now),
            "sensor.export": FakeState(".1", {"forecast": native}, now),
            "sensor.pv": FakeState("1", {"forecast": [1] * 48}, now),
            "sensor.house": FakeState("1", {}, now),
            "sensor.battery": FakeState("50", {}, now),
        }
    )
    calibration = {
        "pv_forecast_kw": {
            "model_version": 4,
            "buckets": {"0": {"enabled": True, "factor": 1.2}, "1": {"enabled": True, "factor": 0.8}},
        }
    }
    manager = InputManager(
        hass,
        data,
        {**DEFAULT_OPTIONS, "planning_horizon_hours": 12, "planning_interval_minutes": 15},
        forecast_calibration=calibration,
    )
    context = manager.build_context()
    assert context.slots[0].valid_at == now
    assert context.slots[0].end_at == origin + timedelta(minutes=15)
    assert context.slots[-1].end_at == now + timedelta(hours=12)
    assert context.slots[-1].end_at - context.slots[-1].valid_at == timedelta(minutes=3)
    assert len(context.slots) == 49
    assert context.slots[2].pv_forecast_kw == 1.2  # 27-minute lead, not index 2 * 15 minutes.
    assert manager.forecast_training_slots[-1]["valid_at"] == context.slots[-1].valid_at
    assert all(s.baseline_load_forecast_kw is not None for s in context.slots)
    imported = next(x for x in manager.forecast_coverage_details if x["config_key"] == CONF_AMBER_IMPORT_PRICE)
    assert imported["requested_hours"] == imported["covered_hours"] == 12
    context.hvac_control = {"period_start": (now + timedelta(hours=7)).isoformat()}
    assert manager.retained_hvac_tariff_slots(context) == context.slots
    # An export grid must not promote untimestamped import arrays to native evidence.
    hass.states.values["sensor.import"] = FakeState(".1", {"forecast": [0.1] * 48}, now)
    relative = InputManager(
        hass, data, {**DEFAULT_OPTIONS, "planning_horizon_hours": 12, "planning_interval_minutes": 15}
    )
    relative_context = relative.build_context()
    relative_context.hvac_control = dict(context.hvac_control)
    assert relative.retained_hvac_tariff_slots(relative_context) == []


def test_stale_carbon_state_uses_current_final_forecast_bucket():
    now = datetime(2026, 10, 19, tzinfo=UTC)
    state = FakeState(
        "200",
        {
            "forecast_interval_minutes": 30,
            "forecast": [{"valid_at": (now - timedelta(minutes=10)).isoformat(), "value": 200}],
        },
        now - timedelta(hours=6),
    )
    manager = InputManager(
        FakeHass({"sensor.carbon": state}), {CONF_CARBON_INTENSITY_FORECAST: "sensor.carbon"}, DEFAULT_OPTIONS
    )
    issue = f"advisory_{CONF_CARBON_INTENSITY_FORECAST}_stale"
    assert issue not in manager._freshness_issues(now)
    assert issue in manager._freshness_issues(now + timedelta(minutes=20))


@pytest.mark.parametrize("use_secondary", [False, True])
@pytest.mark.parametrize("stale_primary", [False, True])
def test_ev_horizon_extension_recomputes_the_previous_partial_tail_average(monkeypatch, use_secondary, stale_primary):
    from unittest.mock import Mock

    from custom_components.ha_energy_planner import forecasts, load_forecast

    monkeypatch.setattr(inputs_module, "uuid4", Mock(return_value=inputs_module.uuid4()))
    now = datetime(2026, 10, 19, 20, 3, tzinfo=UTC)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    origin = now.replace(minute=2)
    tariffs = [
        {"start_time": (origin + timedelta(minutes=m)).isoformat(), "per_kwh": 0.1} for m in range(0, 4 * 60, 30)
    ]
    data = {
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
        CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_HOUSEHOLD_LOAD: "sensor.house",
        CONF_BATTERY_SOC: "sensor.battery",
        CONF_EV_SOC: "sensor.soc",
        CONF_EV_CONNECTED: "binary_sensor.connected",
        CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.target",
    }
    hass = FakeHass(
        {
            "sensor.import": FakeState(".1", {"forecast": tariffs}, now),
            "sensor.export": FakeState(".1", {"forecast": tariffs}, now),
            "sensor.pv": FakeState("1", {"forecast": [1] * 20}, now),
            "sensor.house": FakeState("1", {}, now),
            "sensor.battery": FakeState("50", {}, now),
            "sensor.soc": FakeState("40", {}, now),
            "binary_sensor.connected": FakeState("on", {}, now),
            "sensor.target": FakeState("80", {}, now),
        }
    )
    if use_secondary:
        data[CONF_PV_FORECAST_SECONDARY] = "sensor.pv_secondary"
        hass.states.values["sensor.pv"] = FakeState(
            "1",
            {
                "forecast": [
                    {"valid_at": (now + timedelta(minutes=15)).isoformat(), "value": 1},
                ]
            },
            now,
        )
        hass.states.values["sensor.pv_secondary"] = FakeState(
            "2",
            {
                "forecast_interval_minutes": 30,
                "forecast": [{"valid_at": (now - timedelta(minutes=2)).isoformat(), "value": 2}],
            },
            now - timedelta(hours=6),
        )
    if stale_primary:
        hass.states.values["sensor.pv"] = FakeState(
            "1",
            {
                "forecast_interval_minutes": 30,
                "forecast": [{"valid_at": (now - timedelta(minutes=2)).isoformat(), "value": 1}],
            },
            now - timedelta(hours=6),
        )
    model = _constant_load_model("sensor.house", 1, now)
    for profile in model["profiles"].values():
        profile["expected"][21 * 4 + 1] = profile["upper"][21 * 4 + 1] = 10
    manager = InputManager(
        hass,
        data,
        {
            **DEFAULT_OPTIONS,
            "planning_interval_minutes": 15,
            "enphase_battery_export_control_enabled": True,
            "planning_horizon_hours": 1,
            "default_ready_by": "23:00",
        },
        load_forecast_model=model,
    )
    parse = Mock(wraps=inputs_module.parse_forecast_source)
    monkeypatch.setattr(inputs_module, "parse_forecast_source", parse)
    prepare_tariff = Mock(wraps=forecasts._prepare_tariff_rows)
    monkeypatch.setattr(forecasts, "_prepare_tariff_rows", prepare_tariff)
    classify = Mock(wraps=inputs_module.forecast_timestamp_status_from_state)
    monkeypatch.setattr(inputs_module, "forecast_timestamp_status_from_state", classify)
    read = Mock(wraps=hass.states.get)
    monkeypatch.setattr(hass.states, "get", read)
    average = Mock(wraps=load_forecast._profile_interval_average)
    monkeypatch.setattr(load_forecast, "_profile_interval_average", average)
    context = manager.build_context()
    tail = next(s for s in context.slots if s.valid_at == now.replace(hour=21, minute=2))
    assert tail.end_at == now.replace(hour=21, minute=17)
    assert tail.baseline_load_forecast_kw == 2.2
    assert context.battery_export_evidence["extension_unsafe"]
    # Boundary and slot prices share one row preparation per tariff entity.
    assert prepare_tariff.call_count == 2
    assert parse.call_count == 1 + use_secondary
    assert classify.call_count == use_secondary
    assert context.slots[0].pv_forecast_kw == (2.0 if use_secondary and not stale_primary else 1.0)
    assert read.call_args_list.count((("sensor.import",), {})) == 1
    assert read.call_args_list.count((("sensor.pv",), {})) == 1
    intervals = [(call.args[1], call.kwargs["interval_minutes"], call.kwargs["profile_key"])
                 for call in average.call_args_list]
    assert len(intervals) == len(set(intervals)) == 2 * (len(context.slots) + 1)
    for key in ("expected", "upper"):
        assert (tail.valid_at, 1, key) in intervals
        assert (tail.valid_at, 15, key) in intervals

    # Rebuild from a fresh snapshot without reuse to compare both horizons' results.
    forecast = inputs_module.load_forecast_from_model

    def uncached(*args, **kwargs):
        assert not kwargs.pop("interval_cache")
        return forecast(*args, **kwargs)

    monkeypatch.setattr(inputs_module, "load_forecast_from_model", uncached)
    assert manager.build_context() == context


@pytest.mark.parametrize("config_key", [CONF_AMBER_IMPORT_PRICE, CONF_PV_FORECAST, CONF_WEATHER])
def test_split_interval_confidence_measures_covered_time(config_key):
    now = datetime(2026, 10, 19, tzinfo=UTC)
    state = FakeState(
        "1",
        {
            "forecast": [
                {"valid_at": (now + timedelta(minutes=m)).isoformat(), "value": 1} for m in range(0, 12 * 60, 5)
            ]
        },
        now,
    )
    manager = InputManager(
        FakeHass({"sensor.source": state}),
        {config_key: "sensor.source"},
        {**DEFAULT_OPTIONS, "planning_interval_minutes": 15, "planning_horizon_hours": 24},
    )
    manager._slot_starts = [now + timedelta(minutes=m) for m in [*range(0, 12 * 60, 5), *range(12 * 60, 24 * 60, 15)]]
    if config_key == CONF_WEATHER:
        manager._optional_weather_temperatures(config_key, now, 24, 15)
    else:
        manager._required_series(
            config_key, ("value",), "price" if config_key == CONF_AMBER_IMPORT_PRICE else "power", now, 24, 15
        )
    assert manager.forecast_confidence_details[-1]["confidence"] == 0.5


def test_load_forecast_coverage_cannot_exceed_native_grid_horizon(monkeypatch):
    now = datetime(2026, 10, 19, 9, 3, tzinfo=UTC)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    data = {CONF_HOUSEHOLD_LOAD: "sensor.house", CONF_AMBER_IMPORT_PRICE: "sensor.import"}
    state = FakeState(
        "1",
        {
            "forecast": [
                {"valid_at": (now.replace(minute=0) + timedelta(minutes=m)).isoformat(), "price": 0.1}
                for m in range(0, 90, 30)
            ]
        },
        now,
    )
    manager = InputManager(
        FakeHass({"sensor.house": FakeState("1", {}, now), "sensor.import": state}),
        data,
        {**DEFAULT_OPTIONS, "planning_interval_minutes": 15, "planning_horizon_hours": 1},
    )
    manager.build_context()
    details = next(d for d in manager.forecast_coverage_details if d["config_key"] == CONF_HOUSEHOLD_LOAD)
    assert details["covered_hours"] == details["continuous_hours"] == 1


def test_point_sensor_confidence_uses_only_the_partial_current_interval():
    now = datetime(2026, 10, 19, tzinfo=UTC)
    manager = InputManager(
        FakeHass({"sensor.pv": FakeState("1", {}, now)}),
        {CONF_PV_FORECAST: "sensor.pv"},
        {**DEFAULT_OPTIONS, "planning_interval_minutes": 15, "planning_horizon_hours": 1},
    )
    manager._slot_starts = [now + timedelta(minutes=m) for m in [0, 2, 15, 30, 45]]
    manager._required_series(CONF_PV_FORECAST, ("value",), "power", now, 1, 15)
    assert manager.forecast_confidence_details[-1]["confidence"] == pytest.approx(0.7 * 2 / 60, abs=5e-5)


@pytest.mark.parametrize("seconds", [-0.8, 0, 9])
def test_captured_amber_inputs_share_grid_lifecycle_and_health(monkeypatch, seconds):
    import json
    from pathlib import Path

    from custom_components.ha_energy_planner.forecasts import tariff_source_intervals

    now = datetime(2026, 11, 4, 8, 0, 1, tzinfo=UTC) + timedelta(seconds=seconds)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    rows = json.loads((Path(__file__).parent / "fixtures/tariffs/amber_boundary_2026_11_04.json").read_text())
    states = {row["entity_id"]: FakeState(row["state"], row["attributes"], now) for row in rows}
    states.update(
        {
            "person.home": FakeState("home", {}, now),
            "sensor.pv": FakeState("1", {"forecast": [1] * 60}, now),
            "sensor.house": FakeState("1", {}, now),
            "sensor.battery": FakeState("50", {}, now),
        }
    )
    data = {
        CONF_PERSON_ENTITIES: ["person.home"],
        CONF_AMBER_IMPORT_PRICE: "sensor.tariff_import",
        CONF_AMBER_EXPORT_PRICE: "sensor.tariff_export",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_HOUSEHOLD_LOAD: "sensor.house",
        CONF_BATTERY_SOC: "sensor.battery",
    }
    manager = InputManager(
        FakeHass(states), data, {**DEFAULT_OPTIONS, "planning_horizon_hours": 12, "planning_interval_minutes": 15}
    )
    context = manager.build_context()
    assert context.input_health == InputHealth.HEALTHY, context.input_issues
    assert len(context.slots) == 49
    assert context.slots[-1].end_at == now + timedelta(hours=12)
    context.hvac_control = {"period_start": "2026-11-04T12:00:00+00:00"}
    assert manager.retained_hvac_tariff_slots(context) == context.slots
    native = tariff_source_intervals(states["sensor.tariff_import"], 15)
    assert context.climate_inputs["tariff_intervals"] == native
    assert {datetime.fromisoformat(row["start"]) for row in native[:24]} - {now.replace(microsecond=0, second=0)} <= {
        slot.valid_at for slot in context.slots
    }
    details = [
        row
        for row in manager.forecast_coverage_details
        if row["config_key"] in (CONF_AMBER_IMPORT_PRICE, CONF_AMBER_EXPORT_PRICE)
    ]
    assert len(details) == 2
    for row in details:
        assert row["classification"] == "healthy"
        assert row["normalized_intervals"] == 27
        assert row["source_validity"] == "declared_intervals"
        assert row["source_freshness"] == "fresh"
        assert row["next_retry_at"] is None


@pytest.mark.parametrize(
    "gap,stale,invalid,expected_retry",
    [
        (2, False, False, True),
        (3, False, False, False),
        (2, True, False, False),
        (2, False, True, False),
    ],
)
def test_tariff_gap_diagnostics_and_known_validity_retry(monkeypatch, gap, stale, invalid, expected_retry):
    origin = datetime(2026, 11, 4, 8, tzinfo=UTC)
    now = origin + timedelta(seconds=0.2)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    items = [
        {
            "start_time": (origin + timedelta(minutes=i * 30, seconds=gap)).isoformat(),
            "end_time": (origin + timedelta(minutes=(i + 1) * 30, seconds=gap)).isoformat(),
            "duration": 30,
            "per_kwh": 0.1,
        }
        for i in range(27)
    ]
    if invalid:
        items[1]["duration"] = "30"
    state = FakeState("99", {"detailedForecast": items}, now - timedelta(minutes=31 if stale else 0))
    manager = InputManager(
        FakeHass({"sensor.tariff": state}),
        {CONF_AMBER_IMPORT_PRICE: "sensor.tariff"},
        {**DEFAULT_OPTIONS, "planning_interval_minutes": 15},
    )
    context = manager.build_context()
    assert context.input_health == InputHealth.UNSAFE
    assert f"{CONF_AMBER_IMPORT_PRICE}_incomplete_horizon" in context.input_issues
    assert context.slots[0].import_price is None
    if stale:
        assert f"{CONF_AMBER_IMPORT_PRICE}_stale" in context.input_issues
    detail = next(row for row in manager.forecast_coverage_details if row["config_key"] == CONF_AMBER_IMPORT_PRICE)
    assert detail["leading_missing_slots"] > 0
    assert detail["source_validity"] == ("invalid_intervals" if invalid else "declared_intervals")
    assert detail["source_freshness"] == ("stale" if stale else "fresh")
    assert detail["next_retry_at"] == ((origin + timedelta(seconds=gap)).isoformat() if expected_retry else None)
    if expected_retry:
        boundary = origin + timedelta(seconds=gap)
        monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: boundary)
        recovered = manager.build_context()
        detail = next(row for row in manager.forecast_coverage_details if row["config_key"] == CONF_AMBER_IMPORT_PRICE)
        assert recovered.slots[0].import_price == 0.1
        assert detail["classification"] == "healthy"
        assert detail["next_retry_at"] is None


def test_stale_captured_amber_payload_cannot_make_inputs_healthy(monkeypatch):
    import json
    from pathlib import Path

    now = datetime(2026, 11, 4, 8, tzinfo=UTC)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    rows = json.loads((Path(__file__).parent / "fixtures/tariffs/amber_boundary_2026_11_04.json").read_text())
    row = rows[1]
    state = FakeState(row["state"], row["attributes"], now - timedelta(minutes=31))
    manager = InputManager(
        FakeHass({"sensor.tariff": state}),
        {CONF_AMBER_IMPORT_PRICE: "sensor.tariff"},
        DEFAULT_OPTIONS,
    )
    context = manager.build_context()
    assert context.input_health == InputHealth.UNSAFE
    assert f"{CONF_AMBER_IMPORT_PRICE}_stale" in context.input_issues
    detail = next(row for row in manager.forecast_coverage_details if row["config_key"] == CONF_AMBER_IMPORT_PRICE)
    assert detail["source_freshness"] == "stale"
    assert detail["next_retry_at"] is None


@pytest.mark.parametrize("reorder_aliases", [False, True])
def test_async_tariff_capture_handles_subclass_containers(monkeypatch, reorder_aliases):
    import asyncio

    from homeassistant.core import State

    class ProviderRows(list):
        def __init__(self, rows, *, provider):
            super().__init__(rows)
            self.provider = provider

    now = datetime(2026, 11, 4, 8, tzinfo=UTC)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    debug = {}
    for _ in range(800):
        debug = {"nested": debug}
    row = OrderedDict(
        [
            ("valid_at", now),
            ("Import Price", 0.25),
            ("importPrice", 0.50),
            ("debug", debug),
        ]
    )
    tariff = State("sensor.tariff", "0.15", {"forecast": ProviderRows([row], provider="test")}, last_updated=now)
    hass = FakeHass({tariff.entity_id: tariff})

    async def async_add_executor_job(function, *args):
        if reorder_aliases:
            row.move_to_end("Import Price")
        return await asyncio.to_thread(function, *args)

    hass.async_add_executor_job = async_add_executor_job
    manager = InputManager(hass, {CONF_AMBER_IMPORT_PRICE: tariff.entity_id}, DEFAULT_OPTIONS)
    context = asyncio.run(manager.async_build_context())

    if reorder_aliases:
        assert context is None
    else:
        assert context is not None
        assert context.slots[0].import_price == 0.25


@pytest.mark.parametrize(
    ("field", "malformed"),
    [
        ("debug", "read_only_mapping"),
        ("import_price", "read_only_mapping"),
        ("import_price", "identity_only"),
        ("import_price", "broken_copy"),
    ],
)
def test_async_tariff_capture_handles_malformed_row_attributes(monkeypatch, field, malformed):
    import asyncio

    from homeassistant.core import State

    class BrokenCopy:
        def __deepcopy__(self, memo):
            raise RuntimeError("provider value cannot be copied")

    now = datetime(2026, 11, 4, 8, tzinfo=UTC)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    row = {
        "start_time": now,
        "end_time": now + timedelta(minutes=30),
        "duration": 30,
        "per_kwh": 0.25,
        "import_price": 0.25,
    }
    row[field] = {
        "read_only_mapping": lambda: MappingProxyType({"details": "from provider"}),
        "identity_only": object,
        "broken_copy": BrokenCopy,
    }[malformed]()
    tariff = State("sensor.tariff", "0.15", {"forecast": [row]}, last_updated=now)
    hass = FakeHass({tariff.entity_id: tariff})

    async def async_add_executor_job(function, *args):
        captured = args[0][tariff.entity_id].attributes["forecast"][0]
        assert "debug" not in captured
        assert captured["import_price"] is not row[field]
        return await asyncio.to_thread(function, *args)

    hass.async_add_executor_job = async_add_executor_job
    manager = InputManager(hass, {CONF_AMBER_IMPORT_PRICE: tariff.entity_id}, DEFAULT_OPTIONS)
    context = asyncio.run(manager.async_build_context())

    assert context is not None
    assert context.slots[0].import_price == (0.25 if field == "debug" else None)
    assert manager.tariff_inputs_current()
    if field == "import_price":
        row[field] = 0.30
        assert not manager.tariff_inputs_current()


@pytest.mark.parametrize("copyable", [False, True])
def test_async_tariff_fingerprint_preserves_datetime_capture(monkeypatch, copyable):
    import asyncio

    class ProviderTimezone(tzinfo):
        def utcoffset(self, value):
            return timedelta(hours=10)

        def dst(self, value):
            return timedelta()

        def __deepcopy__(self, memo):
            raise ValueError("Provider timezone cannot be copied")

    now = datetime(2026, 11, 4, 8, tzinfo=UTC)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    zone = timezone(timedelta(hours=10)) if copyable else ProviderTimezone()
    start = now.astimezone(zone)
    attributes = {
        "detailedForecast": [
            {
                "start_time": start,
                "end_time": start + timedelta(minutes=5),
                "duration": 5,
                "per_kwh": 0.15,
            }
        ]
    }
    snapshot = cacheable_tariff_snapshot(attributes)
    assert snapshot is not None
    entity_id = "sensor.tariff"
    hass = FakeHass({entity_id: FakeState("0.15", attributes, last_updated=now)})
    hass.async_add_executor_job = asyncio.to_thread
    manager = InputManager(
        hass,
        {CONF_AMBER_IMPORT_PRICE: entity_id},
        {**DEFAULT_OPTIONS, "planning_interval_minutes": 5},
        fingerprint_tariffs={entity_id: snapshot},
    )

    context = asyncio.run(manager.async_build_context())

    assert context is not None
    assert context.slots[0].import_price == (0.15 if copyable else None)
    matched = set()
    assert manager.tariff_inputs_current(matched_fingerprint_entity_ids=matched)
    assert matched == ({entity_id} if copyable else set())


@pytest.mark.parametrize("field", ["unit_of_measurement", "forecast_confidence", "forecast_row_unit"])
def test_ai_tariff_identity_refuses_unverifiable_provider_values(monkeypatch, field):
    import asyncio

    class ProviderReading:
        def __init__(self, value: str | float) -> None:
            self.value = value

        def __float__(self) -> float:
            return float(self.value)

        def __str__(self) -> str:
            return str(self.value)

        def __deepcopy__(self, memo):
            return self

    now = datetime(2026, 11, 4, 8, tzinfo=UTC)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    entity = "sensor.tariff"
    attributes: dict[str, Any] = {}
    if field == "forecast_confidence":
        attributes[field] = ProviderReading(1.0)
        attributes["forecasts"] = [{"valid_at": now.isoformat(), "per_kwh": 0.25}]
    elif field == "forecast_row_unit":
        attributes["forecasts"] = [
            {
                "valid_at": now.isoformat(),
                "per_kwh": 0.25,
                "unit": ProviderReading("$/kWh"),
            }
        ]
    else:
        attributes[field] = ProviderReading("$/kWh")
    state = FakeState("0.25", attributes, last_updated=now)
    hass = FakeHass({entity: state})
    hass.async_add_executor_job = asyncio.to_thread
    manager = InputManager(
        hass,
        {CONF_AMBER_IMPORT_PRICE: entity},
        DEFAULT_OPTIONS,
        incomplete_tariff_fingerprint_entities=(entity,),
    )

    context = asyncio.run(manager.async_build_context())
    assert context is not None and context.slots[0].import_price == 0.25
    assert manager.ai_tariff_identity() is None


@pytest.mark.parametrize("native_timezone", [True, False])
def test_ai_tariff_identity_distinguishes_native_from_provider_timestamps(monkeypatch, native_timezone):
    import asyncio

    class ProviderTimezone(tzinfo):
        def utcoffset(self, value):
            return timedelta()

        def __deepcopy__(self, memo):
            return self

    now = datetime(2026, 11, 4, 8, tzinfo=UTC)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    entity = "sensor.tariff"
    stamp = now if native_timezone else now.replace(tzinfo=ProviderTimezone())
    state = FakeState("0.25", {"forecast": [{"valid_at": stamp, "per_kwh": 0.25}]}, last_updated=now)
    hass = FakeHass({entity: state})
    hass.async_add_executor_job = asyncio.to_thread
    manager = InputManager(
        hass,
        {CONF_AMBER_IMPORT_PRICE: entity},
        DEFAULT_OPTIONS,
        incomplete_tariff_fingerprint_entities=(entity,),
    )

    context = asyncio.run(manager.async_build_context())
    assert context is not None and context.slots[0].import_price == 0.25
    assert (manager.ai_tariff_identity() is not None) is native_timezone


@pytest.mark.parametrize("configured", [False, True])
def test_async_tariff_checks_read_only_configured_entities(monkeypatch, configured):
    import asyncio

    entity_id = "sensor.tariff"
    hass = FakeHass({entity_id: FakeState("0.25")} if configured else {})
    hass.async_add_executor_job = asyncio.to_thread
    read_state = hass.states.get
    reads = []

    def count_read(entity):
        reads.append(entity)
        return read_state(entity)

    monkeypatch.setattr(hass.states, "get", count_read)
    manager = InputManager(hass, {CONF_AMBER_IMPORT_PRICE: entity_id} if configured else {}, DEFAULT_OPTIONS)
    assert asyncio.run(manager.async_build_context()) is not None
    assert manager.tariff_inputs_current()
    assert "None" not in reads
    assert reads.count(entity_id) == (3 if configured else 0)


@pytest.mark.parametrize(
    ("age_at_sample", "elapsed", "current"),
    [
        (59, 2, False),
        (61, 2, True),
        (30, 2, True),
        (-1, 2, False),
        (59, 1, True),
    ],
)
def test_tariff_freshness_rechecked_after_sampling_same_state(monkeypatch, age_at_sample, elapsed, current):
    import asyncio

    from homeassistant.core import State

    now = datetime(2026, 11, 4, 8, tzinfo=UTC)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    entity = "sensor.tariff"
    state = State(entity, "0.25", last_updated=now - timedelta(seconds=age_at_sample))
    hass = FakeHass({entity: state})
    hass.async_add_executor_job = asyncio.to_thread
    entry_data = {CONF_AMBER_IMPORT_PRICE: entity}
    options = {**DEFAULT_OPTIONS, CONF_PRICE_FRESHNESS_MINUTES: 1}
    manager = InputManager(hass, entry_data, options)
    context = asyncio.run(manager.async_build_context())
    assert context is not None
    assert (f"{CONF_AMBER_IMPORT_PRICE}_stale" in context.input_issues) is (age_at_sample > 60)
    assert manager.tariff_inputs_current()

    now += timedelta(seconds=elapsed)
    assert hass.states.get(entity) is state
    assert manager.tariff_inputs_current() is current


@pytest.mark.parametrize("during_worker", [False, True])
@pytest.mark.parametrize(
    ("change", "expected_current"),
    [
        ("provider_metadata", True),
        ("payload_last_updated", True),
        ("same_update_time", True),
        ("stale_point_source", False),
        ("future_point_source", False),
        ("export_update_time_fallback", False),
        ("provider_issued_at", False),
        ("scalar", False),
        ("row", False),
        ("missing", False),
        ("appeared", False),
    ],
)
def test_async_tariff_state_replacement_compares_decision_evidence(
    monkeypatch,
    during_worker,
    change,
    expected_current,
):
    import asyncio

    from homeassistant.core import State

    now = datetime(2026, 11, 4, 8, tzinfo=UTC)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    entity = "sensor.tariff"
    attributes = {"provider_diagnostics": "initial"}
    point_source = change in {"stale_point_source", "future_point_source"}
    if not point_source:
        attributes["forecast"] = [
            {
                "start_time": now,
                "end_time": now + timedelta(minutes=30),
                "per_kwh": 0.25,
            }
        ]
        if change != "export_update_time_fallback":
            attributes["lastUpdated" if change == "payload_last_updated" else "Issued At"] = now.isoformat()
    original_time = now - timedelta(seconds=1)
    original = State(entity, "0.25", attributes, last_updated=original_time)
    hass = FakeHass({} if change == "appeared" else {entity: original})
    hass.services = SimpleNamespace(has_service=lambda *_args: False)

    def publish_replacement():
        if change == "missing":
            del hass.states.values[entity]
            return
        updated = {**attributes, "provider_diagnostics": "changed"}
        if change == "provider_issued_at":
            updated["Issued At"] = original_time.isoformat()
        if change == "row":
            updated["forecast"] = [{**attributes["forecast"][0], "per_kwh": 0.1}]
        timestamp = {
            "same_update_time": original_time,
            "stale_point_source": now - timedelta(hours=1),
            "future_point_source": now + timedelta(seconds=1),
        }.get(change, now)
        hass.states.values[entity] = State(
            entity,
            "0.1" if change == "scalar" else "0.25",
            updated,
            last_updated=timestamp,
        )

    async def finish_worker(function, *args):
        if during_worker:
            publish_replacement()
        return await asyncio.to_thread(function, *args)

    hass.async_add_executor_job = finish_worker
    # Observing Export makes the state update time significant when its payload has no issue time.
    manager = InputManager(
        hass, {CONF_AMBER_EXPORT_PRICE: entity}, DEFAULT_OPTIONS, observe_export_limit=not point_source
    )
    context = asyncio.run(manager.async_build_context())
    if during_worker:
        assert (context is not None) is expected_current
    else:
        assert context is not None
        publish_replacement()
        assert manager.tariff_inputs_current() is expected_current


@pytest.mark.parametrize("async_capture", [False, True])
@pytest.mark.parametrize("has_alias", [False, True])
def test_oversized_declared_tariff_price_leaves_planning_inputs_unavailable(monkeypatch, async_capture, has_alias):
    import asyncio

    now = datetime(2026, 11, 4, 8, tzinfo=UTC)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    entity_id = "sensor.tariff"
    row = {"start_time": now, "end_time": now + timedelta(minutes=30), "duration": 30, "per_kwh": 10**400}
    if has_alias:
        row["import_price"] = 0.25
    hass = FakeHass({entity_id: FakeState("0.15", {"forecast": [row]}, last_updated=now)})
    hass.async_add_executor_job = asyncio.to_thread
    manager = InputManager(hass, {CONF_AMBER_IMPORT_PRICE: entity_id}, DEFAULT_OPTIONS)

    context = asyncio.run(manager.async_build_context()) if async_capture else manager.build_context()

    assert context is not None
    assert all(slot.import_price is None for slot in context.slots)
    assert f"{CONF_AMBER_IMPORT_PRICE}_incomplete_horizon" in context.input_issues


@pytest.mark.parametrize("available,invalid_tail", [(True, False), (True, True), (False, False)])
@pytest.mark.parametrize("mutation", [None, "value", "type", "alias_order", "ignored_metadata", "ignored_row_metadata"])
def test_async_tariff_capture_is_detached_and_validates_beyond_planning_horizon(
    monkeypatch,
    available,
    invalid_tail,
    mutation,
):
    import asyncio
    from threading import get_ident

    from homeassistant.core import State

    now = datetime(2026, 11, 4, 8, tzinfo=UTC)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    rows = [
        {
            "start_time": (now + timedelta(minutes=index * 30)).isoformat(),
            "end_time": (now + timedelta(minutes=(index + 1) * 30)).isoformat(),
            "duration": 30,
            "per_kwh": 0.1,
            "import_price": 0.3,
            "export_price": 0.2,
        }
        for index in range(4)
    ]
    if invalid_tail:
        rows[-1]["duration"] = "30"
    first_row = rows[0]
    if mutation == "type":
        first_row["per_kwh"] = 1
    if mutation == "alias_order":
        first_row["Import Price"] = first_row.pop("import_price")
        first_row["importPrice"] = 0.4
    attributes = {"forecast": rows}
    if mutation in {"ignored_metadata", "ignored_row_metadata"}:
        debug = {}
        (attributes if mutation == "ignored_metadata" else first_row)["debug"] = debug
        for _ in range(600):
            debug["nested"] = {}
            debug = debug["nested"]
    state = State("sensor.tariff", "0.15" if available else "unavailable", attributes, last_updated=now)
    states = {"sensor.tariff": state}
    hass = FakeHass(states)
    main_thread = get_ident()
    real_get = hass.states.get
    reads = []
    preparations = []
    options = {**DEFAULT_OPTIONS, "planning_horizon_hours": 1, "planning_interval_minutes": 5}

    def only_loop_reads(entity_id):
        assert get_ident() == main_thread
        reads.append(entity_id)
        return real_get(entity_id)

    real_tariff = inputs_module.TariffForecast

    def only_worker_parses(attributes):
        assert get_ident() != main_thread
        preparations.append(attributes)
        return real_tariff(attributes)

    async def async_add_executor_job(fn, *args):
        if mutation == "value":
            first_row["import_price"] = 99
        if mutation == "type":
            first_row["per_kwh"] = True
        if mutation == "alias_order":
            first_row["Import Price"] = first_row.pop("Import Price")
        if mutation in {"ignored_metadata", "ignored_row_metadata"}:
            debug["changed"] = True
        options["planning_interval_minutes"] = 15
        return await asyncio.to_thread(fn, *args)

    monkeypatch.setattr(inputs_module, "TariffForecast", only_worker_parses)
    monkeypatch.setattr(hass.states, "get", only_loop_reads)
    hass.async_add_executor_job = async_add_executor_job
    manager = InputManager(
        hass,
        {CONF_AMBER_IMPORT_PRICE: "sensor.tariff", CONF_AMBER_EXPORT_PRICE: "sensor.tariff"},
        options,
    )
    context = asyncio.run(manager.async_build_context())
    assert len(preparations) == 1
    original_row = preparations[0]["forecast"][0]
    if mutation == "alias_order":
        assert list(original_row)[-2:] == ["Import Price", "importPrice"]
    else:
        assert original_row["import_price"] == 0.3
    if mutation == "type":
        assert type(original_row["per_kwh"]) is int
    assert "debug" not in preparations[0]
    assert reads.count("sensor.tariff") == 2  # Capture and verify the same State after the worker.
    if mutation in {"value", "type", "alias_order"}:
        assert context is None
        return
    assert context is not None
    assert context.slots[0].end_at == now + timedelta(minutes=5)
    assert context.slots[0].import_price == (0.3 if available and not invalid_tail else None)
    assert context.slots[0].export_price == (0.2 if available and not invalid_tail else None)
    context.hvac_control["period_start"] = now.isoformat()
    context.climate_inputs["tariff_intervals"] = []

    def reject_live_reparse(*_args, **_kwargs):
        pytest.fail("Legacy HVAC reads from the prepared worker result")

    monkeypatch.setattr(inputs_module, "forecast_series_from_state", reject_live_reparse)
    monkeypatch.setattr(inputs_module, "parse_forecast_source", reject_live_reparse)
    legacy_slots = manager.retained_hvac_tariff_slots(context)
    assert legacy_slots is not None
    if available and not invalid_tail:
        assert legacy_slots[0].import_price == 0.3
    else:
        assert not legacy_slots or legacy_slots[0].import_price is None


@pytest.mark.parametrize("tariff_state", ["available", "unavailable", "missing"])
@pytest.mark.parametrize("enabled", [False, True])
def test_async_tariff_worker_samples_current_block_and_fresh_export_readback(monkeypatch, tariff_state, enabled):
    import asyncio
    from threading import get_ident

    from custom_components.ha_energy_planner import enphase_export_limit
    from custom_components.ha_energy_planner.const import (
        CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
        CONF_ENPHASE_EXPORT_LIMIT_ENTITY,
    )

    boundary = datetime(2026, 11, 4, 8, 30, tzinfo=UTC)
    clock = boundary - timedelta(milliseconds=5)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: clock)
    tariff = "sensor.tariff"
    feedback = "sensor.export_limit"
    rows = [
        {
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(minutes=30)).isoformat(),
            "duration": 30,
            "per_kwh": price,
        }
        for start, price in ((boundary - timedelta(minutes=30), 0.1), (boundary, -0.1))
    ]
    states = {}
    if tariff_state != "missing":
        state = "0.1" if tariff_state == "available" else "unavailable"
        states[tariff] = FakeState(state, {"forecasts": rows}, last_updated=clock)
    hass = FakeHass(states)
    hass.services = SimpleNamespace(has_service=lambda *_args: True)
    registration = SimpleNamespace(
        platform="enphase_ev",
        domain="sensor",
        config_entry_id="site",
        unique_id="site_export_limit",
        device_id="gateway",
    )
    monkeypatch.setattr(
        enphase_export_limit.er,
        "async_get",
        lambda _: SimpleNamespace(
            async_get=lambda _: registration,
        ),
    )
    main_thread = get_ident()
    strict_parser = inputs_module.parse_export_tariff
    parsed = []

    def parse_in_worker(attributes, last_updated):
        assert get_ident() != main_thread
        parsed.append(last_updated)
        return strict_parser(attributes, last_updated)

    monkeypatch.setattr(inputs_module, "parse_export_tariff", parse_in_worker)

    async def finish_worker(function, *args):
        nonlocal clock
        clock = boundary + timedelta(milliseconds=15)
        hass.states.values[feedback] = FakeState(
            "disabled",
            {
                "confirmed_watts": None,
                "slew_rate": 1.0,
                "pending": False,
                "last_successful_readback": clock.timestamp(),
            },
            last_updated=clock,
        )
        return await asyncio.to_thread(function, *args)

    hass.async_add_executor_job = finish_worker
    manager = InputManager(
        hass,
        {CONF_AMBER_EXPORT_PRICE: tariff, CONF_ENPHASE_EXPORT_LIMIT_ENTITY: feedback},
        {**DEFAULT_OPTIONS, CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED: enabled},
        observe_export_limit=not enabled,
    )
    context = asyncio.run(manager.async_build_context())

    assert context.created_at == clock
    if tariff_state == "available":
        assert context.slots[0].export_price == -0.1
        assert context.export_limit["ready"]
        assert context.export_limit["blocks"][0]["start"] == boundary.isoformat()
        assert parsed == [boundary - timedelta(milliseconds=5)]
    else:
        assert context.slots[0].export_price is None
        assert context.export_limit["reason"] == "export_tariff_unavailable"
        assert not parsed


def test_future_pv_issue_time_never_calibrates_negative_lead_time() -> None:
    now = datetime(2026, 7, 12, tzinfo=UTC)
    state = FakeState(
        "1.0",
        {
            "forecast_issued_at": now + timedelta(minutes=1),
            "forecast": [{"period_start": now.isoformat(), "power": 1.0}],
        },
        last_updated=now,
    )
    manager = InputManager(FakeHass({"sensor.pv": state}), {CONF_PV_FORECAST: "sensor.pv"}, dict(DEFAULT_OPTIONS))
    series, _ = manager._required_series(CONF_PV_FORECAST, ("power", "value"), "power", now, 1, 60)
    assert series == [1.0]
    assert "pv_forecast_kw" not in manager._conservative_forecast_series


def test_ai_power_snapshot_is_signed_fresh_and_optional() -> None:
    now = inputs_module.dt_util.utcnow()
    hass = FakeHass(
        {
            "sensor.grid": FakeState("-1400", {"unit_of_measurement": "W"}, now),
            "sensor.battery": FakeState("2", {"unit_of_measurement": "kW"}, now),
            "sensor.pv": FakeState("6", {"unit_of_measurement": "kW"}, now),
            "sensor.load": FakeState("1", {"unit_of_measurement": "kW"}, now - timedelta(minutes=6)),
        }
    )
    manager = InputManager(
        hass,
        {
            "grid_net_power_entity": "sensor.grid",
            "battery_net_power_entity": "sensor.battery",
            "pv_observed_entity": "sensor.pv",
            "household_load_entity": "sensor.load",
        },
        DEFAULT_OPTIONS,
    )
    assert manager.ai_power_snapshot(now) == {
        "grid": -1.4,
        "battery": 2,
        "solar": 6,
        "household": None,
        "hvac": None,
    }
    assert not any(manager.ai_power_snapshot(now - timedelta(minutes=7)).values())
    hass.states.values["sensor.pv"].state = "-1"
    hass.states.values["sensor.grid"].state = "NaN"
    hass.states.values["sensor.battery"].attributes = {"unit_of_measurement": "kWh"}
    assert not any(manager.ai_power_snapshot(now).values())


def test_ai_power_snapshot_checks_source_clock_before_republication() -> None:
    fixture = json.loads((Path(__file__).parent / "fixtures/ai_schedule/power_snapshot.json").read_text())
    now = datetime.fromisoformat(fixture["now"])
    hass = FakeHass(
        {
            name: SimpleNamespace(
                state=record["state"],
                attributes=record["attributes"],
                last_updated=datetime.fromisoformat(record.get("last_updated", fixture["now"])),
                last_reported=datetime.fromisoformat(record.get("last_reported", fixture["now"])),
            )
            for name, record in fixture["states"].items()
        }
    )
    manager = InputManager(
        hass,
        {
            "grid_net_power_entity": "sensor.grid",
            "battery_net_power_entity": "sensor.battery",
            CONF_PV_OBSERVED: "sensor.pv",
            CONF_HOUSEHOLD_LOAD: "sensor.home",
            CONF_DAIKIN_POWER: "sensor.hvac",
        },
        DEFAULT_OPTIONS,
    )
    assert manager.ai_power_snapshot(now) == fixture["expected"]
    restored = FakeHass({"sensor.grid": FakeState(**fixture["restored"], last_updated=now)})
    assert InputManager(restored, manager.entry_data, DEFAULT_OPTIONS).ai_power_snapshot(now)["grid"] is None


def test_ev_at_capture_requires_synchronised_measurements() -> None:
    now = inputs_module.dt_util.utcnow()
    hass = FakeHass(
        {
            "sensor.load": FakeState("1200", {"unit_of_measurement": "W"}, now),
            "sensor.ev": FakeState("0", {"unit_of_measurement": "W"}, now),
        }
    )
    entry = {"household_load_entity": "sensor.load", "ev_power_entity": "sensor.ev"}
    manager = InputManager(hass, entry, DEFAULT_OPTIONS)
    assert manager.sampled_ev_power_with_load(now) == 0
    hass.states.values["sensor.load"] = FakeState("2400", {"unit_of_measurement": "W"}, now + timedelta(seconds=1))
    assert manager.sampled_power_at("sensor.load") == now
    assert manager.ai_power_snapshot(now)["household"] == 1.2
    assert manager.sampled_power_at("sensor.missing") is None
    hass.states.values["sensor.ev"].last_updated -= timedelta(seconds=1)
    assert manager.sampled_ev_power_with_load(now) is None


def test_ai_meter_report_advances_between_context_and_validation(monkeypatch):
    captured = datetime(2026, 10, 17, 4, tzinfo=UTC)
    observed = captured + timedelta(seconds=2)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: observed)
    meter = SimpleNamespace(
        state="1200",
        attributes={"unit_of_measurement": "W"},
        last_reported=captured,
    )
    manager = _RawInputManager(
        FakeHass({"sensor.house": meter}), {CONF_HOUSEHOLD_LOAD: "sensor.house"}, DEFAULT_OPTIONS
    )
    context = SimpleNamespace(created_at=captured)
    assert manager.sampled_household_power_kw() == 1.2

    def meter_until():
        return manager.ai_evidence(context, {"charge_ev": "vehicle"}).meter_until

    # Same-watts reports in HA advance the cached State in place.
    meter.last_reported = observed
    assert meter_until() == observed + timedelta(minutes=15)
    meter.last_reported = observed + timedelta(seconds=1)
    assert meter_until() == captured
    meter.attributes["sampled_at_utc"] = observed.isoformat()
    assert meter_until() == captured


def test_amber_spike_on_quarter_hour_plan_and_coarse_following_day(monkeypatch):
    from custom_components.ha_energy_planner.battery_export import _periods, recommendation

    origin = datetime(2026, 10, 3, 15, 30, tzinfo=UTC)
    now = origin + timedelta(seconds=93)
    monkeypatch.setattr(inputs_module.dt_util, "utcnow", lambda: now)
    rows = [
        {
            "startTime": (origin + timedelta(minutes=m)).isoformat(),
            "endTime": (origin + timedelta(minutes=m + duration)).isoformat(),
            "duration": duration,
            "perKwh": 1.15 if m == 5 else -0.1,
        }
        for duration, offsets in [(5, range(0, 30, 5)), (30, range(30, 1470, 30))]
        for m in offsets
    ]
    states = {
        "sensor.sell": FakeState("-.1", {"detailedForecast": rows}),
        "sensor.buy": FakeState(".2", {"detailedForecast": [{**row, "perKwh": 0.2} for row in rows]}),
        "person.home": FakeState("home"),
        "sensor.pv": FakeState("1", {"forecast": [1] * 100}),
        "sensor.house": FakeState("1"),
        "sensor.soc": FakeState("50", {"unit_of_measurement": "%"}),
        "select.profile": FakeState("Self", {"control_update_status": "idle"}),
    }
    data = {
        CONF_PERSON_ENTITIES: ["person.home"],
        CONF_AMBER_IMPORT_PRICE: "sensor.buy",
        CONF_AMBER_EXPORT_PRICE: "sensor.sell",
        CONF_PV_FORECAST: "sensor.pv",
        CONF_HOUSEHOLD_LOAD: "sensor.house",
        CONF_BATTERY_SOC: "sensor.soc",
        CONF_ENPHASE_PROFILE: "select.profile",
        CONF_ENPHASE_SELF_CONSUMPTION_PROFILE: "Self",
    }
    options = {
        **DEFAULT_OPTIONS,
        "planning_interval_minutes": 15,
        "planning_horizon_hours": 24,
        "enphase_battery_export_control_enabled": True,
        "battery_max_discharge_kw": 4,
        "battery_round_trip_efficiency_percent": 100,
    }
    manager = InputManager(FakeHass(states, "Australia/Melbourne"), data, options)
    context = manager.build_context()
    assert context.input_health == InputHealth.HEALTHY, context.input_issues
    periods = _periods(context, options, [])
    assert len(periods) == 289
    assert periods[0].hours == pytest.approx(207 / 3600)
    assert periods[-1].hours == pytest.approx(93 / 3600)
    assert sum(p.hours for p in periods) == pytest.approx(24)
    result = recommendation(context, options, [])
    assert result["status"] == "planned", result
    (window,) = result["windows"]
    assert window["start"] == rows[1]["startTime"] and window["end"] == rows[1]["endTime"]
    assert result["net_benefit"] == pytest.approx((1.15 * context.forecast_confidence - 0.2 - 0.05) * 4 / 12)
    assert context.slots[-2].end_at - context.slots[-2].valid_at == timedelta(minutes=15)
    context.slots[1].export_price = None
    # Only the continuous prefix before the missing feed-in price is priced.
    prefix = recommendation(context, options, [])
    assert prefix["status"] == "retain"
    assert prefix["coverage_hours"] == pytest.approx((300 - 93) / 3600)
    assert prefix["coverage_shortfall_hours"] == pytest.approx(24 - prefix["coverage_hours"])


@pytest.mark.parametrize(
    "system,head,expected",
    [
        ("°F", None, None),
        (None, "°F", None),
        ("°F", "°C", None),
        ("°C", "°C", 22),
    ],
)
def test_head_demand_requires_compatible_temperature_units(system, head, expected):
    attrs = {"current_temperature": 72 if expected is None else 22, "temperature_unit": head}
    hass = FakeHass({"climate.head": FakeState("off", attrs)})
    hass.config.units = SimpleNamespace(temperature_unit=system)
    manager = InputManager(hass, {CONF_DAIKIN_CLIMATE: "climate.head"}, DEFAULT_OPTIONS)
    assert manager._optional_climate_state(CONF_DAIKIN_CLIMATE) == ("off", expected, None)
