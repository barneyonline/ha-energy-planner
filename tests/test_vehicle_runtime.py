"""Restart and uncertain adjustment evidence for vehicle preferences."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.ha_energy_planner import vehicle_runtime as runtime
from custom_components.ha_energy_planner.ev_modes import GREEN, OFF
from custom_components.ha_energy_planner.storage import PlannerStore, _normalize_loaded_data

NOW = datetime(2026, 12, 16, 12, tzinfo=UTC)
HOLD = {
    "key": "car",
    "entity": "number.current",
    "amps": 12,
    "manual": True,
    "until": (NOW + timedelta(minutes=45)).isoformat(),
}
BASELINE = {
    "key": "car",
    "mode": "SMART_CHARGING",
    "option": "Smart",
    "confirmed": True,
    "entities": {"mode_select": "select.mode", "mode_sensor": "sensor.mode"},
}


@pytest.mark.parametrize("confirmed", [True, False])
def test_reload_retains_ownership_and_valid_preferences(confirmed):
    baseline = dict(BASELINE, confirmed=confirmed)
    data = _normalize_loaded_data(
        {
            "vehicle_modes": {"car": GREEN, "other": "bad", "third": [], "": GREEN},
            "ev_native_mode": baseline,
            "ev_green_runtime": dict(HOLD, changes=[NOW.isoformat(), "not a date", None]),
        }
    )
    assert data["vehicle_modes"] == {"car": GREEN, "other": OFF, "third": OFF}
    assert data["ev_native_mode"] == baseline
    assert data["ev_green_runtime"] == dict(HOLD, changes=[NOW.isoformat()])


@pytest.mark.parametrize(
    "invalid",
    [
        {"key": ""},
        {"mode": []},
        {"confirmed": "true"},
        {"option": None},
        {"entities": []},
        {"entities": {}},
        {"entities": {"mode_select": "", "mode_sensor": "sensor.mode"}},
    ],
)
def test_corrupt_restoration_cannot_authorize_a_new_takeover(invalid):
    data = _normalize_loaded_data({"ev_native_mode": {**BASELINE, **invalid}})
    assert "ev_native_mode" not in data
    assert data["ev_native_superseded"] == {"mode": "unknown"}


@pytest.mark.parametrize(
    "invalid",
    [
        {"key": None},
        {"entity": ""},
        {"amps": False},
        {"amps": 0},
        {"amps": 1.5},
        {"until": "2026-12-16"},
        {"manual": "yes"},
    ],
)
def test_bad_hold_preserves_only_valid_adjustments(invalid):
    data = _normalize_loaded_data(
        {
            "ev_green_runtime": {**HOLD, **invalid, "changes": [NOW.isoformat()]},
            "ev_native_superseded": {"mode": {}},
        }
    )
    assert data["ev_green_runtime"] == {"changes": [NOW.isoformat()]}
    assert data["ev_native_superseded"] == {"mode": "unknown"}


def test_uncertain_attempt_preserves_hold_and_survives_release():
    data = _normalize_loaded_data(
        {
            "ev_green_runtime": dict(HOLD, changes=None),
            "ev_native_mode": [],
        }
    )
    assert data["ev_green_runtime"] == HOLD
    assert "ev_native_mode" not in data

    async def save(key, value):
        data[key] = value

    async def run():
        store = SimpleNamespace(data=data, async_save_ev_setting=save)
        await runtime.record_adjustment_attempt(store, NOW - timedelta(days=1), 1)
        await runtime.record_adjustment_attempt(store, NOW, 1)
        assert data["ev_green_runtime"] == dict(HOLD, changes=[NOW.isoformat()])
        await runtime.clear_green_hold(store)
        await runtime.clear_green_hold(store)
        assert _normalize_loaded_data(data)["ev_green_runtime"] == {"changes": [NOW.isoformat()]}

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["cancelled", "confirmed", "unsent", "superseded"])
def test_adjustment_budget_survives_restart_wait(monkeypatch, outcome):
    from homeassistant.core import State
    from homeassistant.util import dt as dt_util
    from test_ai_schedule import _NOW, _OPTIONS
    from test_ev_modes import CAP, DATA, context, mode_action, store

    from custom_components.ha_energy_planner import executor as execution
    from custom_components.ha_energy_planner.ev_adapter import EVChargerAdapter

    now = _NOW
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(execution, "acquire_manual", AsyncMock(return_value=lambda: True))
    ctx = context()
    ctx.ev_charging = True
    options = dict(_OPTIONS, green_daily_adjustments=1, ev_limit_min=6, ev_limit_max=32, ev_voltage=230)
    action = mode_action(ctx, options, GREEN)
    saved = store()
    meta = {"min": 6, "max": 32, "step": 1, "unit_of_measurement": "A"}
    states = {
        CAP.entity_id: State(CAP.entity_id, str(CAP.current + 1e-7), meta),
        DATA["ev_connected_entity"]: State(DATA["ev_connected_entity"], "on"),
        DATA["ev_charging_entity"]: State(DATA["ev_charging_entity"], "on"),
    }
    if outcome == "superseded":
        saved.async_flush.side_effect = lambda: states.update({CAP.entity_id: State(CAP.entity_id, "12", meta)})

    async def write(domain, service, payload, **kwargs):
        saved.async_flush.assert_awaited_once()
        assert (domain, service) == ("number", "set_value")
        states[CAP.entity_id] = State(CAP.entity_id, str(payload["value"]), meta)

    async def restart(_seconds):
        nonlocal now
        hass.services.async_call.assert_awaited_once()
        if outcome == "cancelled":
            raise asyncio.CancelledError
        now += timedelta(seconds=30)
        power = DATA["ev_power_entity"]
        states[power] = State(
            power, "4.6", {"unit_of_measurement": "kW"}, last_updated=now, last_changed=now, last_reported=now
        )

    monkeypatch.setattr(asyncio, "sleep", restart)
    hass = SimpleNamespace(
        states=SimpleNamespace(get=states.get), services=SimpleNamespace(async_call=AsyncMock(side_effect=write))
    )
    executor = SimpleNamespace(
        hass=hass, entry_data=DATA, options=options, store=saved, ev_start_blocked=lambda: False,
        _ev_start_headroom_available=lambda *_: True, _expect_ev_start_feedback=lambda: None,
    )
    adapter = EVChargerAdapter(hass, DATA, power_options=options)

    def dispatch():
        return asyncio.run(
            execution.Executor._async_dispatch_ev(
                executor,
                adapter,
                action,
                lambda: outcome != "unsent",
                ctx,
            )
        )

    if outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            dispatch()
    elif outcome == "confirmed":
        assert dispatch().applied
        asyncio.run(runtime.record_current(saved, action.desired_state, now, options))
    else:
        assert not dispatch().power_limit_written
        hass.services.async_call.assert_not_awaited()
        assert saved.data["ev_green_runtime"]["changes"] == []
        return
    saved.data = _normalize_loaded_data(saved.data)
    assert saved.data["ev_green_runtime"]["changes"] == [_NOW.isoformat()]
    assert dispatch().reason == "green_adjustment_limit"
    hass.services.async_call.assert_awaited_once()


def test_unconfigured_vehicle_does_not_change_evidence():
    store = SimpleNamespace(data={})
    coordinator = SimpleNamespace(hass=None, store=store)
    context = SimpleNamespace(ev_evidence={})
    asyncio.run(runtime.capture_vehicle_mode(coordinator, context, None, {}))
    assert not context.ev_evidence


@pytest.mark.parametrize("baseline", [BASELINE, [], None, False])
def test_pending_native_restore_prevents_store_removal(baseline):
    backend = SimpleNamespace(
        async_load=AsyncMock(return_value={"ev_native_mode": baseline}),
        async_remove=AsyncMock(),
    )
    assert not asyncio.run(PlannerStore.async_remove_if_safe(SimpleNamespace(_store=backend)))
    backend.async_remove.assert_not_awaited()


def test_corrupt_preferences_require_a_new_choice_for_each_vehicle():
    data = _normalize_loaded_data({"vehicle_modes": [], "ev_native_mode": [], "ev_green_runtime": []})
    assert "ev_green_runtime" not in data
    assert data["ev_native_superseded"] == {"mode": "unknown"}
    assert runtime.selected_mode(data, "a") == OFF
    data["vehicle_modes"]["a"] = runtime.AUTO
    recovered = _normalize_loaded_data(data)
    assert runtime.selected_mode(recovered, "a") == runtime.AUTO
    assert runtime.selected_mode(recovered, "b") == OFF


@pytest.mark.parametrize("failure", [OSError, asyncio.CancelledError])
def test_unsent_adjustment_rolls_back_after_failed_provisional_save(failure):
    from test_ev_modes import store

    saved = store()
    saved.data["ev_green_runtime"] = HOLD
    saved.async_flush.side_effect = [failure, None]
    with pytest.raises(failure):
        asyncio.run(runtime.record_adjustment_attempt(saved, NOW, 1))
    assert saved.data["ev_green_runtime"] == HOLD
    assert saved.async_flush.await_count == 2
