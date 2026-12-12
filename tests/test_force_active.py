"""Temporary operator control, independent recovery and hard gates."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.const import EntityCategory
from test_services import FakeHass, _coordinator

from custom_components.ha_energy_planner import coordinator as runtime
from custom_components.ha_energy_planner.ai_ownership import minimum_window
from custom_components.ha_energy_planner.button import BUTTONS
from custom_components.ha_energy_planner.models import ActionAsset, InputHealth
from custom_components.ha_energy_planner.preflight import build_preflight_report
from custom_components.ha_energy_planner.recovery_presentation import recovery_details
from custom_components.ha_energy_planner.safety import FORCED_AREAS, forced
from custom_components.ha_energy_planner.sensor import _mode_state


def owner():
    item = _coordinator()
    item.entry.options.update(planner_enabled=True, dry_run=False)
    item.hass = FakeHass(item)
    item.forced_areas = ("ev", "hvac", "enphase")
    item.pending_areas = ()
    item.recovery_since = None
    item._tearing_down = False
    item._startup_auto_recovery_authorized = False
    item._startup_recovery_wakeup = asyncio.Event()
    item._partial_warning = False
    item._recovery_retry_cancel = None
    item._schedule_debounced_refresh = Mock()
    item.store.data["production"]["dry_run_ready_cycles"] = 1
    return item


def test_force_active_is_runtime_only_and_keeps_equipment_guards():
    item = owner()
    item.ready_by = "07:00"
    item.entry.options[FORCED_AREAS] = ["ev"]
    assert FORCED_AREAS not in item.options
    assert not forced(item.entry.options, "ev")
    options = item.planner_options
    assert minimum_window(ActionAsset.EV, options) == timedelta(0)
    assert minimum_window(ActionAsset.ENPHASE, options) == timedelta(0)
    assert minimum_window(ActionAsset.DAIKIN, options) > timedelta(0)
    assert minimum_window(ActionAsset.ENPHASE_EXPORT_LIMIT, options) > timedelta(0)
    item.forced_areas = ()
    assert FORCED_AREAS not in item.planner_options


def test_force_active_requires_usable_fresh_inputs_and_ai():
    item = owner()
    item.hass.config.components = set()
    item.data.confidence_breakdown["solar"] = 0.01
    item.data.estimated_cost_horizon_hours = 1
    report = build_preflight_report(item.hass, item)
    assert report["active_control_ready"]
    assert not report["control_areas"]["normal_ready"]
    item.data.estimated_cost_horizon_hours = 0
    assert not item.effective_control
    item.data.estimated_cost_horizon_hours = 1
    item.data.health = InputHealth.UNSAFE
    assert not item.effective_control
    item.data.health = InputHealth.HEALTHY
    item.data.created_at -= timedelta(hours=1)
    assert not item.effective_control
    item.data.created_at += timedelta(hours=1)
    item.entry.options["decision_source"] = "ai"
    item.pending_areas = item.forced_areas
    assert not item.effective_control
    assert _mode_state(item) == "recovery_forced"
    item.entry.options["ai_planning_provider"] = "ai_task.schedule"
    details = recovery_details(item, datetime.now(UTC))
    assert details["ai_schedule"] == "waiting"
    assert "ai_task.schedule" in details["missing_entities"]
    assert "ai_task.schedule" in runtime.startup_recovery.dependency_reason(item, "waiting")


def test_force_active_retires_per_area_and_supervises_partial_recovery(monkeypatch):
    item = owner()
    timer = Mock()
    monkeypatch.setattr(runtime, "async_call_later", timer)
    item.data.confidence_breakdown["ev"] = 0.01
    item._observe_recovery()
    assert item.forced_areas == ("ev",)
    assert _mode_state(item) == "active_forced"
    item.data.confidence_breakdown["climate"] = 0.01
    item._observe_recovery()
    assert item.pending_areas == ("hvac",)
    assert _mode_state(item) == "active_forced_partial"
    details = recovery_details(item, datetime.now(UTC))
    assert details["ready_areas"] == ["ev", "enphase"]
    assert details["pending_areas"] == ["hvac"]
    assert "minimum_dwell" in details["bypassed_protections"]["ev"]
    item._observe_recovery()
    timer.assert_called_once()
    assert timer.call_args.args[1] == 30
    timer.call_args.args[2](datetime.now(UTC))
    item._schedule_debounced_refresh.assert_called_with(
        "pending_dependencies", mode=runtime._RefreshMode.IMMEDIATE, force=True,
    )
    item.data.confidence_breakdown["ev"] = 1
    item._observe_recovery()
    assert not item.forced_areas
    assert _mode_state(item) == "active_partial"
    item.recovery_since -= timedelta(minutes=31)
    item._async_create_listener_task = asyncio.run
    item.executor = SimpleNamespace(async_notify_startup_recovery_unsafe=AsyncMock(),
                                    async_dismiss_startup_recovery_notification=AsyncMock())
    item._observe_recovery()
    item.executor.async_notify_startup_recovery_unsafe.assert_awaited_once_with("hvac")
    assert runtime.startup_recovery.dependency_reason(item, "input") == "input (hvac)"
    item.data.confidence_breakdown["climate"] = 1
    item._observe_recovery()
    item.executor.async_dismiss_startup_recovery_notification.assert_awaited_once()
    assert _mode_state(item) == "active"
    assert item.recovery_since is None


def test_force_active_button_enables_automatic_control_and_reports_status():
    item = owner()
    item.entry.title = "Test"
    item.entry.options["dry_run"] = True
    item._mark_forced_refresh = Mock()
    item.async_set_active_control = AsyncMock()
    item.async_update_listeners = Mock()
    button = next(button for button in BUTTONS if button.key == "force_active")
    assert button.entity_category == EntityCategory.CONFIG and button.entity_registry_enabled_default
    asyncio.run(button.press_fn(item))
    item.async_set_active_control.assert_awaited_once_with(True)
    item.async_update_listeners.assert_called_once()
    item.entry.options["dry_run"] = False
    item.async_refresh = AsyncMock()
    asyncio.run(item.async_force_active())
    item.async_refresh.assert_awaited_once()
    item.async_refresh.side_effect = RuntimeError
    with pytest.raises(RuntimeError):
        asyncio.run(item.async_force_active())
    assert item.forced_areas == ()


def test_pending_request_survives_restart_without_forced_permissions():
    from test_coordinator import _coordinator_for_runtime_services

    item = _coordinator_for_runtime_services(
        entry_data={"ev_charger_entity": "switch.ev"},
        options={"planner_enabled": True, "dry_run": True, "ev_control_enabled": True},
    )
    item.hass.config_entries = SimpleNamespace(
        async_update_entry=lambda entry, options: setattr(entry, "options", options),
    )
    item.async_start_startup_auto_recovery = Mock()
    asyncio.run(item.async_force_active())
    assert item.forced_areas == ("ev",)
    assert item.automatic_control_requested and not item.active_control
    assert FORCED_AREAS not in item.entry.options
    assert FORCED_AREAS not in item.store.data["production"]
    restarted = _coordinator_for_runtime_services(
        entry_data=item.entry.data, options=item.entry.options, store_data=item.store.data,
    )
    assert asyncio.run(restarted.async_reconcile_production_evidence_contract())
    assert restarted.automatic_control_requested and not restarted.active_control
    assert FORCED_AREAS not in restarted.planner_options
    asyncio.run(item.async_set_active_control(False))
    assert not item.automatic_control_requested and not item.forced_areas


def test_force_active_diagnostics_classify_blocking_entities(monkeypatch):
    item = owner()
    get = item.hass.states.get

    def state(entity_id):
        if entity_id == "sensor.ev_soc":
            return SimpleNamespace(state="45", attributes={"restored": True})
        return get(entity_id)

    monkeypatch.setattr(item.hass.states, "get", state)
    item.hass.states.values.pop("climate.daikin")
    item.pending_areas = ("ev", "hvac")
    item.data.input_issues = ["ev_soc_entity_non_numeric", "amber_export_price_entity_stale",
                              "battery_soc_entity_unchanged", "household_load_entity_forecast_stale"]
    details = recovery_details(item, datetime.now(UTC))
    assert "climate.daikin" in details["missing_entities"]
    assert "sensor.ev_soc" in details["invalid_entities"]
    assert details["stale_entities"] == ["sensor.export_price"]
    assert "ev" not in build_preflight_report(item.hass, item)["control_areas"]["operational"]


@pytest.mark.parametrize("cancel_at", ["disarm", "options", "save", None])
def test_operator_disable_supersedes_pending_activation(cancel_at):
    from test_coordinator import _coordinator_for_runtime_services

    item = _coordinator_for_runtime_services(
        entry_data={"ev_charger_entity": "switch.ev"},
        options={"planner_enabled": True, "dry_run": True, "ev_control_enabled": True},
        store_data={"production": {"armed": True}},
    )
    item.hass.config_entries = SimpleNamespace(
        async_update_entry=lambda entry, options: setattr(entry, "options", options),
    )
    item.async_start_startup_auto_recovery = Mock()

    async def cancel_if(stage):
        if stage == cancel_at:
            item._production_arm_request = None
            item.entry.options["dry_run"] = True

    disarm = item.async_disarm_production_control
    save = item._async_update_startup_auto_recovery

    async def disarm_then_cancel(*args, **kwargs):
        await disarm(*args, **kwargs)
        await cancel_if("disarm")

    async def save_then_cancel(*args, **kwargs):
        await save(*args, **kwargs)
        await cancel_if("save")

    async def handle_options():
        if item.automatic_control_requested:
            await cancel_if("options")

    item.async_disarm_production_control = disarm_then_cancel
    item._async_update_startup_auto_recovery = save_then_cancel
    item.async_handle_options_update = handle_options
    asyncio.run(item.async_set_active_control(True))
    assert not item.active_control
    assert item.automatic_control_requested == (cancel_at is None)
    assert item.async_start_startup_auto_recovery.called == (cancel_at is None)


def test_pending_recovery_timer_cannot_restart_after_unload(monkeypatch):
    item = owner()
    timer = Mock()
    monkeypatch.setattr(runtime, "async_call_later", timer)
    item.hass.states.values.pop("sensor.ev_soc")
    item._startup_auto_recovery_authorized = True
    item._observe_recovery()
    timer.assert_not_called()
    item._startup_auto_recovery_authorized = False
    item._observe_recovery()
    item._tearing_down = True
    item._observe_recovery()
    timer.return_value.assert_called_once()
    item._schedule_debounced_refresh.reset_mock()
    timer.call_args.args[2](datetime.now(UTC))
    item._schedule_debounced_refresh.assert_not_called()
    item.store.data["production"]["startup_auto_recovery"] = {"status": "waiting_for_safe"}
    assert recovery_details(item, datetime.now(UTC))["reason"] == "waiting_for_safe"


def test_expired_override_invalidates_already_queued_plan():
    item = owner()
    item._refresh_generation = 1
    stale = {FORCED_AREAS: item.forced_areas}
    item.forced_areas = ()
    assert not asyncio.run(item._async_execute_plan_if_current(1, item.data, None, stale))


def test_force_active_does_not_expire_before_a_held_action_can_run():
    item = owner()
    now = datetime.now(UTC)
    item.store.data["ownership"] = {"enphase_profile_changed_at": now}
    item._last_decision_context = SimpleNamespace(ev_evidence={"last_transition_at": now.isoformat()})
    item._observe_recovery()
    assert item.forced_areas == ("ev", "enphase")
    assert not item.pending_areas
    item._last_decision_context.ev_evidence["last_transition_at"] = now - timedelta(hours=1)
    item._observe_recovery()
    assert item.forced_areas == ("enphase",)
    item.store.data["ownership"]["enphase_profile_changed_at"] = now - timedelta(hours=1)
    item._observe_recovery()
    assert not item.forced_areas


def test_hvac_override_does_not_reopen_ev_or_profile_recovery():
    item = owner()
    item.forced_areas = ("hvac",)
    item.data.confidence_breakdown["climate"] = 0.01
    now = datetime.now(UTC)
    item.store.data["ownership"] = {"enphase_profile_changed_at": now}
    item._last_decision_context = SimpleNamespace(ev_evidence={"last_transition_at": now})
    item._observe_recovery()
    assert item.forced_areas == ("hvac",)
    assert not item.pending_areas


def test_ai_identity_ignores_local_permission_changes_but_dispatch_does_not():
    item = owner()
    now = datetime.now(UTC)

    def identity(areas):
        shared = {"decision_source": "ai", FORCED_AREAS: areas}
        options = {**shared, "_ev_shared_options": shared}
        return runtime._decision_input_fingerprint(
            item.hass, {}, options, [], now=now, include_time_bucket=False,
        ), runtime._decision_options(options)

    initial, dispatch = identity(("ev", "enphase"))
    reduced, changed = identity(("ev",))
    assert initial and initial == reduced
    assert dispatch != changed


@pytest.mark.parametrize("disabled", [False, True])
def test_armed_startup_dispatches_after_delayed_ai_response(monkeypatch, disabled):
    from test_coordinator import _plan, _startup_recovery_report, _startup_recovery_test_coordinator

    item = _startup_recovery_test_coordinator()
    item.store.data["production"]["armed"] = True
    item.entry.options["decision_source"] = "ai"
    item.ai_planning = SimpleNamespace(async_wait_for_response=AsyncMock(return_value=True))
    item._ai_plan_current = Mock(return_value=True)
    monkeypatch.setattr(runtime.startup_recovery, "build_preflight_report", lambda *_: _startup_recovery_report(item))
    refreshes = []

    async def refresh():
        refreshes.append((item._pending_refresh_trigger, item._startup_auto_recovery_validation_active))
        if len(refreshes) == 2:
            item.data = _plan("published")
            item.entry.options["dry_run"] = disabled
            item._last_startup_auto_recovery_validation = {"committed": True, "safe": True}

    item.async_refresh = refresh
    assert asyncio.run(item._async_validate_armed_startup())[0]
    assert refreshes == [
        ("startup_auto_recovery_validation", True),
        ("startup_ai_schedule_validation", True),
        *([] if disabled else [("startup_auto_recovery_activation", False)]),
    ]


@pytest.mark.parametrize("ev_enabled", [False, True])
def test_force_active_never_grants_an_export_exception(ev_enabled):
    item = owner()
    item.entry.options.update(
        dry_run=True, enphase_export_limit_control_enabled=True, ev_control_enabled=ev_enabled,
        climate_control_enabled=False, enphase_control_enabled=False,
    )
    item._mark_forced_refresh = Mock()
    item.async_set_active_control = AsyncMock()
    asyncio.run(item.async_force_active())
    item.async_set_active_control.assert_awaited_once_with(True)
    assert item.forced_areas == (("ev",) if ev_enabled else ())


def test_provider_retry_wakes_disarmed_recovery_between_validations():
    item = owner()
    item.store.data["production"]["armed"] = False
    item._startup_auto_recovery_authorized = True
    item._startup_recovery_wakeup = asyncio.Event()
    item.ai_planning = SimpleNamespace(status="ai_response_ready")
    item._ai_result_ready()
    assert item._startup_recovery_wakeup.is_set()
    item._schedule_debounced_refresh.assert_not_called()


def test_advisory_weather_gap_does_not_block_ev_or_keep_override():
    item = owner()
    item.data.input_issues = ["advisory_weather_entity_incomplete_horizon"]
    item._observe_recovery()
    assert "ev" not in item.pending_areas
    assert "ev" not in item.forced_areas


def test_deliberate_pause_and_disarm_do_not_start_outage_warnings(monkeypatch):
    item = owner()
    item.forced_areas = ()
    timer = Mock()
    monkeypatch.setattr(runtime, "async_call_later", timer)
    now = datetime.now(UTC)
    item.recovery_since = now - timedelta(minutes=45)
    item.store.data["control_pause"] = {"active": True, "assets": ["ev"], "until": now + timedelta(minutes=15)}
    item._observe_recovery()
    details = recovery_details(item, now)
    assert details["paused_areas"] == ["ev"]
    assert details["ready_areas"] == ["hvac", "enphase"]
    assert item.recovery_since is None and not item.pending_areas
    item.store.data["production"].update(armed=False, disarmed_reason="user_requested")
    item._observe_recovery()
    assert not item.pending_areas
    assert _mode_state(item) == "review"
    timer.assert_not_called()


def test_full_pause_silences_ai_outage_and_resume_wakes_pending_activation():
    from test_coordinator import _startup_recovery_test_coordinator

    item = _startup_recovery_test_coordinator()
    item.store.data["control_pause"] = {
        "active": True, "assets": ["all"], "until": datetime.now(UTC) + timedelta(hours=1),
    }
    item.async_request_refresh = AsyncMock()
    item._startup_recovery_wakeup = asyncio.Event()
    item._startup_recovery_wakeup.set()
    item._async_run_startup_auto_recovery_validation = AsyncMock(
        return_value=(False, "validation_ai_schedule_unavailable"),
    )

    async def notify(reason):
        assert reason == "control_paused"
        assert not item._startup_recovery_wakeup.is_set()
        await item.async_resume_control(asset="ev")
        assert item._startup_recovery_wakeup.is_set()
        assert runtime.startup_recovery.dependency_reason(item, "ai_timeout") == "ai_timeout"
        item._startup_auto_recovery_authorized = False

    item.executor.async_notify_startup_recovery_unsafe = AsyncMock(side_effect=notify)
    asyncio.run(item._async_retry_startup_safe_recovery())
    item.executor.async_notify_startup_recovery_unsafe.assert_awaited_once()


def test_switch_away_from_unavailable_ai_wakes_pending_activation():
    from test_coordinator import _startup_recovery_test_coordinator

    item = _startup_recovery_test_coordinator()
    item._last_handled_options = {**item.entry.options, "decision_source": "ai"}
    item.entry.options["decision_source"] = "deterministic"
    item._startup_recovery_wakeup = asyncio.Event()
    item.async_refresh = AsyncMock()
    asyncio.run(item.async_handle_options_update())
    item.async_refresh.assert_awaited_once()
    assert item._startup_recovery_wakeup.is_set()


@pytest.mark.parametrize("owned, handoff", [(True, False), (False, False), (True, True)])
def test_pending_climate_permits_only_owned_release_outside_manual_handoff(monkeypatch, owned, handoff):
    from test_coordinator import _coordinated_action

    from custom_components.ha_energy_planner.models import ActionKind, PlannerMode

    item = owner()
    item.forced_areas = ()
    item.store.data["ownership"] = {"hvac_control": {"phase": "peak_coast"}} if owned else {}
    item._refresh_generation = 1
    item._schedule_export_retry = Mock()
    item._automatic_hvac_command_allowed = lambda: not handoff
    item._async_reconcile_vehicle_ownership = AsyncMock()
    item.executor = SimpleNamespace(async_evaluate=AsyncMock(return_value=None))
    plan = item.data
    plan.mode = PlannerMode.ACTIVE_HEALTHY
    plan.confidence_breakdown["climate"] = 0.01
    release = _coordinated_action(plan, "release", ActionAsset.DAIKIN, ActionKind.RELEASE_HVAC)
    plan.actions = [release, _coordinated_action(plan, "start", ActionAsset.DAIKIN, ActionKind.SET_HVAC)]
    monkeypatch.setattr(runtime, "async_call_later", Mock())
    monkeypatch.setattr("custom_components.ha_energy_planner.calendar.calendar_event_records", lambda *a, **kw: [])
    item._observe_recovery()
    assert "hvac" in item.pending_areas
    assert asyncio.run(item._async_execute_plan_if_current(1, plan, None, item.options))
    assert item.executor.async_evaluate.await_args.args[0].actions == ([release] if owned and not handoff else [])
