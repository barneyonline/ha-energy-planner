"""Time-aligned, out-of-sample forecast calibration helpers."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite
from operator import itemgetter
from statistics import median
from typing import Any

FORECAST_CALIBRATION_VERSION = 4
FORECAST_CALIBRATION_FIELDS = ("pv_forecast_kw",)
MIN_CALIBRATION_SAMPLES = 48
MIN_HOLDOUT_SAMPLES = 12
MIN_SAMPLE_SPAN = timedelta(hours=6)
MAX_OBSERVATION_SKEW = timedelta(seconds=90)
MAX_STORED_SAMPLES = 768
MAX_LEAD_BUCKETS_PER_TIMESTAMP = 4
MIN_FACTOR = 0.70
MAX_FACTOR = 1.30
MIN_UNCERTAINTY_FACTOR = 0.50
MAX_UNCERTAINTY_FACTOR = 1.50
MIN_HOLDOUT_IMPROVEMENT = 0.02
MAX_REASONABLE_LEGACY_COUNT = MAX_STORED_SAMPLES * 4


type _IndexedForecast = tuple[datetime, int, Mapping[str, Any]]


@dataclass(slots=True)
class _IndexedTrainingRows:
    source: list[Any]
    by_valid_at: list[_IndexedForecast]


def _training_slot_lists(snapshots: Iterable[Mapping[str, Any]]) -> Iterator[list[Any]]:
    for snapshot in snapshots:
        if snapshot.get("forecast_calibration_version") == FORECAST_CALIBRATION_VERSION:
            slots = snapshot.get("forecast_training_slots")
            if isinstance(slots, list):
                yield slots


class ForecastCalibrationIndex:
    """Index Store-owned training lists, which are replaced when rows change."""

    def __init__(self) -> None:
        self._rows: dict[int, _IndexedTrainingRows] = {}

    def retain(self, snapshots: Iterable[Mapping[str, Any]]) -> None:
        """Drop expired rows during a refresh without an eligible observation."""
        if not self._rows:
            return
        self._rows = {
            id(slots): record for slots in _training_slot_lists(snapshots)
            if (record := self._rows.get(id(slots))) is not None
        }

    def forecasts_near(
        self, snapshots: Iterable[Mapping[str, Any]], start: datetime, end: datetime,
    ) -> Iterator[tuple[datetime, Mapping[str, Any]]]:
        """Yield forecasts in Store order inside the observation time range."""
        retained: dict[int, _IndexedTrainingRows] = {}
        for slots in _training_slot_lists(snapshots):
            key = id(slots)
            record = self._rows.get(key)
            if record is None:
                rows = [
                    (valid_at, offset, slot) for offset, slot in enumerate(slots)
                    if isinstance(slot, Mapping) and (valid_at := _parse_datetime_or_none(slot.get("valid_at")))
                ]
                rows.sort(key=itemgetter(0))
                record = _IndexedTrainingRows(slots, rows)
            # Store replaces training lists when changing rows. Keeping the
            # list alive makes its identity safe until the history drops it.
            retained[key] = record
            rows = record.by_valid_at
            first = bisect_left(rows, -MAX_OBSERVATION_SKEW, key=lambda row: row[0] - start)
            last = bisect_right(rows, MAX_OBSERVATION_SKEW, lo=first, key=lambda row: row[0] - end)
            # Duplicate sample IDs keep the first valid forecast in Store order.
            for valid_at, _, slot in sorted(rows[first:last], key=itemgetter(1)):
                yield valid_at, slot
        self._rows = retained


def apply_forecast_calibration(
    values: Iterable[float | None],
    model: Mapping[str, Any] | None,
    field: str,
    *,
    interval_minutes: int = 5,
    lead_offset_minutes: float = 0.0,
    slot_lead_minutes: list[float] | None = None,
    uncertainty_mode: str | None = None,
) -> list[float | None]:
    """Adjust values with a proven expected or conservative lead-time factor."""
    calibration = dict((model or {}).get(field, {}))
    if calibration.get("model_version") != FORECAST_CALIBRATION_VERSION:
        return list(values)
    buckets = calibration.get("buckets")
    if not isinstance(buckets, Mapping):
        return list(values)
    adjusted: list[float | None] = []
    for index, value in enumerate(values):
        number = _finite_float_or_none(value)
        if number is None:
            adjusted.append(None)
            continue
        lead = (slot_lead_minutes[index] if slot_lead_minutes is not None
                else lead_offset_minutes + index * interval_minutes)
        bucket = buckets.get(str(max(int(lead // 30), 0)))
        calibration_enabled = (
            bucket.get("uncertainty_enabled", bucket.get("enabled"))
            if uncertainty_mode in {"lower", "upper"}
            else bucket.get("enabled")
        ) if isinstance(bucket, Mapping) else False
        if not isinstance(bucket, Mapping) or not calibration_enabled:
            adjusted.append(number)
            continue
        factor_key = "factor"
        if uncertainty_mode == "lower":
            factor_key = "lower_factor"
        elif uncertainty_mode == "upper":
            factor_key = "upper_factor"
        try:
            factor_value = float(bucket.get(factor_key, bucket.get("factor", 1.0)))
        except (TypeError, ValueError):
            adjusted.append(number)
            continue
        factor = (
            _bounded_uncertainty_factor(factor_value)
            if uncertainty_mode in {"lower", "upper"}
            else _bounded_factor(factor_value)
        ) if isfinite(factor_value) else 1.0
        adjusted.append(round(max(number * factor, 0.0), 4))
    return adjusted


def update_forecast_calibration(
    model: Mapping[str, Any] | None,
    snapshots: Iterable[Mapping[str, Any]],
    actuals: Mapping[str, Any],
    *,
    now: datetime,
    index: ForecastCalibrationIndex | None = None,
) -> tuple[dict[str, Any], bool]:
    """Update calibration using only forecasts paired to timestamped observations.

    A bare current value is deliberately not accepted: it cannot safely represent
    every overdue forecast slot.  Callers may provide one ``{value, observed_at}``
    mapping, a list of those mappings, or a Recorder-style timestamp/value map.
    """
    updated, changed = _migrate_calibration_model(model)
    observations = {
        field: _observations_for_field(actuals.get(field), now)
        for field in FORECAST_CALIBRATION_FIELDS
    }
    if not any(observations.values()):
        if index is not None:
            index.retain(snapshots)
        return updated, changed
    for field, field_observations in observations.items():
        if index is None:
            index = ForecastCalibrationIndex()
        sampled_at = _as_utc(now)
        calibration = dict(updated.get(field, {})) if isinstance(updated.get(field), Mapping) else {}
        processed_sample_ids = _processed_sample_ids(calibration.get("processed_sample_ids"))
        samples = _stored_samples(calibration.get("samples", []), field)
        seen = {str(sample["sample_id"]) for sample in samples}
        field_changed = False
        newly_processed_ids: set[str] = set()

        start = min(at for at, _ in field_observations)
        end = max(at for at, _ in field_observations)
        for valid_at, slot in index.forecasts_near(snapshots, start, end):
            if valid_at > sampled_at:
                continue
            issued_at = _parse_datetime_or_none(slot.get(f"{field}_issued_at", slot.get("issued_at")))
            if issued_at is None or issued_at > valid_at:
                continue
            observation = _nearest_observation(field_observations, valid_at)
            if observation is None or not _sample_valid(slot.get(field), observation[1]):
                continue
            lead_bucket = max(int((valid_at - issued_at).total_seconds() // 1800), 0)
            sample_id = f"{field}:{valid_at.isoformat()}:{lead_bucket}"
            processed_id = f"{observation[0].isoformat()}:{sample_id}"
            if sample_id in seen or processed_id in processed_sample_ids:
                continue
            samples.append(
                {
                    "sample_id": sample_id,
                    "valid_at": valid_at.isoformat(),
                    "lead_bucket": lead_bucket,
                    "forecast": round(float(slot[field]), 6),
                    "actual": round(observation[1], 6),
                }
            )
            seen.add(sample_id)
            newly_processed_ids.add(processed_id)
            changed = True
            field_changed = True

        if field_changed:
            rebuilt = _rebuild_model(_trim_samples(samples))
            processed_sample_ids.update(newly_processed_ids)
            rebuilt["processed_sample_ids"] = sorted(processed_sample_ids)[-MAX_STORED_SAMPLES:]
            updated[field] = rebuilt

    return updated, changed


def _migrate_calibration_model(
    model: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], bool]:
    """Discard legacy/unbounded counters and rebuild current fields from evidence."""
    updated = {
        key: dict(value) if isinstance(value, Mapping) else value
        for key, value in dict(model or {}).items()
    }
    changed = any(key not in FORECAST_CALIBRATION_FIELDS for key in updated)
    updated = {key: value for key, value in updated.items() if key in FORECAST_CALIBRATION_FIELDS}
    for field in FORECAST_CALIBRATION_FIELDS:
        value = updated.get(field)
        if value is None:
            continue
        if not isinstance(value, Mapping) or value.get("model_version") != FORECAST_CALIBRATION_VERSION:
            updated.pop(field, None)
            changed = True
            continue
        calibration = dict(value)
        samples = _trim_samples(_stored_samples(calibration.get("samples", []), field))
        raw_count = _non_negative_int(calibration.get("raw_sample_count"))
        sample_count = _non_negative_int(calibration.get("sample_count"))
        unique_sample_count = len({str(sample["valid_at"]) for sample in samples})
        if (
            raw_count > MAX_REASONABLE_LEGACY_COUNT
            or sample_count > MAX_REASONABLE_LEGACY_COUNT
            or raw_count != len(samples)
            or sample_count != unique_sample_count
        ):
            rebuilt = _rebuild_model(samples)
            processed = _processed_sample_ids(calibration.get("processed_sample_ids"))
            if processed:
                rebuilt["processed_sample_ids"] = sorted(processed)[-MAX_STORED_SAMPLES:]
            if samples:
                updated[field] = rebuilt
            else:
                updated.pop(field, None)
            changed = True
    return updated, changed


def _processed_sample_ids(value: Any) -> set[str]:
    """Return bounded observation-plus-lead identities already trained."""
    if not isinstance(value, list):
        return set()
    return {str(item) for item in value[-MAX_STORED_SAMPLES:] if isinstance(item, str) and item}


def _trim_samples(samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Bound storage without allowing lead buckets to evict distinct observations."""
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sample in sorted(samples, key=lambda item: (item["valid_at"], item["lead_bucket"])):
        grouped[str(sample["valid_at"])].append(sample)
    retained: list[dict[str, Any]] = []
    max_timestamps = MAX_STORED_SAMPLES // MAX_LEAD_BUCKETS_PER_TIMESTAMP
    for valid_at in sorted(grouped)[-max_timestamps:]:
        group = grouped[valid_at]
        if len(group) <= MAX_LEAD_BUCKETS_PER_TIMESTAMP:
            retained.extend(group)
            continue
        last = len(group) - 1
        retained.extend(
            group[round(index * last / (MAX_LEAD_BUCKETS_PER_TIMESTAMP - 1))]
            for index in range(MAX_LEAD_BUCKETS_PER_TIMESTAMP)
        )
    return retained


def _rebuild_model(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """Build and validate an independent robust factor for each lead bucket."""
    grouped_by_bucket: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for sample in samples:
        grouped_by_bucket[int(sample["lead_bucket"])].append(sample)
    buckets = {
        str(lead_bucket): _rebuild_bucket(bucket_samples)
        for lead_bucket, bucket_samples in sorted(grouped_by_bucket.items())
    }
    enabled_buckets = [bucket for bucket in buckets.values() if bucket["enabled"]]
    uncertainty_buckets = [bucket for bucket in buckets.values() if bucket["uncertainty_enabled"]]
    return {
        "model_version": FORECAST_CALIBRATION_VERSION,
        "sample_count": len({str(sample["valid_at"]) for sample in samples}),
        "raw_sample_count": len(samples),
        "factor": enabled_buckets[0]["factor"] if enabled_buckets else 1.0,
        "enabled": bool(enabled_buckets),
        "uncertainty_enabled": bool(uncertainty_buckets),
        "buckets": buckets,
        "samples": samples,
    }


def solar_holdout_mape_percent(model: Mapping[str, Any]) -> float | None:
    """Weight out-of-sample errors by valid times across solar forecast leads."""
    solar = model.get("pv_forecast_kw")
    buckets = solar.get("buckets") if isinstance(solar, Mapping) else None
    if not isinstance(buckets, Mapping):
        return None
    count = 0
    total = 0.0
    for bucket in buckets.values():
        if not isinstance(bucket, Mapping):
            continue
        key = "calibrated_abs_pct_error_sum" if bucket.get("enabled") is True else "raw_abs_pct_error_sum"
        error = bucket.get(key)
        samples = bucket.get("holdout_sample_count")
        if (isinstance(error, (int, float)) and not isinstance(error, bool) and 0 <= error < 1e12
                and type(samples) is int and 0 < samples <= MAX_STORED_SAMPLES):
            count += samples
            total += error
    return round(100 * total / count, 2) if count else None


def _rebuild_bucket(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """Train on earlier timestamps and score this lead bucket on a later holdout."""
    by_valid_at: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sample in samples:
        by_valid_at[str(sample["valid_at"])].append(sample)
    timestamp_groups = sorted(by_valid_at.items())
    unique_count = len(timestamp_groups)
    holdout_count = max(MIN_HOLDOUT_SAMPLES, unique_count // 4)
    split = max(unique_count - holdout_count, 0)
    training = timestamp_groups[:split]
    holdout = timestamp_groups[split:]

    training_ratios = [
        median(float(item["actual"]) / float(item["forecast"]) for item in group)
        for _valid_at, group in training
    ]
    factor = _bounded_factor(median(training_ratios)) if training_ratios else 1.0
    lower_factor = _bounded_uncertainty_factor(_percentile(training_ratios, 0.10)) if training_ratios else 1.0
    upper_factor = _bounded_uncertainty_factor(_percentile(training_ratios, 0.90)) if training_ratios else 1.0
    lower_factor = min(lower_factor, factor)
    upper_factor = max(upper_factor, factor)
    raw_errors = [_group_absolute_pct_error(group, 1.0) for _valid_at, group in holdout]
    calibrated_errors = [_group_absolute_pct_error(group, factor) for _valid_at, group in holdout]
    raw_error = sum(raw_errors)
    calibrated_error = sum(calibrated_errors)
    first_at = _parse_datetime_or_none(timestamp_groups[0][0]) if timestamp_groups else None
    last_at = _parse_datetime_or_none(timestamp_groups[-1][0]) if timestamp_groups else None
    sufficient_span = bool(first_at and last_at and last_at - first_at >= MIN_SAMPLE_SPAN)
    enabled = (
        unique_count >= MIN_CALIBRATION_SAMPLES
        and len(holdout) >= MIN_HOLDOUT_SAMPLES
        and sufficient_span
        and raw_error > 0
        and calibrated_error <= raw_error * (1.0 - MIN_HOLDOUT_IMPROVEMENT)
    )
    uncertainty_enabled = (
        unique_count >= MIN_CALIBRATION_SAMPLES
        and len(training) >= MIN_CALIBRATION_SAMPLES - holdout_count
        and sufficient_span
    )
    return {
        "sample_count": unique_count,
        "training_sample_count": len(training),
        "holdout_sample_count": len(holdout),
        "factor": factor,
        "lower_factor": lower_factor,
        "upper_factor": upper_factor,
        "raw_abs_pct_error_sum": round(raw_error, 6),
        "calibrated_abs_pct_error_sum": round(calibrated_error, 6),
        "enabled": enabled,
        "uncertainty_enabled": uncertainty_enabled,
    }


def _group_absolute_pct_error(group: list[dict[str, Any]], factor: float) -> float:
    forecasts = [float(item["forecast"]) for item in group]
    actual = median(float(item["actual"]) for item in group)
    forecast = median(forecasts) * factor
    return _absolute_pct_error(forecast, actual)


def _stored_samples(value: Any, field: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    valid: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping):
            continue
        valid_at = _parse_datetime_or_none(item.get("valid_at"))
        if valid_at is None or not _sample_valid(item.get("forecast"), item.get("actual")):
            continue
        try:
            lead_bucket = max(int(item.get("lead_bucket", 0)), 0)
        except (TypeError, ValueError):
            continue
        valid.append(
            {
                "sample_id": str(item.get("sample_id") or f"{field}:{valid_at.isoformat()}:{lead_bucket}"),
                "valid_at": valid_at.isoformat(),
                "lead_bucket": lead_bucket,
                "forecast": float(item["forecast"]),
                "actual": float(item["actual"]),
            }
        )
    return valid


def _observations_for_field(value: Any, now: datetime) -> list[tuple[datetime, float]]:
    candidates: list[Any]
    if isinstance(value, list):
        candidates = value
    elif isinstance(value, Mapping) and "value" not in value and "observed_at" not in value:
        candidates = [{"observed_at": timestamp, "value": observed} for timestamp, observed in value.items()]
    else:
        candidates = [value]
    observations: list[tuple[datetime, float]] = []
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        observed_at = _parse_datetime_or_none(candidate.get("observed_at"))
        observed = _finite_float_or_none(candidate.get("value"))
        if observed_at is None or observed is None or observed < 0 or observed_at > _as_utc(now):
            continue
        observations.append((observed_at, observed))
    return observations


def _nearest_observation(
    observations: list[tuple[datetime, float]], valid_at: datetime
) -> tuple[datetime, float] | None:
    if not observations:
        return None
    nearest = min(observations, key=lambda item: abs(item[0] - valid_at))
    return nearest if abs(nearest[0] - valid_at) <= MAX_OBSERVATION_SKEW else None


def _sample_valid(forecast: Any, actual: Any) -> bool:
    forecast_float = _finite_float_or_none(forecast)
    actual_float = _finite_float_or_none(actual)
    return forecast_float is not None and actual_float is not None and forecast_float > 0 and actual_float >= 0


def _absolute_pct_error(forecast: float, actual: float) -> float:
    denominator = max(abs(actual), 0.1)
    return abs(actual - forecast) / denominator


def _bounded_factor(value: float) -> float:
    if not isfinite(value):
        return 1.0
    return round(min(max(value, MIN_FACTOR), MAX_FACTOR), 4)


def _bounded_uncertainty_factor(value: float) -> float:
    if not isfinite(value):
        return 1.0
    return round(min(max(value, MIN_UNCERTAINTY_FACTOR), MAX_UNCERTAINTY_FACTOR), 4)


def _percentile(values: list[float], quantile: float) -> float:
    """Return a deterministic linearly interpolated percentile."""
    if not values:
        return 1.0
    ordered = sorted(values)
    position = min(max(quantile, 0.0), 1.0) * (len(ordered) - 1)
    lower_index = int(position)
    upper_index = min(lower_index + 1, len(ordered) - 1)
    fraction = position - lower_index
    return ordered[lower_index] + (ordered[upper_index] - ordered[lower_index]) * fraction


def _finite_float_or_none(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) else None


def _non_negative_int(value: Any) -> int:
    """Return a defensive non-negative persisted counter."""
    try:
        return max(int(value), 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _parse_datetime_or_none(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _as_utc(value)
    if not isinstance(value, str):
        return None
    try:
        return _as_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
