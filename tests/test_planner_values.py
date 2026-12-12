"""Contracts shared by the forecast and configuration parsers."""

from datetime import UTC, datetime, timedelta

from custom_components.ha_energy_planner.planner_values import (
    finite_float,
    parse_datetime,
    parse_utc_datetime,
    split_entity_ids,
    split_entity_values,
)


def test_forecast_and_persisted_timestamps_keep_distinct_timezone_rules() -> None:
    local = "2026-12-12T01:30:00"
    assert parse_datetime(local) == datetime(2026, 12, 12, 1, 30)
    assert parse_utc_datetime(local) == datetime(2026, 12, 12, 1, 30, tzinfo=UTC)
    offset = local + "+11:00"
    source = parse_datetime(offset)
    assert source is not None and source.utcoffset() == timedelta(hours=11)
    stored = parse_utc_datetime(offset)
    assert stored == datetime(2026, 12, 11, 14, 30, tzinfo=UTC)
    assert stored.tzinfo is UTC


def test_only_entity_id_consumers_discard_incomplete_mappings() -> None:
    for raw in (" sensor.one , missing, ,switch.two", [" sensor.one ", "missing", "", "switch.two"]):
        assert split_entity_values(raw) == ["sensor.one", "missing", "switch.two"]
        assert split_entity_ids(raw) == ["sensor.one", "switch.two"]

    for invalid in (None, 123):
        assert split_entity_values(invalid) == []
        assert split_entity_ids(invalid) == []


def test_datetime_parsers_accept_existing_dates_and_reject_invalid_values() -> None:
    now = datetime(2026, 12, 12, tzinfo=UTC)
    assert parse_datetime(now) is now
    assert parse_utc_datetime(now) == now
    for invalid in (123, "bad"):
        assert parse_datetime(invalid) is None
        assert parse_utc_datetime(invalid) is None


def test_finite_float_rejects_invalid_nonfinite_and_oversized_values() -> None:
    for invalid in ("bad", "nan", 10**400):
        assert finite_float(invalid) is None
