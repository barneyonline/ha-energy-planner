"""Verify authority across Enphase current changes, suspended charging and resumed feedback."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util
from test_ai_schedule import _NOW, _OPTIONS
from test_control_runtime import _arm, _command, _devices, _executor
from test_ev_dispatch import dispatch_setup
from test_ev_modes import CAP, DATA, GREEN, MAPPING, context, mode_action, store

from custom_components.ha_energy_planner import enphase_charger as native
from custom_components.ha_energy_planner.const import AI_END, AI_WINDOW
from custom_components.ha_energy_planner.ev_adapter import EVChargerAdapter, EVCommandResult
from custom_components.ha_energy_planner.ev_modes import NOW
from custom_components.ha_energy_planner.storage import PlannerStore


@pytest.mark.parametrize(
    "change",
    [
        "mode",
        "charge_now_mode_loss",
        "receipt",
        "lost_record",
        "target",
        "capacity",
        "load",
        "stable",
        "started_during_takeover",
        "refusal",
        "pending_amps",
        "missing_manual_receipt",
        "vehicle_swap",
    ],
)
def test_charger_rechecks_after_number_service(monkeypatch, change):
    executor, _, _, _ = dispatch_setup([0.1, 0.8, 0.8, 0.8])
    executor.store = store()
    executor.entry_data = data = dict(
        DATA, ev_soc_entity="sensor.soc", ev_smart_charging_target_soc_entity="sensor.target"
    )
    executor.options = options = dict(_OPTIONS, ev_limit_min=6, ev_limit_max=32, ev_voltage=230)
    now = _NOW
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(native, "charger_entities", lambda *args: MAPPING)
    restarting = change in {"target", "capacity", "load", "stable"}
    ctx = context(surplus=3.45, power_capability=replace(CAP, current=10))
    ctx.ev_charging = restarting
    meta = {"min": 6, "max": 32, "step": 1, "unit_of_measurement": "A"}
    states = {
        "number.amps": State("number.amps", "10", meta),
        "sensor.soc": State("sensor.soc", "40%"),
        "sensor.target": State("sensor.target", "80%"),
        MAPPING["mode_select"]: State("select.mode", "Manual", {"options": ["Manual", "Green"]}),
        MAPPING["mode_sensor"]: State("sensor.charge_mode", native.MANUAL),
        MAPPING["update_status"]: State("sensor.update_status", "idle", {"updates": {}}),
        DATA["ev_connected_entity"]: State(DATA["ev_connected_entity"], "on"),
    }
    for key in ("ev_charger_entity", "ev_charging_entity"):
        states[DATA[key]] = State(DATA[key], "on" if restarting else "off")
    if change == "load":
        data["household_load_entity"] = "sensor.load"
        ctx.ev_evidence["ai_load_at_capture_kw"] = 1
    if change == "pending_amps":
        states[MAPPING["update_status"]] = State("sensor.update_status", "pending", {"updates": {}})
    if change in {
        "lost_record",
        "started_during_takeover",
        "refusal",
        "missing_manual_receipt",
        "vehicle_swap",
        "pending_amps",
    }:
        states["select.mode"] = State("select.mode", "Green", {"options": ["Manual", "Green"]})
        states[MAPPING["mode_sensor"]] = State("sensor.charge_mode", "GREEN_CHARGING")
    calls = []

    async def call(domain, service, payload, **kw):
        calls.append(service)
        if domain == "select":
            if change == "refusal":
                states[DATA["ev_charging_entity"]] = State(DATA["ev_charging_entity"], "SUSPENDED_EV")
            if change == "started_during_takeover":
                for key in ("ev_charger_entity", "ev_charging_entity"):
                    states[DATA[key]] = State(DATA[key], "on")
            states["select.mode"] = State("select.mode", "Manual", {"options": ["Manual", "Green"]})
            states[MAPPING["mode_sensor"]] = State("sensor.charge_mode", native.MANUAL)
            if change in {"missing_manual_receipt", "vehicle_swap"}:
                states[DATA["ev_charging_entity"]] = State(DATA["ev_charging_entity"], "on")
                return
            states[MAPPING["update_status"]] = State(
                "sensor.update_status",
                "idle",
                {"updates": {"charge_mode": {"status": "confirmed", "confirmed": {"mode": native.MANUAL}}}},
            )
        if domain == "number":
            if change == "lost_record":
                states[MAPPING["update_status"]] = State("sensor.update_status", "idle", {"updates": {}})
            states["number.amps"] = State("number.amps", str(payload["value"]), meta)
            states[MAPPING["session_amps"]] = State(
                MAPPING["session_amps"], str(payload["value"]), {"unit_of_measurement": "A"}
            )
            if change in {"mode", "charge_now_mode_loss"}:
                states[MAPPING["mode_sensor"]] = State("sensor.charge_mode", "GREEN_CHARGING")
            if change == "receipt":
                states.pop(MAPPING["update_status"], None)

    async def tick(_seconds):
        nonlocal now
        now += timedelta(seconds=30)
        power = DATA["ev_power_entity"]
        states[power] = State(
            power, "3.45", {"unit_of_measurement": "kW"}, last_updated=now, last_reported=now, last_changed=now
        )
        if change == "load":
            states["sensor.load"] = State(
                "sensor.load",
                "100",
                {"unit_of_measurement": "kW"},
                last_updated=now,
                last_reported=now,
                last_changed=now,
            )
        if change == "target":
            states["sensor.soc"] = State("sensor.soc", "80%")
        if change == "capacity":
            executor._ev_grid_reservations()["second"] = {"load_kw": 1, "limit_kw": 20}

    monkeypatch.setattr(asyncio, "sleep", tick)
    executor.hass = SimpleNamespace(
        data={}, states=SimpleNamespace(get=states.get), services=SimpleNamespace(async_call=call)
    )
    adapter = EVChargerAdapter(executor.hass, data, power_options=options, confirmation_timeout_seconds=0)
    adapter.command_guard = lambda: change != "vehicle_swap" or not calls
    adapter._async_stop = AsyncMock(return_value=EVCommandResult(True, "stopped", {}, {}, safe_state_confirmed=True))
    adapter._async_issue_safe_stop = AsyncMock(return_value=(True, True))
    action = mode_action(ctx, options, NOW if change == "charge_now_mode_loss" else GREEN)
    assert executor._reserve_ev_grid_capacity(action, ctx, now)[0] is None
    result = asyncio.run(executor._async_dispatch_ev(adapter, action, lambda: True, ctx))
    if change == "pending_amps":
        assert result.reason == "ev_charger_update_pending"
        assert not calls and not result.command_sent
        assert not executor.store.data.get("ev_native_mode")
        return
    if change in {"missing_manual_receipt", "vehicle_swap"}:
        assert calls == ["select_option"]
        assert result.command_sent and not result.applied and result.reason == "ev_native_mode_unconfirmed"
        assert not executor.store.data["ev_native_mode"]["confirmed"]
        if change == "vehicle_swap":
            adapter._async_issue_safe_stop.assert_not_awaited()
            assert result.safe_state_confirmed is None
        else:
            adapter._async_issue_safe_stop.assert_awaited_once()
            assert adapter._async_issue_safe_stop.await_args.kwargs["require_stopped_feedback"]
            assert result.safe_state_confirmed and result.rollback_succeeded
        return
    if change == "refusal":
        assert calls == ["select_option"]
        assert result.command_sent and result.safe_state_confirmed and result.reason == "ev_vehicle_suspended"
        assert result.post_state["vehicle_refusal_feedback"] == "SUSPENDED_EV"
        adapter._async_issue_safe_stop.assert_awaited_once()
        return
    if change == "started_during_takeover":
        assert calls == ["select_option"]
        assert not result.applied and result.reason == "ev_grid_projection_stale"
        assert result.command_sent and not result.power_limit_written
        return
    assert "set_value" in calls
    assert "turn_on" not in calls
    assert result.applied == (change == "stable")
    if change in {"capacity", "target", "load"}:
        adapter._async_stop.assert_awaited_once()
        assert result.safe_state_confirmed


def test_manual_handover_needs_capacity_at_the_old_current(monkeypatch):
    executor, _, _, _ = dispatch_setup([0.1, 0.8, 0.8, 0.8])
    executor.entry_data = DATA
    executor.options = dict(_OPTIONS, ev_limit_min=6, ev_limit_max=32, ev_voltage=230, grid_import_limit_kw=3)
    ctx = context(surplus=1.38, power_capability=replace(CAP, current=32))
    action = mode_action(ctx, executor.options, GREEN)
    assert action.desired_state["power_limit"]["value"] == 6
    meta = {"min": 6, "max": 32, "step": 1, "unit_of_measurement": "A"}
    sensor = MAPPING["mode_sensor"]
    states = {sensor: State(sensor, "SMART_CHARGING"), "number.amps": State("number.amps", "32", meta)}
    executor.hass = SimpleNamespace(data={}, states=SimpleNamespace(get=states.get))
    monkeypatch.setattr(native, "charger_entities", lambda *args: MAPPING)
    monkeypatch.setattr(dt_util, "utcnow", lambda: _NOW)
    assert executor._reserve_ev_grid_capacity(action, ctx, _NOW)[0] == "multi_ev_grid_import_limit_exceeded"
    executor.options["grid_import_limit_kw"] = 10
    assert executor._reserve_ev_grid_capacity(action, ctx, _NOW)[0] is None
    reservation = executor._ev_grid_reservations()["ev"]
    assert reservation["load_kw"] == pytest.approx(7.36)
    reservation["load_kw"] = 1.38
    assert not executor._ev_start_headroom_available(action, ctx)
    states[sensor] = State(sensor, native.MANUAL)
    reservation["load_kw"] = 1.39
    # Manual mode alone cannot prove the upcoming session will retain 6 A.
    assert not executor._ev_start_headroom_available(action, ctx)
    reservation["load_kw"] = 7.36
    assert executor._ev_start_headroom_available(action, ctx)


def test_idle_hold_starts_at_confirmed_amps_before_charging_feedback(monkeypatch):
    now = _NOW
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    adapter = EVChargerAdapter(SimpleNamespace(states=SimpleNamespace(get=lambda _: None)), DATA)
    adapter._async_set_power_limit = AsyncMock(return_value=(True, True))

    async def start(_action):
        nonlocal now
        now += timedelta(seconds=20)
        return EVCommandResult(True, "started", {}, {}, command_sent=True)

    adapter._async_start = start
    result = asyncio.run(adapter.async_execute(mode_action(context(), _OPTIONS, GREEN)))
    assert result.applied and result.limit_confirmed_at == _NOW < now


def test_contradictory_gross_meter_never_credits_charging(monkeypatch):
    executor, _, _, _ = dispatch_setup([0.1, 0.8, 0.8, 0.8])
    ctx = context(ai_load_at_capture_kw=4, ai_ev_at_capture_kw=0)
    ctx.slots[0].projected_ev_load_kw = 3.45
    monkeypatch.setattr(dt_util, "utcnow", lambda: _NOW)
    executor.entry_data = dict(DATA, household_load_entity="sensor.load")

    def power(entity, kw):
        return State(
            entity, str(kw), {"unit_of_measurement": "kW"}, last_updated=_NOW, last_reported=_NOW, last_changed=_NOW
        )

    states = {"sensor.load": power("sensor.load", 3), DATA["ev_power_entity"]: power(DATA["ev_power_entity"], 3.45)}
    executor.hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    assert executor.live_load_slot(ctx).baseline_load_forecast_upper_kw == 3


def test_unsent_refusal_does_not_reuse_another_vehicles_evidence():
    from custom_components.ha_energy_planner.ev_telemetry import suspension_identity

    executor, ctx, _, _ = dispatch_setup([0.1, 0.8, 0.8, 0.8])
    executor.entry_data.update(ev_vehicle_id="B", ev_charging_entity="sensor.status")
    executor.hass.states.values["sensor.status"] = "SUSPENDED_EV"
    executor.store.data["ev_telemetry"] = {
        "vehicle_suspended": True,
        "vehicle_refusal": {
            "identity": suspension_identity(dict(executor.entry_data, ev_vehicle_id="A")),
            "at": (_NOW - timedelta(hours=1)).isoformat(),
            "source": "charging_feedback",
        },
    }
    asyncio.run(executor._async_remember_ev_refusal(ctx))
    current = executor.store.data["ev_telemetry"]["vehicle_refusal"]
    assert current["identity"] == suspension_identity(executor.entry_data)
    assert current["source"] == "adapter_vehicle_refusal"


@pytest.mark.parametrize(
    "review,stage,failure",
    [
        (review, stage, failure)
        for review, stage in [
            (True, "baseline"),
            (False, "baseline"),
            (False, "adjustment"),
            (False, "refund"),
            (False, "sent"),
        ]
        for failure in (OSError, asyncio.CancelledError)
    ]
    + [(False, stage, None) for stage in ("stale", "stale_native", "lease", "metadata", "refusal", "transient")]
    + [(True, "refusal", None), (False, "timeout", None), (True, "timeout", None)],
)
def test_interrupted_enphase_preparation_restores_only_unsent_claims(tmp_path, monkeypatch, review, stage, failure):
    """Reload the real Store after a lost acknowledgement on each side of Manual dispatch."""

    async def run():
        hass = HomeAssistant(str(tmp_path))
        calls = _devices(hass)
        saved = PlannerStore(hass, "runtime")
        executor = _executor(hass, saved)
        mapping = {**MAPPING, "ev_connected_entity": "binary_sensor.connected"}
        monkeypatch.setattr(native, "charger_entities", lambda *_: mapping)
        executor.entry_data.update({key: value for key, value in mapping.items() if key.startswith("ev_")})
        executor.options.update(ev_limit_min=6, ev_limit_max=32, ev_voltage=230)
        hass.states.async_set("number.amps", 10, {"min": 6, "max": 32, "step": 1, "unit_of_measurement": "A"})
        hass.states.async_set(mapping["ev_power_entity"], 0, {"unit_of_measurement": "kW"})
        hass.states.async_set(mapping["ev_charging_entity"], "off")
        manual = stage in {"adjustment", "stale", "refund"}
        hass.states.async_set(mapping["mode_sensor"], native.MANUAL if manual else "GREEN_CHARGING")
        hass.states.async_set(mapping["mode_select"], "Manual" if manual else "Green", {"options": ["Green", "Manual"]})
        hass.states.async_set(mapping["update_status"], "idle", {"updates": {}})
        _arm(saved, executor)
        plan, ctx = _command("ev")
        ctx.ev_target_soc_percent = 80
        ctx.ev_evidence.update(vehicle_mode=NOW if review else GREEN)
        end = ctx.created_at + timedelta(hours=1)
        action = plan.actions[0]
        action.desired_state.update(
            vehicle_mode=GREEN,
            vehicle_key="dedicated",
            observed_amps=10,
            green_adjustment=manual,
            power_limit={"entity_id": "number.amps", "unit": "A", "value": 20, "physical_power_kw": 4.6},
            allocation_run_end=end.isoformat(),
        )
        action.desired_state.update({AI_END: end.isoformat(), AI_WINDOW: action.execute_not_before.isoformat()})
        if stage == "lease":
            completion = (ctx.created_at + timedelta(seconds=30)).isoformat()
            action.desired_state.update(
                allocation_run_end=completion,
                optimization={"estimated_completion": completion},
            )
        ownership = {"unrelated": "preserved"}
        await saved.async_save_ownership(ownership)
        prior = {"version": 1, "command_exposure": {"at": ctx.created_at.isoformat(), "cost_per_hour": 1}}
        if review and stage == "refusal":
            from custom_components.ha_energy_planner.ev_telemetry import suspension_identity

            prior.update(
                vehicle_suspended=True,
                vehicle_refusal={
                    "identity": suspension_identity(executor.entry_data),
                    "at": (ctx.created_at - timedelta(hours=1)).isoformat(),
                    "disconnected_at": (ctx.created_at - timedelta(minutes=30)).isoformat(),
                    "feedback": "SuspendedEV",
                    "target_soc": 75,
                    "source": "charging_feedback",
                },
            )
        await saved.async_save_ev_telemetry(prior)
        deadlines = []
        executor.ev_allocation_deadline_callback = deadlines.append
        executor.ev_start_feedback_expected_until = ctx.created_at
        flush = saved.async_flush
        interrupted = False

        async def interrupt():
            nonlocal interrupted
            await flush()
            if interrupted or not saved.data.get("ev_native_mode"):
                return
            if manual and not saved.data.get("ev_green_runtime"):
                return
            if stage == "sent" and not saved.data["ev_native_mode"]["confirmed"]:
                return
            if stage == "refund" and saved.data["ev_green_runtime"]["changes"]:
                hass.states.async_set("binary_sensor.connected", "off")
                return
            interrupted = True
            assert saved.data["ev_grid_reservation"]["active"]
            if stage == "lease":
                monkeypatch.setattr(dt_util, "utcnow", lambda: ctx.created_at + timedelta(seconds=31))
                return
            if stage in {"transient", "timeout"}:
                return
            if stage == "refusal":
                hass.states.async_set(mapping["ev_charging_entity"], "SUSPENDED_EV")
                if not review:
                    hass.states.async_set(mapping["ev_charging_entity"], "SUSPENDED_EVSE")
                    await hass.async_block_till_done()
                return
            if stage == "metadata":
                hass.states.async_set("number.amps", 10, {"min": 6, "max": 16, "step": 1, "unit_of_measurement": "A"})
                return
            if stage in {"stale", "stale_native"}:
                hass.states.async_set("binary_sensor.connected", "off")
                return
            raise failure("lost acknowledgement")

        async def confirm_manual(call):
            calls.append((call.domain, call.service, dict(call.data)))
            if stage == "timeout":
                hass.states.async_set(mapping["ev_charging_entity"], "on")
                raise TimeoutError
            if stage == "transient":
                hass.states.async_set(mapping["ev_charging_entity"], "SUSPENDED_EV")
                hass.states.async_set(mapping["ev_charging_entity"], "SUSPENDED_EVSE")
                await asyncio.sleep(0)
            hass.states.async_set(mapping["mode_select"], "Manual", {"options": ["Green", "Manual"]})
            hass.states.async_set(mapping["mode_sensor"], native.MANUAL)
            receipt = {"status": "confirmed", "confirmed": {"mode": native.MANUAL}}
            hass.states.async_set(mapping["update_status"], "idle", {"updates": {"charge_mode": receipt}})

        async def execute():
            if review:
                result = await executor.async_manual_ev_charging(
                    True,
                    ctx,
                    charge_now_until=end,
                    charge_now_guard=lambda: True,
                )
                assert result.reason == ("ev_native_mode_unconfirmed" if stage == "timeout" else "ev_vehicle_suspended")
            else:
                await executor.async_evaluate(plan, ctx, plan_is_current=lambda: True)

        monkeypatch.setattr(saved, "async_flush", interrupt)
        safe_stop = AsyncMock(return_value=(True, stage != "timeout"))
        if stage in {"transient", "timeout"}:
            monkeypatch.setattr(EVChargerAdapter, "_async_issue_safe_stop", safe_stop)
        if stage in {"sent", "transient", "timeout"}:
            hass.services.async_register("select", "select_option", confirm_manual)
        try:
            if failure is None:
                await execute()
            else:
                with pytest.raises(failure, match="lost acknowledgement"):
                    await execute()
            assert interrupted
            reloaded = PlannerStore(hass, "runtime")
            await reloaded.async_load()
            if stage == "transient":
                safe_stop.assert_awaited_once()
                assert [call[:2] for call in calls] == [("select", "select_option")]
                assert reloaded.data["ev_telemetry"]["vehicle_suspended"]
                assert executor._green_failures == 0
                assert not reloaded.data["control_pause"]
                return
            if stage == "timeout":
                safe_stop.assert_awaited_once()
                assert [call[:2] for call in calls] == [("select", "select_option")]
                assert not reloaded.data["ev_native_mode"]["confirmed"]
            if stage in {"sent", "timeout"}:
                assert calls and deadlines == [end]
                assert reloaded.data["ev_native_mode"]
                assert reloaded.data["ev_grid_reservation"]["active"]
                assert reloaded.data["ownership"]["ev_smart_charging_state"]
                return
            assert not calls and not deadlines
            assert not reloaded.data.get("ev_native_mode")
            assert not reloaded.data.get("ev_green_runtime", {}).get("changes")
            assert reloaded.data["ownership"] == ownership
            if stage == "refusal":
                telemetry = reloaded.data["ev_telemetry"]
                assert telemetry["command_exposure"] == prior["command_exposure"]
                assert executor._green_failures == 0
                if review:
                    assert telemetry["vehicle_refusal"] == prior["vehicle_refusal"]
                    return
                assert telemetry["vehicle_refusal"]["source"] == "adapter_vehicle_refusal"
                hass.states.async_set(mapping["ev_charging_entity"], "SUSPENDED_EVSE")
                executor.store = reloaded
                assert await executor._async_ev_vehicle_suspension(ctx)
            else:
                assert reloaded.data["ev_telemetry"] == prior
            assert reloaded.data["ev_grid_reservation"] == {"active": False}
            assert reloaded.data["action_attempts"] == []
            assert not reloaded.data["control_pause"]
            assert executor.ev_start_feedback_expected_until == ctx.created_at
            assert executor.ev_start_limit_feedback is None
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())
