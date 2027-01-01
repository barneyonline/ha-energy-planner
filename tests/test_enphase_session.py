"""Enphase session current, startup headroom and independent meter evidence."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import Context, State
from homeassistant.util import dt as dt_util
from test_ev_modes import DATA, MAPPING, context, store
from test_executor import FakeStore

from custom_components.ha_energy_planner import enphase_charger as native
from custom_components.ha_energy_planner.const import DEFAULT_OPTIONS
from custom_components.ha_energy_planner.ev_adapter import EVChargerAdapter
from custom_components.ha_energy_planner.ev_modes import GREEN, mode_action
from custom_components.ha_energy_planner.executor import Executor

TRACE = json.loads((Path(__file__).parent / "fixtures/enphase_charger/session_current.json").read_text())
OPTIONS = dict(
    DEFAULT_OPTIONS,
    ev_voltage=230,
    ev_phases=1,
    ev_limit_min=6,
    ev_limit_max=18,
    ev_charge_rate_kw=4.14,
    grid_import_limit_kw=10,
)


class Session:
    """Simulate independent slider, reported session current and physical power."""

    def __init__(self):
        self.now = datetime(2027, 1, 1, 3, 31, 15, tzinfo=UTC)
        self.values = {}
        self.hass = SimpleNamespace(
            states=SimpleNamespace(get=self.values.get),
            data={},
            services=SimpleNamespace(async_call=AsyncMock(side_effect=self.call)),
        )
        self.adapter = EVChargerAdapter(
            self.hass,
            DATA,
            power_options=OPTIONS,
            power_limit_context=Context(),
            start_guard=lambda: True,
            confirmation_timeout_seconds=2,
        )
        self.adapter.reserve_correction = AsyncMock(return_value=True)
        self.set("ev_power_limit_entity", TRACE["requested"], TRACE["number"])
        self.set("ev_connected_entity", "on")
        self.set("ev_charger_entity", "off")
        self.set("ev_charging_entity", "off")
        self.set("update_status", "idle")
        self.amps(32)
        self.power(0)
        self.calls = []
        self.result = "success"
        self.elapsed = 0
        self.action = mode_action(context(surplus=4.14), OPTIONS, GREEN)
        self.limit = self.action.desired_state["power_limit"]
        self.action.desired_state["charge_lease_until"] = (self.now + timedelta(minutes=10)).isoformat()

    def set(self, key, value, attrs=None):
        entity = MAPPING[key]
        self.values[entity] = State(
            entity, str(value), attrs or {}, last_reported=self.now, last_changed=self.now, last_updated=self.now
        )

    def amps(self, value):
        self.set("session_amps", value, {"unit_of_measurement": "A"})

    def power(self, watts):
        self.set("ev_power_entity", watts, {"unit_of_measurement": "W", "sampled_at_utc": self.now.isoformat()})

    async def call(self, domain, service, data, **kwargs):
        self.calls.append((domain, service, data))
        self.elapsed = 0
        if service == "turn_off":
            self.stop_time = self.now
            self.set("ev_charger_entity", "off")
            self.set("ev_charging_entity", "off")
            self.set("update_status", "idle")
            self.power(0)
        else:
            self.set("update_status", "pending")
            if service == "turn_on":
                self.set("ev_charger_entity", "on")
            if service == "set_value" and self.result == "cancel":
                raise asyncio.CancelledError

    async def tick(self, delay):
        self.now += timedelta(seconds=delay)
        self.elapsed += delay
        service = self.calls[-1][1]
        if service == "turn_on" and self.elapsed >= TRACE["start_pending_seconds"]:
            self.set("ev_charging_entity", "on")
            self.power(TRACE["initial_watts"])
            self.amps(
                {"lower": 10, "match": 18, "over": 18, "unknown": "unknown"}.get(self.result, TRACE["session_amps"])
            )
            if self.result == "over":
                self.power(TRACE["full_watts"])
            if self.result != "stuck" and (self.result != "pending" or self.elapsed >= 71):
                self.set("update_status", "idle")
        if service == "set_value" and self.elapsed >= TRACE["adjust_pending_seconds"]:
            self.set("update_status", "idle")
            if self.result != "ignored":
                self.amps(self.limit["value"])
            self.power(TRACE["manual_watts"])


@pytest.fixture
def session(monkeypatch):
    env = Session()
    monkeypatch.setattr(native, "charger_entities", lambda *args: MAPPING)
    monkeypatch.setattr(dt_util, "utcnow", lambda: env.now)
    monkeypatch.setattr(asyncio, "sleep", env.tick)
    return env


@pytest.mark.parametrize("case", ["success", "pending", "match", "lower", "over", "ignored", "unknown", "budget"])
def test_session_start(session, case):
    env = session
    env.result = case
    env.adapter.reserve_correction.return_value = case != "budget"
    assert env.limit["value"] == 18
    result = asyncio.run(env.adapter.async_execute(env.action))
    assert env.calls[0] == ("switch", "turn_on", {"entity_id": "switch.charger"})
    if case in {"success", "pending", "ignored"}:
        assert env.calls[1] == ("number", "set_value", {"entity_id": "number.amps", "value": 18})
        assert result.power_limit_written
    if case in {"success", "pending", "match"}:
        assert result.applied
        assert len(env.calls) == (1 if case == "match" else 2)
    else:
        assert not result.applied
        # Only after a confirmed stop may the adapter restore the pre-start number.
        commands = ["turn_on"] + (["set_value"] if case == "ignored" else []) + ["turn_off", "set_value"]
        assert [call[1] for call in env.calls] == commands
        assert env.calls[-1][2] == {"entity_id": "number.amps", "value": 18}


def test_session_cancel(session):
    session.result = "cancel"
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(session.adapter.async_execute(session.action))
    assert [call[1] for call in session.calls] == ["turn_on", "set_value"]


def test_session_headroom_and_late_excess(session):
    executor = Executor(FakeStore(), hass=session.hass, entry_id="ev", entry_data=DATA, options=dict(OPTIONS))
    ctx = context()
    assert executor._ev_handover_kw(session.action) == pytest.approx(7.36)
    executor.options["grid_import_limit_kw"] = 5
    ctx.slots[0].pv_forecast_kw = 0
    reason, _ = executor._reserve_ev_grid_capacity(session.action, ctx, session.now)
    assert reason == "multi_ev_grid_import_limit_exceeded"
    session.adapter.session = MAPPING
    executor._record_meter_start(session.adapter, ctx, {}, session.action)
    assert executor._session_limit_failed(session.now)
    session.amps(18)
    assert not executor._session_limit_failed(session.now)
    session.power(TRACE["full_watts"])
    assert executor._session_limit_failed(session.now)
    session.values.pop("number.amps")
    assert executor._ev_handover_kw(session.action) == float("inf")


def test_green_gap_preserves_only_existing_charge():
    ctx = context(power_capability=None, startup_meter_gap=True)
    ctx.ev_charging = True
    desired = mode_action(ctx, OPTIONS, GREEN).desired_state
    assert desired["preserve_current"] and "power_limit" not in desired
    ctx.ev_charging = False
    assert not mode_action(ctx, OPTIONS, GREEN).desired_state["preserve_current"]


@pytest.mark.parametrize("case", ["budget", "allowed"])
def test_green_correction_uses_adjustment_ledger(session, monkeypatch, case):
    from custom_components.ha_energy_planner import executor as mod

    saved = store()
    executor = Executor(
        saved, hass=session.hass, entry_id="ev", entry_data=DATA, options=dict(OPTIONS, green_daily_adjustments=1)
    )
    if case == "budget":
        saved.data["ev_green_runtime"] = {"changes": [session.now.isoformat()]}
    monkeypatch.setattr(mod, "acquire_manual", AsyncMock(return_value=lambda: True))
    monkeypatch.setattr(dt_util, "utcnow", lambda: session.now)
    ctx = context()
    for i, slot in enumerate(ctx.slots):
        slot.valid_at = session.now + timedelta(minutes=5 * i)
    assert executor._reserve_ev_grid_capacity(session.action, ctx, session.now)[0] is None
    result = asyncio.run(executor._async_dispatch_ev(session.adapter, session.action, lambda: True, ctx))
    assert result.applied == (case == "allowed")
    assert len(saved.data["ev_green_runtime"]["changes"]) == 1
    assert session.calls[1][1] == ("turn_off" if case == "budget" else "set_value")


def test_no_session_sensor_blocks_start(session, monkeypatch):
    mapping = dict(MAPPING)
    mapping.pop("session_amps")
    monkeypatch.setattr(native, "charger_entities", lambda *_: mapping)
    result = asyncio.run(session.adapter.async_execute(session.action))
    assert result.reason == "ev_power_control_unavailable"
    assert not session.calls


@pytest.mark.parametrize("case", ["unsafe", "restored", "pending", "missing", "failed", "bad_unit"])
def test_untrusted_current(session, case):
    if case == "missing":
        session.values.pop(MAPPING["session_amps"])
    elif case in {"pending", "failed"}:
        session.set("update_status", case)
    else:
        session.set(
            "session_amps",
            18,
            {
                "unit_of_measurement": "W" if case == "bad_unit" else "A",
                "safe_limit_active": case == "unsafe",
                "restored": case == "restored",
            },
        )
    assert native.session_amps(session.hass, MAPPING) is None


def test_pending_receipt_never_extends_lease(session):
    session.result = "pending"
    session.action.desired_state["charge_lease_until"] = (session.now + timedelta(seconds=70)).isoformat()
    result = asyncio.run(session.adapter.async_execute(session.action))
    assert not result.applied and session.calls[1][1] == "turn_off"


def test_impossible_session_draw_cannot_trigger_rewrite(session):
    session.adapter.session = MAPPING
    session.set("ev_charging_entity", "on")
    session.power(9000)
    assert asyncio.run(session.adapter._async_verify_session(session.limit, None)) == (False, False)
    assert not session.calls


def test_late_session_excess_overrides_meter_grace(session):
    executor = Executor(FakeStore(), hass=session.hass, entry_id="ev", entry_data=DATA, options=dict(OPTIONS))
    ctx = context()
    ctx.ev_charging = True
    ctx.input_issues.append("ev_power_feedback_unavailable")
    executor.store.data["ownership"] = {"ev_smart_charging_state": {"ev_charger_entity": "off"}}
    executor._ev_meter_start = session.now
    executor.ev_meter_deadline_callback = lambda _: None
    session.adapter.session = MAPPING
    executor._record_meter_start(session.adapter, ctx, {}, session.action)
    session.amps(18)
    session.values.pop(DATA["ev_power_entity"])
    plan = SimpleNamespace(plan_id="startup", created_at=session.now, interval_minutes=5, input_issues=[])
    assert executor._owned_ev_safety_stop(plan, ctx) is None
    session.amps(32)
    stop = executor._owned_ev_safety_stop(plan, ctx)
    assert stop and stop.desired_state["ev_safety_stop"]


def test_session_capacity_requires_positive_power_and_independent_current(session):
    executor = Executor(FakeStore(), hass=session.hass, entry_id="ev", entry_data=DATA, options=dict(OPTIONS))
    ctx = context()
    assert executor._reserve_ev_grid_capacity(session.action, ctx, session.now)[0] is None
    reservation = executor._ev_grid_reservations()["ev"]
    reservation["pending_power_limit"] = {**session.limit, "version": 1, "at": session.now.isoformat()}
    session.amps(18)
    executor.sync_ev_grid_reservation()
    assert reservation["load_kw"] == pytest.approx(7.36)
    session.now += timedelta(seconds=1)
    session.amps(32)
    session.power(2318)
    executor.sync_ev_grid_reservation()
    assert reservation["load_kw"] == pytest.approx(7.36)
    session.now += timedelta(seconds=1)
    session.amps(18)
    session.power(4000)
    executor.sync_ev_grid_reservation()
    assert reservation["load_kw"] == pytest.approx(4.14)


def test_pending_start_and_session_share_one_deadline(session):
    session.result = "stuck"
    started = session.now
    result = asyncio.run(session.adapter.async_execute(session.action))
    assert not result.applied
    assert session.stop_time == started + timedelta(seconds=90)
    assert [row[1] for row in session.calls[:2]] == ["turn_on", "turn_off"]


def test_manual_takeover_without_session_mapping_retains_live_capacity(session, monkeypatch):
    # The existing Manual handover check also covers an unmapped limit.
    session.set("mode_sensor", "SMART_CHARGING")
    mapping = dict(MAPPING)
    mapping.pop("ev_power_limit_entity")
    monkeypatch.setattr(native, "charger_entities", lambda *_: mapping)
    executor = Executor(FakeStore(), hass=session.hass, entry_id="ev", entry_data=DATA, options=dict(OPTIONS))
    assert executor._ev_handover_kw(session.action) == pytest.approx(4.14)
    session.values.pop("number.amps")
    assert executor._ev_handover_kw(session.action) == float("inf")


@pytest.fixture
def running_session(session):
    from dataclasses import replace

    executor = Executor(
        FakeStore(), hass=session.hass, entry_id="ev", entry_data=DATA, options=dict(OPTIONS, ev_control_enabled=True)
    )
    executor.store.data["ownership"] = {"ev_smart_charging_state": {"ev_charger_entity": "off"}}
    ctx = context(external_hold=True, green_hold_until=(session.now + timedelta(hours=1)).isoformat())
    ctx.ev_charging = True
    ctx.ev_evidence["power_capability"] = replace(ctx.ev_evidence["power_capability"], current=18)
    session.set("ev_charger_entity", "on")
    session.set("ev_charging_entity", "on")
    session.set("mode_sensor", "IMMEDIATE")
    session.amps(18)
    session.power(4000)
    session.action.desired_state.update(charging_observed=True, observed_amps=18, enphase_restart=False)
    return executor, ctx


@pytest.mark.parametrize(
    "case", ["valid", "expired", "overload", "mismatch", "pending", "missing", "excess", "unreserved", "unconfirmed"]
)
def test_manual_session_limit(session, running_session, case, monkeypatch):
    executor, ctx = running_session
    executor._session_limit = (MAPPING, 10, 2.3)
    reservations = executor._ev_grid_reservations()
    reservations["ev"] = {"load_kw": 2.3, "limit_kw": 10.0}
    if case == "expired":
        ctx.ev_evidence["green_hold_until"] = session.now.isoformat()
    if case == "overload":
        reservations["other"] = {"load_kw": 8, "limit_kw": 10.0}
    if case == "mismatch":
        session.amps(17)
    if case == "pending":
        session.set("update_status", "pending")
    if case == "missing":
        session.power(0)
    if case == "excess":
        session.power(5000)
    if case == "unreserved":
        reservations.clear()
    if case == "unconfirmed":
        monkeypatch.setattr(executor, "sync_ev_grid_reservation", lambda: False)
    plan = SimpleNamespace(plan_id="manual", created_at=session.now, interval_minutes=5, input_issues=[])
    stop = executor._owned_ev_safety_stop(plan, ctx)
    if case == "valid":
        assert stop is None
        assert executor._session_limit[1:] == pytest.approx((18, 4.14))
        assert reservations["ev"]["load_kw"] >= 4.14
        session.power(5000)
        assert executor._owned_ev_safety_stop(plan, ctx) is not None
    else:
        assert stop and stop.desired_state["ev_safety_stop"]
        assert executor._session_limit[1] == 10


@pytest.mark.parametrize("case", ["same", "restart", "idle", "adjust", "missing", "pending", "mode", "limit"])
def test_running_session_reservation(session, running_session, case):
    executor, ctx = running_session
    executor.options["grid_import_limit_kw"] = 5.5
    ctx.slots[0].valid_at = session.now
    ctx.slots = ctx.slots[:1]
    ctx.slots[0].pv_forecast_kw = 0
    if case == "restart":
        session.action.desired_state["enphase_restart"] = True
    if case == "idle":
        session.set("ev_charging_entity", "off")
    if case == "adjust":
        session.action.desired_state["power_limit"]["value"] = 16
    if case == "missing":
        session.power(0)
    if case == "pending":
        session.set("update_status", "pending")
    if case == "mode":
        session.set("mode_sensor", "GREEN")
    if case == "limit":
        executor.options["ev_charge_rate_kw"] = 3
    reason, _ = executor._reserve_ev_grid_capacity(session.action, ctx, session.now)
    if case == "same":
        assert reason is None
        assert executor._ev_grid_reservations()["ev"]["load_kw"] == pytest.approx(4.14)
        assert executor._ev_start_headroom_available(session.action, ctx)
        session.set("ev_charging_entity", "off")
        assert not executor._ev_start_headroom_available(session.action, ctx)
    else:
        assert reason == "multi_ev_grid_import_limit_exceeded"


def test_session_proof_requires_live_matching_charger(session, running_session):
    executor, _ = running_session
    assert not executor._confirmed_running_kw(dict(MAPPING, ev_power_entity="sensor.other"), 18, session.now)
    executor.hass = None
    assert not executor._confirmed_running_kw(MAPPING, 18, session.now)
