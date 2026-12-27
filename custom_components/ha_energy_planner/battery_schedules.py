"""Recoverable Enphase schedule transitions. Each step needs a fresh inventory."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .battery_policy import LABEL, keep_profitable

Record = dict[str, Any]
Transition = tuple[Record, Record | None]
ACK_TIMEOUT = 180
FIELDS = ("schedule_type", "start_time", "end_time", "days", "limit")
KEY = "battery_schedule"


def fields(record: Record) -> Record:
    return {key: record[key] for key in FIELDS}


def _valid_clock(value: str) -> bool:
    return datetime.strptime(value, "%H:%M").strftime("%H:%M") == value


def inventory(site: str, zone: str, schedules: list[Record], settings: Record) -> Record:
    """Only retain schedule fields that the service can faithfully represent."""
    records: dict[str, Record] = {}
    managed = "cfg" in settings
    if managed and any(type(settings.get(key)) is not bool for key in LABEL):
        raise ValueError("Unknown schedule family setting")
    for record in schedules:
        ident = record["schedule_id"]
        row = fields(record)
        if managed:
            row["enabled"] = record["enabled"]
            if record.get("read_only"):
                row["read_only"] = True
        valid_limit = type(row["limit"]) is int and (0 if managed else 5) <= row["limit"] <= 100
        if managed and row["schedule_type"] == "rbd" and row["limit"] is None:
            valid_limit = True
        if (not isinstance(ident, str) or not ident or ident in records or row["schedule_type"] not in LABEL
                or record["timezone"] != zone or record["schedule_status"] != "active"
                or not isinstance(record["enabled"], bool) or (not managed and not record["enabled"])
                or not valid_limit or not row["days"] or len(set(row["days"])) != len(row["days"])
                or any(type(d) is not int or not 1 <= d <= 7 for d in row["days"])
                or row["start_time"] == row["end_time"]
                or not all(_valid_clock(row[k]) for k in ("start_time", "end_time"))):
            raise ValueError("Original schedule cannot be safely restored")
        row["days"] = sorted(row["days"])
        records[ident] = row
    return {"site": site, "zone": zone, "records": records, "settings": settings}


def _intervals(row: Record) -> list[tuple[int, int]]:
    def minutes(clock: str) -> int:
        return int(clock[:2]) * 60 + int(clock[3:])

    start, end = minutes(row["start_time"]), minutes(row["end_time"])
    if end <= start:
        end += 1440
    return [(day * 1440 + start, day * 1440 + end) for day in row["days"]]


def _overlap(first: Record, second: Record) -> bool:
    return any(a < d + offset and c + offset < b
               for a, b in _intervals(first) for c, d in _intervals(second)
               for offset in (-10080, 0, 10080))


def blocker(live: Record, kind: str, desired: Record | None = None) -> str:
    """The service checks every weekly window, including disabled rows."""
    settings = live["settings"]
    if "cfg" not in settings:
        return ""
    rows = list(live["records"].values())
    if any(settings[key] and not any(row["schedule_type"] == key for row in rows) for key in LABEL):
        return "An enabled schedule family has no restorable window"
    targets = [row for row in rows if row["schedule_type"] == kind]
    if any(row.get("read_only") and (row["schedule_type"] == kind or settings[row["schedule_type"]])
           for row in rows):
        return "A required schedule is read-only"
    if len(targets) > 1:
        return "Multiple schedules share the target family switch"
    if targets and (targets[0]["limit"] is None or targets[0]["limit"] < 5):
        return "Original schedule limit cannot be restored"
    for row in rows:
        if row["schedule_type"] != kind:
            if targets and _overlap(targets[0], row):
                return "Original schedule would overlap on restoration"
            if desired and _overlap(desired, row):
                return "Requested window overlaps a preserved schedule"
    return ""


def strategy(live: Record, kind: str) -> str:
    if blocker(live, kind):
        return "blocked"
    if any(row["schedule_type"] == kind for row in live["records"].values()):
        return "temporary_override"
    return "create"


def same_target(operation: Record, row: Record) -> bool:
    """Match the remaining schedule independently of elapsed minutes."""
    return bool(operation.get("schedule_type") == row["operation"] and operation["end"] == row["end"]
                and operation["limit"] == row["target_soc_percent"])


def ceil_minute(value: datetime) -> datetime:
    return value.replace(second=0, microsecond=0) + timedelta(minutes=int(bool(value.second or value.microsecond)))


def window(row: Record, now: datetime, zone: str, latency: float, gain: float) -> Record | None:
    """One local weekday, excluding ambiguous or skipped clock times."""
    start, end = (datetime.fromisoformat(row[k]) for k in ("start", "end"))
    if start > now + timedelta(minutes=5):
        return None
    start = max(start, now + timedelta(seconds=latency))
    start = ceil_minute(start)
    end = end.replace(second=0, microsecond=0)
    if end <= start or end - start >= timedelta(days=1):
        return None
    tz = ZoneInfo(zone)
    a, b = start.astimezone(tz), end.astimezone(tz)
    if a.utcoffset() != b.utcoffset() or any(
        d.replace(fold=0).utcoffset() != d.replace(fold=1).utcoffset() for d in (a, b)
    ):
        return None
    limit = row["target_soc_percent"]
    if not 5 <= limit <= 100:
        return None
    return {"requested_start": row["start"], "schedule_type": row["operation"], "start_time": a.strftime("%H:%M"),
            "end_time": b.strftime("%H:%M"), "limit": limit, "days": [a.isoweekday()],
            "start": start.isoformat(), "end": end.isoformat(), "gain": gain}


def _pending(state: Record, command: Record, now: datetime) -> tuple[Record, Record]:
    return {**state, "pending": command, "sent": now.isoformat(), "status": "pending"}, command


def _forget_operation(state: Record) -> None:
    for key in ("owned", "borrowed", "withdrawing", "operation", "observed_start", "observed_end", "incomplete",
                "observed_power_kw", "aligned", "awaiting_direction"):
        state.pop(key, None)


def _finish(state: Record) -> None:
    op = state["operation"]
    at = datetime.fromisoformat(state["sent"])
    completed = (at >= datetime.fromisoformat(op["end"]) and state.get("observed_start")
                 and not state.get("incomplete") and state.get("observed_end") == op["end"])
    outcome = "failed" if state.pop("delivery_failed", False) else "completed" if completed else "cancelled"
    if state.get("awaiting_direction") and not state.get("rollback"):
        outcome = "pending"
        state["verification"] = {k: state[k] for k in ("operation", "aligned", "observed_end", "incomplete")
                                 if k in state}
    state["last_outcome"] = {"status": outcome, "operation": op["schedule_type"],
                             "start": op["start"], "end": op["end"], "at": state["sent"]}
    _forget_operation(state)


def _confirmed(state: Record, live: Record, command: Record) -> bool:
    """Prove exactly one expected change. Reject simultaneous third-party edits."""
    expected = dict(state["expected"])
    ident = command.get("schedule_id")
    service = command["service"]
    settings = dict(state["settings"])
    managed = "cfg" in settings
    if service == "delete_schedule":
        if managed:
            settings[expected[ident]["schedule_type"]] = False
        del expected[ident]
    elif service == "add_schedule":
        added = live["records"].keys() - expected.keys()
        created = fields(command)
        if managed:
            created["enabled"] = True
            settings[command["schedule_type"]] = True
        if sum(live["records"][key] == created for key in added) > 1:
            # Seeing just one survivor later cannot establish who created it.
            state.update(ambiguous=True, status="recovering", reason="Ambiguous schedule creation")
        if state.get("ambiguous") or len(added) != 1:
            return False
        ident = next(iter(added))
        if "created_id" in command and command["created_id"] != ident:
            return False
        expected[ident] = created
    elif service == "update_schedule":
        expected[ident] = {**expected[ident], **fields(command)}
    elif live["settings"][service] != command["value"]:
        return False
    if expected != live["records"]:
        return False
    if service in settings:
        settings[service] = command["value"]
        if service == "cfg" and command["value"]:
            settings["grid"] = True
    elif command.get("schedule_type") == "cfg" and (not managed or service == "add_schedule"):
        settings["grid"] = True
    if managed and settings != live["settings"]:
        return False
    if service.endswith("_schedule"):
        if command.get("restore") and managed:
            _finish(state)
        elif command.get("restore"):
            state["restored"].append(command["restore"])
        elif service == "delete_schedule":
            if ident == state.get("owned"):
                _finish(state)
            else:
                state["removed"].append(ident)
        else:
            state["installed"] = True
            state["borrowed" if command.get("borrow") else "owned"] = ident
            state["operation"] = command["operation"]
    state.update(expected=expected, settings=settings, status="confirmed")
    state.pop("pending")
    return True


def _external_change(state: Record, live: Record) -> None:
    """Retain the original snapshot but exclude superseded parts from restoration."""
    settings, records = live["settings"], live["records"]
    superseded = set(state.get("superseded_settings", []))
    superseded.update(key for key, value in settings.items() if state["settings"][key] != value)
    families = set(state.get("superseded_families", []))
    expected = state["expected"]
    for ident in expected.keys() | records.keys():
        if expected.get(ident) != records.get(ident):
            for collection in (expected, records):
                if ident in collection:
                    families.add(collection[ident]["schedule_type"])
    # Changing a grid charging schedule may also have enabled the master switch.
    if "cfg" in families:
        superseded.add("grid")
    # Re-enabling CFG also enables grid charging. A user's master off
    # supersedes that part of rollback even if the row itself was untouched.
    if "cfg" in settings and "grid" in superseded and not settings["grid"]:
        superseded.add("cfg")
    superseded.update(families.intersection(settings))
    owned = state.get("owned") or state.get("borrowed")
    if owned and expected[owned] != records.get(owned):
        _forget_operation(state)
    state.update(status="suspended", manual=True, expected=records, settings=settings,
                 superseded_settings=sorted(superseded), superseded_families=sorted(families),
                 reason="External schedule or setting change")


def _replacement(state: Record, desired: Record, now: datetime, cooling: bool) -> Record | None:
    """Keep only a compatible interval and a target inside the new constraints."""
    op = state["operation"]
    start = datetime.fromisoformat(op["start"])
    next_minute = ceil_minute(now)
    request = datetime.fromisoformat(desired.get("requested_start") or desired["start"])
    if start <= now and request <= next_minute:
        desired = {**desired, **{k: op[k] for k in ("start", "start_time", "days")}}
    # A lower charge ceiling or higher discharge floor invalidates the old target.
    safe_target = (op["limit"] <= desired["limit"] if op["schedule_type"] == "cfg"
                   else op["limit"] >= desired["limit"])
    # Retain a shorter, still valid window inside a newly expanded one.
    covers_old = desired["start"] <= op["start"] and desired["end"] >= op["end"]
    if covers_old and safe_target and (
        fields(desired) == fields(op) or cooling
        or keep_profitable(desired.get("incumbent_gain", op["gain"]), desired["gain"])
    ):
        return None
    return desired


def _replace_owned(state: Record, desired: Record, now: datetime, cooling: bool) -> Transition:
    replacement = _replacement(state, desired, now, cooling)
    if replacement is None:
        return state, None
    op = state["operation"]
    start = datetime.fromisoformat(op["start"])
    if "cfg" in state["settings"] or cooling or (start <= now and replacement["start"] != op["start"]):
        return _pending(state, {"service": "delete_schedule", "schedule_id": state["owned"]}, now)
    return _pending(state, {"service": "update_schedule", "schedule_id": state["owned"],
                            "operation": replacement, **fields(replacement)}, now)


def _borrowed(state: Record, desired: Record | None, now: datetime, cooling: bool) -> Transition:
    """Always switch off before replacing or restoring a borrowed record."""
    ident = state["borrowed"]
    op = state["operation"]
    kind = op["schedule_type"]
    enabled = state["settings"][kind]
    if (desired and not state.get("withdrawing") and datetime.fromisoformat(op["end"]) > now
            and desired["schedule_type"] == kind):
        if _replacement(state, desired, now, cooling) is None:
            if enabled or cooling:
                return state, None
            return _pending(state, {"service": kind, "value": True}, now)
    state["withdrawing"] = True
    if enabled:
        return _pending(state, {"service": kind, "value": False}, now)
    row = state["original"]["records"][ident]
    return _pending(state, {"service": "update_schedule", "restore": ident,
                            "schedule_id": ident, **fields(row)}, now)


def transition(previous: Record, live: Record, desired: Record | None, now: datetime, *,
               release: bool, cooldown: float, self_profile: str, resume: bool = False) -> Transition:
    """Return durable next state and at most one mutation. Never blindly replay a create."""
    state = deepcopy(previous)
    if not state:
        if release or not desired:
            return {}, None
        state = {"original": deepcopy(live), "expected": live["records"], "settings": live["settings"],
                 "status": "requested"}
    state.setdefault("removed", [])
    state.setdefault("restored", [])
    original = state["original"]
    if (original["site"], original["zone"]) != (live["site"], live["zone"]):
        raise ValueError("Site or timezone changed")
    if state["settings"].keys() != live["settings"].keys():
        raise ValueError("Incompatible schedule snapshot")
    if release or (resume and state.get("manual")):
        state.update(rollback=True, release_requested=True)
    age = (now - datetime.fromisoformat(state["sent"])).total_seconds() if "sent" in state else float("inf")
    if pending := state.get("pending"):
        if not _confirmed(state, live, pending):
            if age > ACK_TIMEOUT or age < 0:
                state.update(status="recovering", reason="Unconfirmed schedule change", rollback=True)
                # Only repeat withdrawal of an unchanged Planner operation.
                deleting = (pending["service"] == "delete_schedule"
                            and pending["schedule_id"] == state.get("owned"))
                withdrawing = (state.get("borrowed") and state.get("withdrawing")
                               and (pending.get("restore") == state["borrowed"]
                                    or pending == {"service": state["operation"]["schedule_type"], "value": False}))
                if (age >= cooldown and (deleting or withdrawing)
                        and live["records"] == state["expected"] and live["settings"] == state["settings"]):
                    return _pending(state, pending, now)
            return state, None
        state.pop("reason", None)
        age = 0
    settings = live["settings"]
    if state["expected"] != live["records"] or state["settings"] != settings:
        _external_change(state, live)
    # A failed read or withdrawal can request rollback. It can never
    # substitute for an explicit Resume or release of a manual suspension.
    if state.get("manual") and not state.get("release_requested"):
        state.pop("rollback", None)
    release = bool(state.get("rollback"))
    if state.get("borrowed"):
        return _borrowed(state, None if release or state.get("manual") else desired, now, age < cooldown)
    if state.get("manual") and not release:
        if ident := state.get("owned"):
            return _pending(state, {"service": "delete_schedule", "schedule_id": ident}, now)
        return {**state, "status": "suspended"}, None
    if ident := state.get("owned"):
        op = state["operation"]
        if (not release and desired and datetime.fromisoformat(op["end"]) > now
                and desired["schedule_type"] == op["schedule_type"]):
            return _replace_owned(state, desired, now, age < cooldown)
        return _pending(state, {"service": "delete_schedule", "schedule_id": ident}, now)
    if release:
        for ident in state["removed"]:
            record = original["records"][ident]
            if ident not in state["restored"] and record["schedule_type"] not in state.get("superseded_families", []):
                return _pending(state, {"service": "add_schedule", "restore": ident, **record}, now)
        for key in (*LABEL, "grid", "profile"):
            if key not in settings:
                continue
            if key not in state.get("superseded_settings", []) and settings[key] != original["settings"][key]:
                return _pending(state, {"service": key, "value": original["settings"][key]}, now)
        return {}, None
    if not desired and not state.get("installed"):
        # A planned opportunity disappeared partway through takeover.
        state["rollback"] = True
    if not desired or age < cooldown:
        return state, None
    kind = desired["schedule_type"]
    if reason := blocker(live, kind, desired):
        return {**state, "status": "blocked", "reason": reason}, None
    if settings["profile"] != self_profile:
        return _pending(state, {"service": "profile", "value": self_profile}, now)
    if "cfg" in settings:
        for key in LABEL:
            if settings[key]:
                return _pending(state, {"service": key, "value": False}, now)
        for ident, record in live["records"].items():
            if record["schedule_type"] == kind:
                return _pending(state, {"service": "update_schedule", "schedule_id": ident, "borrow": True,
                                        "operation": desired, **fields(desired)}, now)
    elif live["records"]:
        ident = next(iter(live["records"]))
        if ident in state["removed"] or original["records"].get(ident) != live["records"][ident]:
            raise ValueError("Cannot remove a schedule without a matching original")
        return _pending(state, {"service": "delete_schedule", "schedule_id": ident}, now)
    return _pending(state, {"service": "add_schedule", "operation": desired, **fields(desired)}, now)
