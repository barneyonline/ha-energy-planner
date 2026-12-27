"""Schedule evidence survives reload without allowing malformed ownership to appear idle."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.ha_energy_planner import storage
from custom_components.ha_energy_planner.sensor import _optimisation

ROW = {"schedule_type": "cfg", "limit": 50, "days": [4], "start_time": "00:00", "end_time": "00:05"}
SETTINGS = {"grid": False, "profile": "Self"}
BASE = {"original": {"site": "entry/site", "zone": "UTC", "settings": SETTINGS, "records": {}},
        "expected": {"own": ROW}, "settings": SETTINGS, "status": "confirmed"}
OPERATION = {"start": "2026-12-24T00:00:00+00:00", "end": "2026-12-24T00:05:00+00:00",
             **ROW, "gain": .1}
OWNED = {**BASE, "owned": "own", "operation": OPERATION}
PENDING = {**OWNED, "sent": OPERATION["start"], "status": "pending"}
ADD = {"service": "add_schedule", "operation": OPERATION, **ROW}


ORIGINAL = {**BASE["original"], "records": {"old": ROW}}
ROLLBACK = {**BASE, "original": ORIGINAL, "expected": {}, "removed": ["old"], "rollback": True,
            "sent": OPERATION["start"]}
RESTORE = {"service": "add_schedule", "restore": "old", **ROW}


@pytest.mark.parametrize("changes", [
    {"removed": []}, {"restored": ["old"]}, {"expected": {"old": ROW}},
    {"expected": {"new": ROW, "duplicate": ROW}, "restored": ["old"]},
    {"superseded_families": ["cfg"]},
    {"original": {}}, {"original": {**ORIGINAL, "settings": {"grid": "off", "profile": "Self"}}},
    {"settings": {**SETTINGS, "profile": "unknown"}},
    {"original": {**ORIGINAL, "records": {"old": {**ROW, "service": "delete_schedule"}}}},
    {"original": {**ORIGINAL, "records": {"old": {**ROW, "days": [8]}}}},
    {"original": {**ORIGINAL, "records": {"old": {}}}},
    {"removed": ["other"]}, {"removed": ["old", "old"]}, {"removed": "old"}, {"restored": ["other"]},
    {"superseded_settings": ["other"]}, {"superseded_families": [None]},
    {"pending": RESTORE, "restored": ["old"]}, {"pending": {**RESTORE, "limit": 60}},
    {"pending": RESTORE, "removed": []},
    {"pending": {"service": "delete_schedule", "schedule_id": "old"}, "expected": {"old": ROW}},
])
def test_unsafe_restore_is_quarantined(changes):
    journal = {**ROLLBACK, **changes}
    assert storage._recover_schedule(journal)["retained"] == journal


def test_restore_snapshot_round_trip():
    for journal in (ROLLBACK, {**ROLLBACK, "pending": RESTORE},
                    {**ROLLBACK, "restored": ["old"], "expected": {"new": ROW}},
                    {**ROLLBACK, "superseded_families": ["cfg"], "removed": [], "manual": True},
                    {**ROLLBACK, "removed": [], "expected": {"old": ROW},
                     "pending": {"service": "delete_schedule", "schedule_id": "old"}}):
        assert storage._recover_schedule(journal) == journal


@pytest.mark.parametrize("raw", [BASE, None, [], False, ["invalid"], {"status": "unknown"},
                                 {**OWNED, "expected": {"own": {}}},
                                 {**OWNED, "expected": {"own": {**ROW, "days": [3]}}},
                                 {**PENDING, "pending": []},
                                 {**PENDING, "pending": {"service": "delete_schedule", "schedule_id": "other"}},
                                 {**PENDING, "pending": {**ADD, "service": "update_schedule", "schedule_id": "other"}},
                                 {**PENDING, "pending": {**ADD, "restore": "unknown"}},
                                 {**BASE, "expected": {}, "sent": OPERATION["start"], "pending": {**ADD, "limit": 55}},
                                 {**BASE, "owned": "own"}, {**BASE, "operation": []},
                                 {**BASE, "operation": OPERATION, "owned": "other"},
                                 {**BASE, "operation": {**OPERATION, "start": "bad"}}])
def test_malformed_schedule_is_quarantined(monkeypatch, raw):
    source = {"battery_schedule": raw}
    backend = SimpleNamespace(async_load=AsyncMock(return_value=source), async_save=AsyncMock())
    monkeypatch.setattr(storage, "Store", lambda *args, **kwargs: backend)
    store = storage.PlannerStore(None)
    assert not asyncio.run(store.async_remove_if_safe())
    asyncio.run(store.async_load())
    journal = store.data["battery_schedule"]
    assert journal["status"] == "recovering" and journal["rollback"]
    assert journal["retained"] == raw
    assert storage._recover_schedule(journal) == journal
    owner = SimpleNamespace(store=store, options={}, data=None)
    assert "retained" not in _optimisation(owner)


def test_schedule_reload():
    outcome = {"status": "completed", "operation": "cfg"}
    journal = {**BASE, "operation": OPERATION, "owned": "own", "last_outcome": outcome}
    for saved in ({}, {**BASE, "expected": {}}, journal,
                  {**PENDING, "pending": {"service": "delete_schedule", "schedule_id": "own"}},
                  {**PENDING, "pending": {**ADD, "service": "update_schedule", "schedule_id": "own"}},
                  {**BASE, "expected": {}, "sent": OPERATION["start"], "pending": ADD},
                  {**BASE, "expected": {}, "sent": OPERATION["start"],
                   "pending": {"service": "profile", "value": "Self"}}):
        assert storage._recover_schedule(saved) == saved
    store = SimpleNamespace(data={"battery_schedule": journal})
    assert _optimisation(SimpleNamespace(store=store, options={}, data=None))["last_outcome"] == outcome


def test_export_preview_keeps_power_and_replacement_cost():
    window = {"operation": "dtg", "net_grid_kw": 2, "replacement_import_cost": .1}
    advice = {"windows": [window, {**window, "intervals": []}], "execution_blocker": ""}
    owner = SimpleNamespace(store=SimpleNamespace(data={}), options={"enphase_battery_export_control_enabled": True},
                            data=SimpleNamespace(decision_audit={"battery_export": advice}))
    preview = _optimisation(owner)
    assert preview["status"] == "export_planned"
    assert preview["windows"] == advice["windows"]


def test_reused_id_requires_receipt_and_cannot_also_count_as_restored():
    journal = {**OWNED, "original": {**BASE["original"], "records": {"own": ROW}}}
    assert storage._recover_schedule(journal)["retained"] == journal
    reused = {**journal, "removed": ["own"]}
    assert storage._recover_schedule(reused) == reused
    ambiguous = {**reused, "restored": ["own"]}
    assert storage._recover_schedule(ambiguous)["retained"] == ambiguous
    manual = {**ROLLBACK, "manual": True, "superseded_families": ["cfg"], "restored": ["old"],
              "expected": {"manual": ROW}}
    assert storage._recover_schedule(manual) == manual
