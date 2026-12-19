"""Tests for persistent Store normalization."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from custom_components.ha_energy_planner import storage as storage_module
from custom_components.ha_energy_planner.models import (
    ActionOutcome,
    EnergyPlan,
    InputHealth,
    OutcomeResult,
    Override,
    PlannerMode,
)
from custom_components.ha_energy_planner.storage import (
    PlannerStore,
    _audit_entry,
    _dry_run_signature,
    _record_timestamp,
    _same_audit_outcome,
    _same_dry_run_comparison,
)


class FakeStore:
    """Minimal Home Assistant Store replacement."""

    loaded: dict[str, Any] | None = None
    saved: dict[str, Any] | None = None
    save_count: int = 0
    created_keys: list[str] = []
    created_kwargs: list[dict[str, Any]] = []
    loaded_by_key: dict[str, dict[str, Any] | None] | None = None
    saved_by_key: dict[str, dict[str, Any]] = {}

    def __init__(self, hass: object, version: int, key: str, **kwargs: Any) -> None:
        self.hass = hass
        self.version = version
        self.key = key
        self.kwargs = kwargs
        FakeStore.created_keys.append(key)
        FakeStore.created_kwargs.append(kwargs)

    async def async_load(self) -> dict[str, Any] | None:
        if self.loaded_by_key is not None:
            return self.loaded_by_key.get(self.key)
        return self.loaded

    async def async_save(self, data: dict[str, Any]) -> None:
        FakeStore.saved = data
        FakeStore.saved_by_key[self.key] = data
        FakeStore.save_count += 1


@pytest.mark.parametrize("repair_on_load", [False, True])
def test_export_attempt_clock_repair_is_persisted_once(monkeypatch, repair_on_load):
    from custom_components.ha_energy_planner.action_limits import action_budget

    now = datetime.now(UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(storage_module, "datetime", Clock)
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    monkeypatch.setattr(FakeStore, "loaded_by_key", None)
    future = (now + timedelta(days=30)).isoformat()
    attempt = dict(asset="enphase_export_limit", kind="set_export_limit", result="pending",
                   attempted_at=future, reason="export_limit_pending")

    async def run():
        store = PlannerStore(object(), "export-clock")
        if repair_on_load:
            monkeypatch.setattr(FakeStore, "loaded", {"action_attempts": [attempt], "execution_audit": [attempt]})
            await store.async_load()
        else:
            store.data.update(action_attempts=[attempt], execution_audit=[attempt])
            await store.async_reanchor_export_attempts(now)
        assert FakeStore.saved["action_attempts"][0]["attempted_at"] == now.isoformat()
        assert FakeStore.saved["execution_audit"][0]["attempted_at"] == future
        monkeypatch.setattr(FakeStore, "loaded", deepcopy(FakeStore.saved))
        restarted = PlannerStore(object(), "export-clock")
        await restarted.async_load()
        await restarted.async_reanchor_export_attempts(now + timedelta(hours=1))
        ledger = restarted.data["action_attempts"]
        assert ledger[0]["attempted_at"] == now.isoformat()
        cap = {"max_daily_export_limit_actions": 1}
        assert action_budget(ledger, cap, now + timedelta(hours=23), "enphase_export_limit")["remaining"] == 0
        assert action_budget(ledger, cap, now + timedelta(hours=24), "enphase_export_limit")["remaining"] == 1

    asyncio.run(run())


def test_store_namespaces_state_per_config_entry_and_supports_legacy_fallback(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.created_keys = []
    FakeStore.created_kwargs = []

    PlannerStore(object(), "vehicle-one", legacy_fallback=True)
    PlannerStore(object(), "vehicle-two")

    assert FakeStore.created_keys == [
        "ha_energy_planner_state_vehicle-one",
        "ha_energy_planner_state",
        "ha_energy_planner_state_vehicle-two",
    ]
    assert FakeStore.created_kwargs == [
        {"serialize_in_event_loop": False},
        {"serialize_in_event_loop": False},
        {"serialize_in_event_loop": False},
    ]


def test_store_persists_ev_grid_reservation_high_watermark(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.saved = None
    store = PlannerStore(object(), "vehicle-one")

    asyncio.run(
        store.async_save_ev_grid_reservation(
            {
                "active": True,
                "load_kw": 11.0,
                "limit_kw": 10.0,
                "reserved_at": "2026-07-26T00:00:00+00:00",
            }
        )
    )

    assert store.data["ev_grid_reservation"]["load_kw"] == 11.0


def test_store_persists_continuous_load_source_outage(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.saved = None
    store = PlannerStore(object(), "vehicle-one")
    outage = {
        "entity_id": "sensor.house",
        "started_at": "2026-08-25T00:00:00+00:00",
        "last_observed_state": "unavailable",
    }

    asyncio.run(store.async_save_load_source_outage(outage))

    assert store.data["load_source_outage"] == outage


def test_store_imports_legacy_state_into_first_entry_namespace(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    monkeypatch.setattr(
        FakeStore,
        "loaded_by_key",
        {
            "ha_energy_planner_state_vehicle-one": None,
            "ha_energy_planner_state": {"ownership": {"ev": {"switch.ev": "off"}}},
        },
    )
    FakeStore.saved = None
    FakeStore.saved_by_key = {}
    store = PlannerStore(object(), "vehicle-one", legacy_fallback=True)

    asyncio.run(store.async_load())

    assert store.data["ownership"] == {"ev": {"switch.ev": "off"}}
    assert FakeStore.saved_by_key["ha_energy_planner_state_vehicle-one"]["ownership"] == {
        "ev": {"switch.ev": "off"}
    }
    assert FakeStore.saved_by_key["ha_energy_planner_state"]["_entry_store_migrated_to"] == "vehicle-one"


def test_store_does_not_reimport_marked_legacy_state(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    monkeypatch.setattr(
        FakeStore,
        "loaded_by_key",
        {
            "ha_energy_planner_state_vehicle-one": None,
            "ha_energy_planner_state": {
                "ownership": {"ev": {"switch.ev": "off"}},
                "_entry_store_migrated_to": "vehicle-one",
            },
        },
    )
    FakeStore.saved_by_key = {}
    store = PlannerStore(object(), "vehicle-one", legacy_fallback=True)

    asyncio.run(store.async_load())

    assert store.data["ownership"] == {}
    assert FakeStore.saved_by_key == {}


def test_store_load_fills_missing_schema_defaults(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = {"ownership": {"enphase_profile": "AI Optimisation"}}

    store = PlannerStore(object())
    asyncio.run(store.async_load())

    assert store.data["ownership"] == {"enphase_profile": "AI Optimisation"}
    assert "outcomes" not in store.data
    assert store.data["forecast_snapshots"] == []
    assert store.data["command_rate_limits"] == {}
    assert store.data["built_in_load_forecast"] == {}
    assert store.data["load_source_outage"] == {}
    assert store.data["active_plan"] is None
    assert store.data["execution_audit"] == []


def test_store_load_repairs_malformed_known_fields_and_preserves_unknown(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = {
        "active_plan": "not-a-plan",
        "outcomes": None,
        "forecast_snapshots": {"bad": "shape"},
        "ownership": None,
        "ev_charge_calibration": [],
        "built_in_load_forecast": [],
        "load_source_outage": [],
        "future_metadata": {"kept": True},
    }

    store = PlannerStore(object())
    asyncio.run(store.async_load())

    assert store.data["active_plan"] is None
    assert "outcomes" not in store.data
    assert store.data["forecast_snapshots"] == []
    assert store.data["ownership"] == {}
    assert store.data["ev_charge_calibration"] == {}
    assert store.data["built_in_load_forecast"] == {}
    assert store.data["load_source_outage"] == {}
    assert store.data["future_metadata"] == {"kept": True}


def test_store_load_persists_retired_optimizer_cleanup(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = {
        "haeo_runs": [{"status": "failed"}],
        "active_plan": {
            "plan_id": "plan-1",
            "actions": [
                "malformed-action",
                {
                    "action_id": "action-1",
                    "requires_haeo_plan_id": "optimizer-plan",
                }
            ],
        },
    }
    FakeStore.saved = None

    store = PlannerStore(object())
    asyncio.run(store.async_load())

    assert "haeo_runs" not in store.data
    assert store.data["active_plan"]["actions"] == ["malformed-action", {"action_id": "action-1"}]
    assert FakeStore.saved == store.data


def test_store_persists_compact_builtin_load_model_only_when_changed(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = None
    FakeStore.saved = None
    FakeStore.save_count = 0
    store = PlannerStore(object())
    model = {
        "model_version": 1,
        "source_entity_id": "sensor.house_load",
        "profiles": {"weekday": {"expected": [1.0]}},
    }

    asyncio.run(store.async_save_builtin_load_forecast(model))
    asyncio.run(store.async_save_builtin_load_forecast(model))

    assert store.data["built_in_load_forecast"] == model
    assert FakeStore.save_count == 1


def test_store_add_outcome_updates_bounded_execution_audit(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = None
    FakeStore.saved = None
    FakeStore.save_count = 0
    store = PlannerStore(object())

    asyncio.run(
        store.async_add_outcome(
            ActionOutcome(
                action_id="ev-start",
                attempted_at=datetime(2026, 6, 27, tzinfo=UTC),
                result=OutcomeResult.APPLIED,
                reason="input_boolean_turn_on_called",
                pre_state={"input_boolean.ev_start": "off"},
                post_state={"input_boolean.ev_start": "on"},
                plan_id="plan-1",
                asset="ev",
                kind="ev_start",
                service_target="input_boolean.ev_start",
            )
        )
    )

    assert FakeStore.saved is not None
    assert FakeStore.saved["execution_audit"] == [
        {
            "attempted_at": "2026-06-27T00:00:00+00:00",
            "plan_id": "plan-1",
            "action_id": "ev-start",
            "asset": "ev",
            "kind": "ev_start",
            "result": "applied",
            "reason": "input_boolean_turn_on_called",
            "service_target": "input_boolean.ev_start",
            "pre_state": {"input_boolean.ev_start": "off"},
            "post_state": {"input_boolean.ev_start": "on"},
        }
    ]
    assert FakeStore.save_count == 1


def test_store_replaces_only_the_matching_pending_ev_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = None
    store = PlannerStore(object())
    now = datetime(2026, 12, 5, tzinfo=UTC)
    issued = ActionOutcome(
        action_id="ev-start", attempted_at=now, result=OutcomeResult.PENDING,
        reason="ev_start_dispatched", pre_state={}, post_state={}, plan_id="plan",
        asset="ev", kind="ev_start", command_sent=True, ev_start_dispatched_at=now,
        desired_state={"charging_required_now": True, "start_comparison": {"decision": "start_now"}},
    )
    store.record_ev_start_dispatch(issued)
    store.record_ev_start_dispatch(replace(issued, action_id="other-start"))
    asyncio.run(store.async_flush())

    assert [row["result"] for row in FakeStore.saved["execution_audit"]] == ["pending", "pending"]
    asyncio.run(store.async_add_outcome(replace(issued, result=OutcomeResult.APPLIED, reason="ev_charging_confirmed")))
    assert [(row["action_id"], row["result"]) for row in FakeStore.saved["execution_audit"]] == [
        ("other-start", "pending"), ("ev-start", "applied"),
    ]


def test_store_delay_save_batches_multiple_mutations(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = None
    FakeStore.saved = None
    FakeStore.save_count = 0
    store = PlannerStore(object())

    async def mutate_store() -> None:
        async with store.async_delay_save():
            await store.async_save_ownership({"enphase_profile": "AI Optimisation"})
            await store.async_save_ev_charge_calibration({"status": "ready"})
            await store.async_save_discovery({"ok": True})

    asyncio.run(mutate_store())

    assert FakeStore.save_count == 1
    assert FakeStore.saved is not None
    assert FakeStore.saved["ownership"] == {"enphase_profile": "AI Optimisation"}
    assert FakeStore.saved["ev_charge_calibration"] == {"status": "ready"}
    assert FakeStore.saved["discovery"] == {"ok": True}


def test_unchanged_batched_input_does_not_wait_for_inflight_store_write(monkeypatch: object) -> None:
    async def run() -> None:
        started, release, inputs_ready = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class SlowStore(FakeStore):
            async def async_save(self, data: dict[str, Any]) -> None:
                started.set()
                await release.wait()

        monkeypatch.setattr(storage_module, "Store", SlowStore)
        store = PlannerStore(object())

        async def refresh():
            async with store.async_delay_save():
                await store.async_save_discovery({})
                inputs_ready.set()

        write = asyncio.create_task(store.async_save_ownership({"ev": "owned"}))
        await started.wait()
        planning = asyncio.create_task(refresh())
        try:
            await asyncio.sleep(0)
            assert inputs_ready.is_set()
            assert not planning.done()  # The final flush still waits for durability.
        finally:
            release.set()
            await asyncio.gather(write, planning)

    asyncio.run(run())


def test_store_forced_flush_persists_inside_delay_context(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = None
    FakeStore.saved = None
    FakeStore.save_count = 0
    store = PlannerStore(object())

    async def mutate_store() -> None:
        async with store.async_delay_save():
            await store.async_save_ownership({"ev": "provisional"})
            assert FakeStore.save_count == 0

            await store.async_flush()

            assert FakeStore.save_count == 1
            assert FakeStore.saved is not None
            assert FakeStore.saved["ownership"] == {"ev": "provisional"}
            await store.async_save_ev_charge_calibration({"status": "ready"})
            assert FakeStore.save_count == 1

    asyncio.run(mutate_store())

    assert FakeStore.save_count == 2
    assert FakeStore.saved is not None
    assert FakeStore.saved["ev_charge_calibration"] == {"status": "ready"}


def test_store_skips_unchanged_setter_writes(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = None
    FakeStore.saved = None
    FakeStore.save_count = 0
    store = PlannerStore(object())

    asyncio.run(store.async_save_ownership({}))

    assert FakeStore.saved is None
    assert FakeStore.save_count == 0


def test_equal_climate_state_skips_conversion_and_still_flushes_dirty_changes(monkeypatch) -> None:
    class ClimateStore(FakeStore):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.fail = False
            self.snapshots = []

        async def async_save(self, data):
            if self.fail:
                raise OSError("climate write failed")
            self.snapshots.append(data)

    monkeypatch.setattr(storage_module, "Store", ClimateStore)
    store = PlannerStore(object())
    state = {"observations": [{"zones": {"zone": {"temperature": 21}}}]}

    async def run():
        await store.async_save_climate_engine(state)
        assert store.data["climate_engine"] is not state
        state["observations"][0]["zones"]["zone"]["temperature"] = 22
        assert store._store.snapshots[0]["climate_engine"]["observations"][0]["zones"]["zone"]["temperature"] == 21
        store._store.fail = True
        with pytest.raises(OSError, match="climate write failed"):
            await store.async_save_climate_engine(state)
        store._store.fail = False

        def unexpected_conversion(_state):
            pytest.fail("equal climate history was converted again")

        monkeypatch.setattr(storage_module, "to_jsonable", unexpected_conversion)
        await store.async_save_climate_engine(deepcopy(state))
        await store.async_save_climate_engine(deepcopy(state))

    asyncio.run(run())
    assert len(store._store.snapshots) == 2
    assert store._store.snapshots[-1]["climate_engine"] == state


def test_store_retries_unchanged_value_after_transient_save_failure(monkeypatch: object) -> None:
    class FailsOnceStore(FakeStore):
        attempts = 0

        async def async_save(self, data: dict[str, Any]) -> None:
            type(self).attempts += 1
            if type(self).attempts == 1:
                raise OSError("temporary storage failure")
            await super().async_save(data)

    monkeypatch.setattr(storage_module, "Store", FailsOnceStore)
    FailsOnceStore.attempts = 0
    FakeStore.save_count = 0
    store = PlannerStore(object())

    with pytest.raises(OSError, match="temporary storage failure"):
        asyncio.run(store.async_save_ownership({"ev": "owned"}))
    asyncio.run(store.async_save_ownership({"ev": "owned"}))

    assert FailsOnceStore.attempts == 2
    assert FakeStore.save_count == 1
    assert FakeStore.saved == store.data


def test_store_delayed_save_keeps_dirty_marker_after_failure(monkeypatch: object) -> None:
    class FailsOnceStore(FakeStore):
        attempts = 0

        async def async_save(self, data: dict[str, Any]) -> None:
            type(self).attempts += 1
            if type(self).attempts == 1:
                raise OSError("temporary storage failure")
            await super().async_save(data)

    monkeypatch.setattr(storage_module, "Store", FailsOnceStore)
    FailsOnceStore.attempts = 0
    FakeStore.save_count = 0
    store = PlannerStore(object())

    async def fail_delayed_save() -> None:
        async with store.async_delay_save():
            await store.async_save_ownership({"ev": "owned"})

    with pytest.raises(OSError, match="temporary storage failure"):
        asyncio.run(fail_delayed_save())
    asyncio.run(store.async_save_ownership({"ev": "owned"}))

    assert FailsOnceStore.attempts == 2
    assert FakeStore.save_count == 1


@pytest.fixture
def blocked_backend(monkeypatch):
    class BarrierStore(FakeStore):
        started: asyncio.Event
        release: asyncio.Event
        snapshots: list[dict[str, Any]]

        async def async_save(self, data: dict[str, Any]) -> None:
            if not self.snapshots:
                self.started.set()
                await self.release.wait()
            # Home Assistant may serialize this mapping in an executor after
            # the event loop has accepted another mutation.
            self.snapshots.append(deepcopy(data))

    monkeypatch.setattr(storage_module, "Store", BarrierStore)

    BarrierStore.started = asyncio.Event()
    BarrierStore.release = asyncio.Event()
    BarrierStore.snapshots = []
    return BarrierStore


def test_climate_flush_waits_for_blocked_writes_and_restores_latest_state(blocked_backend, monkeypatch):
    from types import SimpleNamespace

    from custom_components.ha_energy_planner.task_lifecycle import async_wait_for_refresh_shutdown

    async def load_latest():
        return deepcopy(blocked_backend.snapshots[-1])

    async def run():
        store = PlannerStore(object())
        state = {"observations": [{"temperature": 21}]}
        first = asyncio.create_task(store.async_save_climate_engine(state))
        await blocked_backend.started.wait()
        owner = SimpleNamespace(
            store=store, hvac_handoff_unresolved=False, _command_lock=asyncio.Lock(), _planner_lock=asyncio.Lock(),
        )

        async def refresh():
            async with owner._planner_lock:
                await store.async_save_climate_engine(deepcopy(state))

        equal = asyncio.create_task(refresh())
        await asyncio.sleep(0)
        assert not equal.done()
        unload = asyncio.create_task(async_wait_for_refresh_shutdown(owner))
        state["observations"][0]["temperature"] = 22
        second = asyncio.create_task(store.async_save_climate_engine(state))
        flush = asyncio.create_task(store.async_flush())
        await asyncio.sleep(0)
        assert not flush.done()
        assert not unload.done()
        blocked_backend.release.set()
        await asyncio.gather(first, equal, second, flush, unload)
        assert len(blocked_backend.snapshots) == 2
        assert blocked_backend.snapshots[0]["climate_engine"]["observations"][0]["temperature"] == 21
        restarted = PlannerStore(object())
        monkeypatch.setattr(restarted._store, "async_load", load_latest)
        await restarted.async_load()
        assert restarted.data["climate_engine"] == state

    asyncio.run(run())


def test_store_flushes_mutation_that_arrives_during_inflight_save(blocked_backend) -> None:
    async def save_concurrently() -> list[dict[str, Any]]:
        store = PlannerStore(object())
        first = asyncio.create_task(store.async_save_ownership({"ev": "owned"}))
        await blocked_backend.started.wait()
        second = asyncio.create_task(store.async_save_ev_charge_calibration({"status": "ready"}))
        await asyncio.sleep(0)
        blocked_backend.release.set()
        await asyncio.gather(first, second)
        return blocked_backend.snapshots

    snapshots = asyncio.run(save_concurrently())

    assert len(snapshots) == 2
    assert snapshots[0]["ev_charge_calibration"] == {}
    assert snapshots[-1]["ownership"] == {"ev": "owned"}
    assert snapshots[-1]["ev_charge_calibration"] == {"status": "ready"}


def test_store_concurrent_failure_retains_later_generation_for_retry(monkeypatch: object) -> None:
    class BarrierFailsSecondStore(FakeStore):
        started: asyncio.Event
        release: asyncio.Event
        attempts: int
        snapshots: list[dict[str, Any]]

        async def async_save(self, data: dict[str, Any]) -> None:
            type(self).attempts += 1
            attempt = type(self).attempts
            snapshot = deepcopy(data)
            if attempt == 1:
                self.started.set()
                await self.release.wait()
            if attempt == 2:
                raise OSError("temporary concurrent failure")
            self.snapshots.append(snapshot)

    monkeypatch.setattr(storage_module, "Store", BarrierFailsSecondStore)

    async def save_concurrently() -> tuple[list[object], list[dict[str, Any]], int]:
        BarrierFailsSecondStore.started = asyncio.Event()
        BarrierFailsSecondStore.release = asyncio.Event()
        BarrierFailsSecondStore.attempts = 0
        BarrierFailsSecondStore.snapshots = []
        store = PlannerStore(object())
        first = asyncio.create_task(store.async_save_ownership({"ev": "owned"}))
        await BarrierFailsSecondStore.started.wait()
        second = asyncio.create_task(
            store.async_save_ev_charge_calibration({"status": "ready"})
        )
        await asyncio.sleep(0)
        BarrierFailsSecondStore.release.set()
        results = await asyncio.gather(first, second, return_exceptions=True)
        return results, BarrierFailsSecondStore.snapshots, BarrierFailsSecondStore.attempts

    results, snapshots, attempts = asyncio.run(save_concurrently())

    assert sum(isinstance(result, OSError) for result in results) == 1
    assert attempts == 3
    assert snapshots[-1]["ownership"] == {"ev": "owned"}
    assert snapshots[-1]["ev_charge_calibration"] == {"status": "ready"}


def test_store_defers_inflight_flush_while_delay_context_is_active(
    monkeypatch: object,
) -> None:
    class BarrierStore(FakeStore):
        started: asyncio.Event
        release_first: asyncio.Event
        delayed_mutation_ready: asyncio.Event
        release_delay: asyncio.Event
        snapshots: list[dict[str, Any]]

        async def async_save(self, data: dict[str, Any]) -> None:
            snapshot = deepcopy(data)
            if not self.snapshots:
                self.started.set()
                await self.release_first.wait()
            self.snapshots.append(snapshot)

    monkeypatch.setattr(storage_module, "Store", BarrierStore)

    async def save_with_overlapping_delay() -> list[dict[str, Any]]:
        BarrierStore.started = asyncio.Event()
        BarrierStore.release_first = asyncio.Event()
        BarrierStore.delayed_mutation_ready = asyncio.Event()
        BarrierStore.release_delay = asyncio.Event()
        BarrierStore.snapshots = []
        store = PlannerStore(object())

        first = asyncio.create_task(store.async_save_ownership({"ev": "owned"}))
        await BarrierStore.started.wait()

        async def delayed_writer() -> None:
            async with store.async_delay_save():
                await store.async_save_ev_charge_calibration({"status": "ready"})
                BarrierStore.delayed_mutation_ready.set()
                await BarrierStore.release_delay.wait()

        second = asyncio.create_task(delayed_writer())
        await BarrierStore.delayed_mutation_ready.wait()
        BarrierStore.release_first.set()
        await first
        BarrierStore.release_delay.set()
        await second
        return BarrierStore.snapshots

    snapshots = asyncio.run(save_with_overlapping_delay())

    assert len(snapshots) == 2
    assert snapshots[0]["ev_charge_calibration"] == {}
    assert snapshots[1]["ev_charge_calibration"] == {"status": "ready"}


def test_store_persists_command_rate_limits(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = None
    FakeStore.saved = None
    FakeStore.save_count = 0
    store = PlannerStore(object())

    asyncio.run(store.async_save_command_rate_limits({"ev:ev_start": "2026-06-27T00:00:00+00:00"}))

    assert FakeStore.save_count == 1
    assert FakeStore.saved is not None
    assert FakeStore.saved["command_rate_limits"] == {"ev:ev_start": "2026-06-27T00:00:00+00:00"}


def test_store_persists_production_pause_and_dry_run_comparison(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = None
    FakeStore.saved = None
    FakeStore.save_count = 0
    store = PlannerStore(object())

    async def persist() -> None:
        await store.async_add_dry_run_comparison({"plan_id": "plan-1", "created_at": datetime(2026, 6, 27, tzinfo=UTC)})
        await store.async_save_production({"armed": True, "armed_at": datetime(2026, 6, 27, tzinfo=UTC)})
        await store.async_save_control_pause({"active": True, "until": datetime(2026, 6, 27, tzinfo=UTC)})

    asyncio.run(persist())

    assert FakeStore.save_count == 3
    assert FakeStore.saved is not None
    assert store.data["dry_run_comparisons"] == [{"plan_id": "plan-1", "created_at": "2026-06-27T00:00:00+00:00"}]
    assert FakeStore.saved["production"] == {"armed": True, "armed_at": "2026-06-27T00:00:00+00:00"}
    assert FakeStore.saved["control_pause"] == {"active": True, "until": "2026-06-27T00:00:00+00:00"}


def test_store_persists_plan_and_list_backed_records(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = None
    FakeStore.saved = None
    FakeStore.save_count = 0
    store = PlannerStore(object())
    now = datetime(2026, 6, 27, tzinfo=UTC)

    async def persist_records() -> None:
        await store.async_save_plan(
            EnergyPlan(
                plan_id="plan-1",
                created_at=now,
                horizon_hours=24,
                interval_minutes=5,
                status="current",
                health=InputHealth.HEALTHY,
                mode=PlannerMode.DRY_RUN,
                summary="summary",
                confidence=1.0,
                estimated_daily_cost=1.23,
                actions=[],
                preview=[],
            )
        )
        await store.async_save_overrides(
            [Override(kind="manual_hvac", source="test", expires_at=now + timedelta(minutes=5), reason="testing")]
        )
        await store.async_add_forecast_snapshot({"plan_id": "plan-1"})
        await store.async_save_forecast_calibration({"pv_forecast_kw": {"factor": 1.1}})
        await store.async_add_ai_recommendation({"plan_id": "plan-1"})
        await store.async_save_thermal_model({"last_sample": {"temperature": 20}})
        await store.async_clear_ownership()

    asyncio.run(persist_records())

    assert FakeStore.save_count == 6
    assert store.data["active_plan"]["plan_id"] == "plan-1"
    assert store.data["overrides"][0]["reason"] == "testing"
    assert store.data["forecast_snapshots"] == [{"plan_id": "plan-1"}]
    assert store.data["forecast_calibration"] == {"pv_forecast_kw": {"factor": 1.1}}
    assert store.data["ai_recommendations"] == [{"plan_id": "plan-1"}]
    assert store.data["thermal_model"] == {"last_sample": {"temperature": 20}}


def test_store_delay_save_without_mutations_does_not_write(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = None
    FakeStore.saved = None
    FakeStore.save_count = 0
    store = PlannerStore(object())

    async def no_mutation() -> None:
        async with store.async_delay_save():
            pass

    asyncio.run(no_mutation())

    assert FakeStore.save_count == 0


def test_forecast_snapshot_retention_is_defensively_bounded(
    monkeypatch: object,
) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    store = PlannerStore(object())
    store.data["forecast_snapshots"] = [{"index": index} for index in range(384)]

    asyncio.run(store.async_add_forecast_snapshot({"index": 384}))

    assert len(store.data["forecast_snapshots"]) == 128
    assert store.data["forecast_snapshots"][0] == {"index": 257}
    assert store.data["forecast_snapshots"][-1] == {"index": 384}


def test_forecast_snapshots_keep_one_latest_record_per_half_hour(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    store = PlannerStore(object())
    start = datetime(2026, 6, 27, tzinfo=UTC)

    async def add_snapshots() -> None:
        for index in range(24):
            created_at = start + timedelta(minutes=5 * index)
            await store.async_add_forecast_snapshot(
                {"created_at": created_at, "plan_id": f"plan-{index}"}
            )

    asyncio.run(add_snapshots())

    assert [item["plan_id"] for item in store.data["forecast_snapshots"]] == [
        "plan-5",
        "plan-11",
        "plan-17",
        "plan-23",
    ]


def test_background_ai_metadata_attaches_to_matching_forecast_snapshot(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    store = PlannerStore(object())
    store.data["forecast_snapshots"] = [
        {"plan_id": "current", "ai": None},
        {"plan_id": "newer", "ai": None},
        "malformed",
    ]

    asyncio.run(
        store.async_attach_ai_to_forecast_snapshot(
            "current",
            {"status": "accepted", "accepted_fields": ["confidence"]},
        )
    )

    assert store.data["forecast_snapshots"] == [
        {
            "plan_id": "current",
            "ai": {"status": "accepted", "accepted_fields": ["confidence"]},
            "ai_plan_id": "current",
        },
        {"plan_id": "newer", "ai": None},
        "malformed",
    ]


def test_bucketed_snapshot_preserves_delayed_ai_metadata_and_plan_provenance(
    monkeypatch: object,
) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    store = PlannerStore(object())
    start = datetime(2026, 6, 27, tzinfo=UTC)

    async def replace_then_attach() -> None:
        await store.async_add_forecast_snapshot(
            {"created_at": start, "plan_id": "plan-0", "ai": None}
        )
        await store.async_add_forecast_snapshot(
            {"created_at": start + timedelta(minutes=5), "plan_id": "plan-1", "ai": None}
        )
        await store.async_attach_ai_to_forecast_snapshot(
            "plan-0",
            {"status": "accepted"},
        )
        await store.async_add_forecast_snapshot(
            {"created_at": start + timedelta(minutes=10), "plan_id": "plan-2", "ai": None}
        )

    asyncio.run(replace_then_attach())

    assert store.data["forecast_snapshots"] == [
        {
            "created_at": "2026-06-27T00:10:00+00:00",
            "plan_id": "plan-2",
            "ai": {"status": "accepted"},
            "bucket_plan_ids": ["plan-0", "plan-1"],
            "ai_plan_id": "plan-0",
        }
    ]


def test_bucketed_snapshot_retains_distinct_action_evidence_without_duplicates(
    monkeypatch: object,
) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    store = PlannerStore(object())
    start = datetime(2026, 6, 27, tzinfo=UTC)
    active = {
        "action_id": "plan-0-ev-native-smart-charge",
        "asset": "ev",
        "kind": "ev_schedule",
        "desired_state": {"charging_required_now": True, "allocated_slots": [{"price": -0.1}]},
        "reason_codes": ["negative_price"],
    }
    refreshed_active = {**active, "action_id": "plan-1-ev-native-smart-charge"}
    inactive = {
        **active,
        "action_id": "plan-2-ev-native-smart-charge",
        "desired_state": {"charging_required_now": False, "allocated_slots": []},
        "reason_codes": ["already_at_target"],
    }

    async def add_snapshots() -> None:
        for index, actions in enumerate(([active, "malformed"], [refreshed_active], [inactive])):
            await store.async_add_forecast_snapshot(
                {
                    "created_at": start + timedelta(minutes=5 * index),
                    "plan_id": f"plan-{index}",
                    "actions": actions,
                }
            )

    asyncio.run(add_snapshots())

    actions = store.data["forecast_snapshots"][0]["actions"]
    assert [action["action_id"] for action in actions] == [
        "plan-1-ev-native-smart-charge",
        "plan-2-ev-native-smart-charge",
    ]


def test_bucketed_snapshot_prioritizes_negative_price_ev_action_at_cap(
    monkeypatch: object,
) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    store = PlannerStore(object())
    start = datetime(2026, 6, 27, tzinfo=UTC)

    async def add_snapshots() -> None:
        for index in range(13):
            negative_price = index == 0
            action = {
                "action_id": f"plan-{index}-ev-native-smart-charge",
                "asset": "ev",
                "kind": "ev_schedule",
                "desired_state": (
                    "malformed"
                    if index == 1
                    else {"variant": index}
                    if index == 2
                    else {
                        "charging_required_now": negative_price,
                        "variant": index,
                        "allocated_slots": (
                            [{"import_price": -0.05, "starts_at": "negative"}]
                            if negative_price
                            else []
                        ),
                    }
                ),
            }
            await store.async_add_forecast_snapshot(
                {
                    "created_at": start + timedelta(minutes=index),
                    "plan_id": f"plan-{index}",
                    "actions": [action],
                }
            )

    asyncio.run(add_snapshots())

    actions = store.data["forecast_snapshots"][0]["actions"]
    assert len(actions) == 12
    assert any(
        isinstance(action.get("desired_state"), dict)
        and action["desired_state"].get("allocated_slots")
        and action["desired_state"]["allocated_slots"][0]["import_price"] < 0
        for action in actions
    )


def test_bucketed_snapshot_preserves_successful_recorder_import_summary(
    monkeypatch: object,
) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    store = PlannerStore(object())
    start = datetime(2026, 6, 27, tzinfo=UTC)

    async def add_snapshots() -> None:
        await store.async_add_forecast_snapshot(
            {
                "created_at": start,
                "plan_id": "imported",
                "trip_history": {
                    "recorder_import_reason": "recorder_imported",
                    "record_count": 1,
                },
            }
        )
        await store.async_add_forecast_snapshot(
            {
                "created_at": start + timedelta(minutes=5),
                "plan_id": "recent",
                "trip_history": {
                    "recorder_import_reason": "recorder_import_recent",
                    "record_count": 1,
                },
            }
        )

    asyncio.run(add_snapshots())

    assert store.data["forecast_snapshots"][0]["trip_history"] == {
        "recorder_import_reason": "recorder_imported",
        "record_count": 1,
        "latest_recorder_import_reason": "recorder_import_recent",
    }
    assert storage_module._merge_forecast_bucket_trip_history(
        {"recorder_import_reason": "recorder_imported", "record_count": 1},
        None,
    ) == {"recorder_import_reason": "recorder_imported", "record_count": 1}
    assert storage_module._merge_forecast_bucket_trip_history(
        {"recorder_import_reason": "recorder_import_recent", "record_count": "bad"},
        {"recorder_import_reason": "recorder_no_new_trips", "record_count": False},
    ) == {"recorder_import_reason": "recorder_no_new_trips", "record_count": 0}


def test_store_audit_entry_bounds_mapping_values(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = None
    FakeStore.saved = None
    FakeStore.save_count = 0
    store = PlannerStore(object())
    pre_state = {f"key-{index}": index for index in range(20)}

    asyncio.run(
        store.async_add_outcome(
            ActionOutcome(
                action_id="ev-start",
                attempted_at=datetime(2026, 6, 27, tzinfo=UTC),
                result=OutcomeResult.APPLIED,
                reason="ok",
                pre_state=pre_state,
                post_state=[],
                plan_id="plan-1",
            )
        )
    )

    audit = store.data["execution_audit"][0]
    assert len(audit["pre_state"]) == 12
    assert audit["post_state"] == {}


def test_store_coalesces_materially_identical_dry_run_outcomes(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    store = PlannerStore(object())
    first_at = datetime(2026, 6, 27, tzinfo=UTC)
    second_at = first_at + timedelta(minutes=1)

    async def add_outcomes() -> None:
        for action_id, plan_id, attempted_at in (
            ("generated-action-1", "generated-plan-1", first_at),
            ("generated-action-2", "generated-plan-2", second_at),
        ):
            await store.async_add_outcome(
                ActionOutcome(
                    action_id=action_id,
                    attempted_at=attempted_at,
                    result=OutcomeResult.SKIPPED,
                    reason="dry_run",
                    pre_state={},
                    post_state={},
                    plan_id=plan_id,
                    asset="enphase",
                    kind="restore_ai",
                )
            )

    asyncio.run(add_outcomes())

    assert len(store.data["execution_audit"]) == 1
    assert store.data["execution_audit"][0]["occurrence_count"] == 2
    assert store.data["execution_audit"][0]["last_attempted_at"] == second_at.isoformat()
    assert "outcomes" not in store.data


def test_store_does_not_coalesce_applied_outcomes(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    store = PlannerStore(object())
    now = datetime(2026, 6, 27, tzinfo=UTC)
    outcome = ActionOutcome("action", now, OutcomeResult.APPLIED, "ok", {}, {}, "plan", asset="ev", kind="ev_start")

    asyncio.run(store.async_add_outcome(outcome))
    asyncio.run(store.async_add_outcome(outcome))

    assert len(store.data["execution_audit"]) == 2
    assert "outcomes" not in store.data


@pytest.mark.parametrize("first_dispatched", [False, True])
def test_store_preserves_a_distinct_dispatch_for_skipped_ev_outcomes(
    first_dispatched: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    store = PlannerStore(object())
    now = datetime(2026, 6, 27, tzinfo=UTC)
    refused = ActionOutcome(
        "first", now, OutcomeResult.SKIPPED, "ev_vehicle_suspended", {}, {}, "plan", asset="ev", kind="ev_start",
        command_sent=first_dispatched, ev_start_dispatched_at=now if first_dispatched else None,
    )
    second = now + timedelta(minutes=1)
    dispatched = replace(refused, action_id="second", attempted_at=second,
                         command_sent=True, ev_start_dispatched_at=second)

    async def record_outcomes() -> None:
        await store.async_add_outcome(refused)
        store.record_ev_start_dispatch(replace(dispatched, result=OutcomeResult.PENDING))
        await store.async_add_outcome(dispatched)
        await store.async_add_outcome(replace(dispatched, action_id="third", ev_start_dispatched_at=None))

    asyncio.run(record_outcomes())

    audit = store.data["execution_audit"]
    assert [row["action_id"] for row in audit] == ["first", "second", "third"]
    assert audit[1]["ev_start_dispatched_at"] == second.isoformat()
    assert audit[1]["command_sent"] is True


def test_time_based_retention_preserves_recent_evidence_across_bursts(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    store = PlannerStore(object())
    now = datetime(2026, 6, 30, tzinfo=UTC)
    store.data["forecast_snapshots"] = [
        "malformed",
        {"created_at": (now - timedelta(hours=49)).isoformat(), "plan_id": "expired"},
        *[{"created_at": (now - timedelta(hours=24)).isoformat(), "plan_id": f"burst-{index}"} for index in range(500)],
    ]

    asyncio.run(store.async_add_forecast_snapshot({"created_at": now, "plan_id": "latest"}))
    store.data["dry_run_comparisons"] = [
        {"created_at": (now - timedelta(days=8)).isoformat(), "planned_action_count": 1},
        {"created_at": (now - timedelta(days=1)).isoformat(), "planned_action_count": 2},
    ]
    asyncio.run(store.async_add_dry_run_comparison({"created_at": now, "planned_action_count": 3, "next_action": None}))

    assert len(store.data["forecast_snapshots"]) == 128
    assert all(item["plan_id"] != "expired" for item in store.data["forecast_snapshots"])
    assert all(isinstance(item, dict) for item in store.data["forecast_snapshots"])
    assert [item["planned_action_count"] for item in store.data["dry_run_comparisons"]] == [2, 3]


def test_store_coalesces_dry_run_comparisons_ignoring_generated_metadata(monkeypatch: object) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    store = PlannerStore(object())
    base_action = {
        "asset": "ev",
        "kind": "ev_start",
        "desired_state": {"enabled": True},
        "reason_codes": ["cheap_price"],
    }

    async def add_comparisons() -> None:
        await store.async_add_dry_run_comparison(
            {
                "created_at": "first",
                "plan_id": "plan-1",
                "planned_action_count": 1,
                "next_action": {**base_action, "action_id": "a-1"},
            }
        )
        await store.async_add_dry_run_comparison(
            {
                "created_at": "second",
                "plan_id": "plan-2",
                "planned_action_count": 1,
                "next_action": {**base_action, "action_id": "a-2"},
            }
        )

    asyncio.run(add_comparisons())

    assert len(store.data["dry_run_comparisons"]) == 1
    assert store.data["dry_run_comparisons"][0]["occurrence_count"] == 2


def test_audit_dedup_helpers_handle_malformed_and_sparse_records() -> None:
    assert _same_audit_outcome("bad", {}) is False
    assert _same_dry_run_comparison({}, "bad") is False
    assert _dry_run_signature(
        {"next_action": "unknown", "recent_outcomes": ["bad", {"asset": "ev", "result": "skipped"}]}
    ) == {
        "planned_action_count": None,
        "next_action": "unknown",
        "estimated_daily_cost": None,
        "recent_outcomes": [
            {
                "asset": "ev",
                "kind": None,
                "desired_state": None,
                "result": "skipped",
                "reason": None,
                "service_target": None,
                "pre_state": None,
                "post_state": None,
            }
        ],
    }
    outcome = ActionOutcome(
        action_id="ev",
        attempted_at=datetime(2026, 6, 27, tzinfo=UTC),
        result=OutcomeResult.SKIPPED,
        reason="dry_run",
        pre_state={},
        post_state={},
        plan_id="plan",
        desired_state={"target_soc_percent": 80},
    )
    assert _audit_entry(outcome)["desired_state"] == {"target_soc_percent": 80}
    naive = datetime(2026, 6, 27)
    assert _record_timestamp({"created_at": naive}) == naive.replace(tzinfo=UTC)
    assert _record_timestamp({"created_at": "bad"}) is None
    assert _record_timestamp("bad") is None


def test_canonical_audit_migrates_legacy_once_and_preserves_provenance() -> None:
    legacy = {
        "attempted_at": "2026-09-05T00:00:00+00:00", "action_id": "action",
        "asset": "ev", "result": "skipped", "reason": "unchanged",
        "desired_state": {"enabled": True}, "occurrence_count": 3,
        "last_attempted_at": "2026-09-05T00:10:00+00:00",
        "pre_state": {}, "post_state": {}, "raw_prompt": "must disappear",
    }
    normalized = storage_module._normalize_loaded_data({"outcomes": [None, legacy]})
    assert "outcomes" not in normalized
    assert normalized["audit_history_version"] == 1
    record = normalized["execution_audit"][0]
    assert record["occurrence_count"] == 3
    assert record["last_attempted_at"] == legacy["last_attempted_at"]
    assert record["desired_state"] == {"enabled": True}
    assert "raw_prompt" not in record
    assert storage_module._normalize_loaded_data(normalized) == normalized
    both = storage_module._normalize_loaded_data({"execution_audit": [record], "outcomes": [legacy, legacy]})
    assert both["execution_audit"] == [record]
    assert storage_module.audit_records({"execution_audit": ["bad"], "outcomes": [legacy]}) == [legacy]
    assert storage_module.audit_records({"execution_audit": None, "outcomes": None}) == []
    invalid = storage_module._audit_entry({**legacy, "occurrence_count": True, "last_attempted_at": 3})
    assert "occurrence_count" not in invalid and "last_attempted_at" not in invalid


def test_ai_attempt_is_durable_before_dispatch_inside_refresh_batch(monkeypatch: Any) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.saved = None
    store = PlannerStore(object())
    async def run() -> None:
        async with store.async_delay_save():
            await store.async_save_ai_attempt({"created_at": "2026-09-05T00:00:00+00:00"})
            assert FakeStore.saved["ai_last_attempt"]["created_at"] == "2026-09-05T00:00:00+00:00"
    asyncio.run(run())


def test_malformed_optional_ev_telemetry_is_normalized_without_rewriting_legacy_store() -> None:
    assert "ev_telemetry" not in storage_module._normalize_loaded_data({})
    assert storage_module._normalize_loaded_data({"ev_telemetry": []})["ev_telemetry"]["budget_uncertain"] is True


def test_action_ledger_survives_audit_rotation_and_reload(monkeypatch):
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = None
    store = PlannerStore(object())
    now = datetime.now(UTC)

    async def run():
        await store.async_add_outcome(ActionOutcome(
            action_id="start", attempted_at=now, result=OutcomeResult.APPLIED,
            reason="hvac_action_applied", asset="daikin", kind="set_hvac", pre_state={}, post_state={}, plan_id="test",
        ))
        for i in range(105):
            await store.async_add_outcome(ActionOutcome(
                action_id=str(i), attempted_at=now, result=OutcomeResult.SKIPPED,
                reason=f"no_change_{i}", asset="daikin", kind="set_hvac", pre_state={}, post_state={}, plan_id="test",
            ))
        assert len(store.data["execution_audit"]) == 100
        assert len(store.data["action_attempts"]) == 1
        reloaded = storage_module._normalize_loaded_data(store.data)
        assert reloaded["action_attempts"] == store.data["action_attempts"]
    asyncio.run(run())


def test_calendar_history_persists_with_plan_and_survives_reload(monkeypatch):
    from custom_components.ha_energy_planner.calendar_history import update_calendar_history

    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = None
    FakeStore.loaded_by_key = None
    now = datetime.now(UTC)
    event = {
        "start": (now - timedelta(hours=2)).isoformat(),
        "end": (now - timedelta(hours=1)).isoformat(),
        "uid": "past", "summary": "EV: Charge", "description": "Charging was observed.",
        "confirmed_start": (now - timedelta(hours=2)).isoformat(),
    }
    plan = EnergyPlan(
        plan_id="history", created_at=now, horizon_hours=24, interval_minutes=5,
        status="current", health=InputHealth.HEALTHY, mode=PlannerMode.ACTIVE_HEALTHY,
        summary="test", confidence=0.9, estimated_daily_cost=2.0, actions=[], preview=[],
    )

    async def run():
        store = PlannerStore(object(), "history-entry")
        await store.async_save_plan(plan, calendar_events=[event])
        assert FakeStore.saved["active_plan"]["plan_id"] == "history"
        FakeStore.loaded = deepcopy(FakeStore.saved)
        restored = PlannerStore(object(), "history-entry")
        await restored.async_load()
        await restored.async_save_plan(plan, calendar_events=[])
        assert restored.data["calendar_history"] == update_calendar_history({}, [event], now)

    asyncio.run(run())


def test_loading_unsorted_legacy_history_persists_newest_confirmations(monkeypatch):
    from custom_components.ha_energy_planner.calendar_history import CALENDAR_HISTORY_HARD_CAP

    monkeypatch.setattr(storage_module, "Store", FakeStore)
    monkeypatch.setattr(FakeStore, "loaded_by_key", None)
    monkeypatch.setattr(FakeStore, "saved", None)
    now = datetime.now(UTC)
    records = []
    for index in range(CALENDAR_HISTORY_HARD_CAP + 1):
        start = (now - timedelta(minutes=index + 2)).isoformat()
        records.append({"uid": f"confirmation-{index}", "summary": "Confirmed action",
                        "start": start, "end": (now - timedelta(minutes=index + 1)).isoformat(),
                        "confirmed_start": start})
    # Legacy confirmation handlers appended delayed outcomes after newer entries.
    legacy = {"calendar_history": {"history": [*reversed(records[:-1]), records[-1]], "pending": []}}
    monkeypatch.setattr(FakeStore, "loaded", deepcopy(legacy))
    store = PlannerStore(object(), "unsorted-history")

    asyncio.run(store.async_load())

    expected = list(reversed(records[:-1]))
    assert store.data["calendar_history"]["history"] == expected
    assert FakeStore.saved["calendar_history"]["history"] == expected
    monkeypatch.setattr(FakeStore, "loaded", deepcopy(FakeStore.saved))
    restored = PlannerStore(object(), "unsorted-history")
    asyncio.run(restored.async_load())
    assert restored.data["calendar_history"]["history"] == expected
    assert legacy["calendar_history"]["history"][-1] == records[-1]


def test_store_records_discrete_confirmation_and_filters_unconfirmed_history(monkeypatch):
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    now = datetime.now(UTC)
    item = {
        "uid": "profile", "summary": "Enphase: Set profile", "start": (now - timedelta(seconds=1)).isoformat(),
        "end": (now + timedelta(minutes=5)).isoformat(), "description": "Planned profile change.",
    }

    async def run():
        store = PlannerStore(object(), "confirmed-action")
        from custom_components.ha_energy_planner.calendar_history import update_calendar_history

        store.data["calendar_history"] = update_calendar_history({}, [item], now)
        await store.async_add_outcome(ActionOutcome(
            action_id="profile", attempted_at=now, result=OutcomeResult.APPLIED, reason="enphase_profile_applied",
            pre_state={}, post_state={}, asset="enphase", kind="set_profile", plan_id="plan",
        ))
        await store.async_save_calendar_events([item], now=now + timedelta(seconds=2))
        history = store.data["calendar_history"]
        assert history["pending"] == []
        assert len(history["history"]) == 1
        assert history["history"][0]["confirmed_action"] == "true"
        assert FakeStore.saved["calendar_history"] == history

    asyncio.run(run())


def test_calendar_plan_source_is_available_before_persistence_finishes(monkeypatch):
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    now = datetime.now(UTC)
    plan = EnergyPlan(
        plan_id="publishing", created_at=now, horizon_hours=24, interval_minutes=5,
        status="current", health=InputHealth.HEALTHY, mode=PlannerMode.ACTIVE_HEALTHY,
        summary="test", confidence=0.9, estimated_daily_cost=2.0, actions=[], preview=[],
    )

    async def run():
        store = PlannerStore(object(), "publishing")
        entered, release = asyncio.Event(), asyncio.Event()
        async def persist(snapshot):
            entered.set()
            await release.wait()
        store._store.async_save = persist
        task = asyncio.create_task(store.async_save_plan(plan, calendar_events=[]))
        await entered.wait()
        assert store.data["active_plan"]["plan_id"] == plan.plan_id
        assert store.calendar_plan is plan
        assert not task.done()
        release.set()
        await task

    asyncio.run(run())


@pytest.mark.parametrize("invalidated", [None, "before_stage", "during_stage"])
def test_staged_plan_checks_currentness_before_writing(monkeypatch, invalidated):
    monkeypatch.setattr(storage_module, "Store", FakeStore)

    async def run():
        store = PlannerStore(object(), "staged")
        writes = []
        current = invalidated != "before_stage"

        async def save(data):
            assert store.pending_calendar_plan is None
            writes.append(data)

        def stage():
            nonlocal current
            store.record_production({"dry_run_ready_cycles": 3})
            if invalidated == "during_stage":
                current = False
            return True

        store._store.async_save = save
        store.data["production"] = {"dry_run_ready_cycles": 2}
        outcome = await store.async_publish_plan(stage, lambda: current)
        if invalidated is None:
            assert outcome is True
            assert len(writes) == 1
            assert store.data["production"]["dry_run_ready_cycles"] == 3
        else:
            assert outcome is None
            assert not writes
            assert store.data["production"]["dry_run_ready_cycles"] == 2

    asyncio.run(run())


def test_failed_plan_stage_leaves_candidate_unpublished(monkeypatch):
    monkeypatch.setattr(storage_module, "Store", FakeStore)

    async def run():
        store = PlannerStore(object(), "staged")

        def stage():
            store.record_production({"dry_run_ready_cycles": 3})
            raise ValueError("invalid plan evidence")

        with pytest.raises(ValueError, match="invalid plan evidence"):
            await store.async_publish_plan(stage, lambda: True)
        assert not store.data["production"]

    asyncio.run(run())


@pytest.mark.parametrize("invalidation", [
    None, "before_save", "stop_changed", "exposure_changed", "promotion_changed", "promotion_failed",
])
def test_staged_ev_release_keeps_canonical_recovery_until_admission(monkeypatch, invalidation):
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    monkeypatch.setattr(FakeStore, "loaded_by_key", None)

    async def run():
        store = PlannerStore(object(), "staged-ev-release")
        owned = {"ev_smart_charging_state": {"ev_power_limit_entity": "9"}}
        reservation = {"active": True, "load_kw": 7}
        store.data.update(ownership=owned, ev_grid_reservation=reservation)
        release = {"ownership": {}, "ev_grid_reservation": {"active": False}, "ev_telemetry": {}}
        current = invalidation != "before_save"
        writes = []
        notified = []

        def ownership_changed():
            notified.append(store.data["ownership"])

        async def save(data):
            nonlocal current
            writes.append(data)
            assert store.data["ownership"] == owned and store.data["ev_grid_reservation"] == reservation
            if invalidation == "stop_changed" or (invalidation == "promotion_changed" and len(writes) == 2):
                current = False
            if invalidation == "promotion_failed" and len(writes) == 2:
                raise OSError("canonical write failed")
            if invalidation == "exposure_changed":
                with store.defer_save():
                    await store.async_save_ev_telemetry({"command_exposure": {"reserved_kw": 8}})

        store._store.async_save = save
        store.async_add_ownership_listener(ownership_changed)
        if invalidation == "promotion_failed":
            with pytest.raises(OSError, match="canonical write failed"):
                await store.async_publish_ev_release(lambda: release, lambda: current)
            admitted = False
        else:
            admitted = await store.async_publish_ev_release(lambda: release, lambda: current)
        assert admitted is (invalidation is None)
        assert notified == ([{}] if admitted else [])
        if invalidation == "before_save":
            assert writes == []
        else:
            assert writes[0]["_pending_ev_release"] == release
            monkeypatch.setattr(FakeStore, "loaded", writes[0])
            recovered = PlannerStore(object(), "staged-ev-release")
            await recovered.async_load()
            assert recovered.data["ownership"] == owned and recovered.data["ev_grid_reservation"] == reservation
            assert "_pending_ev_release" not in recovered.data
        if admitted:
            assert len(writes) == 2 and all(writes[-1][key] == value for key, value in release.items())
            monkeypatch.setattr(FakeStore, "loaded", writes[-1])
            interrupted = PlannerStore(object(), "staged-ev-release")
            assert not await interrupted.async_remove_if_safe()
            await interrupted.async_load()
            assert interrupted.data["ownership"] == owned and interrupted.data["ev_grid_reservation"] == reservation
            assert "_pending_ev_release_recovery" not in interrupted.data

            async def finish(data):
                writes.append(data)

            store._store.async_save = finish
            await store.async_flush()
            assert len(writes) == 3 and "_pending_ev_release_recovery" not in writes[-1]
            assert not store._is_dirty
        elif invalidation in {"promotion_changed", "promotion_failed"}:
            assert len(writes) == 3 and writes[-1]["ownership"] == owned
            assert writes[-1]["ev_grid_reservation"] == reservation and not store._is_dirty
        assert store.data["ownership"] == ({} if admitted else owned)
        if invalidation == "exposure_changed":
            assert store.data["ev_telemetry"]["command_exposure"] == {"reserved_kw": 8}

    asyncio.run(run())


def test_staged_publication_references_retained_history_without_copying_it(monkeypatch):
    monkeypatch.setattr(storage_module, "Store", FakeStore)

    async def run():
        store = PlannerStore(object(), "staged-history")
        now = datetime(2026, 11, 28, tzinfo=UTC)
        keys = ("forecast_snapshots", "dry_run_comparisons")
        # Include an expired row and an interval bucket that the proposal replaces.
        retained = [
            {"created_at": (now - age).isoformat(), "plan_id": str(age), "planned_action_count": 0}
            for age in (timedelta(days=8), timedelta(hours=1), timedelta(0))
        ]
        for key in keys:
            store.data[key] = list(retained)
        candidate = {"created_at": (now + timedelta(minutes=1)).isoformat(),
                     "plan_id": "candidate", "planned_action_count": 1}
        writes = []

        async def save(data):
            writes.append(data)

        def stage():
            store.record_forecast_snapshot(candidate)
            store.record_dry_run_comparison(candidate)
            return True

        store._store.async_save = save
        assert await store.async_publish_plan(stage, lambda: True)
        await store.async_flush_deferred()
        proposed, promoted = writes
        for key in keys:
            expected = dict(candidate)
            if key == "forecast_snapshots":
                expected["bucket_plan_ids"] = [retained[-1]["plan_id"]]
            assert proposed[key] == retained
            assert proposed["_pending_plan_publication"][key] == [1, expected]
            assert promoted[key] == [retained[1], expected]
        assert "_pending_plan_publication" not in promoted

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["accepted", "obsolete", "conflict", "cancelled", "failed"])
def test_candidate_save_recovers_only_canonical_plan(monkeypatch, tmp_path, outcome):
    import json
    from dataclasses import replace
    from pathlib import Path

    from homeassistant.core import HomeAssistant
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers.storage import Store as HomeAssistantStore
    from homeassistant.util.file import WriteError

    previous = EnergyPlan(
        plan_id="previous", created_at=datetime.now(UTC), horizon_hours=24, interval_minutes=5,
        status="current", health=InputHealth.HEALTHY, mode=PlannerMode.DRY_RUN,
        summary="test", confidence=0.9, estimated_daily_cost=2.0, actions=[], preview=[],
    )
    candidate = replace(previous, plan_id="candidate")
    pending_key = "_pending_plan_publication"
    write_data = HomeAssistantStore._async_write_data

    async def run():
        hass = HomeAssistant(str(tmp_path))
        try:
            store = PlannerStore(hass, "staged")
            path = Path(store._store.path)
            entered, release = asyncio.Event(), asyncio.Event()
            current = True

            def saved_data():
                return json.loads(path.read_text())["data"]

            async def write(backend, envelope):
                pending = pending_key in envelope["data"]
                if pending and outcome == "failed":
                    raise WriteError("simulated file write failure")
                await write_data(backend, envelope)
                if pending:
                    # Pause after the atomic write, before its acknowledgement.
                    entered.set()
                    await release.wait()

            async with store.async_delay_save():
                await store.async_save_plan(previous, calendar_events=[])
                await store.async_save_production({"dry_run_ready_cycles": 2})

            def stage():
                store.record_plan(candidate, calendar_events=[])
                store.record_production({"dry_run_ready_cycles": 3})
                return candidate

            monkeypatch.setattr(HomeAssistantStore, "_async_write_data", write)
            operation = store.async_publish_plan(stage, lambda: current)
            if outcome == "failed":
                with pytest.raises(HomeAssistantError, match="storage_write_failed"):
                    await operation
                assert store.calendar_plan is previous
                assert store.pending_calendar_plan is None
                assert pending_key not in saved_data()
            else:
                task = asyncio.create_task(operation)
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    assert store.calendar_plan is previous
                    assert store.pending_calendar_plan is candidate
                    assert store.data["active_plan"]["plan_id"] == previous.plan_id
                    snapshot = saved_data()
                    assert snapshot["active_plan"]["plan_id"] == previous.plan_id
                    assert snapshot["production"]["dry_run_ready_cycles"] == 2
                    pending = snapshot[pending_key]
                    assert pending["active_plan"]["plan_id"] == candidate.plan_id
                    assert pending["production"]["dry_run_ready_cycles"] == 3
                    if outcome == "accepted":
                        with store.defer_save():
                            await store.async_save_control_pause({"reason": "independent_update"})
                    if outcome == "conflict":
                        with store.defer_save():
                            await store.async_save_production({"dry_run_ready_cycles": 0})
                    if outcome == "cancelled":
                        task.cancel()
                        await asyncio.sleep(0)
                        assert not task.done()
                    if outcome == "obsolete":
                        current = False
                finally:
                    release.set()
                if outcome == "cancelled":
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    assert await task is (candidate if outcome == "accepted" else None)
                assert saved_data() == snapshot
                assert store.calendar_plan is (candidate if outcome == "accepted" else previous)
                assert store.pending_calendar_plan is None

            expected_plan = candidate if outcome == "accepted" else previous
            expected_count = {"accepted": 3, "conflict": 0}.get(outcome, 2)
            assert store.data["production"]["dry_run_ready_cycles"] == expected_count
            if outcome in {"accepted", "conflict"}:
                await store.async_flush_deferred()
                assert pending_key not in saved_data()
            elif outcome != "failed":
                await store.async_flush_deferred()
                assert saved_data() == snapshot

            restarted = PlannerStore(hass, "staged")
            await restarted.async_load()
            assert restarted.data["active_plan"]["plan_id"] == expected_plan.plan_id
            assert restarted.data["production"]["dry_run_ready_cycles"] == expected_count
            assert pending_key not in restarted.data
            assert pending_key not in saved_data()
            if outcome == "accepted":
                assert restarted.data["control_pause"] == {"reason": "independent_update"}
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


@pytest.mark.parametrize("ledger", [True, False])
def test_reload_cleans_missing_control_attempts_but_preserves_uncertain_commands(monkeypatch, ledger):
    from custom_components.ha_energy_planner.action_limits import action_budget

    monkeypatch.setattr(storage_module, "Store", FakeStore)
    now = datetime.now(UTC)
    missing = dict(asset="ev", kind="ev_stop", result="failed", reason="ev_control_unavailable",
                   attempted_at=now.isoformat())
    attempted = {**missing, "reason": "ev_control_service_failed"}
    rows = [missing] * 68 + [attempted]
    loaded = {"execution_audit": rows, **({"action_attempts": rows} if ledger else {})}
    monkeypatch.setattr(FakeStore, "loaded", loaded)
    monkeypatch.setattr(FakeStore, "loaded_by_key", None)
    store = PlannerStore(object())
    asyncio.run(store.async_load())
    assert store.data["action_attempts"] == [attempted]
    assert len(store.data["execution_audit"]) == 69
    assert action_budget(store.data["action_attempts"], {"max_daily_ev_actions": 10}, now, "ev")["remaining"] == 9
    assert FakeStore.saved["action_attempts"] == [attempted]


@pytest.mark.parametrize("ledger", [False, True])
def test_reload_retains_dispatched_target_loss_and_prunes_legacy_local_rejections(monkeypatch, ledger):
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    now = datetime.now(UTC)
    missing = dict(asset="ev", kind="ev_start", result="failed", reason="ev_control_unavailable",
                   attempted_at=now.isoformat())
    dispatched = {**missing, "command_sent": True}
    rows = [missing, dispatched]
    monkeypatch.setattr(FakeStore, "loaded", {"execution_audit": rows, **({"action_attempts": rows} if ledger else {})})
    monkeypatch.setattr(FakeStore, "loaded_by_key", None)
    store = PlannerStore(object())
    asyncio.run(store.async_load())
    assert store.data["action_attempts"] == [dispatched]
    assert store.data["execution_audit"][-1]["command_sent"] is True
    assert "command_sent" not in store.data["execution_audit"][0]


def test_climate_audit_is_durable_bounded_deduplicated_and_isolated(monkeypatch):
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    monkeypatch.setattr(FakeStore, "loaded_by_key", None)
    store = PlannerStore(object(), "climate-audit")
    now = datetime.now(UTC) - timedelta(minutes=2)
    store.data["climate_audit"] = [None, {"last_at": "invalid"}, {"last_at": (now - timedelta(days=31)).isoformat()}]
    evidence = {
        "stage": "service_failed",
        "phase": "restoration",
        "entity_id": "climate.zone",
        "failure_category": "ValueError",
        "requested": {"temperature": 20, "api_key": "secret"},
        "raw_payload": "secret",
        "context_id": "first",
    }
    store.record_climate_event(evidence, now=now)
    store.record_climate_event({**evidence, "context_id": "second"}, now=now + timedelta(seconds=1))
    assert len(store.data["climate_audit"]) == 1
    record = store.data["climate_audit"][0]
    assert record["occurrence_count"] == 2 and record["first_at"] == now.isoformat()
    assert "secret" not in repr(record)
    for i in range(110):
        store.record_climate_event(
            {"stage": "issued", "entity_id": f"climate.zone_{i}"}, now=now + timedelta(seconds=i + 2)
        )
    assert len(store.data["climate_audit"]) == 100
    retained = deepcopy(store.data["climate_audit"])
    for i in range(105):
        asyncio.run(
            store.async_add_outcome(
                ActionOutcome(
                    str(i),
                    now,
                    OutcomeResult.SKIPPED,
                    "already_selected",
                    {},
                    {},
                    "plan",
                    asset="enphase",
                    kind="set_profile",
                )
            )
        )
    assert store.data["climate_audit"] == retained
    FakeStore.loaded = deepcopy(FakeStore.saved)
    restarted = PlannerStore(object(), "climate-audit")
    asyncio.run(restarted.async_load())
    assert restarted.data["climate_audit"] == retained


def test_climate_audit_rejects_expired_future_and_unsupported_records_on_read():
    """Retention applies even when the climate has been inactive for weeks."""
    from custom_components.ha_energy_planner.storage import climate_audit_records

    now = datetime.now(UTC)
    assert climate_audit_records({"climate_audit": {}}, now) == []
    valid = {"version": 1, "last_at": now.isoformat(), "stage": "issued"}
    stale = {"last_at": (now - timedelta(days=31)).isoformat()}
    future = {"last_at": (now + timedelta(days=1)).isoformat()}
    unsupported = {**valid, "version": 2}
    data = {"climate_audit": [stale, future, unsupported, valid]}
    assert climate_audit_records(data, now) == [valid]
    assert storage_module._normalize_loaded_data(data)["climate_audit"] == [valid]


def test_climate_outcome_start_timestamp_cannot_discard_later_command_evidence(monkeypatch):
    """An outcome is attempted before dispatch; audit retention uses completion time."""
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    store = PlannerStore(object(), "chronological-climate")
    start = datetime.now(UTC) - timedelta(seconds=1)
    store.record_climate_event({"stage": "issued", "entity_id": "switch.zone", "service": "turn_on"})
    store.record_climate_event({"stage": "confirmed", "entity_id": "switch.zone", "observed": {"mode": "on"}})
    asyncio.run(
        store.async_add_outcome(
            ActionOutcome(
                "action",
                start,
                OutcomeResult.APPLIED,
                "hvac_action_applied",
                {},
                {},
                "plan",
                asset="daikin",
                kind="set_hvac",
            )
        )
    )
    assert [r["stage"] for r in store.data["climate_audit"]] == ["issued", "confirmed", "outcome"]


def test_climate_outcome_diagnostics_keep_existing_shape_and_readback_after_general_audit_rotation(monkeypatch):
    from custom_components.ha_energy_planner.diagnostics import climate_diagnostics

    monkeypatch.setattr(storage_module, "Store", FakeStore)
    store = PlannerStore(object(), "climate-outcomes")
    outcome = ActionOutcome(
        "release",
        datetime.now(UTC),
        OutcomeResult.RESTORED,
        "hvac_restored",
        {"daikin_climate_entity": "heat", "climate.zone": "heat"},
        {"daikin_climate_entity": "off", "climate.zone": "off"},
        "plan",
        asset="daikin",
        kind="release_hvac",
        service_target="climate.main",
        desired_state={"target_temperature": 19},
    )
    asyncio.run(store.async_add_outcome(outcome))
    canonical = store.data["execution_audit"][-1]
    assert climate_diagnostics(store.data, None)["last_outcome"] == canonical
    store.data["execution_audit"] = [{"asset": "enphase"}] * 100
    result = climate_diagnostics(store.data, None)
    assert result["last_outcome"] == result["last_release"] == canonical
    assert result["climate_audit"][-1]["observed"] == outcome.post_state


def test_climate_outcome_retry_deduplication_preserves_redacted_last_readback(monkeypatch):
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    store = PlannerStore(object(), "retry-audit")
    now = datetime.now(UTC)
    for index in range(2):
        asyncio.run(
            store.async_add_outcome(
                ActionOutcome(
                    f"attempt-{index}",
                    now + timedelta(seconds=index),
                    OutcomeResult.FAILED,
                    "hvac_release_failed",
                    {},
                    {"climate.zone": "off", "api_key": "secret", "raw_payload": {"vendor": "secret"}},
                    f"plan-{index}",
                    asset="daikin",
                    kind="release_hvac",
                    command_sent=True,
                )
            )
        )
    audit = store.data["climate_audit"]
    assert len(audit) == 1 and audit[0]["occurrence_count"] == 2
    assert audit[0]["outcome"]["action_id"] == "attempt-1"
    assert audit[0]["outcome"]["post_state"] == {"climate.zone": "off"}
    assert audit[0]["outcome"]["command_sent"] is True
    assert "secret" not in repr(audit)


def test_restore_notification_failures_survive_reload_without_raw_reason_text(monkeypatch: Any) -> None:
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = None
    FakeStore.saved = None
    store = PlannerStore(object())
    failures = {"all": ["daikin", "ev"], "ev": ["ev"]}
    asyncio.run(store.async_save_restore_notification_failures(failures))
    assert FakeStore.saved["restore_notification_failures"] == failures
    FakeStore.loaded = FakeStore.saved
    reloaded = PlannerStore(object())
    asyncio.run(reloaded.async_load())
    assert reloaded.data["restore_notification_failures"] == failures


def test_export_restoration_history_survives_storage_reload_and_duplicate_outcome(monkeypatch):
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded = None
    FakeStore.loaded_by_key = None
    now = datetime.now(UTC)

    async def run():
        store = PlannerStore(object(), "export-restoration")
        outcome = ActionOutcome(
            action_id="restore_export_limit-1790813400.0", plan_id="manual", attempted_at=now,
            asset="enphase_export_limit", kind="restore_export_limit", result=OutcomeResult.RESTORED,
            reason="export_limit_restored", pre_state={"watts": None, "slew_rate": 77},
            post_state={"watts": 0, "slew_rate": 77}, desired_state={"watts": 0},
        )
        await store.async_add_outcome(outcome)
        history = deepcopy(store.data["calendar_history"]["history"])
        assert len(history) == 1
        assert history[0]["summary"] == "Enphase Export Limit: Restored Enabled — 0 W (confirmed)"
        FakeStore.loaded = deepcopy(FakeStore.saved)
        restored = PlannerStore(object(), "export-restoration")
        await restored.async_load()
        outcome.attempted_at += timedelta(minutes=1)
        await restored.async_add_outcome(outcome)
        await restored.async_save_calendar_events([], now=outcome.attempted_at)
        assert restored.data["calendar_history"]["history"] == history
        assert FakeStore.saved["calendar_history"]["history"] == history

    asyncio.run(run())


def test_vehicle_refusal_and_issued_attempt_survive_store_reload(monkeypatch):
    from custom_components.ha_energy_planner.ev_telemetry import vehicle_suspension_evidence
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    FakeStore.loaded_by_key = None
    FakeStore.loaded = None
    store = PlannerStore(object())
    record = {"version": 1, "vehicle_suspended": True,
              "vehicle_refusal": {"identity": ["vehicle"], "target_soc": 80, "feedback": "SUSPENDED_EV"}}
    asyncio.run(store.async_save_ev_telemetry(record))
    now = datetime.now(UTC)
    outcome = ActionOutcome("ev", now, OutcomeResult.SKIPPED, "ev_vehicle_suspended", {}, {}, "plan",
                            asset="ev", kind="ev_start", command_sent=True)
    asyncio.run(store.async_add_outcome(outcome))
    FakeStore.loaded = deepcopy(FakeStore.saved)
    reloaded = PlannerStore(object())
    asyncio.run(reloaded.async_load())
    assert reloaded.data["action_attempts"][-1]["command_sent"] is True
    assert vehicle_suspension_evidence(reloaded.data["ev_telemetry"], {
        "suspension_identity": ["vehicle"], "target_soc": 80, "connected": True, "charging": False,
    })["vehicle_suspended"]
    FakeStore.loaded = None


def test_ai_decision_history_records_only_bounded_local_changes(monkeypatch):
    monkeypatch.setattr(storage_module, "Store", FakeStore)
    store = PlannerStore(object())
    now = datetime(2026, 12, 12, tzinfo=UTC)
    plan = EnergyPlan("test", now, 24, 5, "current", InputHealth.HEALTHY, PlannerMode.DRY_RUN,
                      "summary", 1.0, None, [], [])
    plan.decision_audit = {"source": "ai", "ai_status": "ai_accepted",
                           "ai_rationale": "The model prioritised configured comfort.", "raw": "private"}
    store.record_plan(plan, calendar_events=None)
    store.record_plan(plan, calendar_events=None)
    history = store.data["ai_decisions"]
    assert len(history) == 1 and history[0]["summary"]["rationale"] == "comfort"
    assert "private" not in str(history)
    for i in range(105):
        plan.decision_audit["ai_status"] = "ai_waiting" if i % 2 else "ai_accepted"
        store.record_plan(plan, calendar_events=None)
    assert len(store.data["ai_decisions"]) == 100
    assert storage_module._normalize_loaded_data(store.data)["ai_decisions"] == store.data["ai_decisions"]


def test_ai_history_reload_discards_unexpected_fields_and_oversized_actions():
    from custom_components.ha_energy_planner.ai_schedule import MAX_ACTIONS

    rows = [None, {"prompt": "private", "summary": {
        "status": {"raw": "private"}, "rationale": "private", "response": "private",
        "actions": [{"kind": "set_hvac", "raw": "private", "start": "private"}] * (MAX_ACTIONS + 1),
    }}]
    row, = storage_module._normalize_loaded_data({"ai_decisions": rows})["ai_decisions"]
    assert len(row["summary"]["actions"]) == MAX_ACTIONS
    assert row["summary"]["status"] == "unknown"
    assert "private" not in str(row)
