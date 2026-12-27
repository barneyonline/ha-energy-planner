"""Bounded response-bearing Energy Manager actions for Enphase battery schedules."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from time import monotonic
from typing import Any

from homeassistant.core import HomeAssistant

from .adapter_helpers import DEVICE_SERVICE_TIMEOUT_SECONDS
from .battery_schedules import ACK_TIMEOUT, fields
from .const import DOMAIN

Record = dict[str, Any]
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_FAMILIES = {"cfg", "dtg", "rbd"}


def _identifier(value: object) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


async def _action(hass: HomeAssistant, entry: str, service: str, data: Record) -> Record:
    # Energy Manager binds the site via the config entry and does not echo it.
    if not entry.strip():
        raise ValueError("Missing Energy Manager entry")
    async with asyncio.timeout(DEVICE_SERVICE_TIMEOUT_SECONDS):
        result = await hass.services.async_call(
            "enphase_ev", service, {"config_entry_id": entry, **data}, blocking=True, return_response=True
        )
    if not isinstance(result, dict) or result.get("config_entry_id", entry) != entry:
        raise ValueError("Invalid Energy Manager response")
    return result


async def validate(hass: HomeAssistant, entry: str, kinds: set[str]) -> None:
    """Confirm eligibility for all dependent operations before takeover."""
    async with asyncio.timeout(30):
        for kind in sorted(kinds):
            result = await _action(hass, entry, "validate_schedule", {"schedule_type": kind})
            if result.get("valid", result.get("isValid")) is not True:
                raise ValueError("Enphase did not confirm schedule eligibility")


def owned(row: Record, external_id: str) -> bool:
    """Only completed, unmodified and verified writes prove control."""
    proof = row.get("ownership")
    return (
        isinstance(proof, dict)
        and _identifier(external_id)
        and proof.get("owner") == DOMAIN
        and proof.get("external_id") == external_id
        and proof.get("ownership_verified") is True
        and proof.get("externally_modified") is False
        and proof.get("settings_write_completed") is True
    )


def _flags(item: Record) -> bool:
    return type(item["enabled"]) in (bool, type(None)) and type(item["status"]) in (str, type(None))


def _row(row: Record, family: str, seen: set[str]) -> Record:
    sid, days = row["schedule_id"], row["days"]
    if (
        not _identifier(sid) or sid in seen or row["schedule_type"] != family or not _flags(row)
        or type(row["ownership"]) not in (dict, type(None))
        or type(row["timezone"]) not in (str, type(None))
        or not isinstance(days, list) or not days
        or any(type(day) is not int or not 1 <= day <= 7 for day in days)
        or len(set(days)) != len(days)
        or not all(_CLOCK.fullmatch(row[key]) for key in ("start_time", "end_time"))
        or row["start_time"] == row["end_time"]
        or (row["limit"] is not None and (type(row["limit"]) is not int or not 0 <= row["limit"] <= 100))
    ):
        raise ValueError("Invalid battery schedule")
    seen.add(sid)
    return {**fields(row), "schedule_id": sid, "schedule_status": row["status"],
            "enabled": row["enabled"], "timezone": row["timezone"], "ownership": row["ownership"]}


async def refresh(hass: HomeAssistant, entry: str, now: datetime) -> Record:
    """Read every family together, retaining unknown and pending values."""
    started = monotonic()
    result = await _action(hass, entry, "refresh_battery_schedules", {})
    elapsed = monotonic() - started
    age = (now - datetime.fromisoformat(result["refreshed_at"])).total_seconds() + elapsed
    families = result["families"]
    pending = result["any_schedule_pending"]
    if (
        result.get("authoritative") is not True or not -2 <= age <= ACK_TIMEOUT
        or result.get("supports_schedule_refresh") is not True
        or result.get("supports_schedule_create_response") is not True
        or result.get("supports_schedule_ownership") is not True
        or type(pending) not in (bool, type(None))
        or not isinstance(families, dict) or families.keys() != _FAMILIES
    ):
        raise ValueError("Missing or stale authoritative battery inventory")
    seen: set[str] = set()
    normalized = {}
    for key, family in families.items():
        rows = family["schedules"]
        if (
            not _flags(family) or not isinstance(rows, list)
            or type(family["count"]) is not int or family["count"] != len(rows)
        ):
            raise ValueError("Invalid battery schedule family")
        normalized[key] = {**family, "schedules": [_row(row, key, seen) for row in rows]}
        if family["status"] == "pending" or any(row["status"] == "pending" for row in rows):
            pending = True
    return {**result, "families": normalized, "any_schedule_pending": pending}


async def create(hass: HomeAssistant, entry: str, command: Record) -> Record:
    """Use the persisted operation key. A candidate from inventory never proves ownership."""
    if not _identifier(command["external_id"]) or command["schedule_type"] not in _FAMILIES:
        raise ValueError("Invalid tracked schedule request")
    result = await _action(hass, entry, "add_schedule", {
        **fields(command), "owner": DOMAIN, "external_id": command["external_id"],
    })
    source, sid, verified = result["id_source"], result["schedule_id"], result["ownership_verified"]
    if (
        result["schedule_type"] != command["schedule_type"]
        or source not in ("api_response", "inventory", "existing", "unresolved")
        or (sid is not None if source == "unresolved" else not _identifier(sid))
        or type(verified) is not bool or (verified and source not in ("api_response", "existing"))
        or type(result["status"]) not in (str, type(None))
    ):
        raise ValueError("Invalid tracked schedule response")
    return result
