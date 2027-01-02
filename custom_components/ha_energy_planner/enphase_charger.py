"""Resolve one Enphase EVSE and control its native mode with confirmed readback."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.translation import async_get_cached_translations

from .adapter_helpers import async_call_device_service
from .ev import ev_charger_control_entity
from .ev_policy import finite, native_limit_value_matches
from .safety import is_restored_state
from .storage import async_save_provisional_ev_setting

ROLES = {
    "ev_charger_entity": "charging_switch",
    "ev_connected_entity": "plugged",
    "ev_charging_entity": "charging",
    "ev_power_limit_entity": "amps_number",
    "ev_power_entity": "power",
    "mode_select": "charge_mode_select",
    "mode_sensor": "charge_mode",
    "update_status": "update_status",
    "session_amps": "charging_amps",
}
MANUAL = "MANUAL_CHARGING"
_MODE_LABELS = {
    MANUAL: "Manual",
    "SCHEDULED_CHARGING": "Scheduled",
    "GREEN_CHARGING": "Green",
    "SMART_CHARGING": "Smart",
}


def update_pending(hass: Any, status_id: str | None) -> bool:
    """Check the Enphase update status before taking control or retrying."""
    return bool(status_id and getattr(hass.states.get(status_id), "state", None) == "pending")


def supported_mode(mode: Any) -> bool:
    """Use the same Enphase mode vocabulary for readback and stored restoration state."""
    return isinstance(mode, str) and mode in _MODE_LABELS


def charger_entities(hass: Any, data: Mapping[str, Any], *, suggest: bool = False) -> dict[str, str]:
    """Match by registry identity, even after an entity has been renamed."""
    switch = ev_charger_control_entity(dict(data))
    if not isinstance(hass, HomeAssistant) or not (switch or suggest):
        return {}
    registry = er.async_get(hass)
    rows = getattr(registry, "entities", {})
    candidates = [
        row
        for row in ([rows.get(switch)] if switch else rows.values())
        if row
        and row.platform == "enphase_ev"
        and row.device_id
        and row.unique_id.endswith("_charging_switch")
        and not row.disabled_by
        and (not switch or row.entity_id == switch)
    ]
    if len(candidates) != 1:
        return {}
    owner = candidates[0]
    assert owner.device_id is not None
    prefix = owner.unique_id.removesuffix("charging_switch")
    indexed = {
        row.unique_id: row.entity_id
        for row in er.async_entries_for_device(registry, owner.device_id)
        if row.platform == owner.platform and row.config_entry_id == owner.config_entry_id and not row.disabled_by
    }
    return {key: indexed[prefix + suffix] for key, suffix in ROLES.items() if prefix + suffix in indexed}


def metered_entities(hass: Any, data: Mapping[str, Any]) -> dict[str, str]:
    """Only associate a session with its own Enphase current control."""
    entities = charger_entities(hass, data)
    if entities.get("ev_power_limit_entity") and entities["ev_power_limit_entity"] == data.get("ev_power_limit_entity"):
        return entities
    return {}


def session_amps(hass: Any, entities: Mapping[str, str]) -> float | None:
    """Read the session sensor independently of the writable number."""
    state = hass.states.get(entities["session_amps"]) if "session_amps" in entities else None
    if (
        state is None
        or is_restored_state(state)
        or state.attributes.get("unit_of_measurement") != "A"
        or state.attributes.get("safe_limit_active")
        or state.attributes.get("amp_control_applicable") is False
    ):
        return None
    status = hass.states.get(entities["update_status"]) if "update_status" in entities else None
    if "update_status" in entities and (status is None or is_restored_state(status) or status.state != "idle"):
        return None
    amps = finite(state.state)
    return amps if amps is not None and amps > 0 else None


def compatible(data: Mapping[str, Any], entities: dict[str, str]) -> bool:
    """Never use the persistent default-current number or a different EVSE's controls."""
    return bool(
        entities.get("ev_power_limit_entity")
        and all(
            entities.get(key) and data.get(key) == entities[key]
            for key in (
                "ev_power_limit_entity",
                "ev_power_entity",
                "ev_charging_entity",
                "ev_connected_entity",
            )
        )
        and "mode_select" in entities
        and "mode_sensor" in entities
    )


def _read_mode(hass: Any, entities: dict[str, str]) -> str | None:
    state = hass.states.get(entities["mode_sensor"])
    if state is None or is_restored_state(state) or state.attributes.get("requested_mode"):
        return None
    if state.state == "IMMEDIATE":
        return MANUAL
    return str(state.state) if supported_mode(state.state) else None


def manual_feedback_pending(hass: Any, saved: Mapping[str, Any]) -> bool:
    """Defer only missing startup evidence for a confirmed, already-Manual baseline."""
    if not saved.get("confirmed") or saved.get("mode") != MANUAL:
        return False
    entities = saved["entities"]

    def missing(role: str) -> bool:
        state = hass.states.get(entities[role])
        return state is None or is_restored_state(state) or state.state in {"unknown", "unavailable"}

    if missing("mode_sensor"):
        return True
    if _read_mode(hass, entities) != MANUAL:
        return False
    if missing("mode_select"):
        return True
    if hass.states.get(entities["mode_select"]).state != _mode_label(hass, MANUAL):
        return False
    return "update_status" in entities and missing("update_status")


async def async_forget_native_mode(
    hass: Any,
    store: Any,
    saved: dict[str, Any],
    *,
    startup: bool = False,
) -> None:
    """Drop vehicle ownership at a plug boundary without overriding the driver's choice."""
    if startup and manual_feedback_pending(hass, saved):
        return
    mode = _read_mode(hass, saved["entities"]) if saved.get("confirmed") and hass else None
    if mode == MANUAL and not _confirmed_mode(hass, saved["entities"], mode, after_write=saved["mode"] != MANUAL):
        mode = None
    if mode != MANUAL:
        await store.async_save_ev_setting("ev_native_superseded", {"mode": mode or "unknown"})
    await store.async_save_ev_setting("ev_native_mode", {})


def manual_handover_required(hass: Any, data: Mapping[str, Any]) -> bool:
    """Switching modes can start charging at the previous current before an amp write."""
    entities = charger_entities(hass, data)
    return "mode_sensor" in entities and _read_mode(hass, entities) != MANUAL


def _mode_label(hass: Any, mode: str) -> str:
    """Resolve the same localised shared label as the Enphase charging mode select."""
    if isinstance(hass, HomeAssistant):
        path = f"component.enphase_ev.entity.sensor.shared_labels.state.{mode.lower()}"
        for language in (hass.config.language, "en"):
            label = async_get_cached_translations(hass, language, "entity", "enphase_ev").get(path)
            if isinstance(label, str) and label.strip():
                return label
    return _MODE_LABELS[mode]


def _confirmed_mode(hass: Any, entities: dict[str, str], mode: str, *, after_write: bool = False) -> bool:
    """Reject inconsistent controls, optimistic selections and unsettled receipts."""
    select = hass.states.get(entities["mode_select"])
    if (
        not select
        or is_restored_state(select)
        or select.state != _mode_label(hass, mode)
        or not isinstance(options := select.attributes.get("options"), (list, tuple))
        or select.state not in options
    ):
        return False
    status = hass.states.get(entities["update_status"]) if "update_status" in entities else None
    if status is None:
        return "update_status" not in entities
    updates = status.attributes.get("updates")
    if is_restored_state(status) or status.state in {"unknown", "unavailable"} or not isinstance(updates, Mapping):
        return False
    if "charge_mode" not in updates:
        return not after_write
    update = updates["charge_mode"]
    return (
        isinstance(update, Mapping)
        and update.get("status") == "confirmed"
        and isinstance(confirmed := update.get("confirmed"), Mapping)
        and confirmed.get("mode") == mode
    )


async def _select_mode(
    hass: Any,
    entities: dict[str, str],
    mode: str,
    option: str,
    on_dispatch: Callable[[], None] | None = None,
) -> bool:
    """The select can be optimistic. Wait for the separate mode sensor and completed update."""
    before = hass.states.get(entities["mode_sensor"])
    try:
        await async_call_device_service(
            hass,
            "select",
            "select_option",
            {
                "entity_id": entities["mode_select"],
                "option": option,
            },
            blocking=True,
            on_dispatch=on_dispatch,
        )
    except Exception:
        return False
    for _ in range(30):
        state = hass.states.get(entities["mode_sensor"])
        if (
            state is not before
            and _read_mode(hass, entities) == mode
            and _confirmed_mode(hass, entities, mode, after_write=True)
        ):
            return True
        await asyncio.sleep(1)
    return False


async def native_mode(
    hass: Any,
    store: Any,
    entities: dict[str, str],
    *,
    acquire: bool,
    guard: Callable[[], bool],
    key: str = "dedicated",
    on_dispatch: Callable[[], None] | None = None,
) -> bool:
    """Save before taking control. Restore only an unchanged Planner-owned Manual mode."""
    saved = store.data.get("ev_native_mode")
    if acquire and store.data.get("ev_native_superseded"):
        return False
    if not acquire and not saved:
        return True
    if saved and saved.get("key") != key:
        return False
    if (
        not {"mode_sensor", "mode_select"} <= entities.keys()
        or saved
        and any(saved["entities"].get(k) != entities[k] for k in ("mode_select", "mode_sensor"))
    ):
        return False
    mode = _read_mode(hass, entities)
    select = hass.states.get(entities["mode_select"])
    if not mode or not select or is_restored_state(select) or not guard():
        return False
    if (saved and not saved["confirmed"]) or (
        (saved or store.data.get("ev_green_runtime", {}).get("key")) and mode != MANUAL
    ):
        # A timed-out write cannot establish ownership of a subsequent driver choice.
        await store.async_save_ev_setting("ev_native_superseded", {"mode": mode})
        if not saved or saved["confirmed"]:
            await store.async_save_ev_setting("ev_native_mode", {})
        return False
    if not _confirmed_mode(hass, entities, mode, after_write=bool(saved and saved["mode"] != MANUAL)):
        return False
    options = select.attributes["options"]
    if acquire and saved:
        return True
    if not acquire and saved["mode"] == MANUAL:
        await store.async_save_ev_setting("ev_native_mode", {})
        return True

    target = MANUAL if acquire else saved["mode"]
    option = _mode_label(hass, target)
    if option not in options or (not acquire and saved["option"] != option):
        return False
    baseline = saved or {"key": key, "mode": mode, "option": select.state, "entities": entities}
    # Persist uncertainty before either direction of a mode change. A timeout
    # or cancellation must never authorise another automatic takeover.
    writing = target != mode
    await async_save_provisional_ev_setting(store, "ev_native_mode", {**baseline, "confirmed": not writing})
    sent = False

    def dispatched() -> None:
        nonlocal sent
        sent = True
        if on_dispatch:
            on_dispatch()

    if (
        guard()
        and hass.states.get(entities["mode_select"]) is select
        and _read_mode(hass, entities) == mode
        and _confirmed_mode(hass, entities, mode, after_write=not acquire)
    ):
        if not writing:
            return True
        if await _select_mode(hass, entities, target, option, dispatched):
            await store.async_save_ev_setting("ev_native_mode", {**baseline, "confirmed": True} if acquire else {})
            return (
                guard()
                and _read_mode(hass, entities) == target
                and _confirmed_mode(hass, entities, target, after_write=True)
            )
    if not sent:
        await store.async_save_ev_setting("ev_native_mode", saved or {})
    return False


async def acquire_manual(
    hass: Any,
    store: Any,
    data: dict[str, Any],
    desired: dict[str, Any],
    guard: Callable[[], bool],
    on_dispatch: Callable[[], None] | None = None,
) -> Callable[[], bool] | None:
    """Return the live Manual check required before each subsequent start or retry."""
    entities = charger_entities(hass, data)
    limit = desired.get("power_limit", {})
    if (
        not compatible(data, entities)
        or limit.get("unit") != "A"
        or limit.get("entity_id") != entities["ev_power_limit_entity"]
    ):
        return None

    def unchanged() -> bool:
        # Selecting Manual can itself energize the charger. A different pending
        # update must settle first, including one reported during the Store save.
        if update_pending(hass, entities.get("update_status")):
            return False
        state = hass.states.get(limit["entity_id"])
        return (
            guard()
            and charger_entities(hass, data) == entities
            and not is_restored_state(state)
            and native_limit_value_matches(state, desired["observed_amps"])
        )

    if not await native_mode(
        hass, store, entities, acquire=True, guard=unchanged, key=desired["vehicle_key"], on_dispatch=on_dispatch
    ):
        return None

    takeover = store.data["ev_native_mode"]["mode"] != MANUAL

    def manual_active() -> bool:
        return (
            charger_entities(hass, data) == entities
            and _read_mode(hass, entities) == MANUAL
            and _confirmed_mode(hass, entities, MANUAL, after_write=takeover)
        )

    return manual_active
