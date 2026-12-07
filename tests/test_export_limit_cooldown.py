"""Five-minute export budget across feedback latency, recovery and aliases."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import State
from test_export_limit import DATA, ENTITY, NOW, OPTIONS, action, context, limit_state, price_state
from test_export_limit import setup as export_setup

from custom_components.ha_energy_planner import enphase_export_limit as runtime
from custom_components.ha_energy_planner import export_limit_policy
from custom_components.ha_energy_planner.action_limits import action_budget, budget_history
from custom_components.ha_energy_planner.const import (
    CONF_AMBER_EXPORT_PRICE,
    CONF_COMMAND_RATE_LIMIT_SECONDS,
    CONF_DRY_RUN,
    CONF_ENPHASE_EXPORT_LIMIT_ENTITY,
)
from custom_components.ha_energy_planner.export_limit_cooldown import PRUNED_TIMING_KEY, control_key, cooldown_status
from custom_components.ha_energy_planner.export_limit_policy import EXPORT_ASSET, build_actions
from custom_components.ha_energy_planner.models import OutcomeResult


@pytest.fixture
def setup(monkeypatch):
    return export_setup.__wrapped__(monkeypatch)


def move(s, seconds):
    """Advance absolute observation time and publish a new read of the same state."""
    s.clock["now"] = NOW + timedelta(seconds=seconds)
    s.states[ENTITY].attributes["last_successful_readback"] = s.clock["now"].timestamp()
    s.states["sensor.export_price"].last_updated = s.clock["now"]
    return s.clock["now"]


def latest_action(s, negative):
    s.states["sensor.export_price"] = price_state((-1 if negative else 1, -1 if negative else 1))
    s.states["sensor.export_price"].last_updated = s.clock["now"]
    return build_actions(context(runtime.evidence(s.hass, DATA, OPTIONS, s.clock["now"])))[0]


@pytest.mark.parametrize("general,eligible", [(0, 300), (1, 300), (600, 600)])
def test_attempt_confirmation_and_restore_boundaries(setup, general, eligible):
    async def run():
        s = setup
        s.control.options = {CONF_COMMAND_RATE_LIMIT_SECONDS: general}
        s.mode["value"] = "confirm"
        await s.control.execute(action(s), NOW)
        baseline = deepcopy(s.control.state["baseline"])
        # Resume, reload and even lowering options cannot shorten a reservation.
        await s.control.resume()
        s.store.data = json.loads(json.dumps(s.store.data))
        s.control = runtime.ExportLimitControl(s.hass, s.store, DATA)
        for t in (1, 100, 299, eligible - 1):
            result = await s.control.restore(move(s, t))
            assert result == (OutcomeResult.PENDING, "export_limit_change_rate_limited", False)
            assert s.control.state["baseline"] == baseline
            assert not s.control.state.get("pending")
            assert len(s.calls) == 1
        assert (await s.control.restore(move(s, eligible)))[0] == OutcomeResult.RESTORED
        assert len(s.calls) == 2 and not s.control.state
        # Clearing ownership after restore does not reset the device budget.
        assert (await s.control.execute(latest_action(s, True), s.clock["now"]))[2] is False
        assert s.control.cooldown(s.clock["now"])["next_eligible_change_at"] == (
            s.clock["now"] + timedelta(seconds=300)).isoformat()
    asyncio.run(run())


@pytest.mark.parametrize("latency", [0, 152.5, 239.8, 254.6, 1980])
@pytest.mark.parametrize("requested_watts", [0, None])
def test_late_confirmation_starts_full_observed_wait_once(setup, latency, requested_watts):
    async def run():
        s = setup
        negative = requested_watts == 0
        s.states[ENTITY] = limit_state(None if negative else 0)
        requested = latest_action(s, negative)
        await s.control.execute(requested, NOW)
        if latency >= 600:
            assert await s.control.reconcile(move(s, 600)) == "export_limit_unconfirmed"
            s.store.data = json.loads(json.dumps(s.store.data))
            s.control = runtime.ExportLimitControl(s.hass, s.store, DATA)
        observed = move(s, latency + 10)
        # The matching API read completed ten seconds before Planner saw it.
        s.states[ENTITY] = limit_state(requested_watts, readback=(NOW + timedelta(seconds=latency)).timestamp())
        assert await s.control.reconcile(observed) is None
        assert "pause" not in s.control.state
        confirmation = s.store.data["execution_audit"][-1]
        assert confirmation["attempted_at"] == observed.isoformat()
        assert confirmation["post_state"]["request_sent_at"] == NOW.isoformat()
        assert confirmation["post_state"]["confirmation_delay_seconds"] == latency + 10
        assert confirmation["reason"] == (
            "export_limit_confirmed_late" if latency >= 600 else "export_limit_confirmed"
        )
        first_deadline = s.control.cooldown(observed)["next_eligible_change_at"]
        assert first_deadline == (observed + timedelta(seconds=300)).isoformat()
        for delta in (1, 60, 299):
            now = move(s, latency + 10 + delta)
            assert await s.control.reconcile(now) is None
            assert s.control.cooldown(now)["next_eligible_change_at"] == first_deadline
            assert (await s.control.execute(requested, now))[0] == OutcomeResult.SKIPPED
            assert (await s.control.execute(latest_action(s, not negative), now))[2] is False
        s.mode["value"] = "confirm"
        assert (await s.control.execute(latest_action(s, not negative), move(s, latency + 310)))[2]
        applied = [x for x in s.store.data["execution_audit"] if x["result"] == "applied"]
        assert len(applied) == 2
        assert applied[-1]["attempted_at"] >= first_deadline
        assert len(s.calls) == 2
    asyncio.run(run())


@pytest.mark.parametrize("rejected", [False, True])
def test_confirmation_deadline_and_audit_start_after_reservation_save(setup, rejected):
    async def run():
        s = setup
        flush = s.store.async_flush

        async def delayed_flush():
            if not s.store.flushes:
                move(s, 75)
            await flush()

        s.store.async_flush = delayed_flush
        if rejected:
            s.mode["value"] = "reject"
        await s.control.execute(action(s), NOW)
        pending = s.store.data["execution_audit"][-1]
        assert pending["attempted_at"] == (NOW + timedelta(seconds=75)).isoformat()
        if rejected:
            assert pending["result"] == "failed"
            assert "request_sent_at" not in pending["post_state"]
            return
        assert await s.control.reconcile(move(s, 674)) == "export_limit_pending"
        assert await s.control.reconcile(move(s, 675)) == "export_limit_unconfirmed"
        now = move(s, 700)
        s.states[ENTITY] = limit_state(0, readback=now.timestamp())
        assert await s.control.reconcile(now) is None
        confirmation = s.store.data["execution_audit"][-1]
        assert confirmation["post_state"]["request_sent_at"] == (NOW + timedelta(seconds=75)).isoformat()
        assert confirmation["post_state"]["confirmation_delay_seconds"] == 625

    asyncio.run(run())


def test_pre_upgrade_crash_anchor_is_not_recorded_as_submission(setup):
    async def run():
        s = setup
        await s.control.execute(action(s), NOW)
        pending = s.store.data["ownership"][EXPORT_ASSET]["pending"]
        pending.pop("submitted_at")
        pending["confirmation_not_before"] = move(s, 300).timestamp()
        s.states[ENTITY] = limit_state(readback=s.clock["now"].timestamp())
        s.states[ENTITY].attributes["request_status"] = "rejected"
        assert await s.control.reconcile(move(s, 600)) == "export_limit_unconfirmed"
        now = move(s, 650)
        s.states[ENTITY] = limit_state(0, readback=now.timestamp())
        assert await s.control.reconcile(now) is None
        audit = s.store.data["execution_audit"][-1]
        assert "request_sent_at" not in audit["post_state"]
        assert "confirmation_delay_seconds" not in audit["post_state"]
        assert len(s.calls) == 1

    asyncio.run(run())


def test_pending_retains_newest_confirmed_watts_when_readback_is_lost(setup):
    async def run():
        s = setup
        await s.control.execute(action(s), NOW)
        now = move(s, 60)
        s.states[ENTITY] = limit_state(500, readback=now.timestamp())
        assert await s.control.reconcile(now) == "export_limit_pending"
        now = move(s, 90)
        assert await s.control.reconcile(now) == "export_limit_pending"
        for watts, readback in ((1000, 75), (1000, 90), (0, 82)):
            s.states[ENTITY] = limit_state(watts, readback=(NOW + timedelta(seconds=readback)).timestamp())
            assert await s.control.reconcile(now) == "export_limit_pending"
        s.states.pop(ENTITY)
        s.clock["now"] = NOW + timedelta(seconds=601)
        assert await s.control.reconcile(s.clock["now"]) == "export_limit_unconfirmed"
        assert s.control.state["pending"]["last_confirmed"] == {
            "watts": 500, "last_readback": now.timestamp(), "pending": False, "request_status": "confirmed",
        }
        s.clock["now"] = now = NOW + timedelta(seconds=620)
        s.states[ENTITY] = limit_state(500, readback=now.timestamp())
        assert await s.control.reconcile(now) == "export_limit_unconfirmed"
        s.states[ENTITY] = limit_state(0, readback=now.timestamp() - 1)
        assert await s.control.reconcile(now) == "export_limit_unconfirmed"
        s.states[ENTITY] = limit_state(0, readback=now.timestamp() + 1)
        assert await s.control.reconcile(move(s, 621)) is None

    asyncio.run(run())


@pytest.mark.parametrize("matching", [True, False])
def test_explicit_rejected_feedback_blocks_late_automatic_recovery(setup, matching):
    async def run():
        s = setup
        await s.control.execute(action(s), NOW)
        assert await s.control.reconcile(move(s, 600)) == "export_limit_unconfirmed"
        now = move(s, 650)
        s.states[ENTITY] = limit_state(0 if matching else None, readback=now.timestamp())
        s.states[ENTITY].attributes["request_status"] = "rejected"
        assert await s.control.reconcile(now) == runtime.INSTALLER_WRITE_REJECTED
        assert "pending" not in s.control.state
        assert s.control.state.get("baseline") == (None if matching else {"watts": None, "slew_rate": 100})
        s.states[ENTITY].state = "unavailable"
        assert await s.control.reconcile(now) == "export_limit_entity_unavailable"
        assert s.control.state["pause"] == runtime.INSTALLER_WRITE_REJECTED
        now = move(s, 660)
        s.states[ENTITY] = limit_state(0 if matching else None, readback=now.timestamp())
        assert await s.control.reconcile(now) == runtime.INSTALLER_WRITE_REJECTED
        history = s.store.data["execution_audit"]
        assert not any(row["result"] == "applied" for row in history)
        assert sum(row["reason"] == runtime.INSTALLER_WRITE_REJECTED for row in history) == 1
        assert (await s.control.execute(latest_action(s, not matching), now))[2] is False
        assert len(s.calls) == 1
        if not matching:
            s.states[ENTITY] = limit_state(500, readback=now.timestamp())
            assert await s.control.reconcile(now) == runtime.INSTALLER_WRITE_REJECTED
            assert "baseline" not in s.control.state
        await s.control.resume()
        assert "pause" not in s.control.state

    asyncio.run(run())


@pytest.mark.parametrize("delay", [60, 650])
@pytest.mark.parametrize("during_reservation", [False, True])
def test_sticky_rejection_leaves_request_unresolved_until_confirmed(setup, delay, during_reservation):
    async def run():
        s = setup
        if during_reservation:
            flush = s.store.async_flush

            async def publish_prior_rejection():
                if not s.store.flushes:
                    s.states[ENTITY].attributes["request_status"] = "rejected"
                await flush()

            s.store.async_flush = publish_prior_rejection
        else:
            s.states[ENTITY].attributes["request_status"] = "rejected"
        s.mode["value"] = "timeout"
        await s.control.execute(action(s), NOW)
        now = move(s, delay)
        s.states[ENTITY] = limit_state(0, readback=now.timestamp())
        s.states[ENTITY].attributes["request_status"] = "rejected"
        reason = "export_limit_unconfirmed" if delay >= 600 else "export_limit_pending"
        assert await s.control.reconcile(now) == reason
        assert "pending" in s.control.state
        assert not any(row["result"] in {"applied", "rejected"} for row in s.store.data["execution_audit"])
        now = move(s, delay + 1)
        s.states[ENTITY] = limit_state(0, readback=now.timestamp())
        assert await s.control.reconcile(now) is None
        assert s.control.state["expected"]["watts"] == 0
        assert "pending" not in s.control.state and "pause" not in s.control.state

    asyncio.run(run())


def test_legacy_explicit_rejection_stays_paused_until_manual_recovery(setup):
    async def run():
        s = setup
        s.mode["gateway"] = None
        s.states[ENTITY] = limit_state(gateway=None)
        await s.control.execute(action(s), NOW)
        now = move(s, 601)
        s.states[ENTITY] = limit_state(0, readback=now.timestamp(), gateway=None)
        s.states[ENTITY].attributes["request_status"] = "rejected"
        assert await s.control.reconcile(now) == runtime.INSTALLER_WRITE_REJECTED
        assert s.control.state["pending"]
        now = move(s, 602)
        s.states[ENTITY] = limit_state(0, readback=now.timestamp(), gateway=None)
        assert await s.control.reconcile(now) == runtime.INSTALLER_WRITE_REJECTED
        assert "pending" not in s.control.state
        assert not any(row["result"] == "applied" for row in s.store.data["execution_audit"])
        await s.control.resume()
        assert "pause" not in s.control.state

    asyncio.run(run())


def test_verified_rejected_restoration_keeps_original_baseline_for_manual_resume(setup):
    async def run():
        s = setup
        s.states[ENTITY] = limit_state(3000, slew=80)
        s.mode["value"] = "confirm"
        await s.control.execute(action(s), NOW)
        s.mode["value"] = "timeout"
        await s.control.restore(move(s, 300))
        now = move(s, 340)
        s.states[ENTITY] = limit_state(5000, readback=now.timestamp())
        s.states[ENTITY].attributes["request_status"] = "rejected"
        assert await s.control.reconcile(now) == runtime.INSTALLER_WRITE_REJECTED
        assert s.control.state["restoring"] and "pending" not in s.control.state
        assert s.control.state["baseline"] == {"watts": 3000, "slew_rate": 80}
        assert s.control.state["expected"] == {"watts": 5000, "slew_rate": 100}
        assert (await s.control.restore(move(s, 600)))[2] is False
        await s.control.resume()
        s.mode["value"] = "confirm"
        assert (await s.control.restore(move(s, 601)))[0] == OutcomeResult.RESTORED
        assert s.states[ENTITY].attributes["confirmed_watts"] == 3000
        assert s.states[ENTITY].attributes["slew_rate"] == 80

    asyncio.run(run())


@pytest.mark.parametrize("evidence", [
    "retained", "missing", "early", "later_attempt", "older_poll", "no_baseline", "rejected",
])
def test_upgrade_recovers_only_a_proven_completed_timeout(setup, evidence):
    async def run():
        s = setup
        await s.control.execute(action(s), NOW)
        assert await s.control.reconcile(move(s, 600)) == "export_limit_unconfirmed"
        now = move(s, 1980)
        s.states[ENTITY] = limit_state(0, readback=now.timestamp())
        assert await s.control.reconcile(now) is None
        # The previous release durably confirmed the request but retained the timeout pause.
        ownership = s.store.data["ownership"][EXPORT_ASSET]
        ownership["pause"] = "export_limit_unconfirmed"
        record = s.store.data["command_rate_limits"][control_key(ownership["identity"])]
        now = move(s, 1985)
        if evidence == "missing":
            record["confirmation_request"] = None
        elif evidence == "early":
            record["confirmation_request"] = record["confirmed_at"] - 599
        elif evidence == "later_attempt":
            record["attempted_at"] = now.timestamp()
        elif evidence == "older_poll":
            s.states[ENTITY].attributes["last_successful_readback"] = record["confirmed_at"] - 1
        elif evidence == "no_baseline":
            ownership.pop("baseline")
        elif evidence == "rejected":
            s.states[ENTITY].attributes["request_status"] = "rejected"
        earlier_attempts = list(s.store.data["execution_audit"])
        clone = runtime.ExportLimitControl(s.hass, s.store, DATA)
        assert await clone.reconcile(now) == (None if evidence == "retained" else "export_limit_unconfirmed")
        assert s.store.data["execution_audit"] == earlier_attempts
        assert clone.cooldown(now)["last_change_observed_at"] == record["confirmed_at"]
        assert len(s.calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["pending", "timeout", "cancel", "reject"])
def test_uncertain_or_failed_reservations_survive_resume_and_restart(setup, mode):
    async def run():
        s = setup
        s.mode["value"] = mode
        requested = action(s)
        if mode == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await s.control.execute(requested, NOW)
        else:
            await s.control.execute(requested, NOW)
        s.store.data = json.loads(json.dumps(s.store.data))
        clone = runtime.ExportLimitControl(s.hass, s.store, DATA)
        await clone.resume()
        for t in (1, 299):
            assert not (await clone.execute(requested, move(s, t)))[2]
        assert len(s.calls) == 1
        s.mode["value"] = "confirm"
        sent = (await clone.execute(requested, move(s, 300)))[2]
        assert sent is (mode == "reject")
        if mode != "reject":
            assert clone.state["pending"]
            assert not (await clone.execute(requested, move(s, 900)))[2]
            assert clone.state["pause"] == "export_limit_unconfirmed"
    asyncio.run(run())


def test_latest_tariff_replacement_and_noop_cancellation_through_executor(setup):
    from custom_components.ha_energy_planner.executor import Executor
    from custom_components.ha_energy_planner.planner import DryRunPlanner
    from custom_components.ha_energy_planner.preflight import production_evidence_fingerprint

    async def run():
        s = setup
        opts = {**OPTIONS, CONF_DRY_RUN: False, CONF_COMMAND_RATE_LIMIT_SECONDS: 1}
        s.store.data["production"]["dry_run_evidence_fingerprint"] = production_evidence_fingerprint(DATA, opts)
        executor = Executor(s.store, hass=s.hass, entry_data=DATA, options=opts)
        s.mode["value"] = "confirm"
        await s.control.execute(action(s), NOW)
        old_action = latest_action(s, False)
        for t, negative in ((1, False), (60, True), (100, False), (299, True), (300, True), (301, False)):
            now = move(s, t)
            latest_action(s, negative) if not negative else None
            if negative:
                s.states["sensor.export_price"] = price_state((-1, -1))
            ctx = context(runtime.evidence(s.hass, DATA, opts, now))
            ctx.created_at = now
            plan = DryRunPlanner(opts).create_plan(ctx)
            await executor.async_evaluate(plan, ctx)
            assert len(s.calls) == (2 if t == 301 else 1)
        # A stale queued action cannot run against revised tariff evidence.
        s.states["sensor.export_price"] = price_state((-1, -1))
        assert executor._export_limit_rejection_reason(old_action, s.clock["now"]) == "export_tariff_changed"
        assert s.control.state["baseline"]["watts"] is None
        assert [x[1] for x in s.calls] == ["set_export_limit", "disable_export_limit"]
        assert all(x["result"] not in {"applied", "restored"} for x in s.store.data["execution_audit"]
                   if x["reason"] == "export_limit_change_rate_limited")
    asyncio.run(run())


def test_alias_identity_and_return_to_original_device_keep_budget(setup):
    async def run():
        s = setup
        s.mode["value"] = "confirm"
        await s.control.execute(action(s), NOW)
        alias = "select.renamed_export_limit"
        s.registry[alias] = SimpleNamespace(**{**vars(s.registry[ENTITY]), "domain": "select"})
        s.states[alias] = SimpleNamespace(state="enable_limit", attributes={})
        mapping = {**DATA, "enphase_export_limit_entity": alias}
        clone = runtime.ExportLimitControl(s.hass, s.store, mapping)
        assert (await clone.restore(move(s, 299)))[1] == "export_limit_change_rate_limited"
        assert clone.state["identity"]["entity_id"] == alias
        s.registry[alias].device_id = "replacement"
        s.registry[ENTITY].device_id = "replacement"
        assert await clone.reconcile(s.clock["now"]) == "export_limit_target_changed"
        await clone.resume()
        s.registry[alias].device_id = "gateway-a"
        s.registry[ENTITY].device_id = "gateway-a"
        assert (await clone.restore(s.clock["now"]))[2] is False
        assert len(s.calls) == 1
        assert len([k for k in s.store.data["command_rate_limits"] if k.startswith(EXPORT_ASSET + ":")]) == 2
    asyncio.run(run())


@pytest.mark.parametrize("bad", [None, {}, "bad", {"version": 9}, {"version": 1, "checked_at": float("nan")},
                                    {"version": 1, "checked_at": NOW.timestamp() + 86400},
                                    {"version": 1, "checked_at": NOW.timestamp(), "interval_seconds": 300},
                                    {"version": 1, "checked_at": NOW.timestamp(), "interval_seconds": "bad"},
                                    {"version": 1, "checked_at": NOW.timestamp(), "interval_seconds": float("inf")},
                                    {"version": 1, "checked_at": NOW.timestamp(), "interval_seconds": 299}])
def test_corrupt_or_future_record_waits_once_then_recovers(setup, bad):
    async def run():
        s = setup
        key = control_key(runtime.target_identity(s.hass, ENTITY))
        s.store.data["command_rate_limits"] = {key: bad}
        requested = action(s)
        assert not (await s.control.execute(requested, NOW))[2]
        assert not (await s.control.execute(requested, move(s, 299)))[2]
        assert (await s.control.execute(requested, move(s, 300)))[2]
        assert len(s.calls) == 1
    asyncio.run(run())


@pytest.mark.parametrize("legacy", [None, "bad", NOW.isoformat(), (NOW + timedelta(days=365)).isoformat()])
def test_legacy_attempt_migration_is_bounded_and_durable(setup, legacy):
    async def run():
        s = setup
        s.store.data["command_rate_limits"] = {EXPORT_ASSET: legacy}
        await s.control.reconcile(NOW)
        requested = action(s)
        assert not (await s.control.execute(requested, move(s, 299)))[2]
        assert (await s.control.execute(requested, move(s, 300)))[2]
    asyncio.run(run())


def test_legacy_cooldown_migration_retains_longer_interval_across_reload(setup):
    async def run():
        setup.store.data["command_rate_limits"] = {EXPORT_ASSET: None}
        setup.control.options[CONF_COMMAND_RATE_LIMIT_SECONDS] = 1800
        await setup.control.reconcile(NOW)
        reloaded = runtime.ExportLimitControl(
            setup.hass, setup.store, DATA, {CONF_COMMAND_RATE_LIMIT_SECONDS: 300},
        )
        assert reloaded.cooldown(NOW)["next_eligible_change_at"] == (NOW + timedelta(seconds=1800)).isoformat()

    asyncio.run(run())


@pytest.mark.parametrize("general", [1, 600])
def test_backwards_wall_clock_reserves_new_bounded_interval(setup, general):
    async def run():
        s = setup
        s.mode["value"] = "confirm"
        await s.control.execute(action(s), NOW)
        await s.control.reconcile(move(s, 100))
        key = control_key(runtime.target_identity(s.hass, ENTITY))
        s.store.data["command_rate_limits"][key]["interval_seconds"] = max(general, 300)
        backwards = move(s, -3600)
        assert not (await s.control.restore(backwards))[2]
        assert s.control.cooldown(backwards)["next_eligible_change_at"] == (
            backwards + timedelta(seconds=max(general, 300))).isoformat()
        assert not (await s.control.restore(move(s, -3301)))[2]
        assert (await s.control.restore(move(s, -3600 + max(general, 300))))[2]
        assert len(s.calls) == 2
    asyncio.run(run())


def test_reads_noops_and_unavailable_identity_do_not_reserve_attempts(setup):
    async def run():
        s = setup
        assert cooldown_status(s.store.data, None, {}, NOW) == {}
        unmapped = runtime.ExportLimitControl(s.hass, s.store, {})
        assert await unmapped.prepare_cooldown(NOW) is None
        assert unmapped.cooldown(NOW) == {}
        s.states[ENTITY] = limit_state(0)
        requested = deepcopy(action_for_zero(s))
        for t in (0, 60, 120):
            assert (await s.control.execute(requested, move(s, t)))[0] == OutcomeResult.SKIPPED
            assert s.control.cooldown(s.clock["now"])["next_eligible_change_at"] is None
        s.registry.clear()
        assert await s.control.prepare_cooldown(s.clock["now"]) is None
        assert not s.calls
    asyncio.run(run())


def test_settled_refreshes_do_not_reconcile_or_save_unchanged_settings(setup, monkeypatch):
    from unittest.mock import AsyncMock

    from test_coordinator import _coordinator_for_runtime_services, _plan

    async def run():
        owner = _coordinator_for_runtime_services(entry_data=DATA, options=OPTIONS, hass=setup.hass)
        owner.store = setup.store
        save = AsyncMock(wraps=setup.store.async_save_command_rate_limits)
        setup.store.async_save_command_rate_limits = save
        setup.hass.async_create_task = asyncio.create_task
        owner._schedule_debounced_refresh = Mock()
        owner._async_update_data_locked = AsyncMock(return_value=_plan("settled"))

        await owner._async_update_data()
        await owner._export_reconcile_task
        await owner._async_update_data()
        for second in (300, 600, 900):
            move(setup, second)
            await owner._async_update_data()
            assert owner._export_reconcile_task is None
        owner._schedule_debounced_refresh.assert_called_once()
        save.assert_awaited_once()
        assert not setup.calls
        # A backward readback or an edited ownership expectation requires a
        # fresh reconciliation even when the gateway reports the same watts.
        setup.states[ENTITY].attributes["last_successful_readback"] -= 1
        await owner._async_update_data()
        await owner._export_reconcile_task
        assert owner._schedule_debounced_refresh.call_count == 2
        save.assert_awaited_once()

        # Changing the ownership expectation alone invalidates both reuse paths.
        identity = runtime.target_identity(setup.hass, ENTITY)
        await setup.control.save({"identity": identity, "expected": {"watts": 500, "slew_rate": 100.0}})
        await owner._async_update_data()
        task = owner._export_reconcile_task
        assert task is not None
        await task
        assert owner._schedule_debounced_refresh.call_count == 3
        save.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["backward_poll", "invalid_timing", "unmapped_during_completion"])
def test_completion_reuse_requires_published_readback_and_valid_timing(setup, change):
    from unittest.mock import AsyncMock

    from test_coordinator import _coordinator_for_runtime_services, _plan

    async def run():
        owner = _coordinator_for_runtime_services(entry_data=DATA, options=OPTIONS, hass=setup.hass)
        owner.store = setup.store
        setup.hass.async_create_task = asyncio.create_task
        owner._schedule_debounced_refresh = Mock()
        owner._async_update_data_locked = AsyncMock(return_value=_plan("settled"))
        now = move(setup, 30)
        attributes = setup.states[ENTITY].attributes
        attributes["last_successful_readback"] = now.timestamp() - 20
        flush = setup.store.async_flush

        async def poll_after_reconciliation():
            await flush()
            if change == "unmapped_during_completion":
                owner.entry.data = {}
            attributes["last_successful_readback"] = now.timestamp()

        setup.store.async_flush = poll_after_reconciliation
        await owner._async_update_data()
        await owner._export_reconcile_task
        if change == "unmapped_during_completion":
            assert owner._export_reconcile_pending
            assert owner._export_reconciled_for is None
            return
        assert owner._settled_export_reconciliation.last_readback == now.timestamp()
        assert not owner._export_reconcile_pending

        if change == "backward_poll":
            attributes["last_successful_readback"] = now.timestamp() - 10
        else:
            key = control_key(runtime.target_identity(setup.hass, ENTITY))
            setup.store.data["command_rate_limits"][key]["interval_seconds"] = 0
        task = owner._admit_export_reconciliation()
        assert task is not None and owner._export_reconcile_pending
        await task

    asyncio.run(run())


def test_reconciliation_rejects_feedback_that_returns_to_its_original_value_during_save(setup):
    from unittest.mock import AsyncMock

    from test_coordinator import _coordinator_for_runtime_services, _plan

    async def run():
        owner = _coordinator_for_runtime_services(entry_data=DATA, options=OPTIONS, hass=setup.hass)
        owner.store = setup.store
        setup.hass.async_create_task = asyncio.create_task
        owner._schedule_debounced_refresh = Mock()
        owner._async_update_data_locked = AsyncMock(return_value=_plan("settled"))
        identity = runtime.target_identity(setup.hass, ENTITY)
        await setup.control.save({"identity": identity, "expected": {"watts": None, "slew_rate": 100.0}})

        save_timing = setup.store.async_save_command_rate_limits
        save_ownership = setup.store.async_save_ownership

        async def poll_during_timing_save(value):
            await save_timing(value)
            setup.states[ENTITY] = limit_state(500)

        async def poll_during_ownership_save(value):
            await save_ownership(value)
            setup.states[ENTITY] = limit_state()

        setup.store.async_save_command_rate_limits = poll_during_timing_save
        setup.store.async_save_ownership = poll_during_ownership_save
        await owner._async_update_data()
        await owner._export_reconcile_task
        assert setup.control.state["expected"]["watts"] == 500
        assert owner._export_reconcile_pending
        assert not owner._export_reconciliation_inputs().reusable

        await owner._async_update_data()
        await owner._export_reconcile_task
        assert setup.control.state["expected"]["watts"] is None
        assert not owner._export_reconcile_pending
        assert not setup.calls

    asyncio.run(run())


@pytest.mark.parametrize("skew_seconds", [480, 8 * 3600])
def test_clock_repair_reopens_daily_allowance_after_remap_and_settled_refresh(setup, monkeypatch, skew_seconds):
    from unittest.mock import AsyncMock

    from test_coordinator import _coordinator_for_runtime_services, _plan

    async def run():
        s = setup
        # Control B has already been observed at the correct time.
        saved_device = s.registry[ENTITY].device_id
        await s.control.prepare_cooldown(NOW)
        key_b = control_key(runtime.target_identity(s.hass, ENTITY))
        record_b = deepcopy(s.store.data["command_rate_limits"][key_b])

        # A dispatch on control A is recorded with the clock ahead.
        dispatch = move(s, skew_seconds)
        s.registry[ENTITY].device_id = "gateway-ahead"
        s.states["sensor.export_price"] = price_state(start=dispatch.replace(minute=0))
        s.states["sensor.export_price"].last_updated = dispatch
        s.mode["value"] = "confirm"
        assert (await s.control.execute(action(s), dispatch))[2]
        original_audit = deepcopy(s.store.data["execution_audit"])

        # Return to B and settle its feedback while the clock is still ahead.
        s.registry[ENTITY].device_id = saved_device
        readback = NOW if skew_seconds == 480 else dispatch
        s.states[ENTITY] = limit_state(readback=readback.timestamp())
        await s.control.save({})
        owner = _coordinator_for_runtime_services(entry_data=DATA, options=OPTIONS, hass=s.hass)
        owner.store = s.store
        s.hass.async_create_task = asyncio.create_task
        owner._schedule_debounced_refresh = Mock()
        owner._async_update_data_locked = AsyncMock(return_value=_plan("remapped"))
        await owner._async_update_data()
        await owner._export_reconcile_task
        assert owner._settled_export_reconciliation is not None

        # Identical verified feedback can be published after correcting the clock.
        # Repair must run even though B's saved cooldown is valid and unchanged.
        corrected = move(s, 0)
        await owner._async_update_data()
        worker = owner._export_reconcile_task
        assert worker is not None
        await worker
        assert s.store.data["command_rate_limits"][key_b] == record_b
        assert s.store.data["execution_audit"] == original_audit
        ledger = budget_history(s.store.data)
        assert ledger[0]["attempted_at"] == corrected.isoformat()
        cap = {"max_daily_export_limit_actions": 1}
        assert action_budget(ledger, cap, corrected + timedelta(hours=23), EXPORT_ASSET)["remaining"] == 0
        assert action_budget(ledger, cap, corrected + timedelta(hours=24), EXPORT_ASSET)["remaining"] == 1
        assert len(s.calls) == 1

    asyncio.run(run())


def test_export_planning_rechecks_mutable_tariff_time_and_confidence(setup):
    s = setup
    raw = price_state((-0.1, 0.2, 0.3))
    raw.attributes["confidence"] = 0.8
    s.states["sensor.export_price"] = State("sensor.export_price", raw.state, raw.attributes, last_updated=NOW)

    cache = export_limit_policy.ExportTariffCache()

    def current(now, **options):
        return runtime.current_tariff_blocks(s.hass, "sensor.export_price", options, now, preflight_cache=cache)

    blocks, issue = current(NOW)
    assert issue is None and blocks[0]["watts"] == 0
    blocks[0]["watts"] = 800
    assert current(NOW)[0][0]["watts"] == 0
    assert current(NOW + timedelta(minutes=20))[0][0]["watts"] is None
    assert current(NOW + timedelta(minutes=31))[1] == "export_tariff_stale"
    assert current(NOW, minimum_tariff_confidence=90)[1] == "export_tariff_confidence_low"
    raw.attributes["forecasts"][0]["per_kwh"] = 0.2
    assert current(NOW)[0][0]["watts"] is None


def test_export_dispatch_reparses_mutable_tariff_after_reservation(setup):
    from custom_components.ha_energy_planner.executor import Executor
    from custom_components.ha_energy_planner.preflight import production_evidence_fingerprint

    async def run():
        raw = price_state((-0.1, 0.2))
        state = State("sensor.export_price", raw.state, raw.attributes, last_updated=NOW)
        setup.states["sensor.export_price"] = state
        opts = {**OPTIONS, CONF_DRY_RUN: False}
        setup.store.data["production"]["dry_run_evidence_fingerprint"] = production_evidence_fingerprint(DATA, opts)
        executor = Executor(setup.store, hass=setup.hass, entry_data=DATA, options=opts)
        requested = action(setup)
        flush = setup.store.async_flush

        async def change_tariff():
            await flush()
            if setup.control.state.get("pending"):
                state.attributes["forecasts"][0]["per_kwh"] = 0.2

        setup.store.async_flush = change_tariff
        result = await executor.async_execute_export_limit(requested, NOW)
        assert result == (OutcomeResult.REJECTED, "export_tariff_changed", False)
        assert not setup.control.state
        assert not setup.calls

    asyncio.run(run())


def test_export_remap_during_dispatch_reservation_returns_unused_budget(setup):
    from custom_components.ha_energy_planner.executor import Executor
    from custom_components.ha_energy_planner.planner import DryRunPlanner
    from custom_components.ha_energy_planner.preflight import production_evidence_fingerprint

    async def run():
        opts = {**OPTIONS, CONF_DRY_RUN: False, "max_daily_export_limit_actions": 1}
        setup.store.data["production"]["dry_run_evidence_fingerprint"] = production_evidence_fingerprint(DATA, opts)
        executor = Executor(setup.store, hass=setup.hass, entry_data=DATA, options=opts)
        ctx = context(runtime.evidence(setup.hass, DATA, opts, NOW))
        plan = DryRunPlanner(opts).create_plan(ctx)
        live_entry_data = dict(DATA)
        flush = setup.store.async_flush

        async def remap_during_flush():
            await flush()
            if setup.control.state.get("pending"):
                live_entry_data[CONF_ENPHASE_EXPORT_LIMIT_ENTITY] = "sensor.replacement_export_limit"

        setup.store.async_flush = remap_during_flush
        await executor.async_evaluate(plan, ctx, plan_is_current=lambda: live_entry_data == DATA)

        assert live_entry_data != DATA
        assert not setup.calls
        assert not setup.control.state
        assert action_budget(budget_history(setup.store.data), opts, NOW, EXPORT_ASSET)["used"] == 0
        assert setup.control.cooldown(NOW)["last_dispatch_reserved_at"] is None
        outcome = setup.store.data["execution_audit"][-1]
        assert outcome["result"] == "rejected"
        assert outcome["reason"] == "plan_superseded_before_dispatch"
        assert outcome["command_sent"] is False

        # The next current plan can use the refunded allowance immediately.
        setup.store.async_flush = flush
        setup.mode["value"] = "confirm"
        live_entry_data.update(DATA)
        await executor.async_evaluate(plan, ctx, plan_is_current=lambda: live_entry_data == DATA)
        assert len(setup.calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize("prior_clock", ["absent", "malformed", "ahead"])
def test_export_remap_prunes_expired_records_and_preserves_owned_or_recent_timing(setup, prior_clock):
    async def run():
        s = setup
        identity = runtime.target_identity(s.hass, ENTITY)
        owned = {**identity, "device_id": "owned"}
        old = NOW.timestamp() - 86400
        record = {"version": 1, "checked_at": old, "attempted_at": old, "confirmed_at": None,
                  "confirmation_request": None, "interval_seconds": 86400}
        expired_key = control_key({**identity, "device_id": "old"})
        owned_key = control_key(owned)
        recent_key = control_key({**identity, "device_id": "recent"})
        future_key = control_key({**identity, "device_id": "future"})
        malformed_key = control_key({**identity, "device_id": "malformed"})
        oversized_at = control_key({**identity, "device_id": "oversized-timestamp"})
        oversized_interval = control_key({**identity, "device_id": "oversized-interval"})
        s.store.data["command_rate_limits"] = {
            expired_key: record, owned_key: record,
            recent_key: {**record, "checked_at": old + 1},
            future_key: {**record, "attempted_at": NOW.timestamp() + 1},
            malformed_key: {**record, "interval_seconds": "invalid"},
            oversized_at: {**record, "checked_at": 10**400},
            oversized_interval: {**record, "interval_seconds": 10**400},
            "daikin": NOW.isoformat(),
        }
        ahead = (NOW + timedelta(days=2)).timestamp()
        if prior_clock != "absent":
            s.store.data["command_rate_limits"][PRUNED_TIMING_KEY] = {
                "checked_at": ahead if prior_clock == "ahead" else "invalid",
                "interval_seconds": 600,
            }
        await s.control.save({"identity": owned, "pending": {"sent_at": old}})
        await s.control.prepare_cooldown(NOW)
        limits = s.store.data["command_rate_limits"]
        assert expired_key not in limits
        assert set(limits) == {
            owned_key, recent_key, future_key, malformed_key, oversized_at, oversized_interval,
            "daikin", control_key(identity), PRUNED_TIMING_KEY,
        }
        prune_time = ahead if prior_clock == "ahead" else NOW.timestamp()
        assert limits[PRUNED_TIMING_KEY] == {"checked_at": prune_time, "interval_seconds": 86400}
        if prior_clock != "ahead":
            # On a stable clock, remapping a retired identity does not restart its wait.
            await s.control.save({})
            s.registry[ENTITY].device_id = "old"
            remapped = await s.control.prepare_cooldown(NOW)
            assert remapped["attempted_at"] is None

    asyncio.run(run())


def action_for_zero(s):
    """Construct zero-export intent while feedback already matches it."""
    s.states[ENTITY] = limit_state()
    requested = action(s)
    s.states[ENTITY] = limit_state(0)
    return requested


def test_new_matching_feedback_before_dispatch_is_unsent_and_unattributed(setup):
    async def run():
        s = setup
        original = s.store.async_flush

        async def changed():
            await original()
            s.states[ENTITY] = limit_state(0)

        s.store.async_flush = changed
        result = await s.control.execute(action(s), NOW)
        assert result == (OutcomeResult.REJECTED, "external_export_limit_changed", False)
        assert not s.calls
        assert not s.store.data["execution_audit"]
        assert not s.control.state.get("baseline")
        assert s.control.cooldown(NOW)["next_eligible_change_at"] is None
        assert s.control.cooldown(NOW)["last_change_observed_at"] is None
    asyncio.run(run())


@pytest.mark.parametrize("failure,reason", [
    ("readback_stale", "export_limit_readback_stale"),
    ("readback_future", "export_limit_readback_stale"),
    ("tariff_stale", "export_tariff_stale"),
    ("unsupported", "export_limit_unsupported"),
    ("service", "export_limit_services_unavailable"),
    ("target", "export_limit_target_invalid"),
])
def test_deadline_never_overrides_latest_evidence_blockers(setup, failure, reason):
    from custom_components.ha_energy_planner.executor import Executor
    from custom_components.ha_energy_planner.planner import DryRunPlanner
    from custom_components.ha_energy_planner.preflight import production_evidence_fingerprint

    async def run():
        s = setup
        opts = {**OPTIONS, CONF_DRY_RUN: False}
        s.store.data["production"]["dry_run_evidence_fingerprint"] = production_evidence_fingerprint(DATA, opts)
        executor = Executor(s.store, hass=s.hass, entry_data=DATA, options=opts)
        s.mode["value"] = "confirm"
        await s.control.execute(action(s), NOW)
        requested = latest_action(s, False)
        now = move(s, 300)
        if failure == "readback_stale":
            s.states[ENTITY].attributes["last_successful_readback"] = now.timestamp() - 601
        elif failure == "readback_future":
            s.states[ENTITY].attributes["last_successful_readback"] = now.timestamp() + 1
        elif failure == "tariff_stale":
            s.states["sensor.export_price"].last_updated = now - timedelta(minutes=31)
        elif failure == "unsupported":
            s.states[ENTITY].state = "unsupported"
        elif failure == "service":
            s.hass.services.has_service = lambda *args: False
        elif failure == "target":
            s.registry[ENTITY].platform = "other"
        assert executor._export_limit_rejection_reason(requested, now) == reason
        ctx = context(runtime.evidence(s.hass, DATA, opts, now))
        ctx.created_at = now
        await executor.async_evaluate(DryRunPlanner(opts).create_plan(ctx), ctx)
        assert len(s.calls) == 1
    asyncio.run(run())


def test_cooldown_wakeup_diagnostics_and_calendar_show_deferred_plan(setup, monkeypatch):
    from test_coordinator import _coordinator_for_runtime_services

    from custom_components.ha_energy_planner import coordinator as coordinator_module
    from custom_components.ha_energy_planner.calendar import _calendar_events
    from custom_components.ha_energy_planner.plan_presentation import export_limit_status
    from custom_components.ha_energy_planner.planner import DryRunPlanner
    from custom_components.ha_energy_planner.sensor import _next_actions_attrs

    async def run():
        s = setup
        s.mode["value"] = "confirm"
        await s.control.execute(action(s), NOW)
        latest_action(s, False)
        owner = _coordinator_for_runtime_services(entry_data=DATA, options=OPTIONS, hass=s.hass)
        owner.store = s.store
        owner._export_boundary_cancel = None
        owner._listener_tasks = set()
        s.hass.async_create_task = asyncio.create_task
        owner.data = DryRunPlanner(OPTIONS).create_plan(context(runtime.evidence(s.hass, DATA, OPTIONS, NOW)))
        timing = s.control.cooldown(NOW)
        callbacks, cancelled = [], []
        monkeypatch.setattr(coordinator_module, "monotonic", lambda: 100.0)
        monkeypatch.setattr(coordinator_module, "async_call_later", lambda hass, delay, cb: (
            callbacks.append((delay, cb)) or (lambda: cancelled.append(True))))
        owner._schedule_export_boundary({**owner.data.device_plans[EXPORT_ASSET], **timing})
        assert callbacks[-1][0] == 300
        # Restoration still receives a wakeup with disabled policy and no tariff blocks.
        owner._schedule_export_boundary(timing)
        assert len(callbacks) == 1 and not cancelled
        status = export_limit_status(owner)
        assert not status["ready"] and status["reason"] == "export_limit_change_rate_limited"
        assert status["last_change_observed_at"] == NOW.timestamp()
        attrs = _next_actions_attrs(owner)["export_limit"]
        assert attrs["next_eligible_change_at"] == timing["next_eligible_change_at"]
        events = _calendar_events(owner)
        assert events and all("deferred" in event.summary for event in events)
        assert all("Next eligible setting change:" in event.description for event in events)
        assert all("export_limit_change_rate_limited" in event.description for event in events)
        callbacks[-1][1](NOW + timedelta(seconds=300))
        assert owner._force_next_refresh
        assert callbacks[-1][0] == 0
        callbacks[-1][1](NOW + timedelta(seconds=300))
        assert owner._pending_refresh_trigger == "export_tariff_boundary"
        owner._schedule_export_boundary({**timing, "next_eligible_change_at": NOW.isoformat()})
        assert callbacks[-1][0] == 0
        owner._schedule_export_boundary({})
        assert owner._export_boundary_cancel is None
    asyncio.run(run())


def test_confirmation_window_wakes_reconciliation_without_new_readback(setup, monkeypatch):
    from test_coordinator import _coordinator_for_runtime_services

    from custom_components.ha_energy_planner import coordinator as coordinator_module
    from custom_components.ha_energy_planner.planner import DryRunPlanner

    async def run():
        s = setup
        s.mode["value"] = "timeout"
        owner = _coordinator_for_runtime_services(entry_data=DATA, options=OPTIONS, hass=s.hass)
        owner.store = s.store
        owner._export_boundary_cancel = None
        owner._async_reconcile_vehicle_ownership = AsyncMock()
        callbacks = []
        monkeypatch.setattr(coordinator_module, "async_call_later", lambda hass, delay, cb: (
            callbacks.append((delay, cb)) or (lambda: None)))
        owner._schedule_export_boundary({"ownership": {"pending": {"sent_at": "invalid"}}})
        assert not callbacks

        async def evaluate(plan, _context, *, plan_is_current=None):
            requested = plan.actions[0]
            await s.control.execute(requested, NOW)
            return requested

        owner.executor.async_evaluate = evaluate
        evidence = runtime.evidence(s.hass, DATA, OPTIONS, NOW)
        ctx = context(evidence)
        plan = owner.data = DryRunPlanner(OPTIONS).create_plan(ctx)
        owner._schedule_export_boundary(evidence)
        assert callbacks[-1][0] == 1200
        assert await owner._async_execute_plan_if_current(0, plan, ctx, OPTIONS)
        assert callbacks[-1][0] == 600
        now = move(s, 600)
        owner._schedule_export_boundary({"ownership": s.control.state})
        assert callbacks[-1][0] == 0
        callbacks[-1][1](now)
        assert owner._export_boundary_followup_due
        assert owner._force_next_refresh
        assert callbacks[-1][0] == 0
        owner._schedule_export_boundary({"ownership": s.control.state})
        assert owner._export_boundary_cancel is None
        assert await s.control.reconcile(now) == "export_limit_unconfirmed"
        owner._schedule_export_boundary({"ownership": s.control.state})
        assert owner._export_boundary_cancel is None
        assert len(s.calls) == 1

    asyncio.run(run())


def test_confirmation_deadline_invalidates_reconciliation_already_waiting_to_publish(setup, monkeypatch):
    from test_coordinator import _coordinator_for_runtime_services

    from custom_components.ha_energy_planner import coordinator as coordinator_module

    async def run():
        s = setup
        await s.control.execute(action(s), NOW)
        move(s, 599)
        owner = _coordinator_for_runtime_services(entry_data=DATA, options=OPTIONS, hass=s.hass)
        owner.store = s.store
        owner._export_boundary_cancel = None
        owner._schedule_debounced_refresh = Mock()
        s.hass.async_create_task = asyncio.create_task
        callbacks = []
        monkeypatch.setattr(coordinator_module, "async_call_later", lambda hass, delay, cb: (
            callbacks.append((delay, cb)) or (lambda: None)))
        owner._schedule_export_boundary({"ownership": s.control.state})
        assert callbacks[-1][0] == 1
        reconciled = asyncio.Event()
        original = owner._async_reconcile_export_limit

        async def reconcile(*args):
            result = await original(*args)
            reconciled.set()
            return result

        owner._async_reconcile_export_limit = reconcile
        async with owner._planner_lock:
            task = owner._admit_export_reconciliation()
            assert task is not None
            await reconciled.wait()
            s.clock["now"] = NOW + timedelta(seconds=600)
            callbacks[-1][1](s.clock["now"])
        await task
        assert owner._export_reconciled_for is None
        followup = owner._admit_export_reconciliation()
        assert followup is not None
        await followup
        assert s.control.state["pause"] == "export_limit_unconfirmed"
        assert len(s.calls) == 1

    asyncio.run(run())


def test_earlier_export_wakeup_does_not_drop_timeout_crossed_during_planning(setup, monkeypatch):
    from test_coordinator import _coordinator_for_runtime_services

    from custom_components.ha_energy_planner import coordinator as coordinator_module

    async def run():
        s = setup
        await s.control.execute(action(s), NOW)
        owner = _coordinator_for_runtime_services(entry_data=DATA, options=OPTIONS, hass=s.hass)
        owner.store = s.store
        owner._export_boundary_cancel = None
        owner._schedule_debounced_refresh = Mock()
        s.hass.async_create_task = asyncio.create_task
        callbacks = []
        monkeypatch.setattr(coordinator_module, "async_call_later", lambda hass, delay, cb: (
            callbacks.append((delay, cb)) or (lambda: None)))
        owner._schedule_export_boundary({
            "ownership": s.control.state, "blocks": [{"end": (NOW + timedelta(seconds=590)).isoformat()}],
        })
        assert callbacks[-1][0] == 590
        callbacks[-1][1](move(s, 590))
        move(s, 599)
        await owner._admit_export_reconciliation()
        assert not owner._export_reconciled_for.confirmation_due
        assert owner._export_boundary_at is None
        s.clock["now"] = NOW + timedelta(seconds=601)
        owner._schedule_export_boundary({"ownership": s.control.state})
        assert callbacks[-1][0] == 0
        callbacks[-1][1](s.clock["now"])
        await owner._admit_export_reconciliation()
        assert s.control.state["pause"] == "export_limit_unconfirmed"

    asyncio.run(run())


@pytest.mark.parametrize("stamp", ["invalid", None, float("nan"), NOW.timestamp() + 86400])
@pytest.mark.parametrize("prior_timeout", [False, True])
def test_invalid_pending_request_time_requires_fresh_match_before_new_budget(setup, stamp, prior_timeout):
    async def run():
        s = setup
        await s.control.execute(action(s), NOW)
        if prior_timeout:
            assert await s.control.reconcile(move(s, 600)) == "export_limit_unconfirmed"
        s.store.data["ownership"][EXPORT_ASSET]["pending"]["sent_at"] = stamp
        now = move(s, 601 if prior_timeout else 1)
        assert await s.control.reconcile(now) == "export_limit_pending"
        assert s.control.state["pending"]["request_clock_recovered"]
        assert len(s.calls) == 1
        s.states[ENTITY] = limit_state(0, readback=now.timestamp())
        assert await s.control.reconcile(now) is None
        audit = s.store.data["execution_audit"][-1]
        assert audit["reason"] == ("export_limit_confirmed_late" if prior_timeout else "export_limit_confirmed")
        assert "request_sent_at" not in audit["post_state"]
        assert s.control.cooldown(now)["next_eligible_change_at"] == (now + timedelta(seconds=300)).isoformat()
        assert not (await s.control.restore(move(s, 900 if prior_timeout else 300)))[2]
        assert len(s.calls) == 1
    asyncio.run(run())


def test_real_store_flushes_reservation_before_service_and_retains_after_reload(setup, monkeypatch):
    from test_storage import FakeStore

    from custom_components.ha_energy_planner import storage as storage_module

    async def run():
        s = setup
        monkeypatch.setattr(storage_module, "Store", FakeStore)
        monkeypatch.setattr(FakeStore, "loaded_by_key", None)
        monkeypatch.setattr(FakeStore, "saved", None)
        store = storage_module.PlannerStore(s.hass, "export-entry")
        control = runtime.ExportLimitControl(s.hass, store, DATA)
        original_call = s.hass.services.async_call
        s.store.flushes = 1
        key = control_key(runtime.target_identity(s.hass, ENTITY))

        async def call(*args, **kwargs):
            saved = FakeStore.saved
            assert saved["ownership"][EXPORT_ASSET]["pending"]
            assert saved["command_rate_limits"][key]["attempted_at"] == NOW.timestamp()
            await original_call(*args, **kwargs)

        s.hass.services.async_call = call
        # A coordinator may batch ordinary saves; dispatch must force them out.
        async with store.async_delay_save():
            await control.execute(action(s), NOW)
        s.states[ENTITY] = limit_state(0)
        await control.reconcile(NOW)
        monkeypatch.setattr(FakeStore, "loaded", json.loads(json.dumps(FakeStore.saved)))
        reloaded = storage_module.PlannerStore(s.hass, "export-entry")
        await reloaded.async_load()
        clone = runtime.ExportLimitControl(s.hass, reloaded, DATA)
        assert not (await clone.restore(move(s, 299)))[2]
        assert reloaded.data["command_rate_limits"][key]["confirmed_at"] == NOW.timestamp()
        assert len(s.calls) == 1
    asyncio.run(run())


def test_slow_durable_dispatch_rejects_pre_dispatch_readback(setup):
    async def run():
        s = setup
        requested = action(s)
        original = s.store.async_flush

        async def delayed():
            await original()
            move(s, 240)

        async def call(*args, **kwargs):
            s.calls.append(args)
            s.states[ENTITY] = limit_state(0, readback=(NOW + timedelta(seconds=100)).timestamp())

        s.store.async_flush = delayed
        s.hass.services.async_call = call
        assert (await s.control.execute(requested, NOW))[2]
        assert s.control.state["pending"]["confirmation_not_before"] == (NOW + timedelta(seconds=240)).timestamp()
        assert not s.control.cooldown(s.clock["now"])["last_change_observed_at"]
        assert await s.control.reconcile(s.clock["now"]) == "export_limit_pending"
        s.store.async_flush = original
        await s.control.reconcile(move(s, 250))
        assert s.control.cooldown(s.clock["now"])["next_eligible_change_at"] == (
            NOW + timedelta(seconds=550)).isoformat()
        assert len(s.calls) == 1
    asyncio.run(run())


def test_crash_with_reserved_request_requires_new_read_after_restart(setup):
    async def run():
        s = setup
        await s.control.execute(action(s), NOW)
        # Simulate the last durable generation before crossing the service.
        s.store.data["ownership"][EXPORT_ASSET]["pending"]["confirmation_not_before"] = None
        s.store.data = json.loads(json.dumps(s.store.data))
        clone = runtime.ExportLimitControl(s.hass, s.store, DATA)
        now = move(s, 100)
        s.states[ENTITY] = limit_state(0, readback=NOW.timestamp())
        assert await clone.reconcile(now) == "export_limit_pending"
        assert not clone.cooldown(now)["last_change_observed_at"]
        now = move(s, 101)
        assert await clone.reconcile(now) is None
        assert clone.cooldown(now)["next_eligible_change_at"] == (now + timedelta(seconds=300)).isoformat()
        assert not (await clone.restore(move(s, 400)))[2]
        assert len(s.calls) == 1
    asyncio.run(run())


@pytest.mark.parametrize("restore", [False, True])
def test_stricter_interval_edit_during_flush_blocks_dispatch(setup, restore):
    async def run():
        s = setup
        s.mode["value"] = "confirm"
        await s.control.execute(action(s), NOW)
        requested = latest_action(s, False)
        move(s, 300)
        original = s.store.async_flush

        async def edited():
            await original()
            s.control.options[CONF_COMMAND_RATE_LIMIT_SECONDS] = 600

        s.store.async_flush = edited
        result = (await s.control.restore(s.clock["now"]) if restore
                  else await s.control.execute(requested, s.clock["now"]))
        assert result[1:] == ("export_limit_change_rate_limited", False)
        assert len(s.calls) == 1
        assert not s.control.state.get("pending")
        assert s.control.state["baseline"] == {"watts": None, "slew_rate": 100.0}
    asyncio.run(run())


def test_late_external_settlement_cannot_shorten_uncertain_request_wait(setup):
    async def run():
        s = setup
        await s.control.execute(action(s), NOW)
        interrupted = deepcopy(s.control.state)
        now = move(s, 254.6)
        s.states[ENTITY] = limit_state(0, slew=77, readback=now.timestamp())
        assert await s.control.reconcile(now) is None
        assert not s.control.state.get("pending") and not s.control.state.get("baseline")
        assert s.store.data["execution_audit"][-1]["result"] == "rejected"
        # This is an external settlement, not Planner-confirmed physical control.
        assert s.control.cooldown(now)["last_change_observed_at"] is None
        assert s.control.cooldown(now)["last_external_settlement_observed_at"] == now.timestamp()
        await s.control.save(interrupted)
        assert await s.control.reconcile(move(s, 255)) is None
        requested = latest_action(s, False)
        s.mode["value"] = "confirm"
        assert not (await s.control.execute(requested, move(s, 300)))[2]
        assert not (await s.control.execute(requested, move(s, 554.599)))[2]
        assert len(s.calls) == 1
        assert (await s.control.execute(requested, move(s, 554.6)))[2]
        assert len(s.calls) == 2
    asyncio.run(run())


@pytest.mark.parametrize("elapsed", [300, 301])
@pytest.mark.parametrize("with_blocks", [False, True])
@pytest.mark.parametrize("still_needed", [False, True])
def test_expiry_during_refresh_replans_once_using_latest_intent(setup, monkeypatch, elapsed, with_blocks, still_needed):
    from test_coordinator import _coordinator_for_runtime_services

    from custom_components.ha_energy_planner import coordinator as coordinator_module

    async def run():
        s = setup
        s.mode["value"] = "confirm"
        await s.control.execute(action(s), NOW)
        owner = _coordinator_for_runtime_services(entry_data=DATA, options=OPTIONS, hass=s.hass)
        owner.store = s.store
        owner._listener_tasks = set()
        s.hass.async_create_task = asyncio.create_task
        cancelled, scheduled, refreshes = [], [], []
        owner._export_boundary_cancel = lambda: cancelled.append(True)
        move(s, 299)
        captured = {**runtime.evidence(s.hass, DATA, OPTIONS, s.clock["now"]),
                    **s.control.cooldown(s.clock["now"])}
        if not with_blocks:
            captured["blocks"] = []
        assert captured["deferred"]
        # Input collection/storage can cross eligibility after evidence was captured.
        now = move(s, elapsed)
        monkeypatch.setattr(coordinator_module, "async_call_later", lambda hass, delay, cb: (
            scheduled.append((delay, cb)) or (lambda: None)))

        async def refresh():
            refreshes.append(True)
            s.states["sensor.export_price"] = price_state((1, 1) if still_needed else (-1, -1))
            s.states["sensor.export_price"].last_updated = now
            fresh = runtime.evidence(s.hass, DATA, OPTIONS, now)
            for desired in build_actions(context(fresh)):
                await s.control.execute(desired, now)
            fresh.update(s.control.cooldown(now))
            if not with_blocks:
                fresh["blocks"] = []
            owner._schedule_export_boundary(fresh)

        owner.async_refresh = refresh
        owner._schedule_export_boundary(captured)
        assert cancelled == [True]
        assert scheduled and scheduled[-1][0] == 0
        scheduled[-1][1](now)
        assert len(scheduled) == 2 and scheduled[-1][0] == 0
        scheduled[-1][1](now)
        await asyncio.sleep(0)
        assert refreshes == [True]
        assert len(s.calls) == (2 if still_needed else 1)
        assert all(delay > 0 for delay, _ in scheduled[2:])
        if still_needed:
            assert scheduled[-1][0] == 300
            assert s.calls[-1][1] == "disable_export_limit"
        elif with_blocks:
            assert scheduled[-1][0] > 0
        else:
            assert owner._export_boundary_cancel is None
    asyncio.run(run())


@pytest.mark.parametrize("baseline", [None, 3000])
@pytest.mark.parametrize("confirmed_before_crash", [False, True])
@pytest.mark.parametrize("rollback", [200, -3600])
def test_clock_repair_retains_restoration_audit_identity(setup, baseline, confirmed_before_crash, rollback):
    async def run():
        s = setup
        s.states[ENTITY] = limit_state(baseline)
        s.mode["value"] = "confirm"
        await s.control.execute(action(s), NOW)
        s.mode["value"] = "pending"
        await s.control.restore(move(s, 300))
        interrupted = deepcopy(s.control.state)
        request = interrupted["pending"]
        expected_id = f"{request['action_id']}-{request['sent_at']}"
        if confirmed_before_crash:
            now = move(s, 310)
            s.states[ENTITY] = limit_state(baseline, readback=now.timestamp())
            await s.control.reconcile(now)
        # Model the durable generation left by a crash before ownership clears.
        persisted = []
        save = s.store.async_save_ownership

        async def capture(ownership):
            export = ownership.get(EXPORT_ASSET, {})
            if export.get("pending"):
                persisted.append(deepcopy(export))
            await save(ownership)

        s.store.async_save_ownership = capture
        replay = interrupted
        original_history = (deepcopy(s.store.data["calendar_history"]["history"])
                            if confirmed_before_crash else None)
        for elapsed in (rollback, rollback - 1):
            await s.control.save(replay)
            now = move(s, elapsed)
            s.states[ENTITY] = limit_state(baseline, readback=now.timestamp())
            assert await s.control.reconcile(now) is None
            history = s.store.data["calendar_history"]["history"]
            assert len(history) == 2 and len(s.calls) == 2
            restored = [row for row in history if "Restored" in row["summary"]]
            assert len(restored) == 1 and restored[0]["uid"] == expected_id
            if original_history is not None:
                assert history == original_history
            original_history = deepcopy(history)
            # A further rollback replays the newly repaired durable request.
            replay = deepcopy(persisted[-1])
            assert replay["pending"]["audit_action_id"] == expected_id
            assert s.control.cooldown(now)["next_eligible_change_at"] == (
                now + timedelta(seconds=300)).isoformat()
    asyncio.run(run())


@pytest.mark.parametrize("confirmed_watts", [None, 0, 3000])
@pytest.mark.parametrize("price", [-0.1, 0.2])
@pytest.mark.parametrize("pv_kw", [2.0, 5.0])
def test_deferred_preview_and_cost_use_confirmed_export_limit(setup, confirmed_watts, price, pv_kw):
    from custom_components.ha_energy_planner.planner import DryRunPlanner

    async def run():
        s = setup
        s.states[ENTITY] = limit_state(confirmed_watts if confirmed_watts != 0 else None)
        s.mode["value"] = "confirm"
        await s.control.execute(action(s), NOW)
        if confirmed_watts != 0:
            assert (await s.control.restore(move(s, 300)))[0] == OutcomeResult.RESTORED
        now = s.clock["now"]
        s.states["sensor.export_price"] = price_state((price, price))
        s.states["sensor.export_price"].last_updated = now
        evidence = runtime.evidence(s.hass, DATA, OPTIONS, now)
        evidence.update(ownership=s.control.state, **s.control.cooldown(now))
        assert evidence["deferred"] and evidence["feedback"]["watts"] == confirmed_watts
        evidence.update(ready=False, reason=evidence["cooldown_reason"])
        ctx = context(evidence)
        ctx.created_at = now
        ctx.slots[0].valid_at = now
        ctx.slots[0].pv_forecast_kw = pv_kw
        ctx.slots[0].export_price = price
        calls_before = deepcopy(s.calls)
        history_before = deepcopy(s.store.data["execution_audit"])
        plan = DryRunPlanner(OPTIONS).create_plan(ctx)
        expected_export = pv_kw - 1.0
        if confirmed_watts is not None:
            expected_export = min(expected_export, confirmed_watts / 1000)
        assert plan.preview[0]["projected_grid_export_kw"] == expected_export
        assert plan.preview[0]["assumed_zero_export"] is (confirmed_watts == 0)
        assert plan.preview[0]["pv_forecast_kw"] == pv_kw
        assert plan.estimated_daily_cost == round(-expected_export * 5 / 60 * price, 4)
        assert not plan.actions
        assert s.calls == calls_before and s.store.data["execution_audit"] == history_before
    asyncio.run(run())


@pytest.mark.parametrize("price,future_limit", [(-0.1, 0), (0.2, None)])
@pytest.mark.parametrize("restoring", [False, True])
def test_confirmed_hold_ends_at_eligible_time_without_bypassing_restoration(setup, price, future_limit, restoring):
    from custom_components.ha_energy_planner.export_limit_policy import assumed_export_limit_watts

    async def run():
        s = setup
        s.mode["value"] = "confirm"
        await s.control.execute(action(s), NOW)
        s.states["sensor.export_price"] = price_state((price, price))
        current = runtime.evidence(s.hass, DATA, OPTIONS, NOW)
        current.update(ownership={**s.control.state, "restoring": restoring}, **s.control.cooldown(NOW))
        current.update(ready=False, reason="export_limit_change_rate_limited")
        ctx = context(current)
        assert assumed_export_limit_watts(ctx, NOW + timedelta(seconds=299)) == 0
        assert assumed_export_limit_watts(ctx, NOW + timedelta(seconds=300)) == (
            None if restoring else future_limit)
        assert assumed_export_limit_watts(ctx, NOW + timedelta(hours=2)) is None
        assert len(s.calls) == 1
    asyncio.run(run())


@pytest.mark.parametrize("blocker", ["upstream_pending", "uncertain_write", "stale", "invalid_deadline"])
def test_deferred_projection_does_not_invent_a_confirmed_hold(setup, blocker):
    from custom_components.ha_energy_planner.export_limit_policy import assumed_export_limit_watts, curtailment_preview

    async def run():
        s = setup
        s.mode["value"] = "confirm"
        await s.control.execute(action(s), NOW)
        if blocker == "uncertain_write":
            now = move(s, 300)
            desired = latest_action(s, False)
            s.mode["value"] = "timeout"
            assert (await s.control.execute(desired, now))[0] == OutcomeResult.PENDING
            assert s.control.state["pending"] and not s.states[ENTITY].attributes["pending"]
        else:
            now = move(s, 1)
            if blocker == "upstream_pending":
                s.states[ENTITY] = limit_state(0, pending=True, readback=now.timestamp())
            elif blocker == "stale":
                s.states[ENTITY].attributes["last_successful_readback"] = now.timestamp() - 601
        current = runtime.evidence(s.hass, DATA, OPTIONS, now)
        current.update(ownership=s.control.state, **s.control.cooldown(now))
        current.update(ready=False)
        if blocker == "invalid_deadline":
            current["next_eligible_change_at"] = "invalid"
        ctx = context(current)
        assert assumed_export_limit_watts(ctx, now) is None
        assert curtailment_preview(ctx, ctx.slots[0])["assumed_zero_export"] is False
    asyncio.run(run())


def test_future_projection_does_not_treat_service_failure_as_timing_only(setup):
    from custom_components.ha_energy_planner.export_limit_policy import assumed_export_limit_watts

    async def run():
        s = setup
        s.mode["value"] = "confirm"
        await s.control.execute(action(s), NOW)
        s.hass.services.has_service = lambda *args: False
        current = runtime.evidence(s.hass, DATA, OPTIONS, NOW)
        current.update(ownership=s.control.state, **s.control.cooldown(NOW))
        assert current["reason"] == "export_limit_services_unavailable" and current["feedback_ready"]
        ctx = context(current)
        assert assumed_export_limit_watts(ctx, NOW) == 0
        assert assumed_export_limit_watts(ctx, NOW + timedelta(seconds=300)) is None
        assert len(s.calls) == 1
    asyncio.run(run())


def test_export_hold_preserves_on_site_solar_and_import_cost(setup):
    from custom_components.ha_energy_planner.planner import DryRunPlanner

    async def run():
        s = setup
        s.mode["value"] = "confirm"
        await s.control.execute(action(s), NOW)
        current = runtime.evidence(s.hass, DATA, OPTIONS, NOW)
        current.update(ownership=s.control.state, **s.control.cooldown(NOW))
        current.update(ready=False, reason=current["cooldown_reason"])
        ctx = context(current)
        ctx.slots[0].baseline_load_forecast_kw = 6.0
        plan = DryRunPlanner(OPTIONS).create_plan(ctx)
        assert plan.preview[0]["pv_forecast_kw"] == 5.0
        assert plan.preview[0]["projected_grid_export_kw"] == 0.0
        assert plan.estimated_daily_cost == round(1.0 * 5 / 60 * 0.2, 4)
        assert len(s.calls) == 1 and not plan.actions
    asyncio.run(run())


def test_unpriced_surplus_does_not_credit_exports_or_erase_known_import_cost():
    from custom_components.ha_energy_planner.const import CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED
    from custom_components.ha_energy_planner.planner import DryRunPlanner

    ctx = context({})
    ctx.slots[0].export_price = None
    imported = deepcopy(ctx.slots[0])
    imported.valid_at = NOW + timedelta(minutes=5)
    imported.pv_forecast_kw = 0.0
    ctx.slots.append(imported)
    plan = DryRunPlanner({**OPTIONS, CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED: False}).create_plan(ctx)
    assert plan.estimated_daily_cost == round(1.0 * 5 / 60 * 0.2, 4)
    assert all("projected_grid_export_kw" not in row for row in plan.preview)


@pytest.mark.parametrize("remap_while_ahead", [False, True])
@pytest.mark.parametrize("saved_interval", [300, 600])
@pytest.mark.parametrize("configured_at_repair", [300, 1800])
def test_remapping_pruned_control_preserves_cooldown_after_clock_correction(
    setup, saved_interval, remap_while_ahead, configured_at_repair,
):
    async def run():
        s = setup
        s.control.options = {CONF_COMMAND_RATE_LIMIT_SECONDS: saved_interval}
        s.mode["value"] = "confirm"
        assert (await s.control.execute(action(s), NOW))[2]
        assert (await s.control.restore(move(s, saved_interval)))[0] == OutcomeResult.RESTORED
        assert not s.control.state
        original_device = s.registry[ENTITY].device_id
        original_key = control_key(runtime.target_identity(s.hass, ENTITY))

        s.registry[ENTITY].device_id = "gateway-b"
        await s.control.prepare_cooldown(move(s, 2 * 86400))
        assert original_key not in s.store.data["command_rate_limits"]
        s.store.data = json.loads(json.dumps(s.store.data))
        s.control = runtime.ExportLimitControl(s.hass, s.store, DATA)

        s.registry[ENTITY].device_id = original_device
        if remap_while_ahead:
            remapped = await s.control.prepare_cooldown(s.clock["now"])
            assert remapped["attempted_at"] is None
            assert remapped["interval_seconds"] == 300

        corrected_second = saved_interval + 120
        s.control.options = {CONF_COMMAND_RATE_LIMIT_SECONDS: configured_at_repair}
        repaired_interval = max(saved_interval, configured_at_repair)
        now = move(s, corrected_second)
        result = await s.control.execute(latest_action(s, True), now)
        assert result == (OutcomeResult.REJECTED, "export_limit_change_rate_limited", False)
        assert len(s.calls) == 2
        assert s.control.cooldown(now)["next_eligible_change_at"] == (
            now + timedelta(seconds=repaired_interval)
        ).isoformat()
        s.store.data = json.loads(json.dumps(s.store.data))
        s.control = runtime.ExportLimitControl(s.hass, s.store, DATA)
        assert s.control.cooldown(now)["next_eligible_change_at"] == (
            now + timedelta(seconds=repaired_interval)
        ).isoformat()
        just_before = move(s, corrected_second + repaired_interval - 1)
        assert not (await s.control.execute(latest_action(s, True), just_before))[2]
        later = move(s, corrected_second + repaired_interval)
        assert (await s.control.execute(latest_action(s, True), later))[2]

    asyncio.run(run())


def test_export_tariff_reuses_validation_but_rechecks_time_confidence_and_replacement(setup, monkeypatch):
    s = setup
    parse = Mock(wraps=export_limit_policy._parse_blocks)
    monkeypatch.setattr(export_limit_policy, "_parse_blocks", parse)
    raw = price_state((-0.1, 0.2, 0.3))
    raw.attributes["confidence"] = 0.8
    s.states["sensor.export_price"] = State("sensor.export_price", raw.state, raw.attributes, last_updated=NOW)

    cache = export_limit_policy.ExportTariffCache()

    def current(now, **options):
        return runtime.current_tariff_blocks(s.hass, "sensor.export_price", options, now, preflight_cache=cache)

    blocks, issue = current(NOW)
    assert issue is None and blocks[0]["watts"] == 0
    blocks[0]["watts"] = 800  # Consumers cannot modify the cached source.
    assert current(NOW)[0][0]["watts"] == 0
    assert current(NOW + timedelta(minutes=20))[0][0]["watts"] is None
    assert current(NOW + timedelta(minutes=31))[1] == "export_tariff_stale"
    assert current(NOW, minimum_tariff_confidence=90)[1] == "export_tariff_confidence_low"
    parse.assert_called_once()
    raw.attributes["forecasts"][0]["duration"] = 30
    assert current(NOW)[0][0]["watts"] == 0
    assert parse.call_count == 2
    raw.attributes["forecasts"].pop()
    assert current(NOW)[0][0]["watts"] == 0
    assert parse.call_count == 3
    raw = price_state((0.2, -0.1))
    s.states["sensor.export_price"] = State("sensor.export_price", raw.state, raw.attributes, last_updated=NOW)
    assert current(NOW)[0][0]["watts"] is None
    assert parse.call_count == 4


@pytest.mark.parametrize(("revised_price", "issue"), [(False, "export_tariff_invalid"), (0.0, None)])
def test_export_tariff_cache_revalidates_a_nested_price_type_change(setup, monkeypatch, revised_price, issue):
    entity_id = DATA[CONF_AMBER_EXPORT_PRICE]
    raw = price_state((0, 0.2))
    row = raw.attributes["forecasts"][0]
    row["prediction"] = {"per_kwh": row.pop("per_kwh")}
    state = State(entity_id, raw.state, raw.attributes, last_updated=NOW)
    setup.states[entity_id] = state
    parse = Mock(wraps=export_limit_policy._parse_blocks)
    monkeypatch.setattr(export_limit_policy, "_parse_blocks", parse)

    cache = export_limit_policy.ExportTariffCache()

    def current():
        return runtime.current_tariff_blocks(setup.hass, entity_id, OPTIONS, NOW, preflight_cache=cache)

    original = current()
    assert original[1] is None and original[0][0]["price"] == 0
    assert current() == original
    parse.assert_called_once()

    row["prediction"]["per_kwh"] = revised_price
    assert setup.states[entity_id] is state
    blocks, reason = current()
    assert reason == issue
    assert blocks == (original[0] if issue is None else [])
    assert parse.call_count == 2
