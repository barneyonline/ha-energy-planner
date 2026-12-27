"""Family-aware takeover must preserve disabled rows through every restart."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.ha_energy_planner.battery_schedules import (
    blocker,
    fields,
    inventory,
    strategy,
    transition,
    window,
)
from custom_components.ha_energy_planner.storage import _recover_schedule

NOW = datetime(2026, 12, 20, 23, 55, tzinfo=UTC)
OP = window({"operation": "cfg", "target_soc_percent": 60, "start": NOW.isoformat(),
             "end": (NOW + timedelta(minutes=10)).isoformat()}, NOW, "UTC", 0, .50)


def row(kind="cfg", **kwargs):
    return {**fields(OP), "schedule_type": kind, "start_time": "07:00", "end_time": "08:00",
            "schedule_id": kind, "timezone": "UTC", "schedule_status": "active", "enabled": False, **kwargs}


def site(*rows, **settings):
    return inventory("entry/site", "UTC", list(rows),
                     {"profile": "Self", "grid": False, "cfg": False, "dtg": False, "rbd": False, **settings})


def tick(state, live, desired=OP, release=False, cooldown=0):
    state, command = transition(state, live, desired, NOW, release=release, cooldown=cooldown, self_profile="Self")
    assert _recover_schedule(deepcopy(state)) == state
    return state, command


def test_blockers():
    with pytest.raises(ValueError):
        site(cfg=None)
    assert not blocker({"settings": {}}, "cfg")
    assert blocker(site(rbd=True), "cfg")
    assert strategy(site(row("rbd", limit=None)), "cfg") == "create"
    assert strategy(site(row("rbd", limit=None)), "rbd") == "blocked"
    assert blocker(site(row("dtg", read_only=True), dtg=True), "cfg")
    assert not blocker(site(row("dtg", read_only=True)), "cfg")
    assert blocker(site(row(limit=2)), "cfg")
    assert blocker(site(row(), row(schedule_id="b")), "cfg")
    assert blocker(site(row(), row("dtg")), "cfg")
    assert not blocker(site(row("dtg", start_time="00:05", days=[1])), "cfg", OP)
    live = site(row("dtg", start_time="00:04", days=[1]))
    state, command = tick({}, live)
    assert not command and "overlap" in state["reason"]


def test_disabled_round_trip():
    original = site(row(), row("rbd", limit=None, read_only=True, days=[3]))
    assert strategy(original, "cfg") == "temporary_override"
    pending, change = tick({}, original)
    assert change["borrow"] and change["service"] == "update_schedule"
    edited = deepcopy(original)
    edited["records"]["cfg"].update(fields(change))
    active = deepcopy(edited)
    active["settings"].update(grid=True, cfg=True)
    assert tick(pending, active) == (pending, None)
    assert tick(pending, edited, cooldown=60)[1] is None
    enabling, command = tick(pending, edited)
    assert command == {"service": "cfg", "value": True}
    assert enabling["borrowed"] == "cfg" and "owned" not in enabling
    running, command = tick(enabling, active)
    assert command is None
    withdrawing, command = tick(running, active, release=True)
    assert command == {"service": "cfg", "value": False}
    _, retry = transition(withdrawing, active, None, NOW + timedelta(minutes=4),
                          release=True, cooldown=60, self_profile="Self")
    assert retry == command
    edited["settings"]["grid"] = True
    restoring, command = tick(withdrawing, edited)
    assert command["restore"] == "cfg" and fields(command) == fields(row())
    recovered = deepcopy(original)
    recovered["settings"]["grid"] = True
    finishing, command = tick(restoring, recovered)
    assert command == {"service": "grid", "value": False}
    assert tick(finishing, original) == ({}, None)
    for old, patch in [(pending, {"pending": {**change, "borrow": False}}),
                       (pending, {"removed": ["cfg"]}), (enabling, {"owned": "fake"}),
                       (enabling, {"borrowed": "bad"}), (enabling, {"pending": {"service": "cfg"}}),
                       (enabling, {"operation": None}), (restoring, {"pending": {**restoring["pending"], "limit": 8}})]:
        assert "retained" in _recover_schedule({**old, **patch})


def test_external_edit_of_borrowed_row_is_preserved():
    original = site(row(), cfg=True, grid=True)
    pending, command = tick({}, original)
    assert command == {"service": "cfg", "value": False}
    disabled = site(row(), grid=True)
    pending, command = tick(pending, disabled)
    disabled["records"]["cfg"].update(fields(command))
    suspended, _ = tick(pending, disabled, cooldown=30)
    state, change = tick(suspended, disabled, {**OP, "limit": 40})
    assert change["restore"] == "cfg"
    pending, command = tick(state, site(row(), grid=True), release=True)
    assert command == {"service": "cfg", "value": True}
    assert tick(pending, original) == ({}, None)
    changed, command = tick(suspended, site(row(limit=90), grid=True))
    assert changed["manual"] and "borrowed" not in changed and not command
    assert tick(changed, site(row(limit=90), grid=True), release=True) == ({}, None)


def test_owned_id_replaced_only_by_withdrawal():
    original = site(row("dtg", read_only=True))
    pending, add = tick({}, original)
    assert add["service"] == "add_schedule"
    pending["pending"]["created_id"] = "new"
    live = deepcopy(original)
    live["records"]["other"] = {**fields(add), "enabled": True}
    live["settings"].update(cfg=True, grid=True)
    assert tick(pending, live) == (pending, None)
    live["records"]["new"] = live["records"].pop("other")
    state, command = tick(pending, live, {**OP, "limit": 40})
    assert command == {"service": "delete_schedule", "schedule_id": "new"}
    restored = deepcopy(original)
    restored["settings"]["grid"] = True
    state, command = tick(state, restored, release=True)
    assert command == {"service": "grid", "value": False}
    assert tick(state, original) == ({}, None)


def test_borrow_preserves_raw_enabled_independently_of_family_control():
    active_row = row(enabled=True)
    original = site(active_row)
    pending, change = tick({}, original)
    with pytest.raises(ValueError, match="Incompatible"):
        tick(pending, inventory("entry/site", "UTC", [], {"profile": "Self", "grid": False}))
    updated = site({**active_row, **fields(change)})
    activating, command = tick(pending, updated)
    assert command == {"service": "cfg", "value": True}
    changed = site({**active_row, **fields(change), "read_only": True}, cfg=True, grid=True)
    assert tick(activating, changed) == (activating, None)


def test_restoring_cfg_cannot_undo_manual_master_off():
    original = site(row(), cfg=True, grid=True)
    pending, command = tick({}, original)
    assert command == {"service": "cfg", "value": False}
    paused, _ = tick(pending, site(row(), grid=True), cooldown=60)
    assert tick(paused, site(row()), release=True) == ({}, None)
