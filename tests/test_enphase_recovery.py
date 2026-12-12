"""Enphase profile compensation, recovery and command accounting."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.core import Context
from homeassistant.util import dt as dt_util
from test_control_runtime import _command
from test_enphase_adapter import PROFILE_OPTIONS, _entry_data
from test_executor import FakeHass, FakeState, FakeStore, _arm_store

from custom_components.ha_energy_planner.action_limits import counted_attempt
from custom_components.ha_energy_planner.ai_ownership import async_finish_ends
from custom_components.ha_energy_planner.const import (
    CONF_ENPHASE_CONTROL_ENABLED,
    CONF_ENPHASE_PROFILE,
    DEFAULT_OPTIONS,
)
from custom_components.ha_energy_planner.enphase_adapter import PROFILE_SUPERSEDED, EnphaseProfileAdapter
from custom_components.ha_energy_planner.enphase_control import (
    PENDING_PROFILE,
    EnphaseControlTransaction,
    pending_profile_guard,
)
from custom_components.ha_energy_planner.executor import Executor
from custom_components.ha_energy_planner.models import ActionKind, OutcomeResult
from custom_components.ha_energy_planner.storage import _audit_entry

ENTITY = "select.enphase_profile"
BASELINE = "AI Optimisation"
TARGET = "Self Consumption"
MANUAL = "Full Backup"
NOW = datetime(2026, 12, 1, tzinfo=UTC)


class ProfileReport(FakeState):
    """Include the observation clock and optional user attribution."""

    def __init__(self, profile: str, *, manual: bool = False, assumed: bool = False) -> None:
        super().__init__(profile, {"options": [*PROFILE_OPTIONS, TARGET], "assumed_state": assumed})
        self.context = Context(user_id="operator" if manual else None)
        self.last_reported = dt_util.utcnow()
        self.last_updated = self.last_reported


def _executor(store: FakeStore, hass: FakeHass) -> Executor:
    executor = Executor(
        store,
        hass=hass,
        entry_data=_entry_data(),
        options={
            **DEFAULT_OPTIONS,
            CONF_ENPHASE_CONTROL_ENABLED: True,
            "planner_enabled": True,
            "dry_run": False,
        },
    )
    _arm_store(store, executor)
    return executor


def _transaction(store: FakeStore, hass: FakeHass) -> EnphaseControlTransaction:
    return EnphaseControlTransaction(
        store,
        EnphaseProfileAdapter(hass, _entry_data(), confirmation_attempts=1),
        dt_util.utcnow(),
    )


def test_pending_profile_recovery_uses_selector_reports_from_live_schema():
    fixture = json.loads((Path(__file__).parent / "fixtures/live_schema/enphase_profile_select.json").read_text())
    entity = fixture["entity_id"]
    recovery = fixture["recovery"]
    request = {
        "entity_id": entity, "service": "select.select_option",
        "started_at": recovery["started_at"], "baseline_report_after": recovery["started_at"],
        "previous": recovery["previous"], "requested": recovery["requested"],
    }
    for report in recovery["reports"]:
        state = ProfileReport(report["state"])
        state.attributes = report["attributes"]
        state.context = Context(**report["context"])
        state.last_updated = datetime.fromisoformat(report["last_updated"])
        state.last_reported = datetime.fromisoformat(report["last_reported"])
        adapter = EnphaseProfileAdapter(FakeHass({entity: state}), {CONF_ENPHASE_PROFILE: entity})
        result = pending_profile_guard({PENDING_PROFILE: request}, adapter, restoring=True)
        assert result.reason == report["expected_reason"]


def test_assumed_selector_cannot_verify_or_supersede_confirmed_ai_ownership():
    async def run():
        store = FakeStore()
        hass = FakeHass({ENTITY: ProfileReport(TARGET, assumed=True)})
        executor = _executor(store, hass)
        record = {
            "entity_id": ENTITY, "service": "select.select_option", "profile": TARGET, "confirmed": True,
            "end": NOW.isoformat(),
        }
        ownership = {"enphase_profile": BASELINE, "ai_control_ends": {"enphase": record}}
        store.data["ownership"] = deepcopy(ownership)
        action = _command("enphase")[0].actions[0]
        assert not executor.ai_continuation_verified(action, ownership, record, NOW)
        hass.states.values[ENTITY] = ProfileReport(MANUAL, assumed=True)
        await async_finish_ends(executor, NOW)
        assert store.data["ownership"] == ownership
        assert [call[0] for call in hass.services.calls] == ["persistent_notification"]
        hass.states.values[ENTITY] = ProfileReport(MANUAL)
        await async_finish_ends(executor, NOW)
        assert not store.data["ownership"]
        assert hass.states.get(ENTITY).state == MANUAL

    asyncio.run(run())


@pytest.mark.parametrize("manual", [True, False])
def test_enphase_rollback_protects_new_user_context_and_external_selection(manual):
    async def run():
        store = FakeStore()
        store.data["ownership"] = {"enphase_profile": "Custom Baseline", "other": True}
        hass = FakeHass({ENTITY: BASELINE})
        chosen = TARGET if manual else MANUAL

        async def supersede(domain, service, data, **kwargs):
            hass.services.calls.append(data["option"])
            hass.states.values[ENTITY] = ProfileReport(chosen, manual=manual)
            if not manual:
                raise TimeoutError

        hass.services.async_call = supersede
        result = await _transaction(store, hass).async_execute(_command("enphase")[0].actions[0])
        assert result.reason == PROFILE_SUPERSEDED
        assert result.command_sent and not result.rollback_succeeded
        assert hass.services.calls == [TARGET]
        assert store.data["ownership"] == {"other": True}

    asyncio.run(run())


@pytest.mark.parametrize("resolution", ["late", "fresh", "manual", "user_target", "superseded_before_execute"])
def test_enphase_timeout_survives_restart_and_stale_restore(resolution):
    async def run():
        store = FakeStore()
        hass = FakeHass({ENTITY: ProfileReport(BASELINE)})
        original = hass.services.async_call

        async def timeout(domain, service, data, **kwargs):
            hass.services.calls.append(data["option"])
            if data["option"] == TARGET:
                raise TimeoutError

        hass.services.async_call = timeout
        action = _command("enphase")[0].actions[0]
        result = await _transaction(store, hass).async_execute(action)
        assert not result.rollback_succeeded
        assert hass.services.calls == [TARGET, BASELINE]
        reopened = FakeStore()
        reopened.data["ownership"] = deepcopy(store.data["ownership"])
        assert reopened.data["ownership"]["enphase_profile"] == BASELINE
        executor = _executor(reopened, hass)
        hass.services.async_call = original
        rejected = await _transaction(reopened, hass).async_execute(action)
        assert not rejected.command_sent and rejected.reason == "enphase_owned_profile_unverified"
        for state in (ProfileReport(BASELINE, assumed=True), ProfileReport(BASELINE)):
            hass.states.values[ENTITY] = state
            blocked = await executor.async_restore_device_control("enphase", "test")
            assert blocked.result == OutcomeResult.FAILED
            assert PENDING_PROFILE in reopened.data["ownership"]
        assert [call for call in hass.services.calls if isinstance(call, str) or call[0] == "select"] == [
            TARGET,
            BASELINE,
        ]
        with patch.object(dt_util, "utcnow", return_value=NOW + timedelta(seconds=1)):
            chosen = {"late": TARGET, "fresh": BASELINE, "user_target": TARGET}.get(resolution, MANUAL)
            hass.states.values[ENTITY] = ProfileReport(chosen, manual=resolution == "user_target")
            if resolution == "fresh":
                previous = deepcopy(reopened.data["ownership"])
                refused = await _transaction(reopened, hass).async_execute(action, dispatch_guard=lambda: "disarmed")
                assert not refused.command_sent and reopened.data["ownership"] == previous
                replacement = "select.enphase_replacement"
                hass.states.values[replacement] = ProfileReport(MANUAL)
                with patch.dict(executor.entry_data, {CONF_ENPHASE_PROFILE: replacement}):
                    refused_restore = await executor.async_restore_device_control("enphase", "test")
                    assert refused_restore.result == OutcomeResult.FAILED
                    assert reopened.data["ownership"] == previous
            if resolution == "superseded_before_execute":
                result = await _transaction(reopened, hass).async_execute(action)
                assert not result.command_sent and result.reason == PROFILE_SUPERSEDED
            else:
                result = await executor.async_restore_device_control("enphase", "test")
                assert result.result == OutcomeResult.RESTORED
            assert hass.states.get(ENTITY).state == (BASELINE if resolution == "late" else chosen)
            assert not reopened.data["ownership"]

    with patch.object(dt_util, "utcnow", return_value=NOW):
        asyncio.run(run())


def test_enphase_accepts_fresh_baseline_and_preserves_ownership_on_unsent_failure():
    async def run():
        hass = FakeHass({ENTITY: BASELINE})
        store = FakeStore()
        previous = {"enphase_profile": "Custom Baseline", "enphase_profile_changed_at": NOW, "other": True}
        store.data["ownership"] = previous.copy()
        action = _command("enphase")[0].actions[0]

        async def cancelled():
            if PENDING_PROFILE in store.data["ownership"]:
                raise asyncio.CancelledError

        store.async_flush = cancelled
        with pytest.raises(asyncio.CancelledError):
            await _transaction(store, hass).async_execute(action)
        assert store.data["ownership"] == previous
        assert not hass.services.calls
        del store.async_flush

        async def report(domain, service, data, **kwargs):
            if data["option"] == BASELINE:
                clock.return_value = NOW + timedelta(seconds=1)
                hass.states.values[ENTITY] = ProfileReport(BASELINE)

        hass.services.async_call = report
        result = await _transaction(store, hass).async_execute(action)
        assert result.rollback_succeeded
        assert store.data["ownership"] == previous

    with patch.object(dt_util, "utcnow", return_value=NOW) as clock:
        asyncio.run(run())


def test_enphase_unconfirmed_restore_does_not_compensate_back_to_the_acquired_profile():
    async def run():
        hass = FakeHass({ENTITY: TARGET})

        async def ignore_call(domain, service, data, **kwargs):
            hass.services.calls.append(data["option"])

        hass.services.async_call = ignore_call
        result = await EnphaseProfileAdapter(hass, _entry_data(), confirmation_attempts=1).async_restore_profile(
            BASELINE
        )
        assert result.reason == "enphase_profile_restore_unconfirmed"
        assert hass.services.calls == [BASELINE]

    asyncio.run(run())


def test_enphase_conflicts_compare_previous_audit_on_same_selector():
    async def run():
        hass = FakeHass({ENTITY: MANUAL})
        store = FakeStore()
        executor = _executor(store, hass)
        plan, _ = _command("enphase")
        plan.actions[0].kind = ActionKind.RESTORE_AI
        plan.actions[0].desired_state = {"profile": BASELINE}
        await executor.async_evaluate(plan)
        entry = _audit_entry(store.data["outcomes"][-1])
        assert entry["post_state"][CONF_ENPHASE_PROFILE] == BASELINE
        store.data["execution_audit"] = [entry]
        later = NOW + timedelta(seconds=75)
        with patch.object(dt_util, "utcnow", return_value=later):
            plan, _ = _command("enphase")
            await executor.async_evaluate(plan)
            assert store.data["outcomes"][-1].result == OutcomeResult.APPLIED
            assert executor._observed_conflict_reason(plan.actions[0], later) == "external_enphase_profile_conflict"
            entry["post_state"] = {}
            assert executor._observed_conflict_reason(plan.actions[0], later) == "external_enphase_profile_conflict"
            store.data["execution_audit"].append({
                **entry, "service_target": "select.select_option:select.replacement",
                "attempted_at": (NOW + timedelta(seconds=40)).isoformat(),
            })
            assert executor._observed_conflict_reason(plan.actions[0], later) == "external_enphase_profile_conflict"
            legacy = {**entry, "post_state": {CONF_ENPHASE_PROFILE: TARGET}}
            legacy.pop("service_target")
            store.data["execution_audit"].append(legacy)
            assert executor._observed_conflict_reason(plan.actions[0], later) == "external_enphase_profile_conflict"
            store.data["execution_audit"].pop()
            entry.pop("service_target")
            assert executor._observed_conflict_reason(plan.actions[0], later) == "external_enphase_profile_conflict"
            entry["service_target"] = "select.select_option:select.replacement"
            assert executor._observed_conflict_reason(plan.actions[0], later) is None

    with patch.object(dt_util, "utcnow", return_value=NOW):
        asyncio.run(run())


def test_cancelled_service_cannot_settle_from_report_during_flush(monkeypatch):
    async def run():
        clock = [NOW]
        monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])
        store = FakeStore()
        hass = FakeHass({ENTITY: ProfileReport(BASELINE)})
        original = hass.services.async_call

        async def flush():
            if clock[0] == NOW:
                clock[0] += timedelta(seconds=1)
                hass.states.values[ENTITY] = ProfileReport(BASELINE)

        async def interrupted(*args, **kwargs):
            clock[0] += timedelta(seconds=1)
            raise asyncio.CancelledError

        store.async_flush = flush
        hass.services.async_call = interrupted
        with pytest.raises(asyncio.CancelledError):
            await _transaction(store, hass).async_execute(_command("enphase")[0].actions[0])
        hass.services.async_call = original
        executor = _executor(store, hass)
        result = await executor.async_restore_device_control("enphase", "disable")
        assert result.result == OutcomeResult.FAILED
        assert PENDING_PROFILE in store.data["ownership"]
        clock[0] += timedelta(seconds=1)
        hass.states.values[ENTITY] = ProfileReport(TARGET)
        result = await executor.async_restore_device_control("enphase", "disable")
        assert result.result == OutcomeResult.RESTORED
        assert hass.states.get(ENTITY).state == BASELINE
        assert not store.data["ownership"]

    asyncio.run(run())


def test_enphase_unsent_profile_rejection_does_not_consume_budget():
    hass = FakeHass({ENTITY: BASELINE})
    store = FakeStore()
    store.data["ownership"] = {"enphase_profile": "Unavailable custom profile"}
    executor = _executor(store, hass)
    asyncio.run(executor.async_evaluate(*_command("enphase")))
    row = _audit_entry(store.data["outcomes"][-1])
    assert not hass.services.calls and not store.data.get("command_rate_limits")
    assert row["reason"] == "enphase_profile_roles_invalid"
    assert row["result"] == "rejected" and row["command_sent"] is False
    assert not counted_attempt(row)
    assert not counted_attempt({**row, "result": "failed"})
    assert counted_attempt({**row, "result": "failed", "command_sent": True})


def test_restored_selector_supersedes_earlier_acquisition_in_conflict_checks(monkeypatch):
    async def run():
        hass = FakeHass({ENTITY: BASELINE})
        store = FakeStore()
        executor = _executor(store, hass)
        monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)
        await executor.async_evaluate(*_command("enphase"))
        monkeypatch.setattr(dt_util, "utcnow", lambda: NOW + timedelta(seconds=30))
        await executor.async_restore_device_control("enphase", "enphase_control_disabled")
        assert hass.states.get(ENTITY).state == BASELINE
        audit = store.data["execution_audit"] = [_audit_entry(outcome) for outcome in store.data["outcomes"]]
        assert sum(map(counted_attempt, audit)) == 2
        assert audit[-2]["service_target"] == ENTITY
        later = NOW + timedelta(seconds=75)
        action = _command("enphase")[0].actions[0]
        assert executor._observed_conflict_reason(action, later) is None
        hass.states.values[ENTITY] = MANUAL
        assert executor._observed_conflict_reason(action, later) == "external_enphase_profile_conflict"

    asyncio.run(run())


@pytest.mark.parametrize("visible_during_rollback", [False, True])
def test_user_selection_during_rollback_takes_precedence_over_recovery(visible_during_rollback):
    async def run():
        store = FakeStore()
        hass = FakeHass({ENTITY: ProfileReport(BASELINE)})
        calls = []
        clock = [NOW]
        manual = None

        async def timeout(domain, service, data, **kwargs):
            nonlocal manual
            calls.append(data["option"])
            if data["option"] == BASELINE:
                clock[0] += timedelta(seconds=1)
                manual = ProfileReport(TARGET, manual=True)
                if visible_during_rollback:
                    hass.states.values[ENTITY] = manual
                clock[0] += timedelta(seconds=1)
            raise TimeoutError

        with patch.object(dt_util, "utcnow", side_effect=lambda: clock[0]):
            hass.services.async_call = timeout
            result = await _transaction(store, hass).async_execute(_command("enphase")[0].actions[0])
            if visible_during_rollback:
                assert result.reason == PROFILE_SUPERSEDED
            else:
                assert PENDING_PROFILE in store.data["ownership"]
                hass.states.values[ENTITY] = manual
                await _executor(store, hass).async_restore_device_control("enphase", "disable")
            assert not store.data["ownership"]
            assert calls == [TARGET, BASELINE]
            assert hass.states.get(ENTITY).state == TARGET

    asyncio.run(run())


@pytest.mark.parametrize("rollback", [False, True])
def test_enphase_intervention_between_poll_attempts_retires_ownership(rollback, monkeypatch):
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)

    async def run():
        hass = FakeHass({ENTITY: ProfileReport(BASELINE)})
        store = FakeStore()
        calls = []

        async def select(domain, service, data, **kwargs):
            calls.append(data["option"])
            if rollback and data["option"] == TARGET:
                raise TimeoutError
            hass.states.values[ENTITY] = ProfileReport(MANUAL, manual=True)
            # A late device report can replace the user's selection before
            # the next poll. Observing the selection once must be decisive.
            asyncio.get_running_loop().call_soon(
                hass.states.values.__setitem__, ENTITY, ProfileReport(data["option"]),
            )

        hass.services.async_call = select
        adapter = EnphaseProfileAdapter(hass, _entry_data(), confirmation_attempts=2, confirmation_interval_seconds=0)
        result = await EnphaseControlTransaction(store, adapter, NOW).async_execute(_command("enphase")[0].actions[0])
        assert result.reason == PROFILE_SUPERSEDED
        assert calls == ([TARGET, BASELINE] if rollback else [TARGET])
        assert not store.data["ownership"]

    asyncio.run(run())


@pytest.mark.parametrize("interruption", ["before", "service", "after"])
def test_interrupted_profile_only_counts_an_actual_dispatch(interruption, monkeypatch):
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)

    async def run():
        store = FakeStore()
        hass = FakeHass({ENTITY: BASELINE})
        original = hass.services.async_call
        sent = False

        async def flush():
            if interruption == "before" and PENDING_PROFILE in store.data["ownership"]:
                raise asyncio.CancelledError
            if interruption == "after" and sent:
                raise OSError("cannot flush")

        async def select(*args, **kwargs):
            nonlocal sent
            sent = True
            if interruption == "service":
                raise asyncio.CancelledError
            await original(*args, **kwargs)

        store.async_flush = flush
        hass.services.async_call = select
        with pytest.raises(OSError if interruption == "after" else asyncio.CancelledError):
            await _executor(store, hass).async_evaluate(*_command("enphase"))
        assert sent is (interruption != "before")
        assert bool(store.data.get("command_rate_limits")) is sent
        assert len(store.data["outcomes"]) == int(sent)
        if sent:
            assert counted_attempt(_audit_entry(store.data["outcomes"][0]))

    asyncio.run(run())


@pytest.mark.parametrize("failed_save", ["cooldown", "pause", "outcome"])
def test_profile_attempt_is_counted_before_secondary_saves(monkeypatch, failed_save):
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)

    async def run():
        store = FakeStore()
        hass = FakeHass({ENTITY: BASELINE})

        async def fail_save(_value):
            raise OSError("cannot persist")

        async def timeout(*args, **kwargs):
            raise TimeoutError

        if failed_save == "cooldown":
            store.async_save_command_rate_limits = fail_save
        elif failed_save == "pause":
            store.async_save_control_pause = fail_save
            hass.services.async_call = timeout
        else:
            store.async_add_outcome = fail_save
        with pytest.raises(OSError):
            await _executor(store, hass).async_evaluate(*_command("enphase"))
        if failed_save == "outcome":
            assert store.data.get("command_rate_limits")
        else:
            outcome, = store.data["outcomes"]
            assert counted_attempt(_audit_entry(outcome))
            assert outcome.result == (OutcomeResult.FAILED if failed_save == "pause" else OutcomeResult.APPLIED)

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["timeout", "cancel", "save"])
def test_restore_attempt_survives_interruption_and_respects_later_choice(monkeypatch, fault):
    async def run():
        store = FakeStore()
        store.data["ownership"] = {"enphase_profile": BASELINE}
        hass = FakeHass({ENTITY: ProfileReport(TARGET)})
        original = hass.services.async_call
        save = store.async_save_ownership
        calls = []

        async def dispatch(domain, service, data, **kwargs):
            calls.append(data["option"])
            if fault == "timeout":
                raise TimeoutError
            if fault == "cancel":
                raise asyncio.CancelledError
            await original(domain, service, data, **kwargs)

        async def fail_save(_ownership):
            raise OSError("ownership unavailable")

        hass.services.async_call = dispatch
        executor = _executor(store, hass)
        if fault == "save":
            store.async_save_ownership = fail_save
        if fault == "timeout":
            result = await executor.async_restore_device_control("enphase", "disable")
            assert result.result == OutcomeResult.FAILED
        else:
            with pytest.raises(OSError if fault == "save" else asyncio.CancelledError):
                await executor.async_restore_device_control("enphase", "disable")
        counted = [row for outcome in store.data["outcomes"] if counted_attempt(row := _audit_entry(outcome))]
        assert len(counted) == 1
        assert counted[0]["service_target"] == ENTITY
        assert counted[0]["result"] == ("restored" if fault == "save" else "failed")
        if fault != "save":
            assert PENDING_PROFILE in store.data["ownership"]
            monkeypatch.setattr(dt_util, "utcnow", lambda: NOW + timedelta(seconds=1))
            hass.states.values[ENTITY] = ProfileReport(MANUAL, manual=True)
            store.async_save_ownership = save
            await _executor(store, hass).async_restore_device_control("enphase", "disable")
            assert not store.data["ownership"]
            assert hass.states.get(ENTITY).state == MANUAL
        assert calls == [BASELINE]

    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)
    asyncio.run(run())
