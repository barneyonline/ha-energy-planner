"""Vehicle intent, physical current, forecast coverage and provider boundaries."""

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from test_ai_schedule import _NOW, _OPTIONS, _action, _context, _reply

from custom_components.ha_energy_planner import enphase_charger as native
from custom_components.ha_energy_planner import vehicle_entities as entities
from custom_components.ha_energy_planner import vehicle_runtime
from custom_components.ha_energy_planner.ai_projection import permitted_targets, project
from custom_components.ha_energy_planner.ai_schedule import ScheduleError, decode_schedule, instructions
from custom_components.ha_energy_planner.calendar import _ev_charging_events
from custom_components.ha_energy_planner.coordinator import EnergyPlannerCoordinator
from custom_components.ha_energy_planner.ev_control import reserve_ev_grid_capacity
from custom_components.ha_energy_planner.ev_modes import AUTO, GREEN, GREEN_OPERATION, NOW, OFF, mode_action
from custom_components.ha_energy_planner.ev_policy import PowerCapability, power_capability
from custom_components.ha_energy_planner.plan_presentation import ev_decision_explanation
from custom_components.ha_energy_planner.planner import DryRunPlanner
from custom_components.ha_energy_planner.storage import PlannerStore
from custom_components.ha_energy_planner.vehicle_runtime import MeterSample

CAP = PowerCapability("number.amps", "A", 6, 32, 1, 6, 0.23, 15)
MAPPING = {k: f"sensor.{v}" for k, v in native.ROLES.items()}
MAPPING.update(ev_charger_entity="switch.charger", ev_power_limit_entity="number.amps", mode_select="select.mode")
DATA = {k: v for k, v in MAPPING.items() if k.startswith("ev_")}


def context(mode=GREEN, surplus=4.6, **kwargs):
    ctx = _context()
    for slot in ctx.slots:
        slot.pv_forecast_kw = surplus + 1
        slot.baseline_load_forecast_kw = 1
    ctx.ev_evidence.update(
        vehicle_mode=mode,
        power_capability=CAP,
        green_supported=True,
        green_other_kw=0,
        green_remaining=24,
        has_battery=False,
    )
    ctx.ev_evidence.update(kwargs)
    return ctx


def test_forecast_uses_lowest_contiguous_power():
    ctx = context()
    ctx.slots.append(replace(ctx.slots[-1], valid_at=_NOW + timedelta(hours=1)))
    ctx.slots[3].pv_forecast_lower_kw = 4.5
    action = DryRunPlanner(_OPTIONS).create_plan(ctx).next_action
    assert action.desired_state["power_limit"]["value"] == 15
    assert action.desired_state["allocated_slots"][6]["physical_power_kw"] == pytest.approx(3.45)
    assert action.desired_state["allocated_slots"][7]["physical_power_kw"] == pytest.approx(4.6)
    assert "15 A" in ev_decision_explanation(action.desired_state)
    assert "Green charge" in _ev_charging_events(action, 5)[0].description
    assert reserve_ev_grid_capacity({"other": {"load_kw": 1}}, "a", action, ctx, _NOW, _OPTIONS)[0]
    ctx.slots.pop(2)
    assert not mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_required_now"]
    ctx = context()
    ctx.slots[0].pv_forecast_kw = None
    assert mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_reason"] == "green_forecast_unavailable"
    ctx = context(power_capability=replace(CAP, kw_per_unit=0.69))
    assert mode_action(ctx, _OPTIONS, GREEN).desired_state["power_limit"]["value"] == 6
    ctx.slots[2].import_price = 0.9
    options = dict(_OPTIONS, ev_price_limit_enabled=True, ev_max_import_price=0.2)
    assert not mode_action(ctx, options, GREEN).desired_state["charging_required_now"]


@pytest.mark.parametrize(("priority", "result"), [("ev_first", 26), ("shared", 13), ("battery_first", 8)])
def test_battery_share_and_measurements(priority, result):
    ctx = context(surplus=7, has_battery=True, green_other_kw=1)
    options = dict(_OPTIONS, battery_max_charge_kw=4, green_priority=priority)
    assert mode_action(ctx, options, GREEN).desired_state["power_limit"]["value"] == result
    ctx.current_battery_soc_percent = 100
    ctx.ev_evidence["live_surplus_kw"] = 3
    assert mode_action(ctx, options, GREEN).desired_state["power_limit"]["value"] == 8
    ctx.slots[0].projected_hvac_load_kw = 1
    assert not mode_action(ctx, options, GREEN).desired_state["charging_required_now"]
    ctx.current_battery_soc_percent = None
    assert mode_action(ctx, options, GREEN).desired_state["charging_reason"] == "green_battery_unavailable"
    ctx.slots[0].pv_forecast_kw = 0
    ctx.ev_evidence["green_supported"] = False
    assert mode_action(ctx, options, GREEN).desired_state["charging_reason"] == "green_control_unavailable"


@pytest.mark.parametrize(
    ("surplus", "remaining", "reason", "amps"),
    [
        (8, 1, "green_surplus", 29),
        (4, 1, "green_surplus", 16),
        (1, 1, "green_waiting_for_solar", 0),
        (8, 0, "green_adjustment_limit", 0),
    ],
)
def test_green_running_above_charge_rate(surplus, remaining, reason, amps):
    from test_ev_dispatch import dispatch_setup

    from custom_components.ha_energy_planner.ev_modes import green_capacities

    options = dict(_OPTIONS, ev_charge_rate_kw=7.0)
    cap = replace(CAP, current=32, kw_per_unit=0.24)
    ctx = context(surplus=surplus, power_capability=cap, green_remaining=remaining)
    ctx.ev_charging = True
    assert green_capacities(ctx, options)[0] == pytest.approx(amps * 0.24)
    action = mode_action(ctx, options, GREEN)
    desired = action.desired_state
    assert desired["charging_reason"] == reason
    assert desired["charging_required_now"] == bool(amps)
    if amps:
        assert desired["observed_amps"] == 32
        assert desired["green_adjustment"] and desired["enphase_restart"]
        assert desired["power_limit"]["value"] == amps
        assert desired["projected_load_kw_now"] == pytest.approx(amps * 0.24)
    else:
        assert "power_limit" not in desired
    executor, _, _, _ = dispatch_setup([0.1, 0.8, 0.8, 0.8])
    alerts = executor._async_create_plan_fallback_notification = AsyncMock()
    asyncio.run(executor._async_green_feedback(action, True, "applied"))
    alerts.assert_not_awaited()


@pytest.mark.parametrize("manual", [False, True])
def test_green_over_limit_hold_stops_without_rewriting_current(manual):
    ctx = context(
        surplus=8,
        power_capability=replace(CAP, current=32, kw_per_unit=0.24),
        external_hold=manual,
        green_hold_until=(_NOW + timedelta(minutes=20)).isoformat(),
    )
    ctx.ev_charging = True
    desired = mode_action(ctx, dict(_OPTIONS, ev_charge_rate_kw=7.0), GREEN).desired_state
    assert desired["charging_reason"] == "green_hold_above_limit"
    assert not desired["charging_required_now"] and "power_limit" not in desired


def test_green_running_off_step_still_rejects_control():
    ctx = context(power_capability=replace(CAP, current=15.5))
    ctx.ev_charging = True
    assert mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_reason"] == "green_control_unavailable"


def test_adjustment_interval_budget_and_small_increases():
    ctx = context()
    ctx.input_issues.append("ev_power_feedback_unavailable")
    assert not DryRunPlanner(dict(_OPTIONS, minimum_ev_confidence=100)).create_plan(ctx).actions
    ctx = context(surplus=-1)
    assert not mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_required_now"]
    ctx = context(surplus=3.7)
    ctx.ev_charging = True
    assert mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_reason"] == "green_small_increase"
    ctx.ev_evidence["green_remaining"] = 0
    assert mode_action(ctx, _OPTIONS, GREEN).desired_state["power_limit"]["value"] == 15
    ctx.ev_evidence["live_surplus_kw"] = 2
    assert not mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_required_now"]
    ctx.ev_evidence["green_hold_until"] = (_NOW + timedelta(minutes=20)).isoformat()
    ctx.slots[0].pv_forecast_kw = None
    desired = mode_action(ctx, _OPTIONS, GREEN).desired_state
    assert desired["charging_reason"] == "green_holding"
    assert desired["allocation_run_end"] == ctx.ev_evidence["green_hold_until"]
    ctx.ev_evidence["external_hold"] = True
    assert mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_reason"] == "green_manual_hold"


def test_confirmed_hold_survives_transient_charging_off():
    ctx = context(surplus=4.6, green_hold_until=(_NOW + timedelta(minutes=20)).isoformat(), external_hold=False)
    ctx.ev_charging = False
    desired = mode_action(ctx, _OPTIONS, GREEN).desired_state
    assert desired["preserve_current"] and desired["charging_reason"] == "green_holding"
    assert not desired["charging_required_now"] and "power_limit" not in desired


def test_charge_now_and_stop():
    ctx = context(NOW)
    assert DryRunPlanner(_OPTIONS).create_plan(ctx).next_action.desired_state["vehicle_mode"] == NOW
    expires = _NOW + timedelta(minutes=12)
    ctx.active_overrides = [NS(kind="manual_ev_charging", reason="charge_now", expires_at=expires)]
    assert mode_action(ctx, _OPTIONS, GREEN).desired_state["charge_now_until"] == expires.isoformat()
    ctx.active_overrides = []
    ctx.current_ev_soc_percent = 79.5
    desired = mode_action(ctx, _OPTIONS, NOW).desired_state
    assert desired["power_limit"]["value"] == 30
    assert desired["optimization"]["estimated_completion"]
    green = mode_action(ctx, _OPTIONS, GREEN).desired_state
    assert green["allocation_run_end"] == green["optimization"]["estimated_completion"]
    assert not mode_action(ctx, _OPTIONS, OFF).desired_state["charging_required_now"]
    ctx.ev_evidence["power_capability"] = None
    assert not mode_action(ctx, _OPTIONS, NOW).desired_state["charging_required_now"]
    ctx.ev_evidence["power_limit_mapped"] = True
    assert not mode_action(ctx, _OPTIONS, NOW).desired_state["charging_required_now"]
    ctx = context()
    ctx.current_ev_soc_percent = 80
    assert mode_action(ctx, dict(_OPTIONS, ev_keep_charger_on=True), GREEN).desired_state["keep_charger_on"]
    ctx.ev_evidence["vehicle_suspended"] = True
    assert mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_reason"] == "ev_vehicle_suspended"
    ctx.active_overrides = [NS(kind="manual_ev_charging", reason="manual_stop")]
    assert mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_reason"] == "ev_manual_stop_override"


def test_ai_boundary_and_failure():
    ctx = context()
    assert permitted_targets(ctx, _OPTIONS) == {GREEN_OPERATION: "vehicle"}
    assert "charge_ev" in permitted_targets(context(AUTO), _OPTIONS)
    assert not permitted_targets(context(OFF), _OPTIONS)
    text = instructions(ctx, _OPTIONS, permitted_targets(ctx, _OPTIONS))
    assert "green_feasible_kw" in text
    empty = context()
    empty.slots = []
    assert "green_feasible_kw" in instructions(empty, _OPTIONS, {GREEN_OPERATION: "vehicle"})
    assert "green_charge_ev" in text and "current_feasible_kw" in text and "private-vehicle" not in text
    planner = DryRunPlanner(_OPTIONS)

    def schedule(minutes):
        return decode_schedule(
            _reply(
                {
                    **_action(),
                    "operation": GREEN_OPERATION,
                    "start": _NOW.isoformat(),
                    "end": (_NOW + timedelta(minutes=minutes)).isoformat(),
                }
            ),
            targets=permitted_targets(ctx, _OPTIONS),
            start=_NOW,
            end=_NOW + timedelta(hours=1),
        )

    plan, _ = project(planner, ctx, schedule(55), status="ai_accepted", revision=1)
    assert plan.next_action.desired_state["power_limit"]["value"] == 20
    with pytest.raises(ScheduleError, match="ai_ev_dwell"):
        project(planner, ctx, schedule(15), status="ai_accepted")
    with pytest.raises(ScheduleError, match="ai_ev_power_unavailable"):
        project(planner, context(surplus=0), schedule(55), status="ai_accepted")
    for status in ("ai_timeout", "ai_provider_failed", "ai_provider_unavailable"):
        plan, _ = project(planner, ctx, None, status=status)
        assert plan.next_action.desired_state["vehicle_mode"] == GREEN
        coord = NS(
            entry=NS(options={"decision_source": "ai"}),
            store=NS(data={"vehicle_modes": {ctx.ev_vehicle_id: GREEN}}),
            ai_planning=NS(status=status, decision=None),
        )
        assert EnergyPlannerCoordinator._ai_plan_current(coord, plan)
        coord.ai_planning.decision = object()
        assert not EnergyPlannerCoordinator._ai_plan_current(coord, plan)
    assert not project(planner, ctx, None, status="ai_invalid_response")[0].actions
    unsafe, _ = project(
        DryRunPlanner(dict(_OPTIONS, grid_import_limit_kw=0.1)),
        context(NOW, surplus=0),
        None,
        status="ai_provider_failed",
    )
    assert not unsafe.actions and unsafe.status == "unavailable"
    wait = decode_schedule(_reply(), targets={}, start=_NOW, end=_NOW + timedelta(hours=1))
    assert not project(planner, ctx, wait, status="ai_accepted")[0].actions
    assert (
        project(planner, context(NOW), wait, status="ai_accepted")[0].next_action.desired_state["vehicle_mode"] == NOW
    )


def store():
    result = NS(data={}, async_flush=AsyncMock())

    async def save(key, value):
        result.data[key] = value

    result._async_set_if_changed = save
    result.async_save_ev_setting = lambda key, value: PlannerStore.async_save_ev_setting(result, key, value)
    return result


def test_feedback_gap_keeps_original_interruption_time_across_replans(monkeypatch):
    async def run():
        saved = store()
        await vehicle_runtime.record_current(
            saved,
            mode_action(context(surplus=3.45), _OPTIONS, GREEN).desired_state,
            _NOW - timedelta(minutes=10),
            _OPTIONS,
        )
        feedback = NS(state="off", attributes={}, last_changed=_NOW)
        hass = NS(states=NS(get=lambda _: feedback))
        coordinator = NS(hass=hass, store=saved, options=_OPTIONS, executor=NS(ai_grid_capacity=lambda: (4, 0, 10)))
        manager = NS(ai_power_snapshot=lambda now: {})
        monkeypatch.setattr(vehicle_runtime, "charger_entities", lambda *a: MAPPING)
        for elapsed in (0, 50):
            ctx = context()
            ctx.ev_charging = False
            ctx.created_at = _NOW + timedelta(seconds=elapsed)
            await vehicle_runtime.capture_vehicle_mode(coordinator, ctx, manager, DATA)
            assert ctx.ev_evidence["green_paused_at"] == _NOW.isoformat()
        feedback.attributes["restored"] = True
        ctx = context()
        ctx.ev_charging = False
        await vehicle_runtime.capture_vehicle_mode(coordinator, ctx, manager, DATA)
        assert "green_paused_at" not in ctx.ev_evidence

    asyncio.run(run())


def test_hold_roundtrip_and_external_change(monkeypatch):
    async def run():
        saved = store()
        ctx = context()
        ctx.ev_charging = True
        desired = mode_action(ctx, _OPTIONS, GREEN).desired_state
        await vehicle_runtime.record_adjustment_attempt(saved, _NOW, _OPTIONS["green_daily_adjustments"])
        await vehicle_runtime.record_current(saved, desired, _NOW, _OPTIONS)
        await vehicle_runtime.record_current(saved, desired, _NOW + timedelta(minutes=5), _OPTIONS)
        runtime = saved.data["ev_green_runtime"]
        assert len(runtime["changes"]) == 1 and runtime["until"] == (_NOW + timedelta(minutes=30)).isoformat()
        coordinator = NS(hass=None, store=saved, options=_OPTIONS, executor=NS(ai_grid_capacity=lambda: (0, 1, 10)))
        manager = NS(
            ai_power_snapshot=lambda now: {"solar": 5, "household": 3}, sampled_ev_power_with_load=lambda now: 1
        )
        monkeypatch.setattr(vehicle_runtime, "charger_entities", lambda *a: MAPPING)
        await vehicle_runtime.capture_vehicle_mode(coordinator, ctx, manager, DATA)
        assert ctx.ev_evidence["external_hold"] and ctx.ev_evidence["live_surplus_kw"] == 3
        manager.ai_power_snapshot = lambda now: {"solar": 0, "household": 0.5}
        await vehicle_runtime.capture_vehicle_mode(coordinator, ctx, manager, DATA)
        assert ctx.ev_evidence["live_surplus_kw"] == 0
        manager.ai_power_snapshot = lambda now: {"solar": 5, "household": 3, "hvac": 2.5}
        await vehicle_runtime.capture_vehicle_mode(coordinator, ctx, manager, DATA)
        assert ctx.ev_evidence["live_surplus_kw"] == 2
        manager.ai_power_snapshot = lambda now: {"solar": None, "household": 1}
        ctx.ev_connected = False
        await vehicle_runtime.capture_vehicle_mode(coordinator, ctx, manager, DATA)
        assert "until" not in saved.data["ev_green_runtime"]
        saved.data["vehicle_modes"] = {"*": GREEN}
        fresh = context()
        fresh.ev_charging = True
        await vehicle_runtime.capture_vehicle_mode(coordinator, fresh, manager, DATA)
        assert coordinator._green_deficits == {}
        await vehicle_runtime.record_current(saved, desired, _NOW, _OPTIONS)
        await vehicle_runtime.record_current(saved, {}, _NOW, _OPTIONS)
        monkeypatch.setattr(vehicle_runtime, "charger_entities", lambda *a: {})
        saved.data["vehicle_modes"] = {ctx.ev_vehicle_id: GREEN}
        await vehicle_runtime.capture_vehicle_mode(coordinator, ctx, manager, DATA)
        assert ctx.ev_evidence["power_capability"] is None

    asyncio.run(run())


def test_select_and_restore_native_mode(monkeypatch):
    async def run():
        saved = store()
        state = {MAPPING["update_status"]: NS(state="idle", attributes={"updates": {}})}

        def update(mode, option):
            state[MAPPING["mode_sensor"]] = NS(state=mode, attributes={})
            state[MAPPING["mode_select"]] = NS(state=option, attributes={"options": ["Manual", "Green"]})

        receipt = True

        async def change(domain, service, data, **kwargs):
            assert domain == "select" and data["entity_id"] == MAPPING["mode_select"]
            if data["option"] == "Manual":
                update(native.MANUAL, "Manual")
            else:
                update("GREEN_CHARGING", "Green")
            if receipt:
                state[MAPPING["update_status"]].attributes["updates"]["charge_mode"] = {
                    "status": "confirmed",
                    "confirmed": {"mode": state[MAPPING["mode_sensor"]].state},
                }

        hass = NS(states=NS(get=state.get), services=NS(async_call=change))

        def take(acquire=True):
            return native.native_mode(hass, saved, MAPPING, acquire=acquire, guard=lambda: True)

        assert await take(False)
        assert not await take()
        update("GREEN_CHARGING", "invalid")
        assert not await take()
        update("GREEN_CHARGING", "Manual")
        assert not await take()
        update("GREEN_CHARGING", "Green")
        assert await take()
        assert await take()
        assert not await native.native_mode(hass, saved, {}, acquire=False, guard=lambda: True)
        assert not await native.native_mode(hass, saved, MAPPING, acquire=False, guard=lambda: True, key="B")
        state[MAPPING["mode_select"]].attributes["options"].remove("Green")
        assert not await take(False)
        update(native.MANUAL, "Manual")
        dispatched = Mock()
        assert await native.native_mode(hass, saved, MAPPING, acquire=False, guard=lambda: True, on_dispatch=dispatched)
        dispatched.assert_called_once_with()
        assert state[MAPPING["mode_sensor"]].state == "GREEN_CHARGING"
        assert await take()
        update("SMART_CHARGING", "Green")
        assert not await take(False)
        assert not saved.data["ev_native_mode"]
        update("GREEN_CHARGING", "Green")
        monkeypatch.setattr(native.asyncio, "sleep", AsyncMock())
        hass.services.async_call = AsyncMock()
        assert not await take()
        saved.data.clear()
        state[MAPPING["update_status"]].attributes["updates"].clear()
        assert not await take()
        assert not await take(False)
        assert saved.data["ev_native_superseded"]
        assert not saved.data["ev_native_mode"]["confirmed"]
        saved.data.clear()
        guard = Mock(side_effect=[True, False])
        assert not await native.native_mode(hass, saved, MAPPING, acquire=True, guard=guard)
        assert not saved.data["ev_native_mode"]
        hass.services.async_call = AsyncMock(side_effect=RuntimeError)
        assert not await native._select_mode(hass, MAPPING, native.MANUAL, "Manual")
        hass.services.async_call = change
        receipt = False
        state[MAPPING["update_status"]].attributes["updates"].clear()
        assert not await native._select_mode(hass, MAPPING, native.MANUAL, "Manual")
        proof = {"status": "pending"}
        state[MAPPING["update_status"]] = NS(state="pending", attributes={"updates": {"charge_mode": proof}})
        assert not await native._select_mode(hass, MAPPING, native.MANUAL, "Manual")
        assert not await take()
        proof.update(status="confirmed", confirmed={"mode": native.MANUAL})
        assert await native._select_mode(hass, MAPPING, native.MANUAL, "Manual")
        update("IMMEDIATE", "Manual")
        assert native._read_mode(hass, MAPPING) == native.MANUAL

    asyncio.run(run())


def test_vehicle_entities_and_persistent_preference(monkeypatch):
    from custom_components.ha_energy_planner import select, sensor

    async def run():
        saved = store()
        saved.async_save_overrides = AsyncMock()
        entry = NS(
            entry_id="test", title="Planner", data=dict(DATA, ev_soc_entity="sensor.soc"), options={}, subentries={}
        )
        context_now = context()
        context_now.ev_vehicle_id = None
        coord = NS(
            hass=NS(states=NS(get=lambda entity: NS(state="on", attributes={}))),
            store=saved,
            entry=entry,
            entry_data=entry.data,
            _last_decision_context=context_now,
            executor=NS(ev_start_limit_feedback=None),
            active_control=False,
            _command_lock=asyncio.Lock(),
            _ev_command_guard=lambda: lambda: True,
            async_update_listeners=Mock(),
            async_refresh=AsyncMock(),
            async_charge_now=AsyncMock(),
            overrides=[],
            _mark_forced_refresh=Mock(),
            ai_planning=Mock(),
            last_update_success=True,
            data=DryRunPlanner(_OPTIONS).create_plan(context_now),
        )
        coord._ev_request_lock = EnergyPlannerCoordinator._ev_request_lock.__get__(coord)
        coord.async_set_vehicle_mode = lambda *args: EnergyPlannerCoordinator.async_set_vehicle_mode(coord, *args)
        entry.runtime_data = coord
        monkeypatch.setattr(entities, "charger_entities", lambda *args: MAPPING)
        output = []
        await select.async_setup_entry(coord.hass, entry, output.extend)
        mode = output[0]
        assert mode.current_option == AUTO and mode.options == [AUTO, GREEN, NOW, OFF]
        coord.overrides = [NS(kind="manual_ev_charging", reason="manual_stop")]
        saved.data["ev_native_mode"] = {"key": mode.vehicle_key, "confirmed": False}
        await mode.async_select_option(GREEN)
        assert not saved.data["ev_native_mode"]
        assert coord.overrides[0].reason == "manual_stop"
        assert mode.current_option == GREEN
        await mode.async_select_option(GREEN)
        coord.async_refresh.assert_awaited_once()
        del coord.ai_planning
        await mode.async_select_option(NOW)
        coord.async_charge_now.assert_awaited_once()
        assert not coord.overrides
        assert coord.async_charge_now.call_args.kwargs["request_guard"]()
        await coord.async_set_vehicle_mode("other", OFF)
        assert mode.current_option == NOW
        monkeypatch.setattr(entities, "charger_entities", lambda *args: {})
        assert mode.options == [AUTO, NOW, OFF]
        monkeypatch.setattr(entities, "charger_entities", lambda *args: MAPPING)
        from homeassistant.exceptions import ServiceValidationError

        with pytest.raises(ServiceValidationError):
            await mode.async_select_option("invalid")
        await sensor.async_setup_entry(coord.hass, entry, output.extend)
        metrics = {s.metric: s for s in output if isinstance(s, entities.VehicleMetric)}
        assert len(metrics) == 7 and metrics["current_limit"].native_value == 15
        assert mode.device_info["identifiers"] == metrics["status"].device_info["identifiers"]
        coord.store.data["ev_green_runtime"] = {
            "key": mode.vehicle_key,
            "until": (_NOW + timedelta(minutes=23)).isoformat(),
        }
        assert metrics["next_adjustment"].native_value == _NOW + timedelta(minutes=23)
        context_now.ev_connected = False
        assert metrics["status"].native_value == "disconnected"
        assert metrics["current_limit"].native_value is None
        from custom_components.ha_energy_planner import ai_ownership

        saved.data["ownership"] = {"ai_control_ends": {"ev": {}}}
        monkeypatch.setattr(ai_ownership, "async_release_vehicle_window", AsyncMock())
        await mode.async_select_option(OFF)
        ai_ownership.async_release_vehicle_window.assert_awaited_once()
        saved.data.pop("ownership")
        assert mode.current_option == OFF
        from homeassistant.exceptions import HomeAssistantError

        coord.async_charge_now.return_value = NS(applied=False, reason="ev_control_unavailable")
        with pytest.raises(HomeAssistantError) as error:
            await mode.async_select_option(NOW)
        assert error.value.translation_key == "ev_charge_now_blocked"
        await mode.async_select_option(OFF)
        coord._ev_command_guard = lambda: lambda: False
        await mode.async_select_option(NOW)
        assert coord.async_charge_now.await_count == 2
        coord._tearing_down = True
        with pytest.raises(HomeAssistantError):
            await mode.async_select_option(OFF)
        assert mode.current_option == NOW

    asyncio.run(run())


def test_budget_holds_and_coverage_boundaries(monkeypatch):
    async def run():
        saved = store()
        ctx = context()
        ctx.slots[6].pv_forecast_kw = 2.5
        desired = mode_action(ctx, _OPTIONS, GREEN).desired_state
        # The lower forecast at minute 30 must constrain the initial
        # current because Manual mode can take a minute to confirm.
        assert desired["power_limit"]["value"] == 6
        assert desired["allocation_run_end"] == (_NOW + timedelta(minutes=31)).isoformat()
        await vehicle_runtime.record_current(saved, {}, _NOW, _OPTIONS)
        await vehicle_runtime.record_current(saved, desired, _NOW - timedelta(days=1), _OPTIONS)
        coordinator = NS(hass=None, store=saved, options=_OPTIONS, executor=NS(ai_grid_capacity=lambda: (0, 0, 10)))
        manager = NS(ai_power_snapshot=lambda now: {"solar": None})
        monkeypatch.setattr(vehicle_runtime, "charger_entities", lambda *args: MAPPING)
        await vehicle_runtime.capture_vehicle_mode(coordinator, ctx, manager, DATA)
        ctx.ev_evidence["power_capability"] = replace(CAP, current=20)
        await vehicle_runtime.capture_vehicle_mode(coordinator, ctx, manager, DATA)
        saved.data["ev_green_runtime"]["until"] = _NOW.isoformat()
        await vehicle_runtime.capture_vehicle_mode(coordinator, ctx, manager, DATA)
        coordinator.executor.ev_start_limit_feedback = ("context", 20)
        await vehicle_runtime.capture_vehicle_mode(coordinator, ctx, manager, DATA)
        saved.data.clear()
        await vehicle_runtime.capture_vehicle_mode(coordinator, ctx, manager, DATA)
        ctx.current_ev_soc_percent = 80
        ctx.ev_evidence["power_capability"] = None
        assert not mode_action(ctx, dict(_OPTIONS, ev_keep_charger_on=True), GREEN).desired_state["keep_charger_on"]
        ctx = context()
        ctx.current_battery_soc_percent = None
        assert permitted_targets(ctx, _OPTIONS) == {GREEN_OPERATION: "vehicle"}

    asyncio.run(run())


def test_real_enphase_registry_and_configuration(tmp_path):
    from types import MappingProxyType

    from homeassistant import loader
    from homeassistant.config_entries import ConfigEntries, ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    from custom_components.ha_energy_planner import _async_sync_planner_device
    from custom_components.ha_energy_planner.config_flow import OptionsFlow, _validate_options
    from custom_components.ha_energy_planner.const import DOMAIN
    from custom_components.ha_energy_planner.inputs import InputManager

    async def run():
        hass = HomeAssistant(str(tmp_path))
        loader.async_setup(hass)
        hass.config_entries = ConfigEntries(hass, {})
        await hass.config_entries.async_initialize()
        dr.async_setup(hass)
        await asyncio.wait_for(dr.async_load(hass, load_empty=True), timeout=10)
        await asyncio.wait_for(er.async_load(hass, load_empty=True), timeout=10)
        devices, registry = dr.async_get(hass), er.async_get(hass)

        def entry(domain, data):
            obj = ConfigEntry(
                domain=domain,
                title="Test",
                data=data,
                options={},
                source="user",
                unique_id=None,
                version=5,
                minor_version=1,
                discovery_keys=MappingProxyType({}),
                subentries_data=[],
            )
            hass.config_entries._entries[obj.entry_id] = obj
            return obj

        try:
            source = entry("enphase_ev", {})
            device = devices.async_get_or_create(
                config_entry_id=source.entry_id, identifiers={("enphase_ev", "serial")}
            )
            for key, suffix in native.ROLES.items():
                domain = MAPPING[key].split(".")[0]
                registry.async_get_or_create(
                    domain, "enphase_ev", "enphase_ev_serial_" + suffix, config_entry=source, device_id=device.id
                )
            mapping = native.charger_entities(hass, {}, suggest=True)
            assert len(mapping) == len(native.ROLES)
            data = {k: v for k, v in mapping.items() if k.startswith("ev_")}
            data["ev_soc_entity"] = "sensor.soc"
            planner = entry(DOMAIN, data)
            assert native.charger_entities(hass, data) == mapping
            assert native.compatible(data, mapping)
            flow = OptionsFlow(planner)
            flow.hass = hass
            hass.states.async_set(
                data["ev_power_limit_entity"], "15", {"min": 6, "max": 32, "step": 1, "unit_of_measurement": "A"}
            )
            flow._settings_schema(advanced=False)
            _async_sync_planner_device(hass, planner)
            ident = (DOMAIN, f"{planner.entry_id}_vehicle_dedicated")
            car = next(
                d for d in dr.async_entries_for_config_entry(devices, planner.entry_id) if ident in d.identifiers
            )
            mode = registry.async_get_or_create(
                "select", DOMAIN, ident[1] + "_charging_mode", config_entry=planner, device_id=car.id
            )
            _async_sync_planner_device(hass, planner)
            assert registry.async_get(mode.entity_id).device_id == car.id
            options = dict(_OPTIONS, enphase_control_enabled=False)
            snapshot = InputManager(hass, data, options).build_context()
            assert "battery_soc_entity_not_configured" not in snapshot.input_issues
            settings = dict(options, green_priority="bad", green_daily_adjustments=-1, green_hold_minutes=20)
            assert {"green_priority", "green_daily_adjustments", "green_hold_minutes"} <= _validate_options(
                settings
            ).keys()
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["resume", "timeout", "unconfirmed"])
def test_enphase_restarts_itself_after_amp_change(monkeypatch, outcome):
    from homeassistant.core import State
    from homeassistant.util import dt as dt_util

    from custom_components.ha_energy_planner.ev_adapter import EVChargerAdapter

    clock = _NOW
    replay = json.loads((Path(__file__).parent / "fixtures/enphase_charger/amp_restart.json").read_text())
    meta = replay["number"]
    values = {"number.amps": State("number.amps", "10", meta)}
    hass = NS(states=NS(get=values.get))
    adapter = EVChargerAdapter(
        hass, DATA, power_options=dict(_OPTIONS, ev_limit_min=6, ev_limit_max=32, ev_voltage=230)
    )
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock)

    async def tick(seconds):
        nonlocal clock
        clock += timedelta(seconds=replay["restart_seconds"])
        values[DATA["ev_power_entity"]] = State(
            DATA["ev_power_entity"],
            replay["power"]["state"],
            replay["power"]["attributes"],
            last_updated=clock,
            last_reported=clock,
            last_changed=clock,
        )
        values[DATA["ev_charging_entity"]] = State(DATA["ev_charging_entity"], "on" if outcome == "resume" else "off")

    async def write(domain, service, data, **kwargs):
        assert domain == "number" and service == "set_value" and data["value"] == 15
        if outcome == "unconfirmed":
            raise RuntimeError
        values["number.amps"] = State("number.amps", "15", meta)

    hass.services = NS(async_call=AsyncMock(side_effect=write))
    timeout = Mock(wraps=asyncio.timeout)
    monkeypatch.setattr(asyncio, "timeout", timeout)
    monkeypatch.setattr(asyncio, "sleep", tick)
    values[DATA["ev_connected_entity"]] = State(DATA["ev_connected_entity"], "on")
    result = asyncio.run(
        adapter._async_set_power_limit(
            {"entity_id": "number.amps", "value": 15, "unit": "A", "physical_power_kw": 3.45}, restarting=True
        )
    )
    assert result == (outcome == "resume", True)
    assert adapter.confirmation_timeout_seconds == 30
    timeout.assert_called_with(30)
    if outcome == "resume":
        # Replay both an increase and a reduction from above the planning limit.
        for current in (10, 32):
            ctx = context(surplus=3.45, power_capability=replace(CAP, current=current))
            ctx.ev_charging = True
            values["number.amps"] = State("number.amps", str(current), meta)
            adapter._async_start = AsyncMock(side_effect=AssertionError)
            result = asyncio.run(adapter.async_execute(mode_action(ctx, _OPTIONS, GREEN)))
            assert result.applied
            adapter._async_start.assert_not_awaited()


def test_native_release_failure_is_recoverable(monkeypatch):
    from test_ev_dispatch import dispatch_setup
    from test_executor import FakeState

    from custom_components.ha_energy_planner import executor as mod

    executor, _, _, _ = dispatch_setup([0.1, 0.8, 0.8, 0.8])
    executor.store.data["ev_native_mode"] = {"mode": "SCHEDULED_CHARGING", "entities": MAPPING}
    result = asyncio.run(executor.async_restore_device_control("ev", "ev_control_disabled"))
    assert "ev_native_mode_unconfirmed" in result.reason
    assert result.command_sent is False
    monkeypatch.setattr(mod, "native_mode", AsyncMock(side_effect=RuntimeError))
    failed = asyncio.run(executor._async_release_native_mode(lambda: True))
    assert not failed.applied and not failed.command_sent

    async def restore(*args, on_dispatch, **kwargs):
        on_dispatch()
        return True

    monkeypatch.setattr(mod, "native_mode", AsyncMock(side_effect=restore))
    restored = asyncio.run(executor.async_restore_device_control("ev", "ev_control_disabled"))
    assert restored.command_sent is True
    mod.native_mode.reset_mock()
    executor.store.async_save_ev_setting = AsyncMock()
    executor.ev_restore_guard = lambda: False
    asyncio.run(executor.async_restore_device_control("ev", "ev_control_disabled"))
    asyncio.run(executor.async_release_ev_policy())
    mod.native_mode.assert_not_awaited()
    executor.store.async_save_ev_setting.assert_any_await("ev_native_superseded", {"mode": "unknown"})
    executor.store.async_save_ev_setting.assert_awaited_with("ev_native_mode", {})
    executor.store.data["ev_native_mode"]["confirmed"] = True
    executor.hass.states.values[MAPPING["mode_sensor"]] = FakeState("SMART_CHARGING", {})
    executor.store.async_save_ev_setting.reset_mock()
    asyncio.run(executor.async_release_ev_policy(retained_vehicle="B"))
    executor.store.async_save_ev_setting.assert_any_await("ev_native_superseded", {"mode": "SMART_CHARGING"})
    executor.store.async_save_ev_setting.assert_awaited_with("ev_native_mode", {})
    executor.hass.states.values[MAPPING["mode_sensor"]] = FakeState(native.MANUAL, {})
    executor.hass.states.values[MAPPING["mode_select"]] = FakeState("Manual", {"options": ["Manual", "Scheduled"]})
    executor.hass.states.values[MAPPING["update_status"]] = FakeState("idle", {"updates": {}})
    executor.store.async_save_ev_setting.reset_mock()
    asyncio.run(executor.async_release_ev_policy())
    executor.store.async_save_ev_setting.assert_any_await("ev_native_superseded", {"mode": "unknown"})
    receipt = {"status": "confirmed", "confirmed": {"mode": native.MANUAL}}
    executor.hass.states.values[MAPPING["update_status"]] = FakeState("idle", {"updates": {"charge_mode": receipt}})
    executor.store.async_save_ev_setting.reset_mock()
    asyncio.run(executor.async_release_ev_policy())
    executor.store.async_save_ev_setting.assert_awaited_once_with("ev_native_mode", {})
    executor.store.data["ev_native_mode"]["key"] = "A"
    executor.store.data["ev_green_runtime"] = {"key": "A"}
    executor.store.async_save_ev_setting.reset_mock()
    asyncio.run(executor.async_release_ev_policy(retained_vehicle="A"))
    executor.store.async_save_ev_setting.assert_not_awaited()


@pytest.mark.parametrize("confirmed,restore", [(True, True), (False, True), (True, False)])
def test_green_execution_requires_native_confirmation(monkeypatch, confirmed, restore):
    from homeassistant.util import dt as dt_util
    from test_ev_dispatch import NOW as clock
    from test_ev_dispatch import dispatch_setup

    from custom_components.ha_energy_planner import executor as mod

    monkeypatch.setattr(dt_util, "utcnow", lambda: clock)
    executor, ctx, plan, _ = dispatch_setup([0.1, 0.8, 0.8, 0.8])
    executor.store.async_save_ev_setting = AsyncMock()
    native_switch = AsyncMock(return_value=(lambda: True) if confirmed else None)
    monkeypatch.setattr(mod, "acquire_manual", native_switch)
    monkeypatch.setattr(mod, "native_mode", native_switch)
    action = plan.next_action
    action.desired_state.update(
        vehicle_mode=GREEN, vehicle_key="test", allocation_run_end=(clock + timedelta(minutes=35)).isoformat()
    )
    asyncio.run(executor.async_evaluate(plan, ctx, plan_is_current=lambda: True))
    native_switch.assert_awaited_once()
    assert (executor.hass.states.values["input_boolean.ev"] == "on") == confirmed
    if confirmed:
        monkeypatch.setattr(mod, "_latest_applied_audit_for_asset", lambda *a, **k: {"post_state": {}})
        assert executor._observed_conflict_reason(action, clock) is None
        executor.store.data["ev_native_mode"] = {"entities": MAPPING}
        action.desired_state["charging_required_now"] = False
        native_switch.return_value = restore
        asyncio.run(executor.async_evaluate(plan, ctx))
        if not restore:
            assert executor.store.data["outcomes"][-1].reason == "ev_native_mode_unconfirmed"
        assert executor.hass.states.values["input_boolean.ev"] == "off"
        assert native_switch.call_args.kwargs["acquire"] is False
    else:
        assert executor.store.data["outcomes"][-1].reason == "ev_native_mode_unconfirmed"


def test_recheck_native_current_before_dispatch(monkeypatch):
    monkeypatch.setattr(native, "charger_entities", lambda *args: MAPPING)
    state = {
        MAPPING["update_status"]: NS(state="idle", attributes={"updates": {}}),
        MAPPING["mode_sensor"]: NS(state=native.MANUAL, attributes={}),
        MAPPING["mode_select"]: NS(state="Manual", attributes={"options": ["Manual"]}),
        "number.amps": NS(state="15", attributes={}),
    }
    hass = NS(states=NS(get=state.get))
    desired = mode_action(context(), _OPTIONS, GREEN).desired_state

    def acquire():
        return asyncio.run(native.acquire_manual(hass, store(), DATA, desired, lambda: True))

    assert acquire()
    receipt_id = MAPPING["update_status"]
    status = state.pop(receipt_id)
    assert not acquire()
    state[receipt_id] = status
    assert native._confirmed_mode(hass, {k: v for k, v in MAPPING.items() if k != "update_status"}, native.MANUAL)
    state["number.amps"].state = "16"
    assert not acquire()
    desired["power_limit"]["unit"] = "W"
    assert not acquire()
    ctx = context(power_capability=replace(CAP, step=0.5))
    assert not mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_required_now"]
    ctx = context(power_capability=replace(CAP, current=40))
    ctx.ev_charging = True
    assert not mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_required_now"]


def test_control_alerts_only_for_actionable_failures():
    from test_ev_dispatch import dispatch_setup

    from custom_components.ha_energy_planner.plan_presentation import action_sentence

    executor, _, _, _ = dispatch_setup([0.1, 0.8, 0.8, 0.8])
    alerts = executor._async_create_plan_fallback_notification = AsyncMock()
    action = mode_action(context(), _OPTIONS, GREEN)
    assert "Forecast surplus" in action_sentence(action)
    for _ in range(2):
        asyncio.run(executor._async_green_feedback(action, False, "ev_power_limit_unconfirmed"))
    alerts.assert_awaited_once()
    assert "Repeated" in alerts.call_args.kwargs["message"]
    action = mode_action(context(green_supported=False), _OPTIONS, GREEN)
    assert "Check Enphase" in action_sentence(action)
    asyncio.run(executor._async_green_feedback(action, True, "stopped"))
    assert alerts.await_count == 2
    assert "Charging Amps" in alerts.call_args.kwargs["message"]
    executor.options["plan_fallback_notifications_enabled"] = False
    asyncio.run(executor._async_green_feedback(action, True, "stopped"))
    assert alerts.await_count == 2


def test_held_current_can_continue_across_the_next_window_until_a_price_boundary():
    until = (_NOW + timedelta(minutes=20)).isoformat()
    ctx = context(green_hold_until=until)
    ctx.ev_charging = True
    options = dict(_OPTIONS, ev_price_limit_enabled=True, ev_max_import_price=0.20)
    steady = mode_action(ctx, options, GREEN).desired_state
    assert steady["allocation_run_end"] > until
    assert steady["power_limit"]["value"] == CAP.current
    ctx.slots[2].import_price = 0.8
    held = mode_action(ctx, options, GREEN).desired_state
    assert held["allocation_run_end"] == ctx.slots[2].valid_at.isoformat()


def test_store_preserves_all_vehicle_choices_and_hold_after_reload():
    from custom_components.ha_energy_planner.storage import _normalize_loaded_data

    modes = {str(i): mode for i, mode in enumerate((AUTO, GREEN, NOW, OFF))}
    runtime = {"key": "1", "entity": "number.amps", "amps": 18, "until": (_NOW + timedelta(minutes=30)).isoformat()}
    data = _normalize_loaded_data({"vehicle_modes": modes, "ev_green_runtime": runtime, "ev_native_mode": []})
    assert "ev_native_mode" not in data
    assert data["vehicle_modes"] == modes
    assert data["ev_green_runtime"] == runtime


def test_uncertain_dispatch_retains_evidence_and_counts_adjustment(monkeypatch):
    from test_ev_dispatch import dispatch_setup

    from custom_components.ha_energy_planner.ev_adapter import EVChargerAdapter, EVCommandResult

    executor, _, _, _ = dispatch_setup([0.1, 0.8, 0.8, 0.8])
    executor.store = store()
    executor.entry_data = DATA
    monkeypatch.setattr(native, "charger_entities", lambda *args: MAPPING)
    state = {
        MAPPING["update_status"]: NS(state="idle", attributes={"updates": {}}),
        DATA["ev_connected_entity"]: NS(state="on", attributes={}),
        MAPPING["mode_sensor"]: NS(state="GREEN_CHARGING", attributes={}),
        MAPPING["mode_select"]: NS(state="Green", attributes={"options": ["Manual", "Green"]}),
        "number.amps": NS(state="15", attributes={}),
    }
    executor.hass = NS(states=NS(get=state.get), services=NS(async_call=AsyncMock(side_effect=TimeoutError)))
    ctx = context()
    ctx.ev_charging = True
    action = mode_action(ctx, _OPTIONS, GREEN)
    adapter = EVChargerAdapter(executor.hass, DATA)
    adapter.can_prepare_limit = lambda _: True
    adapter._async_issue_safe_stop = AsyncMock(return_value=(True, False))
    adapter.async_execute = AsyncMock(
        return_value=EVCommandResult(
            False,
            "ev_power_limit_unconfirmed",
            {},
            {},
            command_sent=True,
            power_limit_written=True,
        )
    )
    result = asyncio.run(executor._async_dispatch_ev(adapter, action, lambda: True, ctx))
    adapter._async_issue_safe_stop.assert_awaited_once()
    assert result.reason == "ev_native_mode_unconfirmed" and result.safe_state_confirmed is False
    assert not result.applied and result.command_sent
    assert not executor.store.data["ev_native_mode"]["confirmed"]
    adapter.async_execute.assert_not_awaited()
    executor.store.data.clear()
    state[MAPPING["mode_sensor"]] = NS(state=native.MANUAL, attributes={})
    state[MAPPING["mode_select"]].state = "Manual"
    result = asyncio.run(executor._async_dispatch_ev(adapter, action, lambda: True, ctx))
    assert not result.applied and len(executor.store.data["ev_green_runtime"]["changes"]) == 1


def test_review_charge_now_requires_correct_amps_and_manual(monkeypatch):
    from homeassistant.util import dt as dt_util
    from test_ev_dispatch import NOW as clock
    from test_ev_dispatch import dispatch_setup
    from test_ev_optimization import number

    from custom_components.ha_energy_planner import executor as mod

    monkeypatch.setattr(dt_util, "utcnow", lambda: clock)
    executor, ctx, _, _ = dispatch_setup([0.1, 0.8, 0.8, 0.8], ev_limit_min=6, ev_limit_max=32, ev_voltage=230)
    ctx.ev_evidence["vehicle_mode"] = NOW

    def run():
        return asyncio.run(
            executor.async_manual_ev_charging(
                True, ctx, charge_now_until=clock + timedelta(hours=1), charge_now_guard=lambda: True
            )
        )

    assert run().reason == "ev_power_control_unavailable"
    executor.entry_data["ev_power_limit_entity"] = "number.charger"
    get = executor.hass.states.get
    monkeypatch.setattr(
        executor.hass.states, "get", lambda key: number("A", 15, 6, 32) if key == "number.charger" else get(key)
    )
    monkeypatch.setattr(mod, "CapabilityDiscovery", Mock(return_value=NS(inspect=lambda: NS(ev=NS(issues=[])))))
    acquire = AsyncMock(return_value=False)
    monkeypatch.setattr(mod, "acquire_manual", acquire)
    assert run().reason == "ev_native_mode_unconfirmed"
    assert acquire.call_args.args[3]["observed_amps"] == 15


def test_green_owned_target_stops_without_provider_schedule(monkeypatch):
    from homeassistant.util import dt as dt_util
    from test_ev_dispatch import NOW as clock
    from test_ev_dispatch import dispatch_setup

    monkeypatch.setattr(dt_util, "utcnow", lambda: clock)
    executor, ctx, plan, _ = dispatch_setup([0.1] * 4, owned=True)
    executor.store.data["ev_green_runtime"] = {"key": "A"}
    ctx.current_ev_soc_percent = ctx.ev_target_soc_percent
    assert executor._owned_ev_safety_stop(plan, ctx).desired_state["charging_reason"] == "ev_target_reached"


@pytest.mark.parametrize("stop_ok", [False, True])
def test_review_mode_has_target_deadline_and_stops_on_change(monkeypatch, stop_ok):
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.util import dt as dt_util
    from test_coordinator import _coordinator_for_runtime_services

    monkeypatch.setattr(dt_util, "utcnow", lambda: _NOW)
    coordinator = _coordinator_for_runtime_services(
        options={"ev_soc_per_kwh": 1.0, "ev_charge_rate_kw": 7.36, "dedicated_ev_charge_rate_kw": 3.45}
    )
    coordinator.store = store()
    coordinator.store.async_save_overrides = AsyncMock()
    coordinator.store.data["ownership"] = {"ev_smart_charging_state": {"ev_charger_entity": "off"}}
    coordinator.store.data["vehicle_modes"] = {"dedicated": NOW}
    coordinator.async_update_listeners = Mock()
    coordinator.executor.async_manual_ev_charging = AsyncMock(return_value=NS(applied=True))

    available = False

    async def refresh():
        ctx = context(NOW, green_supported=available)
        ctx.current_ev_soc_percent = 50
        ctx.ev_target_soc_percent = 80
        coordinator._last_decision_context = ctx
        coordinator._last_decision_generation = coordinator._refresh_generation

    coordinator.async_refresh = refresh
    blocked = asyncio.run(coordinator.async_charge_now(request_guard=lambda: True))
    assert blocked.reason == "ev_power_control_unavailable"
    coordinator.executor.async_manual_ev_charging.assert_not_awaited()
    available = True
    asyncio.run(coordinator.async_charge_now(request_guard=lambda: True))
    assert coordinator.overrides[0].expires_at == _NOW + timedelta(hours=30 / 1.38)
    assert coordinator.executor.options["ev_charge_rate_kw"] == 3.45
    stop = coordinator.executor.async_manual_ev_charging
    stop.return_value = NS(applied=stop_ok, reason="test")
    if stop_ok:
        asyncio.run(coordinator.async_set_vehicle_mode("dedicated", GREEN))
    else:
        with pytest.raises(HomeAssistantError) as error:
            asyncio.run(coordinator.async_set_vehicle_mode("dedicated", OFF))
        assert error.value.translation_key == "ev_mode_stop_failed"
    assert stop.call_args.args[0] is False
    assert not coordinator.overrides


@pytest.mark.parametrize(
    "running,dispatched,restored",
    [
        (True, False, False),
        (True, True, True),
        (False, False, False),
        (False, True, False),
        (False, True, True),
    ],
)
def test_manual_stop_reports_native_restoration_dispatch(monkeypatch, running, dispatched, restored):
    from homeassistant.util import dt as dt_util
    from test_ev_dispatch import NOW as clock
    from test_ev_dispatch import dispatch_setup

    from custom_components.ha_energy_planner import executor as mod

    async def release(*args, on_dispatch, **kwargs):
        if dispatched:
            on_dispatch()
        return restored

    monkeypatch.setattr(dt_util, "utcnow", lambda: clock)
    monkeypatch.setattr(mod, "native_mode", release)
    executor, ctx, _, _ = dispatch_setup([0.1, 0.8, 0.8, 0.8], owned=running)
    executor.store.data["ev_native_mode"] = {"key": "dedicated"}
    result = asyncio.run(executor.async_manual_ev_charging(False, ctx))
    assert result.command_sent is (running or dispatched)
    assert result.applied is restored
    if not restored:
        assert result.reason == "ev_native_mode_unconfirmed"
    elif not running:
        assert result.reason == "ev_native_mode_restored"


def test_review_uses_the_identified_cars_rate_and_soc_calibration(monkeypatch):
    from homeassistant.util import dt as dt_util
    from test_vehicles import VEHICLES, make_coordinator, setup

    monkeypatch.setattr(dt_util, "utcnow", lambda: _NOW)
    hass, data = setup()
    data[VEHICLES][0].update(ev_charge_rate_kw=3.45, ev_soc_per_kwh=2.0)
    coordinator = make_coordinator(hass, data)
    coordinator.entry.options = {"ev_charge_rate_kw": 7.36, "ev_soc_per_kwh": 1.0}
    coordinator._ev_allocation_deadline = None
    coordinator.store = store()
    coordinator.store.async_save_overrides = AsyncMock()
    coordinator._async_reconcile_vehicle_ownership = AsyncMock()
    coordinator.executor.async_manual_ev_charging = AsyncMock(return_value=NS(applied=True))

    async def refresh():
        ctx = context(NOW)
        ctx.ev_vehicle_id = "A"
        ctx.current_ev_soc_percent = 30
        ctx.ev_target_soc_percent = 80
        coordinator.last_update_success = True
        coordinator._last_decision_context = ctx
        coordinator._last_decision_generation = coordinator._refresh_generation

    coordinator.async_refresh = refresh
    result = asyncio.run(coordinator.async_charge_now(request_guard=coordinator._ev_command_guard()))
    assert result.applied
    assert coordinator.executor.options["ev_charge_rate_kw"] == 3.45
    assert coordinator.overrides[0].expires_at == _NOW + timedelta(hours=50 / (2 * 1.38))
    asyncio.run(coordinator.async_charge_now(30))
    assert coordinator.executor.options["ev_charge_rate_kw"] == 3.45
    assert coordinator.overrides[0].expires_at == _NOW + timedelta(minutes=30)


@pytest.mark.parametrize(("soc", "maximum"), [(99, 7), (100, 7), (99, 0.5)])
@pytest.mark.parametrize("live", [5, None])
def test_tapered_battery_leaves_measured_export_for_car(soc, maximum, live):
    ctx = context(surplus=8, has_battery=True, live_surplus_kw=live, green_grid_kw=-4.2, green_battery_kw=-0.8)
    ctx.current_battery_soc_percent = soc
    opts = dict(_OPTIONS, battery_max_charge_kw=maximum, green_priority="battery_first")
    assert mode_action(ctx, opts, GREEN).desired_state["power_limit"]["value"] == 18
    ctx.ev_charging = True
    ctx.ev_evidence.update(green_included_kw=3.45, green_grid_kw=-0.75)
    assert mode_action(ctx, opts, GREEN).desired_state["power_limit"]["value"] == 18
    ctx.ev_evidence.update(green_included_kw=4.14, green_grid_kw=0)
    assert mode_action(ctx, opts, GREEN).desired_state["power_limit"]["value"] == 18
    ctx.export_limit = {"feedback_ready": True, "feedback": {"watts": 0}}
    ctx.ev_evidence.update(live_surplus_kw=0)
    for slot in ctx.slots:
        slot.pv_forecast_kw = 6
    opts["battery_usable_capacity_kwh"] = 60
    action = mode_action(ctx, opts, GREEN)
    if soc == 99 and maximum == 7:
        assert not action.desired_state["charging_required_now"]
    else:
        assert action.desired_state["power_limit"]["value"] == 18


@pytest.mark.parametrize("live", [0, 0.1, 8, None])
def test_confirmed_zero_export_uses_forecast_without_live_pv_cap(live):
    ctx = context(live_surplus_kw=live)
    ctx.export_limit = {"feedback_ready": True, "feedback": {"watts": 0, "pending": False}}
    assert mode_action(ctx, _OPTIONS, GREEN).desired_state["power_limit"]["value"] == 20
    ctx.slots[0].pv_forecast_kw = None
    assert not mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_required_now"]


@pytest.mark.parametrize(
    "feedback",
    [
        {"watts": 0, "pending": True},
        {"watts": None},
        {"watts": 500},
    ],
)
def test_unconfirmed_or_nonzero_export_keeps_live_cap(feedback):
    ctx = context(live_surplus_kw=0)
    ctx.export_limit = {"feedback_ready": True, "feedback": feedback}
    assert not mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_required_now"]


def test_zero_export_holds_current_until_30_minutes_then_rechecks_forecast():
    boundary = _NOW + timedelta(minutes=30)
    for offset, amps in ((-1, 15), (0, 20)):
        ctx = context(live_surplus_kw=0, green_hold_until=boundary.isoformat())
        ctx.ev_charging = True
        ctx.created_at = boundary + timedelta(seconds=offset)
        # Each refresh has a fresh hour of forecasts covering the next full hold.
        for slot in ctx.slots:
            slot.valid_at += ctx.created_at - _NOW
        ctx.export_limit = {"feedback_ready": True, "feedback": {"watts": 0}}
        assert mode_action(ctx, _OPTIONS, GREEN).desired_state["power_limit"]["value"] == amps


def test_green_import_adjustment_waits_for_hold_and_distinct_samples():
    from custom_components.ha_energy_planner.ev_modes import green_capacities

    runs = {}
    ctx = context(green_hold_until=(_NOW + timedelta(minutes=20)).isoformat())
    ctx.ev_charging = True

    def sample(kw):
        nonlocal runs
        ctx.ev_evidence.pop("green_deficit_kw", None)
        readings = {"grid": MeterSample(ctx.created_at, kw)}
        runs, deficit = vehicle_runtime._observe_deficit(runs, "car", readings, 5, True)
        if deficit:
            ctx.ev_evidence["green_deficit_kw"] = deficit

    sample(1)
    sample(1)
    assert "green_deficit_kw" not in ctx.ev_evidence
    ctx.created_at += timedelta(minutes=1)
    sample(1)
    assert mode_action(ctx, _OPTIONS, GREEN).desired_state["power_limit"]["value"] == 15
    for minute in (5, 10, 15, 20):
        ctx.created_at = _NOW + timedelta(minutes=minute)
        sample(1)
    assert mode_action(ctx, _OPTIONS, GREEN).desired_state["power_limit"]["value"] == 10
    ctx.slots = [slot for slot in ctx.slots if slot.valid_at >= ctx.created_at]
    capacities = green_capacities(ctx, _OPTIONS)
    assert capacities[:2] == [2.3, 4.6]
    sample(3)
    assert green_capacities(ctx, _OPTIONS)[0] == 0
    sample(0)
    assert "green_deficit_kw" not in ctx.ev_evidence
    assert runs == {}


@pytest.mark.parametrize("interval", [5, 15, 30, 60])
def test_alternating_meter_dominance_survives_full_hold(interval):
    runs = {}
    for minute in range(0, max(30, interval) + 1, interval):
        at = _NOW + timedelta(minutes=minute)
        grid = 0.8 if (minute // interval) % 2 else 0.2
        samples = {"grid": MeterSample(at, grid), "battery": MeterSample(at, 0.5)}
        runs, deficit = vehicle_runtime._observe_deficit(runs, "car", samples, interval, True)
        if minute:
            assert deficit == pytest.approx(grid + 0.5)
    at += timedelta(minutes=interval + 2)
    runs, deficit = vehicle_runtime._observe_deficit(runs, "car", {"grid": MeterSample(at, 1)}, interval, True)
    assert not deficit
    assert vehicle_runtime._observe_deficit(runs, "car", {"grid": MeterSample(None, 1)}, interval, True) == ({}, 0)


@pytest.mark.parametrize("skew", [0, 10])
def test_shortfall_switches_source_only_with_synchronized_readings(skew):
    runs = {}
    for minute in range(0, 31, 5):
        at = _NOW + timedelta(minutes=minute)
        grid = 1 if minute % 10 else 0
        samples = {"grid": MeterSample(at, grid), "battery": MeterSample(at + timedelta(seconds=skew), 1 - grid)}
        runs, deficit = vehicle_runtime._observe_deficit(runs, "car", samples, 5, True)
        assert deficit == (1 if minute and not skew else 0)


def test_skewed_sustained_readings_do_not_double_count_shortfall():
    runs = {}
    for minute in (0, 5):
        at = _NOW + timedelta(minutes=minute)
        samples = {"grid": MeterSample(at, 1), "battery": MeterSample(at + timedelta(seconds=10), 0.9)}
        runs, deficit = vehicle_runtime._observe_deficit(runs, "car", samples, 5, True)
    assert deficit == 1


def test_partial_updates_preserve_last_synchronized_pair():
    runs = {}
    for minute in range(4):
        at = _NOW + timedelta(minutes=minute)
        grid = minute % 2
        if minute:
            partial = {"grid": MeterSample(at, grid), "battery": MeterSample(at - timedelta(minutes=1), grid)}
            runs, deficit = vehicle_runtime._observe_deficit(runs, "car", partial, 5, True)
            assert deficit == (1 if minute >= 2 else 0)
        complete = {"grid": MeterSample(at, grid), "battery": MeterSample(at, 1 - grid)}
        runs, deficit = vehicle_runtime._observe_deficit(runs, "car", complete, 5, True)
        assert deficit == (1 if minute else 0)


def test_partial_meter_report_cannot_restart_after_deficit_stop():
    runs = {}
    for minute in (0, 1):
        at = _NOW + timedelta(minutes=minute)
        samples = {"grid": MeterSample(at, 1 - minute), "battery": MeterSample(at, minute)}
        runs, deficit = vehicle_runtime._observe_deficit(runs, "car", samples, 5, True)
    assert deficit == 1
    expired = {"grid": MeterSample(at + timedelta(minutes=7), 0), "battery": MeterSample(at, None)}
    assert vehicle_runtime._observe_deficit(runs, "car", expired, 15, False) == ({}, 0)
    next_at = at + timedelta(minutes=1)
    for grid in (MeterSample(next_at, None), MeterSample(next_at - timedelta(seconds=1), 0)):
        continuing = {"grid": grid, "battery": MeterSample(next_at, 1)}
        assert vehicle_runtime._observe_deficit(runs, "car", continuing, 5, False)[1] == 1
    partial = {"grid": MeterSample(next_at, 1), "battery": MeterSample(at, 1)}
    runs, deficit = vehicle_runtime._observe_deficit(runs, "car", partial, 5, False)
    assert deficit == 1
    recovered = {"grid": MeterSample(next_at, 0), "battery": MeterSample(next_at, 0)}
    assert vehicle_runtime._observe_deficit(runs, "car", recovered, 5, False) == ({}, 0)


def test_restored_meter_can_take_over_continuing_shortfall_after_stop():
    runs = {}
    reports = [(1, 0), (1, 0), (1, None), (1, 0), (0, 1), (None, 1), (0, 0)]
    for minute, (grid, battery) in enumerate(reports):
        at = _NOW + timedelta(minutes=minute)
        samples = {"grid": MeterSample(at, grid), "battery": MeterSample(at, battery)}
        runs, deficit = vehicle_runtime._observe_deficit(runs, "car", samples, 5, minute < 2)
        assert deficit == (1 if 1 <= minute <= 5 else 0)


def green_coordinator(monkeypatch, options, *, hass=None):
    saved = store()
    saved.data["vehicle_modes"] = {"*": GREEN}
    monkeypatch.setattr(vehicle_runtime, "charger_entities", lambda *args: MAPPING)
    return NS(hass=hass, store=saved, options=options, executor=NS(ai_grid_capacity=lambda: (0, 0, 10)))


@pytest.mark.parametrize(("amps", "remaining"), [(6, 24), (15, 0)])
@pytest.mark.parametrize("mode", [AUTO, GREEN])
def test_green_deficit_stop_waits_for_recovery(monkeypatch, amps, remaining, mode):
    meter = NS(last_updated=_NOW)
    owner = green_coordinator(
        monkeypatch, dict(_OPTIONS, green_daily_adjustments=remaining), hass=NS(states={"sensor.grid": meter})
    )

    def refresh(minute, charging, grid):
        ctx = context(power_capability=replace(CAP, current=amps))
        ctx.created_at = meter.last_updated = _NOW + timedelta(minutes=minute)
        ctx.ev_charging = charging
        ctx.export_limit = {"feedback_ready": True, "feedback": {"watts": 0}}
        manager = NS(ai_power_snapshot=lambda now: {"grid": grid}, sampled_power_at=lambda _: meter.last_updated)
        data = dict(DATA, grid_net_power_entity="sensor.grid")
        asyncio.run(vehicle_runtime.capture_vehicle_mode(owner, ctx, manager, data))
        return mode_action(ctx, owner.options, GREEN).desired_state["charging_required_now"]

    assert refresh(0, False, 1)
    refresh(0, True, 1)
    assert refresh(0, False, 1)
    owner.store.data["vehicle_modes"] = {"*": mode}
    owner.store.data["ev_green_runtime"] = {
        "key": context().ev_vehicle_id,
        "entity": CAP.entity_id,
        "amps": amps,
        "until": _NOW.isoformat(),
        "changes": [],
    }
    refresh(1, True, 1)
    assert not refresh(2, True, 1)
    asyncio.run(vehicle_runtime.clear_green_hold(owner.store))
    assert not refresh(3, False, 1)
    assert refresh(4, False, 0)


def test_deficit_does_not_mask_missing_forecast():
    ctx = context(green_deficit_kw=1)
    ctx.ev_charging = True
    ctx.slots[0].pv_forecast_kw = None
    assert mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_reason"] == "green_forecast_unavailable"


@pytest.mark.parametrize("issue", [None, "stale"])
def test_green_reads_manual_export_limit_without_gateway_control(monkeypatch, issue):
    owner = green_coordinator(monkeypatch, _OPTIONS)
    manager = NS(
        ai_power_snapshot=lambda now: {"solar": 0.5, "household": 0.5}, sampled_ev_power_with_load=lambda now: 0
    )
    monkeypatch.setattr(vehicle_runtime, "export_feedback", lambda *args: ({"watts": 0, "pending": False}, issue))
    ctx = context()
    data = dict(DATA, enphase_export_limit_entity="sensor.limit")
    asyncio.run(vehicle_runtime.capture_vehicle_mode(owner, ctx, manager, data))
    assert not ctx.export_limit
    assert mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_required_now"] is (issue is None)


def test_taper_expires_inside_forecast_slot():
    from custom_components.ha_energy_planner.ev_modes import _surplus

    ctx = context(surplus=5, has_battery=True, live_surplus_kw=5, green_grid_kw=-4.2, green_battery_kw=-0.8)
    ctx.slots = ctx.slots[::6]
    opts = dict(
        _OPTIONS,
        planning_interval_minutes=30,
        battery_max_charge_kw=7,
        green_priority="battery_first",
        battery_usable_capacity_kwh=20,
        green_hold_minutes=30,
        ev_min_dwell_minutes=30,
    )
    rows = _surplus(ctx, opts, _NOW + timedelta(hours=1))
    boundary = _NOW + timedelta(minutes=31)
    assert rows[1] == (_NOW + timedelta(minutes=30), boundary, 4.2)
    assert rows[2] == (boundary, _NOW + timedelta(hours=1), 0)
    action = mode_action(ctx, opts, GREEN, end=_NOW + timedelta(hours=1))
    assert not action.desired_state["charging_required_now"]


def test_zero_export_keeps_household_load_and_confirmed_current(monkeypatch, pending_enphase_start):
    reports, meta = pending_enphase_start
    state = NS(entity_id="number.amps", state=reports[-1]["amps"], attributes=meta)
    options = dict(_OPTIONS, ev_limit_min=6, ev_limit_max=32, ev_voltage=230, ev_phases=1)
    cap = power_capability(state, options)
    assert cap.current == 7
    ctx = context(surplus=5, power_capability=cap)
    ctx.ev_charging = True
    ctx.export_limit = {"feedback_ready": True, "feedback": {"watts": 0}}
    owner = green_coordinator(monkeypatch, options)
    manager = NS(
        ai_power_snapshot=lambda now: {"solar": None, "household": 5.61}, sampled_ev_power_with_load=lambda now: 1.61
    )
    desired = mode_action(ctx, options, GREEN).desired_state
    desired["power_limit"]["value"] = 7
    asyncio.run(vehicle_runtime.record_current(owner.store, desired, _NOW - timedelta(minutes=30), options))
    asyncio.run(vehicle_runtime.capture_vehicle_mode(owner, ctx, manager, DATA))
    assert not owner.store.data["ev_green_runtime"].get("manual")
    # 6 kW forecast less 4 kW non-EV load cannot support a two-amp increase.
    assert mode_action(ctx, options, GREEN).desired_state["power_limit"]["value"] == 7


def test_real_fractional_amp_setting_survives_readback():
    state = NS(
        entity_id="number.amps", state="7.5", attributes={"min": 6, "max": 32, "step": 0.5, "unit_of_measurement": "A"}
    )
    options = dict(_OPTIONS, ev_limit_min=6, ev_limit_max=32, ev_voltage=230, ev_phases=1)
    assert power_capability(state, options).current == 7.5


@pytest.mark.parametrize(("gateway", "eligible"), [("original", True), ("replacement", False), (None, False)])
@pytest.mark.parametrize("deferred_restore", [True, False])
def test_paused_gateway_writes_require_matching_zero_readback(gateway, eligible, deferred_restore):
    from custom_components.ha_energy_planner.enphase_export_limit import INSTALLER_WRITE_REJECTED

    ctx = context(live_surplus_kw=0)
    ownership = {"restoring": True} if deferred_restore else {"pause": INSTALLER_WRITE_REJECTED}
    ctx.export_limit = {
        "feedback_ready": True,
        "feedback": {"watts": 0, "gateway_identity": gateway},
        "ownership": {**ownership, "gateway_identity": "original"},
    }
    assert mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_required_now"] is eligible
    ctx.export_limit["ownership"]["pending"] = {"restore": True}
    assert not mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_required_now"]


@pytest.mark.parametrize("grid", [0, 0.2, None])
def test_no_headroom_while_full_battery_still_absorbs_surplus(grid):
    ctx = context(surplus=2, has_battery=True, live_surplus_kw=2, green_grid_kw=grid, green_battery_kw=-2)
    ctx.current_battery_soc_percent = 100
    opts = dict(_OPTIONS, green_priority="battery_first")
    assert not mode_action(ctx, opts, GREEN).desired_state["charging_required_now"]


@pytest.mark.parametrize("invalid_meter", [None, "grid", "battery", "load", "aliased"])
def test_battery_reserve_requires_synchronized_export(monkeypatch, invalid_meter):
    meters = {key: NS(last_updated=_NOW) for key in ("grid", "battery", "load")}
    if invalid_meter in meters:
        meters[invalid_meter].last_updated -= timedelta(minutes=1)
    options = dict(_OPTIONS, green_priority="battery_first", battery_max_charge_kw=7, battery_usable_capacity_kwh=20)
    # Live states have advanced since the planner captured its meter snapshot.
    owner = green_coordinator(monkeypatch, options, hass=NS(states=dict.fromkeys(meters, NS(last_updated=_NOW))))
    manager = NS(
        ai_power_snapshot=lambda now: {"solar": None, "household": 4.45, "grid": -0.75, "battery": -0.8},
        sampled_power_at=lambda entity: meters[entity].last_updated,
        sampled_ev_power_with_load=lambda now: 3.45,
    )
    data = dict(
        DATA,
        grid_net_power_entity="battery" if invalid_meter == "aliased" else "grid",
        battery_net_power_entity="battery",
        household_load_entity="load",
        battery_soc_entity="soc",
    )
    ctx = context(surplus=5)
    ctx.current_battery_soc_percent = 50
    ctx.ev_charging = True
    asyncio.run(vehicle_runtime.capture_vehicle_mode(owner, ctx, manager, data))
    desired = mode_action(ctx, options, GREEN).desired_state
    if invalid_meter:
        assert not desired["charging_required_now"]
    else:
        assert desired["power_limit"]["value"] == 18


@pytest.fixture
def solar_export(monkeypatch):
    """Replay a full battery, strong export and a pessimistic household load bound."""
    from custom_components.ha_energy_planner.inputs import InputManager

    data = dict(
        DATA,
        grid_net_power_entity="sensor.grid",
        battery_net_power_entity="sensor.battery",
        household_load_entity="sensor.home",
        pv_observed_entity="sensor.pv",
        battery_soc_entity="sensor.soc",
    )
    fixture = Path(__file__).parent / "fixtures/enphase_charger/solar_export.json"
    states = {
        entity: NS(**row, last_updated=_NOW - timedelta(microseconds=i))
        for i, (entity, row) in enumerate(json.loads(fixture.read_text()).items())
    }
    options = dict(_OPTIONS, green_priority="shared", green_hold_minutes=30, ev_min_dwell_minutes=30)
    owner = green_coordinator(monkeypatch, options, hass=NS(states=states))
    ctx = context(power_capability=replace(CAP, kw_per_unit=0.24))
    ctx.current_battery_soc_percent = 100
    ctx.current_ev_soc_percent, ctx.ev_target_soc_percent = 88, 90
    for slot in ctx.slots:
        slot.pv_forecast_kw, slot.baseline_load_forecast_kw = 3.1356, 0.8052
        slot.pv_forecast_lower_kw, slot.baseline_load_forecast_upper_kw = 2.3875, 2.0247
    ctx.slots[6].pv_forecast_kw = 2.3198

    def plan(*, start=None):
        manager = InputManager(owner.hass, data, options)
        asyncio.run(vehicle_runtime.capture_vehicle_mode(owner, ctx, manager, data))
        return mode_action(ctx, options, GREEN, start=start).desired_state

    return NS(ctx=ctx, states=states, options=options, executor=owner.executor, plan=plan)


@pytest.mark.parametrize("lower_kw", [2.3875, 2.0], ids=["small_surplus", "negative_bound"])
def test_verified_export_supports_first_green_hold(solar_export, lower_kw, monkeypatch):
    for slot in solar_export.ctx.slots:
        slot.pv_forecast_lower_kw = lower_kw
    tracked = solar_export.plan()
    assert tracked["forecast_surplus_kw"] == pytest.approx(1.5146)
    assert tracked["power_limit"]["value"] == 6
    assert tracked["allocation_run_end"] == (_NOW + timedelta(minutes=32, seconds=30)).isoformat()
    monkeypatch.delitem(MAPPING, "session_amps")
    desired = solar_export.plan()
    assert desired["forecast_surplus_kw"] == pytest.approx(1.5146)
    assert desired["power_limit"]["value"] == 6


@pytest.mark.parametrize(
    ("entity", "field", "offset"),
    [
        ("pv", "live_status_received_at_utc", -11),
        ("grid", "live_status_received_at_utc", -301),
        ("grid", "live_status_received_at_utc", None),
        ("grid", "live_status_received_at_utc", 1),
        ("home", "sampled_at_utc", -8),
    ],
)
def test_export_requires_fresh_synchronized_clocks(solar_export, entity, field, offset):
    stamp = (_NOW + timedelta(seconds=offset)).isoformat() if offset is not None else "invalid"
    solar_export.states[f"sensor.{entity}"].attributes[field] = stamp
    assert not solar_export.plan()["charging_required_now"]


@pytest.mark.parametrize(
    ("meter", "watts"),
    [
        ("grid", -1100),
        ("pv", 1700),
        ("grid", 500),
        ("battery", 1800),
        ("battery", -700),
    ],
)
def test_insufficient_measured_export(solar_export, meter, watts):
    solar_export.states[f"sensor.{meter}"].state = str(watts)
    assert not solar_export.plan()["charging_required_now"]


@pytest.mark.parametrize(
    ("pv", "home", "battery", "grid", "ev_watts", "expected_amps"),
    [
        pytest.param(3000, 1000, -1000, -2000, 0, None, id="conflicting_charge"),
        pytest.param(3120, 514, 2700, -2615, 0, None, id="battery_export"),
        pytest.param(1000, 4000, 4000, -1000, 3000, None, id="charging_on_battery"),
        pytest.param(3120, 514, -1000, -1500, 0, 6, id="net_export"),
    ],
)
def test_export_accounts_for_battery_flow(solar_export, pv, home, battery, grid, ev_watts, expected_amps):
    solar_export.options["green_priority"] = "battery_first"
    for slot in solar_export.ctx.slots:
        slot.pv_forecast_kw = slot.pv_forecast_lower_kw = 4
        slot.baseline_load_forecast_kw = slot.baseline_load_forecast_upper_kw = 1
    states = solar_export.states
    for name, watts in dict(pv=pv, home=home, battery=battery, grid=grid).items():
        states[f"sensor.{name}"].state = str(watts)
    if ev_watts:
        solar_export.ctx.ev_charging = True
        states[DATA["ev_power_entity"]] = NS(
            state=str(ev_watts),
            attributes={
                "unit_of_measurement": "W",
                "sampled_at_utc": states["sensor.home"].attributes["live_status_received_at_utc"],
            },
        )
    desired = solar_export.plan()
    if expected_amps is None:
        assert not desired["charging_required_now"]
    else:
        assert desired["forecast_surplus_kw"] == pytest.approx(1.5)
        assert desired["power_limit"]["value"] == expected_amps


@pytest.mark.parametrize(
    ("index", "changes"),
    [
        (6, {"pv_forecast_kw": 1.8, "pv_forecast_lower_kw": 1.8}),
        (1, {"pv_forecast_kw": None}),
        (2, {"projected_hvac_load_kw": 1}),
        (3, {"import_price": 0.4}),
    ],
)
def test_export_requires_complete_affordable_hold(solar_export, index, changes):
    solar_export.options.update(ev_price_limit_enabled=True, ev_max_import_price=0.2)
    slots = solar_export.ctx.slots
    slots[index] = replace(slots[index], **changes)
    assert not solar_export.plan()["charging_required_now"]


def test_export_respects_zero_limit(solar_export):
    solar_export.ctx.export_limit = {"feedback_ready": True, "feedback": {"watts": 0}}
    assert not solar_export.plan()["charging_required_now"]


def test_export_reserves_other_vehicle(solar_export):
    solar_export.executor.ai_grid_capacity = lambda: (0, 1, 10)
    assert not solar_export.plan()["charging_required_now"]


def test_export_requires_full_battery(solar_export):
    solar_export.ctx.current_battery_soc_percent = 95
    assert not solar_export.plan()["charging_required_now"]


def test_export_does_not_override_sustained_import(solar_export):
    solar_export.ctx.ev_evidence["green_deficit_kw"] = 1
    assert not solar_export.plan()["charging_required_now"]


def test_export_allowance_expires_inside_later_hold(solar_export):
    assert not solar_export.plan(start=_NOW + timedelta(minutes=5))["charging_required_now"]


def test_green_slow_default_confirmation_needs_forecast_cover():
    from custom_components.ha_energy_planner.ai_ownership import acquisition_rejection

    ctx = context(tracked_amps=True)
    ctx.ev_charging = False
    ctx.slots[6].pv_forecast_kw = 2.5
    action = mode_action(ctx, _OPTIONS, GREEN)
    assert action.desired_state["allocation_run_end"] == (_NOW + timedelta(minutes=32, seconds=30)).isoformat()
    assert acquisition_rejection(action, _NOW + timedelta(seconds=63), _OPTIONS) is None
    assert acquisition_rejection(action, _NOW + timedelta(seconds=151), _OPTIONS) == "ev_allocation_expired"
    ctx.slots[6].import_price = None
    assert not mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_required_now"]


def test_green_evening_load_peak_explains_wait(solar_export):
    slot = solar_export.ctx.slots[5]
    slot.pv_forecast_kw, slot.baseline_load_forecast_kw = 2.3512, 1.1415
    desired = solar_export.plan()
    assert not desired["charging_required_now"]
    assert desired["forecast_surplus_kw"] == pytest.approx(1.2097)
    assert "1.440 kW" in ev_decision_explanation(desired)
    assert "in 25 min with 1.210 kW" in ev_decision_explanation(desired)


@pytest.mark.parametrize(
    "case",
    ["live", "weak", "late", "hvac", "other", "import", "discharge", "stale", "missing", "future", "price", "zero"],
)
def test_shared_morning_start(solar_export, case):
    env = solar_export
    env.ctx.current_battery_soc_percent = 82
    for meter, watts in dict(pv=5421.663, home=735.839, grid=-287.824, battery=-4398).items():
        env.states[f"sensor.{meter}"].state = str(watts)
    for i, slot in enumerate(env.ctx.slots):
        slot.pv_forecast_kw = slot.pv_forecast_lower_kw = 4.088 if i < 3 else 4.7859
        slot.baseline_load_forecast_kw = 0.582 if i < 3 else 1.4607
        slot.baseline_load_forecast_upper_kw = 1.6651 if i < 3 else 2.5444
    last = env.ctx.slots[6]
    if case == "weak":
        env.states["sensor.pv"].state = "2200"
    if case == "late":
        last.pv_forecast_lower_kw = 3.9
    if case == "hvac":
        last.projected_hvac_load_kw = 1
    if case == "other":
        env.executor.ai_grid_capacity = lambda: (0, 1, 10)
    if case == "import":
        env.states["sensor.grid"].state = "100"
    if case == "discharge":
        env.states["sensor.battery"].state = "100"
    if case == "stale":
        env.states["sensor.grid"].attributes["live_status_received_at_utc"] = "invalid"
    if case == "missing":
        last.baseline_load_forecast_kw = None
    if case == "price":
        env.options.update(ev_price_limit_enabled=True, ev_max_import_price=0.2)
        last.import_price = 0.4
    if case == "zero":
        env.ctx.export_limit = {"feedback_ready": True, "feedback": {"watts": 0}}
    desired = env.plan(start=_NOW + timedelta(minutes=5) if case == "future" else None)
    if case == "live":
        assert desired["forecast_surplus_kw"] == pytest.approx(1.6626)
        assert desired["power_limit"]["value"] == 6
    else:
        assert not desired["charging_required_now"]


def test_shared_meter_confirmation_at_grid_balance(solar_export):
    env = solar_export
    env.ctx.ev_charging = True
    env.ctx.current_battery_soc_percent = 90
    env.ctx.ev_evidence["power_capability"] = replace(CAP, current=7, kw_per_unit=0.24)
    for meter, watts in dict(pv=5292.026, home=2083.026, grid=0, battery=-3209).items():
        env.states[f"sensor.{meter}"].state = str(watts)
    env.states[DATA["ev_power_entity"]] = NS(
        state="1550.68",
        attributes={
            "unit_of_measurement": "W",
            "sampled_at_utc": env.states["sensor.home"].attributes["live_status_received_at_utc"],
        },
    )
    for slot in env.ctx.slots:
        slot.pv_forecast_kw = slot.pv_forecast_lower_kw = 4.7859
        slot.baseline_load_forecast_kw = 1.3124
        slot.baseline_load_forecast_upper_kw = 2.5444
    desired = env.plan()
    assert desired["charging_required_now"]
    assert desired["power_limit"]["value"] == 7
    assert "green_net_solar_kw" not in env.ctx.ev_evidence
    env.states["sensor.grid"].state = "200"
    assert not env.plan()["charging_required_now"]
    assert "green_shared_solar_kw" not in env.ctx.ev_evidence
