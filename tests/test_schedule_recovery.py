"""Exercise durable schedule transitions without Home Assistant or a device."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.ha_energy_planner.battery_schedules import fields, inventory, transition, window

NOW = datetime(2026, 12, 20, 23, 55, tzinfo=UTC)


def trade(kind="cfg", start=0, end=10):
    return window({
        "operation": kind, "target_soc_percent": 60,
        "start": (NOW + timedelta(minutes=start)).isoformat(),
        "end": (NOW + timedelta(minutes=end)).isoformat(),
    }, NOW, "UTC", 0, .50)


def site(records=None, profile="Self"):
    data = inventory("entry/site", "UTC", [], {"grid": True, "profile": profile})
    data["records"] = records or {}
    return data


def tick(state, live, desired=None, after=0, **options):
    """Round-trip every step through persistent storage as on restart."""
    return transition(json.loads(json.dumps(state)), live, desired, NOW + timedelta(seconds=after),
                      release=options.get("release", False), cooldown=60, self_profile="Self",
                      resume=options.get("resume", False))


def installed(kind="cfg"):
    op = trade(kind)
    state, _ = tick({}, site(), op)
    live = site({"own": fields(op)})
    state, command = tick(state, live, op, 5)
    assert command is None
    return state, live


def test_delete_watchdog_retries_only_unchanged_owned_id():
    state, live = installed()
    state.update(observed_start=NOW.isoformat(), observed_end=NOW.isoformat())
    state, deletion = tick(state, live, after=620)
    assert deletion == {"service": "delete_schedule", "schedule_id": "own"}
    assert tick(state, live, after=650)[1] is None
    changed = site({"own": fields(trade(end=15))})
    assert tick(state, changed, after=805)[1] is None
    retry, command = tick(state, live, after=805)
    assert command == deletion and retry["reason"] and retry["rollback"]
    assert tick(retry, live, after=810)[1] is None
    assert tick(retry, site(), after=830) == ({}, None)
    complete, _ = tick(state, site(), after=640)
    assert complete["last_outcome"]["status"] == "cancelled"
    assert not {"operation", "observed_start", "observed_end"}.intersection(complete)


def test_ambiguous_create_never_adopted_or_replayed():
    state, _ = tick({}, site(), trade())
    both = site({"a": fields(trade()), "b": fields(trade())})
    state, command = tick(state, both, after=240, release=True)
    assert state["status"] == "recovering" and not command
    assert not tick(state, both, trade(), after=500)[1]
    assert not tick(state, site(), after=600)[1]
    remaining = site({"a": fields(trade())})
    state, command = tick(state, remaining, trade(), after=610)
    assert not command and "owned" not in state


@pytest.mark.parametrize("action", [{"resume": True}, {"release": True}])
def test_external_edit_preserves_unrelated_originals(action):
    state, _ = tick({}, site({"original": fields(trade("dtg"))}), trade())
    state, _ = tick(state, site(), trade(), 5)
    state, _ = tick(state, site(), trade(), 70)
    state, _ = tick(state, site({"own": fields(trade())}), trade(), 80)
    edited = site({"own": fields(trade(end=13))}, "Savings")
    state, command = tick(state, edited, trade(), 90)
    assert state["manual"] and not command and "owned" not in state
    assert tick(state, edited, trade(), 100)[1] is None
    state, command = tick(state, edited, after=120, **action)
    assert command["restore"] == "original"
    edited["records"]["new"] = fields(trade("dtg"))
    assert tick(state, edited, after=130) == ({}, None)


def test_pending_manual_cleanup_keeps_resume():
    state, live = installed()
    live["settings"]["profile"] = "Other"
    state, command = tick(state, live, trade(), 15)
    assert command["service"] == "delete_schedule"
    state, command = tick(state, live, after=25, resume=True)
    assert not command
    assert tick(state, site(profile="Other"), after=35) == ({}, None)


@pytest.mark.parametrize(("kind", "limit"), [("cfg", 55), ("dtg", 65)])
def test_stricter_target_cannot_be_held_for_gain_or_cooldown(kind, limit):
    state, live = installed(kind)
    safer = {**trade(kind), "limit": limit}
    assert tick(state, live, safer, 10)[1]["service"] == "delete_schedule"
    assert tick(state, live, safer, 70)[1]["service"] == "update_schedule"
    assert tick(state, live, trade(kind, start=4), 70)[1]["service"] == "delete_schedule"
    assert tick(state, live, trade(kind, end=6), 70)[1]["end_time"] == "00:01"


def test_weekday_rollover():
    assert trade()["days"] == [7] and trade()["end_time"] == "00:05"
    assert trade(start=5)["days"] == [1]


def test_replan_at_fifteen_seconds_keeps_continuous_operation():
    state, live = installed()
    assert tick(state, live, trade(start=1), 15)[1] is None
    assert tick(state, live, trade(start=2), 15)[1]["service"] == "delete_schedule"
    assert tick(state, live, trade(start=1, end=11), 15)[1] is None


def test_never_delete_an_unbacked_original():
    state, _ = tick({}, site(), trade())
    state.pop("pending")
    state["expected"] = {"foreign": fields(trade())}
    with pytest.raises(ValueError, match="matching original"):
        tick(state, site(state["expected"]), trade(), 75)
