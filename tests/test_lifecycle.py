"""Tests for config-entry lifecycle safety."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import CoreState

from custom_components.ha_energy_planner import (
    _async_migrate_duplicate_entity_ids,
    _async_rehydrate_all_ev_grid_reservations,
    _async_sync_planner_device,
    _async_update_listener,
    _entry_topology_signature,
    _freeze_config_value,
    _non_negative_finite_float,
    _rehydrate_ev_grid_reservation,
    async_migrate_entry,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.ha_energy_planner.const import (
    CONF_BASELINE_LOAD_FORECAST,
    CONF_BASELINE_LOAD_OBSERVED,
    CONF_EV_FALLBACK_TARGET_SOC_PERCENT,
    CONF_EV_MAX_SOC_PERCENT,
    CONF_EV_MIN_SOC_PERCENT,
    CONF_EV_SMART_CHARGING_TARGET_SOC,
    CONF_EV_SOC,
    CONF_EV_SOC_PER_KWH,
    CONF_HOUSEHOLD_LOAD,
    CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES,
    DEFAULT_OPTIONS,
    DOMAIN,
    EV_RESERVATION_EXTERNAL_BASELINE,
    EV_RESERVATION_HANDOFF_PENDING,
)
from custom_components.ha_energy_planner.coordinator import InitialHvacHandoffFailed
from custom_components.ha_energy_planner.models import OutcomeResult


@pytest.fixture(autouse=True)
def stub_migration_issue_creation(monkeypatch):
    """Unit fakes omit HA's registry; real issue lifecycle is covered in test_repairs."""
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.async_create_migration_issue", lambda *args, **kwargs: None,
    )


class FakeConfigEntries:
    """Minimal config-entry manager."""

    def __init__(
        self,
        *,
        fail_forward: bool = False,
        unload_ok: bool = True,
        entries: list[Any] | None = None,
    ) -> None:
        self.fail_forward = fail_forward
        self.unload_ok = unload_ok
        self.updated_entries: list[Any] = []
        self.forwarded: list[tuple[Any, Any]] = []
        self.unloaded: list[tuple[Any, Any]] = []
        self.reloads: list[str] = []
        self.entries = entries

    def async_update_entry(self, entry: Any, **kwargs: Any) -> None:
        self.updated_entries.append((entry, kwargs))
        if "data" in kwargs:
            entry.data = kwargs["data"]

    def async_remove_subentry(self, entry: Any, subentry_id: str) -> bool:
        for key, subentry in list(entry.subentries.items()):
            if subentry.subentry_id == subentry_id:
                entry.subentries.pop(key)
                return True
        return False

    def async_entries(self, domain: str) -> list[Any]:
        return self.entries if self.entries is not None else [FakeEntry()]

    async def async_reload(self, entry_id: str) -> None:
        self.reloads.append(entry_id)

    async def async_forward_entry_setups(self, entry: Any, platforms: Any) -> None:
        self.forwarded.append((entry, platforms))
        if self.fail_forward:
            raise RuntimeError("platform setup failed")

    async def async_unload_platforms(self, entry: Any, platforms: Any) -> bool:
        self.unloaded.append((entry, platforms))
        return self.unload_ok


@dataclass(slots=True)
class FakeHass:
    """Minimal Home Assistant object."""

    config_entries: FakeConfigEntries
    data: dict[str, Any] = field(default_factory=dict)
    state: CoreState = CoreState.running


@dataclass(slots=True)
class FakeEntry:
    """Minimal config entry."""

    entry_id: str = "test_entry"
    title: str = "Energy Planner"
    data: dict[str, Any] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=lambda: {"planner_enabled": False})
    runtime_data: Any = None
    version: int = 1
    unload_callbacks: list[Any] = field(default_factory=list)
    subentries: dict[str, Any] = field(
        default_factory=lambda: {
            "system": type("Subentry", (), {"subentry_id": "haep_system", "subentry_type": "system", "data": {}})(),
            "energy": type("Subentry", (), {"subentry_id": "haep_energy", "subentry_type": "energy", "data": {}})(),
            "climate": type("Subentry", (), {"subentry_id": "haep_climate", "subentry_type": "climate", "data": {}})(),
            "presence": type(
                "Subentry", (), {"subentry_id": "haep_presence", "subentry_type": "presence", "data": {}}
            )(),
            "enphase": type("Subentry", (), {"subentry_id": "haep_enphase", "subentry_type": "enphase", "data": {}})(),
            "ai": type("Subentry", (), {"subentry_id": "haep_ai", "subentry_type": "ai", "data": {}})(),
            "ev": type("Subentry", (), {"subentry_id": "haep_ev", "subentry_type": "ev", "data": {}})(),
        }
    )

    def async_on_unload(self, callback: Any) -> None:
        self.unload_callbacks.append(callback)

    def add_update_listener(self, listener: Any) -> Any:
        return listener


@pytest.mark.parametrize("grace,minor,expected", [(10, 1, 360), (30, 1, 360), (0, 1, 0),
                                               (720, 1, 720), (None, 1, None), ("bad", 1, "bad"), (10, 2, 10)])
def test_migration_upgrades_legacy_fallback_once(grace, minor, expected):
    entry = SimpleNamespace(entry_id="test", version=5, minor_version=minor, data={},
                            options={CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES: grace})
    manager = FakeConfigEntries()
    assert asyncio.run(async_migrate_entry(FakeHass(manager), entry)) is True
    changes = manager.updated_entries[-1][1]
    assert changes["options"][CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES] == expected
    assert changes["minor_version"] == 4


def test_config_entry_migration_uses_only_measured_legacy_load() -> None:
    manager = FakeConfigEntries()
    hass = FakeHass(manager)
    measured = FakeEntry(
        data={
            CONF_BASELINE_LOAD_FORECAST: "sensor.predicted_load",
            CONF_BASELINE_LOAD_OBSERVED: "sensor.whole_home_power",
        }
    )
    forecast_only = FakeEntry(data={CONF_BASELINE_LOAD_FORECAST: "sensor.predicted_load"})

    assert asyncio.run(async_migrate_entry(hass, measured)) is True
    assert measured.data == {CONF_HOUSEHOLD_LOAD: "sensor.whole_home_power"}
    assert manager.updated_entries[-1][1]["version"] == 5
    assert manager.updated_entries[-1][1]["options"][CONF_EV_SOC_PER_KWH] == DEFAULT_OPTIONS[CONF_EV_SOC_PER_KWH]
    assert asyncio.run(async_migrate_entry(hass, forecast_only)) is True
    assert forecast_only.data == {}


def test_config_entry_migration_updates_only_legacy_default_ev_rate() -> None:
    manager = FakeConfigEntries()
    default_rate = FakeEntry(version=2, options={CONF_EV_SOC_PER_KWH: 5.0})
    custom_rate = FakeEntry(version=2, options={CONF_EV_SOC_PER_KWH: 1.8})
    malformed_rate = FakeEntry(version=2, options={CONF_EV_SOC_PER_KWH: "unknown"})

    assert asyncio.run(async_migrate_entry(FakeHass(manager), default_rate)) is True
    assert manager.updated_entries[-1][1]["options"][CONF_EV_SOC_PER_KWH] == 2.0
    assert asyncio.run(async_migrate_entry(FakeHass(manager), custom_rate)) is True
    assert manager.updated_entries[-1][1]["options"][CONF_EV_SOC_PER_KWH] == 1.8
    assert asyncio.run(async_migrate_entry(FakeHass(manager), malformed_rate)) is True
    assert manager.updated_entries[-1][1]["options"][CONF_EV_SOC_PER_KWH] == "unknown"


def test_config_entry_migration_removes_obsolete_target_soc_fallback() -> None:
    manager = FakeConfigEntries()
    entry = FakeEntry(
        version=3,
        options={CONF_EV_FALLBACK_TARGET_SOC_PERCENT: 85, CONF_EV_SOC_PER_KWH: 1.9},
    )

    assert asyncio.run(async_migrate_entry(FakeHass(manager), entry)) is True
    assert manager.updated_entries[-1][1]["version"] == 5
    assert manager.updated_entries[-1][1]["options"] == {CONF_EV_SOC_PER_KWH: 1.9}


def test_config_entry_migration_requires_vehicle_target_for_configured_ev() -> None:
    manager = FakeConfigEntries()
    entry = FakeEntry(
        version=3,
        data={CONF_EV_SOC: "sensor.ev_soc"},
        options={CONF_EV_FALLBACK_TARGET_SOC_PERCENT: 85},
    )

    from homeassistant.exceptions import ConfigEntryError

    with pytest.raises(ConfigEntryError) as raised:
        asyncio.run(async_migrate_entry(FakeHass(manager), entry))
    assert raised.value.translation_key == "legacy_vehicle_target"
    assert manager.updated_entries == []
    assert entry.version == 3


def test_config_entry_migration_accepts_vehicle_target_from_legacy_subentry() -> None:
    manager = FakeConfigEntries()
    entry = FakeEntry(
        version=3,
        data={CONF_EV_SOC: "sensor.ev_soc"},
        options={CONF_EV_FALLBACK_TARGET_SOC_PERCENT: 85},
    )
    entry.subentries["ev"].data = {CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.vehicle_target_soc"}

    assert asyncio.run(async_migrate_entry(FakeHass(manager), entry)) is True
    assert manager.updated_entries[-1][1]["version"] == 5
    assert CONF_EV_FALLBACK_TARGET_SOC_PERCENT not in manager.updated_entries[-1][1]["options"]


def test_config_entry_migration_removes_legacy_ev_soc_limits() -> None:
    manager = FakeConfigEntries()
    entry = FakeEntry(
        version=4,
        options={CONF_EV_MIN_SOC_PERCENT: 40, CONF_EV_MAX_SOC_PERCENT: 90},
    )

    assert asyncio.run(async_migrate_entry(FakeHass(manager), entry)) is True
    assert manager.updated_entries[-1][1]["version"] == 5
    assert CONF_EV_MAX_SOC_PERCENT not in manager.updated_entries[-1][1]["options"]
    assert CONF_EV_MIN_SOC_PERCENT not in manager.updated_entries[-1][1]["options"]


def test_config_entry_migration_rejects_unknown_future_version() -> None:
    manager = FakeConfigEntries()
    entry = FakeEntry(version=6, data={CONF_BASELINE_LOAD_OBSERVED: "sensor.load"})

    assert asyncio.run(async_migrate_entry(FakeHass(manager), entry)) is False
    assert manager.updated_entries == []


class FakeStore:
    """Minimal planner store."""

    def __init__(self, hass: Any, entry_id: str | None = None, *, legacy_fallback: bool = False) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.legacy_fallback = legacy_fallback
        self.loaded = False
        self.data: dict[str, Any] = {"ownership": {}}

    async def async_load(self) -> None:
        self.loaded = True


class FakeCoordinator:
    """Minimal coordinator that records lifecycle calls."""

    last_instance: FakeCoordinator | None = None

    async def async_retry_initial_hvac_handoff(self) -> None:
        pass

    def __init__(self, hass: Any, entry: FakeEntry, store: FakeStore) -> None:
        self.hass = hass
        self.entry = entry
        self.store = store
        self.first_refresh_count = 0
        self.reconcile_count = 0
        self.start_count = 0
        self.shutdown_count = 0
        self.final_shutdown_count = 0
        self.execution_wait_count = 0
        self.refresh_wait_count = 0
        self.restore_calls: list[tuple[str, bool]] = []
        self.replan_count = 0
        self.disarm_calls: list[str] = []
        self.auto_recovery_start_count = 0
        self.auto_recovery_failure_count = 0
        self.auto_recovery_cancel_reasons: list[str] = []
        self.auto_recovery_preserve_flags: list[bool] = []
        self.automatic_control_requested = False
        self.lifecycle_calls: list[str] = []
        self.restore_outcome = SimpleNamespace(result=OutcomeResult.RESTORED)
        FakeCoordinator.last_instance = self

    async def async_config_entry_first_refresh(self) -> None:
        self.first_refresh_count += 1

    async def async_reconcile_production_evidence_contract(self) -> bool:
        self.reconcile_count += 1
        return False

    def async_start_startup_auto_recovery(self) -> None:
        self.auto_recovery_start_count += 1

    async def _async_fail_startup_recovery(self) -> None:
        self.auto_recovery_failure_count += 1

    async def async_cancel_startup_auto_recovery(
        self,
        reason: str,
        *,
        preserve_control: bool = False,
        restore_owned_state: bool = True,
        disarm_reason: str | None = None,
    ) -> None:
        self.auto_recovery_cancel_reasons.append(reason)
        self.auto_recovery_preserve_flags.append(preserve_control)
        if disarm_reason is not None:
            await self.async_disarm_production_control(disarm_reason)

    def async_start_listeners(self) -> None:
        self.start_count += 1
        self.lifecycle_calls.append("start")

    def _begin_shutdown(self) -> None:
        self.shutdown_count += 1
        self.lifecycle_calls.append("shutdown")

    async def async_shutdown(self) -> None:
        self._begin_shutdown()
        self.final_shutdown_count += 1

    async def async_wait_for_plan_execution(self) -> None:
        self.execution_wait_count += 1
        self.lifecycle_calls.append("wait_execution")

    async def async_wait_for_refresh_shutdown(self) -> None:
        self.refresh_wait_count += 1
        self.lifecycle_calls.append("wait_refresh")

    async def async_restore_safe_state(self, reason: str, *, refresh: bool = True) -> Any:
        self.restore_calls.append((reason, refresh))
        self.lifecycle_calls.append("restore")
        return self.restore_outcome

    async def async_request_replan(self) -> None:
        self.replan_count += 1

    async def async_disarm_production_control(self, reason: str) -> None:
        self.disarm_calls.append(reason)


class FakeRuntimeCoordinator:
    """Minimal runtime coordinator for update-listener tests."""

    def __init__(self) -> None:
        self.entry_update_lock = asyncio.Lock()
        self.replan_count = 0
        self.options_update_count = 0
        self.prepare_reload_count = 0

    async def async_request_replan(self) -> None:
        self.replan_count += 1

    async def async_handle_options_update(self) -> None:
        self.options_update_count += 1
        await self.async_request_replan()

    async def async_prepare_configuration_reload(self) -> None:
        self.prepare_reload_count += 1
        self._configuration_reload_handoff = True


def test_unload_restores_safe_state_without_refresh() -> None:
    coordinator = FakeCoordinator(None, FakeEntry(), FakeStore(None))
    entry = FakeEntry(runtime_data=coordinator)
    hass = FakeHass(FakeConfigEntries())

    result = asyncio.run(async_unload_entry(hass, entry))

    assert result is True
    assert coordinator.shutdown_count == 1
    assert coordinator.final_shutdown_count == 0
    assert coordinator.execution_wait_count == 1
    assert coordinator.refresh_wait_count == 1
    assert coordinator.auto_recovery_cancel_reasons == ["entry_unload", "entry_unload"]
    assert coordinator.auto_recovery_preserve_flags == [True, False]
    assert coordinator.restore_calls == [("entry_unload", False)]
    assert coordinator.disarm_calls == ["entry_unload"]
    assert coordinator.lifecycle_calls == [
        "shutdown",
        "wait_execution",
        "wait_refresh",
        "restore",
    ]
    assert not hasattr(entry, "runtime_data")
    assert len(hass.config_entries.unloaded) == 1


def test_whole_system_shutdown_preserves_automatic_ownership_and_arming() -> None:
    coordinator = FakeCoordinator(None, FakeEntry(), FakeStore(None))
    coordinator.automatic_control_requested = True
    coordinator.store.data.update(
        {
            "ownership": {"ev_smart_charging_state": {"state": "on"}},
            "production": {"armed": True},
            "ev_grid_reservation": {"active": True, "load_kw": 7.2},
        }
    )
    entry = FakeEntry(runtime_data=coordinator)
    hass = FakeHass(FakeConfigEntries(), state=CoreState.stopping)

    result = asyncio.run(async_unload_entry(hass, entry))

    assert result is True
    assert coordinator.auto_recovery_cancel_reasons == ["home_assistant_shutdown"]
    assert coordinator.auto_recovery_preserve_flags == [True]
    assert coordinator.restore_calls == []
    assert coordinator.disarm_calls == []
    assert coordinator.store.data["production"]["armed"] is True
    assert coordinator.store.data["ownership"]
    assert coordinator.store.data["ev_grid_reservation"]["active"] is True


@pytest.mark.parametrize("failed_reload", [
    None, "ordinary_recovery", "recoverable", "reconcile_retry", "reconcile_failed",
])
def test_failed_durability_drain_keeps_entry_and_restores_listeners(monkeypatch, failed_reload) -> None:
    coordinator = FakeCoordinator(None, FakeEntry(), FakeStore(None))
    coordinator._configuration_reload_handoff = failed_reload not in {None, "ordinary_recovery"}
    coordinator._startup_auto_recovery_authorized = failed_reload == "ordinary_recovery"
    entry = FakeEntry(runtime_data=coordinator)
    hass = FakeHass(FakeConfigEntries())

    async def fail_drain() -> None:
        raise OSError("reservation store unavailable")

    reconcile = coordinator.async_reconcile_production_evidence_contract

    async def reconcile_after_listener_restart() -> bool:
        assert coordinator.start_count == 1
        result = await reconcile()
        if failed_reload == "reconcile_failed" or (
            failed_reload == "reconcile_retry" and coordinator.reconcile_count == 1
        ):
            raise RuntimeError("recovery evidence store unavailable")
        return result

    monkeypatch.setattr(coordinator, "async_wait_for_refresh_shutdown", fail_drain)
    monkeypatch.setattr(coordinator, "async_reconcile_production_evidence_contract", reconcile_after_listener_restart)
    with pytest.raises(OSError, match="reservation store unavailable"):
        asyncio.run(async_unload_entry(hass, entry))

    assert entry.runtime_data is coordinator
    assert coordinator.start_count == 1
    assert coordinator._configuration_reload_handoff is False
    assert coordinator.reconcile_count == {None: 0, "ordinary_recovery": 1, "recoverable": 1}.get(failed_reload, 2)
    assert coordinator.auto_recovery_start_count == int(failed_reload in {
        "ordinary_recovery", "recoverable", "reconcile_retry",
    })
    assert coordinator.auto_recovery_failure_count == int(failed_reload == "reconcile_failed")
    assert coordinator.restore_calls == []
    assert hass.config_entries.unloaded == []


@pytest.mark.parametrize("error", [asyncio.CancelledError, OSError])
@pytest.mark.parametrize("reload_handoff", [False, True])
def test_interrupted_unload_before_shutdown_recovers_without_reattaching(monkeypatch, error, reload_handoff) -> None:
    coordinator = FakeCoordinator(None, FakeEntry(), FakeStore(None))
    coordinator._configuration_reload_handoff = reload_handoff
    coordinator._startup_auto_recovery_authorized = True
    entry = FakeEntry(runtime_data=coordinator)
    hass = FakeHass(FakeConfigEntries())

    async def interrupt_cancel(*_args, **_kwargs) -> None:
        raise error

    monkeypatch.setattr(coordinator, "async_cancel_startup_auto_recovery", interrupt_cancel)
    with pytest.raises(error):
        asyncio.run(async_unload_entry(hass, entry))

    assert entry.runtime_data is coordinator
    assert coordinator._configuration_reload_handoff is False
    assert coordinator.shutdown_count == coordinator.start_count == 0
    assert coordinator.reconcile_count == coordinator.auto_recovery_start_count == 1
    assert hass.config_entries.unloaded == []


def test_configuration_reload_handoff_is_not_cancelled_during_unload() -> None:
    coordinator = FakeCoordinator(None, FakeEntry(), FakeStore(None))
    coordinator.automatic_control_requested = True
    coordinator._configuration_reload_handoff = True
    coordinator.store.data["production"] = {
        "armed": False,
        "startup_auto_recovery": {"status": "waiting_for_safe", "successful_runs": 0},
    }
    entry = FakeEntry(runtime_data=coordinator)
    hass = FakeHass(FakeConfigEntries())

    result = asyncio.run(async_unload_entry(hass, entry))

    assert result is True
    assert coordinator.auto_recovery_cancel_reasons == ["configuration_reload"]
    assert coordinator.auto_recovery_preserve_flags == [True]
    assert coordinator.restore_calls == []
    assert coordinator.disarm_calls == []


@pytest.mark.parametrize("failed_manual_handoff", [False, True])
def test_failed_configuration_reload_handoff_restarts_safe_recovery(failed_manual_handoff: bool) -> None:
    coordinator = FakeCoordinator(None, FakeEntry(), FakeStore(None))
    coordinator.automatic_control_requested = True
    coordinator._configuration_reload_handoff = True
    coordinator.hvac_handoff_unresolved = failed_manual_handoff
    coordinator.store.data["production"] = {
        "armed": False,
        "startup_auto_recovery": {
            "status": "waiting_for_safe",
            "successful_runs": 0,
        },
    }
    entry = FakeEntry(runtime_data=coordinator)
    hass = FakeHass(FakeConfigEntries(unload_ok=failed_manual_handoff))

    result = asyncio.run(async_unload_entry(hass, entry))

    assert result is False
    assert coordinator._configuration_reload_handoff is False
    assert coordinator.reconcile_count == 1
    assert coordinator.auto_recovery_start_count == 1
    assert coordinator.start_count == 1
    assert entry.runtime_data is coordinator


def test_rejected_reload_does_not_resume_a_superseded_runtime(monkeypatch) -> None:
    coordinator = FakeCoordinator(None, FakeEntry(), FakeStore(None))
    coordinator._configuration_reload_handoff = True
    entry = FakeEntry(runtime_data=coordinator)
    hass = FakeHass(FakeConfigEntries(unload_ok=False))
    replacement = object()

    async def reconcile_then_replace() -> bool:
        entry.runtime_data = replacement
        return True

    monkeypatch.setattr(coordinator, "async_reconcile_production_evidence_contract", reconcile_then_replace)
    assert asyncio.run(async_unload_entry(hass, entry)) is False
    assert entry.runtime_data is replacement
    assert coordinator.auto_recovery_start_count == coordinator.auto_recovery_failure_count == 0


@pytest.mark.parametrize("result", [OutcomeResult.FAILED, OutcomeResult.PENDING])
def test_unload_stops_when_safe_state_restore_fails(result) -> None:
    coordinator = FakeCoordinator(None, FakeEntry(), FakeStore(None))
    coordinator.restore_outcome = SimpleNamespace(result=result)
    coordinator.store.data["ownership"] = (
        {"enphase_export_limit": {"baseline": {"watts": None, "slew_rate": 100}, "restoring": True}}
        if result == OutcomeResult.PENDING else {"ev_smart_charging_state": {"switch.ev": "on"}}
    )
    entry = FakeEntry(runtime_data=coordinator)
    hass = FakeHass(FakeConfigEntries())

    result = asyncio.run(async_unload_entry(hass, entry))

    assert result is False
    assert coordinator.restore_calls == [("entry_unload", False)]
    assert coordinator.shutdown_count == 1
    assert coordinator.execution_wait_count == 1
    assert coordinator.refresh_wait_count == 1
    assert coordinator.start_count == 1
    assert coordinator.auto_recovery_cancel_reasons == ["entry_unload", "entry_unload"]
    assert coordinator.lifecycle_calls == [
        "shutdown",
        "wait_execution",
        "wait_refresh",
        "restore",
        "start",
    ]
    assert coordinator.replan_count == 0
    assert coordinator.disarm_calls == ["entry_unload", "entry_unload_restore_failed"]
    assert entry.runtime_data is coordinator
    assert hass.config_entries.unloaded == []


def test_unload_continues_after_unowned_best_effort_restore_failure() -> None:
    coordinator = FakeCoordinator(None, FakeEntry(), FakeStore(None))
    coordinator.restore_outcome = SimpleNamespace(result=OutcomeResult.FAILED)
    entry = FakeEntry(runtime_data=coordinator)
    hass = FakeHass(FakeConfigEntries())

    result = asyncio.run(async_unload_entry(hass, entry))

    assert result is True
    assert coordinator.restore_calls == [("entry_unload", False)]
    assert coordinator.shutdown_count == 1
    assert coordinator.disarm_calls == ["entry_unload"]
    assert not hasattr(entry, "runtime_data")
    assert len(hass.config_entries.unloaded) == 1


def test_unload_stops_when_failed_restore_retains_ev_reservation() -> None:
    coordinator = FakeCoordinator(None, FakeEntry(), FakeStore(None))
    coordinator.restore_outcome = SimpleNamespace(result=OutcomeResult.FAILED)
    coordinator.store.data["ev_grid_reservation"] = {"active": True}
    entry = FakeEntry(runtime_data=coordinator)
    hass = FakeHass(FakeConfigEntries())

    result = asyncio.run(async_unload_entry(hass, entry))

    assert result is False
    assert coordinator.shutdown_count == 1
    assert coordinator.start_count == 1
    assert coordinator.disarm_calls == ["entry_unload", "entry_unload_restore_failed"]
    assert entry.runtime_data is coordinator
    assert hass.config_entries.unloaded == []


def test_failed_platform_unload_keeps_coordinator_running() -> None:
    coordinator = FakeCoordinator(None, FakeEntry(), FakeStore(None))
    entry = FakeEntry(runtime_data=coordinator)
    hass = FakeHass(FakeConfigEntries(unload_ok=False))

    result = asyncio.run(async_unload_entry(hass, entry))

    assert result is False
    assert coordinator.restore_calls == [("entry_unload", False)]
    assert coordinator.shutdown_count == 1
    assert coordinator.final_shutdown_count == 0
    assert coordinator.start_count == 1
    assert entry.runtime_data is coordinator
    assert coordinator.replan_count == 0
    assert coordinator.disarm_calls == ["entry_unload", "entry_platform_unload_failed"]


def test_unload_restarts_coordinator_when_restore_raises() -> None:
    coordinator = FakeCoordinator(None, FakeEntry(), FakeStore(None))

    async def fail_restore(reason: str, *, refresh: bool = True) -> Any:
        coordinator.restore_calls.append((reason, refresh))
        coordinator.lifecycle_calls.append("restore")
        raise RuntimeError("restore failed")

    coordinator.async_restore_safe_state = fail_restore
    entry = FakeEntry(runtime_data=coordinator)
    hass = FakeHass(FakeConfigEntries())

    with pytest.raises(RuntimeError, match="restore failed"):
        asyncio.run(async_unload_entry(hass, entry))

    assert coordinator.lifecycle_calls == [
        "shutdown",
        "wait_execution",
        "wait_refresh",
        "restore",
        "start",
    ]
    assert coordinator.start_count == 1
    assert entry.runtime_data is coordinator


def test_unload_restarts_coordinator_when_platform_unload_raises() -> None:
    coordinator = FakeCoordinator(None, FakeEntry(), FakeStore(None))
    entry = FakeEntry(runtime_data=coordinator)
    config_entries = FakeConfigEntries()

    async def fail_unload(entry: Any, platforms: Any) -> bool:
        raise RuntimeError("platform unload failed")

    config_entries.async_unload_platforms = fail_unload
    hass = FakeHass(config_entries)

    with pytest.raises(RuntimeError, match="platform unload failed"):
        asyncio.run(async_unload_entry(hass, entry))

    assert coordinator.lifecycle_calls == [
        "shutdown",
        "wait_execution",
        "wait_refresh",
        "restore",
        "start",
    ]
    assert coordinator.start_count == 1
    assert entry.runtime_data is coordinator


def test_rehydrate_owned_ev_reservation_before_entry_refresh() -> None:
    entry = FakeEntry(
        entry_id="ev-a",
        options={"ev_charge_rate_kw": 11.0, "grid_import_limit_kw": 14.0},
    )
    hass = FakeHass(FakeConfigEntries(entries=[entry]))
    store_data = {"ownership": {"ev_smart_charging_state": {"switch.ev": "off"}}}

    _rehydrate_ev_grid_reservation(hass, entry, store_data)

    reservation = hass.data["ha_energy_planner"]["ev_grid_reservations"]["ev-a"]
    assert reservation["load_kw"] == 11.0
    assert reservation["limit_kw"] == 14.0
    assert reservation["retain_when_unloaded"] is True


def test_rehydrate_preserves_persisted_reservation_high_watermark() -> None:
    entry = FakeEntry(
        entry_id="ev-a",
        options={"ev_charge_rate_kw": 3.0, "grid_import_limit_kw": 14.0},
    )
    hass = FakeHass(FakeConfigEntries(entries=[entry]))
    store_data = {
        "ownership": {"ev_smart_charging_state": {"switch.ev": "off"}},
        "ev_grid_reservation": {
            "load_kw": 11.0,
            "limit_kw": 14.0,
            EV_RESERVATION_EXTERNAL_BASELINE: True,
        },
    }

    _rehydrate_ev_grid_reservation(hass, entry, store_data)

    reservation = hass.data["ha_energy_planner"]["ev_grid_reservations"]["ev-a"]
    assert reservation["load_kw"] == 11.0
    assert reservation["limit_kw"] == 14.0
    assert reservation[EV_RESERVATION_EXTERNAL_BASELINE] is True


def test_rehydrate_honors_explicitly_released_persisted_reservation() -> None:
    entry = FakeEntry(entry_id="ev-a")
    hass = FakeHass(FakeConfigEntries(entries=[entry]))
    store_data = {
        "ownership": {"ev_smart_charging_state": {"switch.ev": "off"}},
        "ev_grid_reservation": {"active": False},
    }

    _rehydrate_ev_grid_reservation(hass, entry, store_data)

    assert hass.data == {}


def test_rehydrate_all_loads_unstarted_entry_stores(monkeypatch: pytest.MonkeyPatch) -> None:
    named_entry = FakeEntry(
        entry_id="named",
        data={"instance_name": "Driveway"},
        runtime_data=None,
    )
    legacy_entry = FakeEntry(entry_id="legacy", runtime_data=None)
    hass = FakeHass(FakeConfigEntries(entries=[named_entry, legacy_entry]))
    constructed: list[tuple[str | None, bool]] = []

    class OwnedStore(FakeStore):
        def __init__(
            self,
            hass: Any,
            entry_id: str | None = None,
            *,
            legacy_fallback: bool = False,
        ) -> None:
            super().__init__(
                hass,
                entry_id,
                legacy_fallback=legacy_fallback,
            )
            constructed.append((entry_id, legacy_fallback))
            if legacy_fallback:
                self.data["ownership"] = {"ev_smart_charging_state": {"input_boolean.ev_start": "off"}}

    monkeypatch.setattr("custom_components.ha_energy_planner.storage.PlannerStore", OwnedStore)

    asyncio.run(_async_rehydrate_all_ev_grid_reservations(hass))

    assert constructed == [("named", False), ("legacy", True)]
    assert set(hass.data["ha_energy_planner"]["ev_grid_reservations"]) == {"legacy"}


def test_rehydrate_reservation_defensive_branches() -> None:
    entry = FakeEntry(entry_id="ev-a")
    owned = {"ownership": {"ev_smart_charging_state": {"switch.ev": "off"}}}

    _rehydrate_ev_grid_reservation(FakeHass(FakeConfigEntries()), entry, {})
    _rehydrate_ev_grid_reservation(
        SimpleNamespace(data=None),
        entry,
        owned,
    )
    _rehydrate_ev_grid_reservation(
        SimpleNamespace(data={"ha_energy_planner": []}),
        entry,
        owned,
    )
    _rehydrate_ev_grid_reservation(
        SimpleNamespace(data={"ha_energy_planner": {"ev_grid_reservations": []}}),
        entry,
        owned,
    )
    assert _non_negative_finite_float("invalid") == 0.0


@pytest.mark.parametrize("handoff_observer_fails", [False, True])
def test_setup_failure_restores_safe_state_without_refresh(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, handoff_observer_fails: bool,
) -> None:
    class SetupFailureCoordinator(FakeCoordinator):
        def __init__(self, hass, entry, store):
            super().__init__(hass, entry, store)
            if handoff_observer_fails:
                self.executor = SimpleNamespace(retain_ev_signal_clock_handoff=self.retain_feedback)

        def retain_feedback(self):
            raise RuntimeError("simulated listener failure")

    monkeypatch.setattr("custom_components.ha_energy_planner.storage.PlannerStore", FakeStore)
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.EnergyPlannerCoordinator", SetupFailureCoordinator,
    )
    monkeypatch.setattr("custom_components.ha_energy_planner._async_sync_planner_device", lambda hass, entry: None)
    FakeCoordinator.last_instance = None
    entry = FakeEntry()
    hass = FakeHass(FakeConfigEntries(fail_forward=True))

    with pytest.raises(RuntimeError, match="platform setup failed"):
        asyncio.run(async_setup_entry(hass, entry))

    assert ("Could not observe retained EV feedback" in caplog.text) is handoff_observer_fails
    coordinator = FakeCoordinator.last_instance
    assert coordinator is not None
    assert coordinator.first_refresh_count == 1
    assert coordinator.start_count == 1
    assert coordinator.auto_recovery_start_count == 1
    assert coordinator.auto_recovery_cancel_reasons == ["setup_entry_failed"]
    assert coordinator.shutdown_count == 1
    assert coordinator.final_shutdown_count == 1
    assert coordinator.execution_wait_count == 1
    assert coordinator.refresh_wait_count == 1
    assert coordinator.disarm_calls == ["setup_entry_failed"]
    assert coordinator.restore_calls == [("setup_entry_failed", False)]
    assert not hasattr(entry, "runtime_data")


def test_setup_handoff_save_failure_runs_device_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    class FailedHandoffCoordinator(FakeCoordinator):
        async def async_config_entry_first_refresh(self) -> None:
            raise InitialHvacHandoffFailed("manual HVAC handoff failed")

    monkeypatch.setattr("custom_components.ha_energy_planner.storage.PlannerStore", FakeStore)
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.EnergyPlannerCoordinator", FailedHandoffCoordinator,
    )
    entry = FakeEntry()
    with pytest.raises(InitialHvacHandoffFailed, match="manual HVAC handoff"):
        asyncio.run(async_setup_entry(FakeHass(FakeConfigEntries()), entry))
    coordinator = FakeCoordinator.last_instance
    assert coordinator is not None
    assert coordinator.disarm_calls == ["setup_entry_failed"]
    assert coordinator.restore_calls == [("setup_entry_failed", False)]
    assert coordinator.shutdown_count == coordinator.execution_wait_count == coordinator.refresh_wait_count == 1
    assert not hasattr(entry, "runtime_data")


def test_options_update_listener_requests_replan_without_reload() -> None:
    coordinator = FakeRuntimeCoordinator()
    entry = FakeEntry(runtime_data=coordinator)
    hass = FakeHass(FakeConfigEntries())

    asyncio.run(_async_update_listener(hass, entry))

    assert coordinator.replan_count == 1
    assert coordinator.options_update_count == 1
    assert hass.config_entries.reloads == []


def test_subentry_update_listener_reloads_when_topology_changes() -> None:
    coordinator = FakeRuntimeCoordinator()
    entry = FakeEntry(runtime_data=coordinator)
    coordinator.entry_topology_signature = (
        (),
        (("haep_energy", "energy", (("amber_import_price_entity", "sensor.old_price"),)),),
    )
    entry.subentries = {
        "energy": type(
            "Subentry",
            (),
            {
                "subentry_id": "haep_energy",
                "subentry_type": "energy",
                "data": {"amber_import_price_entity": "sensor.new_price"},
            },
        )()
    }
    hass = FakeHass(FakeConfigEntries())

    asyncio.run(_async_update_listener(hass, entry))

    assert hass.config_entries.reloads == ["test_entry"]
    assert coordinator.replan_count == 0
    assert coordinator.prepare_reload_count == 1


@pytest.mark.parametrize("change_during_reload", [False, True])
def test_concurrent_entry_updates_do_not_reload_the_replacement_runtime(change_during_reload: bool) -> None:
    """Data and options callbacks must share one recovery-preserving reload."""
    async def run() -> None:
        preparing = asyncio.Event()
        finish_preparing = asyncio.Event()
        coordinator = FakeRuntimeCoordinator()
        entry = FakeEntry(runtime_data=coordinator)
        coordinator.entry_topology_signature = _entry_topology_signature(entry)
        entry.data = {"household_load_entity": "sensor.new_load"}

        async def prepare() -> None:
            coordinator.prepare_reload_count += 1
            coordinator._configuration_reload_handoff = True
            preparing.set()
            await finish_preparing.wait()

        coordinator.async_prepare_configuration_reload = prepare

        class ReloadingConfigEntries(FakeConfigEntries):
            def __init__(self) -> None:
                super().__init__()
                self.setup_lock = asyncio.Lock()
                self.recovery_cancelled = False

            async def async_reload(self, entry_id: str) -> None:
                async with self.setup_lock:
                    self.reloads.append(entry_id)
                    self.recovery_cancelled |= not getattr(
                        entry.runtime_data, "_configuration_reload_handoff", False
                    )
                    replacement = FakeRuntimeCoordinator()
                    replacement.entry_topology_signature = _entry_topology_signature(entry)
                    entry.runtime_data = replacement
                    if change_during_reload and len(self.reloads) == 1:
                        entry.data = {"household_load_entity": "sensor.latest_load"}
                    await asyncio.sleep(0)

        manager = ReloadingConfigEntries()
        hass = FakeHass(manager)
        data_update = asyncio.create_task(_async_update_listener(hass, entry))
        await preparing.wait()
        options_update = asyncio.create_task(_async_update_listener(hass, entry))
        await asyncio.sleep(0)
        finish_preparing.set()
        await asyncio.gather(data_update, options_update)

        assert manager.reloads == [entry.entry_id] * (2 if change_during_reload else 1)
        assert not manager.recovery_cancelled
        assert coordinator.prepare_reload_count == 1
        assert entry.runtime_data.options_update_count == (0 if change_during_reload else 1)
        assert entry.runtime_data.entry_topology_signature == _entry_topology_signature(entry)

    asyncio.run(run())


def test_update_listener_ignores_an_unloaded_entry() -> None:
    entry = FakeEntry()
    del entry.runtime_data
    hass = FakeHass(FakeConfigEntries())

    asyncio.run(_async_update_listener(hass, entry))

    assert hass.config_entries.reloads == []


def test_update_listener_supports_legacy_replan_runtime() -> None:
    class LegacyRuntime:
        entry_topology_signature = None

        def __init__(self) -> None:
            self.entry_update_lock = asyncio.Lock()
            self.replan_count = 0

        async def async_request_replan(self) -> None:
            self.replan_count += 1

    coordinator = LegacyRuntime()
    entry = FakeEntry(runtime_data=coordinator)
    hass = FakeHass(FakeConfigEntries())

    asyncio.run(_async_update_listener(hass, entry))

    assert coordinator.replan_count == 1


def test_topology_freezer_normalizes_nested_sequences_and_sets() -> None:
    assert _freeze_config_value({"entities": ["sensor.b", {"sensor.a", "sensor.c"}]}) == (
        ("entities", ("sensor.b", ("sensor.a", "sensor.c"))),
    )


def test_setup_entry_migrates_legacy_display_title(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("custom_components.ha_energy_planner.storage.PlannerStore", FakeStore)
    monkeypatch.setattr("custom_components.ha_energy_planner.coordinator.EnergyPlannerCoordinator", FakeCoordinator)
    monkeypatch.setattr("custom_components.ha_energy_planner._async_sync_planner_device", lambda hass, entry: None)
    entry = FakeEntry(title="HA Energy Planner")
    hass = FakeHass(FakeConfigEntries())

    result = asyncio.run(async_setup_entry(hass, entry))

    assert result is True
    assert hass.config_entries.updated_entries[0] == (entry, {"title": "Energy Planner"})
    assert FakeCoordinator.last_instance is not None
    assert FakeCoordinator.last_instance.store.legacy_fallback is True


def test_setup_entry_does_not_offer_global_store_to_new_named_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("custom_components.ha_energy_planner.storage.PlannerStore", FakeStore)
    monkeypatch.setattr("custom_components.ha_energy_planner.coordinator.EnergyPlannerCoordinator", FakeCoordinator)
    monkeypatch.setattr("custom_components.ha_energy_planner._async_sync_planner_device", lambda hass, entry: None)
    entry = FakeEntry(data={"instance_name": "Garage EV"})
    hass = FakeHass(FakeConfigEntries(entries=[entry]))

    result = asyncio.run(async_setup_entry(hass, entry))

    assert result is True
    assert FakeCoordinator.last_instance is not None
    assert FakeCoordinator.last_instance.store.legacy_fallback is False


@pytest.mark.parametrize("transient_failure", [False, True])
def test_setup_persists_retained_ev_handoff_before_planning(monkeypatch: pytest.MonkeyPatch, transient_failure) -> None:
    from homeassistant.exceptions import ConfigEntryNotReady

    entry = FakeEntry()
    reservation = {"load_kw": 11, EV_RESERVATION_HANDOFF_PENDING: True}
    hass = FakeHass(FakeConfigEntries(entries=[entry]), {
        DOMAIN: {"ev_grid_reservations": {entry.entry_id: reservation}},
    })
    events = []

    class HandoffCoordinator(FakeCoordinator):
        def __init__(self, hass, entry, store):
            super().__init__(hass, entry, store)
            self._command_lock = asyncio.Lock()
            self.executor = SimpleNamespace(async_persist_ev_grid_reservation=self.persist_handoff)

        async def persist_handoff(self):
            assert self.store.loaded and reservation[EV_RESERVATION_HANDOFF_PENDING]
            events.append("persist")
            if transient_failure and len(events) == 1:
                raise OSError("Simulated transient handoff write failure")

        async def async_config_entry_first_refresh(self):
            events.append("refresh")
            await super().async_config_entry_first_refresh()

    monkeypatch.setattr("custom_components.ha_energy_planner.storage.PlannerStore", FakeStore)
    monkeypatch.setattr("custom_components.ha_energy_planner.coordinator.EnergyPlannerCoordinator", HandoffCoordinator)
    monkeypatch.setattr("custom_components.ha_energy_planner._async_sync_planner_device", lambda hass, entry: None)
    if transient_failure:
        with pytest.raises(ConfigEntryNotReady, match="retained EV reservation"):
            asyncio.run(async_setup_entry(hass, entry))
        assert not getattr(entry, "runtime_data", None) and reservation[EV_RESERVATION_HANDOFF_PENDING]
    assert asyncio.run(async_setup_entry(hass, entry))
    assert events == ["persist"] * (2 if transient_failure else 1) + ["refresh"]


def test_migrate_duplicate_entity_ids_renames_only_available_planner_entities() -> None:
    updated: list[tuple[str, dict[str, Any]]] = []

    class FakeEntityRegistry:
        entities = {
            "sensor.ai_ai_advice": type(
                "Entity",
                (),
                {"platform": "ha_energy_planner", "entity_id": "sensor.ai_ai_advice"},
            )(),
            "switch.ai_ai_enabled": type(
                "Entity",
                (),
                {"platform": "ha_energy_planner", "entity_id": "switch.ai_ai_enabled"},
            )(),
            "sensor.ev_ev_charging_plan": type(
                "Entity",
                (),
                {"platform": "other", "entity_id": "sensor.ev_ev_charging_plan"},
            )(),
        }

        def async_update_entity(self, entity_id: str, **kwargs: Any) -> None:
            updated.append((entity_id, kwargs))

    _async_migrate_duplicate_entity_ids(FakeEntityRegistry())

    assert updated == [("switch.ai_ai_enabled", {"new_entity_id": "switch.ai_enabled"})]


def test_migrate_duplicate_entity_ids_preserves_an_existing_destination() -> None:
    updated: list[tuple[str, dict[str, Any]]] = []

    class FakeEntityRegistry:
        entities = {
            "switch.ai_ai_enabled": type("Entity", (), {"platform": "ha_energy_planner"})(),
            "switch.ai_enabled": type("Entity", (), {"platform": "ha_energy_planner"})(),
        }

        def async_update_entity(self, entity_id: str, **kwargs: Any) -> None:
            updated.append((entity_id, kwargs))

    _async_migrate_duplicate_entity_ids(FakeEntityRegistry())

    assert updated == []


def test_sync_planner_device_relinks_all_entities_and_removes_old_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updated: list[tuple[str, dict[str, Any]]] = []
    created: list[dict[str, Any]] = []
    lookups: list[str] = []
    removed: list[str] = []

    class FakeEntityRegistry:
        entities = {
            "sensor.system_current_state": SimpleNamespace(
                platform="ha_energy_planner",
                device_id="old_system",
                entity_id="sensor.system_current_state",
                config_entry_id="test_entry",
                config_subentry_id="haep_system",
            ),
            "switch.ai_enabled": SimpleNamespace(
                platform="ha_energy_planner",
                device_id="old_ai",
                entity_id="switch.ai_enabled",
                config_entry_id="test_entry",
                config_subentry_id="haep_ai",
            ),
            "sensor.other_entry": SimpleNamespace(
                platform="ha_energy_planner",
                device_id="other",
                entity_id="sensor.other_entry",
                config_entry_id="other_entry",
                config_subentry_id=None,
            ),
        }

        def async_get_entity_id(self, platform: str, domain: str, unique_id: str) -> None:
            return None

        def async_update_entity(self, entity_id: str, **kwargs: Any) -> None:
            updated.append((entity_id, kwargs))

    class FakeDeviceRegistry:
        def async_get_or_create(self, **kwargs: Any) -> Any:
            created.append(kwargs)
            return SimpleNamespace(id="planner_device")

        def async_remove_device(self, device_id: str) -> None:
            removed.append(device_id)

    def devices_for_entry(registry: Any, config_entry_id: str) -> list[Any]:
        lookups.append(config_entry_id)
        devices = [
            SimpleNamespace(id=f"old_{suffix}", identifiers={("ha_energy_planner", f"test_entry_{suffix}")})
            for suffix in ("system", "ai", "controls")
        ]
        devices.append(SimpleNamespace(id="planner_device", identifiers={("ha_energy_planner", "test_entry")}))
        devices.append(SimpleNamespace(id="unrelated_device", identifiers={("ha_energy_planner", "unrelated")}))
        return devices

    monkeypatch.setattr("homeassistant.helpers.entity_registry.async_get", lambda hass: FakeEntityRegistry())
    monkeypatch.setattr("homeassistant.helpers.device_registry.async_get", lambda hass: FakeDeviceRegistry())
    monkeypatch.setattr("homeassistant.helpers.device_registry.async_entries_for_config_entry", devices_for_entry)

    _async_sync_planner_device(FakeHass(FakeConfigEntries()), FakeEntry(title="House Planner"))

    assert created == [
        {
            "config_entry_id": "test_entry",
            "entry_type": None,
            "identifiers": {("ha_energy_planner", "test_entry")},
            "manufacturer": "Energy Planner",
            "model": "Energy Planner",
            "name": "House Planner",
        }
    ]
    assert updated == [
        (
            "sensor.system_current_state",
            {"device_id": "planner_device", "config_subentry_id": None},
        ),
        (
            "switch.ai_enabled",
            {"device_id": "planner_device", "config_subentry_id": None},
        ),
    ]
    assert lookups == ["test_entry"]
    assert removed == ["old_system", "old_ai", "old_controls"]


@pytest.mark.parametrize("stage", ["refresh", "forward"])
def test_setup_cancellation_cleans_all_resources(monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    async def run() -> None:
        entered = asyncio.Event()

        class CancelCoordinator(FakeCoordinator):
            async def async_config_entry_first_refresh(self) -> None:
                await super().async_config_entry_first_refresh()
                if stage == "refresh":
                    entered.set()
                    await asyncio.Event().wait()

        class Manager(FakeConfigEntries):
            async def async_forward_entry_setups(self, entry: Any, platforms: Any) -> None:
                entered.set()
                await asyncio.Event().wait()

        monkeypatch.setattr("custom_components.ha_energy_planner.storage.PlannerStore", FakeStore)
        monkeypatch.setattr(
            "custom_components.ha_energy_planner.coordinator.EnergyPlannerCoordinator", CancelCoordinator
        )
        entry = FakeEntry()
        manager = Manager()
        task = asyncio.create_task(async_setup_entry(FakeHass(manager), entry))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        coordinator = FakeCoordinator.last_instance
        assert coordinator is not None
        assert coordinator.final_shutdown_count == 1
        assert coordinator.restore_calls == [("setup_entry_failed", False)]
        assert coordinator.auto_recovery_cancel_reasons == ["setup_entry_failed"]
        assert not hasattr(entry, "runtime_data")
        assert bool(manager.unloaded) is (stage == "forward")

    asyncio.run(run())


def test_setup_cleanup_continues_after_failure_and_repeated_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        class CleanupCoordinator(FakeCoordinator):
            async def async_shutdown(self) -> None:
                entered.set()
                await release.wait()
                raise RuntimeError("shutdown failed")

            async def async_restore_safe_state(self, reason: str, *, refresh: bool = True) -> Any:
                from custom_components.ha_energy_planner.notifications import defer_persistent_notification

                await super().async_restore_safe_state(reason, refresh=refresh)
                defer_persistent_notification(
                    self.hass, "cleanup_notice", lambda: asyncio.sleep(0), owner_id=self.entry.entry_id
                )

        monkeypatch.setattr("custom_components.ha_energy_planner.storage.PlannerStore", FakeStore)
        monkeypatch.setattr(
            "custom_components.ha_energy_planner.coordinator.EnergyPlannerCoordinator", CleanupCoordinator
        )
        entry = FakeEntry()
        monkeypatch.setattr(
            "custom_components.ha_energy_planner.notifications.async_at_started", lambda *args: lambda: None
        )
        hass = FakeHass(FakeConfigEntries(fail_forward=True), state=CoreState.starting)
        task = asyncio.create_task(async_setup_entry(hass, entry))
        await entered.wait()
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        release.set()
        with pytest.raises(RuntimeError, match="platform setup failed"):
            await task
        coordinator = FakeCoordinator.last_instance
        assert coordinator is not None
        assert coordinator.restore_calls == [("setup_entry_failed", False)]
        assert not hasattr(entry, "runtime_data")
        assert hass.data == {}

    asyncio.run(run())


@pytest.mark.parametrize("helper_off", [False, True])
def test_reload_drains_and_suppresses_queued_manual_listener_jobs(helper_off: bool) -> None:
    from unittest.mock import AsyncMock, Mock

    from custom_components.ha_energy_planner.const import CONF_CLIMATE_MANUAL_OVERRIDE
    from custom_components.ha_energy_planner.coordinator import EnergyPlannerCoordinator

    async def run() -> None:
        coordinator = object.__new__(EnergyPlannerCoordinator)
        coordinator._command_lock = asyncio.Lock()
        coordinator._planner_lock = asyncio.Lock()
        coordinator._options_update_lock = asyncio.Lock()
        coordinator._debounce_cancel = None
        coordinator._boundary_cancel = None
        coordinator._unsub_listeners = []
        coordinator._configuration_reload_handoff = True
        coordinator.overrides = []
        entry = SimpleNamespace(
            entry_id="test",
            data={CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.override"},
            options={},
            subentries={},
            runtime_data=coordinator,
        )
        coordinator.entry = entry
        coordinator.store = SimpleNamespace(
            data={"ownership": {}}, async_save_overrides=AsyncMock(), async_save_ownership=AsyncMock()
        )
        coordinator.executor = SimpleNamespace(async_release_hvac_control=AsyncMock())
        coordinator.hass = SimpleNamespace(
            state=CoreState.running,
            data={},
            async_create_task=asyncio.create_task,
            services=SimpleNamespace(async_call=AsyncMock()),
            config_entries=SimpleNamespace(async_unload_platforms=AsyncMock(return_value=True)),
        )
        coordinator._mark_forced_refresh = Mock()
        coordinator.async_request_refresh = AsyncMock()
        coordinator.async_cancel_startup_auto_recovery = AsyncMock()
        lock = coordinator._planner_lock if helper_off else coordinator._command_lock
        await lock.acquire()
        job = (
            coordinator._async_handle_manual_override_helper(False)
            if helper_off
            else coordinator.async_set_manual_hvac_override(10, "queued_manual")
        )
        coordinator._async_create_listener_task(job)
        await asyncio.sleep(0)
        unload = asyncio.create_task(async_unload_entry(coordinator.hass, entry))
        await asyncio.sleep(0)
        assert not unload.done()
        lock.release()
        assert await unload is True
        assert not hasattr(entry, "runtime_data")
        assert not coordinator._listener_tasks
        coordinator.store.async_save_overrides.assert_not_called()
        coordinator.store.async_save_ownership.assert_not_called()
        coordinator.hass.services.async_call.assert_not_called()
        coordinator.executor.async_release_hvac_control.assert_not_called()
        rejected = coordinator.async_set_manual_hvac_override(10, "too_late")
        coordinator._async_create_listener_task(rejected)
        assert rejected.cr_frame is None

    asyncio.run(run())


@pytest.mark.parametrize("retired", [True, False])
def test_setup_removes_separate_ev_controls_and_preserves_owned_recovery_before_refresh(monkeypatch, retired):
    from custom_components.ha_energy_planner.const import CONF_EV_CHARGER, CONF_EV_CHARGER_START, CONF_EV_CHARGER_STOP

    switch = "switch.renamed_charger"
    controls = {CONF_EV_CHARGER: switch}
    if retired:
        controls.update({CONF_EV_CHARGER_START: "button.iq_ev_charger_1234_start_charging",
                         CONF_EV_CHARGER_STOP: "button.iq_ev_charger_1234_stop_charging"})
    snapshot = {CONF_EV_CHARGER: "off", CONF_EV_CHARGER_START: None, CONF_EV_CHARGER_STOP: None}
    saved = {"ev_smart_charging_state": snapshot, "ev_smart_charging_control_topology": controls,
             "ev_smart_charging_command_entity_id": "button.iq_ev_charger_1234_start_charging"}

    class OwnedStore(FakeStore):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.data = {"ownership": dict(saved)}

        async def async_save_ownership(self, value):
            self.data["ownership"] = value

    class ReadyCoordinator(FakeCoordinator):
        def __init__(self, hass, entry, store):
            assert entry.data == {CONF_EV_CHARGER: switch}
            assert store.data["ownership"]["ev_smart_charging_control_topology"] == {CONF_EV_CHARGER: switch}
            assert store.data["ownership"]["ev_smart_charging_state"] == snapshot
            assert (store.data["ownership"]["ev_smart_charging_command_entity_id"]
                    == saved["ev_smart_charging_command_entity_id"])
            super().__init__(hass, entry, store)

    monkeypatch.setattr("custom_components.ha_energy_planner.storage.PlannerStore", OwnedStore)
    monkeypatch.setattr("custom_components.ha_energy_planner.coordinator.EnergyPlannerCoordinator", ReadyCoordinator)
    monkeypatch.setattr("custom_components.ha_energy_planner._async_sync_planner_device", lambda *_: None)
    entry = FakeEntry(data=controls, subentries={})
    hass = SimpleNamespace(data={}, config_entries=FakeConfigEntries(), states=SimpleNamespace(get=lambda _: None))
    assert asyncio.run(async_setup_entry(hass, entry))


@pytest.mark.parametrize("resolved", [True, False])
def test_unload_requires_battery_discharge_fence(monkeypatch, resolved):
    from custom_components.ha_energy_planner import battery_discharge

    coordinator = FakeCoordinator(None, FakeEntry(), FakeStore(None))
    coordinator._command_lock = asyncio.Lock()
    coordinator.store.data["battery_dispatch"] = {"request": {"id": "active"}}
    entry = FakeEntry(runtime_data=coordinator)

    async def stop(owner):
        if resolved:
            owner.store.data["battery_dispatch"]["request"] = None

    monkeypatch.setattr(battery_discharge, "run", stop)
    assert asyncio.run(async_unload_entry(FakeHass(FakeConfigEntries()), entry)) is resolved
    assert coordinator.start_count == int(not resolved)


@pytest.mark.parametrize(("saved", "expected"), [(12, 24), (36, 36)])
@pytest.mark.parametrize("permission", [True, False])
def test_battery_upgrade_preserves_discharge_permission(saved, expected, permission):
    entry = SimpleNamespace(entry_id="test", version=5, minor_version=3, data={},
                            options={"planning_horizon_hours": saved, "battery_discharge_enabled": permission})
    manager = FakeConfigEntries()
    assert asyncio.run(async_migrate_entry(FakeHass(manager), entry))
    changes = manager.updated_entries[-1][1]
    assert changes["options"] == {"planning_horizon_hours": expected, "battery_discharge_enabled": permission}


@pytest.mark.parametrize("resolved", [True, False])
def test_weekly_schedule_unload_waits_for_recovery(monkeypatch, resolved):
    from custom_components.ha_energy_planner import battery_runtime

    coordinator = FakeCoordinator(None, FakeEntry(), FakeStore(None))
    coordinator._command_lock = asyncio.Lock()
    coordinator.store.data["battery_schedule"] = {"owned": "id"}
    entry = FakeEntry(runtime_data=coordinator)

    async def stop(owner, release):
        assert release
        if resolved:
            owner.store.data["battery_schedule"] = {}

    monkeypatch.setattr(battery_runtime, "run", stop)
    assert asyncio.run(async_unload_entry(FakeHass(FakeConfigEntries()), entry)) is resolved
