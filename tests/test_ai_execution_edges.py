"""Exercise AI command and durable ownership fences at dispatch boundaries."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from test_control_runtime import _arm, _command, _devices, _executor
from test_export_limit import DATA as EXPORT_DATA
from test_export_limit import OPTIONS as EXPORT_OPTIONS
from test_export_limit import action as export_action
from test_export_limit import setup as export_setup  # noqa: F401 - pytest fixture

from custom_components.ha_energy_planner.ai_ownership import (
    active_ends,
    async_confirm_enphase_end,
    async_finish_ends,
    async_reserve_end,
    async_schedule_inherited_release,
)
from custom_components.ha_energy_planner.const import (
    AI_CONTINUATION,
    AI_END,
    AI_ESTIMATED_PRECONDITIONING,
    AI_WINDOW,
    CONF_AMBER_IMPORT_PRICE,
    CONF_DRY_RUN,
    CONF_EV_CHARGER,
    CONF_EV_CHARGING,
    CONF_EV_SMART_CHARGING_TARGET_SOC,
    CONF_EV_SOC,
    CONF_HOUSEHOLD_LOAD,
    CONF_PV_OBSERVED,
)
from custom_components.ha_energy_planner.executor import Executor
from custom_components.ha_energy_planner.models import (
    ActionAsset,
    ActionKind,
    DecisionContext,
    EnergyPlan,
    OutcomeResult,
)
from custom_components.ha_energy_planner.preflight import production_evidence_fingerprint
from custom_components.ha_energy_planner.storage import PlannerStore


def test_enphase_reservation_preserves_local_restore_authority_and_original_intent(tmp_path) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        store = PlannerStore(hass, "runtime")
        executor = _executor(hass, store)
        plan, _ = _command("enphase")
        legacy = plan.actions[0]
        now = plan.created_at
        deadline = now + timedelta(minutes=30)
        action = replace(legacy, desired_state={
            **legacy.desired_state, AI_END: deadline.isoformat(), AI_WINDOW: now.isoformat(),
        })
        try:
            assert await async_reserve_end(executor, legacy, now)
            expired = replace(action, desired_state={**action.desired_state, AI_END: now.isoformat()})
            assert not await async_reserve_end(executor, expired, now)
            assert await async_reserve_end(executor, action, now)
            assert not await async_reserve_end(executor, legacy, now)
            assert await async_reserve_end(executor, replace(legacy, kind=ActionKind.RESTORE_AI), now)
            await async_confirm_enphase_end(executor, action, now + timedelta(seconds=1))
            assert not store.data["ownership"]["ai_control_ends"][ActionAsset.ENPHASE].get("confirmed")
            assert active_ends(store.data["ownership"]) == {"battery": deadline}
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


def test_profile_continuation_reuses_an_identical_end_without_publishing(tmp_path, monkeypatch) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        calls = _devices(hass)
        store = PlannerStore(hass, "runtime")
        executor = _executor(hass, store)
        _arm(store, executor)
        plan, _ = _command("enphase")
        action = plan.actions[0]
        now = plan.created_at
        end = now + timedelta(minutes=30)
        action.desired_state.update({AI_END: end.isoformat(), AI_WINDOW: now.isoformat()})
        try:
            assert await async_reserve_end(executor, action, now)
            await store.async_save_ownership({**store.data["ownership"], "enphase_profile": "Original profile"})
            await async_confirm_enphase_end(executor, action, now)
            action.desired_state[AI_CONTINUATION] = end.isoformat()
            publish = AsyncMock(wraps=store.async_publish_control_update)
            monkeypatch.setattr(store, "async_publish_control_update", publish)

            hass.states.async_set("select.profile", "Operator profile")
            requested = action.desired_state["profile"]
            action.desired_state["profile"] = "Operator profile"
            await executor.async_evaluate(plan, plan_is_current=lambda: True)
            assert store.data["execution_audit"][-1]["reason"] == "ai_control_continuation_unverified"

            action.desired_state["profile"] = requested
            hass.states.async_set("select.profile", requested)
            executor.hass = None
            await executor.async_evaluate(plan, plan_is_current=lambda: True)
            assert store.data["execution_audit"][-1]["reason"] == "ai_control_continuation_unverified"

            executor.hass = hass
            await executor.async_evaluate(plan, plan_is_current=lambda: True)
            assert store.data["execution_audit"][-1]["reason"] == "ai_control_continued"
            publish.assert_not_awaited()
            assert active_ends(store.data["ownership"]) == {"battery": end}
            assert not calls
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


def test_stale_closeout_cannot_remove_the_successor_ownership_record(tmp_path, monkeypatch) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        store = PlannerStore(hass, "runtime")
        executor = _executor(hass, store)
        now = dt_util.utcnow()
        next_end = now + timedelta(minutes=30)
        await store.async_save_ownership({"enphase_profile": "Original profile"})
        await async_schedule_inherited_release(executor, now)
        ownership = store.data["ownership"]
        await async_schedule_inherited_release(executor, now + timedelta(minutes=1))
        assert store.data["ownership"] is ownership
        await store.async_save_ownership({
            **ownership, "ai_control_ends": {**ownership["ai_control_ends"], "unknown_asset": {"end": None}},
        })

        async def complete_with_successor(asset, reason):
            assert asset == ActionAsset.ENPHASE and reason == "ai_control_window_ended"
            await store.async_save_ownership({"ai_control_ends": {asset: {"end": next_end.isoformat()}}})

        restore = AsyncMock(side_effect=complete_with_successor)
        monkeypatch.setattr(executor, "async_restore_device_control", restore)
        try:
            await async_finish_ends(executor, now)
            restore.assert_awaited_once()
            assert active_ends(store.data["ownership"]) == {"battery": next_end}
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


def test_existing_ai_end_blocks_a_second_unowned_profile_write(tmp_path) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        calls = _devices(hass)
        store = PlannerStore(hass, "runtime")
        executor = _executor(hass, store)
        _arm(store, executor)
        plan, _ = _command("enphase")
        action = plan.actions[0]
        now = plan.created_at
        end = now + timedelta(minutes=60)
        action.desired_state.update({AI_END: end.isoformat(), AI_WINDOW: now.isoformat()})
        try:
            assert await async_reserve_end(executor, action, now)
            await executor.async_evaluate(plan, plan_is_current=lambda: True)
            outcome = store.data["execution_audit"][-1]
            assert (outcome["result"], outcome["reason"]) == (OutcomeResult.REJECTED, "ai_control_window_reserved")
            assert active_ends(store.data["ownership"]) == {"battery": end}
            assert not calls
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


@pytest.mark.parametrize(("soc", "live_target", "allowed"), [
    ("40", "unavailable", True), ("40", "invalid", True), ("40", "55", True),
    ("60", "55", False), ("unavailable", "55", False),
])
def test_ai_ev_start_respects_the_current_vehicle_target(tmp_path, soc, live_target, allowed) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        calls = _devices(hass)
        store = PlannerStore(hass, "runtime")
        executor = _executor(hass, store)
        executor.entry_data.update({CONF_EV_SOC: "sensor.charge", CONF_EV_SMART_CHARGING_TARGET_SOC: "number.target"})
        _arm(store, executor)
        hass.states.async_set("sensor.charge", soc)
        hass.states.async_set("number.target", live_target)
        plan, context = _command("ev")
        action = plan.actions[0]
        now = plan.created_at
        end = now + timedelta(minutes=30)
        action.desired_state.update({AI_END: end.isoformat(), AI_WINDOW: now.isoformat(), "target_soc_percent": 80})
        try:
            await executor.async_evaluate(plan, context, plan_is_current=lambda: True)
            outcome = store.data["execution_audit"][-1]
            if allowed:
                assert [service for _, service, _ in calls] == ["turn_on"]
                assert active_ends(store.data["ownership"]) == {"vehicle": end}
                assert outcome["result"] == OutcomeResult.APPLIED
            else:
                assert not calls
                assert not active_ends(store.data["ownership"])
                assert outcome["reason"] == "ai_ev_target_reached_or_invalid"
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


def test_ai_ev_start_rechecks_tariff_after_persisting_provisional_ownership(tmp_path, monkeypatch) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        calls = _devices(hass)
        store = PlannerStore(hass, "runtime")
        executor = _executor(hass, store)
        executor.options.update(ev_price_limit_enabled=True, ev_price_policy="strict", ev_max_import_price=0.3)
        _arm(store, executor)
        plan, context = _command("ev")
        assert context is not None
        action = plan.actions[0]
        now = plan.created_at
        end = now + timedelta(minutes=30)
        next_tariff = now + timedelta(minutes=5)
        context.slots.append(replace(context.slots[0], valid_at=next_tariff, import_price=0.6))
        action.execute_not_after = now + timedelta(minutes=15)
        action.desired_state.update({AI_END: end.isoformat(), AI_WINDOW: now.isoformat()})
        current = now
        monkeypatch.setattr(dt_util, "utcnow", lambda: current)
        save = store.async_save_ownership

        async def save_then_cross_tariff(ownership) -> None:
            nonlocal current
            await save(ownership)
            if ownership.get("ev_smart_charging_command_entity_id"):
                current = next_tariff

        monkeypatch.setattr(store, "async_save_ownership", save_then_cross_tariff)
        try:
            await executor.async_evaluate(plan, context, plan_is_current=lambda: True)
            outcome = store.data["execution_audit"][-1]
            assert current == next_tariff
            assert outcome["reason"] == "ai_ev_price_authority_missing"
            assert outcome["command_sent"] is False
            assert not active_ends(store.data["ownership"])
            assert not calls
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


def test_ai_ev_continuation_without_a_cap_requires_a_current_load_projection(tmp_path) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        calls = _devices(hass)
        store = PlannerStore(hass, "runtime")
        executor = _executor(hass, store)
        executor.entry_data[CONF_EV_CHARGING] = "binary_sensor.charging"
        hass.states.async_set("switch.charger", "on")
        hass.states.async_set("binary_sensor.charging", "on")
        _arm(store, executor)
        plan, context = _command("ev")
        assert context is not None
        action = plan.actions[0]
        now = plan.created_at
        old_end, new_end = now + timedelta(minutes=30), now + timedelta(minutes=45)
        action.desired_state.update({AI_END: old_end.isoformat(), AI_WINDOW: now.isoformat()})
        executor._ev_grid_reservations()["runtime"] = {"load_kw": 7, "limit_kw": 10}
        try:
            assert await async_reserve_end(executor, action, now)
            await store.async_save_ownership({
                **store.data["ownership"], "ev_smart_charging_command_entity_id": "switch.charger",
                "ev_smart_charging_state": {CONF_EV_CHARGER: "off"},
            })
            action.desired_state.update({AI_CONTINUATION: old_end.isoformat(), AI_END: new_end.isoformat()})
            expired_slot = replace(context.slots[0], valid_at=now - timedelta(minutes=10))
            assert not executor._ev_start_headroom_available(action, replace(context, slots=[expired_slot]))
            assert active_ends(store.data["ownership"]) == {"vehicle": old_end}
            await asyncio.wait_for(executor.async_evaluate(plan, context, plan_is_current=lambda: True), timeout=5)
            assert active_ends(store.data["ownership"]) == {"vehicle": new_end}
            assert not calls
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


def _hvac_with_load_forecast() -> tuple[EnergyPlan, DecisionContext]:
    """Reuse the EV fixture's priced grid with HVAC as the only proposed load."""
    plan, _ = _command("hvac")
    _, context = _command("ev")
    assert context is not None
    context.occupied_temperature_low_c = 21
    context.occupied_temperature_high_c = 24
    context.slots[0] = replace(context.slots[0], projected_ev_load_kw=0, projected_hvac_load_kw=2)
    return plan, context


def test_ai_hvac_acquisition_requires_current_tariff_and_live_load_evidence(tmp_path) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        calls = _devices(hass)
        store = PlannerStore(hass, "runtime")
        executor = _executor(hass, store)
        executor.entry_data[CONF_HOUSEHOLD_LOAD] = "sensor.household"
        executor.entry_data[CONF_AMBER_IMPORT_PRICE] = "sensor.price"
        _arm(store, executor)
        plan, context = _hvac_with_load_forecast()
        action = plan.actions[0]
        now = plan.created_at
        end = now + timedelta(minutes=35)
        action.desired_state.update({AI_END: end.isoformat(), AI_WINDOW: now.isoformat()})
        context.ev_evidence["ai_load_at_capture_kw"] = 4
        try:
            hass.states.async_set("sensor.price", "0.07", {
                "start_time": (now - timedelta(minutes=30)).isoformat(), "end_time": now.isoformat(),
            })
            await executor.async_evaluate(plan, context, plan_is_current=lambda: True)
            assert store.data["execution_audit"][-1]["reason"] == "import_interval_pending"
            assert not calls
            hass.states.async_set("sensor.price", "0.38", {
                "start_time": now.isoformat(), "end_time": end.isoformat(),
            })
            await executor.async_evaluate(plan, context, plan_is_current=lambda: True)
            assert store.data["execution_audit"][-1]["reason"] == "import_interval_pending"
            assert not calls
            hass.states.async_set("sensor.price", "10", {
                "start_time": now.isoformat(), "end_time": end.isoformat(), "unit_of_measurement": "c/kWh",
            })
            for state, attrs in [
                ("unavailable", {}), ("4", {"unit_of_measurement": "V"}),
                ("4", {"unit_of_measurement": "kW", "sampled_at_utc": (now - timedelta(days=1)).isoformat()}),
            ]:
                hass.states.async_set("sensor.household", state, attrs)
                await executor.async_evaluate(plan, context, plan_is_current=lambda: True)
                outcome = store.data["execution_audit"][-1]
                assert outcome["reason"] == "ai_hvac_grid_projection_stale"
                assert outcome["command_sent"] is False
                assert not active_ends(store.data["ownership"])
            assert not calls

            # Measured solar may reduce the amount of PV credited to the
            # proposed load. A forecast cannot restore unexpectedly lost PV.
            executor.entry_data[CONF_PV_OBSERVED] = "sensor.solar"
            executor.options["grid_import_limit_kw"] = 5
            context.slots[0] = replace(context.slots[0], baseline_load_forecast_kw=4, pv_forecast_kw=4,
                                       pv_forecast_lower_kw=4)
            hass.states.async_set("sensor.household", "4", {"unit_of_measurement": "kW"})
            hass.states.async_set("sensor.solar", "4", {"unit_of_measurement": "kW"})
            assert executor._ai_hvac_grid_available(context, dt_util.utcnow())
            hass.states.async_set("sensor.solar", "0", {"unit_of_measurement": "kW"})
            assert not executor._ai_hvac_grid_available(context, dt_util.utcnow())
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


def test_ai_export_requires_one_durable_window_bound_to_confirmed_feedback(request) -> None:
    gateway = request.getfixturevalue("export_setup")

    async def run() -> None:
        gateway.mode["value"] = "confirm"
        options = {**EXPORT_OPTIONS, CONF_DRY_RUN: False}
        executor = Executor(gateway.store, hass=gateway.hass, entry_data=EXPORT_DATA, options=options)
        await gateway.store.async_save_production({
            "armed": True, "dry_run_ready_cycles": 3,
            "dry_run_evidence_fingerprint": production_evidence_fingerprint(EXPORT_DATA, options),
        })
        now = gateway.clock["now"]
        action = export_action(gateway)
        old_end, new_end = now + timedelta(minutes=15), action.execute_not_after
        action.desired_state.update({AI_WINDOW: now.isoformat(), AI_END: old_end.isoformat()})
        short_window = replace(action, desired_state={
            **action.desired_state, AI_END: (now + timedelta(minutes=5)).isoformat(),
        })
        result = await executor.async_execute_export_limit(short_window, now)
        assert result == (OutcomeResult.REJECTED, "ai_action_dwell", False)
        assert not gateway.calls
        changed = replace(action, desired_state={**action.desired_state, "next_tariff_block": {"watts": 0}})
        assert (await executor.async_execute_export_limit(changed, now))[1] == "export_tariff_changed"
        assert not gateway.calls

        assert (await executor.async_execute_export_limit(action, now))[2]
        assert active_ends(gateway.store.data["ownership"]) == {"export": old_end}

        result = await executor.async_execute_export_limit(action, now)
        assert result == (OutcomeResult.REJECTED, "ai_control_window_reserved", False)
        _, context = _command("ev")
        await async_finish_ends(executor, now, context)
        assert active_ends(gateway.store.data["ownership"]) == {"export": old_end}

        action.desired_state.update({AI_CONTINUATION: old_end.isoformat(), AI_END: new_end.isoformat()})
        control = gateway.control
        confirmed = control.state
        await control.save({**confirmed, "restoring": True})
        assert not executor.ai_continuation_verified(action, gateway.store.data["ownership"], {}, now)
        await control.save(confirmed)
        assert executor.ai_continuation_verified(action, gateway.store.data["ownership"], {}, now)
        assert [service for _, service, _ in gateway.calls] == ["set_export_limit"]

    asyncio.run(run())


def test_ai_export_rechecks_execution_window_at_final_dispatch(request, monkeypatch) -> None:
    gateway = request.getfixturevalue("export_setup")

    async def run() -> None:
        options = {**EXPORT_OPTIONS, CONF_DRY_RUN: False}
        executor = Executor(gateway.store, hass=gateway.hass, entry_data=EXPORT_DATA, options=options)
        await gateway.store.async_save_production({
            "armed": True, "dry_run_ready_cycles": 3,
            "dry_run_evidence_fingerprint": production_evidence_fingerprint(EXPORT_DATA, options),
        })
        now = gateway.clock["now"]
        action = export_action(gateway)
        end = action.execute_not_after
        action.execute_not_after = now + timedelta(minutes=5)
        action.desired_state.update({AI_WINDOW: now.isoformat(), AI_END: end.isoformat()})
        flush = gateway.store.async_flush

        async def flush_until_execution_window_closes() -> None:
            await flush()
            if gateway.control.state.get("pending"):
                monkeypatch.setattr(dt_util, "utcnow", lambda: action.execute_not_after)

        monkeypatch.setattr(gateway.store, "async_flush", flush_until_execution_window_closes)
        result = await executor.async_execute_export_limit(action, now)
        assert result == (OutcomeResult.REJECTED, "action_outside_execution_window", False)
        assert not gateway.calls
        assert not active_ends(gateway.store.data["ownership"])
        assert not gateway.control.state.get("pending")

    asyncio.run(run())


def test_force_active_keeps_unconfirmed_profile_after_early_baseline_report(tmp_path) -> None:
    from custom_components.ha_energy_planner.safety import FORCED_AREAS

    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        calls = _devices(hass)
        store = PlannerStore(hass, "runtime")
        executor = _executor(hass, store)
        executor.options[FORCED_AREAS] = ("enphase",)
        plan, _ = _command("enphase")
        reported = hass.states.get("select.profile").last_reported
        reserved = reported - timedelta(minutes=2)
        end = reported - timedelta(minutes=1)
        action = plan.actions[0]
        action.desired_state.update({AI_END: end.isoformat(), AI_WINDOW: reserved.isoformat()})
        try:
            assert await async_reserve_end(executor, action, reserved)
            await store.async_save_ownership({**store.data["ownership"], "enphase_profile": "Original profile"})
            await async_finish_ends(executor, reported)
            assert active_ends(store.data["ownership"]) == {"battery": end}
            assert store.data["ownership"]["enphase_profile"] == "Original profile"
            assert not calls
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["import_interval_pending", "shared_room_margin", "zone_temperature_unavailable"])
def test_ai_acquisition_changes_after_automation_pause(tmp_path, monkeypatch, reason) -> None:
    from custom_components.ha_energy_planner import zone_control

    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        try:
            calls = _devices(hass)
            store = PlannerStore(hass, "tariff")
            executor = _executor(hass, store)
            executor.entry_data[CONF_AMBER_IMPORT_PRICE] = "sensor.price"
            _arm(store, executor)
            plan, context = _hvac_with_load_forecast()
            now = dt_util.utcnow()
            expiry = now + timedelta(seconds=1)
            hass.states.async_set("sensor.price", "0.1", {
                "start_time": (expiry - timedelta(minutes=30)).isoformat(), "end_time": expiry.isoformat(),
            })
            action = plan.actions[0]
            action.desired_state.update({
                AI_END: (now + timedelta(minutes=35)).isoformat(), AI_WINDOW: now.isoformat(),
                "suppress_automations": True,
            })
            context.current_hvac_temperature_c = 22
            expires = reason == "import_interval_pending"
            monkeypatch.setattr(dt_util, "utcnow", lambda: expiry if expires and calls else now)
            if not expires:
                action.desired_state.update({AI_ESTIMATED_PRECONDITIONING: True, "projected_hvac_load_kw": 2,
                                             "hvac_mode": "cool", "target_temperature": 19})
                executor.entry_data["hvac_zone_mappings"] = {"switch.bed": {"temperature": "sensor.bed"}}
                _arm(store, executor)

                def read_rooms(*args):
                    value = 21.9 if reason == "shared_room_margin" else None
                    return replace(context, climate_inputs={"zones": {"switch.bed": {
                        "temperature_entity": "sensor.bed", "temperature": value if calls else 22.1,
                        "low": 21, "high": 22,
                    }}})

                monkeypatch.setattr(zone_control, "_live_context", read_rooms)
            await executor.async_evaluate(plan, context, plan_is_current=lambda: True)
            assert store.data["execution_audit"][-1]["reason"] == reason
            assert [(domain, service) for domain, service, _ in calls] == [
                ("automation", "turn_off"), ("automation", "turn_on"),
            ]
            assert hass.states.get("climate.home").attributes["temperature"] == 20
            await async_finish_ends(executor, expiry, context)
            assert not active_ends(store.data["ownership"])
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())
