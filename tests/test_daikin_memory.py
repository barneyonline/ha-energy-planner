"""Mode-specific AirBase memories and reversible Off acquisition."""

from __future__ import annotations

import asyncio
import json
import logging
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import unquote

import pytest
from homeassistant.helpers import entity_registry
from test_hvac_adapter import FakeState, _action
from test_zone_control import BED, BED_CLIMATE, MAIN, MAIN_CLIMATE, PAIRS, data, device, room_context
from test_zone_temperature import NOW

from custom_components.ha_energy_planner import hvac_adapter as adapter_module
from custom_components.ha_energy_planner.const import (
    CONF_DAIKIN_CLIMATE,
    CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY,
    CONF_HVAC_ZONE_CONTROL,
    HVAC_DRY_TAKEOVER_SUMMARY,
    HVAC_DRY_ZONE_TARGETS_ABSENT,
)
from custom_components.ha_energy_planner.coordinator import EnergyPlannerCoordinator
from custom_components.ha_energy_planner.daikin_memory import MEMORY_KEY, OFF_START_OPTION, provider, read_memory
from custom_components.ha_energy_planner.discovery import CapabilityDiscovery
from custom_components.ha_energy_planner.hvac_adapter import DaikinHVACAdapter
from custom_components.ha_energy_planner.hvac_control import HVACOwnershipTransaction
from custom_components.ha_energy_planner.zone_control import desired_fields


class Values:
    def __init__(self):
        self.control = {"pow": "0", "mode": "1", "stemp": "19", "dt1": "19", "dt2": "23"}
        self.model = {"heat_l": "16", "heat_h": "32", "cool_l": "16", "cool_h": "32", "en_zone": "2"}
        self.zones = {"zone_onoff": "1;0", "lztemp_h": "20;20", "lztemp_c": "24;24"}

    def values_for_resource(self, resource):
        return (
            self.control
            if resource.endswith("get_control_info")
            else self.model
            if resource.endswith("get_model_info")
            else self.zones
        )


@pytest.fixture
def system(monkeypatch):
    monkeypatch.setattr(adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0.03)
    monkeypatch.setattr(adapter_module, "_STATE_CONFIRMATION_POLL_SECONDS", 0.001)
    monkeypatch.setattr(adapter_module.dt_util, "utcnow", lambda: NOW)
    c = room_context(main=25, bed=25)
    c.current_hvac_mode = "off"
    hass = device(c)
    values = Values()
    reads = []

    async def update(resources, **kwargs):
        reads.append((resources, kwargs))

    cls = type("DaikinAirBase", (), {"__module__": "pydaikin.daikin_airbase"})
    airbase = cls()
    airbase.mac, airbase.values, airbase.update_status = "controller", values, update
    coordinator = SimpleNamespace(device=airbase, last_update_success=True)
    entry = SimpleNamespace(runtime_data=coordinator)
    hass.config_entries = SimpleNamespace(async_get_entry=lambda key: entry)
    for index, entity in enumerate(PAIRS.values()):
        hass.zone_registry_entries[entity].unique_id = f"controller-zone{index}-temperature"
    for index, entity in enumerate(PAIRS):
        hass.zone_registry_entries[entity].unique_id = f"controller-zone{index}"
    monkeypatch.setattr(
        entity_registry,
        "async_get",
        lambda _: SimpleNamespace(async_get=lambda entity: hass.zone_registry_entries.get(entity)),
    )
    hass.states.values["climate.head"] = FakeState(
        "off",
        {
            "temperature": 19,
            "min_temp": 16,
            "max_temp": 32,
            "target_temp_step": 1,
            "hvac_modes": ["off", "heat", "cool"],
        },
    )
    hass.states.values[MAIN], hass.states.values[BED] = "on", "off"
    for entity in PAIRS.values():
        hass.states.values[entity] = FakeState("off", {"temperature": None, "min_temp": 17, "max_temp": 21})
    modes = {
        "heat": {"head": 19, "zones": {MAIN_CLIMATE: 20, BED_CLIMATE: 20}},
        "cool": {"head": 23, "zones": {MAIN_CLIMATE: 24, BED_CLIMATE: 24}},
    }
    selected = ["heat"]
    original = hass.services.async_call

    def publish():
        head = hass.states.get("climate.head")
        mode = selected[0]
        head.attributes.update(
            temperature=modes[mode]["head"],
            min_temp=16,
            max_temp=32,
            target_temp_step=1,
            hvac_modes=["off", "heat", "cool", "dry"],
        )
        hass.states.values["climate.head"] = head
        for index, (actuator, entity) in enumerate(PAIRS.items()):
            enabled = head.state != "off" and hass.states.get(actuator).state == "on"
            hass.states.values[entity] = FakeState(
                mode if enabled else "off",
                {
                    "zone_id": index,
                    "temperature": modes[mode]["zones"].get(entity) if head.state != "off" else None,
                    "min_temp": modes[mode]["head"] - 2,
                    "max_temp": modes[mode]["head"] + 2,
                    "target_temp_step": 1,
                },
            )
        values.control.update(
            pow="0" if head.state == "off" else "1",
            mode={"heat": "1", "cool": "2", "dry": "7"}[mode],
            stemp=str(modes[mode]["head"]),
            dt1=str(modes["heat"]["head"]),
            dt2=str(modes["cool"]["head"]),
        )
        tails = {key: unquote(value).split(";")[len(PAIRS) :] for key, value in values.zones.items()}
        values.zones.update(
            zone_onoff=";".join(
                [*("1" if hass.states.get(a).state == "on" else "0" for a in PAIRS), *tails["zone_onoff"]]
            ),
            lztemp_h=";".join([*(str(modes["heat"]["zones"][e]) for e in PAIRS.values()), *tails["lztemp_h"]]),
            lztemp_c=";".join([*(str(modes["cool"]["zones"][e]) for e in PAIRS.values()), *tails["lztemp_c"]]),
        )

    async def service(domain, name, payload, **kwargs):
        entity = payload["entity_id"]
        if name == "set_temperature":
            current = hass.states.get(entity)
            assert current.attributes["min_temp"] <= payload["temperature"] <= current.attributes["max_temp"]
        await original(domain, name, payload, **kwargs)
        if entity == "climate.head":
            if name == "turn_on":
                hass.states.values[entity] = FakeState(selected[0])
            elif name == "set_hvac_mode":
                if payload["hvac_mode"] == "dry":
                    modes["dry"]["head"] = hass.states.get("climate.head").attributes["temperature"]
                selected[0] = payload["hvac_mode"]
            elif name == "set_temperature":
                modes[selected[0]]["head"] = payload["temperature"]
        elif entity in PAIRS and name == "turn_on" and hass.states.get("climate.head").state == "off":
            hass.states.values["climate.head"].state = selected[0]
        elif entity in PAIRS.values() and name == "set_temperature":
            modes[selected[0]]["zones"][entity] = payload["temperature"]
        publish()

    hass.services.async_call = service
    publish()
    desired = {
        "mode": "cool",
        "hvac_mode": "cool",
        "precondition_target": 21,
        "target_temperature": 21,
        "enable_zones": True,
        **desired_fields(c, "cool", 21, "preconditioning"),
    }
    config = data()
    adapter = DaikinHVACAdapter(hass, config)
    adapter.set_zone_control_context({OFF_START_OPTION: True}, {})
    return SimpleNamespace(
        hass=hass,
        c=c,
        data=config,
        adapter=adapter,
        desired=desired,
        values=values,
        modes=modes,
        reads=reads,
        entry=entry,
        publish=publish,
        selected=selected,
    )


def test_read_only_complete_mode_memory_with_hidden_off_targets(system):
    s = system
    snapshot = asyncio.run(read_memory(s.hass, s.data, "cool"))
    assert snapshot["selected_mode"] == "heat"
    assert snapshot["modes"]["cool"]["zones"][MAIN_CLIMATE] == 24
    assert s.reads and not s.hass.services.calls
    assert s.hass.states.get("climate.head").state == "off"


@pytest.mark.parametrize(
    "damage",
    [
        "missing_heat",
        "missing_cool",
        "nonfinite",
        "range",
        "bad_power",
        "short",
        "auto",
        "powered",
        "mismatch",
        "wrong_power",
        "head_missing",
        "error",
    ],
)
def test_incomplete_reads_fail_closed_without_waking(system, damage):
    s = system
    if damage == "missing_heat":
        s.values.zones.pop("lztemp_h")
    elif damage == "missing_cool":
        s.values.control.pop("dt2")
    elif damage == "nonfinite":
        s.values.control["dt2"] = "nan"
    elif damage == "range":
        s.values.zones["lztemp_c"] = "24;30"
    elif damage == "bad_power":
        s.values.zones["zone_onoff"] = "1;?"
    elif damage == "short":
        s.values.zones["lztemp_c"] = "24"
    elif damage == "auto":
        s.values.control["mode"] = "3"
    elif damage == "powered":
        s.values.control["pow"] = "1"
    elif damage == "mismatch":
        s.values.control["stemp"] = "23"
    elif damage == "wrong_power":
        s.values.zones["zone_onoff"] = "0;0"
    elif damage == "head_missing":
        del s.hass.states.values["climate.head"]
    elif damage == "error":

        async def fail(*args, **kwargs):
            raise TimeoutError

        s.entry.runtime_data.device.update_status = fail
    assert asyncio.run(read_memory(s.hass, s.data, "cool")) is None
    assert not s.hass.services.calls


@pytest.mark.parametrize(
    "damage",
    ["topology", "head", "platform", "entry", "stale", "type", "prefix", "suffix", "index", "duplicate", "switch"],
)
def test_provider_rejects_unproven_registry_and_source(system, damage):
    s = system
    rows = s.hass.zone_registry_entries
    if damage == "topology":
        s.data["hvac_zone_control"] = {}
    elif damage == "head":
        rows.pop("climate.head")
    elif damage == "platform":
        for row in rows.values():
            row.platform = "other"
    elif damage == "entry":
        s.entry.runtime_data = None
    elif damage == "stale":
        s.entry.runtime_data.last_update_success = False
    elif damage == "type":
        s.entry.runtime_data.device = SimpleNamespace()
    elif damage == "prefix":
        rows[MAIN_CLIMATE].unique_id = "other-zone0-temperature"
    elif damage == "suffix":
        rows[MAIN_CLIMATE].unique_id = "controller-zone0-switch"
    elif damage == "index":
        rows[MAIN_CLIMATE].unique_id = "controller-zonebad-temperature"
    elif damage == "duplicate":
        rows[BED_CLIMATE].unique_id = rows[MAIN_CLIMATE].unique_id
        rows[BED].unique_id = rows[MAIN].unique_id
    elif damage == "switch":
        rows[BED].unique_id = rows[MAIN].unique_id
    assert provider(s.hass, s.data) is None
    assert asyncio.run(read_memory(s.hass, s.data, "cool")) is None
    assert not s.reads


def test_mode_specific_acquisition_and_release_freeze_original_baseline(system):
    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        automations, zones = s.adapter.takeover_snapshot()
        main = s.adapter.main_takeover_snapshot()
        assert zones[MAIN_CLIMATE] == {"target_temperature": 24, "baseline_hvac_mode": "cool"}
        assert main["target_temperature"] == 19
        original = deepcopy(s.modes)
        prepared = HVACOwnershipTransaction({}, s.c.created_at).prepare(s.desired, automations, zones, main)
        # The complete baseline is JSON serializable before any physical write.
        reloaded = json.loads(json.dumps(prepared, default=str))
        result = await s.adapter.async_execute(_action(s.desired))
        assert result.applied, result.reason
        assert s.modes["cool"]["head"] == 21 and s.modes["cool"]["zones"][MAIN_CLIMATE] == 21
        assert reloaded["hvac_control"]["main_state"][MEMORY_KEY]["modes"]["cool"]["target_temperature"] == 23
        restore = DaikinHVACAdapter(s.hass, s.data)
        result = await restore.async_restore(
            {}, reloaded["hvac_control"]["zone_states"], reloaded["hvac_control"]["main_state"]
        )
        assert result.applied, result.reason
        assert s.modes == original
        assert s.hass.states.get("climate.head").state == "off"
        assert s.hass.states.get(MAIN).state == "on" and s.hass.states.get(BED).state == "off"

    asyncio.run(run())


def test_option_disabled_and_legacy_missing_baseline_never_read_or_wake(system):
    s = system

    async def run():
        s.adapter.set_zone_control_context({}, {})
        await s.adapter.async_prepare_off_start(_action(s.desired))
        result = await s.adapter.async_execute(_action(s.desired))
        assert result.reason == "climate_zone_target_unavailable"
        s.adapter.set_zone_control_context({OFF_START_OPTION: True}, {"main_state": {"hvac_mode": "off"}})
        await s.adapter.async_prepare_off_start(_action(s.desired))
        assert not s.reads and not s.hass.services.calls

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["open", "mode", "target", "zone", "shutdown", "identity"])
def test_failed_restoration_shuts_down_and_never_oscillates_on_retry(system, monkeypatch, failure):
    s = system
    monkeypatch.setattr(adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0.002)
    monkeypatch.setattr(adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0.005)
    monkeypatch.setattr(adapter_module, "_STATE_CONFIRMATION_POLL_SECONDS", 0.001)

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        zones, main = s.adapter.takeover_snapshot()[1], s.adapter.main_takeover_snapshot()
        assert (await s.adapter.async_execute(_action(s.desired))).applied
        restore = DaikinHVACAdapter(s.hass, s.data)
        persisted = []

        async def persist(value):
            persisted.append(deepcopy(value))

        restore.set_main_state_persistence_callback(persist)
        original = s.hass.services.async_call

        async def service(domain, name, payload, **kwargs):
            entity = payload["entity_id"]
            reject = (
                (failure == "open" and entity == MAIN and name == "turn_on")
                or (failure == "mode" and name == "set_hvac_mode")
                or (failure == "target" and entity == "climate.head" and name == "set_temperature")
                or (failure == "zone" and entity == MAIN_CLIMATE and name == "set_temperature")
                or (failure == "shutdown" and entity == "climate.head" and name == "turn_off")
            )
            if reject:
                raise OSError("synthetic rejected restoration")
            return await original(domain, name, payload, **kwargs)

        s.hass.services.async_call = service
        if failure == "open":
            s.hass.states.values[MAIN] = "off"
            s.hass.states.values[BED] = "off"
        if failure == "identity":
            main[MEMORY_KEY]["entry_id"] = "replaced_controller"
        result = await restore.async_restore({}, zones, main)
        assert not result.applied
        assert result.saved_main_state[MEMORY_KEY] == main[MEMORY_KEY]
        assert result.reason == "hvac_zone_restore_operator_required"
        if failure != "shutdown" and failure != "identity":
            assert s.hass.states.get("climate.head").state == "off"
        # A restart keeps the attempted flag. Subsequent retries may shut down,
        # but cannot reselect modes or replace the immutable temperature intent.
        s.hass.services.async_call = original
        s.hass.services.calls.clear()
        retry = await DaikinHVACAdapter(s.hass, s.data).async_restore(
            {},
            result.saved_zone_states,
            json.loads(json.dumps(result.saved_main_state)),
        )
        assert not retry.applied
        assert all(name not in {"turn_on", "set_hvac_mode", "set_temperature"} for _, name, _ in s.hass.services.calls)
        if failure != "identity":
            assert persisted[0]["off_start_restore_attempted"]

    asyncio.run(run())


@pytest.mark.parametrize("supersession", ["callback", "durable", "dispatch"])
def test_restoration_manual_zone_supersession_preserves_user_target(system, supersession):
    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        zones, main = s.adapter.takeover_snapshot()[1], s.adapter.main_takeover_snapshot()
        assert (await s.adapter.async_execute(_action(s.desired))).applied
        s.modes["cool"]["zones"][BED_CLIMATE] = 20
        s.publish()
        original = s.hass.services.async_call

        async def clamp(domain, service, payload, **kwargs):
            await original(domain, service, payload, **kwargs)
            if payload["entity_id"] == "climate.head" and service == "set_temperature":
                mode = s.selected[0]
                center = s.modes[mode]["head"]
                for entity, value in s.modes[mode]["zones"].items():
                    s.modes[mode]["zones"][entity] = min(center + 2, max(center - 2, value))
                s.publish()

        s.hass.services.async_call = clamp
        s.hass.services.calls.clear()
        restore = DaikinHVACAdapter(s.hass, s.data)
        manual = set() if supersession == "dispatch" else {BED, BED_CLIMATE}
        if supersession == "durable":
            zones.pop(BED)
            zones.pop(BED_CLIMATE)
        else:
            restore.set_zone_manual_override_check(lambda: manual)

        async def supersede(record):
            if record and record["entity_id"] == "climate.head" and record["service"] == "set_temperature":
                manual.update({BED, BED_CLIMATE})

        if supersession == "dispatch":
            restore.set_confirmation_persistence_callback(supersede)
        result = await restore.async_restore({}, zones, main)
        assert not result.applied
        assert s.modes["cool"]["zones"][BED_CLIMATE] == 20
        assert s.hass.states.get("climate.head").state == "off"
        assert result.saved_main_state[MEMORY_KEY] == main[MEMORY_KEY]
        assert result.saved_zone_states[MAIN_CLIMATE]["target_temperature"] == 24
        assert all(service == "turn_off" for _, service, _ in s.hass.services.calls)

    asyncio.run(run())


@pytest.mark.parametrize("assumed_entity", [None, "climate.head", BED])
def test_failed_attempt_needs_observed_read_only_memory_to_finish(system, assumed_entity):
    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        zones, main = s.adapter.takeover_snapshot()[1], s.adapter.main_takeover_snapshot()
        main["off_start_restore_attempted"] = True
        device = s.entry.runtime_data.device
        read = device.update_status

        async def update(*args, **kwargs):
            await read(*args, **kwargs)
            if assumed_entity is not None:
                previous = s.hass.states.get(assumed_entity)
                s.hass.states.values[assumed_entity] = FakeState(
                    previous.state, {**previous.attributes, "assumed_state": True},
                )

        device.update_status = update
        result = await s.adapter.async_restore({}, zones, main)
        assert result.applied is (assumed_entity is None)
        if assumed_entity is not None:
            assert result.reason == "hvac_zone_restore_pending"
            assert result.saved_main_state[MEMORY_KEY] == main[MEMORY_KEY]
            assert result.saved_zone_states == zones
        assert not s.hass.services.calls

    asyncio.run(run())


@pytest.mark.parametrize("blocked_by", ["assumed_feedback", "rejected_shutdown"])
def test_attempted_airbase_release_verifies_memory_immediately_after_confirmed_shutdown(system, blocked_by):
    from test_executor import FakeStore

    from custom_components.ha_energy_planner.executor import Executor

    s = system

    async def run():
        head = "climate.head"
        await s.adapter.async_prepare_off_start(_action(s.desired))
        zones, main = s.adapter.takeover_snapshot()[1], s.adapter.main_takeover_snapshot()
        main["off_start_restore_attempted"] = True
        await s.hass.services.async_call("climate", "turn_on", {"entity_id": head})
        s.hass.services.calls.clear()
        store = FakeStore()
        store.data["ownership"] = {"hvac_control": {"main_state": main, "zone_states": zones}}
        executor = Executor(store, hass=s.hass, entry_data=s.data)
        save = store.async_save_ownership
        dispatch = s.hass.services.async_call

        async def lose_feedback_after_intent(ownership):
            await save(ownership)
            record = ownership.get("hvac_control", {}).get("command_confirmation")
            if record and record["service"] == "turn_off":
                s.hass.states.values[head].attributes["assumed_state"] = True

        async def reject_shutdown(domain, service, data, **kwargs):
            assert (domain, service, data["entity_id"]) == ("climate", "turn_off", head)
            raise OSError("synthetic shutdown rejection")

        if blocked_by == "assumed_feedback":
            store.async_save_ownership = lose_feedback_after_intent
        else:
            s.hass.services.async_call = reject_shutdown
        blocked = await executor.async_release_hvac_control("hvac_comfort_handoff")
        assert blocked.reason == (
            "hvac_zone_restore_pending" if blocked_by == "assumed_feedback" else "hvac_zone_restore_operator_required"
        )
        assert store.data["ownership"]["hvac_control"]["main_state"]["off_start_restore_attempted"]
        assert not s.hass.services.calls

        s.hass.states.values[head].attributes.pop("assumed_state", None)
        store.async_save_ownership = save
        s.hass.services.async_call = dispatch
        finished = await executor.async_release_hvac_control("hvac_comfort_handoff")
        assert finished.reason == "hvac_control_released"
        assert [service for _, service, _ in s.hass.services.calls] == ["turn_off"]
        assert "hvac_control" not in store.data["ownership"]

    asyncio.run(run())


@pytest.mark.parametrize("assumed_entity", ["climate.head", BED])
def test_assumed_feedback_cannot_spend_undispatched_airbase_restoration(system, assumed_entity):
    from test_executor import FakeStore

    from custom_components.ha_energy_planner.executor import Executor

    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        zones, main = s.adapter.takeover_snapshot()[1], s.adapter.main_takeover_snapshot()
        assert (await s.adapter.async_execute(_action(s.desired))).applied
        if assumed_entity == BED:
            # The paired damper still provides airflow evidence after its
            # restoration baseline is superseded.
            await s.adapter._async_apply_hvac_state("climate.head", {"hvac_mode": "off"})
            zones.pop(BED)
            zones.pop(BED_CLIMATE)
        s.hass.services.calls.clear()
        before = s.hass.states.get(assumed_entity)
        store = FakeStore()
        store.data["ownership"] = {"hvac_control": {"main_state": main, "zone_states": zones}}
        executor = Executor(store, hass=s.hass, entry_data=s.data)
        save = store.async_save_ownership
        feedback_lost = False

        async def lose_feedback_after_marker(ownership):
            nonlocal feedback_lost
            await save(ownership)
            current = ownership.get("hvac_control", {}).get("main_state", {})
            if current.get("off_start_restore_attempted") and not feedback_lost:
                feedback_lost = True
                s.hass.states.values[assumed_entity] = FakeState(
                    before.state, {**before.attributes, "assumed_state": True},
                )

        store.async_save_ownership = lose_feedback_after_marker
        blocked = await executor.async_release_hvac_control("hvac_comfort_handoff")
        assert blocked.reason == "hvac_zone_restore_pending"
        assert feedback_lost and not s.hass.services.calls
        saved = store.data["ownership"]["hvac_control"]["main_state"]
        assert "off_start_restore_attempted" not in saved
        assert saved[MEMORY_KEY] == main[MEMORY_KEY]
        s.hass.states.values[assumed_entity] = before
        s.publish()
        if assumed_entity == "climate.head":
            restored = await executor.async_release_hvac_control("hvac_comfort_handoff")
            assert restored.reason == "hvac_control_released"
            assert "hvac_control" not in store.data["ownership"]
            assert s.hass.states.get("climate.head").state == "off"

    asyncio.run(run())


def test_airbase_assumed_feedback_at_dispatch_keeps_attempt_when_observation_returns_in_cleanup(system):
    s = system

    async def run():
        head = "climate.head"
        await s.adapter.async_prepare_off_start(_action(s.desired))
        zones, main = s.adapter.takeover_snapshot()[1], s.adapter.main_takeover_snapshot()
        restore = DaikinHVACAdapter(s.hass, s.data)

        async def lose_feedback_for_power_dispatch(record):
            attributes = s.hass.states.values[head].attributes
            if record and record["entity_id"] == head and record["service"] == "turn_on":
                attributes["assumed_state"] = True
            elif record is None:
                attributes.pop("assumed_state", None)

        restore.set_confirmation_persistence_callback(lose_feedback_for_power_dispatch)
        result = await restore.async_restore({}, zones, main)
        assert result.reason == "hvac_zone_restore_pending"
        assert "off_start_restore_attempted" not in result.saved_main_state
        assert not s.hass.services.calls
        assert "assumed_state" not in s.hass.states.get(head).attributes

    asyncio.run(run())


@pytest.mark.parametrize("interruption", [
    "marker_save", "marker_save_unowned_damper", "activation_read", "activation_read_unowned_damper",
    "cleanup_confirmation", "cleanup_refund_failure",
])
def test_airbase_restoration_cancellation_survives_lost_feedback(system, interruption):
    from test_executor import FakeStore

    from custom_components.ha_energy_planner.executor import Executor

    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        zones, main = s.adapter.takeover_snapshot()[1], s.adapter.main_takeover_snapshot()
        assumed_entity = "climate.head"
        if interruption.endswith("_unowned_damper"):
            assert (await s.adapter.async_execute(_action(s.desired))).applied
            await s.adapter._async_apply_hvac_state("climate.head", {"hvac_mode": "off"})
            s.hass.services.calls.clear()
            zones.pop(BED)
            zones.pop(BED_CLIMATE)
            assumed_entity = BED
        store = FakeStore()
        store.data["ownership"] = {"hvac_control": {"main_state": main, "zone_states": zones}}
        executor = Executor(store, hass=s.hass, entry_data=s.data)
        save = store.async_save_ownership
        markers = []

        async def lose_feedback(*args, **kwargs):
            current = s.hass.states.get(assumed_entity)
            s.hass.states.values[assumed_entity] = FakeState(
                current.state, {**current.attributes, "assumed_state": True},
            )
            raise asyncio.CancelledError

        async def persist_marker(ownership):
            snapshot = ownership["hvac_control"]["main_state"]
            attempted = snapshot.get("off_start_restore_attempted", False)
            markers.append(attempted)
            if interruption in {"activation_read", "cleanup_refund_failure"} and not attempted:
                raise OSError("synthetic marker reset failure")
            await save(ownership)
            if interruption.startswith("marker_save") and attempted:
                await lose_feedback()

        if interruption.startswith("activation_read"):
            s.entry.runtime_data.device.update_status = lose_feedback
        if interruption.startswith("cleanup_"):
            async def interrupt_off_confirmation(*args, **kwargs):
                # Reject activation without an actuator call. Cancellation
                # arrives at the Off readback await in mandatory cleanup.
                s.values.control["pow"] = "1"
                task = asyncio.current_task()
                asyncio.get_running_loop().call_soon(task.cancel)

            s.entry.runtime_data.device.update_status = interrupt_off_confirmation
        store.async_save_ownership = persist_marker
        with pytest.raises(asyncio.CancelledError):
            await executor.async_release_hvac_control("hvac_comfort_handoff")
        assert markers == [True, False]
        saved = store.data["ownership"]["hvac_control"]["main_state"]
        assert saved.get("off_start_restore_attempted", False) is (
            interruption in {"activation_read", "cleanup_refund_failure"}
        )
        assert not s.hass.services.calls

    asyncio.run(run())


def test_airbase_late_assumed_feedback_keeps_undispatched_attempt_waiting(system):
    s = system

    async def run():
        head = "climate.head"
        memory = await read_memory(s.hass, s.data, "heat")
        await s.hass.services.async_call("climate", "turn_on", {"entity_id": head})
        s.hass.services.calls.clear()
        restore = DaikinHVACAdapter(s.hass, s.data)
        heat_stages = 0

        def lose_feedback_at_final_mode(snapshot):
            nonlocal heat_stages
            if snapshot.get("hvac_mode") == "heat":
                heat_stages += 1
                if heat_stages == 2:
                    s.hass.states.values[head].attributes["assumed_state"] = True

        restore.set_pending_main_restore_callback(lose_feedback_at_final_mode)
        result = await restore.async_restore(
            saved_zone_states={MAIN: "on"}, saved_main_state={"hvac_mode": "off", MEMORY_KEY: memory},
        )
        assert heat_stages == 2 and not s.hass.services.calls
        assert result.reason == "hvac_zone_restore_pending"
        assert "off_start_restore_attempted" not in result.saved_main_state
        assert result.saved_main_state["zone_recovery_blocker"] == "off_start_restore_waiting_for_feedback"

    asyncio.run(run())


def test_airbase_final_assumed_readback_keeps_dispatched_attempt_waiting(system):
    s = system

    async def run():
        head = "climate.head"
        await s.adapter.async_prepare_off_start(_action(s.desired))
        zones, main = s.adapter.takeover_snapshot()[1], s.adapter.main_takeover_snapshot()
        assert (await s.adapter.async_execute(_action(s.desired))).applied
        s.hass.services.calls.clear()
        device = s.entry.runtime_data.device
        read = device.update_status

        async def lose_final_readback(resources, **kwargs):
            await read(resources, **kwargs)
            if "aircon/get_zone_setting" in resources and s.hass.states.get(head).state == "off":
                s.hass.states.values[head].attributes["assumed_state"] = True

        device.update_status = lose_final_readback
        blocked = await DaikinHVACAdapter(s.hass, s.data).async_restore({}, zones, main)
        assert blocked.reason == "hvac_zone_restore_pending"
        assert blocked.saved_main_state["off_start_restore_attempted"] is True
        assert s.hass.services.calls

        s.hass.states.values[head].attributes.pop("assumed_state")
        device.update_status = read
        s.hass.services.calls.clear()
        finished = await DaikinHVACAdapter(s.hass, s.data).async_restore(
            {}, blocked.saved_zone_states, blocked.saved_main_state,
        )
        assert finished.applied and not s.hass.services.calls

    asyncio.run(run())


def test_interrupted_off_handoff_retries_without_guard_or_memory_writes(system):
    s = system

    async def run():
        # The baseline has the opposite open damper to the acquired plan.
        s.hass.states.values[MAIN], s.hass.states.values[BED] = "off", "on"
        s.publish()
        await s.adapter.async_prepare_off_start(_action(s.desired))
        main, zones = s.adapter.main_takeover_snapshot(), s.adapter.takeover_snapshot()[1]
        assert (await s.adapter.async_execute(_action(s.desired))).applied
        original = s.hass.services.async_call
        head = "climate.head"

        async def lose_feedback(domain, service, payload, **kwargs):
            if (payload["entity_id"] == head and service == "set_hvac_mode"
                    and payload.get("hvac_mode") == "heat"):
                await original(domain, service, payload, **kwargs)
                s.hass.states.values[head] = "unavailable"
                for zone in PAIRS.values():
                    s.hass.states.values[zone] = "unavailable"
            else:
                await original(domain, service, payload, **kwargs)

        s.hass.services.async_call = lose_feedback
        first = await DaikinHVACAdapter(s.hass, s.data).async_restore({}, zones, main)
        assert first.reason == "hvac_zone_restore_operator_required"
        assert first.saved_main_state["off_start_restore_attempted"]
        assert first.saved_main_state[MEMORY_KEY] == main[MEMORY_KEY]
        assert first.saved_zone_states == zones
        s.hass.services.async_call = original
        s.hass.services.calls.clear()

        async def retry(*, guard_ok=True):
            restarted = DaikinHVACAdapter(s.hass, s.data)
            guard_calls = []

            async def arm(**kwargs):
                guard_calls.append(kwargs)
                return guard_ok

            restarted._async_arm_scheduler_guard = arm
            result = await restarted.async_restore(
                {}, first.saved_zone_states, json.loads(json.dumps(first.saved_main_state)),
            )
            return result, guard_calls

        read_count = len(s.reads)
        result, guards = await retry()
        assert result.reason == "hvac_zone_restore_pending" and not guards and len(s.reads) == read_count
        assert result.saved_main_state["zone_recovery_blocker"] == "off_start_restore_waiting_for_feedback"
        s.hass.states.values[head] = FakeState("heat")
        s.publish()
        s.entry.runtime_data.last_update_success = False
        result, guards = await retry()
        assert result.reason == "hvac_zone_restore_pending" and not guards and len(s.reads) == read_count
        s.entry.runtime_data.last_update_success = True
        result, guards = await retry(guard_ok=False)
        assert not result.applied and guards
        assert [service for _, service, _ in s.hass.services.calls] == ["turn_off"]
        assert s.hass.states.get(head).state == "off"
        s.hass.services.calls.clear()
        s.values.control["pow"] = "1"
        result, guards = await retry()
        assert result.reason == "hvac_zone_restore_pending" and not guards and not s.hass.services.calls
        s.publish()
        for _ in range(2):
            result, guards = await retry()
            assert not result.applied and not guards and not s.hass.services.calls
        s.hass.states.values[MAIN], s.hass.states.values[BED] = "off", "on"
        s.modes["cool"]["zones"][MAIN_CLIMATE] = 23
        s.publish()
        result, guards = await retry()
        assert not result.applied and not guards and not s.hass.services.calls
        s.modes["cool"]["zones"][MAIN_CLIMATE] = 24
        s.publish()
        result, guards = await retry()
        assert result.applied and not guards and not s.hass.services.calls

    asyncio.run(run())


def test_off_retry_persists_new_blocker_instead_of_earlier_attempt_marker(system):
    from test_executor import FakeStore

    from custom_components.ha_energy_planner.executor import Executor

    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        main, zones = s.adapter.main_takeover_snapshot(), s.adapter.takeover_snapshot()[1]
        main.update(off_start_restore_attempted=True, zone_recovery_blocker="off_start_restore_incomplete")
        store = FakeStore()
        store.data["ownership"] = {"hvac_control": {"main_state": main, "zone_states": zones}}
        s.hass.states.values["climate.head"] = "unavailable"
        s.entry.runtime_data.last_update_success = False
        executor = Executor(store, hass=s.hass, entry_data=s.data)
        outcome = await executor.async_release_hvac_control("hvac_comfort_handoff")
        assert outcome.reason == "hvac_zone_restore_pending"
        retained = store.data["ownership"]["hvac_control"]["main_state"]
        assert retained["zone_recovery_blocker"] == "off_start_restore_waiting_for_feedback"
        assert retained["off_start_restore_attempted"] and retained[MEMORY_KEY] == main[MEMORY_KEY]
        assert not s.hass.services.calls

    asyncio.run(run())


def test_refresh_compensation_is_separate_from_lifecycle_and_survives_reload(system):
    from test_executor import FakeStore

    from custom_components.ha_energy_planner.executor import Executor

    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        main = s.adapter.main_takeover_snapshot()
        zones = s.adapter.takeover_snapshot()[1]
        original = {"hvac_control": {"main_state": deepcopy(main), "zone_states": deepcopy(zones)}}
        attempt = deepcopy(main)
        attempt[MEMORY_KEY]["modes"]["cool"]["target_temperature"] = 17
        attempt[MEMORY_KEY]["modes"]["cool"]["zones"] = {MAIN_CLIMATE: 17, BED_CLIMATE: 19}
        tx = HVACOwnershipTransaction(original, s.c.created_at)
        current = tx.prepare(s.desired, {}, zones, attempt)
        assert current["hvac_control"]["main_state"] == main
        assert current["hvac_control"]["attempt_snapshot"]["main_state"] == attempt
        store = FakeStore()
        store.data["ownership"] = current
        executor = Executor(store, hass=s.hass, entry_data=s.data)
        attempt["off_start_restore_attempted"] = True
        await executor._async_persist_provisional_hvac_main_state(attempt)
        saved = store.data["ownership"]["hvac_control"]
        assert "off_start_restore_attempted" not in saved["main_state"]
        assert saved["attempt_snapshot"]["main_state"]["off_start_restore_attempted"]
        assert json.loads(json.dumps(saved["attempt_snapshot"]))["main_state"] == attempt
        from custom_components.ha_energy_planner.hvac_adapter import HVACCommandResult

        failed = tx.complete(
            HVACCommandResult(
                False,
                "hvac_acquisition_rollback_failed",
                {},
                {},
                {},
                False,
                zones,
                attempt,
            ),
            store.data["ownership"],
            s.desired,
            main_state_superseded=False,
            superseded_zone_entity_ids=set(),
        )
        assert failed["hvac_control"]["main_state"] == main
        assert failed["hvac_control"]["attempt_snapshot"]["main_state"] == attempt
        assert failed["hvac_control"]["off_start_control_data"] == main[MEMORY_KEY]["control_data"]
        # The equivalent initial acquisition progress belongs to the original
        # snapshot; its one-attempt limit also survives the provisional flush.
        initial = {**deepcopy(main), "off_start_restore_attempted": True}
        await executor._async_persist_provisional_hvac_main_state(initial)
        assert store.data["ownership"]["hvac_control"]["main_state"]["off_start_restore_attempted"]
        await executor._async_persist_provisional_hvac_main_state({
            **attempt, "off_start_restore_attempted": False,
            "zone_recovery_blocker": "off_start_restore_waiting_for_feedback",
        })
        control = store.data["ownership"]["hvac_control"]
        assert control["main_state"]["off_start_restore_attempted"]
        assert "off_start_restore_attempted" not in control["attempt_snapshot"]["main_state"]
        control.pop("attempt_snapshot")
        await executor._async_persist_provisional_hvac_main_state({
            **attempt, "off_start_restore_attempted": False,
            "zone_recovery_blocker": "off_start_restore_waiting_for_feedback",
        })
        assert "attempt_snapshot" not in store.data["ownership"]["hvac_control"]

    asyncio.run(run())


@pytest.mark.parametrize("route", ["release", "safe_state"])
def test_executor_flushes_mode_memory_before_writes_and_restores_owned_mapping(system, route):
    from test_constraints import _plan
    from test_executor import FakeStore, _arm_store

    from custom_components.ha_energy_planner.const import DEFAULT_OPTIONS
    from custom_components.ha_energy_planner.executor import Executor

    s = system
    store = FakeStore()
    executor = Executor(
        store,
        hass=s.hass,
        entry_data=s.data,
        options={**DEFAULT_OPTIONS, OFF_START_OPTION: True, "dry_run": False, "climate_control_enabled": True},
    )
    _arm_store(store, executor)
    action = _action(s.desired)
    action.execute_not_before = s.c.created_at
    action.execute_not_after = s.c.created_at.replace(year=s.c.created_at.year + 1)
    action.plan_id = "plan-1"
    original_call = s.hass.services.async_call

    async def call(domain, service, payload, **kwargs):
        assert store.flush_count > 0
        memory = store.data["ownership"]["hvac_control"]["main_state"][MEMORY_KEY]
        assert memory["modes"]["cool"]["target_temperature"] == 23
        await original_call(domain, service, payload, **kwargs)

    s.hass.services.async_call = call

    async def run():
        await executor.async_evaluate(_plan(s.c.created_at, action))
        assert s.hass.states.get("climate.head").state == "cool", store.data["outcomes"]
        # A later sensor/head/topology edit cannot redirect old ownership to
        # newly selected equipment or substitute comfort values for its memory.
        executor.entry_data = {
            **s.data,
            "daikin_climate_entity": "climate.replacement",
            "climate_zone_entities": [],
            "hvac_zone_control": {},
        }
        s.hass.states.values["climate.replacement"] = FakeState("heat", {"temperature": 28})
        result = (
            await executor.async_release_hvac_control("mapping_changed")
            if route == "release"
            else await executor.async_restore_device_control("daikin", "mapping_changed")
        )
        assert result.result.value == "restored", result
        assert s.hass.states.get("climate.head").state == "off"
        assert s.hass.states.get("climate.replacement").state == "heat"
        assert s.modes["cool"]["head"] == 23

    asyncio.run(run())


def test_dry_abort_can_restore_automation_without_unused_airbase_memory(system):
    from test_constraints import _plan
    from test_executor import FakeStore, _arm_store

    from custom_components.ha_energy_planner.const import DEFAULT_OPTIONS
    from custom_components.ha_energy_planner.executor import Executor

    s = system
    automation = "automation.climate_schedule"
    s.data["climate_automation_entities"] = [automation]
    s.hass.states.values[automation] = FakeState("on", {"current": 0})
    store = FakeStore()
    executor = Executor(
        store, hass=s.hass, entry_data=s.data,
        options={**DEFAULT_OPTIONS, OFF_START_OPTION: True, "dry_run": False, "climate_control_enabled": True,
                 CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True},
    )
    _arm_store(store, executor)
    action = _action(s.desired)
    action.execute_not_before = NOW
    action.execute_not_after = s.c.created_at.replace(year=s.c.created_at.year + 1)
    action.plan_id = "plan-1"
    original = s.hass.services.async_call

    async def call(domain, service, payload, **kwargs):
        if (domain, service) == ("automation", "turn_on") and s.entry.runtime_data.last_update_success:
            raise asyncio.CancelledError
        await original(domain, service, payload, **kwargs)
        if (domain, service) == ("automation", "turn_off"):
            assert store.data["ownership"]["hvac_control"]["main_state"][MEMORY_KEY]
            s.selected[0] = "dry"
            s.modes["dry"] = {"head": 19, "zones": {}}
            s.hass.states.values["climate.head"].state = "dry"
            s.publish()

    s.hass.services.async_call = call

    async def run():
        with pytest.raises(asyncio.CancelledError):
            await executor.async_evaluate(_plan(NOW, action))
        recovery = store.data["ownership"]
        assert recovery.get("climate_automations") == {automation: "on"}, store.data["outcomes"]
        control = recovery["hvac_control"]
        assert not {"off_start_control_data", "off_start_identity", "attempt_snapshot"} & control.keys()
        assert s.hass.states.get(automation).state == "off"

        s.entry.runtime_data.last_update_success = False
        result = await executor.async_release_hvac_control("Dry regression")
        assert result.result.value == "restored", result
        assert s.hass.states.get("climate.head").state == "dry"
        assert s.hass.states.get(automation).state == "on"
        assert [call[:2] for call in s.hass.services.calls if call[0] != "persistent_notification"] == [
            ("automation", "turn_off"), ("automation", "turn_on"),
        ]

    asyncio.run(run())


def test_manual_head_change_during_paired_readback_preserves_user_target(system):
    s = system
    dispatch = s.hass.services.async_call
    manual_override = False

    def change_head_target():
        nonlocal manual_override
        manual_override = True
        s.modes["heat"]["head"] = 20
        s.publish()

    async def service(domain, name, payload, **kwargs):
        await dispatch(domain, name, payload, **kwargs)
        if name == "turn_on" and payload["entity_id"] == BED:
            # The user update is delivered when confirmation first yields.
            asyncio.get_running_loop().call_soon(change_head_target)

    s.hass.services.async_call = service
    s.adapter.set_manual_override_check(lambda: manual_override)

    async def run():
        action = _action(s.desired)
        await s.adapter.async_prepare_off_start(action)
        result = await s.adapter.async_execute(action)

        assert manual_override
        assert not result.applied
        assert result.reason == "manual_hvac_override_detected"
        assert result.rollback_succeeded is True
        assert s.hass.states.get("climate.head").state == "heat"
        assert s.hass.states.get("climate.head").attributes["temperature"] == 20
        assert s.hass.states.get(BED).state == "off"
        assert all(domain != "climate" for domain, _, _ in s.hass.services.calls)

    asyncio.run(run())


@pytest.mark.parametrize("response", ["delayed", "timeout"])
def test_asynchronous_mode_activation_and_readback_do_not_resend(system, monkeypatch, response):
    s = system
    monkeypatch.setattr(adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0.001)
    monkeypatch.setattr(adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0.04)
    monkeypatch.setattr(adapter_module, "_STATE_CONFIRMATION_POLL_SECONDS", 0.001)
    original = s.hass.services.async_call
    tasks = []

    async def service(domain, name, payload, **kwargs):
        if name == "set_hvac_mode":

            async def settle():
                await asyncio.sleep(0.003)
                await original(domain, name, payload, **kwargs)

            tasks.append(asyncio.create_task(settle()))
            if response == "timeout":
                raise TimeoutError
            return
        await original(domain, name, payload, **kwargs)

    s.hass.services.async_call = service

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        result = await s.adapter.async_execute(_action(s.desired))
        await asyncio.gather(*tasks)
        assert result.applied, result.reason
        assert sum(name == "set_hvac_mode" for _, name, _ in s.hass.services.calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize(("bedroom_target", "head_target", "completed_room", "followup_head"), [
    (19, 17, None, None),
    (21, 19, MAIN, 21),
    (21, 19, BED, 17),
])
def test_equipment_offset_uses_fresh_mode_bounds_and_restores_mode_memories(
    system, bedroom_target, head_target, completed_room, followup_head,
):
    s = system
    s.data["hvac_zone_mappings"][MAIN]["cooling_equipment_offset_c"] = -2
    s.c.climate_inputs["zones"][MAIN]["cooling_equipment_offset_c"] = -2
    s.data["hvac_zone_mappings"][BED]["low"] = "input_number.bed_low"
    s.c.climate_inputs["zones"][BED]["low"] = bedroom_target
    s.c.occupied_temperature_low_c, s.c.occupied_temperature_high_c = 19, 22
    s.hass.states.values["input_number.low"] = FakeState("19")
    s.hass.states.values["input_number.high"] = FakeState("22")
    s.hass.states.values["input_number.bed_low"] = FakeState(str(bedroom_target))
    s.adapter.entry_data = s.data
    desired = {**s.desired, "precondition_target": 19, **desired_fields(s.c, "cool", 19, "preconditioning")}

    async def run():
        await s.adapter.async_prepare_off_start(_action(desired))
        zones, main = s.adapter.takeover_snapshot()[1], s.adapter.main_takeover_snapshot()
        result = await s.adapter.async_execute(_action(desired))
        assert result.applied, result.reason
        assert s.modes["cool"] == {"head": head_target, "zones": {MAIN_CLIMATE: 17, BED_CLIMATE: bedroom_target}}
        if completed_room is not None:
            room = s.c.climate_inputs["zones"][completed_room]
            room["temperature"] = 19 if completed_room == MAIN else bedroom_target
            s.hass.states.values[room["temperature_entity"]].state = str(room["temperature"])
            s.c.hvac_control = {"main_state": main, "zone_states": zones, "zone_intent": desired["zone_intent"]}
            followup = {**desired, **desired_fields(s.c, "cool", 19, "preconditioning")}
            adapter = DaikinHVACAdapter(s.hass, s.data)
            adapter.set_zone_control_context({OFF_START_OPTION: True}, s.c.hvac_control)
            result = await adapter.async_execute(_action(followup))
            assert result.applied, result.reason
            assert s.modes["cool"]["head"] == followup_head
            assert s.hass.states.get("climate.head").state == "cool"
            assert s.hass.states.get(completed_room).state == "off"
            active_room = BED if completed_room == MAIN else MAIN
            assert s.hass.states.get(active_room).state == "on"
            assert s.modes["cool"]["zones"][PAIRS[active_room]] == followup_head
        result = await DaikinHVACAdapter(s.hass, s.data).async_restore({}, zones, main)
        assert result.applied, result.reason
        assert s.modes["cool"] == {"head": 23, "zones": {MAIN_CLIMATE: 24, BED_CLIMATE: 24}}
        assert s.hass.states.get("climate.head").state == "off"
        assert s.hass.states.get(MAIN).state == "on"
        assert s.hass.states.get(BED).state == "off"

    asyncio.run(run())


def test_capture_capability_edge_cases_and_owned_data(system):
    from custom_components.ha_energy_planner.daikin_memory import CONTROL_KEYS, owned_control_data

    s = system
    assert asyncio.run(read_memory(s.hass, s.data, "dry")) is None
    for raw in (
        {},
        {"main_state": None},
        {"main_state": {MEMORY_KEY: {"version": 3}}},
        {"main_state": {MEMORY_KEY: {"version": 1, "control_data": []}}},
        {"main_state": {MEMORY_KEY: {"version": 1, "control_data": {}}}},
    ):
        assert owned_control_data(s.data, raw) == s.data

    async def run():
        memory = await read_memory(s.hass, s.data, "cool")
        control = {"main_state": {MEMORY_KEY: memory}}
        assert set(memory["control_data"]) == set(CONTROL_KEYS)
        assert (
            owned_control_data({"daikin_climate_entity": "climate.other"}, control)["daikin_climate_entity"]
            == "climate.head"
        )
        s.values.zones["zone_onoff"] = "1;0;0"
        assert await read_memory(s.hass, s.data, "cool") is None
        s.values.zones["zone_onoff"] = "1;0"
        s.values.control["dt1"] = "18"
        assert await read_memory(s.hass, s.data, "cool") is None

    asyncio.run(run())


def test_exact_mode_bounds_and_step_are_rechecked_at_dispatch(system, monkeypatch):
    s = system
    monkeypatch.setattr(adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0.002)
    monkeypatch.setattr(adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0.005)
    monkeypatch.setattr(adapter_module, "_STATE_CONFIRMATION_POLL_SECONDS", 0.001)

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        assert not s.adapter._memory_target_available("climate.missing", 19)
        assert not s.adapter._memory_target_available(MAIN_CLIMATE, 30)
        s.hass.states.get(MAIN_CLIMATE).attributes["target_temp_step"] = None
        assert not s.adapter._memory_target_available(MAIN_CLIMATE, 19)
        with pytest.raises(adapter_module._HVACStateConfirmationError, match="bounds"):
            await s.adapter._async_apply_hvac_state("climate.head", {"target_temperature": 19.5})
        with pytest.raises(adapter_module._HVACStateConfirmationError, match="bounds"):
            s.adapter._assert_memory_target("set_temperature", {"entity_id": MAIN_CLIMATE, "temperature": 30})
        assert not s.hass.services.calls

    asyncio.run(run())


@pytest.mark.parametrize(
    "invalid",
    ["low", "high", "step", "zero_step", "heat_half", "cool_half", "range", "dry_missing", "dry_half", "dry_range"],
)
def test_capture_rejects_head_memories_that_cannot_pass_restore_bounds(system, invalid):
    s = system
    head = s.hass.states.get("climate.head")
    if invalid in {"low", "high", "step"}:
        head.attributes[{"low": "min_temp", "high": "max_temp", "step": "target_temp_step"}[invalid]] = None
    elif invalid == "zero_step":
        head.attributes["target_temp_step"] = 0
    elif invalid == "heat_half":
        s.values.control.update(dt1="19.5", stemp="19.5")
        head.attributes["temperature"] = 19.5
    elif invalid == "cool_half":
        s.values.control["dt2"] = "23.5"
    elif invalid == "range":
        head.attributes["max_temp"] = 22
    else:
        target = {"dry_missing": None, "dry_half": 19.5, "dry_range": 33}[invalid]
        s.values.control.update(mode="7", stemp=target)
        head.attributes["temperature"] = target

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        assert MEMORY_KEY not in s.adapter.main_takeover_snapshot()
        result = await s.adapter.async_execute(_action(s.desired))
        assert not result.applied and not s.hass.services.calls

    asyncio.run(run())


def test_cancelled_acquisition_keeps_unattempted_complete_baseline_for_restart(system):
    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        main, zones = s.adapter.main_takeover_snapshot(), s.adapter.takeover_snapshot()[1]
        s.adapter.set_abort_main_state(main)
        original = s.adapter._async_execute

        async def cancel(action, saved_automation_states):
            # Simulate cancellation after accepted activation and target writes.
            result = await original(action, saved_automation_states)
            assert result.applied
            raise asyncio.CancelledError

        s.adapter._async_execute = cancel
        with pytest.raises(asyncio.CancelledError):
            await s.adapter.async_execute(_action(s.desired))
        assert s.hass.states.get("climate.head").state == "off"
        assert "off_start_restore_attempted" not in main
        result = await DaikinHVACAdapter(s.hass, s.data).async_restore({}, zones, main)
        assert result.applied, (result, s.hass.services.calls, s.modes)
        assert s.modes["cool"]["zones"][MAIN_CLIMATE] == 24

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["off", "heat", "cool"])
def test_manual_head_supersession_never_writes_another_modes_zone_memory(system, monkeypatch, mode):
    from custom_components.ha_energy_planner.daikin_memory import owned_control_data

    s = system
    monkeypatch.setattr(adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0.002)
    monkeypatch.setattr(adapter_module, "_STATE_CONFIRMATION_POLL_SECONDS", 0.001)

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        main, zones = s.adapter.main_takeover_snapshot(), s.adapter.takeover_snapshot()[1]
        # Main baseline is superseded, but original mode provenance and mapping
        # remain with the still-owned zones, even after selecting new equipment.
        control = {"off_start_control_data": main[MEMORY_KEY]["control_data"], "zone_states": zones}
        s.hass.states.values["climate.head"].state = mode
        if mode == "off":
            # Original enablement is On, but the operator has stopped the head
            # and closed its path. Recovery must retain the power baseline
            # without recalling heating by opening that switch.
            s.hass.states.values[MAIN] = "off"
        if mode == "heat":
            s.hass.states.values["climate.head"].attributes["temperature"] = 23
            for entity in PAIRS.values():
                s.hass.states.values[entity] = FakeState(
                    "heat", {"temperature": 24, "min_temp": 21, "max_temp": 25, "target_temp_step": 1}
                )
        if mode == "cool":
            s.hass.states.values["climate.head"].attributes["temperature"] = 23
            for entity in PAIRS.values():
                s.hass.states.values[entity] = FakeState(
                    "cool", {"temperature": 24, "min_temp": 21, "max_temp": 25, "target_temp_step": 1}
                )
        # The explicit paired alias remains tied to its original controller.
        restored_data = owned_control_data({"daikin_climate_entity": "climate.other"}, control)
        restore = DaikinHVACAdapter(s.hass, restored_data)
        restore.set_zone_control_context({}, control)
        result = await restore.async_restore({}, zones)
        assert not any(name in {"set_hvac_mode", "set_temperature"} for _, name, _ in s.hass.services.calls)
        if mode == "off":
            assert not result.applied
            assert not s.hass.services.calls
            assert s.hass.states.get("climate.head").state == "off"
        elif mode == "heat":
            assert not result.applied
            assert result.saved_zone_states[MAIN_CLIMATE]["baseline_hvac_mode"] == "cool"
        else:
            assert result.applied

    asyncio.run(run())


def test_heating_off_start_restores_original_heating_and_preserves_cooling(system):
    s = system
    for room in s.c.climate_inputs["zones"].values():
        room["temperature"] = 18
        s.hass.states.values[room["temperature_entity"]].state = "18"
    desired = {
        "mode": "heat",
        "hvac_mode": "heat",
        "precondition_target": 24,
        "target_temperature": 24,
        "enable_zones": True,
        **desired_fields(s.c, "heat", 24, "preconditioning"),
    }
    original = deepcopy(s.modes)

    async def run():
        await s.adapter.async_prepare_off_start(_action(desired))
        zones, main = s.adapter.takeover_snapshot()[1], s.adapter.main_takeover_snapshot()
        assert (await s.adapter.async_execute(_action(desired))).applied
        assert s.modes["heat"]["head"] == 24
        assert (await DaikinHVACAdapter(s.hass, s.data).async_restore({}, zones, main)).applied
        assert s.modes == original
        assert s.hass.states.get("climate.head").state == "off"

    asyncio.run(run())


@pytest.mark.parametrize("replacement", [False, True])
def test_failed_scheduler_guard_still_shuts_down_proven_off_owner(system, replacement):
    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        zones, main = s.adapter.takeover_snapshot()[1], s.adapter.main_takeover_snapshot()
        assert (await s.adapter.async_execute(_action(s.desired))).applied
        if replacement:
            main[MEMORY_KEY]["entry_id"] = "replaced_controller"
        restore = DaikinHVACAdapter(s.hass, s.data)

        async def no_guard(**kwargs):
            return False

        restore._async_arm_scheduler_guard = no_guard
        s.hass.services.calls.clear()
        result = await restore.async_restore({}, zones, main)
        assert not result.applied
        assert result.saved_main_state[MEMORY_KEY] == main[MEMORY_KEY]
        assert s.hass.states.get("climate.head").state == ("cool" if replacement else "off")
        assert all(name == "turn_off" for _, name, _ in s.hass.services.calls)

    asyncio.run(run())


@pytest.mark.parametrize(
    "scenario", [
        "verified_recall", "invalid_restoration", "external_wake", "unavailable_sibling",
        "different_recall", "delayed_recall", "different_readback_before_save", "delayed_mode_change",
    ],
)
def test_live_airbase_padding_and_off_dry_replay(system, scenario, caplog):
    """Actual read-only protocol shape: two zones, eight slots and no dt7."""
    s = system
    fixture = json.loads((Path(__file__).parent / "fixtures/hvac/airbase_off_dry_memory_2026_10_31.json").read_text())
    s.values.control, s.values.model, s.values.zones = (deepcopy(fixture[key]) for key in ("control", "model", "zones"))
    for mode, key, zone_key in (("heat", "dt1", "lztemp_h"), ("cool", "dt2", "lztemp_c")):
        s.modes[mode] = {
            "head": float(s.values.control[key]),
            "zones": {
                entity: float(unquote(s.values.zones[zone_key]).split(";")[index])
                for index, entity in enumerate(PAIRS.values())
            },
        }
    s.modes["dry"] = {"head": float(s.values.control["stemp"]), "zones": {}}
    s.selected[0] = "dry"
    for index, actuator in enumerate(PAIRS):
        s.hass.states.values[actuator] = (
            "on" if unquote(s.values.zones["zone_onoff"]).split(";")[index] == "1" else "off"
        )
    if scenario == "different_readback_before_save":
        s.hass.states.values[BED] = "on"
        s.publish()
    original = deepcopy(s.modes)
    corrupt_inactive_memory = scenario == "invalid_restoration"

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        main, zones = s.adapter.main_takeover_snapshot(), s.adapter.takeover_snapshot()[1]
        assert main[MEMORY_KEY]["selected_mode"] == "dry"
        assert main[MEMORY_KEY]["modes"]["dry"]["target_source"] == "original_off_dry_stemp"
        assert len(zones) == 4 and not s.hass.services.calls
        options = {OFF_START_OPTION: True, CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}
        s.adapter.set_zone_control_context(options, {})
        apply_service = s.hass.services.async_call
        saw_recalled_dry = False
        woke_externally = False
        commands = []
        pending_mode_change = None
        read_state = s.adapter._state
        s.adapter.set_command_callback(commands.append)
        if scenario == "delayed_mode_change":
            log_state = SimpleNamespace()
            caplog.set_level(logging.INFO, logger=EnergyPlannerCoordinator.__module__)

            def observe_dry(blocked):
                EnergyPlannerCoordinator._log_dry_takeover_transition(log_state, blocked)

            s.adapter.set_dry_takeover_observation_callback(observe_dry)

        async def deliver_mode_change(coroutine):
            # A deferred planning refresh can observe the same verified Dry
            # feedback while the active acquisition waits for Cool.
            observe_dry(bool(CapabilityDiscovery(s.hass, s.data, options).dry_takeover_issues()))
            await coroutine

        def deliver_mode_feedback(entity_id):
            nonlocal pending_mode_change
            observed = read_state(entity_id)
            if entity_id == "climate.head" and pending_mode_change is not None:
                asyncio.create_task(deliver_mode_change(pending_mode_change))
                pending_mode_change = None
            return observed

        async def persist_confirmation(record):
            nonlocal woke_externally, saw_recalled_dry
            if (
                scenario == "external_wake" and record and record["entity_id"] in PAIRS
                and record["service"] == "turn_on" and not woke_externally
            ):
                # The record was assembled while Off. Another controller wakes
                # the head before this damper command reaches Home Assistant.
                woke_externally = True
                s.selected[0] = "heat"
                s.hass.states.values["climate.head"].state = "heat"
                s.publish()
            if (scenario == "different_recall" and record and record["entity_id"] == "climate.head"
                    and record["service"] == "set_hvac_mode" and not saw_recalled_dry):
                # Activation already reported Heat. A Dry update during the
                # next command's persistence cannot be that activation's recall.
                assert s.hass.states.get("climate.head").state == "heat"
                s.selected[0] = "dry"
                s.hass.states.values["climate.head"].state = "dry"
                s.publish()
                saw_recalled_dry = bool(CapabilityDiscovery(s.hass, s.data, options).dry_takeover_issues())
            if (scenario == "delayed_recall" and record and record["entity_id"] == "climate.head"
                    and record["service"] == "turn_on" and not saw_recalled_dry):
                assert s.hass.states.get("climate.head").state == "off"
                s.hass.states.values["climate.head"].state = "dry"
                s.publish()
            if scenario == "different_readback_before_save" and record is None and not saw_recalled_dry:
                # Turn-on has observed Heat, but Dry arrives while confirmation
                # is retired, before the next write can sample state.
                assert s.hass.states.get("climate.head").state == "heat"
                s.selected[0] = "dry"
                s.hass.states.values["climate.head"].state = "dry"
                s.publish()
                saw_recalled_dry = bool(CapabilityDiscovery(s.hass, s.data, options).dry_takeover_issues())
            return record

        async def observe_recalled_dry(domain, name, payload, **kwargs):
            nonlocal saw_recalled_dry, pending_mode_change
            if (scenario == "delayed_mode_change" and name == "set_hvac_mode"
                    and payload["entity_id"] == "climate.head" and s.hass.states.get("climate.head").state == "dry"):
                observe_dry(bool(CapabilityDiscovery(s.hass, s.data, options).dry_takeover_issues()))
                pending_mode_change = apply_service(domain, name, payload, **kwargs)
                return
            if (scenario == "different_recall" and payload["entity_id"] in PAIRS and name == "turn_on"
                    and s.hass.states.get("climate.head").state == "off"):
                s.selected[0] = "heat"
            if (scenario == "different_readback_before_save"
                    and payload["entity_id"] == "climate.head" and name == "turn_on"):
                s.selected[0] = "heat"
            await apply_service(domain, name, payload, **kwargs)
            if (scenario == "delayed_recall" and not saw_recalled_dry
                    and payload["entity_id"] in PAIRS and name == "turn_on"):
                # The switch changes before the controller publishes the recalled mode.
                s.hass.states.values["climate.head"].state = "off"
                s.publish()
            if woke_externally and not saw_recalled_dry and payload["entity_id"] in PAIRS and name == "turn_on":
                assert s.hass.states.get("climate.head").state == "heat"
                s.selected[0] = "dry"
                s.hass.states.values["climate.head"].state = "dry"
                s.publish()
            if (scenario == "unavailable_sibling" and not saw_recalled_dry
                    and s.hass.states.get("climate.head").state == "dry"):
                s.hass.states.values[MAIN_CLIMATE] = FakeState("unavailable")
            saw_recalled_dry |= bool(CapabilityDiscovery(s.hass, s.data, options).dry_takeover_issues())

        s.adapter.set_confirmation_persistence_callback(persist_confirmation)
        if scenario == "delayed_mode_change":
            s.adapter._state = deliver_mode_feedback
        s.hass.services.async_call = observe_recalled_dry
        result = await s.adapter.async_execute(_action(s.desired))
        assert saw_recalled_dry
        if scenario == "delayed_mode_change":
            recovered = "Daikin Dry mode no longer blocks HVAC takeover"
            assert [message for message in caplog.messages if message in {HVAC_DRY_TAKEOVER_SUMMARY, recovered}] == [
                HVAC_DRY_TAKEOVER_SUMMARY, recovered,
            ]
        if scenario in {"external_wake", "unavailable_sibling", "different_recall", "different_readback_before_save"}:
            assert woke_externally is (scenario == "external_wake")
            assert not result.applied
            expected = [HVAC_DRY_ZONE_TARGETS_ABSENT]
            if scenario == "unavailable_sibling":
                expected.insert(0, "climate_zone_unavailable")
            assert result.capability_issues == tuple(expected)
            assert not any(
                row["stage"] == "issued" and row["entity_id"] == "climate.head"
                and not row["restoration"] and row["service"] != "turn_on"
                for row in commands
            )
            if scenario == "external_wake":
                assert not any(row.get("off_start_head_activation") for row in commands if row["stage"] == "issued")
            return
        assert result.applied
        service = s.hass.services.async_call

        async def corrupt(domain, name, payload, **kwargs):
            await service(domain, name, payload, **kwargs)
            if (
                corrupt_inactive_memory
                and payload["entity_id"] == "climate.head"
                and name == "set_temperature"
                and s.selected[0] == "dry"
            ):
                s.modes["cool"]["head"] = original["cool"]["head"] + 1
                s.publish()

        s.hass.services.async_call = corrupt
        result = await DaikinHVACAdapter(s.hass, s.data).async_restore({}, zones, json.loads(json.dumps(main)))
        assert result.applied is not corrupt_inactive_memory
        assert s.hass.states.get("climate.head").state == "off"
        if corrupt_inactive_memory:
            assert (
                result.saved_main_state[MEMORY_KEY]["modes"]["cool"]["target_temperature"] == original["cool"]["head"]
            )
            assert result.saved_zone_states == zones
            s.hass.services.calls.clear()
            retry = await DaikinHVACAdapter(s.hass, s.data).async_restore(
                {}, result.saved_zone_states, result.saved_main_state
            )
            assert not retry.applied and not s.hass.services.calls
        else:
            assert s.modes == original
            assert len(s.values.zones["lztemp_c"].split(";")) == 8

    asyncio.run(run())


@pytest.mark.parametrize("invalid", ["count", "dry_bounds", "identity"])
def test_mode_memory_requires_physical_count_dry_bounds_and_stable_identity(system, invalid):
    s = system
    if invalid == "count":
        s.values.model["en_zone"] = "9"
    elif invalid == "dry_bounds":
        s.values.control["mode"] = "7"
        s.hass.states.get("climate.head").attributes.pop("target_temp_step")
    else:

        async def change_owner(*args, **kwargs):
            s.entry.runtime_data = None

        s.entry.runtime_data.device.update_status = change_owner
    assert asyncio.run(read_memory(s.hass, s.data, "cool")) is None
    assert not s.hass.services.calls


@pytest.mark.parametrize("invalid", ["missing_source", "unsupported_mode", "missing_head", "assumed_head", "timeout"])
def test_activation_read_is_not_an_invented_restoration_baseline(system, invalid):
    from custom_components.ha_energy_planner.daikin_memory import read_activation

    s = system
    if invalid == "missing_source":
        s.entry.runtime_data = None
    elif invalid == "unsupported_mode":
        s.values.control["mode"] = "3"
    elif invalid == "missing_head":
        del s.hass.states.values["climate.head"]
    elif invalid == "assumed_head":
        s.hass.states.values["climate.head"].attributes["assumed_state"] = True
    else:

        async def timeout(*args, **kwargs):
            raise TimeoutError

        s.entry.runtime_data.device.update_status = timeout
    assert asyncio.run(read_activation(s.hass, s.data)) is None
    assert not s.hass.services.calls


@pytest.mark.parametrize("change", ["mac", "zone_count", "zone_indices"])
def test_physical_source_change_after_snapshot_retires_unsent_command(system, change):
    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        baseline = s.adapter.main_takeover_snapshot()

        async def persist(record):
            if record:
                if change == "mac":
                    s.entry.runtime_data.device.mac = "different-controller"
                elif change == "zone_count":
                    s.values.model["en_zone"] = "3"
                else:
                    rows = s.hass.zone_registry_entries
                    for first, second in ((MAIN, BED), (MAIN_CLIMATE, BED_CLIMATE)):
                        rows[first].unique_id, rows[second].unique_id = rows[second].unique_id, rows[first].unique_id

        s.adapter.set_confirmation_persistence_callback(persist)
        with pytest.raises(adapter_module._HVACStateConfirmationError, match="identity"):
            await s.adapter._async_command(s.hass, "switch", "turn_on", {"entity_id": BED})
        assert not s.hass.services.calls
        assert s.adapter.main_takeover_snapshot()[MEMORY_KEY] == baseline[MEMORY_KEY]

    asyncio.run(run())


@pytest.mark.parametrize("bad", ["user", "parent", "target", "expired", "superseded", "other_mode", "auxiliary"])
def test_off_start_activation_feedback_is_exact_and_bounded(system, bad):
    from datetime import timedelta

    from homeassistant.core import Context

    from custom_components.ha_energy_planner.coordinator import _matches_climate_transaction

    s = system
    s.hass.states.values["climate.head"] = FakeState("dry", {"temperature": 19})
    command = {
        "entity_id": BED,
        "service": "turn_on",
        "main_mode": "off",
        "context_id": "issued",
        "issued_at": NOW,
        "deadline": NOW + timedelta(minutes=3),
        "off_start_head_activation": {
            "entity_id": "climate.head",
            "hvac_mode": "dry",
            "target_temperature": 19,
            "zone_climates": list(PAIRS.values()),
        },
    }
    old, new = FakeState("off", {"temperature": 19}), FakeState("dry", {"temperature": 19})
    event = SimpleNamespace(data={"entity_id": "climate.head", "old_state": old, "new_state": new}, context=Context())
    assert _matches_climate_transaction(s.data, [command], event, NOW, s.hass)
    commands, now = [command], NOW
    if bad == "user":
        event.context = Context(user_id="operator")
    elif bad == "parent":
        event.context = Context(parent_id="external")
    elif bad == "target":
        new.attributes["temperature"] = 20
    elif bad == "expired":
        now += timedelta(minutes=2)
    elif bad == "superseded":
        commands.append(
            {
                "entity_id": "climate.head",
                "issued_at": NOW,
                "deadline": command["deadline"],
                "context_id": "newer",
                "service": "set_hvac_mode",
                "requested": {"hvac_mode": "cool"},
            }
        )
    elif bad == "other_mode":
        new.state = "heat"
    elif bad == "auxiliary":
        new.attributes["fan_mode"] = "high"
    assert not _matches_climate_transaction(s.data, commands, event, now, s.hass)


def test_failed_off_capability_prepare_keeps_legacy_rejection_without_writes(system):
    s = system
    s.values.control.pop("dt2")

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        assert MEMORY_KEY not in s.adapter.main_takeover_snapshot()
        result = await s.adapter.async_execute(_action(s.desired))
        assert result.reason == "climate_zone_target_unavailable" and not s.hass.services.calls

    asyncio.run(run())


def test_unproven_current_wake_mode_stops_restoration_without_probing(system):
    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        main, zones = s.adapter.main_takeover_snapshot(), s.adapter.takeover_snapshot()[1]
        s.values.control["mode"] = "3"
        result = await DaikinHVACAdapter(s.hass, s.data).async_restore({}, zones, main)
        assert not result.applied and not s.hass.services.calls
        assert result.saved_main_state[MEMORY_KEY] == main[MEMORY_KEY]
        assert result.saved_zone_states == zones

    asyncio.run(run())


@pytest.mark.parametrize("route", ["release", "safe_state"])
def test_durable_restore_attempt_survives_outer_exception(system, monkeypatch, route):
    from test_executor import FakeStore

    from custom_components.ha_energy_planner import executor as executor_module
    from custom_components.ha_energy_planner.executor import Executor

    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        main, zones = s.adapter.main_takeover_snapshot(), s.adapter.takeover_snapshot()[1]
        assert (await s.adapter.async_execute(_action(s.desired))).applied
        store = FakeStore()
        store.data["ownership"] = {
            "hvac_control": {
                "main_state": main,
                "zone_states": zones,
                "off_start_control_data": main[MEMORY_KEY]["control_data"],
            }
        }
        executor = Executor(store, hass=s.hass, entry_data=s.data)

        class Interrupted(DaikinHVACAdapter):
            async def async_restore(self, *args):
                assert self._async_persist_main_state is not None
                await self._async_persist_main_state({**deepcopy(main), "off_start_restore_attempted": True})
                raise RuntimeError("synthetic interrupted restoration")

        monkeypatch.setattr(executor_module, "DaikinHVACAdapter", Interrupted)
        if route == "release":
            await executor.async_release_hvac_control("interrupted")
        else:
            await executor.async_restore_device_control("daikin", "interrupted")
        retained = store.data["ownership"]["hvac_control"]
        assert retained["main_state"][MEMORY_KEY] == main[MEMORY_KEY]
        assert retained["main_state"]["off_start_restore_attempted"]
        monkeypatch.setattr(executor_module, "DaikinHVACAdapter", DaikinHVACAdapter)
        s.hass.services.calls.clear()
        await executor.async_release_hvac_control("retry")
        assert all(name == "turn_off" for _, name, _ in s.hass.services.calls)

    asyncio.run(run())


@pytest.mark.parametrize("main_complete", [False, True])
def test_restoration_does_not_reopen_originally_closed_room_or_cycle_completed_room(system, main_complete):
    s = system
    stopped = MAIN if main_complete else BED
    s.c.climate_inputs["zones"][stopped]["temperature"] = 20
    sensor = s.c.climate_inputs["zones"][stopped]["temperature_entity"]
    s.hass.states.values[sensor].state = "20"
    desired = {**s.desired, **desired_fields(s.c, "cool", 21, "preconditioning")}

    async def run():
        await s.adapter.async_prepare_off_start(_action(desired))
        main, zones = s.adapter.main_takeover_snapshot(), s.adapter.takeover_snapshot()[1]
        assert (await s.adapter.async_execute(_action(desired))).applied
        s.hass.services.calls.clear()
        result = await DaikinHVACAdapter(s.hass, s.data).async_restore({}, zones, main)
        assert result.applied, result
        # Bedrooms was originally Off. A captured target cannot activate it.
        assert not any(entity["entity_id"] == BED and name == "turn_on" for _, name, entity in s.hass.services.calls)
        if main_complete:
            head_modes = [
                entity.get("hvac_mode") for _, name, entity in s.hass.services.calls if name == "set_hvac_mode"
            ]
            assert head_modes == ["heat"]  # No extra Off -> cooling -> Off cycle.
        assert s.hass.states.get("climate.head").state == "off"

    asyncio.run(run())


def test_off_start_requires_safe_airflow_on_the_first_implicit_wake(system):
    s = system
    s.data["hvac_zone_control"]["safe_open_sets"] = [[MAIN, BED]]
    s.hass.states.values[MAIN] = "off"
    s.values.zones["zone_onoff"] = "0;0"

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        assert s.adapter.main_takeover_snapshot()[MEMORY_KEY]
        result = await s.adapter.async_execute(_action(s.desired))
        assert not result.applied and not s.hass.services.calls
        assert s.hass.states.get("climate.head").state == "off"

    asyncio.run(run())


def test_manual_head_release_confirms_owned_inactive_zone_memory_without_wake(system):
    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        memory = s.adapter.main_takeover_snapshot()[MEMORY_KEY]
        zones = s.adapter.takeover_snapshot()[1]
        restore = DaikinHVACAdapter(s.hass, s.data)
        restore.set_zone_control_context(
            {},
            {
                "off_start_control_data": memory["control_data"],
                "off_start_identity": {key: memory[key] for key in ("entry_id", "controller_fingerprint")},
            },
        )
        result = await restore.async_restore({}, zones)
        assert result.applied and not s.hass.services.calls

    asyncio.run(run())


@pytest.mark.parametrize("head_change", ["already_assumed", "manual_off_during_dispatch"])
def test_manual_head_release_does_not_open_zone_without_observed_active_head(system, head_change):
    s = system
    s.hass.states.values[BED] = "off"
    restore = DaikinHVACAdapter(s.hass, s.data)
    restore.set_zone_control_context({}, {"off_start_control_data": s.data})
    if head_change == "already_assumed":
        s.hass.states.values["climate.head"].attributes["assumed_state"] = True
    else:
        s.hass.states.values["climate.head"].state = "heat"
        manual_override = False

        async def manual_off(record):
            nonlocal manual_override
            if record and record["entity_id"] == BED and record["service"] == "turn_on":
                manual_override = True
                s.hass.states.values["climate.head"].state = "off"
                s.publish()

        restore.set_manual_override_check(lambda: manual_override)
        restore.set_confirmation_persistence_callback(manual_off)
    result = asyncio.run(restore.async_restore(saved_zone_states={BED: "on"}))
    assert not result.applied
    assert result.saved_zone_states == {BED: "on"}
    assert not s.hass.services.calls
    assert s.hass.states.get("climate.head").state == "off"


@pytest.mark.parametrize("still_configured", [False, True])
def test_legacy_zone_release_cannot_wake_assumed_head(system, still_configured):
    from test_executor import FakeStore

    from custom_components.ha_energy_planner.executor import Executor

    s = system
    data = dict(s.data) if still_configured else {CONF_DAIKIN_CLIMATE: "climate.head"}
    data.pop(CONF_HVAC_ZONE_CONTROL, None)
    s.hass.states.values["climate.head"].attributes["assumed_state"] = True
    store = FakeStore()
    store.data["ownership"] = {"hvac_control": {"zone_states": {BED: "on"}}}
    executor = Executor(store, hass=s.hass, entry_data=data)
    result = asyncio.run(executor.async_release_hvac_control("manual_hvac_override", preserve_main_state=True))
    assert result.reason == "hvac_release_failed"
    assert store.data["ownership"]["hvac_control"]["zone_states"] == {BED: "on"}
    assert not s.hass.services.calls
    assert s.hass.states.get("climate.head").state == "off"


@pytest.mark.parametrize("readback", ["unavailable", "other_controller"])
def test_manual_head_release_retains_zone_evidence_without_matching_fresh_readback(system, readback):
    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        memory = s.adapter.main_takeover_snapshot()[MEMORY_KEY]
        zones = s.adapter.takeover_snapshot()[1]
        identity = {key: memory[key] for key in ("entry_id", "controller_fingerprint")}
        if readback == "unavailable":

            async def timeout(*args, **kwargs):
                raise TimeoutError("synthetic unavailable vendor readback")

            s.entry.runtime_data.device.update_status = timeout
        else:
            identity["controller_fingerprint"] = "previous-controller"
        restore = DaikinHVACAdapter(s.hass, s.data)
        restore.set_zone_control_context(
            {},
            {"off_start_control_data": memory["control_data"], "off_start_identity": identity},
        )
        result = await restore.async_restore({}, zones)
        assert not result.applied
        assert result.saved_zone_states == zones
        assert not s.hass.services.calls
        assert s.hass.states.get("climate.head").state == "off"

    asyncio.run(run())


def test_off_start_rollback_reopens_a_safe_owned_airflow_path_before_restoring_memories(system):
    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        main, zones = s.adapter.main_takeover_snapshot(), s.adapter.takeover_snapshot()[1]
        original = deepcopy(s.modes)
        assert (await s.adapter.async_execute(_action(s.desired))).applied
        await s.adapter._async_apply_hvac_state("climate.head", {"hvac_mode": "off"})
        s.hass.states.values[MAIN] = "off"
        s.hass.states.values[BED] = "off"
        s.publish()
        s.hass.services.calls.clear()

        result = await DaikinHVACAdapter(s.hass, s.data).async_restore({}, zones, main)

        assert result.applied, result
        assert s.modes == original
        assert s.hass.states.get("climate.head").state == "off"
        assert s.hass.states.get(MAIN).state == "on"
        assert s.hass.states.get(BED).state == "off"
        opened = [payload["entity_id"] for _, service, payload in s.hass.services.calls if service == "turn_on"]
        assert opened == [MAIN]

    asyncio.run(run())


@pytest.mark.parametrize("missing", ["power", "path", "shutdown"])
def test_restoration_retains_evidence_when_safe_airflow_cannot_be_established(system, missing):
    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        main, zones = s.adapter.main_takeover_snapshot(), s.adapter.takeover_snapshot()[1]
        assert (await s.adapter.async_execute(_action(s.desired))).applied
        s.hass.services.calls.clear()
        if missing == "power":
            s.hass.states.values[MAIN] = "unavailable"
        else:
            s.hass.states.values[MAIN] = "off"
            s.hass.states.values[BED] = "off"
        if missing == "path":
            s.hass.states.values["climate.head"].state = "off"
            s.publish()
            zones = {}
        if missing == "shutdown":
            s.hass.services.fail_services.add(("climate", "turn_off"))
        result = await DaikinHVACAdapter(s.hass, s.data).async_restore({}, zones, main)
        assert not result.applied
        assert result.saved_main_state[MEMORY_KEY] == main[MEMORY_KEY]
        assert all(name == "turn_off" for _, name, _ in s.hass.services.calls)

    asyncio.run(run())


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
def test_failed_native_preparation_retires_the_early_manual_monitor(system, monkeypatch, failure):
    from test_constraints import _plan
    from test_executor import FakeStore, _arm_store

    from custom_components.ha_energy_planner.const import DEFAULT_OPTIONS
    from custom_components.ha_energy_planner.executor import Executor

    s = system
    store = FakeStore()
    executor = Executor(
        store,
        hass=s.hass,
        entry_data=s.data,
        options={**DEFAULT_OPTIONS, OFF_START_OPTION: True, "dry_run": False, "climate_control_enabled": True},
    )
    _arm_store(store, executor)
    action = _action(s.desired)
    action.execute_not_before = s.c.created_at
    action.execute_not_after = s.c.created_at.replace(year=s.c.created_at.year + 1)
    action.plan_id = "plan-1"

    async def interrupt(adapter, action):
        assert executor.pending_hvac_desired_state == {}
        raise failure("synthetic preparation interruption")

    monkeypatch.setattr(DaikinHVACAdapter, "async_prepare_off_start", interrupt)

    async def run():
        with pytest.raises(failure):
            await executor.async_evaluate(_plan(s.c.created_at, action))
        assert executor.pending_hvac_desired_state is None
        assert not s.hass.services.calls
        assert not store.data.get("ownership", {}).get("hvac_control")

    asyncio.run(run())


@pytest.mark.parametrize("replacement", ["unchanged", "before_read", "during_read"])
def test_owned_coast_cannot_acquire_a_replacement_controller(system, replacement):
    s = system

    def replace_controller():
        s.entry.runtime_data.device.mac = "replacement"
        for index, (actuator, climate) in enumerate(PAIRS.items()):
            s.hass.zone_registry_entries[actuator].unique_id = f"replacement-zone{index}"
            s.hass.zone_registry_entries[climate].unique_id = f"replacement-zone{index}-temperature"

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        main, zones = s.adapter.main_takeover_snapshot(), s.adapter.takeover_snapshot()[1]
        control = {"main_state": deepcopy(main), "zone_states": zones, "main_state_committed": True}
        assert (await s.adapter.async_execute(_action(s.desired))).applied
        await s.adapter._async_apply_hvac_state("climate.head", {"hvac_mode": "off"})
        s.hass.services.calls.clear()
        s.reads.clear()
        if replacement == "before_read":
            replace_controller()
        elif replacement == "during_read":
            original_read = s.entry.runtime_data.device.update_status

            async def update(*args, **kwargs):
                await original_read(*args, **kwargs)
                replace_controller()

            s.entry.runtime_data.device.update_status = update
        resume = DaikinHVACAdapter(s.hass, s.data)
        resume.set_zone_control_context({OFF_START_OPTION: True}, control)
        await resume.async_prepare_off_start(_action(s.desired))
        result = await resume.async_execute(_action(s.desired))
        assert control["main_state"] == main
        if replacement == "unchanged":
            assert result.applied and s.hass.states.get("climate.head").state == "cool"
        else:
            assert not result.applied and not s.hass.services.calls
            assert s.hass.states.get("climate.head").state == "off"
            if replacement == "before_read":
                assert not s.reads
            restored = await DaikinHVACAdapter(s.hass, s.data).async_restore({}, zones, main)
            assert not restored.applied and not s.hass.services.calls
            assert restored.saved_main_state[MEMORY_KEY] == main[MEMORY_KEY]

    asyncio.run(run())


@pytest.mark.parametrize("incompatible", ["lifecycle", "attempt", "retained_identity"])
def test_dispatch_requires_all_snapshot_authorities_to_match(system, incompatible):
    s = system

    async def run():
        await s.adapter.async_prepare_off_start(_action(s.desired))
        original = s.adapter.main_takeover_snapshot()
        control = {
            "main_state": deepcopy(original),
            "off_start_identity": {key: original[MEMORY_KEY][key] for key in ("entry_id", "controller_fingerprint")},
        }
        s.adapter.set_zone_control_context({OFF_START_OPTION: True}, control)
        if incompatible == "lifecycle":
            control["main_state"][MEMORY_KEY]["entry_id"] = "old-controller"
        elif incompatible == "attempt":
            s.adapter._off_start_memory["entry_id"] = "other-controller"
        else:
            control["off_start_identity"]["entry_id"] = "retired-controller"
        with pytest.raises(adapter_module._HVACStateConfirmationError, match="identity"):
            await s.adapter._async_command(s.hass, "switch", "turn_on", {"entity_id": BED})
        assert not s.hass.services.calls

    asyncio.run(run())


def _running_cooling(s, display):
    s.selected[0] = "cool"
    s.hass.states.values["climate.head"].state = "cool"
    s.publish()
    s.hass.states.values[BED_CLIMATE].attributes["temperature"] = display
    s.c.current_hvac_mode = "cool"
    s.c.climate_inputs["zones"][MAIN]["cooling_equipment_offset_c"] = -2
    s.data["hvac_zone_mappings"][MAIN]["cooling_equipment_offset_c"] = -2
    s.desired.update(phase="preconditioning", **desired_fields(s.c, "cool", 21, "preconditioning"))
    assert s.desired["target_temperature"] == 19
    assert s.desired["zone_power"] == {MAIN: "on", BED: "on"}


@pytest.mark.parametrize("display", [None, 26])
def test_running_cooling_reopens_requested_paired_zone_after_head_confirmation(system, display):
    """A closed Bedrooms thermostat is not a cooling rollback baseline."""
    s = system
    _running_cooling(s, display)
    action = _action(s.desired)

    async def run():
        original = deepcopy(s.modes)
        await s.adapter.async_prepare_paired_zones(action.desired_state)
        automations, zones = s.adapter.takeover_snapshot()
        head = s.adapter.main_takeover_snapshot()
        saved = HVACOwnershipTransaction({}, NOW).prepare(s.desired, automations, zones, head)
        assert not s.hass.services.calls
        result = await s.adapter.async_execute(action)
        assert result.applied, result.reason
        assert zones[BED_CLIMATE] == {"target_temperature": 24, "baseline_hvac_mode": "cool"}
        writes = [(name, payload["entity_id"]) for _, name, payload in s.hass.services.calls]
        assert writes[0] == ("set_temperature", "climate.head")
        assert writes.index(("turn_on", BED)) < writes.index(("set_temperature", BED_CLIMATE))
        assert s.modes["cool"] == {"head": 19, "zones": {MAIN_CLIMATE: 19, BED_CLIMATE: 21}}
        baseline = json.loads(json.dumps(saved, default=str))["hvac_control"]
        released = await DaikinHVACAdapter(s.hass, s.data).async_restore(
            {}, baseline["zone_states"], baseline["main_state"],
        )
        assert released.applied, released.reason
        assert s.modes == original
        assert s.hass.states.get(BED).state == "off" and s.hass.states.get(MAIN).state == "on"

    asyncio.run(run())


@pytest.mark.parametrize("source", ["ai", "deterministic", "measured_ai"])
@pytest.mark.parametrize("feedback", ["delayed", "bounds", "missing", "superseded", "changed_during_read", "drift"])
def test_running_zone_dispatch_waits_for_each_readback(system, source, feedback, monkeypatch):
    from ai_schedule_test_helpers import powercalc_afternoon
    from test_constraints import _plan
    from test_executor import FakeStore, _arm_store

    from custom_components.ha_energy_planner.ai_projection import project
    from custom_components.ha_energy_planner.ai_schedule import Schedule
    from custom_components.ha_energy_planner.executor import Executor
    from custom_components.ha_energy_planner.planner import DryRunPlanner

    s = system
    _running_cooling(s, None)
    context, options = powercalc_afternoon(NOW)
    options.update(decision_source="ai" if source == "measured_ai" else source,
                   hvac_precondition_configured_zones_only=True, battery_usable_capacity_kwh=10)
    context.climate_inputs = s.c.climate_inputs
    context.climate_zone_entities = s.c.climate_zone_entities
    context.occupied_temperature_low_c = 21
    context.occupied_temperature_high_c = 24
    context.current_hvac_temperature_c = 25
    store = FakeStore()
    executor = Executor(store, hass=s.hass, entry_data=s.data, options=options)
    _arm_store(store, executor)
    planner = DryRunPlanner(options)
    if source == "measured_ai":
        from custom_components.ha_energy_planner import climate_optimizer
        from custom_components.ha_energy_planner.ai_schedule import Intent
        from custom_components.ha_energy_planner.climate_models import ClimateTrajectory

        context.current_enphase_profile = context.enphase_full_backup_profile = "backup"
        context.climate_inputs.update(power_source_type="measured", load_excludes_hvac=True)
        context.climate_engine["model"] = {"validation": {"cool": {"blockers": [], "energy_error": 0}}}

        def trajectory(ctx, *args, fixed_windows=None, **kwargs):
            temperatures = (22.0,) * len(ctx.slots)
            powers = (1.0 if fixed_windows else 3.0,) * len(ctx.slots)
            return ClimateTrajectory(temperatures, powers, zones={MAIN: temperatures, BED: temperatures})

        monkeypatch.setattr(climate_optimizer, "simulate", trajectory)
        request = Intent("cool", "climate", NOW, NOW + timedelta(minutes=30), 21, None)
        plan, context = project(planner, context, Schedule((request,), "comfort"), status="ai_accepted")
        assert plan.actions[0].expected_cost_delta > 0
    elif source == "ai":
        plan, context = project(planner, context, Schedule((), "no_opportunity"), status="ai_accepted")
    else:
        plan = _plan(NOW, planner.hvac_policy.tariff_preparation(context))
    assert plan.actions[0].desired_state["target_temperature"] == 19
    original = s.hass.services.async_call
    events = []
    if feedback == "drift":
        read = adapter_module.read_memory

        async def drift(*args, **kwargs):
            if events == ["climate.head", "head_ready"]:
                s.modes["cool"]["head"] = 20
                s.publish()
            return await read(*args, **kwargs)

        monkeypatch.setattr(adapter_module, "read_memory", drift)
    if feedback == "changed_during_read":
        read = adapter_module.read_memory
        flush = store.async_flush

        async def interrupt(*args, **kwargs):
            memory = await read(*args, **kwargs)
            s.hass.states.get(MAIN_CLIMATE).state = "off"
            s.hass.states.get(MAIN_CLIMATE).attributes["temperature"] = 27
            return memory

        async def verify_flush():
            assert "hvac_control" not in store.data["ownership"]
            await flush()

        store.async_flush = verify_flush
        monkeypatch.setattr(adapter_module, "read_memory", interrupt)

    async def call(domain, name, payload, **kwargs):
        entity = payload["entity_id"]
        state = deepcopy(s.hass.states.get(entity))
        if not events:
            assert store.flush_count > 0
            assert store.data["ownership"]["hvac_control"]["zone_states"][BED_CLIMATE]["target_temperature"] == 24
        events.append(entity)
        await original(domain, name, payload, **kwargs)
        loop = asyncio.get_running_loop()
        if entity == "climate.head" and payload.get("temperature") == 19:
            updated = deepcopy(s.hass.states.get(entity))
            s.hass.states.values[entity] = state

            def settle_head():
                events.append("head_ready")
                s.hass.states.values[entity] = updated
                if feedback == "superseded":
                    s.hass.states.values["sensor.bed"].state = "20"

            loop.call_soon(settle_head)
        if entity == BED and name == "turn_on":
            updated = deepcopy(s.hass.states.get(BED_CLIMATE))
            s.hass.states.values[BED_CLIMATE].state = "off"

            def settle_zone():
                events.append("zone_ready")
                s.hass.states.values[BED_CLIMATE] = updated

            if feedback in {"delayed", "bounds"}:
                loop.call_soon(settle_zone)

        if feedback == "bounds" and entity == MAIN_CLIMATE and payload.get("temperature") == 19:
            attrs = s.hass.states.get(BED_CLIMATE).attributes
            attrs.update(min_temp=22, max_temp=26)

            def settle_bounds():
                events.append("bounds_ready")
                attrs.update(min_temp=17, max_temp=21)

            loop.call_soon(settle_bounds)

    s.hass.services.async_call = call

    async def run():
        await executor.async_evaluate(plan, context, plan_is_current=lambda: True)
        if feedback == "changed_during_read":
            assert not events and "hvac_control" not in store.data["ownership"]
            assert store.data["outcomes"][-1].reason == "climate_zone_baseline_mode_mismatch"
            return
        assert events[:2] == ["climate.head", "head_ready"], (events, store.data["outcomes"])
        if feedback == "drift":
            assert BED not in events and s.modes["cool"]["head"] == 20, events
            return
        if feedback in {"delayed", "bounds"}:
            expected = ["climate.head", "head_ready", BED, "zone_ready", MAIN_CLIMATE]
            if feedback == "bounds":
                expected.append("bounds_ready")
            assert events == [*expected, BED_CLIMATE]
            assert s.modes["cool"] == {"head": 19, "zones": {MAIN_CLIMATE: 19, BED_CLIMATE: 21}}
            await executor.async_release_hvac_control("test")
        else:
            assert BED_CLIMATE not in events and MAIN_CLIMATE not in events, events
            assert feedback != "superseded" or BED not in events
        assert s.modes["cool"]["head"] == 23
        assert s.hass.states.get(BED).state == "off"

    asyncio.run(run())


@pytest.mark.parametrize("issue", ["intent", "missing", "replacement", "renamed", "remapped", "lost", "mode"])
def test_running_zone_requires_verified_memory(system, issue):
    s = system
    _running_cooling(s, 26)

    async def run():
        if issue == "intent":
            s.desired["zone_power"] = {MAIN: "on", BED: "off"}
        if issue == "missing":
            s.entry.runtime_data.last_update_success = False
        await s.adapter.async_prepare_paired_zones(s.desired)
        if issue in {"intent", "missing"}:
            assert not s.adapter._opening_targets
            if issue == "missing":
                assert BED_CLIMATE not in s.adapter.takeover_snapshot()[1]
                assert not (await s.adapter.async_execute(_action(s.desired))).applied
        elif issue == "mode":
            s.adapter._zone_desired = s.desired
            with pytest.raises(adapter_module._HVACStateConfirmationError, match="bounds"):
                s.adapter._assert_memory_target("set_temperature", {"entity_id": BED_CLIMATE, "temperature": 21})
        else:
            zones = s.adapter.takeover_snapshot()[1]
            head = s.adapter.main_takeover_snapshot()
            if issue == "replacement":
                head["running_zone_source"]["entry_id"] = "retired"
            elif issue == "renamed":
                head["running_zone_source"]["head"] = "climate.retired"
            elif issue == "remapped":
                # A reused old switch ID must never be addressed by recovery.
                old = "switch.retired"
                for key in ("bindings", "pairs"):
                    pairs = head["running_zone_source"][key]
                    pairs[old] = pairs.pop(BED)
                zones[old] = zones.pop(BED)
                s.hass.states.values[old] = "on"
            else:
                s.values.control.pop("dt2")
            assert not (await DaikinHVACAdapter(s.hass, s.data).async_restore({}, zones, head)).applied
        assert not s.hass.services.calls

    asyncio.run(run())


async def _paired_snapshots(s):
    await s.adapter.async_prepare_paired_zones(s.desired)
    return s.adapter.takeover_snapshot()[1], s.adapter.main_takeover_snapshot()


@pytest.mark.parametrize("resume", [False, True, "manual", "missing", "restart", "guard"])
def test_running_zone_transfer_confirms_airflow_before_lowering_head(system, monkeypatch, resume):
    s = system
    _running_cooling(s, None)
    s.hass.states.values[MAIN], s.hass.states.values[BED] = "off", "on"
    s.publish()
    s.hass.states.values["sensor.bed"].state = "20"
    s.c.climate_inputs["zones"][BED]["temperature"] = 20
    s.desired.update(desired_fields(s.c, "cool", 21, "preconditioning"))
    assert s.desired["zone_power"] == {MAIN: "on", BED: "off"}

    async def run():
        zones, head = await _paired_snapshots(s)
        tx = HVACOwnershipTransaction({}, NOW)
        prepared = tx.prepare(s.desired, {}, zones, head)
        assert prepared["hvac_control"]["paused_targets"][BED_CLIMATE] == 24
        result = await s.adapter.async_execute(_action(s.desired))
        assert result.applied, result.reason
        assert [(name, payload["entity_id"]) for _, name, payload in s.hass.services.calls] == [
            ("turn_on", MAIN), ("turn_off", BED),
            ("set_temperature", "climate.head"), ("set_temperature", MAIN_CLIMATE),
        ]
        if resume in {"restart", "guard"}:
            from test_executor import FakeStore

            from custom_components.ha_energy_planner.executor import Executor
            from custom_components.ha_energy_planner.hvac_control import copy_pending_confirmation

            store = FakeStore()
            store.data["ownership"] = tx.complete(
                result, prepared, s.desired, main_state_superseded=False,
                superseded_zone_entity_ids=set(), confirmed_at=NOW,
            )
            executor = Executor(store, hass=s.hass, entry_data=s.data, options={})
            s.modes["cool"]["zones"][BED_CLIMATE] = 21
            s.publish()
            restore = DaikinHVACAdapter(s.hass, s.data)
            restore.set_zone_control_context({}, store.data["ownership"]["hvac_control"])
            original = s.hass.services.async_call

            async def interrupt(domain, name, payload, **kwargs):
                await original(domain, name, payload, **kwargs)
                if resume == "restart" and payload["entity_id"] == "climate.head":
                    raise asyncio.CancelledError

            async def save(record):
                await executor._async_persist_hvac_confirmation(record, restoration=True)
                if resume == "guard" and record and record["entity_id"] == BED:
                    s.modes["cool"]["zones"][BED_CLIMATE] = 22
                    s.publish()
                    s.hass.states.get(BED_CLIMATE).attributes["temperature"] = None

            s.hass.services.async_call = interrupt
            restore.set_confirmation_persistence_callback(save)
            s.hass.services.calls.clear()
            if resume == "guard":
                failed = await restore.async_restore({}, zones, head)
                assert not failed.applied and BED_CLIMATE not in failed.saved_zone_states
                assert all(payload["entity_id"] != BED for _, _, payload in s.hass.services.calls)
                assert s.modes["cool"]["zones"][BED_CLIMATE] == 22
                return
            with pytest.raises(asyncio.CancelledError):
                await restore.async_restore({}, zones, head)
            assert s.modes["cool"]["head"] == 23 and store.flush_count > 0
            recovered = deepcopy(prepared["hvac_control"])
            copy_pending_confirmation(recovered, store.data["ownership"]["hvac_control"])
            assert recovered["restore_closed_targets"][BED_CLIMATE] == 21
            s.hass.services.async_call = original
            restart = DaikinHVACAdapter(s.hass, s.data)
            restart.set_zone_control_context({}, recovered)
            assert (await restart.async_restore({}, zones, head)).applied
            assert s.hass.states.get(BED).state == "on" and s.modes["cool"]["zones"][BED_CLIMATE] == 24
            return
        if resume in {"manual", "missing"}:
            restore = DaikinHVACAdapter(s.hass, s.data)
            restore.set_zone_control_context({}, prepared["hvac_control"])
            s.hass.services.calls.clear()
            if resume == "manual":
                s.modes["cool"]["zones"][BED_CLIMATE] = 20
                s.publish()
                s.hass.states.get(BED_CLIMATE).attributes["temperature"] = None
            else:
                restore._async_running_readback = AsyncMock(return_value=None)
            assert not (await restore.async_restore({}, zones, head)).applied
            assert not s.hass.services.calls
            return
        if resume:
            control = tx.complete(result, prepared, s.desired, main_state_superseded=False,
                                  superseded_zone_entity_ids=set(), confirmed_at=NOW)["hvac_control"]
            assert control["paused_targets"][BED_CLIMATE] == 24
            assert s.modes["cool"]["head"] == 19
            s.c.hvac_control = control
            s.c.created_at = NOW + timedelta(minutes=5)
            monkeypatch.setattr(adapter_module.dt_util, "utcnow", lambda: s.c.created_at)
            s.desired.update(desired_fields(s.c, "cool", 21, "preconditioning"))
            refresh = DaikinHVACAdapter(s.hass, s.data)
            refresh.set_zone_control_context({}, control)
            assert await refresh.async_prepare_paired_zones(s.desired) is None
            before = list(s.hass.services.calls)
            unchanged = await refresh.async_execute(_action(s.desired))
            assert unchanged.applied or unchanged.reason == "already_in_desired_hvac_state"
            assert s.hass.services.calls == before
            s.c.created_at = NOW + timedelta(minutes=11)
            monkeypatch.setattr(adapter_module.dt_util, "utcnow", lambda: s.c.created_at)
            s.hass.states.values["sensor.bed"].state = "25"
            s.c.climate_inputs["zones"][BED]["temperature"] = 25
            s.desired.update(desired_fields(s.c, "cool", 21, "preconditioning"))
            s.adapter = DaikinHVACAdapter(s.hass, s.data)
            s.adapter.set_zone_control_context({}, control)
            await _paired_snapshots(s)
            resumed = await s.adapter.async_execute(_action(s.desired))
            assert resumed.applied, resumed.reason
            assert s.hass.states.get(BED).state == "on"
            resumed_tx = HVACOwnershipTransaction({"hvac_control": control}, s.c.created_at)
            confirmed = resumed_tx.complete(resumed, {"hvac_control": control}, s.desired,
                                            main_state_superseded=False, superseded_zone_entity_ids=set())
            assert "paused_targets" not in confirmed["hvac_control"]
        assert (await DaikinHVACAdapter(s.hass, s.data).async_restore({}, zones, head)).applied
        assert s.hass.states.get(BED).state == "on" and s.hass.states.get(MAIN).state == "off"

    asyncio.run(run())


def test_running_zone_rejects_power_change_before_first_write(system):
    s = system
    _running_cooling(s, None)

    async def run():
        await s.adapter.async_prepare_paired_zones(s.desired)
        s.hass.states.values[BED] = "on"
        s.publish()
        result = await s.adapter.async_execute(_action(s.desired))
        assert not result.applied and result.reason == "zone_intent_superseded"
        assert not s.hass.services.calls

    asyncio.run(run())


def _idle_bedroom(s, idle_target):
    s.modes["cool"]["zones"][BED_CLIMATE] = idle_target
    _running_cooling(s, 26)
    s.hass.states.values["sensor.bed"].state = "20"
    s.c.climate_inputs["zones"][BED]["temperature"] = 20
    s.desired.update(desired_fields(s.c, "cool", 21, "preconditioning"))
    assert s.desired["zone_power"][BED] == "off"


@pytest.mark.parametrize("idle_target", [21, 24])
def test_running_zone_does_not_cycle_idle_room(system, idle_target):
    s = system
    _idle_bedroom(s, idle_target)

    async def run():
        zones, head = await _paired_snapshots(s)
        assert BED_CLIMATE not in zones
        result = await s.adapter.async_execute(_action(s.desired))
        if idle_target == 24:
            assert not result.applied and not s.hass.services.calls
            return
        assert result.applied, result.reason
        s.modes["cool"]["zones"][BED_CLIMATE] = 18
        s.publish()
        assert not (await DaikinHVACAdapter(s.hass, s.data).async_restore({}, zones, head)).applied
        assert s.modes["cool"]["head"] == 19
        s.modes["cool"]["zones"][BED_CLIMATE] = 21
        s.publish()
        assert (await DaikinHVACAdapter(s.hass, s.data).async_restore({}, zones, head)).applied
        assert all(payload["entity_id"] not in {BED, BED_CLIMATE} for _, _, payload in s.hass.services.calls)

    asyncio.run(run())


@pytest.mark.parametrize("issue", ["manual_zone", "manual_head", "replacement", "stale_display"])
def test_running_zone_recovery_preserves_manual_changes_and_controller_identity(system, issue):
    s = system
    _running_cooling(s, 26)

    async def run():
        zones, head = await _paired_snapshots(s)
        assert s.adapter._head_before_zone_power(
            {MAIN: "on", BED: "off", "switch.study": "off"}, {MAIN: "on", BED: "on", "switch.study": "off"},
        )
        transaction = HVACOwnershipTransaction({}, NOW)
        saved = transaction.prepare(s.desired, {}, zones, head)
        result = await s.adapter.async_execute(_action(s.desired))
        assert result.applied
        s.hass.services.calls.clear()
        restore = DaikinHVACAdapter(s.hass, s.data)
        if issue == "manual_zone":
            s.modes["cool"]["zones"][BED_CLIMATE] = 20
            s.publish()
            zones.pop(BED)
            zones.pop(BED_CLIMATE)
        elif issue == "manual_head":
            result.applied = result.rollback_succeeded = False
            pending = transaction.complete(
                result, saved, s.desired, main_state_superseded=True, superseded_zone_entity_ids=set(),
            )["hvac_control"]
            assert pending["running_zone_source"] == head["running_zone_source"]
            assert "main_state" not in pending
            restore.set_zone_control_context({}, pending)
            head = {}
            s.entry.runtime_data.device.mac = "replacement"
        elif issue == "replacement":
            original = s.hass.services.async_call

            async def replace_after_head(domain, name, payload, **kwargs):
                await original(domain, name, payload, **kwargs)
                s.entry.runtime_data.device.mac = "replacement"

            s.hass.services.async_call = replace_after_head
        else:
            s.modes["cool"]["head"] = 23
            s.modes["cool"]["zones"][MAIN_CLIMATE] = 24
            s.hass.states.values[BED] = "off"
            s.publish()
            s.hass.states.values[BED_CLIMATE].attributes["temperature"] = 24
            restore.set_zone_control_context({}, transaction.complete(
                result, saved, s.desired, main_state_superseded=False, superseded_zone_entity_ids=set(),
            )["hvac_control"])
        released = await restore.async_restore({}, zones, head)
        writes = [payload["entity_id"] for _, _, payload in s.hass.services.calls]
        if issue == "stale_display":
            assert released.applied and s.modes["cool"]["zones"][BED_CLIMATE] == 24
            assert s.hass.states.get(BED).state == "off"
        else:
            assert not released.applied
            assert writes == (["climate.head"] if issue == "replacement" else [])

    asyncio.run(run())


@pytest.mark.parametrize("manual", [False, True, "low", "during", "lost"])
def test_running_zone_cancel_between_head_and_damper_recovers_after_restart(system, manual):
    s = system
    _running_cooling(s, 26)

    async def run():
        zones, head = await _paired_snapshots(s)
        saved = HVACOwnershipTransaction({}, NOW).prepare(s.desired, {}, zones, head)
        control = json.loads(json.dumps(saved, default=str))["hvac_control"]

        async def interrupt(states):
            assert s.hass.states.get("climate.head").attributes["temperature"] == 19
            raise asyncio.CancelledError

        s.adapter._async_enable_zones = interrupt
        with pytest.raises(asyncio.CancelledError):
            await s.adapter.async_execute(_action(s.desired))
        assert s.modes["cool"]["head"] == 23
        restore = DaikinHVACAdapter(s.hass, s.data)
        # A partial recovery can retain the controller binding only at the control level.
        if manual in {"low", "during", "lost"}:
            s.modes["cool"]["head"] = 19
            s.modes["cool"]["zones"][BED_CLIMATE] = 20 if manual == "low" else 21
            s.publish()
            original = s.hass.services.async_call

            async def clamp(domain, name, payload, **kwargs):
                await original(domain, name, payload, **kwargs)
                if payload["entity_id"] == "climate.head":
                    s.modes["cool"]["zones"][BED_CLIMATE] = 22 if manual == "during" else 21
                    s.publish()
                    if manual == "lost":
                        s.entry.runtime_data.last_update_success = False

            s.hass.services.async_call = clamp
        elif manual:
            s.modes["cool"]["zones"][BED_CLIMATE] = 22
            s.publish()
        s.hass.states.get(BED_CLIMATE).attributes["temperature"] = None
        s.hass.services.calls.clear()
        control["main_state"].pop("running_zone_source")
        restore.set_zone_control_context({}, control)
        result = await restore.async_restore({}, control["zone_states"], control["main_state"])
        assert result.applied == (not manual)
        assert all(payload["entity_id"] not in {BED, BED_CLIMATE} for _, _, payload in s.hass.services.calls)
        if manual == "low":
            assert not s.hass.services.calls and s.modes["cool"]["zones"][BED_CLIMATE] == 20
        else:
            assert s.modes["cool"]["zones"][BED_CLIMATE] == (21 if manual == "lost" else 22 if manual else 24)

    asyncio.run(run())


def test_proposal_is_not_evidence_of_dispatch_after_restart(system):
    s = system
    _running_cooling(s, None)

    async def run():
        zones, head = await _paired_snapshots(s)
        control = HVACOwnershipTransaction({}, NOW).prepare(s.desired, {}, zones, head)["hvac_control"]
        s.modes["cool"]["zones"][BED_CLIMATE] = 21
        s.publish()
        restore = DaikinHVACAdapter(s.hass, s.data)
        restore.set_zone_control_context({}, control)
        assert not (await restore.async_restore({}, zones, head)).applied
        assert not s.hass.services.calls

    asyncio.run(run())


def test_running_zone_rechecks_step_after_persistence(system):
    s = system
    _running_cooling(s, 26)

    async def run():
        zones, head = await _paired_snapshots(s)
        assert (await s.adapter.async_execute(_action(s.desired))).applied
        restore = DaikinHVACAdapter(s.hass, s.data)

        async def change_step(record):
            if record and record["entity_id"] == BED_CLIMATE:
                s.hass.states.get(BED_CLIMATE).attributes["target_temp_step"] = 2

        restore.set_confirmation_persistence_callback(change_step)
        s.hass.services.calls.clear()
        result = await restore.async_restore({}, zones, head)
        assert not result.applied and BED_CLIMATE in result.saved_zone_states
        assert all(payload["entity_id"] != BED_CLIMATE for _, _, payload in s.hass.services.calls)

    asyncio.run(run())


@pytest.mark.parametrize("switch, thermostat", [("off", "cool"), ("on", "off")])
def test_running_zone_rejects_inconsistent_switch_and_thermostat(system, switch, thermostat):
    s = system
    _running_cooling(s, 24)
    s.hass.states.values[BED] = switch
    s.hass.states.values[BED_CLIMATE].state = thermostat

    async def run():
        await s.adapter.async_prepare_paired_zones(s.desired)
        assert BED_CLIMATE not in s.adapter.takeover_snapshot()[1]
        result = await s.adapter.async_execute(_action(s.desired))
        assert not result.applied and not s.hass.services.calls

    asyncio.run(run())


@pytest.mark.parametrize("change", ["paused", "flag", "expired"])
def test_running_zone_guard_must_survive_native_read(system, monkeypatch, change):
    s = system
    _idle_bedroom(s, 21)
    s.data.update(climate_change_from_scheduler_entity="input_boolean.guard",
                  climate_scheduler_guard_timer_entity="timer.guard")
    s.hass.states.values["input_boolean.guard"] = "on"
    s.hass.states.values["timer.guard"] = FakeState("active", {"finishes_at": (NOW + timedelta(minutes=5)).isoformat()})

    async def run():
        await _paired_snapshots(s)
        read = adapter_module.read_memory

        async def interrupted(*args, **kwargs):
            result = await read(*args, **kwargs)
            if change == "paused":
                s.hass.states.values["timer.guard"].state = "paused"
            elif change == "flag":
                s.hass.states.values["input_boolean.guard"] = "off"
            else:
                monkeypatch.setattr(adapter_module.dt_util, "utcnow", lambda: NOW + timedelta(seconds=1))
            return result

        monkeypatch.setattr(adapter_module, "read_memory", interrupted)
        result = await s.adapter.async_execute(_action(s.desired))
        assert not result.applied and not s.hass.services.calls

    asyncio.run(run())


@pytest.mark.parametrize("change", ["none", "manual", "superseded", "release_override", "pause_again"])
def test_running_zone_rejoins_after_dwell_using_original_memory(system, monkeypatch, change):
    s = system
    baseline = 20 if change == "pause_again" else 21
    if change == "pause_again":
        s.modes["cool"]["head"] = 22
    _idle_bedroom(s, baseline)

    async def run():
        zones, head = await _paired_snapshots(s)
        first = HVACOwnershipTransaction({}, NOW)
        ownership = first.prepare(s.desired, {}, zones, head)
        result = await s.adapter.async_execute(_action(s.desired))
        assert result.applied
        ownership = first.complete(result, ownership, s.desired, main_state_superseded=False,
                                   superseded_zone_entity_ids=set(), confirmed_at=NOW)
        control = s.c.hvac_control = ownership["hvac_control"]
        assert BED_CLIMATE not in control["zone_states"]
        s.hass.states.values["sensor.bed"].state = "25"
        s.c.climate_inputs["zones"][BED]["temperature"] = 25
        s.c.created_at = NOW + timedelta(minutes=9)
        assert desired_fields(s.c, "cool", 21, "preconditioning")["zone_power"][BED] == "off"
        s.c.created_at = NOW + timedelta(minutes=11)
        monkeypatch.setattr(adapter_module.dt_util, "utcnow", lambda: s.c.created_at)
        s.desired.update(desired_fields(s.c, "cool", 21, "preconditioning"))
        assert s.desired["zone_power"][BED] == "on"
        if change == "manual":
            s.modes["cool"]["zones"][BED_CLIMATE] = 20
            s.publish()
        if change == "superseded":
            control["zone_states"].pop(BED)
        s.hass.services.calls.clear()
        s.adapter = DaikinHVACAdapter(s.hass, s.data)
        s.adapter.set_zone_control_context({}, control)
        zones, head = await _paired_snapshots(s)
        tx = HVACOwnershipTransaction(ownership, s.c.created_at)
        pending = tx.prepare(s.desired, {}, zones, head)
        result = await s.adapter.async_execute(_action(s.desired))
        if change in {"manual", "superseded"}:
            assert not result.applied and not s.hass.services.calls
            return
        assert result.applied, result.reason
        saved = pending["hvac_control"]
        assert saved["zone_states"][BED_CLIMATE]["target_temperature"] == baseline
        assert s.hass.states.get(BED).state == "on"
        if change == "pause_again":
            s.c.hvac_control = saved
            s.hass.states.values["sensor.bed"].state = "20"
            s.c.climate_inputs["zones"][BED]["temperature"] = 20
            s.desired.update(desired_fields(s.c, "cool", 21, "preconditioning"))
            s.adapter = DaikinHVACAdapter(s.hass, s.data)
            s.adapter.set_zone_control_context({}, saved)
            zones, head = await _paired_snapshots(s)
            pause = HVACOwnershipTransaction(pending, s.c.created_at)
            closing = pause.prepare(s.desired, {}, zones, head)
            closed = await s.adapter.async_execute(_action(s.desired))
            assert closed.applied
            # Feedback failure before rollback must preserve the last observed
            # active value through recovery, even after discarding the proposal.
            failed = deepcopy(closed)
            failed.applied = failed.rollback_succeeded = False
            retry = pause.complete(failed, closing, s.desired, main_state_superseded=False,
                                   superseded_zone_entity_ids=set())["hvac_control"]
            assert retry["paused_targets"][BED_CLIMATE] == 21
            assert retry["zone_states"][BED_CLIMATE]["target_temperature"] == 20
            stopped = pause.complete(closed, closing, s.desired, main_state_superseded=False,
                                     superseded_zone_entity_ids=set(), confirmed_at=s.c.created_at)
            s.c.hvac_control = stopped["hvac_control"]
            assert s.hass.states.get(BED).state == "off"
            s.c.created_at += timedelta(minutes=11)
            s.hass.states.values["sensor.bed"].state = "25"
            s.c.climate_inputs["zones"][BED]["temperature"] = 25
            s.desired.update(desired_fields(s.c, "cool", 21, "preconditioning"))
            assert s.desired["zone_power"][BED] == "on"
            s.adapter = DaikinHVACAdapter(s.hass, s.data)
            s.adapter.set_zone_control_context({}, s.c.hvac_control)
            zones, head = await _paired_snapshots(s)
            restart = HVACOwnershipTransaction(stopped, s.c.created_at)
            reopening = restart.prepare(s.desired, {}, zones, head)
            saved = reopening["hvac_control"]
            assert saved["paused_targets"][BED_CLIMATE] == 21
            assert saved["zone_states"][BED_CLIMATE]["target_temperature"] == 20
        restore = DaikinHVACAdapter(s.hass, s.data)
        restore.set_zone_control_context({}, saved)
        if change == "release_override":
            manual = set()
            restore.set_zone_manual_override_check(lambda: manual)

            async def supersede(record):
                if record and record["entity_id"] == "climate.head":
                    manual.update({BED, BED_CLIMATE})
                    s.modes["cool"]["zones"][BED_CLIMATE] = 20
                    s.publish()

            restore.set_confirmation_persistence_callback(supersede)
            assert not (await restore.async_restore({}, saved["zone_states"], saved["main_state"])).applied
            assert s.modes["cool"]["head"] == 19 and s.modes["cool"]["zones"][BED_CLIMATE] == 20
            return
        assert (await restore.async_restore({}, saved["zone_states"], saved["main_state"])).applied
        assert s.hass.states.get(BED).state == "off" and s.modes["cool"]["head"] == baseline + 2
        assert s.modes["cool"]["zones"][BED_CLIMATE] == baseline

    asyncio.run(run())


@pytest.mark.parametrize("first_write", ["head", "damper"])
def test_running_zone_hidden_change_while_persisting_prevents_dispatch(system, first_write):
    s = system
    if first_write == "damper":
        s.modes["cool"].update(head=19, zones={MAIN_CLIMATE: 19, BED_CLIMATE: 21})
    _running_cooling(s, None)

    async def run():
        await _paired_snapshots(s)
        altered = 20 if first_write == "damper" else 22

        async def alter(record):
            if record:
                s.modes["cool"]["zones"][BED_CLIMATE] = altered
                s.publish()
                s.hass.states.get(BED_CLIMATE).attributes["temperature"] = None

        s.adapter.set_confirmation_persistence_callback(alter)
        result = await s.adapter.async_execute(_action(s.desired))
        assert not result.applied and not s.hass.services.calls
        assert result.rollback_succeeded and not result.saved_zone_states
        assert s.modes["cool"]["zones"][BED_CLIMATE] == altered

    asyncio.run(run())


@pytest.mark.parametrize("change", ["none", "manual", "replacement", "legacy", "missing_pause"])
def test_running_zone_reopens_previously_active_room_after_pause(system, monkeypatch, change):
    s = system
    _running_cooling(s, None)
    s.hass.states.values[BED] = "on"
    s.publish()

    async def run():
        zones, head = await _paired_snapshots(s)
        assert head["running_zone_source"]["running_mode"] == "cool"
        s.hass.states.values[BED] = "off"
        s.modes["cool"]["head"] = 22
        s.publish()
        s.c.created_at = NOW + timedelta(minutes=11)
        monkeypatch.setattr(adapter_module.dt_util, "utcnow", lambda: s.c.created_at)
        pause = deepcopy(s.desired)
        pause["zone_power"][BED] = "off"
        pause["zone_intent"]["power"][BED] = "off"
        pause["zone_intent"]["zones"][BED].update(status="paused", paused_at=NOW.isoformat())
        s.c.hvac_control = HVACOwnershipTransaction({}, NOW).prepare(pause, {}, zones, head)["hvac_control"]
        assert s.c.hvac_control["paused_targets"][BED_CLIMATE] == 24
        if change == "replacement":
            s.entry.runtime_data.device.mac = "replacement"
        if change == "legacy":
            s.c.hvac_control.pop("running_zone_source")
            s.c.hvac_control["main_state"].pop("running_zone_source")
        if change == "missing_pause":
            s.c.hvac_control.pop("paused_targets")
        if change == "manual":
            s.modes["cool"]["zones"][BED_CLIMATE] = 21
            s.publish()
        s.desired.update(desired_fields(s.c, "cool", 21, "preconditioning"))
        s.adapter = DaikinHVACAdapter(s.hass, s.data)
        s.adapter.set_zone_control_context({}, s.c.hvac_control)
        await _paired_snapshots(s)
        original = s.hass.services.async_call
        events = []

        async def delayed(domain, name, payload, **kwargs):
            events.append(payload["entity_id"])
            await original(domain, name, payload, **kwargs)
            if payload["entity_id"] == BED:
                s.hass.states.get(BED_CLIMATE).state = "off"

                def ready():
                    events.append("ready")
                    s.publish()

                asyncio.get_running_loop().call_soon(ready)

        s.hass.services.async_call = delayed
        result = await s.adapter.async_execute(_action(s.desired))
        if change != "none":
            assert not result.applied and not events
            return
        assert result.applied, result.reason
        assert events[:3] == ["climate.head", BED, "ready"]
        assert events[-1] == BED_CLIMATE

    asyncio.run(run())


@pytest.mark.parametrize("change", ["manual", "clamped", "unavailable"])
def test_running_zone_native_read_after_head_before_damper(system, change):
    s = system
    _running_cooling(s, None)

    async def run():
        await _paired_snapshots(s)
        retired = set()

        async def supersede(main, entities):
            retired.update(entities)

        async def alter(record):
            if record and record["entity_id"] == BED and record["service"] == "turn_on":
                assert s.modes["cool"]["head"] == 19
                if change == "unavailable":
                    s.values.control.pop("dt2")
                else:
                    s.modes["cool"]["zones"][BED_CLIMATE] = 20 if change == "manual" else 21
                    s.publish()
                    s.hass.states.get(BED_CLIMATE).attributes["temperature"] = None

        s.adapter.set_manual_supersession_persistence_callback(supersede)
        s.adapter.set_confirmation_persistence_callback(alter)
        result = await s.adapter.async_execute(_action(s.desired))
        assert result.applied == (change == "clamped"), result.reason
        if change != "clamped":
            assert s.hass.states.get(BED).state == "off"
        if change == "manual":
            assert retired == {BED, BED_CLIMATE}
            assert not retired.intersection(result.saved_zone_states)
            assert s.modes["cool"]["zones"][BED_CLIMATE] == 20

    asyncio.run(run())


@pytest.mark.parametrize("timing", ["prepare", "persist"])
def test_running_zone_rejects_disagreement_with_active_thermostat(system, timing):
    s = system
    _running_cooling(s, None)

    async def run():
        async def change(record):
            if record:
                s.values.zones["lztemp_c"] = "23;24"

        if timing == "prepare":
            await change(True)
        else:
            s.adapter.set_confirmation_persistence_callback(change)
        await _paired_snapshots(s)
        result = await s.adapter.async_execute(_action(s.desired))
        assert not result.applied and not s.hass.services.calls

    asyncio.run(run())


def test_running_zone_native_retention_fixture(system):
    s = system
    _running_cooling(s, None)
    fixture = json.loads((Path(__file__).parent / "fixtures/hvac/airbase_running_zone_memory.json").read_text())

    async def read(name, prior=None):
        row = fixture[name]
        s.hass.states.get("climate.head").attributes["temperature"] = float(row["stemp"])
        s.values.control.update(stemp=row["stemp"], dt2=row["dt2"])
        s.values.zones.update(lztemp_c=row["lztemp_c"], zone_onoff=row["zone_onoff"])
        return await read_memory(s.hass, s.data, "cool", allow_active_verification=True, prior_active_targets=prior)

    async def run():
        prior = (await read("before"))["modes"]["cool"]["zones"]
        assert await read("after") is None
        assert (await read("after", prior))["modes"]["cool"]["zones"] == prior
        assert await read("changed", prior) is None

    asyncio.run(run())


def test_running_zone_restart_restores_active_sibling_before_releasing_paused_room(system):
    s = system
    _running_cooling(s, None)

    async def run():
        zones, head = await _paired_snapshots(s)
        assert (await s.adapter.async_execute(_action(s.desired))).applied
        s.hass.states.values[BED] = "off"
        s.publish()
        assert s.modes["cool"]["zones"] == {MAIN_CLIMATE: 19, BED_CLIMATE: 21}
        restore = DaikinHVACAdapter(s.hass, s.data)
        restore.set_zone_control_context({}, {"main_state_committed": True, "zone_intent": s.desired["zone_intent"]})
        result = await restore.async_restore({}, zones, head)
        assert result.applied, result.reason
        assert s.modes["cool"] == {"head": 23, "zones": {MAIN_CLIMATE: 24, BED_CLIMATE: 24}}
        assert s.hass.states.get(BED).state == "off"

    asyncio.run(run())


def test_running_zone_all_open_cooling_does_not_need_heating_readback(system):
    s = system
    _running_cooling(s, None)
    s.hass.states.values[BED] = "on"
    s.publish()
    s.values.control.pop("dt1")
    s.values.zones["lztemp_h"] = "missing"

    async def run():
        zones, head = await _paired_snapshots(s)
        assert zones[BED_CLIMATE]["target_temperature"] == 24
        assert (await s.adapter.async_execute(_action(s.desired))).applied
        assert (await DaikinHVACAdapter(s.hass, s.data).async_restore({}, zones, head)).applied

    asyncio.run(run())


@pytest.mark.parametrize("lag", [1, 4])
def test_running_zone_waits_for_native_head_after_entity_confirmation(system, lag):
    s = system
    _running_cooling(s, None)
    device = s.entry.runtime_data.device
    original = device.update_status
    reads = []

    async def update(resources, **kwargs):
        await original(resources, **kwargs)
        if s.modes["cool"]["head"] == 19 and s.hass.states.get(BED).state == "off":
            value = "23" if len(reads) < lag else "19"
            reads.append(value)
            s.values.control["stemp"] = value

    async def run():
        await _paired_snapshots(s)
        device.update_status = update
        result = await s.adapter.async_execute(_action(s.desired))
        assert reads == (["23", "19"] if lag == 1 else ["23"] * 4)
        assert result.applied == (lag == 1)
        assert s.hass.states.get(BED).state == ("on" if lag == 1 else "off")
        assert sum(data["entity_id"] == "climate.head" for _, _, data in s.hass.services.calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["unavailable", "unbound"])
def test_running_zone_failed_controller_is_not_an_unsupported_device(system, failure):
    s = system
    _running_cooling(s, None)
    s.hass.states.values[BED] = "on"
    s.publish()
    if failure == "unbound":
        s.hass.zone_registry_entries[BED].unique_id = "wrong"
    else:
        s.entry.runtime_data.last_update_success = False

    async def run():
        assert await s.adapter.async_prepare_paired_zones(s.desired) == "climate_zone_baseline_mode_mismatch"
        assert not (await s.adapter.async_execute(_action(s.desired))).applied
        assert not s.hass.services.calls

    asyncio.run(run())


@pytest.mark.parametrize("display", [None, 26])
def test_tighter_bedroom_margin_never_clamps_closed_native_memory(system, display):
    s = system
    _running_cooling(s, display)
    s.c.climate_inputs["ai_mode"] = True
    s.c.occupied_temperature_low_c = 19
    s.c.climate_inputs["zones"][BED].update(temperature=21.92, low=21, high=22)
    s.modes["cool"]["zones"][BED_CLIMATE] = 21
    s.publish()
    s.hass.states.values[BED_CLIMATE].attributes["temperature"] = display
    desired = {**s.desired, "precondition_target": 19, **desired_fields(s.c, "cool", 19, "preconditioning")}
    assert desired["zone_power"] == {MAIN: "on", BED: "off"}
    assert desired["target_temperature"] == 17
    assert asyncio.run(s.adapter.async_prepare_paired_zones(desired)) == "climate_zone_baseline_mode_mismatch"
    assert not s.hass.services.calls
    assert s.modes["cool"]["zones"][BED_CLIMATE] == 21
