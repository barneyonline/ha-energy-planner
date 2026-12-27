"""Tests for Enphase profile adapter."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from custom_components.ha_energy_planner.const import (
    CONF_ENPHASE_AI_PROFILE,
    CONF_ENPHASE_PROFILE,
    CONF_ENPHASE_PROFILE_CONTROL_SERVICE,
    ENPHASE_PROFILE_DEFAULTS,
)
from custom_components.ha_energy_planner.enphase_adapter import EnphaseProfileAdapter, _profile_control_service
from custom_components.ha_energy_planner.models import ActionAsset, ActionKind, PlanAction

PROFILE_OPTIONS = [*ENPHASE_PROFILE_DEFAULTS.values(), "Custom Baseline", "Savings"]


@dataclass(slots=True)
class FakeState:
    """Minimal HA state."""

    state: str
    attributes: dict[str, Any] = field(default_factory=dict)


class FakeStates:
    """Minimal HA state registry."""

    def __init__(self, values: dict[str, str]) -> None:
        self.values = values
        self.attributes: dict[str, dict[str, Any]] = {}

    def get(self, entity_id: str) -> FakeState | None:
        value = self.values.get(entity_id)
        if value is None:
            return None
        default = {"options": PROFILE_OPTIONS} if entity_id.startswith(("select.", "input_select.")) else {}
        return FakeState(value, self.attributes.get(entity_id, default))


class FakeServices:
    """Minimal HA service bus."""

    def __init__(self, states: FakeStates, *, confirm_change: bool = True, fail: bool = False) -> None:
        self.states = states
        self.confirm_change = confirm_change
        self.fail = fail
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def async_call(self, domain: str, service: str, data: dict[str, Any], blocking: bool = False) -> None:
        self.calls.append((domain, service, data))
        if self.fail:
            raise RuntimeError("service failed")
        if self.confirm_change and "option" in data:
            self.states.values[data["entity_id"]] = str(data["option"])


class FakeHass:
    """Minimal HA object."""

    def __init__(self, values: dict[str, str], *, confirm_change: bool = True, fail: bool = False) -> None:
        self.states = FakeStates(values)
        self.services = FakeServices(self.states, confirm_change=confirm_change, fail=fail)


def _action(kind: ActionKind, desired_state: dict[str, Any] | None = None) -> PlanAction:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    return PlanAction(
        action_id=kind,
        plan_id="plan-1",
        execute_not_before=now,
        execute_not_after=now + timedelta(minutes=5),
        asset=ActionAsset.ENPHASE,
        kind=kind,
        desired_state=desired_state or {},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=1.0,
        confidence=1.0,
    )


def _entry_data() -> dict[str, str]:
    return {
        CONF_ENPHASE_PROFILE: "select.enphase_profile",
        CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
    }


def test_enphase_profile_change_requires_observed_confirmation() -> None:
    hass = FakeHass({"select.enphase_profile": "AI Optimisation"})
    adapter = EnphaseProfileAdapter(hass, _entry_data())
    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"})))
    assert result.applied is True
    assert result.reason == "enphase_profile_applied"
    assert result.saved_profile == "AI Optimisation"
    assert result.changed_profile_at is True
    assert hass.services.calls == [
        ("select", "select_option", {"entity_id": "select.enphase_profile", "option": "Full Backup"}),
    ]


@pytest.mark.parametrize("failure", ["operator_changed_profile", "target_became_unavailable"])
def test_enphase_guards_the_command_after_capturing_baseline(failure) -> None:
    entity = "select.enphase_profile"
    baseline = "AI Optimisation"
    hass = FakeHass({entity: baseline})
    adapter = EnphaseProfileAdapter(hass, _entry_data())
    read = hass.states.get

    async def persist_original(profile: str, desired: str) -> None:
        assert profile == baseline
        assert desired == "Full Backup"
        if failure == "operator_changed_profile":
            hass.states.values[entity] = "Self Consumption"
        else:
            # The adapter's first post-save read sees the old state. The
            # availability check at the service boundary then sees the outage.
            def read_then_remove(entity_id):
                state = read(entity_id)
                hass.states.values.pop(entity_id, None)
                return state

            hass.states.get = read_then_remove

    adapter.before_dispatch = persist_original
    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"})))
    assert result.reason == (
        "external_enphase_profile_conflict" if failure == "operator_changed_profile"
        else "enphase_profile_entity_unavailable"
    )
    assert result.saved_profile == baseline
    assert not result.applied
    assert not result.command_sent
    assert not hass.services.calls


@pytest.mark.parametrize(("removed", "reason"), [
    ("Full Backup", "enphase_profile_no_longer_offered"),
    ("Self-Consumption", "enphase_profile_roles_invalid"),
    ("Manual", "enphase_profile_roles_invalid"),
    (None, "enphase_profile_no_longer_offered"),
])
def test_enphase_rechecks_advertised_options_after_persisting_baseline(removed, reason):
    entity = "select.enphase_profile"
    hass = FakeHass({entity: "Manual"})
    options = ["Manual", "AI Optimisation", "Full Backup", "Self-Consumption"]
    hass.states.attributes[entity] = {"options": options}
    adapter = EnphaseProfileAdapter(hass, _entry_data())

    async def persist_original(profile, desired):
        assert profile == "Manual"
        assert desired == "Full Backup"
        hass.states.attributes[entity] = (
            {} if removed is None else {"options": [option for option in options if option != removed]}
        )

    adapter.before_dispatch = persist_original
    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"})))
    assert result.reason == reason
    assert not result.command_sent
    assert not hass.services.calls


def test_enphase_legacy_service_cannot_write_when_previously_advertised_options_disappear():
    entity = "sensor.enphase_profile"
    hass = FakeHass({entity: "AI Optimisation"})
    hass.states.attributes[entity] = {"options": PROFILE_OPTIONS}
    adapter = EnphaseProfileAdapter(hass, {
        **_entry_data(), CONF_ENPHASE_PROFILE: entity, CONF_ENPHASE_PROFILE_CONTROL_SERVICE: "custom.set_profile",
    })

    async def clear_options(_profile, _desired):
        hass.states.attributes[entity] = {}

    adapter.before_dispatch = clear_options
    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"})))
    assert result.reason == "enphase_profile_no_longer_offered"
    assert not hass.services.calls


def test_enphase_requires_the_first_owned_baseline_to_remain_available():
    entity = "select.enphase_profile"
    hass = FakeHass({entity: "Self-Consumption"})
    hass.states.attributes[entity] = {"options": ["AI Optimisation", "Self-Consumption", "Full Backup"]}
    adapter = EnphaseProfileAdapter(hass, _entry_data())
    result = asyncio.run(adapter.async_execute(
        _action(ActionKind.SET_PROFILE, {"profile": "Full Backup"}), owned_baseline="Manual",
    ))
    assert result.reason == "enphase_profile_roles_invalid"
    assert not hass.services.calls


@pytest.mark.parametrize("offered_after", [{"options": ["Full Backup"]}, {}, None])
def test_enphase_does_not_retry_a_baseline_no_longer_offered(offered_after):
    entity = "select.enphase_profile"
    hass = FakeHass({entity: "AI Optimisation"}, confirm_change=False)
    hass.states.attributes[entity] = {"options": ["AI Optimisation", "Full Backup", "Self-Consumption"]}
    call = hass.services.async_call

    async def remove_baseline(*args, **kwargs):
        await call(*args, **kwargs)
        if offered_after is None:
            hass.states.values.pop(entity)
        else:
            hass.states.attributes[entity] = offered_after

    hass.services.async_call = remove_baseline
    adapter = EnphaseProfileAdapter(hass, _entry_data(), confirmation_interval_seconds=0)
    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"})))
    assert result.reason == "enphase_profile_not_confirmed_rollback_failed"
    assert result.saved_profile == "AI Optimisation"
    assert len(hass.services.calls) == 1


def test_enphase_does_not_report_no_op_success_without_native_option_evidence():
    entity = "select.enphase_profile"
    hass = FakeHass({entity: "Full Backup"})
    hass.states.attributes[entity] = {}
    result = asyncio.run(EnphaseProfileAdapter(hass, _entry_data()).async_restore_profile("Full Backup"))
    assert result.reason == "enphase_profile_no_longer_offered"
    assert not result.applied
    assert not hass.services.calls


def test_enphase_requires_native_profiles_before_scheduled_restore():
    entity = "select.enphase_profile"
    hass = FakeHass({entity: "Full Backup"})
    adapter = EnphaseProfileAdapter(hass, _entry_data())

    async def change_options(_baseline, desired):
        assert desired == "AI Optimisation"
        hass.states.attributes[entity] = {"options": ["Full Backup", "AI Optimisation"]}

    adapter.before_dispatch = change_options
    result = asyncio.run(adapter.async_execute(_action(ActionKind.RESTORE_AI)))
    assert result.reason == "enphase_profile_roles_invalid"
    assert not hass.services.calls


def test_enphase_profile_change_honors_legacy_configured_service() -> None:
    hass = FakeHass({"input_select.enphase_profile": "AI Optimisation"})
    adapter = EnphaseProfileAdapter(
        hass,
        {
            CONF_ENPHASE_PROFILE: "input_select.enphase_profile",
            CONF_ENPHASE_PROFILE_CONTROL_SERVICE: "input_select.select_option",
            CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
        },
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"})))

    assert result.applied is True
    assert hass.services.calls == [
        ("input_select", "select_option", {"entity_id": "input_select.enphase_profile", "option": "Full Backup"}),
    ]


def test_enphase_profile_change_infers_input_select_service() -> None:
    hass = FakeHass({"input_select.enphase_profile": "AI Optimisation"})
    adapter = EnphaseProfileAdapter(
        hass,
        {
            CONF_ENPHASE_PROFILE: "input_select.enphase_profile",
            CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
        },
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"})))

    assert result.applied is True
    assert hass.services.calls == [
        ("input_select", "select_option", {"entity_id": "input_select.enphase_profile", "option": "Full Backup"}),
    ]


def test_enphase_restore_profile_uses_saved_profile_instead_of_ai_default() -> None:
    hass = FakeHass({"select.enphase_profile": "Full Backup"})
    hass.states.attributes["select.enphase_profile"] = {"options": ["Full Backup", "Self-Consumption"]}
    adapter = EnphaseProfileAdapter(hass, _entry_data())

    result = asyncio.run(adapter.async_restore_profile("Self-Consumption"))

    assert result.applied is True
    assert result.saved_profile == "Full Backup"
    assert hass.states.values["select.enphase_profile"] == "Self-Consumption"


def test_enphase_profile_change_fails_when_not_confirmed() -> None:
    hass = FakeHass({"select.enphase_profile": "AI Optimisation"}, confirm_change=False)
    adapter = EnphaseProfileAdapter(hass, _entry_data(), confirmation_interval_seconds=0)
    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"})))
    assert result.applied is False
    assert result.reason == "enphase_profile_not_confirmed_rollback_failed"
    assert result.command_sent is True
    assert result.rollback_succeeded is False
    assert hass.services.calls[-1][2]["option"] == "AI Optimisation"


@pytest.mark.parametrize("loses_choice_during", ["requested", "rollback"])
def test_enphase_confirmation_requires_the_observed_profile_to_remain_offered(loses_choice_during):
    entity = "select.enphase_profile"
    hass = FakeHass({entity: "AI Optimisation"}, confirm_change=loses_choice_during == "requested")
    call = hass.services.async_call

    async def update_options(*args, **kwargs):
        await call(*args, **kwargs)
        requested = len(hass.services.calls) == 1
        if requested == (loses_choice_during == "requested"):
            removed = "Full Backup" if requested else "AI Optimisation"
            hass.states.attributes[entity] = {"options": [option for option in PROFILE_OPTIONS if option != removed]}

    hass.services.async_call = update_options
    adapter = EnphaseProfileAdapter(hass, _entry_data(), confirmation_interval_seconds=0)
    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"})))
    assert not result.applied
    assert [values["option"] for _, _, values in hass.services.calls] == ["Full Backup", "AI Optimisation"]
    assert result.rollback_succeeded is (loses_choice_during == "requested")


def test_enphase_cannot_confirm_acquisition_after_the_saved_baseline_disappears():
    entity = "select.enphase_profile"
    hass = FakeHass({entity: "Custom Baseline"})
    call = hass.services.async_call

    async def remove_baseline(*args, **kwargs):
        await call(*args, **kwargs)
        hass.states.attributes[entity] = {"options": list(ENPHASE_PROFILE_DEFAULTS.values())}

    hass.services.async_call = remove_baseline
    adapter = EnphaseProfileAdapter(hass, _entry_data(), confirmation_interval_seconds=0)
    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"})))
    assert not result.applied
    assert result.command_sent
    assert result.saved_profile == "Custom Baseline"
    assert result.reason == "enphase_profile_not_confirmed_rollback_failed"
    assert len(hass.services.calls) == 1


def test_enphase_profile_change_accepts_delayed_state_confirmation() -> None:
    hass = FakeHass({"select.enphase_profile": "AI Optimisation"}, confirm_change=False)
    original_get = hass.states.get
    reads = 0

    def delayed_get(entity_id: str) -> FakeState | None:
        nonlocal reads
        reads += 1
        if reads >= 4:
            hass.states.values[entity_id] = "Full Backup"
        return original_get(entity_id)

    hass.states.get = delayed_get
    adapter = EnphaseProfileAdapter(
        hass,
        _entry_data(),
        confirmation_attempts=3,
        confirmation_interval_seconds=0,
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"})))

    assert result.applied is True
    assert result.reason == "enphase_profile_applied"
    assert result.command_sent is True
    assert len(hass.services.calls) == 1


def test_enphase_profile_change_retains_uncertainty_when_rollback_fails() -> None:
    hass = FakeHass({"select.enphase_profile": "AI Optimisation"}, confirm_change=False)
    original_call = hass.services.async_call
    call_count = 0

    async def fail_rollback(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("rollback failed")
        await original_call(domain, service, data, blocking)

    hass.services.async_call = fail_rollback
    adapter = EnphaseProfileAdapter(hass, _entry_data(), confirmation_interval_seconds=0)

    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"})))

    assert result.applied is False
    assert result.reason == "enphase_profile_not_confirmed_rollback_failed"
    assert result.command_sent is True
    assert result.rollback_succeeded is False
    assert result.saved_profile == "AI Optimisation"
    assert result.post_state[CONF_ENPHASE_PROFILE] == "AI Optimisation"


def test_enphase_rollback_rejects_missing_profile_or_invalid_service() -> None:
    adapter = EnphaseProfileAdapter(
        FakeHass({"select.enphase_profile": "AI Optimisation"}),
        _entry_data(),
        confirmation_interval_seconds=0,
    )

    assert asyncio.run(adapter._async_rollback_profile("select.enphase_profile", "select.select_option", None)) is False
    assert asyncio.run(adapter._async_rollback_profile("select.enphase_profile", "invalid", "AI Optimisation")) is False


def test_enphase_profile_change_fails_closed_when_service_fails() -> None:
    hass = FakeHass({"select.enphase_profile": "AI Optimisation"}, fail=True)
    adapter = EnphaseProfileAdapter(hass, _entry_data())

    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"})))

    assert result.applied is False
    assert result.reason == "enphase_profile_service_failed"
    assert result.command_sent is True
    assert result.rollback_succeeded is False
    assert result.post_state[CONF_ENPHASE_PROFILE] == "AI Optimisation"
    assert hass.services.calls == [
        ("select", "select_option", {"entity_id": "select.enphase_profile", "option": "Full Backup"}),
        ("select", "select_option", {"entity_id": "select.enphase_profile", "option": "AI Optimisation"}),
    ]


def test_enphase_profile_service_exception_rolls_back_a_mutated_profile() -> None:
    class ApplyThenRaiseServices(FakeServices):
        async def async_call(
            self,
            domain: str,
            service: str,
            data: dict[str, Any],
            blocking: bool = False,
        ) -> None:
            self.calls.append((domain, service, data))
            self.states.values[data["entity_id"]] = str(data["option"])
            if len(self.calls) == 1:
                raise RuntimeError("service failed after applying profile")

    hass = FakeHass({"select.enphase_profile": "AI Optimisation"})
    hass.services = ApplyThenRaiseServices(hass.states)
    adapter = EnphaseProfileAdapter(hass, _entry_data())

    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"})))

    assert result.applied is False
    assert result.reason == "enphase_profile_service_failed"
    assert result.command_sent is True
    assert result.rollback_succeeded is True
    assert result.post_state[CONF_ENPHASE_PROFILE] == "AI Optimisation"
    assert hass.services.calls == [
        ("select", "select_option", {"entity_id": "select.enphase_profile", "option": "Full Backup"}),
        ("select", "select_option", {"entity_id": "select.enphase_profile", "option": "AI Optimisation"}),
    ]


def test_enphase_restore_ai_uses_configured_ai_profile() -> None:
    hass = FakeHass({"select.enphase_profile": "Full Backup"})
    adapter = EnphaseProfileAdapter(hass, _entry_data())
    result = asyncio.run(adapter.async_execute(_action(ActionKind.RESTORE_AI)))
    assert result.applied is True
    assert result.reason == "enphase_profile_applied"
    assert hass.services.calls == [
        ("select", "select_option", {"entity_id": "select.enphase_profile", "option": "AI Optimisation"}),
    ]


def test_enphase_rejects_missing_profile_and_unsupported_action() -> None:
    adapter = EnphaseProfileAdapter(FakeHass({"select.enphase_profile": "AI Optimisation"}), _entry_data())
    missing = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE)))
    unsupported = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START)))

    assert missing.reason == "enphase_profile_missing"
    assert unsupported.reason == "unsupported_enphase_action"


def test_enphase_restore_requires_configured_ai_profile() -> None:
    for mapping in ({}, {CONF_ENPHASE_PROFILE: "select.enphase_profile"}):
        hass = FakeHass({"select.enphase_profile": "Full Backup"})
        adapter = EnphaseProfileAdapter(hass, mapping)

        result = asyncio.run(adapter.async_restore_ai())

        assert result.applied is False
        assert result.reason == "enphase_ai_profile_not_configured"
        assert hass.services.calls == []
        assert hass.states.values["select.enphase_profile"] == "Full Backup"


def test_enphase_profile_requires_available_entity_and_control_service() -> None:
    unavailable = asyncio.run(
        EnphaseProfileAdapter(
            FakeHass({"select.enphase_profile": "unavailable"}),
            _entry_data(),
        ).async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"}))
    )
    missing_control = asyncio.run(
        EnphaseProfileAdapter(
            FakeHass({"sensor.enphase_profile": "AI Optimisation"}),
            {CONF_ENPHASE_PROFILE: "sensor.enphase_profile", CONF_ENPHASE_AI_PROFILE: "AI Optimisation"},
        ).async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"}))
    )
    invalid_control = asyncio.run(
        EnphaseProfileAdapter(
            FakeHass({"select.enphase_profile": "AI Optimisation"}),
            {
                CONF_ENPHASE_PROFILE: "select.enphase_profile",
                CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
                CONF_ENPHASE_PROFILE_CONTROL_SERVICE: "select_option",
            },
        ).async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"}))
    )

    assert unavailable.reason == "enphase_profile_entity_unavailable"
    assert missing_control.reason == "enphase_profile_control_not_configured"
    assert invalid_control.reason == "enphase_profile_control_invalid"


def test_enphase_profile_change_skips_when_already_selected_and_helper_fallbacks() -> None:
    adapter = EnphaseProfileAdapter(FakeHass({"select.enphase_profile": "AI Optimisation"}), _entry_data())

    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE, {"profile": "AI Optimisation"})))

    assert result.applied is True
    assert result.reason == "already_in_desired_profile"
    assert result.changed_profile_at is False
    assert _profile_control_service({}, None) is None
    assert _profile_control_service({}, "sensor.enphase") is None


class TransactionStore:
    """Durable fake records the exact ownership visible before dispatch."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {"ownership": {"unrelated": "preserved"}}
        self.durable: dict[str, Any] = {}
        self.fail_flush = False

    async def async_save_ownership(self, ownership: dict[str, Any]) -> None:
        self.data["ownership"] = dict(ownership)

    async def async_flush(self) -> None:
        if self.fail_flush:
            raise OSError("storage failed")
        self.durable = dict(self.data["ownership"])


def test_enphase_transaction_preserves_original_baseline_and_unowned_noop() -> None:
    from custom_components.ha_energy_planner.enphase_control import EnphaseControlTransaction

    async def run() -> None:
        store = TransactionStore()
        hass = FakeHass({"select.enphase_profile": "Custom Baseline"})
        adapter = EnphaseProfileAdapter(hass, _entry_data())
        now = datetime.now(UTC)
        noop = await EnphaseControlTransaction(store, adapter, now).async_execute(
            _action(ActionKind.SET_PROFILE, {"profile": "Custom Baseline"})
        )
        assert not noop.command_sent
        assert store.data["ownership"] == {"unrelated": "preserved"}
        for profile in ["Full Backup", "Full Backup", "Self Consumption"]:
            await EnphaseControlTransaction(store, adapter, now).async_execute(
                _action(ActionKind.SET_PROFILE, {"profile": profile})
            )
            assert store.data["ownership"]["enphase_profile"] == "Custom Baseline"
        assert store.durable["enphase_profile"] == "Custom Baseline"
        await EnphaseControlTransaction(store, adapter, now).async_execute(_action(ActionKind.RESTORE_AI))
        assert store.data["ownership"] == {"unrelated": "preserved"}
        assert hass.states.values["select.enphase_profile"] == "AI Optimisation"

    asyncio.run(run())


def test_enphase_transaction_cancellation_retains_durable_restore_evidence() -> None:
    import pytest

    from custom_components.ha_energy_planner.enphase_control import EnphaseControlTransaction

    async def run() -> None:
        for accept in [False, True]:
            store = TransactionStore()
            hass = FakeHass({"select.enphase_profile": "Custom Baseline"})
            original = hass.services.async_call

            async def cancelled(
                domain: str,
                service: str,
                data: dict[str, Any],
                blocking: bool = False,
                store: Any = store,
                accept: bool = accept,
                original: Any = original,
            ) -> None:
                assert store.durable["enphase_profile"] == "Custom Baseline"
                if accept:
                    await original(domain, service, data, blocking)
                raise asyncio.CancelledError

            hass.services.async_call = cancelled
            with pytest.raises(asyncio.CancelledError):
                await EnphaseControlTransaction(
                    store, EnphaseProfileAdapter(hass, _entry_data()), datetime.now(UTC)
                ).async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"}))
            assert store.data["ownership"]["enphase_profile"] == "Custom Baseline"
            hass.services.async_call = original
            result = await EnphaseProfileAdapter(hass, _entry_data()).async_restore_profile(
                store.durable["enphase_profile"]
            )
            assert result.applied
            assert hass.states.values["select.enphase_profile"] == "Custom Baseline"

    asyncio.run(run())


def test_enphase_transaction_storage_failure_prevents_all_commands() -> None:
    import pytest

    from custom_components.ha_energy_planner.enphase_control import EnphaseControlTransaction

    store = TransactionStore()
    store.fail_flush = True
    hass = FakeHass({"select.enphase_profile": "Custom Baseline"})
    with pytest.raises(OSError, match="storage failed"):
        asyncio.run(
            EnphaseControlTransaction(
                store, EnphaseProfileAdapter(hass, _entry_data()), datetime.now(UTC)
            ).async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"}))
        )
    assert hass.services.calls == []


def test_enphase_transaction_confirmation_failure_restores_previous_ownership() -> None:
    from custom_components.ha_energy_planner.enphase_control import EnphaseControlTransaction

    store = TransactionStore()
    hass = FakeHass({"select.enphase_profile": "Custom Baseline"}, confirm_change=False)
    original = hass.services.async_call

    async def change_then_fail(*args, **kwargs):
        await original(*args, **kwargs)
        hass.states.values["select.enphase_profile"] = args[2]["option"]
        if len(hass.services.calls) == 1:
            raise TimeoutError

    hass.services.async_call = change_then_fail
    result = asyncio.run(
        EnphaseControlTransaction(
            store, EnphaseProfileAdapter(hass, _entry_data(), confirmation_attempts=1), datetime.now(UTC)
        ).async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"}))
    )
    assert result.rollback_succeeded is True
    assert store.data["ownership"] == {"unrelated": "preserved"}


def test_enphase_dispatch_and_compensation_are_bounded(monkeypatch: Any) -> None:
    from custom_components.ha_energy_planner import adapter_helpers
    from custom_components.ha_energy_planner.enphase_control import EnphaseControlTransaction

    monkeypatch.setattr(adapter_helpers, "DEVICE_SERVICE_TIMEOUT_SECONDS", 0.005)

    async def run() -> None:
        store = TransactionStore()
        hass = FakeHass({"select.enphase_profile": "Custom Baseline"})
        calls = 0

        async def hung(domain: str, service: str, data: dict[str, Any], blocking: bool = False) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                hass.states.values[data["entity_id"]] = data["option"]
            await asyncio.Event().wait()

        hass.services.async_call = hung
        async with asyncio.timeout(1):
            result = await EnphaseControlTransaction(
                store, EnphaseProfileAdapter(hass, _entry_data()), datetime.now(UTC)
            ).async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"}))
        assert not result.applied
        assert result.command_sent
        assert result.rollback_succeeded is False
        assert calls == 2
        assert store.data["ownership"]["enphase_profile"] == "Custom Baseline"

    asyncio.run(run())


def test_profile_disappears_before_dispatch_without_attempting_rollback() -> None:
    hass = FakeHass({"select.profile": "Self-Consumption"})
    adapter = EnphaseProfileAdapter(hass, {"enphase_profile_entity": "select.profile"})

    async def disappears(_profile: str, _desired: str) -> None:
        hass.states.values["select.profile"] = "unavailable"

    adapter.before_dispatch = disappears
    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"})))
    assert not result.applied
    assert result.rollback_succeeded is None
    assert not result.command_sent
    assert result.saved_profile == "Self-Consumption"
    assert hass.services.calls == []
    hass.states.values["select.profile"] = "Full Backup"
    assert asyncio.run(adapter._async_rollback_profile(
        "select.profile", "select.select_option", result.saved_profile,
    )) is True
    assert len(hass.services.calls) == 1


def test_enphase_predispatch_rejection_restores_previous_ownership_without_commands() -> None:
    from copy import deepcopy

    from custom_components.ha_energy_planner.enphase_control import EnphaseControlTransaction

    async def run() -> None:
        prior_cases = [{}, {"enphase_profile": "Original",
                            "enphase_profile_changed_at": datetime(2026, 9, 1, tzinfo=UTC)}]
        for prior in prior_cases:
            store = TransactionStore()
            store.data["ownership"].update(prior)
            previous = deepcopy(store.data["ownership"])
            hass = FakeHass({"select.enphase_profile": "Custom Baseline"})
            hass.states.attributes["select.enphase_profile"] = {"options": [*PROFILE_OPTIONS, "Original"]}
            original_flush = store.async_flush

            async def disappear(original_flush: Any = original_flush, hass: Any = hass) -> None:
                await original_flush()
                hass.states.values["select.enphase_profile"] = "unavailable"

            store.async_flush = disappear
            result = await EnphaseControlTransaction(
                store, EnphaseProfileAdapter(hass, _entry_data()), datetime.now(UTC),
            ).async_execute(_action(ActionKind.SET_PROFILE, {"profile": "Full Backup"}))
            assert not result.applied
            assert not result.command_sent
            assert result.reason == "enphase_profile_entity_unavailable"
            assert not hass.services.calls
            assert store.data["ownership"] == previous

    asyncio.run(run())


def test_profile_rejected_by_home_assistant_before_delivery():
    from homeassistant.exceptions import ServiceValidationError

    hass = FakeHass({"select.enphase_profile": "Self-Consumption"})

    async def reject(*args, **kwargs):
        raise ServiceValidationError("profile rejected")

    hass.services.async_call = reject
    result = asyncio.run(EnphaseProfileAdapter(hass, _entry_data()).async_restore_profile("Full Backup"))
    assert not result.applied and not result.command_sent
    assert result.reason == "enphase_profile_service_failed"
