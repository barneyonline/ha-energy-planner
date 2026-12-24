"""Recovery alerts follow confirmed device outcomes and current plan evidence."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import CoreState
from test_executor import FakeHass, FakeStore, _arm_store, _capture_startup_callbacks, _context

from custom_components.ha_energy_planner.const import DEFAULT_OPTIONS
from custom_components.ha_energy_planner.ev_adapter import EVCommandResult, NativeEVStopEvidence
from custom_components.ha_energy_planner.executor import Executor
from custom_components.ha_energy_planner.models import (
    ActionAsset,
    ActionKind,
    EnergyPlan,
    InputHealth,
    OutcomeResult,
    PlanAction,
    PlannerMode,
)


def _plan(*, infeasible: bool = False) -> EnergyPlan:
    now = datetime.now(UTC)
    return EnergyPlan(
        plan_id="plan", created_at=now, horizon_hours=12, interval_minutes=15,
        status="current", health=InputHealth.HEALTHY, mode=PlannerMode.ACTIVE_HEALTHY,
        summary="test", confidence=1.0, estimated_daily_cost=None,
        actions=[PlanAction(
            "stop", "plan", now - timedelta(minutes=1), now + timedelta(minutes=15),
            ActionAsset.EV, ActionKind.EV_SCHEDULE,
            {"charging_required_now": False, "infeasible": infeasible, "target_soc_percent": 80, "ready_by": "08:00"},
            [], [], None, 1.0,
        )], preview=[],
    )


def _alerts(hass: FakeHass, service: str) -> list[str]:
    return [data["notification_id"] for domain, name, data in hass.services.calls
            if domain == "persistent_notification" and name == service]


def _alert_messages(hass: FakeHass) -> list[str]:
    return [data["message"] for domain, name, data in hass.services.calls
            if domain == "persistent_notification" and name == "create"]


def _executor() -> Executor:
    executor = Executor(
        FakeStore(), hass=FakeHass({"switch.ev": "off", "binary_sensor.charging": "off"}),
        entry_data={"ev_charger_entity": "switch.ev", "ev_charging_entity": "binary_sensor.charging"},
        options={**DEFAULT_OPTIONS, "planner_enabled": True, "ev_control_enabled": True,
                 "dry_run": False, "ev_confirmation_timeout_seconds": 0},
        entry_id="garage",
    )
    _arm_store(executor.store, executor)
    return executor


@pytest.mark.parametrize("manual", [False, True])
def test_confirmed_stop_clears_legacy_scoped_warning_without_another_restore(manual: bool) -> None:
    executor = _executor()
    executor.store.data["ownership"] = {"ev_smart_charging_state": {"switch.ev": "off"}}

    async def run() -> None:
        # This legacy alert predates persisted notification-failure tracking.
        if manual:
            result = await executor.async_manual_ev_charging(False, None)
            assert result.applied
        else:
            plan = _plan()
            await executor.async_evaluate(plan, _context(plan.created_at))
        assert "ha_energy_planner_restore_safe_state_ev_garage" in _alerts(executor.hass, "dismiss")
        assert not _alerts(executor.hass, "create")

    asyncio.run(run())


@pytest.mark.parametrize("manual", [False, True])
def test_safe_stop_with_failed_power_limit_restoration_retains_warning(manual: bool, monkeypatch: Any) -> None:
    executor = _executor()
    executor.store.data["ownership"] = {
        "ev_smart_charging_state": {"switch.ev": "off", "ev_power_limit_entity": 16},
    }
    restore_failed = EVCommandResult(
        False, "ev_power_limit_restore_failed", {}, {}, command_sent=True, safe_state_confirmed=True,
    )
    execute_failed = EVCommandResult(
        False, "ev_power_limit_restore_failed", {}, {}, command_sent=True, safe_state_confirmed=False,
    )

    async def fail_restore(*args: Any, **kwargs: Any) -> EVCommandResult:
        return restore_failed

    async def fail_execute(*args: Any, **kwargs: Any) -> EVCommandResult:
        return execute_failed

    monkeypatch.setattr(
        "custom_components.ha_energy_planner.ev_adapter.EVChargerAdapter.async_restore", fail_restore,
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.ev_adapter.EVChargerAdapter.async_execute", fail_execute,
    )
    confirmed_at = datetime.now(UTC)
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.ev_adapter.EVChargerAdapter.native_restore_stop_evidence",
        lambda _adapter: NativeEVStopEvidence(confirmed_at, None) if manual else None,
    )

    async def run() -> None:
        await executor._async_notify_restore(
            SimpleNamespace(result=OutcomeResult.FAILED, reason=restore_failed.reason), scope="ev",
        )
        executor.hass.services.calls.clear()
        if manual:
            await executor.async_manual_ev_charging(False, None)
        else:
            plan = _plan()
            await executor.async_evaluate(plan, _context(plan.created_at))
        assert "ha_energy_planner_restore_safe_state_ev_garage" not in _alerts(executor.hass, "dismiss")
        assert executor.store.data["restore_notification_failures"] == {"ev": ["ev"]}
        assert executor.store.data["ownership"]["ev_smart_charging_state"]["ev_power_limit_entity"] == 16

    asyncio.run(run())


def _set_notification_policy(executor: Executor, plan: EnergyPlan, policy: str) -> None:
    if policy == "notifications_disabled":
        executor.options["plan_fallback_notifications_enabled"] = False
    elif policy == "ev_disabled":
        executor.options["ev_control_enabled"] = False
    elif policy in {"dry_run", "disabled"}:
        plan.mode = PlannerMode.DRY_RUN if policy == "dry_run" else PlannerMode.DISABLED
    elif policy == "startup_grace":
        executor.notification_grace_until = datetime.now(UTC) + timedelta(minutes=10)
    else:
        raise ValueError(policy)


@pytest.mark.parametrize("policy", ["startup_grace", "dry_run", "disabled", "notifications_disabled"])
def test_startup_restore_retry_keeps_one_alert_across_plan_refreshes(policy: str, monkeypatch: Any) -> None:
    executor = _executor()
    plan = _plan()
    _set_notification_policy(executor, plan, policy)

    async def run() -> None:
        failure = SimpleNamespace(
            result=OutcomeResult.FAILED,
            reason="startup_auto_recovery:hvac_zone_restore_operator_required",
        )

        async def retry_and_refresh() -> None:
            await executor._async_notify_restore(failure, unresolved_assets={"daikin"})
            await executor.async_notify_plan_fallback(plan, [])

        if policy == "startup_grace":
            started = _capture_startup_callbacks(executor.hass, monkeypatch)
            await retry_and_refresh()
            assert not _alerts(executor.hass, "create")
            executor.hass.state = CoreState.running
            # Let the refresh overlap delivery, before HA acknowledges create.
            original = executor.hass.services.async_call

            async def dispatch(domain: str, service: str, data: dict[str, Any], blocking: bool = False) -> None:
                if service == "create":
                    await asyncio.sleep(0)
                await original(domain, service, data, blocking)

            executor.hass.services.async_call = dispatch
            await asyncio.gather(started[0](executor.hass), executor.async_notify_plan_fallback(plan, []))
        for _ in range(3):
            await retry_and_refresh()
        restore_id = "ha_energy_planner_restore_safe_state_garage"
        assert _alerts(executor.hass, "create") == [restore_id]
        assert failure.reason in _alert_messages(executor.hass)[0]
        assert restore_id not in _alerts(executor.hass, "dismiss")
        assert executor.store.data["restore_notification_failures"] == {"all": ["daikin"]}

    asyncio.run(run())


def test_partial_recovery_survives_executor_reload_and_updates_global_warning() -> None:
    executor = _executor()

    async def run() -> None:
        await executor._async_notify_restore(
            SimpleNamespace(result=OutcomeResult.FAILED, reason="ev_failed:hvac_failed"),
            unresolved_assets={"ev", "daikin"},
        )
        reloaded = Executor(executor.store, hass=executor.hass, entry_id="garage")
        executor.hass.services.calls.clear()
        await reloaded.async_resolve_restore_notifications("ev")
        assert "ha_energy_planner_restore_safe_state_garage" not in _alerts(executor.hass, "dismiss")
        message = _alert_messages(executor.hass)[0]
        assert "daikin" in message and "ev_failed" not in message
        assert executor.store.data["restore_notification_failures"] == {"all": ["daikin"]}
        await reloaded.async_release_hvac_control("recovered")
        assert "ha_energy_planner_restore_safe_state_garage" in _alerts(executor.hass, "dismiss")
        assert executor.store.data["restore_notification_failures"] == {}

    asyncio.run(run())


def test_combined_warning_keeps_guarded_asset_when_only_other_device_retries() -> None:
    executor = _executor()

    async def run() -> None:
        await executor._async_notify_restore(
            SimpleNamespace(result=OutcomeResult.FAILED, reason="ev_failed:hvac_failed"),
            unresolved_assets={"ev", "daikin"},
        )
        executor.hass.services.calls.clear()
        for _ in range(2):
            await executor._async_notify_restore(
                SimpleNamespace(result=OutcomeResult.FAILED, reason="hvac_failed"),
                unresolved_assets={"daikin"},
            )
        messages = _alert_messages(executor.hass)
        assert len(messages) == 1
        assert messages[0].endswith("Reason: unresolved_restore:ev:hvac_failed.")

    asyncio.run(run())


def test_pending_restore_keeps_warning_and_guarded_ev_restore_cannot_clear_it() -> None:
    executor = _executor()

    async def run() -> None:
        await executor._async_notify_restore(
            SimpleNamespace(result=OutcomeResult.FAILED, reason="export_limit_unconfirmed"),
            scope="enphase_export_limit",
        )
        executor.hass.services.calls.clear()
        await executor._async_notify_restore(
            SimpleNamespace(result=OutcomeResult.PENDING, reason="export_limit_pending"),
            scope="enphase_export_limit", restored_assets=set(),
        )
        assert not _alerts(executor.hass, "dismiss")
        executor.ev_restore_guard = lambda: False
        await executor.async_restore_safe_state("vehicle_session_changed")
        assert "ha_energy_planner_restore_safe_state_ev_garage" not in _alerts(executor.hass, "dismiss")

    asyncio.run(run())


def test_full_restore_clears_every_scoped_alert_and_allows_recurrence() -> None:
    executor = _executor()

    async def run() -> None:
        for scope in [None, "ev", "daikin", "enphase", "enphase_export_limit"]:
            await executor._async_notify_restore(
                SimpleNamespace(result=OutcomeResult.FAILED, reason="test"), scope=scope,
            )
        executor.hass.services.calls.clear()
        outcome = await executor.async_restore_safe_state("recovered")
        assert outcome.result == OutcomeResult.RESTORED
        assert len(_alerts(executor.hass, "dismiss")) == 5
        assert executor.store.data["restore_notification_failures"] == {}
        await executor._async_notify_restore(SimpleNamespace(result=OutcomeResult.FAILED, reason="test"), scope="ev")
        assert _alerts(executor.hass, "create") == ["ha_energy_planner_restore_safe_state_ev_garage"]

    asyncio.run(run())


def test_current_plan_updates_infeasibility_warning_before_any_execution() -> None:
    executor = _executor()
    plan = _plan(infeasible=True)

    async def run() -> None:
        await executor.async_notify_plan_fallback(plan, [])
        assert "ha_energy_planner_ev_infeasible_garage" in _alerts(executor.hass, "create")
        executor.hass.services.calls.clear()
        plan.actions[0].desired_state["optimization"] = {
            "search_status": "ev_daily_action_cap_reached", "action_limit": 10,
        }
        await executor.async_notify_plan_fallback(plan, [])
        created = [data for _, service, data in executor.hass.services.calls if service == "create"]
        assert created[0]["title"].endswith("EV action limit reached")
        plan.actions[0].desired_state["infeasible"] = False
        await executor.async_notify_plan_fallback(plan, [])
        assert "ha_energy_planner_ev_infeasible_garage" in _alerts(executor.hass, "dismiss")

    asyncio.run(run())


@pytest.mark.parametrize("policy", ["notifications_disabled", "ev_disabled", "dry_run", "disabled", "startup_grace"])
def test_notification_policy_cannot_recreate_obsolete_ev_feasibility_warning(policy: str) -> None:
    executor = _executor()
    plan = _plan(infeasible=True)
    _set_notification_policy(executor, plan, policy)

    async def run() -> None:
        await executor.async_notify_plan_fallback(plan, [])
        if policy not in {"dry_run", "disabled"}:
            await executor._async_notify_ev_infeasible(plan.actions[0])
        assert not _alerts(executor.hass, "create")
        assert "ha_energy_planner_ev_infeasible_garage" in _alerts(executor.hass, "dismiss")
        if policy != "startup_grace":
            assert "ha_energy_planner_ev_interrupted_garage" in _alerts(executor.hass, "dismiss")

    asyncio.run(run())


def test_confirmed_stop_cancels_deferred_restore_warning(monkeypatch: Any) -> None:
    executor = _executor()
    started = _capture_startup_callbacks(executor.hass, monkeypatch)

    async def run() -> None:
        await executor._async_notify_restore(
            SimpleNamespace(result=OutcomeResult.FAILED, reason="ev_failed"), scope="ev",
        )
        await executor.async_manual_ev_charging(False, None)
        executor.hass.state = CoreState.running
        await started[0](executor.hass)
        assert not _alerts(executor.hass, "create")

    asyncio.run(run())


@pytest.mark.parametrize("required", [None, 0, 5])
def test_target_completion_clears_only_obsolete_interruption_warning(required: float | None) -> None:
    executor = _executor()
    plan = _plan()
    plan.actions[0].desired_state["required_charge_percent"] = required
    asyncio.run(executor.async_notify_plan_fallback(plan, []))
    assert ("ha_energy_planner_ev_interrupted_garage" in _alerts(executor.hass, "dismiss")) is (required == 0)


def test_confirmed_unplug_retires_session_alerts_without_claiming_device_restoration() -> None:
    executor = _executor()
    asyncio.run(executor.async_release_ev_policy(unplugged=True))
    assert "ha_energy_planner_ev_interrupted_garage" in _alerts(executor.hass, "dismiss")
    assert "ha_energy_planner_ev_infeasible_garage" in _alerts(executor.hass, "dismiss")
    assert "ha_energy_planner_restore_safe_state_ev_garage" not in _alerts(executor.hass, "dismiss")


@pytest.mark.parametrize("scope", [None, "ev"])
@pytest.mark.parametrize("failure", ["exception", "service_unavailable"])
def test_failed_restore_alert_dismissal_retries_after_refresh_and_reload(
    scope: str | None, failure: str,
) -> None:
    executor = _executor()
    notification_id = "ha_energy_planner_restore_safe_state" + ("_ev" if scope else "") + "_garage"
    services = executor.hass.services
    original_call = services.async_call
    original_has_service = services.has_service
    fail = True

    async def dispatch(domain: str, service: str, data: dict[str, Any], blocking: bool = False) -> None:
        if fail and failure == "exception" and service == "dismiss" and data.get("notification_id") == notification_id:
            raise RuntimeError("temporary notification service failure")
        await original_call(domain, service, data, blocking)

    services.async_call = dispatch
    services.has_service = lambda domain, service: not (
        fail and failure == "service_unavailable" and service == "dismiss"
    ) and original_has_service(domain, service)

    async def run() -> None:
        nonlocal fail
        await executor._async_notify_restore(
            SimpleNamespace(result=OutcomeResult.FAILED, reason="ev_failed"), scope=scope, unresolved_assets={"ev"},
        )
        await executor.async_resolve_restore_notifications("ev")
        assert executor.store.data["restore_notification_failures"].get(scope or "all") == []
        fail = False
        services.calls.clear()
        reloaded = Executor(executor.store, hass=executor.hass, entry_id="garage")
        await reloaded.async_notify_plan_fallback(_plan(), [])
        assert notification_id in _alerts(executor.hass, "dismiss")
        assert executor.store.data["restore_notification_failures"] == {}

    asyncio.run(run())


@pytest.mark.parametrize("scope", [None, "ev"])
def test_same_failure_recurs_before_dismissal_is_acknowledged(scope: str | None) -> None:
    executor = _executor()
    executor.hass.services.has_service = lambda domain, service: service != "dismiss"
    failure = SimpleNamespace(result=OutcomeResult.FAILED, reason="ev_failed")

    async def run() -> None:
        await executor._async_notify_restore(failure, scope=scope, unresolved_assets={"ev"})
        await executor.async_resolve_restore_notifications("ev")
        assert executor.store.data["restore_notification_failures"][scope or "all"] == []
        await executor._async_notify_restore(failure, scope=scope, unresolved_assets={"ev"})
        await executor.async_notify_plan_fallback(_plan(), [])
        alerts = _alerts(executor.hass, "create")
        assert len(alerts) == 2
        assert alerts[0] == alerts[1]
        assert executor.store.data["restore_notification_failures"][scope or "all"] == ["ev"]

    asyncio.run(run())


def test_partial_recovery_keeps_latest_warning_when_store_flush_fails() -> None:
    executor = _executor()
    save = executor.store.async_save_restore_notification_failures

    async def interrupted_save(failures: dict[str, Any]) -> None:
        await save(failures)
        raise OSError("flush failed after updating memory")

    async def run() -> None:
        await executor._async_notify_restore(
            SimpleNamespace(result=OutcomeResult.FAILED, reason="ev_failed:hvac_failed"),
            unresolved_assets={"ev", "daikin"},
        )
        executor.hass.services.calls.clear()
        executor.store.async_save_restore_notification_failures = interrupted_save
        with pytest.raises(OSError, match="flush failed"):
            await executor._async_notify_restore(
                SimpleNamespace(result=OutcomeResult.FAILED, reason="hvac_failed"),
                restored_assets={"ev"}, unresolved_assets={"daikin"},
            )
        executor.store.async_save_restore_notification_failures = save
        await executor.async_notify_plan_fallback(_plan(), [])
        messages = _alert_messages(executor.hass)
        assert len(messages) == 1
        assert messages[0].endswith("Reason: hvac_failed.")

    asyncio.run(run())


def test_new_restore_result_supersedes_failed_update_without_intermediate_alert() -> None:
    executor = _executor()

    async def run() -> None:
        failure = SimpleNamespace(result=OutcomeResult.FAILED, reason="hvac_failed")
        await executor._async_notify_restore(failure, unresolved_assets={"daikin"})
        services = executor.hass.services
        original = services.has_service
        services.has_service = lambda domain, name: name != "create"
        await executor._async_notify_restore(
            SimpleNamespace(result=OutcomeResult.FAILED, reason="hvac_feedback_missing"),
            unresolved_assets={"daikin"},
        )
        services.has_service = original
        services.calls.clear()
        await executor._async_notify_restore(failure, unresolved_assets={"daikin"})
        await executor.async_notify_plan_fallback(_plan(), [])
        assert not _alerts(executor.hass, "create")

    asyncio.run(run())


@pytest.mark.parametrize(
    ("operation", "initial", "initial_reason", "remaining", "expected"),
    [
        ("ev_failure", {"daikin"}, "hvac_failed", ["daikin", "ev"], "ev_failed:hvac_failed"),
        ("ev_recovery", {"daikin", "ev"}, "ev_failed:hvac_failed", ["daikin"], "unresolved_restore:daikin"),
    ],
)
def test_failed_combined_alert_update_retries_without_restoring_another_asset(
    operation: str, initial: set[str], initial_reason: str, remaining: list[str], expected: str,
) -> None:
    executor = _executor()
    services = executor.hass.services
    original = services.async_call
    fail = False

    async def dispatch(domain: str, service: str, data: dict[str, Any], blocking: bool = False) -> None:
        if fail and service == "create":
            raise RuntimeError("temporary notification service failure")
        await original(domain, service, data, blocking)

    services.async_call = dispatch

    async def run() -> None:
        nonlocal fail
        await executor._async_notify_restore(
            SimpleNamespace(result=OutcomeResult.FAILED, reason=initial_reason),
            unresolved_assets=initial,
        )
        fail = True
        if operation == "ev_failure":
            await executor._async_notify_restore(
                SimpleNamespace(result=OutcomeResult.FAILED, reason="ev_failed:hvac_failed"),
                unresolved_assets={"daikin", "ev"},
            )
        else:
            assert operation == "ev_recovery"
            await executor.async_resolve_restore_notifications("ev")
        assert executor.store.data["restore_notification_failures"] == {"all": remaining}
        services.calls.clear()
        fail = False
        await executor.async_notify_plan_fallback(_plan(), [])
        updated = _alert_messages(executor.hass)
        assert len(updated) == 1
        assert updated[0].endswith(f"Reason: {expected}.")
        assert executor.store.data["restore_notification_failures"] == {"all": remaining}
        services.calls.clear()
        await executor.async_notify_plan_fallback(_plan(), [])
        assert not _alerts(executor.hass, "create")

    asyncio.run(run())


def test_refresh_retry_cannot_overwrite_a_concurrent_device_failure() -> None:
    executor = _executor()
    services = executor.hass.services
    original = services.async_call

    async def run() -> None:
        await executor._async_notify_restore(
            SimpleNamespace(result=OutcomeResult.FAILED, reason="ev_failed"), unresolved_assets={"ev"},
        )
        entered, release = asyncio.Event(), asyncio.Event()

        async def dispatch(domain: str, service: str, data: dict[str, Any], blocking: bool = False) -> None:
            if service == "dismiss" and data["notification_id"] == "ha_energy_planner_restore_safe_state_garage":
                entered.set()
                await release.wait()
            await original(domain, service, data, blocking)

        services.async_call = dispatch
        recovered = asyncio.create_task(executor.async_resolve_restore_notifications("ev"))
        await entered.wait()
        failed = asyncio.create_task(executor._async_notify_restore(
            SimpleNamespace(result=OutcomeResult.FAILED, reason="hvac_failed"), unresolved_assets={"daikin"},
        ))
        await asyncio.sleep(0)
        assert not failed.done()
        release.set()
        await asyncio.gather(recovered, failed)
        assert executor.store.data["restore_notification_failures"] == {"all": ["daikin"]}
        last = next(data for _, service, data in reversed(services.calls) if service == "create")
        assert "hvac_failed" in last["message"]

    asyncio.run(run())
