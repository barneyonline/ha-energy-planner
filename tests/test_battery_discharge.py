"""No real device, network or recurring schedule participates in these tests."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.ha_energy_planner import battery_discharge as bd
from custom_components.ha_energy_planner import sensor, storage
from custom_components.ha_energy_planner.const import (
    CONF_BATTERY_DISCHARGE,
    CONF_BATTERY_SOC,
    CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_ENTITY,
    CONF_ENPHASE_PROFILE,
    DEFAULT_OPTIONS,
)
from custom_components.ha_energy_planner.models import InputHealth, PlannerMode

SITE = "a" * 64
NOW = datetime(2026, 12, 22, 8, 5, tzinfo=UTC)


@pytest.fixture
def rig(monkeypatch):
    monkeypatch.setattr(bd, "evaluate_preflight", lambda *_a, **_kw: SimpleNamespace(
        authorized_areas=["enphase_export_limit"],
    ))
    clock = [NOW]
    monkeypatch.setattr(bd.dt_util, "utcnow", lambda: clock[0])
    monkeypatch.setattr(bd, "monotonic", lambda: (clock[0] - NOW).total_seconds())
    timers = []
    monkeypatch.setattr(bd, "async_call_later", lambda _, delay, cb: timers.append(cb) or Mock())
    disk = SimpleNamespace(async_save=AsyncMock())
    monkeypatch.setattr(storage, "Store", lambda *_args, **_kw: disk)
    store = storage.PlannerStore(None)
    identity = {"config_entry_id": "companion", "unique_id": "site_export_limit",
                "entity_id": "select.limit", "device_id": ""}
    gateway = {"identity": identity, "gateway_identity": SITE, "watts": None}
    monkeypatch.setattr(bd.gateway, "feedback", lambda *_: (gateway, None))
    monkeypatch.setattr(bd.gateway, "target_identity", lambda *_: identity)
    fixture = Path(__file__).parent / "fixtures/battery_export/native_discharge_v1.json"
    replay = json.loads(fixture.read_text())
    sample = replay["idle"].copy()
    provider = SimpleNamespace(protocol=replay["protocol"], async_cancel=AsyncMock(), async_start=AsyncMock())
    provider.snapshot = lambda token: {"command_id": token, "sample_at": clock[0].isoformat(), **sample}
    companion = SimpleNamespace(battery_discharge_runtime=provider)
    monkeypatch.setattr(bd.gateway, "companion_coordinator", lambda *_: companion)
    window = {"start": NOW.isoformat(), "end": (NOW + timedelta(minutes=5)).isoformat(), "feed_in": 1,
              "net_benefit": .3, "confidence": .85, "battery_discharge_kw": 5, "floor_percent": 10,
              "start_soc_percent": 80,
              "dispatch_trials": [{"battery": 4 / 12, "grid": 4 / 12, "benefit": .3}] * 2,
              "import_limit_conflict": False, "battery_to_grid_kwh": 4 / 12}
    advice = {"status": "planned", "timing": "now", "windows": [window], "discharge": window}
    plan = SimpleNamespace(created_at=NOW, plan_id="plan", mode=PlannerMode.ACTIVE_HEALTHY, health=InputHealth.HEALTHY,
                           actions=[], decision_audit={"battery_export": advice})
    owner = SimpleNamespace(
        store=store, hass=None, options={**DEFAULT_OPTIONS, CONF_BATTERY_DISCHARGE: True,
                                       CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED: True},
        entry_data={CONF_ENPHASE_EXPORT_LIMIT_ENTITY: "select.limit", CONF_ENPHASE_PROFILE: "select.profile",
                    CONF_BATTERY_SOC: "sensor.soc"},
        forced_areas=(), pending_areas=(), overrides=[], active_control=True, _export_reconcile_pending=False,
        _tearing_down=False, data=plan, last_update_success=True, _ai_plan_current=lambda _: True,
        battery_tariffs_current=lambda: True, _command_lock=asyncio.Lock(), async_update_listeners=Mock(),
        _async_create_listener_task=asyncio.run,
    )
    return SimpleNamespace(owner=owner, replay=replay, sample=sample, provider=provider, timers=timers, clock=clock,
                           disk=disk, gateway=gateway, window=window, store=store)


def execute(rig):
    asyncio.run(bd.run(rig.owner, rig.owner.data, lambda: True))


def status(rig):
    return bd.presentation(rig.owner)[bd.KEY]["status"]


def test_dispatch_confirm_observe_complete(rig):
    def send(request, guard):
        assert guard()
        assert rig.disk.async_save.call_args.args[0][bd.KEY]["request"] == request
        assert request["end"] == rig.window["end"]
        assert request["floor"] == 10

    rig.provider.async_start.side_effect = send
    execute(rig)
    assert status(rig) == "pending"
    rig.sample.update(status="pending")
    execute(rig)
    rig.sample.update(rig.replay["confirmed"])
    rig.clock[0] += timedelta(seconds=10)
    rig.timers.pop()(None)
    assert status(rig) == "confirmed"
    rig.sample.update(rig.replay["exporting"])
    execute(rig)
    execute(rig)
    assert status(rig) == "observed"
    rig.sample.update(rig.replay["terminal"])
    execute(rig)
    assert status(rig) == "completed"
    execute(rig)
    rig.provider.async_start.assert_awaited_once()
    rig.provider.async_cancel.assert_not_awaited()
    assert len(rig.store.data["action_attempts"]) == 1
    assert [row["status"] for row in rig.store.data[bd.KEY]["history"]] == [
        "requested", "pending", "confirmed", "observed", "completed",
    ]


@pytest.mark.parametrize("key", bd.INTERLOCKS)
def test_missing_interlock(rig, key):
    del rig.sample[key]
    execute(rig)
    rig.provider.async_start.assert_not_awaited()
    assert rig.owner.battery_dispatch_status == "safety_check_failed"


@pytest.mark.parametrize("changes", [
    {"soc": 11}, {"soc": 60}, {"reserve": 20}, {"grid_kw": 1}, {"battery_kw": float("nan")}, {"load_kw": None},
    {"site": "other"}, {"soc_entity": "sensor.other"}, {"sample_at": (NOW - timedelta(minutes=1)).isoformat()},
    {"revision": None}, {"revision": " "}, {"revision": []},
    {"full_kw": 7.68}, {"status": "external"}, {"to_grid_kw": 1},
])
def test_unsafe_measurements(rig, changes):
    rig.sample.update(changes)
    execute(rig)
    rig.provider.async_start.assert_not_awaited()


def test_no_implicit_permission_or_legacy_fallback(rig):
    rig.owner.options[CONF_BATTERY_DISCHARGE] = False
    assert not DEFAULT_OPTIONS[CONF_BATTERY_DISCHARGE]
    assert bd.presentation(rig.owner) == {}
    execute(rig)
    rig.owner.options[CONF_BATTERY_DISCHARGE] = True
    rig.owner.active_control = False
    execute(rig)
    rig.owner.active_control = True
    rig.provider.protocol = "weekly"
    execute(rig)
    assert rig.owner.battery_dispatch_status == "verified_one_shot_unavailable"
    rig.provider.protocol = bd.PROTOCOL
    rig.gateway["watts"] = 3000
    execute(rig)
    rig.gateway["watts"] = None
    rig.window["net_benefit"] = -.2
    execute(rig)
    rig.window["net_benefit"] = .25
    rig.owner.data.decision_audit["battery_export"]["timing"] = "later"
    execute(rig)
    rig.provider.async_start.assert_not_awaited()


@pytest.mark.parametrize("stage", [1, 3])
def test_withdrawal_during_reservation(rig, stage):
    def withdraw(*_):
        if rig.disk.async_save.await_count == stage:
            rig.owner.active_control = False

    rig.disk.async_save.side_effect = withdraw
    execute(rig)
    rig.provider.async_start.assert_not_awaited()
    rig.provider.async_cancel.assert_not_awaited()
    assert not bd.unresolved(rig.owner)
    assert not rig.store.data["command_rate_limits"]
    assert not rig.store.data["action_attempts"]


def test_storage_failure_never_sends(rig):
    rig.disk.async_save.side_effect = OSError
    execute(rig)
    rig.provider.async_start.assert_not_awaited()
    assert bd.KEY not in rig.store.data


def test_lost_reply_restart_late_confirmation_after_disable(rig):
    rig.provider.async_start.side_effect = TimeoutError
    execute(rig)
    assert status(rig) == "requested"
    rig.store.data = storage._normalize_loaded_data(rig.disk.async_save.call_args.args[0])
    token = rig.store.data[bd.KEY]["request"]["command_id"]
    rig.owner.options[CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED] = False
    rig.provider.protocol = None
    execute(rig)
    assert rig.owner.battery_dispatch_status == "waiting_for_original_site"
    rig.provider.protocol = bd.PROTOCOL
    rig.sample["status"] = "confirmed"
    execute(rig)
    rig.provider.async_cancel.assert_awaited_once_with(SITE, token)
    assert status(rig) == "cancelling"
    execute(rig)
    rig.sample["status"] = "cancelled"
    execute(rig)
    assert status(rig) == "cancelled"
    rig.provider.async_start.assert_awaited_once()


@pytest.mark.parametrize("change", [
    {"command_id": "foreign"}, {"site": "other"}, {"status": "pending"}, {"non_recurring": False},
    {"battery_kw": 6, "grid_kw": -5, "to_grid_kw": 5}, {"floor": 0}, {"end": NOW.isoformat()}, {},
])
def test_failed_or_ineffective_export_only_fences_owned_command(rig, change):
    execute(rig)
    token = rig.store.data[bd.KEY]["request"]["command_id"]
    rig.sample.update(status="confirmed", limit=10, non_recurring=True, end=rig.window["end"], floor=10)
    rig.sample.update(change)
    rig.clock[0] += timedelta(seconds=31 if not change or change.get("status") == "pending" else 10)
    execute(rig)
    rig.provider.async_cancel.assert_awaited_once_with(SITE, token)
    rig.sample.update(command_id=token, site=SITE, status="completed")
    execute(rig)
    assert status(rig) == "failed"


def test_withdraw_in_flight_and_cancel_failure(rig):
    def withdraw(*_):
        rig.owner.active_control = False

    rig.provider.async_start.side_effect = withdraw
    rig.provider.async_cancel.side_effect = TimeoutError
    execute(rig)
    assert status(rig) == "cancelling"
    assert rig.owner.battery_dispatch_status == "dispatch_uncertain"
    rig.provider.async_cancel.side_effect = None
    asyncio.run(bd.run(rig.owner))
    assert rig.provider.async_cancel.await_count == 2


def test_revised_forecast_stops_export(rig):
    execute(rig)
    rig.sample["status"] = "pending"
    rig.owner.data.decision_audit.clear()
    execute(rig)
    assert status(rig) == "cancelling"


def test_lower_gateway_trip_applies_even_when_live_net_export_fits(rig):
    rig.gateway["watts"] = 4500
    execute(rig)
    assert status(rig) == "pending"
    assert rig.provider.async_start.await_args.args[0]["limit"] == 4.5
    rig.gateway["watts"] = 4300
    rig.sample.update(status="pending")
    execute(rig)
    assert status(rig) == "cancelling"


def test_gateway_readback_missing_before_reservation(rig, monkeypatch):
    monkeypatch.setattr(bd.gateway, "feedback", lambda *_: ({}, "missing"))
    execute(rig)
    assert rig.owner.battery_dispatch_status == "unverified_gateway"
    rig.provider.async_start.assert_not_awaited()


@pytest.mark.parametrize("change", ["confidence", "tariffs", "reload", "refresh"])
def test_revoke_on_lost_authority_or_evidence(rig, change):
    execute(rig)
    rig.sample.update(status="pending")
    if change == "confidence":
        rig.window["confidence"] = .05
    elif change == "tariffs":
        rig.owner.battery_tariffs_current = lambda: False
    elif change == "reload":
        del rig.owner.battery_command_id
    else:
        rig.owner.last_update_success = False
    execute(rig)
    assert status(rig) == "cancelling"
    rig.provider.async_cancel.assert_awaited_once()


def test_live_load_eliminates_projected_benefit(rig):
    rig.sample.update(load_kw=5.8, battery_kw=4.8)
    execute(rig)
    rig.provider.async_start.assert_not_awaited()


def test_both_forecast_paths_must_clear_live_revenue_adjustment(rig):
    rig.window["net_benefit"] = .067
    rig.window["dispatch_trials"] = [{"battery": 4 / 12, "grid": 4 / 12, "benefit": .067},
                                     {"battery": 5 / 12, "grid": 5 / 12, "benefit": .083}]
    execute(rig)
    rig.provider.async_start.assert_not_awaited()


@pytest.mark.parametrize(("battery", "directional"), [(1.2, .2), (5, .2)])
def test_sustained_underdelivery_is_not_physical_success(rig, battery, directional):
    execute(rig)
    rig.sample.update(status="confirmed", floor=10, end=rig.window["end"], limit=10, non_recurring=True,
                      battery_kw=battery, to_grid_kw=directional, grid_kw=1 - battery)
    rig.clock[0] += timedelta(seconds=10)
    execute(rig)
    assert status(rig) == "confirmed"
    rig.clock[0] += timedelta(seconds=21)
    execute(rig)
    assert status(rig) == "cancelling"


def test_lost_solar_export_cannot_fund_discharge(rig):
    rig.sample.update(solar_kw=2, load_kw=2, battery_kw=0, grid_kw=0)
    rig.window.update(feed_in=.30, net_benefit=.0625, dispatch_trials=[
        {"battery": 5 / 12, "grid": 10 / 12, "benefit": .0625},
    ] * 2)
    execute(rig)
    rig.provider.async_start.assert_not_awaited()


def test_grid_and_battery_shortfall_are_charged_once(rig):
    rig.sample.update(load_kw=3, battery_kw=2)
    assert bd._live_margin(rig.window, rig.sample, NOW) == pytest.approx(.3 - 1 / 12)


@pytest.mark.parametrize(("dispatch", "removable"), [
    ({"status": "pending", "request": {"command_id": "keep"}}, False),
    ({"status": "cancelling"}, False), (None, False),
    ({"status": "completed", "request": None}, False),
    ({"status": "completed", "trade_end": NOW.isoformat(), "request": None}, True),
])
def test_entry_removal_requires_terminal_evidence(rig, dispatch, removable):
    rig.disk.async_load = AsyncMock(return_value={bd.KEY: dispatch})
    rig.disk.async_remove = AsyncMock()
    assert asyncio.run(rig.store.async_remove_if_safe()) is removable
    assert rig.disk.async_remove.await_count == int(removable)


def test_interrupted_promotion_recovers_attempts_with_request(rig):
    now = datetime.now(UTC)
    attempt = {"attempted_at": now.isoformat(), "asset": "enphase", "result": "failed"}
    loaded = storage._normalize_loaded_data({
        "action_attempts": [attempt], bd.KEY: {"status": "requested"},
        "_pending_ev_release_recovery": {"action_attempts": [], bd.KEY: None},
    })
    assert not loaded["action_attempts"]
    assert bd.KEY not in loaded


@pytest.mark.parametrize(("confirm", "observe", "expected"), [
    (21, 21, "cancelling"), (10, 31, "cancelling"), (10, 30, "observed"),
])
def test_first_confirmation_and_observation_have_separate_deadlines(rig, confirm, observe, expected):
    execute(rig)
    rig.clock[0] = NOW + timedelta(seconds=confirm)
    rig.sample.update(rig.replay["confirmed"])
    if confirm < observe:
        execute(rig)
        assert status(rig) == "confirmed"
    rig.clock[0] = NOW + timedelta(seconds=observe)
    rig.sample.update(rig.replay["exporting"])
    execute(rig)
    assert status(rig) == expected
    if expected == "observed":
        rig.clock[0] += timedelta(seconds=10)
        execute(rig)
        assert status(rig) == "observed"


def test_provider_read_latency_and_watchdog_deadline(rig, monkeypatch):
    original = rig.provider.snapshot
    delays = []
    monkeypatch.setattr(bd, "async_call_later", lambda _, delay, cb: delays.append(delay) or Mock())

    def snapshot(token):
        rig.clock[0] += timedelta(microseconds=1)
        return original(token)

    rig.provider.snapshot = snapshot
    execute(rig)
    assert status(rig) == "pending"
    rig.clock[0] = NOW + timedelta(seconds=16)
    rig.owner.battery_check_cancel = None
    rig.sample.update(status="pending")
    execute(rig)
    assert delays == pytest.approx([10, 4])
    rig.sample.update(status="cancelled", sample_at=(NOW - timedelta(seconds=1)).isoformat())
    rig.clock[0] = NOW + timedelta(seconds=10)
    execute(rig)
    assert status(rig) == "cancelling"
    del rig.sample["sample_at"]
    execute(rig)
    assert status(rig) == "cancelled"


@pytest.mark.parametrize("method", ["async_start", "async_cancel", "snapshot"])
def test_partial_provider_cannot_reserve_or_start(rig, method):
    delattr(rig.provider, method)
    execute(rig)
    assert rig.owner.battery_dispatch_status == "verified_one_shot_unavailable"
    assert bd.KEY not in rig.store.data


def test_changed_provider_after_reservation_never_starts(rig):
    def lose_cancel(*_):
        if rig.disk.async_save.await_count == 3:
            rig.provider.async_cancel = None

    rig.disk.async_save.side_effect = lose_cancel
    execute(rig)
    rig.provider.async_start.assert_not_awaited()
    assert not bd.unresolved(rig.owner)
    assert not rig.store.data["action_attempts"]


def test_degraded_provider_can_still_cancel(rig):
    execute(rig)
    del rig.provider.async_start
    execute(rig)
    rig.provider.async_cancel.assert_awaited_once()


def test_longer_profitable_trade_cannot_authorize_shorter_remaining_window(rig):
    rig.window["end"] = (NOW + timedelta(minutes=1)).isoformat()
    rig.window["dispatch_trials"] = [{"battery": 4 / 60, "grid": 4 / 60, "benefit": .06}] * 2
    execute(rig)
    assert status(rig) == "pending"
    rig.clock[0] += timedelta(seconds=5)
    rig.sample.update(status="pending")
    rig.window["end"] = (NOW + timedelta(minutes=4)).isoformat()
    execute(rig)
    assert status(rig) == "cancelling"


@pytest.mark.parametrize("raw", [None, {"status": "pending"}, {"request": {"end": "bad"}}])
def test_corrupt_journal_retained_and_blocks_new_commands(rig, raw):
    loaded = storage._normalize_loaded_data({bd.KEY: raw})
    rig.store.data = storage._normalize_loaded_data(loaded)
    execute(rig)
    assert bd.unresolved(rig.owner)
    assert status(rig) == "unresolved"
    assert rig.store.data[bd.KEY]["retained"] == raw
    rig.provider.async_start.assert_not_awaited()


def test_terminal_record_survives_reload(rig):
    execute(rig)
    rig.sample["status"] = "cancelled"
    execute(rig)
    rig.store.data = storage._normalize_loaded_data(rig.store.data)
    assert not bd.unresolved(rig.owner)
    assert status(rig) == "cancelled"


def test_new_trade_replanned_on_watchdog_settlement(rig):
    rig.owner._schedule_debounced_refresh = Mock()
    execute(rig)
    rig.clock[0] += timedelta(minutes=5)
    rig.sample.update(status="cancelled")
    rig.timers.pop()(None)
    rig.owner._schedule_debounced_refresh.assert_called_once_with(
        "battery_discharge_settled", debounce_seconds=0, force=True,
    )
    rig.provider.async_start.assert_awaited_once()


def test_delayed_start_cannot_prorate_expensive_replacement(rig):
    rig.sample.update(load_kw=1, battery_kw=0)
    rig.window.update(battery_discharge_kw=6, end=(NOW + timedelta(minutes=1)).isoformat(), feed_in=4,
                      dispatch_trials=[{"battery": .1, "grid": .1, "benefit": .0625}] * 2)
    assert bd._live_margin(rig.window, rig.sample, NOW, starting=True) == pytest.approx(.0625)
    assert bd._live_margin(rig.window, rig.sample, NOW + timedelta(seconds=10), starting=True) < 0


def test_sensor_exposes_unresolved_dispatch_after_opt_out(rig):
    execute(rig)
    rig.owner.options[CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED] = False
    execute(rig)
    data = sensor._battery_advice(rig.owner)
    assert "battery_export" not in data
    assert data[bd.KEY]["status"] == "cancelling"
    assert "command_id" not in str(data)


@pytest.mark.parametrize("field", ["site", "command_id", "identity", "end", "status"])
def test_corrupt_command_is_never_forwarded_to_provider(rig, field):
    execute(rig)
    record = rig.store.data[bd.KEY]
    if field == "status":
        record["status"] = "completed"
    else:
        record["request"][field] = "bad"
    rig.store.data = storage._normalize_loaded_data(rig.store.data)
    execute(rig)
    assert status(rig) == "unresolved"
    rig.provider.async_cancel.assert_not_awaited()


def test_final_snapshot_exception_rolls_back_local_reservation(rig):
    def lose_telemetry(*_):
        if rig.disk.async_save.await_count == 3:
            rig.provider.snapshot = Mock(side_effect=OSError)

    rig.disk.async_save.side_effect = lose_telemetry
    execute(rig)
    assert not bd.unresolved(rig.owner)
    rig.provider.async_start.assert_not_awaited()
    rig.provider.async_cancel.assert_not_awaited()


def test_recovered_history_is_bounded_and_allowlisted(rig):
    execute(rig)
    raw = rig.store.data[bd.KEY]
    event = raw["history"][0]
    raw["history"] = [{**event, "token": "private"}] * 105 + [{"status": "bad"}]
    recovered = storage._normalize_loaded_data(rig.store.data)[bd.KEY]
    assert recovered["history"] == [event] * 99
    assert not storage.dispatch_history({})


def test_unrepresentable_timestamp_cannot_break_setup():
    raw = {"status": "completed", "trade_end": "9999-12-31T23:59:00-01:00"}
    assert storage._normalize_loaded_data({bd.KEY: raw})[bd.KEY]["status"] == "unresolved"


def test_pending_start_loses_revenue_until_observed(rig):
    rig.window.update(feed_in=4, net_benefit=.06, dispatch_trials=[
        {"battery": 4 / 12, "grid": 4 / 12, "benefit": .06},
    ] * 2)
    execute(rig)
    assert status(rig) == "pending"
    rig.sample.update(status="pending")
    rig.clock[0] += timedelta(seconds=15)
    execute(rig)
    assert status(rig) == "cancelling"


def test_invalid_public_event_is_not_exposed_after_reload(rig):
    raw = {"status": "completed", "trade_end": NOW.isoformat(), "reason": {"token": "private"},
           "end": "private", "at": "private"}
    rig.store.data = storage._normalize_loaded_data({bd.KEY: raw})
    assert status(rig) == "completed"
    assert "private" not in str(bd.presentation(rig.owner))
    assert "private" not in str(rig.store.data[bd.KEY])


def test_cancelled_start_fences_late_confirmation(rig):
    rig.provider.async_start.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        execute(rig)
    assert status(rig) == "requested"
    rig.sample.update(rig.replay["confirmed"])
    rig.sample.update(rig.replay["exporting"])
    rig.clock[0] += timedelta(seconds=10)
    rig.timers.pop()(None)
    assert status(rig) == "cancelling"
    rig.provider.async_cancel.assert_awaited_once()


def test_bad_history_does_not_prevent_owned_cancellation_on_restart(rig):
    execute(rig)
    record = rig.store.data[bd.KEY]
    token = record["request"]["command_id"]
    record["history"] = None
    rig.store.data = storage._normalize_loaded_data(rig.store.data)
    del rig.owner.battery_command_id
    execute(rig)
    rig.provider.async_cancel.assert_awaited_once_with(SITE, token)
    assert status(rig) == "cancelling"


@pytest.mark.parametrize("revision", [None, 123, " ", "changed"])
def test_active_inventory_must_remain_verified(rig, revision):
    execute(rig)
    rig.sample.update(rig.replay["confirmed"])
    rig.sample.update(rig.replay["exporting"])
    rig.sample["revision"] = revision
    rig.clock[0] += timedelta(seconds=10)
    execute(rig)
    assert status(rig) == ("observed" if revision == "changed" else "cancelling")


def test_provider_failure_preserves_interrupted_cancellation(rig):
    execute(rig)
    rig.owner.active_control = False
    rig.store.async_save_battery_dispatch = AsyncMock(side_effect=asyncio.CancelledError)
    rig.provider.async_cancel.side_effect = OSError
    with pytest.raises(asyncio.CancelledError):
        execute(rig)
    rig.provider.async_cancel.assert_awaited_once()
    assert rig.owner.battery_stop_required
    assert bd.unresolved(rig.owner)


def test_stale_readback_coalesces_successful_cancel_until_retry(rig):
    execute(rig)
    rig.sample.update(status="cancelled", sample_at=(NOW - timedelta(seconds=1)).isoformat())
    for _ in range(6):
        execute(rig)
    assert status(rig) == "cancelling"
    rig.provider.async_cancel.assert_awaited_once()
    writes = rig.disk.async_save.await_count
    rig.clock[0] += timedelta(seconds=bd.POLL_SECONDS)
    rig.provider.async_cancel.side_effect = TimeoutError
    rig.timers.pop()(None)
    assert rig.provider.async_cancel.await_count == 2
    rig.provider.async_cancel.side_effect = None
    execute(rig)
    assert rig.provider.async_cancel.await_count == 3
    assert rig.disk.async_save.await_count == writes
    del rig.sample["sample_at"]
    rig.timers.pop()(None)
    assert status(rig) == "cancelled"
    assert not rig.timers
    assert rig.owner.battery_cancel_receipt is None


def begin_cancellation(rig, *stages, **readings):
    execute(rig)
    rig.owner.active_control = False
    rig.sample.update(status="pending")
    for stage in stages:
        rig.sample.update(rig.replay[stage])
    rig.sample.update(readings)
    execute(rig)
    rig.provider.async_cancel.assert_awaited_once()


def assert_one_immediate_retry(rig):
    expected = rig.provider.async_cancel.await_count + 1
    execute(rig)
    assert rig.provider.async_cancel.await_count == expected
    execute(rig)
    assert rig.provider.async_cancel.await_count == expected


def test_cancel_rechecks_late_confirmation_and_restart(rig):
    begin_cancellation(rig)
    execute(rig)
    rig.provider.async_cancel.assert_awaited_once()
    rig.sample.update(rig.replay["confirmed"])
    execute(rig)
    assert rig.provider.async_cancel.await_count == 2
    rig.sample.update(rig.replay["exporting"])
    execute(rig)
    assert rig.provider.async_cancel.await_count == 3
    del rig.owner.battery_cancel_receipt
    execute(rig)
    assert rig.provider.async_cancel.await_count == 4
    assert status(rig) == "cancelling"


def test_cancel_ignores_meter_jitter_but_tracks_grid_export_and_revision(rig):
    begin_cancellation(rig)
    for power in (1, 1.01, 1.02):
        rig.sample.update(battery_kw=power, grid_kw=rig.sample["load_kw"] - rig.sample["solar_kw"] - power)
        execute(rig)
    rig.provider.async_cancel.assert_awaited_once()
    rig.sample.update(rig.replay["confirmed"])
    rig.sample.update(battery_kw=5, to_grid_kw=.2, grid_kw=0)
    execute(rig)
    rig.sample.update(grid_kw=-.2)
    execute(rig)
    assert rig.provider.async_cancel.await_count == 3
    rig.sample.update(revision="two")
    execute(rig)
    assert rig.provider.async_cancel.await_count == 4


@pytest.mark.parametrize("interlock", bd.INTERLOCKS)
def test_cancel_retries_immediately_on_new_interlock_failure(rig, interlock):
    begin_cancellation(rig)
    rig.sample[interlock] = False
    assert_one_immediate_retry(rig)
    assert status(rig) == "cancelling"


def test_cancel_retries_on_new_reserve_floor_and_export_trips(rig):
    begin_cancellation(rig, "confirmed", "exporting")
    for count, change in enumerate(({"reserve": 20}, {"soc": 10}, {"grid_kw": -11}), start=2):
        rig.sample.update(change)
        assert_one_immediate_retry(rig)
        assert rig.provider.async_cancel.await_count == count


def test_cancel_between_polls_retries_at_original_deadline(rig, monkeypatch):
    delays = []

    def schedule(_, delay, callback):
        delays.append(delay)
        rig.timers.append(callback)
        return Mock()

    monkeypatch.setattr(bd, "async_call_later", schedule)
    execute(rig)
    rig.clock[0] += timedelta(seconds=1)
    rig.owner.active_control = False
    rig.sample.update(status="pending")
    execute(rig)
    rig.clock[0] += timedelta(seconds=9)
    rig.timers.pop()(None)
    rig.provider.async_cancel.assert_awaited_once()
    assert delays == [10, 1]
    rig.clock[0] += timedelta(seconds=1)
    rig.timers.pop()(None)
    assert rig.provider.async_cancel.await_count == 2
    assert delays == [10, 1, 10]


@pytest.mark.parametrize("change", [{"floor": 5}, {"limit": 15}, {"end": NOW.isoformat()}, {"non_recurring": False}])
def test_cancel_retries_when_confirmed_protection_changes(rig, change):
    begin_cancellation(rig, "confirmed")
    rig.sample.update(change)
    assert_one_immediate_retry(rig)


def test_cancel_retries_when_gateway_limit_drops_during_export(rig):
    begin_cancellation(rig, "confirmed", "exporting")
    rig.gateway["watts"] = 3000
    assert_one_immediate_retry(rig)


def test_cancel_retries_when_full_power_would_exceed_limit(rig):
    rig.gateway["watts"] = 4500
    begin_cancellation(rig, battery_kw=0, solar_kw=0, load_kw=1, grid_kw=1)
    rig.sample.update(load_kw=.25, grid_kw=.25)
    assert_one_immediate_retry(rig)


def test_cancel_retries_on_loss_of_verified_gateway_limit(rig):
    begin_cancellation(rig)
    rig.gateway["pending"] = True
    assert_one_immediate_retry(rig)


def test_cancel_retries_when_discharge_exceeds_rating(rig):
    begin_cancellation(rig, "confirmed", "exporting")
    rig.sample.update(battery_kw=5.5, grid_kw=-4.5, to_grid_kw=4.5)
    assert_one_immediate_retry(rig)


@pytest.mark.parametrize("setting,first,second", [("limit", 12, 15), ("reserve", 20, 30), ("floor", 8, 5)])
def test_cancel_tracks_further_changes_to_unsafe_settings(rig, setting, first, second):
    begin_cancellation(rig, "confirmed", **{setting: first})
    rig.sample[setting] = second
    assert_one_immediate_retry(rig)


@pytest.mark.parametrize("failure", ["gateway", "load_kw", "reserve", "full_kw"])
def test_cancel_preserves_command_transitions_with_incomplete_telemetry(rig, monkeypatch, failure):
    begin_cancellation(rig)
    if failure == "gateway":
        monkeypatch.setattr(bd.gateway, "feedback", Mock(side_effect=RuntimeError))
    else:
        del rig.sample[failure]
    assert_one_immediate_retry(rig)
    rig.sample.update(rig.replay["confirmed"])
    assert_one_immediate_retry(rig)
    rig.sample.update(rig.replay["exporting"])
    assert_one_immediate_retry(rig)


def test_missing_status_preserves_export_and_interlock_changes(rig):
    execute(rig)
    del rig.sample["status"]
    assert_one_immediate_retry(rig)
    rig.sample.update(rig.replay["exporting"])
    assert_one_immediate_retry(rig)
    rig.sample["grid_connected"] = False
    assert_one_immediate_retry(rig)
    assert status(rig) == "cancelling"


def test_successful_cancel_survives_failed_journal_flush(rig):
    execute(rig)
    rig.owner.active_control = False
    rig.sample.update(status="pending")
    rig.disk.async_save.side_effect = OSError
    assert_one_immediate_retry(rig)
    assert rig.owner.battery_dispatch_status == "dispatch_uncertain"
    assert status(rig) == "cancelling"
    rig.disk.async_save.side_effect = None
    rig.sample.update(status="cancelled")
    execute(rig)
    assert rig.disk.async_save.call_args.args[0][bd.KEY]["status"] == "cancelled"


def test_gateway_outage_does_not_mask_original_export_limit_crossing(rig):
    begin_cancellation(rig, "confirmed", "exporting")
    rig.gateway["pending"] = True
    assert_one_immediate_retry(rig)
    # More PV raises site export from 4 to 11 kW with the same battery output.
    rig.sample.update(solar_kw=8, grid_kw=-11)
    assert_one_immediate_retry(rig)


def test_stale_command_still_tracks_independent_gateway_limit(rig):
    execute(rig)
    rig.sample.update(status="cancelled", sample_at=(NOW - timedelta(seconds=1)).isoformat())
    assert_one_immediate_retry(rig)
    rig.gateway["watts"] = 3000
    assert_one_immediate_retry(rig)
    assert status(rig) == "cancelling"
