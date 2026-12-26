"""Tests for optional Recorder imports."""

from __future__ import annotations

import asyncio
import types
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import custom_components.ha_energy_planner.recorder_import as recorder_import
from custom_components.ha_energy_planner.const import (
    CONF_DAIKIN_POWER,
    CONF_EV_CHARGING,
    CONF_EV_SOC,
    CONF_HOUSEHOLD_LOAD,
)
from custom_components.ha_energy_planner.load_forecast import (
    FORECAST_CONTRACT_VERSION,
    MODEL_VERSION,
    build_load_forecast_model,
)


class FakeHass:
    """Minimal hass with executor helper."""

    def __init__(self) -> None:
        self.generic_executor_calls = 0

    async def async_add_executor_job(self, fn: Any, *args: Any) -> Any:
        self.generic_executor_calls += 1
        return fn(*args)


class FakeStates:
    """Minimal state machine."""

    def __init__(self, states: dict[str, Any]) -> None:
        self._states = states

    def get(self, entity_id: str | None) -> Any:
        return self._states.get(str(entity_id))


class ForecastHass(FakeHass):
    """Fake Home Assistant with mapped current power states."""

    def __init__(self, states: dict[str, Any]) -> None:
        super().__init__()
        self.states = FakeStates(states)


class FakeRecorderInstance:
    """Minimal Recorder instance."""

    def __init__(self) -> None:
        self.calls = 0

    async def async_add_executor_job(self, fn: Any, *args: Any) -> Any:
        self.calls += 1
        return fn(*args)


class RecorderState:
    """Minimal Recorder state."""

    def __init__(self, state: str, timestamp: datetime) -> None:
        self.state = state
        self.last_changed = timestamp
        self.last_updated = timestamp


class CurrentState:
    """Minimal current state with units."""

    def __init__(self, state: str, unit: str = "kW") -> None:
        self.state = state
        self.attributes = {"unit_of_measurement": unit}


def test_builtin_load_forecast_requires_mapping_and_current_state() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)

    missing, changed, reason = asyncio.run(
        recorder_import.async_update_builtin_load_forecast(
            ForecastHass({}), {}, {"existing": True}, now=now, timezone="UTC"
        )
    )
    unavailable, unavailable_changed, unavailable_reason = asyncio.run(
        recorder_import.async_update_builtin_load_forecast(
            ForecastHass({}),
            {CONF_HOUSEHOLD_LOAD: "sensor.house_load"},
            {"existing": True},
            now=now,
            timezone="UTC",
        )
    )

    assert missing == {"existing": True}
    assert changed is False
    assert reason == "load_forecast_household_load_not_configured"
    assert unavailable == {"existing": True}
    assert unavailable_changed is False
    assert unavailable_reason == "load_forecast_household_load_unavailable"


@pytest.mark.parametrize("state_value", ["unknown", "unavailable"])
def test_builtin_load_forecast_defers_unknown_startup_states(state_value: str) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    existing = {"existing": True}

    result = asyncio.run(
        recorder_import.async_update_builtin_load_forecast(
            ForecastHass({"sensor.house_load": CurrentState(state_value)}),
            {CONF_HOUSEHOLD_LOAD: "sensor.house_load"},
            existing,
            now=now,
            timezone="UTC",
            force=True,
        )
    )

    assert result == (existing, False, "load_forecast_household_load_unavailable")


def test_startup_source_appearance_retries_training_without_backoff(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    existing = {
        "model_version": MODEL_VERSION,
        "contract_version": FORECAST_CONTRACT_VERSION,
        "safety_gates_bypassed": False,
        "status": "ready",
        "quality_ready": True,
        "source_entity_id": "sensor.house_load",
        "timezone": "UTC",
        "trained_at": (now - timedelta(hours=1)).isoformat(),
        "last_attempt_at": (now - timedelta(hours=1)).isoformat(),
        "last_attempt_source_entity_id": "sensor.house_load",
        "last_attempt_timezone": "UTC",
    }
    calls = 0

    def fake_train(*args: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {
            "model_version": MODEL_VERSION,
            "contract_version": FORECAST_CONTRACT_VERSION,
            "safety_gates_bypassed": False,
            "status": "ready",
            "quality_ready": True,
            "quality_failures": [],
            "source_entity_id": "sensor.house_load",
            "trained_at": (now + timedelta(seconds=1)).isoformat(),
        }

    monkeypatch.setattr(recorder_import, "_build_household_load_forecast_model", fake_train)
    unavailable = asyncio.run(
        recorder_import.async_update_builtin_load_forecast(
            ForecastHass({}),
            {CONF_HOUSEHOLD_LOAD: "sensor.house_load"},
            existing,
            now=now,
            timezone="UTC",
            force=True,
        )
    )
    retrained = asyncio.run(
        recorder_import.async_update_builtin_load_forecast(
            ForecastHass({"sensor.house_load": CurrentState("1")}),
            {CONF_HOUSEHOLD_LOAD: "sensor.house_load"},
            unavailable[0],
            now=now + timedelta(seconds=1),
            timezone="UTC",
            force=True,
        )
    )

    assert unavailable == (existing, False, "load_forecast_household_load_unavailable")
    assert calls == 1
    assert retrained[1:] == (True, "load_forecast_ready")
    assert retrained[0]["contract_version"] == FORECAST_CONTRACT_VERSION


def test_builtin_load_forecast_loads_optional_cleaning_histories_and_persists_only_model(
    monkeypatch: Any,
) -> None:
    now = datetime(2026, 6, 27, 12, tzinfo=UTC)
    training_calls: list[tuple[Any, ...]] = []

    def fake_train(*args: Any) -> dict[str, Any]:
        training_calls.append(args)
        assert args[1:4] == ("sensor.house_load", "sensor.ev_charging", "sensor.hvac_power")
        assert args[6:8] == ("W", "kW")
        return {
            "model_version": 1,
            "source_entity_id": "sensor.house_load",
            "trained_at": now.isoformat(),
            "status": "ready",
        }

    monkeypatch.setattr(recorder_import, "_build_household_load_forecast_model", fake_train)
    hass = ForecastHass(
        {
            "sensor.house_load": CurrentState("2000", "W"),
            "sensor.hvac_power": CurrentState("0.5", "kW"),
        }
    )

    model, changed, reason = asyncio.run(
        recorder_import.async_update_builtin_load_forecast(
            hass,
            {
                CONF_HOUSEHOLD_LOAD: "sensor.house_load",
                CONF_EV_CHARGING: "sensor.ev_charging",
                CONF_DAIKIN_POWER: "sensor.hvac_power",
            },
            {},
            now=now,
            timezone="Australia/Melbourne",
        )
    )

    assert changed is True
    assert reason == "load_forecast_ready"
    assert model["status"] == "ready"
    assert "load" not in model
    assert len(training_calls) == 1


def test_builtin_load_forecast_retains_last_model_on_recorder_error(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    existing = {"model_version": 1, "source_entity_id": "sensor.house_load", "trained_at": "bad"}

    def fail(*args: Any) -> dict[str, list[Any]]:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(recorder_import, "_load_household_forecast_states", fail)
    model, changed, reason = asyncio.run(
        recorder_import.async_update_builtin_load_forecast(
            ForecastHass({"sensor.house_load": CurrentState("1")}),
            {CONF_HOUSEHOLD_LOAD: "sensor.house_load"},
            existing,
            now=now,
            timezone="UTC",
        )
    )

    assert model is not existing
    assert model["source_entity_id"] == existing["source_entity_id"]
    assert model["last_attempt_at"] == now.isoformat()
    assert model["last_training_status"] == "failed"
    assert model["last_training_quality_failures"] == ["recorder_unavailable"]
    assert model["model_version"] == MODEL_VERSION
    assert model["contract_version"] == FORECAST_CONTRACT_VERSION
    assert model["status"] == "failed"
    assert model["profiles"] == {}
    assert changed is True
    assert reason == "load_forecast_recorder_unavailable:LoadForecastRecorderError"
    assert (
        recorder_import.training_due(model, now=now + timedelta(hours=1), source_entity_id="sensor.house_load")
        is False
    )


def test_builtin_load_forecast_reports_dense_history_as_actionable(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)

    def fail(*args: Any) -> dict[str, Any]:
        raise recorder_import.LoadForecastHistoryLimitError("sensor.house_load")

    monkeypatch.setattr(recorder_import, "_build_household_load_forecast_model", fail)
    model, changed, reason = asyncio.run(
        recorder_import.async_update_builtin_load_forecast(
            ForecastHass({"sensor.house_load": CurrentState("1")}),
            {CONF_HOUSEHOLD_LOAD: "sensor.house_load"},
            {},
            now=now,
            timezone="UTC",
        )
    )

    assert changed is True
    assert reason == "load_forecast_history_limit_exceeded:LoadForecastHistoryLimitError"
    assert model["last_training_quality_failures"] == ["history_limit_exceeded"]


def test_recorder_failure_does_not_retain_bypassed_model_as_ready(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    entity = "sensor.house_load"
    model = {
        "model_version": MODEL_VERSION, "contract_version": FORECAST_CONTRACT_VERSION,
        "source_entity_id": entity, "timezone": "UTC", "quality_ready": True, "status": "ready",
        "safety_gates_bypassed": True, "validation": {"upper_coverage": 0.86},
    }

    def unavailable(*args: Any) -> dict[str, Any]:
        raise recorder_import.LoadForecastRecorderError("unavailable")

    monkeypatch.setattr(recorder_import, "_build_household_load_forecast_model", unavailable)
    result, changed, reason = asyncio.run(recorder_import.async_update_builtin_load_forecast(
        ForecastHass({entity: CurrentState("1")}), {CONF_HOUSEHOLD_LOAD: entity}, model, now=now, timezone="UTC",
    ))
    assert changed is True
    assert reason == "load_forecast_recorder_unavailable:LoadForecastRecorderError"
    assert result["status"] == "failed"
    assert result["quality_ready"] is False
    assert result["unusable_since"] == now.isoformat()
    assert not recorder_import.training_due(result, now=now, source_entity_id=entity, timezone="UTC")


def test_builtin_load_forecast_delays_internal_training_error(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)

    def fail(*args: Any) -> dict[str, Any]:
        raise ValueError("unexpected model failure")

    monkeypatch.setattr(recorder_import, "_build_household_load_forecast_model", fail)
    model, changed, reason = asyncio.run(
        recorder_import.async_update_builtin_load_forecast(
            ForecastHass({"sensor.house_load": CurrentState("1")}),
            {CONF_HOUSEHOLD_LOAD: "sensor.house_load"},
            {},
            now=now,
            timezone="UTC",
        )
    )

    assert changed is True
    assert reason == "load_forecast_training_error:ValueError"
    assert model["last_training_quality_failures"] == ["training_error"]
    assert model["unusable_since"] == now.isoformat()


def test_builtin_load_forecast_force_retrains_recent_model(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    existing = {
        "model_version": MODEL_VERSION,
        "contract_version": FORECAST_CONTRACT_VERSION,
        "safety_gates_bypassed": False,
        "source_entity_id": "sensor.house_load",
        "trained_at": now.isoformat(),
        "last_attempt_at": now.isoformat(),
        "last_attempt_source_entity_id": "sensor.house_load",
        "last_attempt_timezone": "UTC",
        "timezone": "UTC",
    }
    calls = 0

    def fake_train(*args: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"status": "learning", "quality_failures": ["insufficient_training_days"]}

    monkeypatch.setattr(recorder_import, "_build_household_load_forecast_model", fake_train)
    skipped = asyncio.run(
        recorder_import.async_update_builtin_load_forecast(
            ForecastHass({"sensor.house_load": CurrentState("1")}),
            {CONF_HOUSEHOLD_LOAD: "sensor.house_load"},
            existing,
            now=now,
            timezone="UTC",
        )
    )
    forced = asyncio.run(
        recorder_import.async_update_builtin_load_forecast(
            ForecastHass({"sensor.house_load": CurrentState("1")}),
            {CONF_HOUSEHOLD_LOAD: "sensor.house_load"},
            existing,
            now=now,
            timezone="UTC",
            force=True,
        )
    )

    assert skipped == (existing, False, "load_forecast_training_recent")
    assert calls == 1
    assert forced[0]["status"] == "learning"


def test_household_forecast_history_loader_uses_recorder_state_changes(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    state = RecorderState("1", now - timedelta(hours=1))
    calls: list[dict[str, Any]] = []

    def state_changes(
        hass: Any,
        start_time: datetime,
        end_time: datetime,
        *,
        entity_id: str,
        no_attributes: bool,
        include_start_time_state: bool,
        limit: int,
    ) -> dict[str, list[RecorderState]]:
        calls.append(
            {
                "entity_id": entity_id,
                "no_attributes": no_attributes,
                "include_start_time_state": include_start_time_state,
                "limit": limit,
            }
        )
        return {entity_id: [state]}

    monkeypatch.setattr(
        recorder_import,
        "import_module",
        lambda name: types.SimpleNamespace(state_changes_during_period=state_changes),
    )

    histories = recorder_import._load_household_forecast_states(
        object(),
        "sensor.house_load",
        None,
        None,
        now - timedelta(days=1),
        now,
    )

    assert histories == {"load": [state], "ev_charging": [], "hvac_power": []}
    assert calls == [
        {
            "entity_id": "sensor.house_load",
            "no_attributes": False,
            "include_start_time_state": True,
            "limit": recorder_import.MAX_LOAD_FORECAST_STATES_PER_ENTITY_CHUNK,
        }
    ]


def test_retraining_quality_failure_retains_last_ready_aggregate(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    existing = {
        "model_version": MODEL_VERSION,
        "contract_version": FORECAST_CONTRACT_VERSION,
        "safety_gates_bypassed": False,
        "status": "ready",
        "quality_ready": True,
        "source_entity_id": "sensor.house_load",
        "timezone": "UTC",
        "trained_at": (now - timedelta(hours=12)).isoformat(),
        "profiles": {"retained": True},
    }
    monkeypatch.setattr(
        recorder_import,
        "_build_household_load_forecast_model",
        lambda *args, **kwargs: {
            "status": "failed",
            "quality_failures": ["forecast_accuracy_below_persistence_gate"],
            "validation": {"mae_kw": 2.0},
        },
    )

    retained, changed, reason = asyncio.run(
        recorder_import.async_update_builtin_load_forecast(
            ForecastHass({"sensor.house_load": CurrentState("1")}),
            {CONF_HOUSEHOLD_LOAD: "sensor.house_load"},
            existing,
            now=now,
            timezone="UTC",
            force=True,
        )
    )

    assert changed is True
    assert reason == "load_forecast_retraining_failed_retained"
    assert retained["trained_at"] == existing["trained_at"]
    assert retained["profiles"] == {"retained": True}
    assert retained["last_training_status"] == "failed"
    assert retained["last_training_validation"] == {"mae_kw": 2.0}


def test_household_forecast_builder_queries_bounded_utc_chunks(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, 12, 7, tzinfo=UTC)
    windows: list[tuple[datetime, datetime]] = []

    def fake_load(
        hass: Any,
        load_entity: str,
        ev_entity: str | None,
        hvac_entity: str | None,
        start: datetime,
        end: datetime,
    ) -> dict[str, list[Any]]:
        windows.append((start, end))
        return {
            "load": [RecorderState("1", start)],
            "ev_charging": [],
            "hvac_power": [],
        }

    monkeypatch.setattr(recorder_import, "_load_household_forecast_states", fake_load)

    model = recorder_import._build_household_load_forecast_model(
        object(),
        "sensor.house_load",
        None,
        None,
        now,
        "UTC",
        "kW",
        "",
    )

    assert len(windows) == 2
    assert windows[0][0] == datetime(2026, 6, 17, tzinfo=UTC)
    assert windows[-1][1] == datetime(2026, 6, 27, tzinfo=UTC)
    assert all(end - start <= timedelta(days=7) for start, end in windows)
    assert all(end.minute == 0 and end.second == 0 for _start, end in windows[:-1])
    assert model["source_entity_id"] == "sensor.house_load"
    assert model["status"] == "ready"

    windows.clear()
    recorder_import._build_household_load_forecast_model(
        object(), "sensor.house_load", None, None, now, "Australia/Sydney", "kW", "",
    )
    assert windows[0] == (datetime(2026, 6, 16, 14, tzinfo=UTC), datetime(2026, 6, 17, tzinfo=UTC))
    assert windows[-1][1] == datetime(2026, 6, 26, 14, tzinfo=UTC)


def test_chunked_forecast_training_matches_monolithic_history(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, 12, 7, tzinfo=UTC)
    start = now - timedelta(days=12)
    load: list[RecorderState] = []
    cursor = start
    while cursor <= now:
        load.append(RecorderState(str(1.0 + (cursor.hour >= 17) * 0.5), cursor))
        cursor += timedelta(minutes=15)
    ev = [RecorderState("off", start)]
    hvac = [RecorderState("0.2", start)]

    def sliced(states: list[RecorderState], chunk_start: datetime, chunk_end: datetime) -> list[RecorderState]:
        prior = [state for state in states if state.last_updated <= chunk_start]
        result = [prior[-1]] if prior else []
        result.extend(state for state in states if chunk_start < state.last_updated < chunk_end)
        return result

    def fake_load(
        hass: Any,
        load_entity: str,
        ev_entity: str | None,
        hvac_entity: str | None,
        chunk_start: datetime,
        chunk_end: datetime,
    ) -> dict[str, list[Any]]:
        return {
            "load": sliced(load, chunk_start, chunk_end),
            "ev_charging": sliced(ev, chunk_start, chunk_end),
            "hvac_power": sliced(hvac, chunk_start, chunk_end),
        }

    monkeypatch.setattr(recorder_import, "_load_household_forecast_states", fake_load)
    chunked = recorder_import._build_household_load_forecast_model(
        object(),
        "sensor.house_load",
        "binary_sensor.ev_charging",
        "sensor.hvac_power",
        now,
        "UTC",
        "kW",
        "kW",
    )
    monolithic = build_load_forecast_model(
        load,
        now=now,
        timezone="UTC",
        source_entity_id="sensor.house_load",
        load_unit="kW",
        ev_charging_states=ev,
        hvac_power_states=hvac,
        hvac_power_unit="kW",
    )

    assert chunked["profiles"] == monolithic["profiles"]
    assert chunked["validation"] == monolithic["validation"]
    assert chunked["history_coverage"] == monolithic["history_coverage"]
    assert chunked["cleaning"] == monolithic["cleaning"]
    assert chunked["cleaning"]["ev_clean_all_chunks"]
    assert chunked["cleaning"]["hvac_clean_all_chunks"]

    # Recent charging and HVAC sensors cannot clean older gross load buckets.
    ev[0] = RecorderState("off", now - timedelta(days=1))
    hvac[0] = RecorderState("0.2", now - timedelta(days=1))
    mixed = recorder_import._build_household_load_forecast_model(
        object(), "sensor.house_load", "binary_sensor.ev_charging", "sensor.hvac_power", now, "UTC", "kW", "kW",
    )
    assert mixed["cleaning"]["ev_intervals_excluded"] and mixed["cleaning"]["hvac_power_subtracted"]
    assert mixed["cleaning"]["ev_clean_all_chunks"]
    assert mixed["cleaning"]["hvac_clean_all_chunks"]
    assert mixed["status"] == "learning"
    # The first observations arrive at 12:07, too late to qualify the 12:00 bucket.
    assert mixed["last_training_history"]["excluded"] == {"ev_unknown": 913}


def test_household_forecast_builder_rejects_dense_chunk(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    dense = [RecorderState("1", now - timedelta(days=28))] * 2
    monkeypatch.setattr(recorder_import, "MAX_LOAD_FORECAST_STATES_PER_ENTITY_CHUNK", 2)
    monkeypatch.setattr(
        recorder_import,
        "_load_household_forecast_states",
        lambda *args: {"load": dense, "ev_charging": [], "hvac_power": []},
    )

    try:
        recorder_import._build_household_load_forecast_model(
            object(),
            "sensor.house_load",
            None,
            None,
            now,
            "UTC",
            "kW",
            "",
        )
    except recorder_import.LoadForecastHistoryLimitError as err:
        assert str(err) == "sensor.house_load"
    else:
        raise AssertionError("dense Recorder history was not rejected")


def test_ev_charge_calibration_trains_from_recorder_and_skips_recent_model(
    monkeypatch: Any,
) -> None:
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    start = now - timedelta(hours=2)
    monkeypatch.setattr(
        recorder_import,
        "_load_recorder_states",
        lambda *args: (
            [RecorderState("charging", start), RecorderState("idle", start + timedelta(hours=1))],
            [RecorderState("50", start), RecorderState("64", start + timedelta(hours=1))],
        ),
    )
    entry_data = {
        CONF_EV_CHARGING: "sensor.charger_status",
        CONF_EV_SOC: "sensor.vehicle_soc",
    }

    model, changed, reason = asyncio.run(
        recorder_import.async_update_ev_charge_calibration(
            FakeHass(), entry_data, {}, charge_rate_kw=7, now=now
        )
    )
    recent, recent_changed, recent_reason = asyncio.run(
        recorder_import.async_update_ev_charge_calibration(
            FakeHass(), entry_data, model, charge_rate_kw=7, now=now + timedelta(hours=1)
        )
    )

    assert changed is True
    assert reason == "ev_charge_calibration_ready"
    assert model["soc_per_kwh"] == 1.8
    assert recent is model
    assert recent_changed is False
    assert recent_reason == "ev_charge_calibration_recent"


def test_ev_charge_calibration_retains_ready_model_when_retraining_is_insufficient(
    monkeypatch: Any,
) -> None:
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    model = {
        "model_version": 1,
        "status": "ready",
        "trained_at": (now - timedelta(days=2)).isoformat(),
        "charging_entity_id": "sensor.charger_status",
        "soc_entity_id": "sensor.vehicle_soc",
        "charge_rate_kw": 7.0,
        "soc_per_kwh": 1.8,
    }
    monkeypatch.setattr(recorder_import, "_load_recorder_states", lambda *args: ([], []))

    retained, changed, reason = asyncio.run(
        recorder_import.async_update_ev_charge_calibration(
            FakeHass(),
            {
                CONF_EV_CHARGING: "sensor.charger_status",
                CONF_EV_SOC: "sensor.vehicle_soc",
            },
            model,
            charge_rate_kw=7,
            now=now,
        )
    )

    assert changed is True
    assert reason == "ev_charge_calibration_insufficient_history_retained"
    assert retained["status"] == "ready"
    assert retained["soc_per_kwh"] == 1.8
    assert retained["last_attempt_status"] == "insufficient_history"


def test_ev_charge_calibration_requires_inputs_and_retains_model_on_recorder_error(
    monkeypatch: Any,
) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    existing = {"status": "ready", "soc_per_kwh": 1.8}

    missing = asyncio.run(
        recorder_import.async_update_ev_charge_calibration(
            FakeHass(), {}, existing, charge_rate_kw=7, now=now
        )
    )
    invalid = asyncio.run(
        recorder_import.async_update_ev_charge_calibration(
            FakeHass(),
            {CONF_EV_CHARGING: "sensor.charger", CONF_EV_SOC: "sensor.soc"},
            existing,
            charge_rate_kw=0,
            now=now,
        )
    )
    monkeypatch.setattr(
        recorder_import,
        "_load_recorder_states",
        lambda *args: (_ for _ in ()).throw(RuntimeError("recorder down")),
    )
    failed = asyncio.run(
        recorder_import.async_update_ev_charge_calibration(
            FakeHass(),
            {CONF_EV_CHARGING: "sensor.charger", CONF_EV_SOC: "sensor.soc"},
            existing,
            charge_rate_kw=7,
            now=now,
        )
    )

    assert missing == (existing, False, "ev_charge_calibration_entities_not_configured")
    assert invalid == (existing, False, "ev_charge_calibration_charge_rate_invalid")
    assert failed[0]["soc_per_kwh"] == existing["soc_per_kwh"]
    assert failed[0]["failed_attempt"]["attempted_at"] == now.isoformat()
    assert failed[1:] == (True, "ev_charge_calibration_unavailable:RuntimeError")


def test_ev_calibration_prefers_recorder_database_executor(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    recorder_instance = FakeRecorderInstance()
    hass = FakeHass()

    def fake_import_module(name: str) -> Any:
        if name == "homeassistant.components.recorder":
            return types.SimpleNamespace(get_instance=lambda _hass: recorder_instance)
        raise AssertionError(name)

    def fake_load(*args: Any) -> tuple[list[RecorderState], list[RecorderState]]:
        return [], []

    monkeypatch.setattr(recorder_import, "import_module", fake_import_module)
    monkeypatch.setattr(recorder_import, "_load_recorder_states", fake_load)

    model, changed, reason = asyncio.run(
        recorder_import.async_update_ev_charge_calibration(
            hass,
            {CONF_EV_CHARGING: "binary_sensor.ev_charging", CONF_EV_SOC: "sensor.ev_soc"},
            {},
            charge_rate_kw=7,
            now=now,
        )
    )

    assert changed is True
    assert reason == "ev_charge_calibration_insufficient_history"
    assert model["trained_at"] == now.isoformat()
    assert recorder_instance.calls == 1
    assert hass.generic_executor_calls == 0


def test_ev_calibration_falls_back_to_home_assistant_executor(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    hass = FakeHass()

    def fake_import_module(name: str) -> Any:
        if name == "homeassistant.components.recorder":
            raise ImportError(name)
        raise AssertionError(name)

    def fake_load(*args: Any) -> tuple[list[RecorderState], list[RecorderState]]:
        return [], []

    monkeypatch.setattr(recorder_import, "import_module", fake_import_module)
    monkeypatch.setattr(recorder_import, "_load_recorder_states", fake_load)

    model, changed, reason = asyncio.run(
        recorder_import.async_update_ev_charge_calibration(
            hass,
            {CONF_EV_CHARGING: "binary_sensor.ev_charging", CONF_EV_SOC: "sensor.ev_soc"},
            {},
            charge_rate_kw=7,
            now=now,
        )
    )

    assert changed is True
    assert reason == "ev_charge_calibration_insufficient_history"
    assert model["trained_at"] == now.isoformat()
    assert hass.generic_executor_calls == 1


def test_ev_calibration_reports_bounded_history_limit(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    existing = {"status": "ready", "soc_per_kwh": 1.8}

    def fake_load(*args: Any) -> tuple[list[Any], list[Any]]:
        raise recorder_import.EVHistoryLimitError("sensor.ev_soc")

    monkeypatch.setattr(recorder_import, "_load_bounded_ev_history", fake_load)

    model, changed, reason = asyncio.run(
        recorder_import.async_update_ev_charge_calibration(
            FakeHass(),
            {CONF_EV_CHARGING: "binary_sensor.ev_charging", CONF_EV_SOC: "sensor.ev_soc"},
            existing,
            charge_rate_kw=7,
            now=now,
        )
    )

    assert model["soc_per_kwh"] == existing["soc_per_kwh"]
    assert model["failed_attempt"]["attempted_at"] == now.isoformat()
    assert changed is True
    assert reason == "ev_charge_calibration_history_limit_exceeded"


def test_bounded_ev_history_splits_dense_chunks_and_compacts(monkeypatch: Any) -> None:
    start = datetime(2026, 6, 27, tzinfo=UTC)
    end = start + timedelta(hours=2)
    durations: list[timedelta] = []

    def fake_load(
        hass: Any,
        charging_entity: str,
        soc_entity: str,
        chunk_start: datetime,
        chunk_end: datetime,
    ) -> tuple[list[RecorderState], list[RecorderState]]:
        duration = chunk_end - chunk_start
        durations.append(duration)
        count = 4 if duration > timedelta(hours=1) else 3
        step = duration / max(count - 1, 1)
        charging = [
            RecorderState("idle" if index % 2 == 0 else "charging", chunk_start + step * index)
            for index in range(count)
        ]
        soc = [
            RecorderState(str(80 - index), chunk_start + step * index)
            for index in range(count)
        ]
        return charging, soc

    monkeypatch.setattr(recorder_import, "MAX_EV_HISTORY_STATES_PER_ENTITY_CHUNK", 4)
    monkeypatch.setattr(recorder_import, "_load_recorder_states", fake_load)

    charging, soc = recorder_import._load_bounded_ev_history(
        object(),
        "binary_sensor.ev_charging",
        "sensor.ev_soc",
        start,
        end,
    )

    assert durations == [timedelta(hours=2), timedelta(hours=1), timedelta(hours=1)]
    assert len(charging) == 5
    assert len(soc) == 6
    assert all(
        earlier.last_changed <= later.last_changed
        for earlier, later in zip(charging, charging[1:], strict=False)
    )


def test_bounded_ev_history_reuses_proven_subday_chunk_span(monkeypatch: Any) -> None:
    start = datetime(2026, 6, 1, tzinfo=UTC)
    durations: list[timedelta] = []

    def fake_load(
        hass: Any,
        charging_entity: str,
        soc_entity: str,
        chunk_start: datetime,
        chunk_end: datetime,
    ) -> tuple[list[object], list[object]]:
        duration = chunk_end - chunk_start
        durations.append(duration)
        count = 2 if duration > timedelta(hours=1) else 1
        return [object()] * count, [object()] * count

    monkeypatch.setattr(recorder_import, "MAX_EV_HISTORY_STATES_PER_ENTITY_CHUNK", 2)
    monkeypatch.setattr(recorder_import, "_load_recorder_states", fake_load)
    monkeypatch.setattr(
        recorder_import,
        "_compact_ev_history_chunk",
        lambda charging, soc: ([], []),
    )

    recorder_import._load_bounded_ev_history(
        object(),
        "binary_sensor.ev_charging",
        "sensor.ev_soc",
        start,
        start + timedelta(days=30),
    )

    assert len(durations) == 728
    assert sum(duration == timedelta(hours=1) for duration in durations) == 720
    assert all(duration <= timedelta(hours=1) for duration in durations[8:])


def test_bounded_ev_history_rejects_excessive_compacted_rows(monkeypatch: Any) -> None:
    start = datetime(2026, 6, 27, tzinfo=UTC)
    states = [RecorderState("off", start + timedelta(minutes=index)) for index in range(3)]

    monkeypatch.setattr(recorder_import, "MAX_COMPACT_EV_HISTORY_STATES", 2)
    monkeypatch.setattr(
        recorder_import,
        "_load_recorder_states",
        lambda *args: (states, states),
    )
    monkeypatch.setattr(
        recorder_import,
        "_compact_ev_history_chunk",
        lambda charging, soc: (charging, soc),
    )

    with pytest.raises(recorder_import.EVHistoryLimitError, match="compacted_ev_history"):
        recorder_import._load_bounded_ev_history(
            object(),
            "binary_sensor.ev_charging",
            "sensor.ev_soc",
            start,
            start + timedelta(hours=1),
        )


def test_bounded_ev_history_rejects_one_hour_chunk_at_query_limit(monkeypatch: Any) -> None:
    start = datetime(2026, 6, 27, tzinfo=UTC)
    dense = [RecorderState("off", start)] * 2
    monkeypatch.setattr(recorder_import, "MAX_EV_HISTORY_STATES_PER_ENTITY_CHUNK", 2)
    monkeypatch.setattr(recorder_import, "_load_recorder_states", lambda *args: (dense, []))

    with pytest.raises(
        recorder_import.EVHistoryLimitError,
        match="binary_sensor.ev_charging",
    ):
        recorder_import._load_bounded_ev_history(
            object(),
            "binary_sensor.ev_charging",
            "sensor.ev_soc",
            start,
            start + timedelta(hours=1),
        )


def test_recorder_state_timestamp_rejects_rows_without_datetimes() -> None:
    assert recorder_import._recorder_state_timestamp(object()) is None
    assert recorder_import._recorder_state_timestamp(
        types.SimpleNamespace(last_changed="not-a-datetime", last_updated=1)
    ) is None


def test_recorder_load_states_uses_recorder_history_module(monkeypatch: Any) -> None:
    calls: list[dict[str, Any]] = []
    charging_states = [object()]
    soc_states = [object()]

    def fake_import_module(name: str) -> Any:
        assert name == "homeassistant.components.recorder.history"

        def state_changes_during_period(
            hass: Any,
            start_time: datetime,
            end_time: datetime,
            *,
            entity_id: str,
            no_attributes: bool,
            include_start_time_state: bool,
            limit: int,
        ) -> dict[str, list[Any]]:
            calls.append(
                {
                    "entity_id": entity_id,
                    "no_attributes": no_attributes,
                    "include_start_time_state": include_start_time_state,
                    "limit": limit,
                }
            )
            return {
                "binary_sensor.ev_charging": charging_states,
                "sensor.ev_soc": soc_states,
            }

        return types.SimpleNamespace(state_changes_during_period=state_changes_during_period)

    monkeypatch.setattr(recorder_import, "import_module", fake_import_module)

    charging, soc = recorder_import._load_recorder_states(
        FakeHass(),
        "binary_sensor.ev_charging",
        "sensor.ev_soc",
        datetime(2026, 6, 1, tzinfo=UTC),
        datetime(2026, 6, 27, tzinfo=UTC),
    )

    assert charging == charging_states
    assert soc == soc_states
    assert [call["entity_id"] for call in calls] == ["binary_sensor.ev_charging", "sensor.ev_soc"]
    assert all(
        call["limit"] == recorder_import.MAX_EV_HISTORY_STATES_PER_ENTITY_CHUNK
        for call in calls
    )


def test_ev_calibration_due_handles_invalid_and_naive_timestamps() -> None:
    aware_now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    naive_now = datetime(2026, 6, 27, 12, 0)
    kwargs = {
        "charging_entity": "sensor.charger",
        "soc_entity": "sensor.soc",
        "charge_rate_kw": 7,
    }
    matching = {
        "model_version": 1,
        "charging_entity_id": "sensor.charger",
        "soc_entity_id": "sensor.soc",
        "charge_rate_kw": 7,
    }

    assert recorder_import._ev_charge_calibration_due({}, now=aware_now, **kwargs) is True
    assert recorder_import._ev_charge_calibration_due(
        {**matching, "trained_at": "bad"}, now=aware_now, **kwargs
    ) is True
    assert recorder_import._ev_charge_calibration_due(matching, now=aware_now, **kwargs) is True
    assert recorder_import._ev_charge_calibration_due(
        {**matching, "trained_at": "2026-06-26T00:00:00"}, now=aware_now, **kwargs
    ) is True
    assert recorder_import._ev_charge_calibration_due(
        {**matching, "trained_at": "2026-06-26T00:00:00+00:00"}, now=naive_now, **kwargs
    ) is True
    assert recorder_import._ev_charge_calibration_matches(
        {**matching, "charge_rate_kw": "bad"}, **kwargs
    ) is False


def test_ev_failure_backoff_tracks_attempt_identity_and_recovers(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    mapping = {CONF_EV_CHARGING: "sensor.charger", CONF_EV_SOC: "sensor.soc"}
    calls = 0

    def load(*args: Any) -> tuple[list[Any], list[Any]]:
        nonlocal calls
        calls += 1
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(recorder_import, "_load_bounded_ev_history", load)
    async def run() -> None:
        model, changed, _ = await recorder_import.async_update_ev_charge_calibration(
            FakeHass(), mapping, {}, charge_rate_kw=7, now=now
        )
        assert changed
        assert "charging_entity_id" not in model
        recent = await recorder_import.async_update_ev_charge_calibration(
            FakeHass(), mapping, model, charge_rate_kw=7, now=now + timedelta(minutes=14)
        )
        assert recent == (model, False, "ev_charge_calibration_recent")
        assert calls == 1
        await recorder_import.async_update_ev_charge_calibration(
            FakeHass(), mapping, model, charge_rate_kw=7, now=now + timedelta(minutes=15)
        )
        assert calls == 2
        for changed_mapping, rate in (
            ({**mapping, CONF_EV_SOC: "sensor.new_soc"}, 7),
            ({**mapping, CONF_EV_CHARGING: "sensor.new_charger"}, 7),
            (mapping, 11),
        ):
            await recorder_import.async_update_ev_charge_calibration(
                FakeHass(), changed_mapping, model, charge_rate_kw=rate, now=now
            )
        assert calls == 5
        for timestamp in (None, "bad", (now + timedelta(days=1)).isoformat()):
            attempt = {**model["failed_attempt"], "attempted_at": timestamp}
            assert recorder_import._ev_charge_calibration_due(
                {"failed_attempt": attempt}, now=now,
                charging_entity="sensor.charger", soc_entity="sensor.soc", charge_rate_kw=7,
            )
        attempt = {**model["failed_attempt"], "model_version": -1}
        assert recorder_import._ev_charge_calibration_due(
            {"failed_attempt": attempt}, now=now,
            charging_entity="sensor.charger", soc_entity="sensor.soc", charge_rate_kw=7,
        )
        monkeypatch.setattr(recorder_import, "_load_bounded_ev_history", lambda *args: ([], []))
        recovered, _, _ = await recorder_import.async_update_ev_charge_calibration(
            FakeHass(), mapping, model, charge_rate_kw=7, now=now + timedelta(minutes=15)
        )
        assert "failed_attempt" not in recovered
    asyncio.run(run())


def test_ev_calibration_build_executes_off_loop_and_cancellation_propagates(monkeypatch: Any) -> None:
    import threading

    main_thread = threading.get_ident()
    monkeypatch.setattr(recorder_import, "_load_bounded_ev_history", lambda *args: ([], []))
    original = recorder_import.build_ev_charge_calibration
    build_threads: list[int] = []

    def build(*args: Any, **kwargs: Any) -> dict[str, Any]:
        build_threads.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(recorder_import, "build_ev_charge_calibration", build)
    class ThreadHass(FakeHass):
        async def async_add_executor_job(self, fn: Any, *args: Any) -> Any:
            return await asyncio.to_thread(fn, *args)

    monkeypatch.setattr(recorder_import, "_recorder_executor", lambda hass: hass.async_add_executor_job)
    async def run() -> None:
        await recorder_import.async_update_ev_charge_calibration(
            ThreadHass(), {CONF_EV_CHARGING: "sensor.charger", CONF_EV_SOC: "sensor.soc"},
            {}, charge_rate_kw=7, now=datetime(2026, 6, 27, tzinfo=UTC),
        )
        assert build_threads and build_threads[0] != main_thread
        async def cancelled(*args: Any) -> Any:
            raise asyncio.CancelledError
        monkeypatch.setattr(recorder_import, "_recorder_executor", lambda hass: cancelled)
        with pytest.raises(asyncio.CancelledError):
            await recorder_import.async_update_ev_charge_calibration(
                ThreadHass(), {CONF_EV_CHARGING: "sensor.charger", CONF_EV_SOC: "sensor.soc"},
                {}, charge_rate_kw=7, now=datetime(2026, 6, 27, tzinfo=UTC),
            )
    asyncio.run(run())


class RetainedLoadHistory:
    """Recorder double with a movable cutoff and a single household load state."""

    def __init__(self, cutoff: datetime) -> None:
        self.cutoff = cutoff
        self.state = "1"

    def __call__(self, *args: Any) -> dict[str, list[Any]]:
        start, end = args[-2:]
        rows = [RecorderState(self.state, max(start, self.cutoff))] if end > self.cutoff else []
        return {"load": rows, "ev_charging": [], "hvac_power": []}


def test_load_history_survives_purge_without_masking_outages(monkeypatch: Any) -> None:
    now = datetime(2026, 6, 27, 12, tzinfo=UTC)
    history = RetainedLoadHistory(datetime(2026, 6, 17, tzinfo=UTC))
    monkeypatch.setattr(recorder_import, "_load_household_forecast_states", history)
    hass = ForecastHass({"sensor.house_load": CurrentState("1")})

    def train(model: dict[str, Any]) -> dict[str, Any]:
        return asyncio.run(recorder_import.async_update_builtin_load_forecast(
            hass, {CONF_HOUSEHOLD_LOAD: "sensor.house_load"}, model, now=now, timezone="UTC", force=True,
        ))[0]

    first = train({})
    assert first["history_days"] == 10
    original_cutoff = history.cutoff
    history.cutoff = now + timedelta(days=2)
    now += timedelta(days=1)
    empty = train(first)
    assert empty["trained_at"] == first["trained_at"]
    assert empty["last_training_history"]["usable_intervals"] == 0
    assert empty["load_history"]["days"]["2026-06-26"] == [1.0] * 96
    history.cutoff = datetime(2026, 6, 27, 23, 45, tzinfo=UTC)
    sparse_yesterday = train(first)
    assert sparse_yesterday["trained_at"] == first["trained_at"]
    assert sparse_yesterday["last_training_history"]["cached_days"] == 0
    history.cutoff = original_cutoff + timedelta(days=8)
    assert train(empty)["last_training_history"]["usable_intervals"] == 960
    with monkeypatch.context() as failing:
        def fail(*args: Any) -> None:
            raise RuntimeError("Recorder unavailable")

        failing.setattr(recorder_import, "_load_household_forecast_states", fail)
        reset = train({**first, "contract_version": FORECAST_CONTRACT_VERSION - 1})
    assert reset["load_history"] == {}
    assert train(reset)["last_training_history"]["cached_days"] == 0
    restored = train(first)
    assert restored["status"] == "ready"
    assert restored["history_days"] == 10
    assert restored["last_training_history"]["cached_days"] == 7
    assert restored["history_started_on"] == "2026-06-18"
    assert restored["last_training_history"]["usable_intervals"] == 960
    for bad in (
        {},
        {**first["load_history"], "key": {**first["load_history"]["key"], "load": "sensor.replaced"}},
        {"key": first["load_history"]["key"], "days": {"2026-06-24": [-1] * 96}},
    ):
        assert train({**first, "load_history": bad})["last_training_history"]["cached_days"] == 0
    sparse = {**first["load_history"], "days": {**first["load_history"]["days"], "2026-06-24": [None] * 96}}
    assert train({**first, "load_history": sparse})["last_training_history"]["cached_days"] == 6
    history.cutoff += timedelta(minutes=5)
    assert train(first)["last_training_history"]["cached_days"] == 7
    history.cutoff += timedelta(minutes=115)
    partial = train(first)
    assert partial["last_training_history"]["usable_intervals"] == 960
    history.cutoff -= timedelta(hours=2)
    history.state = "unavailable"
    now += timedelta(hours=6)
    retained = train(restored)
    assert retained["trained_at"] == restored["trained_at"]
    assert retained["last_training_history"]["coverage"] == 0
    assert retained["last_training_history"]["cached_days"] == 0
    assert retained["last_training_history"]["excluded"]["load_unavailable"] == 288
    assert "insufficient_history_coverage" in retained["last_training_quality_failures"]


def test_purge_recovery_skips_sydney_dst_transition(monkeypatch: Any) -> None:
    history = RetainedLoadHistory(datetime(2026, 9, 20, tzinfo=UTC))
    monkeypatch.setattr(recorder_import, "_load_household_forecast_states", history)

    def train(day: int, cache: Any = None) -> dict[str, Any]:
        return recorder_import._build_household_load_forecast_model(
            object(), "sensor.load", None, None, datetime(2026, 10, day, tzinfo=UTC),
            "Australia/Sydney", "kW", "", cache,
        )

    original = train(4)
    history.cutoff = datetime(2026, 10, 3, 14, tzinfo=UTC)
    transition = train(5, original["load_history"])
    assert transition["last_training_history"]["cached_days"] == 0
    assert transition["status"] == "learning"
    assert "2026-10-04" not in transition["load_history"]["days"]
    history.cutoff = datetime(2026, 10, 4, 13, tzinfo=UTC)  # Oct 5 midnight in Sydney
    partial = train(7, transition["load_history"])
    assert partial["last_training_history"]["cached_days"] == 7
    # Oct 5 has no eligible previous day for the persistence comparison.
    assert "insufficient_holdout_samples" in partial["quality_failures"]
    restored = train(8, partial["load_history"])
    assert restored["last_training_history"]["cached_days"] == 6
    assert restored["history_days"] == 9
    assert restored["status"] == "ready"

@pytest.mark.parametrize(
    ("ev", "hvac", "reason"),
    [("binary_sensor.charging", None, "ev_unknown"), (None, "sensor.hvac_power", "hvac_unknown")],
)
def test_mapped_empty_cleaner_cannot_train_on_gross_load(
    monkeypatch: Any, ev: str | None, hvac: str | None, reason: str,
) -> None:
    history = RetainedLoadHistory(datetime(2026, 6, 1, tzinfo=UTC))
    monkeypatch.setattr(recorder_import, "_load_household_forecast_states", history)
    model = recorder_import._build_household_load_forecast_model(
        object(), "sensor.load", ev, hvac, datetime(2026, 6, 27, tzinfo=UTC), "UTC", "kW", "kW",
    )
    assert model["status"] == "learning"
    assert model["last_training_history"]["excluded"] == {reason: 960}
    assert model["last_training_history"]["usable_intervals"] == 0

def test_cleaner_only_chunk_prevents_reuse_of_conflicting_cached_load(monkeypatch: Any) -> None:
    start = datetime(2026, 6, 17, tzinfo=UTC)
    history = RetainedLoadHistory(start)
    charging = start

    def read(*args: Any) -> dict[str, list[Any]]:
        rows = history(*args)
        chunk_start, chunk_end = args[-2:]
        if charging < chunk_end:
            state = "on" if charging > start and chunk_start < history.cutoff else "off"
            rows["ev_charging"] = [RecorderState(state, max(chunk_start, charging))]
        return rows

    monkeypatch.setattr(recorder_import, "_load_household_forecast_states", read)
    args = (object(), "sensor.load", "binary_sensor.charging", None, start + timedelta(days=10), "UTC", "kW", "")
    first = recorder_import._build_household_load_forecast_model(*args)
    history.cutoff = start + timedelta(days=7)
    charging = history.cutoff - timedelta(days=1)
    retrained = recorder_import._build_household_load_forecast_model(*args, first["load_history"])
    assert retrained["last_training_history"]["cached_days"] == 6
    assert retrained["load_history"]["days"]["2026-06-23"] == [None] * 96
    assert retrained["history_coverage"] == 0.9


@pytest.mark.parametrize(
    ("previous_source", "previous_zone"),
    [("sensor.previous", "UTC"), ("sensor.load", "Australia/Sydney")],
)
def test_recorder_failure_after_remap_respects_backoff(
    monkeypatch: Any, previous_source: str, previous_zone: str,
) -> None:
    now = datetime(2026, 6, 27, 23, 45, tzinfo=UTC)
    previous = build_load_forecast_model(
        [RecorderState("1", now - timedelta(days=11))], now=now, timezone=previous_zone,
        source_entity_id=previous_source, load_unit="kW",
    )
    assert previous["status"] == "ready"

    def unavailable(*args: Any) -> None:
        raise recorder_import.LoadForecastRecorderError

    monkeypatch.setattr(recorder_import, "_build_household_load_forecast_model", unavailable)
    failed, _, _ = asyncio.run(recorder_import.async_update_builtin_load_forecast(
        ForecastHass({"sensor.load": CurrentState("1")}), {CONF_HOUSEHOLD_LOAD: "sensor.load"},
        previous, now=now, timezone="UTC",
    ))
    assert failed["status"] == "failed"
    assert "trained_at" not in failed
    assert failed["load_history"] == {}
    for minutes, expected in [(1, False), (16, False), (360, True)]:
        assert recorder_import.training_due(
            failed, now=now + timedelta(minutes=minutes), source_entity_id="sensor.load", timezone="UTC",
        ) is expected
