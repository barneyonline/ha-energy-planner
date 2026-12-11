"""Tests for non-commanding capability discovery."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.helpers import entity_registry

from custom_components.ha_energy_planner.const import (
    CONF_AI_ADVISOR_SERVICE,
    CONF_AI_TASK_ENTITY,
    CONF_CLIMATE_AUTOMATIONS,
    CONF_CLIMATE_CHANGE_FROM_SCHEDULER,
    CONF_CLIMATE_MANUAL_OVERRIDE,
    CONF_CLIMATE_SCHEDULER_GUARD_TIMER,
    CONF_CLIMATE_ZONES,
    CONF_DAIKIN_CLIMATE,
    CONF_ENPHASE_AI_PROFILE,
    CONF_ENPHASE_FULL_BACKUP_PROFILE,
    CONF_ENPHASE_PROFILE,
    CONF_ENPHASE_PROFILE_CONTROL_SERVICE,
    CONF_ENPHASE_SELF_CONSUMPTION_PROFILE,
    CONF_EV_CHARGER,
    CONF_EV_SMART_CHARGING,
    CONF_EV_SMART_CHARGING_READY_BY,
    CONF_EV_SMART_CHARGING_TARGET_SOC,
    CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY,
    DEFAULT_OPTIONS,
    ENPHASE_PROFILE_DEFAULTS,
    HVAC_DRY_ZONE_TARGETS_ABSENT,
)
from custom_components.ha_energy_planner.discovery import (
    CapabilityDiscovery,
    _profile_control_service,
    _service_evidence,
    _state_missing,
)
from custom_components.ha_energy_planner.inputs import InputManager
from custom_components.ha_energy_planner.models import ActionAsset


@dataclass(slots=True)
class FakeState:
    """Minimal HA state."""

    state: str
    attributes: dict[str, Any] = field(default_factory=dict)


class FakeStates:
    """Minimal states registry."""

    def __init__(self, values: dict[str, str | FakeState]) -> None:
        self.values = values

    def get(self, entity_id: str) -> FakeState | None:
        value = self.values.get(entity_id)
        if value is None:
            return None
        if isinstance(value, FakeState):
            return value
        attributes = {"temperature": 21.0} if entity_id.startswith("climate.") else {}
        return FakeState(value, attributes)


class FakeServices:
    """Minimal service registry."""

    def __init__(self, services: set[tuple[str, str]]) -> None:
        self.services = services

    def has_service(self, domain: str, service: str) -> bool:
        return (domain, service) in self.services


class FakeHass:
    """Minimal HA object."""

    def __init__(self, states: dict[str, str | FakeState], services: set[tuple[str, str]]) -> None:
        self.states = FakeStates(states)
        self.services = FakeServices(services)


@pytest.mark.parametrize(
    ("assumed_entity", "reason"),
    [
        ("climate.daikin", "daikin_climate_unavailable"),
        ("climate.zone", "climate_zone_unavailable"),
        ("switch.zone", "climate_zone_unavailable"),
    ],
)
def test_discovery_requires_observed_hvac_feedback(assumed_entity, reason) -> None:
    states = {"climate.daikin": "heat", "climate.zone": "heat", "switch.zone": "on"}
    states[assumed_entity] = FakeState(states[assumed_entity], {"temperature": 21, "assumed_state": True})
    report = CapabilityDiscovery(
        FakeHass(states, set()),
        {CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: ["climate.zone", "switch.zone"]},
        {CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True},
    ).inspect().hvac
    assert not report.supported
    assert report.issues == [reason]


def test_discovery_reports_supported_controls() -> None:
    hass = FakeHass(
        {
            "switch.ev_start": "off",
            "switch.ev_stop": "on",
            "climate.daikin": "heat",
            "automation.climate": "on",
            "ai_task.extended_openai": "ready",
            "select.enphase_profile": FakeState(
                "AI Optimisation", {"options": list(ENPHASE_PROFILE_DEFAULTS.values())},
            ),
        },
        {("select", "select_option"), ("ai_task", "generate_data")},
    )
    report = CapabilityDiscovery(
        hass,
        {
            CONF_AI_TASK_ENTITY: "ai_task.extended_openai",
            CONF_EV_CHARGER: "switch.ev_start",

            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
            CONF_ENPHASE_PROFILE: "select.enphase_profile",
            CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
        },
    ).inspect()
    assert report.ev.supported is True
    assert report.hvac.supported is True
    assert report.enphase.supported is True
    assert report.ai.supported is True


@pytest.mark.parametrize("synchronized", [False, True])
def test_unusable_head_range_with_valid_scalar_blocks_only_synchronized_takeover(synchronized: bool) -> None:
    hass = FakeHass({
        "climate.main": FakeState("cool", {"temperature": 22, "target_temp_low": 20, "target_temp_high": "NaN"}),
        "climate.zone": FakeState("cool", {"temperature": 22}),
    }, set())
    entry_data = {CONF_DAIKIN_CLIMATE: "climate.main", CONF_CLIMATE_ZONES: ["climate.zone"]}
    report = CapabilityDiscovery(hass, entry_data, {
        CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: synchronized,
    }).inspect().hvac

    assert report.supported is not synchronized
    assert report.issues == (["main_climate_target_unavailable"] if synchronized else [])


def test_climate_target_discovery_is_options_aware_and_reports_entities() -> None:
    hass = FakeHass(
        {
            "climate.main": FakeState("heat", {"temperature": None}),
            "climate.zone": FakeState("heat", {"temperature": None}),
            "switch.zone": "on",
        },
        set(),
    )
    entry_data = {
        CONF_DAIKIN_CLIMATE: "climate.main",
        CONF_CLIMATE_ZONES: ["climate.zone", "switch.zone"],
    }

    disabled = CapabilityDiscovery(hass, entry_data, {}).inspect().hvac
    enabled = (
        CapabilityDiscovery(
            hass,
            entry_data,
            {CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True},
        )
        .inspect()
        .hvac
    )

    assert "main_climate_target_unavailable" in disabled.issues
    assert "climate_zone_target_unavailable" not in disabled.issues
    assert disabled.details["main_target_unavailable"] == ["climate.main"]
    assert disabled.details["zone_targets_unavailable"] == []
    assert "main_climate_target_unavailable" in enabled.issues
    assert "climate_zone_target_unavailable" in enabled.issues
    assert enabled.details["main_target_unavailable"] == ["climate.main"]
    assert enabled.details["zone_targets_unavailable"] == ["climate.zone"]

    hass.states.values["climate.main"] = FakeState("heat", {"temperature": 21})
    hass.states.values["climate.zone"] = FakeState("heat", {"target_temp_low": 19, "target_temp_high": 23})
    recovered = (
        CapabilityDiscovery(
            hass,
            entry_data,
            {CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True},
        )
        .inspect()
        .hvac
    )
    assert recovered.supported is True


def test_discovery_rejects_button_charger_controls() -> None:
    hass = FakeHass(
        {
            "button.ev_start": "unknown",
            "button.ev_stop": "unknown",
        },
        set(),
    )

    report = CapabilityDiscovery(
        hass,
        {
            CONF_EV_CHARGER: "button.ev_start",
        },
    ).inspect()

    assert report.ev.supported is False
    assert report.ev.issues == ["ev_start_control_unsupported", "ev_stop_control_unsupported"]


def test_discovery_treats_unknown_ai_task_as_available() -> None:
    hass = FakeHass(
        {"ai_task.local": "unknown"},
        {("ai_task", "generate_data")},
    )

    report = CapabilityDiscovery(
        hass,
        {CONF_AI_TASK_ENTITY: "ai_task.local"},
    ).inspect()

    assert report.ai.supported is True
    assert report.ai.issues == []
    assert report.ai.details["available"] is True
    assert report.ai.details["reason"] is None


def test_discovery_rejects_unavailable_ai_task() -> None:
    hass = FakeHass(
        {"ai_task.local": "unavailable"},
        {("ai_task", "generate_data")},
    )

    report = CapabilityDiscovery(
        hass,
        {CONF_AI_TASK_ENTITY: "ai_task.local"},
    ).inspect()

    assert report.ai.supported is False
    assert report.ai.issues == ["ai_task_entity_unavailable"]
    assert report.ai.details["available"] is False
    assert report.ai.details["reason"] == "ai_task_entity_unavailable"


def test_state_missing_fails_closed_without_state_registry() -> None:
    assert _state_missing(object(), "climate.home") is True


def test_discovery_rejects_legacy_single_button_without_stop_control() -> None:
    hass = FakeHass({"button.ev_control": "unknown"}, set())

    report = CapabilityDiscovery(
        hass,
        {CONF_EV_SMART_CHARGING: "button.ev_control"},
    ).inspect()

    assert report.ev.supported is False
    assert report.ev.issues == ["ev_start_control_unsupported", "ev_stop_control_unsupported"]
    assert report.ev.details["start_control"] == "button.ev_control"
    assert report.ev.details["stop_control"] == "button.ev_control"
    assert report.ev.details["persistent_control"] == {
        "entity_id": "button.ev_control",
        "available": True,
        "stateful": False,
    }


def test_discovery_reports_missing_climate_automation() -> None:
    hass = FakeHass({"climate.daikin": "heat"}, set())
    report = CapabilityDiscovery(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    ).inspect()
    assert report.hvac.supported is False
    assert "climate_automation_unavailable" in report.hvac.issues


def test_discovery_reports_missing_climate_zone() -> None:
    hass = FakeHass({"climate.daikin": "heat"}, set())
    report = CapabilityDiscovery(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["switch.living_zone"],
        },
    ).inspect()

    assert report.hvac.supported is False
    assert report.hvac.issues == ["climate_zone_unavailable"]
    assert report.hvac.details["unavailable_zones"] == ["switch.living_zone"]


def test_discovery_reports_missing_manual_override_helper() -> None:
    hass = FakeHass({"climate.daikin": "heat"}, set())
    report = CapabilityDiscovery(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_MANUAL_OVERRIDE: "input_boolean.hvac_override",
        },
    ).inspect()

    assert report.hvac.supported is False
    assert report.hvac.issues == ["climate_manual_override_unavailable"]
    assert report.hvac.details["manual_override_entity"] == (
        "input_boolean.hvac_override"
    )


def test_discovery_requires_available_scheduler_guard_pair() -> None:
    incomplete = CapabilityDiscovery(
        FakeHass(
            {
                "climate.daikin": "heat",
                "input_boolean.scheduler_change": "off",
            },
            set(),
        ),
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
        },
    ).inspect()
    unavailable = CapabilityDiscovery(
        FakeHass(
            {
                "climate.daikin": "heat",
                "input_boolean.scheduler_change": "off",
            },
            set(),
        ),
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
            CONF_CLIMATE_SCHEDULER_GUARD_TIMER: "timer.scheduler_guard",
        },
    ).inspect()
    available = CapabilityDiscovery(
        FakeHass(
            {
                "climate.daikin": "heat",
                "input_boolean.scheduler_change": "off",
                "timer.scheduler_guard": "idle",
            },
            set(),
        ),
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
            CONF_CLIMATE_SCHEDULER_GUARD_TIMER: "timer.scheduler_guard",
        },
    ).inspect()

    assert incomplete.hvac.issues == ["climate_scheduler_guard_incomplete"]
    assert unavailable.hvac.issues == ["climate_scheduler_guard_unavailable"]
    assert available.hvac.supported is True
    assert available.hvac.details["scheduler_guard_timer_entity"] == (
        "timer.scheduler_guard"
    )


def test_discovery_honors_configured_enphase_profile_control_service() -> None:
    hass = FakeHass(
        {"sensor.enphase_profile": "AI Optimisation"},
        {("custom_enphase", "set_profile")},
    )

    report = CapabilityDiscovery(
        hass,
        {
            CONF_ENPHASE_PROFILE: "sensor.enphase_profile",
            CONF_ENPHASE_PROFILE_CONTROL_SERVICE: "custom_enphase.set_profile",
            CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
        },
    ).inspect()

    assert report.enphase.supported is True
    assert report.enphase.details["control_service"] == "custom_enphase.set_profile"

    unavailable = CapabilityDiscovery(
        FakeHass({"sensor.enphase_profile": "AI Optimisation"}, set()),
        {
            CONF_ENPHASE_PROFILE: "sensor.enphase_profile",
            CONF_ENPHASE_PROFILE_CONTROL_SERVICE: "custom_enphase.set_profile",
            CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
        },
    ).inspect()
    assert unavailable.enphase.issues == ["enphase_profile_control_unavailable"]


@pytest.mark.parametrize(
    ("backup", "offered", "issues"),
    [
        ("Full Backup", ("AI Optimisation", "Self-Consumption", "Full Backup"), []),
        ("Self-Consumption", ["AI Optimisation", "Self-Consumption"], ["enphase_profile_roles_invalid"]),
        ("Full Backup", ["AI Optimisation", "Self-Consumption"], ["enphase_profile_roles_invalid"]),
        ("Full Backup", "unexpected attributes", ["enphase_profile_roles_invalid"]),
        ("Full Backup", None, ["enphase_profile_roles_invalid"]),
        ("", ["AI Optimisation", "Self-Consumption", "Full Backup"], []),
    ],
)
def test_discovery_requires_distinct_offered_enphase_roles(backup, offered, issues):
    entity = "select.enphase_profile"
    hass = FakeHass({entity: FakeState("AI Optimisation", {"options": offered})}, {("select", "select_option")})
    report = CapabilityDiscovery(hass, {
        CONF_ENPHASE_PROFILE: entity,
        CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
        CONF_ENPHASE_SELF_CONSUMPTION_PROFILE: "Self-Consumption",
        CONF_ENPHASE_FULL_BACKUP_PROFILE: backup,
    }).inspect()
    assert report.enphase.issues == issues
    assert report.enphase.supported is (not issues)


def test_discovery_rejects_a_native_profile_without_a_restorable_baseline():
    entity = "select.enphase_profile"
    offered = list(ENPHASE_PROFILE_DEFAULTS.values())
    hass = FakeHass({entity: FakeState("Retired profile", {"options": offered})}, {("select", "select_option")})
    report = CapabilityDiscovery(hass, {
        CONF_ENPHASE_PROFILE: entity, CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
    }).inspect()
    assert report.enphase.issues == ["enphase_profile_roles_invalid"]


def test_discovery_reports_missing_and_invalid_surfaces() -> None:
    hass = FakeHass(
        {
            "switch.ev_start": "unavailable",
            "input_number.target": "80",
        },
        set(),
    )
    report = CapabilityDiscovery(
        hass,
        {
            CONF_EV_CHARGER: "switch.ev_start",
            CONF_EV_SMART_CHARGING_TARGET_SOC: "input_number.target",
            CONF_EV_SMART_CHARGING_READY_BY: "input_text.ready_by",
            CONF_DAIKIN_CLIMATE: "climate.missing",
            CONF_ENPHASE_PROFILE: "sensor.profile",
            CONF_AI_TASK_ENTITY: "ai_task.missing",
        },
    ).inspect()

    assert report.ev.supported is False
    assert "ev_start_control_unavailable" in report.ev.issues
    assert "ev_stop_control_unavailable" in report.ev.issues
    assert report.ev.details[CONF_EV_SMART_CHARGING_TARGET_SOC]["available"] is True
    assert report.ev.details[CONF_EV_SMART_CHARGING_READY_BY]["available"] is False
    assert report.hvac.issues == ["daikin_climate_unavailable"]
    assert "enphase_profile_control_not_configured" in report.enphase.issues
    assert "enphase_ai_profile_not_configured" in report.enphase.issues
    assert report.ai.issues == ["ai_service_unavailable", "ai_task_entity_unavailable"]
    assert report.for_asset(ActionAsset.EV) is report.ev
    assert report.as_dict()["ev"]["supported"] is False


def test_discovery_requires_ai_task_entity_for_ai_task_service() -> None:
    hass = FakeHass({}, {("ai_task", "generate_data")})

    report = CapabilityDiscovery(hass, {CONF_AI_ADVISOR_SERVICE: "ai_task.generate_data"}).inspect()

    assert report.ai.supported is False
    assert report.ai.issues == ["ai_task_entity_not_configured"]


def test_discovery_low_level_service_and_profile_helpers() -> None:
    no_has_service = type("Hass", (), {"services": object(), "states": FakeStates({})})()

    assert _service_evidence(no_has_service, None, "test").issues == ["test_not_configured"]
    assert _service_evidence(no_has_service, "bad", "test").issues == ["test_invalid"]
    assert _service_evidence(no_has_service, "domain.service", "test").supported is True
    assert _profile_control_service(None) is None
    assert _profile_control_service("sensor.profile") is None


def test_off_zone_without_target_defers_only_zone_synchronisation() -> None:
    hass = FakeHass(
        {
            "climate.main": FakeState("off", {"temperature": 19}),
            "climate.zone": FakeState("off", {"temperature": None}),
        },
        set(),
    )
    discovery = CapabilityDiscovery(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.main",
            CONF_CLIMATE_ZONES: ["climate.zone"],
        },
        {CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True},
    )
    report = discovery.inspect().hvac
    assert report.supported
    assert report.details["zone_targets_deferred"] == ["climate.zone"]
    assert report.details["zone_targets_unavailable"] == []
    hass.states.values["climate.zone"] = FakeState("heat", {"temperature": None})
    assert "climate_zone_target_unavailable" in discovery.inspect().hvac.issues
    hass.states.values["climate.zone"] = FakeState("heat", {"temperature": 20})
    assert discovery.inspect().hvac.details["zone_targets_deferred"] == []


def test_synchronized_live_check_distinguishes_off_from_missing_active_targets() -> None:
    head, zone, switch = "climate.main", "climate.zone", "switch.zone"
    hass = FakeHass({head: FakeState("off"), zone: FakeState("off"), switch: "unavailable"}, set())
    discovery = CapabilityDiscovery(
        hass, {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone, switch]},
        {CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True},
    )

    # An Off start may have captured the head target from native mode memory.
    assert discovery.synchronized_takeover_issues() == ["climate_zone_unavailable"]
    hass.states.values[zone] = FakeState("heat")
    assert discovery.synchronized_takeover_issues() == [
        "climate_zone_unavailable", "climate_zone_target_unavailable",
    ]


@pytest.mark.parametrize(
    ("other_state", "other_registration", "fault"),
    [
        (FakeState("dry", {"zone_id": 1}), None, "climate_zone_target_unavailable"),
        (FakeState("dry", {"zone_id": 1}), {"platform": "other"}, "climate_zone_target_unavailable"),
        (FakeState("dry", {"zone_id": 1}), {"config_entry_id": "other"}, "climate_zone_target_unavailable"),
        (FakeState("dry", {"zone_id": 1}), {"device_id": "other"}, "climate_zone_target_unavailable"),
        (FakeState("dry", {"zone_id": 1, "temperature": "NaN"}), {}, "climate_zone_target_unavailable"),
        (FakeState("dry", {"zone_id": 1, "temperature": False}), {}, "climate_zone_target_unavailable"),
        pytest.param(
            FakeState("dry", {"zone_id": 1, "temperature": 10**400}),
            {},
            "climate_zone_target_unavailable",
            id="oversized-setpoint",
        ),
        (
            FakeState("dry", {"zone_id": 1, "target_temp_low": 26, "target_temp_high": 18}),
            {},
            "climate_zone_target_unavailable",
        ),
        (
            FakeState("dry", {"zone_id": 1, "temperature": 22, "target_temp_low": 20, "target_temp_high": "NaN"}),
            {},
            "climate_zone_target_unavailable",
        ),
        (FakeState("dry", {}), {}, "climate_zone_target_unavailable"),
        (FakeState("cool", {"zone_id": 1}), {}, "climate_zone_target_unavailable"),
        (FakeState("unavailable"), {}, "climate_zone_unavailable"),
    ],
)
def test_dry_zone_target_classification_preserves_other_faults(
    monkeypatch: pytest.MonkeyPatch,
    other_state: FakeState,
    other_registration: dict[str, str] | None,
    fault: str,
) -> None:
    registration = {"platform": "daikin", "config_entry_id": "daikin", "device_id": "airbase"}
    registry = {
        "climate.head": SimpleNamespace(**registration),
        "climate.zone": SimpleNamespace(**registration),
        "climate.other": (
            None if other_registration is None else SimpleNamespace(**(registration | other_registration))
        ),
    }
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    hass = FakeHass(
        {
            "climate.head": FakeState("dry", {"temperature": 17}),
            "climate.zone": FakeState("dry", {"zone_id": 0}),
            "climate.other": other_state,
            "switch.zone": "on",
        },
        set(),
    )
    entry_data = {
        CONF_DAIKIN_CLIMATE: "climate.head",
        CONF_CLIMATE_ZONES: ["climate.zone", "climate.other", "switch.zone"],
    }
    options = {CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}
    report = CapabilityDiscovery(hass, entry_data, options).inspect().hvac

    assert not report.supported
    assert set(report.issues) == {HVAC_DRY_ZONE_TARGETS_ABSENT, fault}
    assert report.details["zone_targets_absent_in_dry_mode"] == ["climate.zone"]
    fault_detail = "unavailable_zones" if fault == "climate_zone_unavailable" else "zone_targets_unavailable"
    assert report.details[fault_detail] == ["climate.other"]
    disabled = CapabilityDiscovery(
        hass, entry_data, {CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: False},
    ).inspect().hvac
    assert disabled.details["zone_targets_absent_in_dry_mode"] == []
    assert disabled.issues == (["climate_zone_unavailable"] if fault == "climate_zone_unavailable" else [])

    hass.states.values["climate.head"] = FakeState("cool", {"temperature": 17})
    different_head_mode = CapabilityDiscovery(hass, entry_data, options).inspect().hvac
    assert different_head_mode.details["zone_targets_absent_in_dry_mode"] == []
    assert "climate.zone" in different_head_mode.details["zone_targets_unavailable"]


@pytest.mark.parametrize("synchronize", [False, True])
@pytest.mark.parametrize("target", [2**64, 10**400], ids=["storage_overflow", "float_overflow"])
def test_oversized_head_target_preserves_dry_input_reporting(
    monkeypatch: pytest.MonkeyPatch, synchronize: bool, target: int,
) -> None:
    head, zone = "climate.head", "climate.zone"
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    hass = FakeHass({
        head: FakeState("dry", {"temperature": target}),
        zone: FakeState("dry", {"zone_id": 0}),
        "switch.ev": "off",
    }, set())
    entry_data = {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone], CONF_EV_CHARGER: "switch.ev"}
    options = {**DEFAULT_OPTIONS, CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: synchronize}

    report = CapabilityDiscovery(hass, entry_data, options).inspect()
    context = InputManager(hass, entry_data, options).build_context()

    expected = ["main_climate_target_unavailable"]
    if synchronize:
        expected.append(HVAC_DRY_ZONE_TARGETS_ABSENT)
    assert report.hvac.issues == expected
    assert report.hvac.details["main_target_unavailable"] == [head]
    assert report.hvac.details["zone_targets_absent_in_dry_mode"] == ([zone] if synchronize else [])
    assert report.ev.supported
    assert context.current_hvac_mode == "dry"
    assert context.climate_inputs["target"] is None


def test_dry_mode_never_classifies_the_head_as_a_zone() -> None:
    head = "climate.head"
    hass = FakeHass({head: FakeState("dry", {"zone_id": 0})}, set())
    report = CapabilityDiscovery(
        hass,
        {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [head]},
        {CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True},
    ).inspect().hvac

    assert report.issues == ["main_climate_target_unavailable", "climate_zone_target_unavailable"]
    assert report.details["zone_targets_absent_in_dry_mode"] == []
