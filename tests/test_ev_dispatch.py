"""Current tariff, allocation and stop authority at deterministic EV dispatch."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.util import dt as dt_util
from test_ev_optimization import number
from test_executor import FakeHass, FakeStore, _arm_store

from custom_components.ha_energy_planner.const import DEFAULT_OPTIONS
from custom_components.ha_energy_planner.ev_policy import power_capability
from custom_components.ha_energy_planner.executor import Executor
from custom_components.ha_energy_planner.models import (
    DecisionContext,
    DecisionSlot,
    InputHealth,
    OccupancyState,
    Override,
)
from custom_components.ha_energy_planner.planner import DryRunPlanner

NOW = datetime(2026, 9, 13, tzinfo=UTC)
CHARGER = "input_boolean.ev"


def _ev_plan(options, context):
    plan = DryRunPlanner(options).create_plan(context)
    return replace(plan, actions=[a for a in plan.actions if a.asset == "ev"])


def dispatch_setup(prices, *, owned=False, start=NOW, target=50, **settings):
    options = {
        **DEFAULT_OPTIONS, "planner_enabled": True, "dry_run": False, "ev_control_enabled": True,
        "ev_charge_rate_kw": 6, "ev_soc_per_kwh": 10, "ev_readiness_buffer_minutes": 0,
        "ev_charging_strategy": "continuous", "ev_price_limit_enabled": True, "ev_max_import_price": 0.2,
        "ev_confirmation_retries": 0, "ev_confirmation_timeout_seconds": 0, **settings,
    }
    slots = [
        DecisionSlot(max(start, NOW + timedelta(minutes=5*i)), price, 0.05, 0, 1,
                     end_at=NOW + timedelta(minutes=5*(i+1)))
        for i, price in enumerate(prices)
    ]
    context = DecisionContext(
        start, "test", slots, 50, 40, OccupancyState.OCCUPIED, InputHealth.HEALTHY,
        ev_connected=True, ev_charging=owned, ev_target_soc_percent=target, ev_ready_by="00:20",
    )
    plan = _ev_plan(options, context)
    assert plan.next_action.desired_state["charging_required_now"]
    store = FakeStore()
    if owned:
        store.data["ownership"] = {"ev_smart_charging_state": {"ev_charger_entity": "off"}}
    hass = FakeHass({"binary_sensor.connected": "on", CHARGER: "on" if owned else "off"})
    hass.data = {}
    executor = Executor(
        store, hass=hass, entry_id="ev", options=options,
        entry_data={"ev_connected_entity": "binary_sensor.connected", "ev_charger_entity": CHARGER},
    )
    _arm_store(store, executor)
    deadlines = []
    executor.ev_allocation_deadline_callback = deadlines.append
    executor.current_ev_allocation_deadline = lambda: deadlines[-1] if deadlines else None
    return executor, context, plan, deadlines


@pytest.mark.parametrize("offset", [-1, 0, 1])
@pytest.mark.parametrize("target", [40.5, 41, 45])
def test_ev_start_expires_at_first_price_boundary_or_completion(monkeypatch, offset, target):
    start = NOW + timedelta(minutes=4)
    executor, context, plan, deadlines = dispatch_setup(
        [0.1, 0.8, 0.8, 0.8], start=start, target=target, planning_interval_minutes=15,
    )
    end = start + timedelta(seconds=30 if target == 40.5 else 60)
    assert plan.next_action.execute_not_after == end
    monkeypatch.setattr(dt_util, "utcnow", lambda: end + timedelta(seconds=offset))
    asyncio.run(executor.async_evaluate(plan, context, plan_is_current=lambda: True))
    assert executor.hass.states.values[CHARGER] == ("on" if offset < 0 else "off")
    if offset < 0:
        assert deadlines == [end]


def test_stalled_delivery_within_soc_tolerance_does_not_allocate_a_zero_length_run():
    executor, context, _, _ = dispatch_setup([0.1] * 4, owned=True, target=50)
    context.current_ev_soc_percent = 49.9999995
    context.ev_evidence["delivery_status"] = "stalled"
    action = _ev_plan(executor.options, context).next_action
    assert not action.desired_state["charging_required_now"]
    assert "allocation_run_end" not in action.desired_state


@pytest.mark.parametrize("invalid_end", ["invalid", None, NOW.isoformat()])
def test_malformed_or_elapsed_run_end_cannot_authorise_a_start(monkeypatch, invalid_end):
    executor, context, plan, deadlines = dispatch_setup([0.1, 0.8, 0.8, 0.8], target=45)
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)
    plan.next_action.desired_state["allocation_run_end"] = invalid_end
    asyncio.run(executor.async_evaluate(plan, context))
    assert executor.hass.states.values[CHARGER] == "off"
    assert not deadlines


@pytest.mark.parametrize("when", ["before", "expired", "during_save"])
def test_legacy_manual_start_respects_price_interval(monkeypatch, when):
    start = NOW + timedelta(minutes=4)
    end = NOW + timedelta(minutes=5)
    executor, context, _, deadlines = dispatch_setup(
        [0.1, 0.8, 0.8, 0.8], start=start, target=45, planning_interval_minutes=15,
    )
    clock = [end + timedelta(seconds=1) if when == "expired" else start]
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])
    if when == "during_save":
        async def delayed_flush():
            clock[0] = end

        monkeypatch.setattr(executor.store, "async_flush", delayed_flush)
    result = asyncio.run(executor.async_manual_ev_charging(True, context))
    assert result.applied == (when == "before")
    assert executor.hass.states.values[CHARGER] == ("on" if when == "before" else "off")
    assert deadlines == ([end] if when == "before" else [])
    context.active_overrides = [Override("manual_ev_charging", "button", start + timedelta(hours=1), "manual_start")]
    action = _ev_plan(executor.options, context).next_action
    assert action.desired_state["allocation_run_end"] == end.isoformat()


@pytest.fixture
def underfunded_renewal(monkeypatch):
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)
    return dispatch_setup(
        [0.21] * 4, owned=True, ev_price_policy="departure_priority",
        ev_emergency_price=0.6, ev_emergency_budget=0.01,
    )


@pytest.mark.parametrize("fail_stop", [False, True])
def test_owned_renewal_without_budget_for_stop_latency_stops(monkeypatch, underfunded_renewal, fail_stop):
    executor, context, plan, deadlines = underfunded_renewal
    if fail_stop:
        call = executor.hass.services.async_call

        async def reject_stop(domain, service, data, **kwargs):
            if service == "turn_off":
                raise RuntimeError("charger unreachable")
            return await call(domain, service, data, **kwargs)

        monkeypatch.setattr(executor.hass.services, "async_call", reject_stop)
    asyncio.run(executor.async_evaluate(plan, context, plan_is_current=lambda: True))
    assert executor.store.data["outcomes"][-1].desired_state["ev_safety_stop"]
    assert executor.hass.states.values[CHARGER] == ("on" if fail_stop else "off")
    assert bool(executor.store.data["ownership"].get("ev_smart_charging_state")) is fail_stop
    if not fail_stop:
        assert deadlines == [None]


def test_expired_safety_stop_backoff_cannot_block_a_queued_stop(monkeypatch, underfunded_renewal):
    executor, context, plan, _ = underfunded_renewal
    expiry = NOW + timedelta(seconds=5)
    executor.store.data["control_pause"] = {
        "active": True, "assets": ["ev"], "until": expiry, "safety_stop_failure": True,
    }
    assert executor._owned_ev_safety_stop(plan, context) is None
    monkeypatch.setattr(dt_util, "utcnow", lambda: expiry)
    asyncio.run(executor.async_evaluate(plan, context))
    assert executor.hass.states.values[CHARGER] == "off"
    assert executor.store.data["outcomes"][-1].desired_state["ev_safety_stop"]


def test_charge_now_expiring_between_plan_and_dispatch_cannot_suppress_price_stop(monkeypatch, underfunded_renewal):
    executor, context, _, deadlines = underfunded_renewal
    expiry = NOW + timedelta(seconds=5)
    context.active_overrides = [Override("manual_ev_charging", "button", expiry, "charge_now")]
    plan = _ev_plan(executor.options, context)
    monkeypatch.setattr(dt_util, "utcnow", lambda: expiry)
    asyncio.run(executor.async_evaluate(plan, context))
    assert executor.hass.states.values[CHARGER] == "off"
    assert executor.store.data["outcomes"][-1].desired_state["ev_safety_stop"]
    assert deadlines == [None]


def test_rejected_renewal_preserves_funded_manual_start(monkeypatch):
    executor, context, _, deadlines = dispatch_setup(
        [0.21] * 4, target=60, ev_price_policy="departure_priority",
        ev_emergency_price=0.6, ev_emergency_budget=1,
    )
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)
    assert asyncio.run(executor.async_manual_ev_charging(True, context)).applied
    assert deadlines == [NOW + timedelta(minutes=5)]
    context.active_overrides = [Override("manual_ev_charging", "button", NOW + timedelta(hours=1), "manual_start")]
    context.ev_charging = True
    plan = _ev_plan(executor.options, context)
    executor.store.data["control_pause"] = {"active": True, "assets": ["ev"]}
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW + timedelta(seconds=2))
    asyncio.run(executor.async_evaluate(plan, context))
    assert executor.hass.states.values[CHARGER] == "on"
    assert deadlines == [NOW + timedelta(minutes=5)]


def test_refused_renewal_keeps_prior_paid_lease(underfunded_renewal):
    executor, context, plan, deadlines = underfunded_renewal
    prior = NOW + timedelta(seconds=10)
    deadlines.append(prior)
    executor.store.data["ev_telemetry"] = {
        "command_exposure": {"at": NOW.isoformat(), "cost_per_hour": 2.4}, "lease_until": prior.isoformat(),
    }
    asyncio.run(executor.async_evaluate(plan, context, plan_is_current=lambda: True))
    assert executor.store.data["outcomes"][-1].reason == "ev_emergency_budget_insufficient_for_confirmation"
    assert deadlines == [prior]
    assert executor.hass.states.values[CHARGER] == "on"


def test_current_normal_tariff_allows_owned_continuation(monkeypatch):
    executor, context, plan, deadlines = dispatch_setup([0.1] * 4, owned=True)
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)
    assert executor._owned_ev_safety_stop(plan, context) is None
    assert not deadlines


def test_no_slots_never_grant_a_start():
    executor, context, _, _ = dispatch_setup([0.1] * 4, owned=True)
    context.slots.clear()
    action = _ev_plan(executor.options, context).next_action
    assert not action.desired_state["charging_required_now"]


@pytest.mark.parametrize("plan_guard", [None, lambda: True])
@pytest.mark.parametrize(("owned", "next_price"), [(False, 0.8), (True, 0.8), (True, 0.21)])
def test_expiry_while_flushing_ownership_prevents_start(monkeypatch, plan_guard, owned, next_price):
    executor, context, plan, deadlines = dispatch_setup(
        [0.1] + [next_price] * 3, start=NOW + timedelta(minutes=4), target=45, planning_interval_minutes=15,
        owned=owned, ev_price_policy="departure_priority", ev_emergency_price=0.6, ev_emergency_budget=0.01,
    )
    clock = [context.created_at]
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])
    flush = executor.store.async_flush

    async def delayed_flush():
        await flush()
        clock[0] = NOW + timedelta(minutes=5)

    monkeypatch.setattr(executor.store, "async_flush", delayed_flush)
    asyncio.run(executor.async_evaluate(plan, context, plan_is_current=plan_guard))
    outcomes = executor.store.data["outcomes"]
    assert outcomes[0].reason == "action_outside_execution_window"
    if owned:
        assert outcomes[-1].desired_state["ev_safety_stop"]
    assert executor.hass.states.values[CHARGER] == "off"
    assert not executor.store.data["ownership"]
    assert not executor.store.data["ev_grid_reservation"]["active"]
    assert deadlines == ([None] if owned else [])


@pytest.mark.parametrize(("prices", "minutes"), [([0.1, 0.8, 0.1, 0.1], 5), ([0.1] * 4, 10)])
def test_paid_run_stops_at_split_without_interrupting_adjacent_slots(prices, minutes):
    _, _, plan, _ = dispatch_setup(
        prices, owned=True, target=50, ev_charging_strategy="split",
        ev_low_price_charging_enabled=True, ev_low_price_threshold=0.15,
    )
    assert plan.next_action.desired_state["allocation_run_end"] == (NOW + timedelta(minutes=minutes)).isoformat()


@pytest.mark.parametrize("ordinary_slots", [1, 2, 3])
def test_ordinary_lease_ends_before_unfunded_premium_allocation(monkeypatch, ordinary_slots):
    executor, context, plan, deadlines = dispatch_setup(
        [0.1] + [0.20] * (ordinary_slots - 1) + [0.21] * (4 - ordinary_slots), target=55,
        ev_price_policy="departure_priority", ev_emergency_price=0.6, ev_emergency_budget=1,
    )
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)
    asyncio.run(executor.async_evaluate(plan, context, plan_is_current=lambda: True))
    assert executor.hass.states.values[CHARGER] == "on"
    assert deadlines == [NOW + timedelta(minutes=5 * ordinary_slots)]


def _outage_plan(executor, context):
    context.ev_evidence.update(load_fallback={"fallback_applied": True, "fallback_remaining_seconds": 21600},
                               commanded_kw=6.0)
    for slot in context.slots:
        slot.baseline_load_forecast_upper_kw = 1
    return _ev_plan(executor.options, context)


@pytest.mark.parametrize("owned", [True, False])
def test_fallback_does_not_extend_an_ordinary_lease(monkeypatch, owned):
    executor, context, _, deadlines = dispatch_setup([0.1, 0.8, 0.8, 0.8], owned=owned, target=55)
    plan = _outage_plan(executor, context)
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)
    asyncio.run(executor.async_evaluate(plan, context, plan_is_current=lambda: True))
    assert executor.hass.states.values[CHARGER] == "on"
    assert deadlines == [NOW + timedelta(minutes=5)]


def test_outage_cannot_override_a_planned_premium_pause(monkeypatch):
    executor, context, _, deadlines = dispatch_setup(
        [0.1] * 4, owned=True, ev_price_policy="departure_priority", ev_emergency_price=0.6, ev_emergency_budget=1,
    )
    context.slots[0].import_price = 0.50
    plan = _outage_plan(executor, context)
    assert not plan.next_action.desired_state["charging_required_now"]
    assert context.slots[0].projected_ev_load_kw == 0
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)
    asyncio.run(executor.async_evaluate(plan, context, plan_is_current=lambda: True))
    assert executor.hass.states.values[CHARGER] == "off"
    assert deadlines == [None]


def test_outage_continuation_cannot_restart_outside_an_allocation(monkeypatch):
    executor, context, _, _ = dispatch_setup([0.1] * 4, owned=True, ev_charging_strategy="split", target=55)
    context.slots[0].import_price = 0.2
    plan = _outage_plan(executor, context)
    assert plan.next_action.desired_state["charging_required_now"]
    assert plan.next_action.desired_state["allocated_slots"][0]["valid_at"] != NOW.isoformat()
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)
    executor.hass.states.values[CHARGER] = "off"
    asyncio.run(executor.async_evaluate(plan, context, plan_is_current=lambda: True))
    assert executor.hass.states.values[CHARGER] == "off"
    assert executor.store.data["outcomes"][-1].reason == "ev_continuation_requires_start_comparison"


def test_charging_run_ends_before_a_lower_setpoint():
    executor, context, _, _ = dispatch_setup([0.01, 0.15, 0.18, 0.20], target=47, grid_import_limit_kw=10)
    context.ev_evidence["power_capability"] = power_capability(number(), {"ev_limit_min": 1, "ev_limit_max": 6})
    for slot in context.slots[1:]:
        slot.baseline_load_forecast_kw = 7
    desired = _ev_plan(executor.options, context).next_action.desired_state
    assert [slot["physical_power_kw"] for slot in desired["allocated_slots"]] == [6, 3]
    assert desired["allocation_run_end"] == (NOW + timedelta(minutes=5)).isoformat()


def test_preconditioning_without_allocation_cannot_extend_price_authority():
    executor, context, _, _ = dispatch_setup([0.1, 0.8, 0.8, 0.8], target=45, ev_keep_charger_on=True)
    context.current_ev_soc_percent = 45
    desired = _ev_plan(executor.options, context).next_action.desired_state
    assert desired["charging_reason"] == "ev_keep_charger_on_for_preconditioning"
    assert desired["allocation_run_end"] == (NOW + timedelta(minutes=5)).isoformat()


@pytest.mark.parametrize("gate", ["pause", "superseded", "superseded_after_save", "accepted", "no_renewal"])
def test_premium_continuation_requires_installed_lease(monkeypatch, gate):
    executor, context, plan, deadlines = dispatch_setup(
        [0.21] * 4, owned=True, ev_price_policy="departure_priority",
        ev_emergency_price=0.6, ev_emergency_budget=1,
    )
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)
    if gate == "pause":
        executor.store.data["control_pause"] = {"active": True, "assets": ["ev"], "reason": "maintenance"}
    if gate == "no_renewal":
        plan.actions.clear()

    def current():
        if gate == "superseded_after_save":
            return "lease_until" not in executor.store.data.get("ev_telemetry", {})
        return gate != "superseded"

    asyncio.run(executor.async_evaluate(plan, context, plan_is_current=current))
    if gate == "accepted":
        assert deadlines[-1] > NOW
        assert executor.store.data["ev_telemetry"]["lease_until"] == deadlines[-1].isoformat()
        assert executor.hass.states.values[CHARGER] == "on"
    else:
        assert executor.store.data["outcomes"][-1].desired_state["ev_safety_stop"]
        assert executor.hass.states.values[CHARGER] == "off"
        assert deadlines[-1] is None


def test_stop_queued_while_saving_automatic_start(monkeypatch):
    executor, context, plan, _ = dispatch_setup([0.1, 0.8, 0.8, 0.8], target=45)
    monkeypatch.setattr(dt_util, "utcnow", lambda: context.created_at)
    flush = executor.store.async_flush

    async def queue_stop():
        await flush()
        executor.ev_start_blocked = lambda: True

    monkeypatch.setattr(executor.store, "async_flush", queue_stop)
    asyncio.run(executor.async_evaluate(plan, context, plan_is_current=lambda: True))
    assert executor.hass.states.values[CHARGER] == "off"
    assert executor.store.data["outcomes"][0].reason == "ev_start_superseded"
