"""Enphase mode changes must match the vehicle, charger and settled feedback."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import HomeAssistant, State
from test_ai_schedule import _OPTIONS
from test_ev_modes import DATA, MAPPING, NOW, context, mode_action, store

from custom_components.ha_energy_planner import enphase_charger as native
from custom_components.ha_energy_planner.executor import Executor


@pytest.fixture
def charger():
    raw = json.loads((Path(__file__).parent / "fixtures/enphase_charger/native_mode.json").read_text())
    states = {key: SimpleNamespace(entity_id=key, **value) for key, value in raw.items()}
    states[DATA["ev_connected_entity"]] = SimpleNamespace(state="on", attributes={})
    states["sensor.soc"] = SimpleNamespace(state="79", attributes={})
    states["sensor.target"] = SimpleNamespace(state="80", attributes={})
    hass = SimpleNamespace(states=SimpleNamespace(get=states.get), services=SimpleNamespace(async_call=AsyncMock()))
    return hass, states, store()


@pytest.mark.parametrize(
    "conflict",
    [
        "option",
        "unavailable",
        "pending",
        "missing_manual",
        "requested",
        "malformed",
        "restored",
        "wrong_receipt",
    ],
)
def test_inconsistent_native_baseline_never_dispatches(charger, conflict):
    hass, states, saved = charger
    select = states["select.mode"]
    status = states["sensor.update_status"]
    if conflict == "option":
        select.state = "Green"
    elif conflict == "unavailable":
        status.state = "unavailable"
    elif conflict == "pending":
        status.attributes["updates"]["charge_mode"]["status"] = "pending"
    elif conflict == "missing_manual":
        select.attributes["options"].remove("Manual")
    elif conflict == "requested":
        states["sensor.charge_mode"].attributes["requested_mode"] = "GREEN_CHARGING"
    elif conflict == "malformed":
        status.attributes["updates"] = []
    elif conflict == "restored":
        status.attributes["restored"] = True
    else:
        status.attributes["updates"]["charge_mode"]["confirmed"]["mode"] = "GREEN_CHARGING"
    assert not asyncio.run(native.native_mode(hass, saved, MAPPING, acquire=True, guard=lambda: True))
    hass.services.async_call.assert_not_awaited()
    assert not saved.data


@pytest.mark.parametrize(
    "change",
    ["session", "select", "receipt", "pending_amps", "mapping", "unplug", "target", "soc"],
)
def test_native_dispatch_rechecks_after_saving(charger, monkeypatch, change):
    hass, states, saved = charger
    mapping = MAPPING.copy()
    monkeypatch.setattr(native, "charger_entities", lambda *args: mapping.copy())
    executor = SimpleNamespace(
        ev_start_blocked=lambda: False,
        hass=hass,
        store=saved,
        entry_data=dict(DATA, ev_soc_entity="sensor.soc", ev_smart_charging_target_soc_entity="sensor.target"),
    )
    adapter = SimpleNamespace(
        command_guard=Mock(return_value=True), async_execute=AsyncMock(), can_prepare_limit=lambda _: True
    )
    action = mode_action(context(NOW), _OPTIONS, NOW)

    async def intervene():
        if change == "session":
            adapter.command_guard.return_value = False
        elif change == "unplug":
            states[DATA["ev_connected_entity"]].state = "off"
        elif change == "target":
            states["sensor.target"].state = "79"
        elif change == "soc":
            states["sensor.soc"].state = "80%"
        elif change == "select":
            states["select.mode"] = SimpleNamespace(state="Green", attributes=states["select.mode"].attributes)
        elif change == "pending_amps":
            states["sensor.update_status"].state = "pending"
        elif change == "receipt":
            states["sensor.update_status"].attributes["updates"]["charge_mode"]["status"] = "pending"
        else:
            mapping["mode_select"] = "select.replacement"

    saved.async_flush.side_effect = intervene
    result = asyncio.run(Executor._async_dispatch_ev(executor, adapter, action, lambda: True, context(NOW)))
    assert not result.command_sent and not result.applied
    assert not saved.data["ev_native_mode"]
    hass.services.async_call.assert_not_awaited()
    adapter.async_execute.assert_not_awaited()


@pytest.mark.parametrize("driver_changed", [False, True])
def test_existing_manual_tracks_driver_changes_without_rewriting_mode(charger, driver_changed):
    hass, states, saved = charger
    states["sensor.update_status"].attributes["updates"] = {}
    states["sensor.charge_mode"].state = native.MANUAL
    states["select.mode"].state = "Manual"

    def request(acquire):
        return asyncio.run(native.native_mode(hass, saved, MAPPING, acquire=acquire, guard=lambda: True))

    assert request(True)
    assert saved.data["ev_native_mode"]["confirmed"] is True
    if driver_changed:
        states["sensor.charge_mode"].state = "SMART_CHARGING"
        states["select.mode"].state = "Smart"
        assert not request(True)
        assert saved.data["ev_native_superseded"]["mode"] == "SMART_CHARGING"
    assert request(False)
    assert not saved.data["ev_native_mode"]
    hass.services.async_call.assert_not_awaited()


def test_native_labels_use_enphase_translations(monkeypatch):
    hass = Mock(spec=HomeAssistant)
    hass.config = SimpleNamespace(language="de")
    monkeypatch.setattr(
        native,
        "async_get_cached_translations",
        lambda hass, language, category, domain: {
            f"component.{domain}.{category}.sensor.shared_labels.state.green_charging": "Grün",
        },
    )
    assert native._mode_label(hass, "GREEN_CHARGING") == "Grün"
    assert native._mode_label(hass, "SCHEDULED_CHARGING") == "Scheduled"


def test_never_suggest_one_of_multiple_chargers(monkeypatch):
    devices = {
        f"switch.charger_{key}": SimpleNamespace(
            platform="enphase_ev",
            unique_id=f"enphase_ev_{key}_charging_switch",
            device_id=key,
            disabled_by=None,
        )
        for key in ("first", "second")
    }
    monkeypatch.setattr(native.er, "async_get", lambda hass: SimpleNamespace(entities=devices))
    assert native.charger_entities(Mock(spec=HomeAssistant), {}, suggest=True) == {}


def test_another_charger_claims_surplus_while_saving_manual(charger, monkeypatch):
    from test_ev_dispatch import dispatch_setup

    hass, _, saved = charger
    executor, _, _, _ = dispatch_setup([0.1, 0.8, 0.8, 0.8])
    executor.hass = hass
    executor.options.update(ev_limit_min=6, ev_limit_max=32, ev_voltage=230)
    hass.data = {}
    executor.store = saved
    executor.entry_data = DATA
    monkeypatch.setattr(native, "charger_entities", lambda *args: MAPPING)
    ctx = context()
    from homeassistant.util import dt as dt_util

    monkeypatch.setattr(dt_util, "utcnow", lambda: ctx.created_at)
    action = mode_action(ctx, _OPTIONS, "green_charge")
    assert executor._reserve_ev_grid_capacity(action, ctx, ctx.created_at)[0] is None

    def allowed():
        return executor._ev_start_headroom_available(action, ctx)

    def intervene():
        executor._ev_grid_reservations()["other"] = {"load_kw": 0.5, "limit_kw": 50}

    assert allowed()
    saved.async_flush.side_effect = intervene
    adapter = SimpleNamespace(command_guard=lambda: True, async_execute=AsyncMock(), can_prepare_limit=lambda _: True)
    result = asyncio.run(executor._async_dispatch_ev(adapter, action, allowed, ctx))
    assert not result.command_sent and not result.applied
    hass.services.async_call.assert_not_awaited()
    adapter.async_execute.assert_not_awaited()
    assert not allowed()
    action.desired_state["green_other_kw"] = 0.5
    assert allowed()


@pytest.mark.parametrize("interruption", [TimeoutError, asyncio.CancelledError])
def test_restore_interrupted_after_dispatch_cannot_reacquire(charger, interruption):
    hass, states, saved = charger
    baseline = {"mode": "SMART_CHARGING", "key": "dedicated", "entities": MAPPING, "option": "Smart", "confirmed": True}
    saved.data["ev_native_mode"] = baseline
    states["sensor.charge_mode"].state = native.MANUAL
    states["select.mode"].state = "Manual"
    states["sensor.update_status"].attributes["updates"]["charge_mode"]["confirmed"]["mode"] = native.MANUAL
    hass.services.async_call.side_effect = interruption

    def request(acquire):
        return asyncio.run(native.native_mode(hass, saved, MAPPING, acquire=acquire, guard=lambda: True))

    if interruption is asyncio.CancelledError:
        with pytest.raises(asyncio.CancelledError):
            request(False)
    else:
        assert not request(False)
    assert saved.data["ev_native_mode"] == {**baseline, "confirmed": False}
    assert not request(True)
    assert saved.data["ev_native_superseded"]
    hass.services.async_call.assert_awaited_once()


@pytest.fixture
def manual_baseline():
    return {"mode": native.MANUAL, "confirmed": True, "key": "mini", "entities": MAPPING.copy(), "option": "Manual"}


def test_boot_waits_for_manual_readback_without_reacquiring_another_car(charger, manual_baseline):
    hass, states, saved = charger
    saved.data["ev_native_mode"] = manual_baseline
    sensor = states["sensor.charge_mode"]
    # The optimistic Smart select alone cannot establish a driver change.
    assert states["select.mode"].state == "Smart"
    sensor.state = "unavailable"
    asyncio.run(native.async_forget_native_mode(hass, saved, manual_baseline, startup=True))
    assert saved.data == {"ev_native_mode": manual_baseline}

    def acquire(key):
        return asyncio.run(native.native_mode(hass, saved, MAPPING, acquire=True, guard=lambda: True, key=key))

    assert not acquire("mini")
    sensor.state = native.MANUAL
    states["select.mode"].state = "Manual"
    assert not acquire("mini")
    states["sensor.update_status"].attributes["updates"] = {}
    assert not acquire("other")
    assert acquire("mini")
    sensor.state = "SMART_CHARGING"
    asyncio.run(native.async_forget_native_mode(hass, saved, manual_baseline, startup=True))
    assert saved.data["ev_native_superseded"]["mode"] == "SMART_CHARGING"
    hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize("late", ["select.mode", "sensor.update_status"])
def test_manual_sensor_precedes_other_startup_feedback(charger, manual_baseline, late):
    hass, states, saved = charger
    saved.data["ev_native_mode"] = manual_baseline
    states["sensor.charge_mode"].state = native.MANUAL
    states["select.mode"].state = "Manual"
    states["sensor.update_status"].attributes["updates"] = {}
    delayed = states.pop(late)

    def acquire():
        return asyncio.run(native.native_mode(hass, saved, MAPPING, acquire=True, guard=lambda: True, key="mini"))

    asyncio.run(native.async_forget_native_mode(hass, saved, manual_baseline, startup=True))
    assert saved.data == {"ev_native_mode": manual_baseline}
    assert not acquire()
    states[late] = delayed
    assert acquire()
    hass.services.async_call.assert_not_awaited()


def test_startup_conflicting_select_is_not_missing_feedback(charger, manual_baseline):
    hass, states, saved = charger
    states["sensor.charge_mode"].state = native.MANUAL
    states.pop("sensor.update_status")
    saved.data["ev_native_mode"] = manual_baseline
    asyncio.run(native.async_forget_native_mode(hass, saved, manual_baseline, startup=True))
    assert saved.data["ev_native_superseded"] == {"mode": "unknown"}
    hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize("boundary", ["same", "swap", "unplug", "driver"])
def test_late_enphase_startup_after_core_running(boundary):
    from test_vehicles import make_coordinator, setup

    async def run():
        hass, data = setup()
        hass.is_running = True
        coordinator = make_coordinator(hass, data)
        coordinator.store.async_flush = AsyncMock()
        saved = coordinator.store.data
        baseline = {
            "key": "A",
            "confirmed": True,
            "mode": "MANUAL_CHARGING",
            "option": "Manual",
            "entities": {"mode_sensor": "sensor.mode", "mode_select": "select.mode"},
        }
        saved["ev_native_mode"] = baseline
        values = hass.states.values
        values.update({"binary_sensor.plug": "unknown", "sensor.a_port": "unknown"})
        await coordinator._async_reconcile_vehicle_ownership()
        values["binary_sensor.plug"] = "on"
        values["sensor.mode"] = "unavailable"
        await coordinator._async_reconcile_vehicle_ownership()
        assert saved["ev_native_mode"] == baseline
        assert not saved.get("ev_native_superseded")
        assert not coordinator._ev_command_guard()()

        values["sensor.a_port"] = "CONNECTED"
        if boundary == "swap":
            values.update({"sensor.a_port": "DISCONNECTED", "sensor.b_port": "CONNECTED"})
        elif boundary == "unplug":
            values["binary_sensor.plug"] = "off"
        elif boundary == "driver":
            values.update({"sensor.mode": "SMART_CHARGING", "sensor.a_soc": "unknown"})
        await coordinator._async_reconcile_vehicle_ownership()
        if boundary == "same":
            # Vehicle data may arrive, then drop out before Enphase settles.
            values["sensor.a_soc"] = "unavailable"
            await coordinator._async_reconcile_vehicle_ownership()
            assert saved["ev_native_mode"] == baseline
            assert not saved.get("ev_native_superseded")
            values["sensor.a_soc"] = "35"
            await coordinator._async_reconcile_vehicle_ownership()
            # The settled read can arrive without changing vehicle identity.
            values.update({"sensor.mode": "MANUAL_CHARGING", "select.mode": "Manual"})
            get_state = hass.states.get
            hass.states.get = lambda entity: (
                State(entity, "Manual", {"options": ["Manual"]}) if entity == "select.mode" else get_state(entity)
            )
            await coordinator._async_reconcile_vehicle_ownership()
            assert saved["ev_native_mode"] == baseline
            assert not saved.get("ev_native_superseded")
            # A later outage is no longer part of startup.
            values.update({"sensor.mode": "unavailable", "sensor.a_soc": "unavailable"})
            await coordinator._async_reconcile_vehicle_ownership()
            assert saved["ev_native_superseded"] == {"mode": "unknown"}
        else:
            assert not saved["ev_native_mode"]
            assert saved["ev_native_superseded"]["mode"] == ("SMART_CHARGING" if boundary == "driver" else "unknown")
        for call in hass.services.async_call.await_args_list:
            assert call.args[:2] == ("persistent_notification", "dismiss")

    asyncio.run(run())
