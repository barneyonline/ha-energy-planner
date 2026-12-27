"""Energy Manager response contract. No live Home Assistant required."""

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.ha_energy_planner import battery_schedule_adapter as adapter

NOW = datetime.fromisoformat("2026-12-27T01:15:00+00:00")
WINDOW = {"schedule_type": "cfg", "start_time": "12:15", "end_time": "12:45", "days": [7], "limit": 80}
COMMAND = {**WINDOW, "external_id": "operation-1", "service": "add_schedule", "operation": {}}


def hass(result):
    return SimpleNamespace(services=SimpleNamespace(async_call=AsyncMock(return_value=result)))


@pytest.fixture
def report():
    return json.loads(Path("tests/fixtures/enphase/managed_inventory.json").read_text())


def test_inventory_and_proof(report):
    client = hass(report)
    inventory = asyncio.run(adapter.refresh(client, "site", NOW))
    client.services.async_call.assert_awaited_once_with(
        "enphase_ev", "refresh_battery_schedules", {"config_entry_id": "site"}, blocking=True, return_response=True
    )
    row, = inventory["families"]["cfg"]["schedules"]
    assert row["schedule_status"] == "active" and "status" not in row
    assert inventory["any_schedule_pending"] is False
    assert adapter.owned(row, "operation-1")
    assert not adapter.owned(row, "different")
    assert not adapter.owned({}, "operation-1")
    for key, value in (("owner", "other"), ("externally_modified", True), ("settings_write_completed", False),
                       ("ownership_verified", 1)):
        assert not adapter.owned({"ownership": {**row["ownership"], key: value}}, "operation-1")


def test_pending_and_unknown(report):
    report["any_schedule_pending"] = None
    family = report["families"]["cfg"]
    row = family["schedules"][0]
    row.update(status=None, enabled=None, limit=None, timezone=None, ownership=None)
    family.update(status=None, enabled=None)
    assert asyncio.run(adapter.refresh(hass(report), "site", NOW))["any_schedule_pending"] is None
    for target in (family, row):
        target["status"] = "pending"
        assert asyncio.run(adapter.refresh(hass(report), "site", NOW))["any_schedule_pending"] is True
        target["status"] = None


@pytest.mark.parametrize("override", [
    {"config_entry_id": "another"}, {"authoritative": False}, {"families": {}},
    {"supports_schedule_create_response": False}, {"supports_schedule_ownership": False},
    {"supports_schedule_refresh": False}, {"any_schedule_pending": 0},
    {"refreshed_at": (NOW - timedelta(minutes=4)).isoformat()},
    {"refreshed_at": (NOW + timedelta(minutes=4)).isoformat()},
])
def test_bad_inventory(report, override):
    with pytest.raises(ValueError):
        asyncio.run(adapter.refresh(hass({**report, **override}), "site", NOW))


def test_bad_family(report):
    family = report["families"]["cfg"]
    family["count"] = 2
    with pytest.raises(ValueError):
        asyncio.run(adapter.refresh(hass(report), "site", NOW))
    family["schedules"] *= 2
    with pytest.raises(ValueError):
        asyncio.run(adapter.refresh(hass(report), "site", NOW))


@pytest.mark.parametrize("override", [
    {"days": [True]}, {"days": [1, 1]}, {"schedule_type": "dtg"}, {"limit": 101}, {"enabled": 1},
    {"start_time": "24:00"}, {"schedule_id": ""}, {"status": 1}, {"ownership": True},
])
def test_bad_row(report, override):
    report["families"]["cfg"]["schedules"][0].update(override)
    with pytest.raises(ValueError):
        asyncio.run(adapter.refresh(hass(report), "site", NOW))


@pytest.mark.parametrize(("source", "ident", "verified"), [
    ("api_response", "53", True), ("existing", "53", True), ("inventory", "53", False), ("unresolved", None, False)
])
def test_tracked_create(source, ident, verified):
    response = {"schedule_id": ident, "schedule_type": "cfg", "id_source": source,
                "status": "pending" if ident else None, "ownership_verified": verified}
    client = hass(response)
    assert asyncio.run(adapter.create(client, "site", COMMAND)) == response
    client.services.async_call.assert_awaited_once_with(
        "enphase_ev", "add_schedule",
        {**WINDOW, "config_entry_id": "site", "owner": "ha_energy_planner", "external_id": "operation-1"},
        blocking=True, return_response=True,
    )


@pytest.mark.parametrize("override", [
    {"schedule_type": "dtg"}, {"id_source": "inventory"}, {"id_source": "unresolved"},
    {"id_source": "unknown"}, {"schedule_id": None}, {"ownership_verified": 1}, {"status": False},
])
def test_invalid_create_result(override):
    response = {"schedule_id": "53", "schedule_type": "cfg", "id_source": "api_response",
                "status": "pending", "ownership_verified": True, **override}
    with pytest.raises(ValueError):
        asyncio.run(adapter.create(hass(response), "site", COMMAND))


def test_no_unbound_calls():
    client = hass(None)
    with pytest.raises(ValueError):
        asyncio.run(adapter.refresh(client, "", NOW))
    with pytest.raises(ValueError):
        asyncio.run(adapter.create(client, "site", {**COMMAND, "external_id": ""}))
    client.services.async_call.assert_not_called()


def test_bounded_create(monkeypatch):
    client = hass(None)
    monkeypatch.setattr(adapter, "DEVICE_SERVICE_TIMEOUT_SECONDS", 0)

    async def blocked(*args, **kwargs):
        await asyncio.Event().wait()

    client.services.async_call.side_effect = blocked
    with pytest.raises(TimeoutError):
        asyncio.run(adapter.create(client, "site", COMMAND))


def test_validation_response_spellings_and_entry_identity():
    for result in json.loads(Path("tests/fixtures/enphase/validation.json").read_text()):
        client = hass(result)
        asyncio.run(adapter.validate(client, "site", {"cfg"}))
        client.services.async_call.assert_awaited_once_with(
            "enphase_ev", "validate_schedule", {"config_entry_id": "site", "schedule_type": "cfg"},
            blocking=True, return_response=True,
        )
        with pytest.raises(ValueError):
            asyncio.run(adapter.validate(hass({**result, "config_entry_id": "other"}), "site", {"cfg"}))
