"""Persistent confirmed calendar activity, independent of planning evidence."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import chain
from typing import Any

CALENDAR_HISTORY_RETENTION_DAYS = 365
CALENDAR_HISTORY_HARD_CAP = 1000


def calendar_records(
    value: Any,
    *,
    confirmed_only: bool = False,
) -> list[dict[str, str]]:
    """Read only valid, compact calendar records from a saved list."""
    if not isinstance(value, list):
        return []
    records = []
    for item in value:
        if not isinstance(item, dict):
            continue
        start, end = _timestamp(item.get("start")), _timestamp(item.get("end"))
        if start is None or end is None or end <= start:
            continue
        if not all(isinstance(item.get(key), str) and item[key] for key in ("uid", "summary")):
            continue
        record = {"start": start.isoformat(), "end": end.isoformat()}
        for key, byte_limit in (("uid", 255), ("summary", 255), ("location", 255), ("description", 4096)):
            text = item.get(key)
            if isinstance(text, str):
                record[key] = text.encode("utf-8")[:byte_limit].decode("utf-8", errors="ignore")
        confirmed = _timestamp(item.get("confirmed_start"))
        if confirmed is not None and confirmed == start:
            record["confirmed_start"] = confirmed.isoformat()
        if item.get("confirmed_action") == "true" and confirmed is not None and confirmed == start:
            record["confirmed_action"] = "true"
            record["summary"] = _confirmed_action_summary(record)
        if confirmed_only and not _confirmed_start(record):
            continue
        records.append(record)
    return records


def normalize_calendar_history(saved: Any, now: datetime) -> dict[str, list[dict[str, str]]]:
    """Normalize all legacy records before applying age and chronological count ceilings."""
    saved = saved if isinstance(saved, dict) else {}
    history = calendar_records(
        saved.get("history"),
        confirmed_only=True,
    )
    return {"history": _retained_history(history, now), "pending": calendar_records(saved.get("pending"))}


def calendar_feedback_recheck_delay(
    history: dict[str, list[dict[str, str]]], observations: list[dict[str, str]], now: datetime,
) -> timedelta:
    """Bound reuse of a no-op merge by window transitions and history retention."""
    delay = timedelta.max
    for record in chain(history["pending"], observations):
        for key in ("start", "end"):
            if (boundary := _timestamp(record.get(key))) is not None and boundary >= now:
                delay = min(delay, max(boundary - now, datetime.resolution))
    # Retention uses an inclusive cutoff. Calculate the elapsed time without
    # adding days to the stored timestamp, which can be near datetime.max.
    for record in history["history"]:
        end = datetime.fromisoformat(record["end"])
        delay = min(delay, end - now + timedelta(days=CALENDAR_HISTORY_RETENTION_DAYS) + datetime.resolution)
    return delay


def _retained_history(history: list[dict[str, str]], now: datetime) -> list[dict[str, str]]:
    """Keep recent confirmations with a hard ceiling for Store and UI work."""
    cutoff = now - timedelta(days=CALENDAR_HISTORY_RETENTION_DAYS)
    retained = [record for record in history if datetime.fromisoformat(record["end"]) >= cutoff]
    retained.sort(key=lambda item: item["start"])
    return retained[-CALENDAR_HISTORY_HARD_CAP:]


def _confirmed_action_summary(record: dict[str, str]) -> str:
    """Distinguish export confirmations, including already saved action history."""
    summary = record["summary"]
    if record.get("location") == "Climate" and summary.endswith(" (planned)"):
        return summary.removesuffix(" (planned)") + " (confirmed)"
    if record.get("location") == "Enphase Export Limit" and summary in {
        "Enphase Export Limit: Enabled — 0 W", "Enphase Export Limit: Disabled",
    }:
        return f"{summary} (confirmed)"
    return summary


def update_calendar_history(
    saved: Any, current: list[dict[str, str]], now: datetime,
    *, replace_plan: bool = True, location: str | None = None,
) -> dict[str, list[dict[str, str]]]:
    """Keep only confirmed activity as history; future plans remain provisional.

    A start must be observed independently of planned timing. Historical window
    ends remain estimates unless a discrete action was confirmed by its adapter.
    Confirmed history is retained for one year with a hard count ceiling.
    """
    normalized = normalize_calendar_history(saved, now)
    history = normalized["history"]
    previous_pending = normalized["pending"]
    current = calendar_records(current)
    if not replace_plan:
        # Observations may come from an older coordinator plan while the latest
        # plan is already persisted. They must never replace its command IDs or
        # future windows. A scoped feedback event can close its device's window;
        # an execution snapshot cannot infer a stop from an absent old-plan window.
        observed = [record for record in current if _confirmed_start(record)
                    and (location is None or record.get("location") == location)]
        if location is None:
            # An old execution can confirm the same phase with a shorter
            # forecast than the newly published plan. Keep its newer extent.
            for index, record in enumerate(observed):
                newer = next((saved_record for saved_record in previous_pending
                              if _same_confirmed_window(saved_record, record)
                              and datetime.fromisoformat(saved_record["end"]) > datetime.fromisoformat(record["end"])),
                             None)
                if newer is not None:
                    observed[index] = newer
        observed_locations = {record.get("location") for record in observed}
        current = observed + [
            record for record in previous_pending
            if not _confirmed_start(record) or (
                record.get("location") != location if location is not None
                else record.get("location") not in observed_locations
            )
        ]
    archived_ids = {record["uid"] for record in history}
    pending = [record for record in current if _confirmed_start(record) or record["uid"] not in archived_ids]
    # A confirmed phase may outlast its forecast end. Keep one entry for that
    # phase when a later plan extends it, even if an earlier end was archived.
    # History was filtered to confirmed records above; provisional pending
    # windows cannot supersede it and need not be compared with every record.
    confirmed_pending: dict[str, list[dict[str, str]]] = {}
    for record in pending:
        if _confirmed_start(record):
            confirmed_pending.setdefault(record["start"], []).append(record)
    history = [
        record for record in history
        if not any(_same_running_window(record, candidate, now)
                   for candidate in confirmed_pending.get(record["start"], ()))
    ]
    for previous in previous_pending:
        if not _confirmed_start(previous):
            continue
        start, end = datetime.fromisoformat(previous["start"]), datetime.fromisoformat(previous["end"])
        if any(_same_running_window(previous, candidate, now)
               for candidate in confirmed_pending.get(previous["start"], ())):
            continue
        if end <= now:
            _append_unique(history, previous)
        elif start < now:
            description = previous.get("description", "")
            description += "\n\nConfirmed activity. End time is estimated; no confirmed stop time was recorded."
            _append_unique(history, {
                **previous,
                "end": now.isoformat(),
                "description": description.encode("utf-8")[:4096].decode("utf-8", errors="ignore"),
            })
        # A replaced window that has not started is not historical activity.
    active = []
    for record in pending:
        if datetime.fromisoformat(record["end"]) <= now:
            _append_unique(history, record)
        else:
            active.append(record)
    return {"history": _retained_history(history, now), "pending": active}


def _append_unique(history: list[dict[str, str]], record: dict[str, str]) -> None:
    """Coalesce the same published window even if its plan ID changed."""
    if not _confirmed_start(record):
        return
    for index, previous in enumerate(history):
        if _same_confirmed_window(previous, record):
            if datetime.fromisoformat(previous["end"]) >= datetime.fromisoformat(record["end"]):
                return
            # Recovered feedback can extend an elapsed estimate for the same
            # phase. Replace its earlier representation rather than duplicate it.
            history.pop(index)
            break
    keys = ("start", "end", "summary", "location")
    if not any(
        all(previous.get(key) == record.get(key) for key in keys) for previous in history
    ):
        record = dict(record)
        if "End time is estimated" not in record.get("description", "") and not record.get("confirmed_action"):
            record["description"] = (
                "Confirmed activity. End time is estimated; no confirmed stop time was recorded.\n\n"
                + record.get("description", "")
            ).encode("utf-8")[:4096].decode("utf-8", errors="ignore")
        history.append(record)


def _confirmed_start(record: dict[str, str]) -> bool:
    return record.get("confirmed_start") == record["start"]


def _same_confirmed_window(previous: dict[str, str], current: dict[str, str]) -> bool:
    """Identify one continuous phase independently of its estimated end."""
    return (
        _confirmed_start(previous) and _confirmed_start(current)
        and not previous.get("confirmed_action") and not current.get("confirmed_action")
        and all(previous.get(key) == current.get(key) for key in ("start", "location"))
        and (previous.get("summary") == current.get("summary") or (
            previous.get("location") == "Climate" and previous["uid"] == current["uid"]
        ))
    )


def _same_running_window(previous: dict[str, str], current: dict[str, str], now: datetime) -> bool:
    """Match confirmed windows with an identical start while one is still running."""
    if (any(previous.get(key) != current.get(key) for key in ("summary", "location"))
            and not _same_confirmed_window(previous, current)):
        return False
    return datetime.fromisoformat(current["start"]) <= now < datetime.fromisoformat(current["end"])


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def confirm_calendar_action(saved: Any, outcome: dict[str, Any]) -> dict[str, Any]:
    """Retain discrete actions only after the device adapter confirmed success."""
    state = dict(saved) if isinstance(saved, dict) else {}
    # Charging windows need physical charging feedback, and HVAC phases need
    # committed ownership plus matching live mode, rather than service acceptance.
    confirmed = outcome.get("result") == "applied" or (
        outcome.get("kind") in {"release_hvac", "restore_export_limit", "restore_ai", "restore_ai_control"}
        and outcome.get("result") == "restored"
    )
    if not confirmed or outcome.get("kind") not in {
        "set_profile", "restore_ai", "ev_stop", "release_hvac", "set_export_limit", "disable_export_limit",
        "restore_export_limit", "restore_ai_control",
    }:
        return state
    start = _timestamp(outcome.get("attempted_at"))
    if start is None:
        return state
    normalized = normalize_calendar_history(state, start)
    history = normalized["history"]
    pending = normalized["pending"]
    restoring_export = outcome.get("kind") == "restore_export_limit"
    if restoring_export and any(record["uid"] == outcome.get("action_id") for record in history):
        return state
    # Restoration has no planned tariff window. Always derive its label from
    # confirmed readback rather than matching provisional intent.
    matches = [] if restoring_export else [record for record in pending if record["uid"] == outcome.get("action_id")]
    if not matches:
        fallback = _outcome_record(outcome, start)
        if fallback is not None:
            matches.append(fallback)
    for record in matches:
        record = {
            **record, "start": start.isoformat(), "end": (start + timedelta(seconds=1)).isoformat(),
            "confirmed_start": start.isoformat(), "confirmed_action": "true",
            "description": (
                "Confirmed device action. This entry marks execution, not a running duration.\n\n"
                + record.get("description", "")
            ).encode("utf-8")[:4096].decode("utf-8", errors="ignore"),
        }
        record["summary"] = _confirmed_action_summary(record)
        _append_unique(history, record)
    state["history"] = _retained_history(history, start)
    return state


def _outcome_record(outcome: dict[str, Any], start: datetime) -> dict[str, str] | None:
    """Recover a superseded plan's discrete event from its confirmed outcome."""
    plan_id, action_id = outcome.get("plan_id"), outcome.get("action_id")
    if outcome.get("kind") == "restore_export_limit":
        return _export_restore_record(outcome, start)
    if not isinstance(plan_id, str) or plan_id in {"", "manual"} or not isinstance(action_id, str) or not action_id:
        return None
    labels = {
        ("enphase_export_limit", "set_export_limit"): ("Enphase Export Limit", "Enabled — 0 W"),
        ("enphase_export_limit", "disable_export_limit"): ("Enphase Export Limit", "Disabled"),
        ("enphase", "set_profile"): ("Enphase", "Set Enphase profile"),
        ("enphase", "restore_ai"): ("Enphase", "Restore Enphase AI profile"),
        ("ev", "ev_stop"): ("EV", "Stop EV charging"),
        ("ev", "restore_ai_control"): ("EV", "Released charger control (confirmed)"),
        ("daikin", "release_hvac"): ("Climate", "Release climate control"),
        ("daikin", "restore_ai_control"): ("Climate", "Restored climate settings (confirmed)"),
    }
    asset, kind = outcome.get("asset"), outcome.get("kind")
    if not isinstance(asset, str) or not isinstance(kind, str) or (asset, kind) not in labels:
        return None
    location, summary = labels[(asset, kind)]
    if kind == "restore_ai" and outcome.get("result") == "restored":
        summary = "Restore Enphase profile (confirmed)"
    return calendar_records([{
        "uid": action_id, "summary": f"{location}: {summary}", "location": location,
        "start": start.isoformat(), "end": (start + timedelta(seconds=1)).isoformat(),
    }])[0]


def _export_restore_record(outcome: dict[str, Any], start: datetime) -> dict[str, str] | None:
    """Admit only state-changing export restoration, including manual recovery."""
    before, after = outcome.get("pre_state"), outcome.get("post_state")
    action_id = outcome.get("action_id")
    if (
        outcome.get("asset") != "enphase_export_limit" or outcome.get("result") != "restored"
        or not isinstance(action_id, str) or not action_id
        or not isinstance(before, dict) or "watts" not in before
        or not isinstance(after, dict) or "watts" not in after
    ):
        return None
    watts = after["watts"]
    if watts is not None and (type(watts) is not int or not 0 <= watts <= 100000):
        return None
    if all(before.get(key) == after.get(key) for key in ("watts", "slew_rate")):
        return None
    setting = "Disabled" if watts is None else f"Enabled — {watts} W"
    return calendar_records([{
        "uid": action_id, "summary": f"Enphase Export Limit: Restored {setting} (confirmed)",
        "location": "Enphase Export Limit",
        "start": start.isoformat(), "end": (start + timedelta(seconds=1)).isoformat(),
    }])[0]
