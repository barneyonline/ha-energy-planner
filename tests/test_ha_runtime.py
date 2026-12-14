"""Real Home Assistant contracts exercised at the minimum and current versions."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest
from homeassistant import loader
from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.helpers.icon import async_get_icons
from homeassistant.util import dt as dt_util

from custom_components.ha_energy_planner import CONFIG_SCHEMA, async_setup_entry
from custom_components.ha_energy_planner import binary_sensor as planner_binary_sensor
from custom_components.ha_energy_planner.ai_advisor import LocalAIAdvisor
from custom_components.ha_energy_planner.const import CONF_AI_TASK_ENTITY, DOMAIN
from custom_components.ha_energy_planner.coordinator import EnergyPlannerCoordinator
from custom_components.ha_energy_planner.models import (
    DecisionContext,
    EnergyPlan,
    InputHealth,
    OccupancyState,
    PlannerMode,
)
from custom_components.ha_energy_planner.storage import PlannerStore


@pytest.mark.parametrize("yaml_configured", [False, True])
def test_config_schema_reports_unsupported_yaml(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, yaml_configured: bool,
) -> None:
    """Preserve other configuration and direct domain YAML users to UI setup."""
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        config: dict[str, Any] = {"logger": {"default": "warning"}}
        if yaml_configured:
            config[DOMAIN] = {}
        try:
            assert await cv.async_validate(hass, CONFIG_SCHEMA, config) is config
            issue = ir.async_get(hass).async_get_issue("homeassistant", f"config_entry_only_{DOMAIN}")
            if yaml_configured:
                assert issue is not None
                assert issue.translation_key == "config_entry_only"
                assert issue.translation_placeholders["add_integration"].endswith(f"domain={DOMAIN}")
                assert "does not support YAML setup" in caplog.text
            else:
                assert issue is None
                assert "does not support YAML setup" not in caplog.text
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


def test_every_integration_module_imports_on_supported_home_assistant() -> None:
    component = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN
    for path in sorted(component.glob("*.py")):
        importlib.import_module(f"custom_components.{DOMAIN}.{path.stem}")


def test_home_assistant_loads_custom_entity_icon_resources(tmp_path: Path) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        loader.async_setup(hass)
        component = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN
        manifest = json.loads((component / "manifest.json").read_text(encoding="utf-8"))
        integration = loader.Integration(hass, f"custom_components.{DOMAIN}", component, manifest)
        hass.data[loader.DATA_INTEGRATIONS] = {DOMAIN: integration}
        try:
            icons = await async_get_icons(hass, "entity", [DOMAIN])
            assert icons[DOMAIN]["calendar"]["plan"]["default"] == "mdi:calendar-clock"
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


def test_real_config_entry_awaits_coordinator_unload_callbacks(tmp_path: Path) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        entry = ConfigEntry(
            domain=DOMAIN, title="Runtime contract", data={},
            options={"planner_enabled": True, "dry_run": False, "ev_control_enabled": True},
            source="user", unique_id=None, version=5, minor_version=1,
            discovery_keys=MappingProxyType({}), subentries_data=[],
        )
        coordinator = EnergyPlannerCoordinator(hass, entry, PlannerStore(hass, entry.entry_id))
        entry.runtime_data = coordinator
        coordinator._startup_auto_recovery_authorized = True
        coordinator.async_start_listeners()
        entry.async_on_unload(coordinator.async_shutdown)
        try:
            assert coordinator.pending_areas == ("ev",)
            coordinator.pending_areas = ()
            coordinator.async_update_listeners()
            assert coordinator.pending_areas == ("ev",)
            # Run HA's actual callback scheduler. A fake that simply calls a
            # coroutine function would never exercise the base shutdown flag.
            await entry._async_process_on_unload(hass)
            assert coordinator._shutdown_requested is True
            assert coordinator._tearing_down is True
            assert coordinator._boundary_cancel is None
            assert coordinator._unsub_listeners == []
        finally:
            await coordinator.async_shutdown()
            await hass.async_stop(force=True)

    asyncio.run(run())


def test_climate_ownership_sensor_is_renamed_in_place(tmp_path: Path) -> None:
    """Keep live ownership and coordinator updates through a registry rename."""
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        loader.async_setup(hass)
        hass.config_entries = ConfigEntries(hass, {})
        await hass.config_entries.async_initialize()
        entry = ConfigEntry(
            domain=DOMAIN, title="Runtime rename", data={}, options={},
            source="user", unique_id=None, version=5, minor_version=2,
            discovery_keys=MappingProxyType({}), subentries_data=[],
        )
        hass.config_entries._entries[entry.entry_id] = entry
        dr.async_setup(hass)
        await dr.async_load(hass, load_empty=True)
        await asyncio.wait_for(er.async_load(hass, load_empty=True), timeout=10)

        store = PlannerStore(hass, entry.entry_id)
        coordinator = EnergyPlannerCoordinator(hass, entry, store)
        entry.runtime_data = coordinator
        platform = EntityPlatform(
            hass=hass, logger=logging.getLogger(__name__), domain="binary_sensor",
            platform_name=DOMAIN, platform=planner_binary_sensor,
            scan_interval=timedelta(seconds=30), entity_namespace=None,
        )
        platform.async_prepare()
        try:
            assert await platform.async_setup_entry(entry)
            registry = er.async_get(hass)
            unique_id = f"{entry.entry_id}_climate_control_active"
            original_id = registry.async_get_entity_id("binary_sensor", DOMAIN, unique_id)
            assert original_id is not None
            original_registration = registry.async_get(original_id)
            assert original_registration is not None
            entity = platform.entities[original_id]
            removed = []
            entity.async_on_remove(lambda: removed.append(True))

            await store.async_save_ownership({"hvac_control": {"phase": "preconditioning"}})
            assert hass.states.is_state(original_id, STATE_ON)
            renamed_id = "binary_sensor.planner_climate_ownership"
            renamed = registry.async_update_entity(original_id, new_entity_id=renamed_id)
            await asyncio.wait_for(hass.async_block_till_done(), timeout=10)
            assert not removed
            assert renamed.id == original_registration.id
            assert renamed.unique_id == unique_id
            assert platform.entities[renamed_id] is entity
            assert hass.states.get(original_id) is None
            assert hass.states.is_state(renamed_id, STATE_ON)
            assert hass.states.get(renamed_id).attributes["phase"] == "preconditioning"

            await store.async_clear_ownership()
            assert hass.states.is_state(renamed_id, STATE_OFF)
            coordinator.last_update_success = False
            coordinator.async_update_listeners()
            assert hass.states.is_state(renamed_id, STATE_UNAVAILABLE)
            coordinator.last_update_success = True
            coordinator.async_update_listeners()
            assert hass.states.is_state(renamed_id, STATE_OFF)

            await platform.async_reset()
            assert removed == [True]
            assert not platform.entities
            assert not store._ownership_listeners
            assert not coordinator._listeners
            await store.async_save_ownership({"hvac_control": {"phase": "peak_coast"}})
            assert hass.states.is_state(renamed_id, STATE_UNAVAILABLE)
        finally:
            await platform.async_destroy()
            await hass.async_stop(force=True)

    asyncio.run(run())


def test_real_service_registry_provider_typeerror_is_not_retried(tmp_path: Path) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        calls: list[ServiceCall] = []

        async def provider(call: ServiceCall):
            calls.append(call)
            raise TypeError("provider failed after accepting the request")

        hass.services.async_register("ai_task", "generate_data", provider, supports_response=SupportsResponse.ONLY)
        hass.states.async_set("ai_task.audit_provider", "unknown")
        now = dt_util.utcnow()
        context = DecisionContext(
            created_at=now, plan_id="runtime-test", slots=[], current_battery_soc_percent=None,
            current_ev_soc_percent=None, occupancy_state=OccupancyState.UNKNOWN,
            input_health=InputHealth.DEGRADED,
        )
        plan = EnergyPlan(
            plan_id="runtime-test", created_at=now, horizon_hours=24, interval_minutes=5,
            status="current", health=InputHealth.DEGRADED, mode=PlannerMode.DRY_RUN,
            summary="Runtime contract", confidence=0, estimated_daily_cost=None, actions=[], preview=[],
        )
        try:
            result = await LocalAIAdvisor(
                hass, {CONF_AI_TASK_ENTITY: "ai_task.audit_provider"}, {}
            ).async_get_advice(context, plan)
            assert len(calls) == 1
            assert result.rejected_reason == "ai_service_failed:TypeError"
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["first_refresh", "platform_forwarding"])
def test_cancelled_setup_cleans_real_runtime_resources(tmp_path: Path, monkeypatch, stage: str) -> None:
    """Cancel at HA boundaries using a real coordinator, Store and ConfigEntry."""
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        loader.async_setup(hass)
        hass.config_entries = ConfigEntries(hass, {})
        entry = ConfigEntry(
            domain=DOMAIN, title="Runtime cancellation", data={}, options={"planner_enabled": False},
            source="user", unique_id=None, version=5, minor_version=1,
            discovery_keys=MappingProxyType({}), subentries_data=[],
        )
        entry._async_set_state(hass, ConfigEntryState.SETUP_IN_PROGRESS, None)
        reached = asyncio.Event()
        never = asyncio.Event()
        coordinators = []

        async def hold_refresh(coordinator) -> None:
            coordinators.append(coordinator)
            reached.set()
            await never.wait()

        async def hold_forwarding(manager, forwarded_entry, platforms) -> None:
            coordinators.append(forwarded_entry.runtime_data)
            reached.set()
            await never.wait()

        if stage == "first_refresh":
            monkeypatch.setattr(EnergyPlannerCoordinator, "async_config_entry_first_refresh", hold_refresh)
        monkeypatch.setattr(ConfigEntries, "async_forward_entry_setups", hold_forwarding)
        setup_task = asyncio.create_task(async_setup_entry(hass, entry))
        reached_task = asyncio.create_task(reached.wait())
        try:
            done, _ = await asyncio.wait(
                [setup_task, reached_task], timeout=10, return_when=asyncio.FIRST_COMPLETED
            )
            if setup_task in done:
                await setup_task
            assert reached_task in done
            coordinator = coordinators[0]
            if stage == "platform_forwarding":
                assert coordinator._boundary_cancel is not None
            setup_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(setup_task, timeout=10)
            assert not hasattr(entry, "runtime_data")
            assert coordinator._shutdown_requested
            assert coordinator._tearing_down
            assert coordinator._boundary_cancel is None
            assert coordinator._unsub_listeners == []
            assert coordinator.store.data["ownership"] == {}
        finally:
            reached_task.cancel()
            await asyncio.gather(reached_task, return_exceptions=True)
            if not setup_task.done():
                setup_task.cancel()
                await asyncio.gather(setup_task, return_exceptions=True)
            await hass.async_stop(force=True)

    asyncio.run(run())


@asynccontextmanager
async def _meter_listener(tmp_path: Path):
    from unittest.mock import Mock

    hass = HomeAssistant(str(tmp_path))
    meter = "sensor.house"
    entry = ConfigEntry(
        domain=DOMAIN, title="Meter recovery", data={"household_load_entity": meter, "ev_soc_entity": "sensor.soc"},
        options={"load_recovery_max_age_minutes": 1}, source="user", unique_id=None, version=5, minor_version=1,
        discovery_keys=MappingProxyType({}), subentries_data=[],
    )
    store = PlannerStore(hass, entry.entry_id)
    owner = EnergyPlannerCoordinator(hass, entry, store)
    owner._load_forecast_training_attempted = True
    owner._schedule_debounced_refresh = Mock()
    attrs = {"unit_of_measurement": "kW"}
    hass.states.async_set(meter, "1", attrs)
    owner.async_start_listeners()
    try:
        yield hass, meter, attrs, owner
    finally:
        await owner.async_shutdown()
        await hass.async_stop(force=True)


def test_first_unchanged_live_meter_report_wakes_recovery(tmp_path: Path) -> None:
    async def run() -> None:
        async with _meter_listener(tmp_path) as (hass, meter, attrs, owner):
            hass.states.async_set(meter, "1", attrs)
            owner._schedule_debounced_refresh.assert_not_called()
            old = {**attrs, "sampled_at_utc": (dt_util.utcnow() - timedelta(minutes=2)).isoformat()}
            owner.store.data["load_source_outage"] = {"entity_id": meter, "started_at": dt_util.utcnow().isoformat()}
            owner._startup_auto_recovery_authorized = True
            hass.states.async_set(meter, "1", old)
            await hass.async_block_till_done()
            assert not owner._startup_recovery_wakeup.is_set()
            hass.states.async_set(meter, "1", attrs)
            await hass.async_block_till_done()
            assert owner._startup_recovery_wakeup.is_set()
            owner._startup_auto_recovery_authorized = False
            hass.states.async_set(meter, "2", attrs)
            await hass.async_block_till_done()
            assert owner._schedule_debounced_refresh.call_args.args == ("meter_recovered",)

    asyncio.run(run())


def test_meter_reports_respect_ai_renewal_window(tmp_path: Path) -> None:
    from unittest.mock import Mock

    from custom_components.ha_energy_planner.ai_runtime import Decision
    from custom_components.ha_energy_planner.ai_schedule import Schedule

    async def run() -> None:
        async with _meter_listener(tmp_path) as (hass, meter, attrs, owner):
            now = dt_util.utcnow()
            schedule = Schedule((), "no_opportunity")
            end = now + timedelta(minutes=15)
            runtime = owner.ai_planning
            runtime.provider = "ai_task.test"
            runtime._projection_identity = "stable"
            runtime._health = InputHealth.HEALTHY
            hass.services.async_register("ai_task", "generate_data", Mock())
            hass.states.async_set(runtime.provider, "ready")
            for seconds in (0, 45):
                runtime.decision = runtime.published = Decision(
                    1, schedule, end, now + timedelta(seconds=seconds), timedelta(seconds=30),
                )
                hass.states.async_set(meter, "1", attrs)
                await hass.async_block_till_done()
                owner._schedule_debounced_refresh.assert_not_called()
            hass.states.async_set(runtime.provider, "unavailable")
            runtime.decision = runtime.published = Decision(
                1, schedule, end, now + timedelta(seconds=25), timedelta(seconds=30),
            )
            hass.states.async_set(meter, "1", attrs)
            await hass.async_block_till_done()
            owner._schedule_debounced_refresh.assert_not_called()
            hass.states.async_set(runtime.provider, "ready")
            runtime._health = InputHealth.DEGRADED
            for _ in range(2):
                hass.states.async_set(meter, "1", attrs)
                await hass.async_block_till_done()
            owner._schedule_debounced_refresh.assert_not_called()
            assert runtime.wake_at(now) == runtime.published.expires
            runtime._health = InputHealth.HEALTHY
            # The reply is being projected. Its meter clock can prompt another
            # check, but the unpublished revision cannot authorize a command.
            runtime.published = None
            hass.states.async_set(meter, "1", attrs)
            await hass.async_block_till_done()
            assert owner._schedule_debounced_refresh.call_args.args == ("meter_renewal",)
            assert not owner._schedule_debounced_refresh.call_args.kwargs["invalidate"]
            assert not runtime.valid(1, now, published_only=True)
            runtime.published = runtime.decision
            owner._schedule_debounced_refresh.reset_mock()
            owner._tearing_down = True
            hass.states.async_set(meter, "1", attrs)
            await hass.async_block_till_done()
            owner._tearing_down = False
            owner._schedule_debounced_refresh.assert_not_called()
            old = {**attrs, "sampled_at_utc": (now - timedelta(minutes=2)).isoformat()}
            hass.states.async_set(meter, "1", old)
            await hass.async_block_till_done()
            owner._schedule_debounced_refresh.reset_mock()
            hass.states.async_set(meter, "1", old)
            await hass.async_block_till_done()
            owner._schedule_debounced_refresh.assert_not_called()

    asyncio.run(run())
