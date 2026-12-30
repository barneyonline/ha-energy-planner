"""Bounded climate learning with chronological validation and no HA I/O."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict
from datetime import datetime, timedelta
from math import ceil, fsum
from statistics import mean
from typing import Any
from zoneinfo import ZoneInfo

from .climate_inputs import finite, instant
from .climate_models import (
    BASELINE_VERSION,
    HISTORY_DAYS,
    MAX_ENERGY_ERROR,
    MAX_OBSERVATIONS,
    MAX_TEMPERATURE_MAE,
    MAX_TEMPERATURE_P90,
    MIN_ACTIVE_EPISODES,
    MIN_ACTIVE_POWER_KW,
    MIN_ACTIVE_RECALL,
    MIN_HISTORY_DAYS,
    MIN_STATE_ACCURACY,
    MIN_VALIDATION_WINDOWS,
    OBSERVATION_MINUTES,
    PHYSICAL_VERSION,
    VALIDATION_VERSION,
    BaselinePrediction,
    ValidationResult,
)
from .models import DecisionContext
from .zone_temperature import temperatures

OBSERVATION_HOURS = OBSERVATION_MINUTES / 60

MIN_NEIGHBOURS = 5
MAX_NEIGHBOURS = 32
MIN_PHYSICAL_SAMPLES = 20
NORMAL_TEMPERATURE_RESOLUTION_C = 0.25
NORMAL_HISTORY_WINDOW_MINUTES = 90


def quantile(values: list[float], fraction: float) -> float:
    """Deterministic empirical nearest-rank quantile."""
    ordered = sorted(values)
    return ordered[min(max(ceil(len(ordered) * fraction) - 1, 0), len(ordered) - 1)] if ordered else 0.0


def rebind_climate_timing_identity(state: dict[str, Any], identity: str, legacy: str) -> dict[str, Any]:
    """Carry observations forward when only the timing part of the identity changed."""
    if state.get("identity") != legacy or identity == legacy:
        return state
    updated = {**state, "identity": identity}
    model = state.get("model")
    if isinstance(model, dict) and model.get("identity") == legacy:
        updated["model"] = {**model, "identity": identity}
    return updated


def feedback_reading(row: dict[str, Any]) -> dict[str, Any]:
    """Use the first qualifying sensor report without modifying the learning sample."""
    return {**row, **row.get("feedback_sample", {})}


def observed_temperature(row: dict[str, Any], zone: str | None) -> float | None:
    """Exclude cached or undated readings from measured preparation outcomes."""
    room = row.get("zones", {}).get(zone, {}) if zone else row
    report = instant(room.get("temperature_source", {}).get("updated_at") if zone else row.get("head_reported_at"))
    bucket = instant(row.get("at"))
    sampled = instant(row.get("sampled_at"))
    phase_start = instant(row.get("phase_started_at"))
    if (
        report is None
        or bucket is None
        or sampled is None
        or not bucket <= report <= sampled
        or phase_start is not None
        and report < phase_start
    ):
        return None
    return finite(room.get("temperature"))


def observe(state: dict[str, Any], context: DecisionContext, rest_minutes: int) -> dict[str, Any]:
    """Collect five-minute measurements, explicitly marking intervention washout."""
    identity = context.climate_inputs.get("identity")
    comfort_signature = json.dumps(
        [
            context.occupied_temperature_low_c,
            context.occupied_temperature_high_c,
            {
                key: {field: room.get(field) for field in ("low", "high", "maximum_humidity")}
                for key, room in context.climate_inputs.get("zones", {}).items()
            },
        ],
        sort_keys=True,
        default=str,
    )

    if state.get("identity") != identity or state.get("comfort_signature") != comfort_signature:
        state = {"identity": identity, "ever_active": bool(state.get("ever_active"))}
    else:
        state = dict(state)
    power_type = context.climate_inputs.get("power_source_type", "unknown")
    if state.get("power_source_type", "unknown") != power_type:
        state["power_evidence_after"] = context.created_at.isoformat()
        for key in ("model", "modes", "scheduled", "observation_until", "observation_prediction"):
            state.pop(key, None)
    state["power_source_type"] = power_type
    state["power_source_reason"] = context.climate_inputs.get("power_source_reason")
    state["power_source_conflict"] = context.climate_inputs.get("power_source_conflict", False)
    state["record_version"] = 2
    state["comfort_signature"] = comfort_signature
    now = context.created_at
    bucket = now.replace(minute=now.minute - now.minute % OBSERVATION_MINUTES, second=0, microsecond=0)
    owned = bool(context.hvac_control and set(context.hvac_control) != {"released_until"})
    manual = any(
        o.kind == "manual_hvac" and (o.expires_at is None or now < o.expires_at) for o in context.active_overrides
    )
    if owned or manual:
        state["normal_after"] = (now + timedelta(minutes=rest_minutes)).isoformat()
    normal_after = instant(state.get("normal_after"))
    provenance = (
        "planner" if owned else "manual" if manual else ("washout" if normal_after and now < normal_after else "normal")
    )
    rows = [
        dict(row)
        for row in state.get("observations", [])
        if isinstance(row, dict) and (at := instant(row.get("at"))) and now - timedelta(days=HISTORY_DAYS) <= at <= now
    ]
    last = instant(rows[-1].get("at")) if rows else None
    # The first refresh without ownership is the earliest proven release time.
    if rows and rows[-1].get("preparation_target_c") is not None and not owned and not manual:
        rows[-1].setdefault("release_observed_at", now.isoformat())
    # A command or manual change inside an already sampled bucket contaminates
    # the whole interval, even though its first sample preceded the intervention.
    # Washout cannot turn a pre-release reading into evidence of the temperature after release.
    if (
        last == bucket
        and provenance != "normal"
        and not (provenance == "washout" and rows[-1].get("provenance") in ("planner", "manual"))
    ):
        rows[-1]["provenance"] = provenance
    control = context.hvac_control
    is_coast_phase = control.get("phase") in {"pre_peak_coast", "peak_coast"}
    confirmed = (
        control.get("main_state_committed") is True
        and not manual
        and not control.get("command_confirmation")
        and not control.get("pending_restore")
        and not control.get("required_evidence_lost")
    )
    temperature_sample = {
        "sampled_at": now.isoformat(),
        "temperature": context.current_hvac_temperature_c,
        "head_reported_at": context.climate_inputs.get("head_reported_at"),
        "zones": context.climate_inputs.get("zones", {}),
    }
    values = [
        context.current_hvac_temperature_c,
        context.current_outdoor_temperature_c,
        context.current_hvac_power_kw,
        context.occupied_temperature_low_c,
        context.occupied_temperature_high_c,
    ]
    if (
        all(finite(value) is not None for value in values)
        and not context.input_issues
        and context.current_hvac_mode in {"heat", "cool", "off"}
        and str(context.occupancy_state) in {"occupied", "away"}
        and (last is None or bucket - last >= timedelta(minutes=OBSERVATION_MINUTES))
    ):
        rows.append(
            {
                "at": bucket.isoformat(),
                **temperature_sample,
                "outdoor": values[1],
                "power_kw": values[2],
                "power_source_type": power_type,
                "record_version": 2,
                "low": values[3],
                "high": values[4],
                "mode": context.current_hvac_mode,
                "occupied": str(context.occupancy_state),
                "target": context.climate_inputs.get("target"),
                "provenance": provenance,
                "humidity": context.climate_inputs.get("humidity"),
                "outdoor_humidity": context.climate_inputs.get("outdoor_humidity"),
                "irradiance": context.climate_inputs.get("irradiance"),
            }
        )
        phase_start = instant(control.get("phase_started_at"))
        if not owned and len(rows) > 1:
            phase_start = instant(rows[-2].get("release_observed_at"))
        if phase_start is not None:
            rows[-1]["phase_started_at"] = phase_start.isoformat()
    if (
        rows
        and rows[-1]["at"] == bucket.isoformat()
        and confirmed
        and not context.input_issues
        and "preparation_target_c" not in rows[-1]
        and not rows[-1].get("coasting")
    ):
        if last == bucket:
            # The original learning sample can predate confirmation or even the mode switch.
            started = instant(control.get("phase_started_at")) or now
            rows[-1]["feedback_sample"] = {**temperature_sample, "mode": context.current_hvac_mode}
            rows[-1]["phase_started_at"] = started.isoformat()
        if is_coast_phase:
            rows[-1]["coasting"] = True
        if control.get("phase") == "preconditioning" and control.get("mode") == context.current_hvac_mode:
            rows[-1]["preparation_target_c"] = finite(control.get("precondition_target"))
    # Keep the learning row intact while sensors catch up after a phase transition.
    if last == bucket and not manual and not context.input_issues:
        sample = rows[-1]
        coasting = confirmed and is_coast_phase
        if (
            sample.get("preparation_target_c") is not None
            and "transition_sample" not in sample
            and (coasting or not owned)
        ):
            boundary = instant(control.get("phase_started_at") if coasting else sample.get("release_observed_at"))
            endpoint = {
                **temperature_sample,
                "at": bucket.isoformat(),
                "coasting": coasting,
                "phase_started_at": (boundary or now).isoformat(),
                "provenance": provenance,
            }
            if all(observed_temperature(endpoint, zone) is not None for zone in (temperatures(context) or [None])):
                sample["transition_sample"] = endpoint
        continuing = (
            sample.get("preparation_target_c") is not None
            and control.get("phase") == "preconditioning"
            or sample.get("coasting")
            and is_coast_phase
        )
        released = not owned and len(rows) > 1 and rows[-2].get("release_observed_at")
        same_phase = instant(sample.get("phase_started_at")) == instant(control.get("phase_started_at"))
        previous = feedback_reading(sample)
        same_command = previous.get("mode") == context.current_hvac_mode and sample.get(
            "preparation_target_c"
        ) == finite(control.get("precondition_target"))
        if released or (continuing and confirmed and same_phase and (sample.get("coasting") or same_command)):
            if any(observed_temperature(previous, zone) is None for zone in (temperatures(context) or [None])):
                sample["feedback_sample"] = {**temperature_sample, "mode": context.current_hvac_mode}
    state["observations"] = rows[-MAX_OBSERVATIONS:]
    finish_observation(state, rows, now)
    return state


def neighbours(
    rows: list[dict[str, Any]] | NormalHistoryIndex,
    sample: dict[str, Any],
    timezone: str,
) -> BaselinePrediction | None:
    """Match only earlier, normal-operation measurements in comparable conditions."""
    at = instant(sample.get("at"))
    if at is None:
        return None
    local = at.astimezone(ZoneInfo(timezone))
    matches: list[tuple[float, dict[str, Any]]] = []
    sample = {**sample, "temperature": normal_temperature(float(sample["temperature"]))}
    for row in normal_history_for_slot(rows, sample, timezone):
        other = instant(row["at"])
        assert other is not None
        other = other.astimezone(ZoneInfo(timezone))
        minutes = _clock_distance_minutes(other, local)
        outdoor = abs(float(row["outdoor"]) - float(sample["outdoor"]))
        relative = abs(
            (float(row["temperature"]) - float(row["low"])) - (float(sample["temperature"]) - float(sample["low"]))
        )
        if relative <= 2:
            matches.append((minutes / 90 + outdoor / 5 + relative / 2, row))
    matches.sort(key=lambda pair: (pair[0], str(pair[1]["at"])))
    selected = matches[:MAX_NEIGHBOURS]
    if len(selected) < MIN_NEIGHBOURS:
        return None
    weights = [1 / (0.1 + distance) for distance, _ in selected]
    powers = [max(float(row["power_kw"]), 0.0) for _, row in selected]
    target_pairs = [(weight, finite(row.get("target"))) for weight, (_, row) in zip(weights, selected, strict=True)]
    targets = [(weight, value) for weight, value in target_pairs if value is not None]
    # Retain the validated thermostat-mode prediction for thermal simulation.
    # Only a majority of active observations can authorize shifting that load.
    mode_weights: dict[str, float] = {}
    demand_votes: list[float] = []
    for weight, (_, row) in zip(weights, selected, strict=True):
        mode = str(row["mode"])
        demand_votes.append(-weight if _effective_mode(row) == "off" else weight)
        mode_weights[mode] = mode_weights.get(mode, 0.0) + weight
    predicted_mode = max(mode_weights, key=lambda mode: (mode_weights[mode], mode))
    return BaselinePrediction(
        sum(w * p for w, p in zip(weights, powers, strict=True)) / sum(weights),
        quantile(powers, 0.9),
        sum(w * t for w, t in targets) / sum(w for w, _ in targets) if targets else None,
        sum(w for w, p in zip(weights, powers, strict=True) if p >= MIN_ACTIVE_POWER_KW) / sum(weights),
        len(selected),
        predicted_mode,
        predicted_mode if fsum(demand_votes) > 0 else "off",
    )


def ridge(features: list[list[float]], targets: list[float]) -> list[float] | None:
    """Solve a small regularized normal system using pivoted elimination."""
    if not features or len(features) != len(targets):
        return None
    width = len(features[0])
    matrix = [
        [sum(row[i] * row[j] for row in features) + (0.01 if i == j else 0.0) for j in range(width)]
        + [sum(row[i] * y for row, y in zip(features, targets, strict=True))]
        for i in range(width)
    ]
    for column in range(width):
        pivot = max(range(column, width), key=lambda index: abs(matrix[index][column]))
        matrix[column], matrix[pivot] = matrix[pivot], matrix[column]
        scale = matrix[column][column]
        if abs(scale) < 1e-12:
            return None
        matrix[column] = [value / scale for value in matrix[column]]
        for index in range(width):
            if index != column:
                factor = matrix[index][column]
                matrix[index] = [a - factor * b for a, b in zip(matrix[index], matrix[column], strict=True)]
    result = [row[-1] for row in matrix]
    return result if all(finite(value) is not None for value in result) else None


def physical_features(row: dict[str, Any], *, enhanced: bool = False) -> list[float]:
    """Temperature gradient and electrical power, optionally solar and active zones."""
    result = [float(row["outdoor"]) - float(row["temperature"]), float(row["power_kw"])]
    if enhanced:
        result.extend(
            [
                float(row.get("irradiance") or 0) / 1000,
                sum(bool(zone.get("enabled")) for zone in row.get("zones", {}).values()) / 16,
            ]
        )
    return result


def _effective_mode(row: dict[str, Any]) -> str:
    """Use the same standby classification when fitting and applying thermal responses."""
    return str(row.get("mode")) if float(row["power_kw"]) >= MIN_ACTIVE_POWER_KW else "off"


def fit_physical(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Fit bounded responses using valid same-regime measurement pairs."""
    result: dict[str, Any] = {"version": PHYSICAL_VERSION}
    pairs: dict[str, list[tuple[dict[str, Any], float]]] = {"heat": [], "cool": [], "off": []}
    for left, right in zip(rows, rows[1:], strict=False):
        start, end = instant(left.get("at")), instant(right.get("at"))
        if start is None or end is None:
            continue
        hours = (end - start).total_seconds() / 3600
        mode = _effective_mode(left)
        other_mode = _effective_mode(right)
        if mode not in pairs or mode != other_mode or not OBSERVATION_HOURS <= hours <= 0.5:
            continue
        rate = (float(right["temperature"]) - float(left["temperature"])) / hours
        if abs(rate) <= 6:
            pairs[mode].append((left, rate))
    for mode, samples in pairs.items():
        if len(samples) < MIN_PHYSICAL_SAMPLES:
            continue
        cut = max(1, int(len(samples) * 0.8))
        train, held = samples[:cut], samples[cut:]
        best: dict[str, Any] | None = None
        for enhanced in (False, True):
            if enhanced and any(row.get("irradiance") is None for row, _ in samples):
                continue
            coefficients = ridge(
                [physical_features(row, enhanced=enhanced) for row, _ in train], [rate for _, rate in train]
            )
            if coefficients is None or not 0 <= coefficients[0] <= 3:
                continue
            if mode == "heat" and not 0 < coefficients[1] <= 10:
                continue
            if mode == "cool" and not -10 <= coefficients[1] < 0:
                continue
            residuals = [
                rate - sum(c * x for c, x in zip(coefficients, physical_features(row, enhanced=enhanced), strict=True))
                for row, rate in held
            ]
            error = mean(abs(value) for value in residuals)
            if best is None or error < best["error"] * 0.95:
                best = {
                    "coefficients": coefficients,
                    "enhanced": enhanced,
                    "error": error,
                    "residuals": residuals[-100:],
                    "samples": len(samples),
                    "outdoor_low": min(float(row["outdoor"]) for row, _ in samples),
                    "outdoor_high": max(float(row["outdoor"]) for row, _ in samples),
                    "active_power": mean(float(row["power_kw"]) for row, _ in samples),
                }
        if best is not None:
            result[mode] = best
    return result


def temperature_step(model: dict[str, Any], row: dict[str, Any], hours: float, residual: float = 0.0) -> float | None:
    """Predict only within learned outdoor support; no uncontrolled extrapolation."""
    mode = _effective_mode(row)
    fit = model.get(mode)
    if (
        not fit
        or (fit.get("enhanced") and row.get("irradiance") is None)
        or not fit["outdoor_low"] <= float(row["outdoor"]) <= fit["outdoor_high"]
    ):
        return None
    rate = sum(
        c * value
        for c, value in zip(fit["coefficients"], physical_features(row, enhanced=fit["enhanced"]), strict=True)
    )
    return float(float(row["temperature"]) + (rate + residual) * hours)


def validate(rows: list[dict[str, Any]], mode: str, timezone: str, window_minutes: int) -> ValidationResult:
    """Roll forward complete nonoverlapping windows, never fitting on their outcomes."""
    errors: list[float] = []
    actual_energy = predicted_energy = energy_absolute_error = 0.0
    correct = states = active = recalled = episodes = windows = 0
    last_window_at = None
    previous_active_end: datetime | None = None
    rejected = {
        key: 0
        for key in (
            "insufficient_preceding_history",
            "sampling_gaps",
            "intervention_washout",
            "insufficient_neighbours",
            "unsupported_thermal_conditions",
            "invalid_power_provenance",
        )
    }
    rejected["invalid_power_provenance"] = min(
        sum(row.get("mode") == mode and row.get("power_source_type") != "measured" for row in rows), MAX_OBSERVATIONS
    )
    rejected["intervention_washout"] = min(
        sum(row.get("mode") == mode and row.get("provenance") != "normal" for row in rows), MAX_OBSERVATIONS
    )
    normal = [row for row in rows if row.get("provenance") == "normal" and row.get("power_source_type") == "measured"]
    dates = [str(row["at"])[:10] for row in normal]
    days = set(dates)
    cutoff: datetime | None = None
    training: tuple[str, NormalHistoryIndex, dict[str, Any]] | None = None
    first_validation = max(len(normal) - 28 * 288, 0)
    for index in range(first_validation, len(normal)):
        start = normal[index]
        at = instant(start["at"])
        if at is None or (cutoff and at < cutoff) or start["mode"] != mode:
            continue
        # Train on preceding complete days, with the latest day held out.
        day = dates[index]
        if training is None or training[0] != day:
            if sum(earlier < day for earlier in days) < 7:
                rejected["insufficient_preceding_history"] += 1
                continue
            train = [row for date, row in zip(dates, normal, strict=True) if date < day]
            training = (day, NormalHistoryIndex(train, timezone), fit_physical(train))
        _, history, model = training
        trajectory = [start]
        end = at + timedelta(minutes=max(window_minutes, 30))
        for next_index in range(index + 1, len(normal)):
            row = normal[next_index]
            row_at, previous_at = instant(row["at"]), instant(trajectory[-1]["at"])
            if row_at is None or previous_at is None or row_at - previous_at != timedelta(minutes=OBSERVATION_MINUTES):
                break
            trajectory.append(row)
            if row_at >= end:
                break
        if instant(trajectory[-1]["at"]) != end:
            rejected["sampling_gaps"] += 1
            continue
        temperature = float(start["temperature"])
        predictions: list[tuple[float, float, float]] = []
        window_errors: list[float] = []
        for observed in trajectory[:-1]:
            sample = {**observed, "temperature": temperature, "mode": mode, "occupied": start["occupied"]}
            predicted = neighbours(history, sample, timezone)
            if predicted is None:
                rejected["insufficient_neighbours"] += 1
                break
            sample["power_kw"] = predicted.power_kw
            sample["mode"] = predicted.mode
            next_temperature = temperature_step(model, sample, OBSERVATION_HOURS)
            if next_temperature is None:
                rejected["unsupported_thermal_conditions"] += 1
                break
            temperature = next_temperature
            window_errors.append(temperature - float(trajectory[len(predictions) + 1]["temperature"]))
            predictions.append((predicted.power_kw, float(observed["power_kw"]), predicted.active_fraction))
        if len(predictions) != len(trajectory) - 1:
            continue
        errors.extend(window_errors)
        windows += 1
        last_window_at = end.isoformat()
        window_active = False
        power_error = sum(forecast - observed for forecast, observed, _ in predictions)
        energy_absolute_error += abs(power_error) * OBSERVATION_HOURS
        for forecast, observed_power, active_fraction in predictions:
            predicted_energy += forecast * OBSERVATION_HOURS
            actual_energy += observed_power * OBSERVATION_HOURS
            is_active = observed_power >= MIN_ACTIVE_POWER_KW
            forecast_active = active_fraction >= 0.5
            correct += is_active == forecast_active
            states += 1
            active += is_active
            recalled += is_active and forecast_active
            window_active |= is_active
        if window_active and previous_active_end != at:
            episodes += 1
        previous_active_end = end if window_active else None
        cutoff = end
    mae = mean(abs(value) for value in errors) if errors else 999.0
    p90 = quantile([abs(value) for value in errors], 0.9) if errors else 999.0
    energy_error = energy_absolute_error / actual_energy if actual_energy > 0 else 999.0
    accuracy = correct / states if states else 0.0
    recall = recalled / active if active else 0.0
    blockers = tuple(
        name
        for name, failed in (
            ("power_provenance", not normal),
            ("history_days", len(days) < MIN_HISTORY_DAYS),
            ("validation_windows", windows < MIN_VALIDATION_WINDOWS),
            ("active_episodes", episodes < MIN_ACTIVE_EPISODES),
            ("temperature_mae", mae > MAX_TEMPERATURE_MAE),
            ("temperature_p90", p90 > MAX_TEMPERATURE_P90),
            ("energy_error", energy_error > MAX_ENERGY_ERROR),
            ("state_accuracy", accuracy < MIN_STATE_ACCURACY),
            ("active_recall", recall < MIN_ACTIVE_RECALL),
        )
        if failed
    )
    return ValidationResult(
        mode,
        len(days),
        windows,
        episodes,
        mae,
        p90,
        energy_error,
        accuracy,
        recall,
        blockers,
        tuple(errors[-100:]),
        last_window_at,
        rejected,
    )


def train_climate(state: dict[str, Any], timezone: str, window_minutes: int, now: datetime) -> dict[str, Any]:
    """Detached daily training; caller publishes only for its current identity."""
    cutoff = instant(state.get("power_evidence_after"))
    # Keep historical provenance immutable while retiring its economic training
    # authority after a source declaration/classification changes. Thermal fits
    # can still use these samples; measured baselines and validation cannot.
    rows = [
        {**row, "power_source_type": "unknown"}
        if cutoff is not None and (at := instant(row.get("at"))) is not None and at < cutoff
        else row
        for row in state.get("observations", [])
    ]
    result: dict[str, Any] = {
        "identity": state.get("identity"),
        "power_source_type": state.get("power_source_type", "unknown"),
        "record_version": 2,
        "power_evidence_after": state.get("power_evidence_after"),
        "baseline_version": BASELINE_VERSION,
        "validation_version": VALIDATION_VERSION,
        "trained_at": now.isoformat(),
        "physical": fit_physical([r for r in rows if r.get("power_source_type") == "measured"]),
        "humidity": fit_humidity(rows),
        "rooms": fit_rooms(rows, timezone, window_minutes),
        "validation": {},
        "normal": [r for r in rows if r.get("provenance") == "normal" and r.get("power_source_type") == "measured"],
    }
    for mode in ("heat", "cool"):
        result["validation"][mode] = asdict(validate(rows, mode, timezone, window_minutes))
    return result


def fit_humidity(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Learn relative humidity drift, retaining held-out residuals in %RH/hour."""
    features: list[list[float]] = []
    targets: list[float] = []
    use_outdoor = bool(rows) and all(finite(row.get("outdoor_humidity")) is not None for row in rows)
    for left, right in zip(rows, rows[1:], strict=False):
        start, end = instant(left.get("at")), instant(right.get("at"))
        before, after = finite(left.get("humidity")), finite(right.get("humidity"))
        if start is None or end is None or before is None or after is None:
            continue
        hours = (end - start).total_seconds() / 3600
        if not OBSERVATION_HOURS <= hours <= 0.5 or left["mode"] != right["mode"]:
            continue
        features.append([1.0, float(left["temperature"]) / 30, float(left["power_kw"]), before / 100])
        if use_outdoor:
            features[-1].append((float(left["outdoor_humidity"]) - before) / 100)
        targets.append((after - before) / hours)
    if len(features) < MIN_PHYSICAL_SAMPLES:
        return {}
    cut = int(len(features) * 0.8)
    coefficients = ridge(features[:cut], targets[:cut])
    if coefficients is None:
        return {}
    residuals = [
        y - sum(c * x for c, x in zip(coefficients, row, strict=True))
        for row, y in zip(features[cut:], targets[cut:], strict=True)
    ]
    return {
        "coefficients": coefficients,
        "residual": quantile([abs(value) for value in residuals], 0.9),
        "ready": mean(abs(value) for value in residuals) <= 5,
        "outdoor": use_outdoor,
        "samples": len(features),
    }


def fit_rooms(rows: list[dict[str, Any]], timezone: str = "UTC", window_minutes: int = 30) -> dict[str, Any]:
    """Fit each room against shared measured power, without adding zone power loads."""
    result: dict[str, Any] = {}
    entities = sorted({entity for row in rows for entity in row.get("zones", {})})
    for entity in entities:
        observations = [
            {
                **row,
                "temperature": row["zones"][entity]["temperature"],
                "humidity": row["zones"][entity].get("humidity"),
            }
            for row in rows
            if finite(row.get("zones", {}).get(entity, {}).get("temperature")) is not None
        ]
        result[entity] = {
            "physical": fit_physical([r for r in observations if r.get("power_source_type") == "measured"]),
            "humidity": fit_humidity(observations),
            "days": len({str(row["at"])[:10] for row in observations if row.get("provenance") == "normal"}),
            "validation": {
                mode: asdict(validate(observations, mode, timezone, window_minutes)) for mode in ("heat", "cool")
            },
        }
    return result


def cop_at(table: list[dict[str, float]], outdoor: float) -> float | None:
    """Interpolate a supplied performance curve within its covered range only."""
    if len(table) < 2 or not table[0]["temperature"] <= outdoor <= table[-1]["temperature"]:
        return None
    for left, right in zip(table, table[1:], strict=False):
        if left["temperature"] <= outdoor <= right["temperature"]:
            fraction = (outdoor - left["temperature"]) / (right["temperature"] - left["temperature"])
            return left["cop"] + fraction * (right["cop"] - left["cop"])
    return None


def electrical_power(
    rows: list[dict[str, Any]], mode: str, outdoor: float, table: list[dict[str, float]]
) -> float | None:
    """Condition electrical demand on weather; use COP only after empirical calibration."""
    active = [row for row in rows if row["mode"] == mode and float(row["power_kw"]) >= MIN_ACTIVE_POWER_KW]
    local = [row for row in active if abs(float(row["outdoor"]) - outdoor) <= 3]
    if len(local) < MIN_NEIGHBOURS:
        return None
    empirical = mean(float(row["power_kw"]) for row in local)
    cop = cop_at(table, outdoor)
    calibrated = [(float(row["power_kw"]), cop_at(table, float(row["outdoor"]))) for row in active]
    supported = [(power, value) for power, value in calibrated if value is not None]
    if cop is not None and len(supported) >= MIN_PHYSICAL_SAMPLES:
        cut = int(len(supported) * 0.8)
        capacity = mean(power * value for power, value in supported[:cut])
        relative_error = mean(abs(capacity / value - power) / power for power, value in supported[cut:])
        if relative_error <= MAX_ENERGY_ERROR:
            return capacity / cop
    return empirical


def finish_observation(state: dict[str, Any], rows: list[dict[str, Any]], now: datetime) -> None:
    """Close a previously saved prediction using only complete non-intervention evidence."""
    start, end = instant(state.get("observation_started_at")), instant(state.get("observation_until"))
    if start is None or end is None or now < end or state.get("observation_closed_at") == end.isoformat():
        return
    selected = [r for r in rows if (at := instant(r.get("at"))) is not None and start <= at <= end]
    prediction = state.get("observation_prediction", {})
    reference = prediction.get("baseline_powers_kw", [])
    dates = [instant(value) for value in prediction.get("baseline_slots", [])]
    ends = [instant(value) for value in prediction.get("baseline_ends", [])]
    interval = timedelta(minutes=float(prediction.get("interval_minutes", 5)))
    forecast_energy = 0.0
    coverage_end = start
    for index, (at, power) in enumerate(zip(dates, reference, strict=False)):
        if at is None or finite(power) is None:
            continue
        boundary = ends[index] if index < len(ends) else at + interval
        if boundary is None:
            continue
        overlap_start, overlap_end = max(start, at), min(end, boundary)
        if overlap_start < overlap_end and overlap_start == coverage_end:
            forecast_energy += float(power) * (overlap_end - overlap_start).total_seconds() / 3600
            coverage_end = overlap_end
    valid = bool(
        selected
        and prediction.get("qualified") is True
        and prediction.get("power_source_type") == "measured"
        and all(r.get("power_source_type") == "measured" for r in selected)
        and reference
        and coverage_end == end
        and instant(selected[0]["at"]) == start
        and instant(selected[-1]["at"]) == end
        and all(r["provenance"] == "normal" for r in selected)
    )
    for left, right in zip(selected, selected[1:], strict=False):
        left_at, right_at = instant(left["at"]), instant(right["at"])
        assert left_at is not None and right_at is not None
        valid &= right_at - left_at == timedelta(minutes=OBSERVATION_MINUTES)
    summary: dict[str, Any] = {
        "observation_end": end.isoformat(),
        "valid": valid,
        "reason": "complete" if valid else "incomplete_or_intervened",
    }
    if valid:
        actual = sum(float(r["power_kw"]) for r in selected[:-1]) * OBSERVATION_HOURS
        predicted = forecast_energy
        summary.update(
            actual_hvac_kwh=actual, predicted_hvac_kwh=predicted, energy_absolute_error_kwh=abs(actual - predicted)
        )
    comparisons = list(state.get("comparisons", []))
    state["comparisons"] = [*comparisons, summary][-100:]
    state["observation_closed_at"] = end.isoformat()


def humidity_rate(
    model: dict[str, Any], temperature: float, power: float, humidity: float, outdoor: float | None
) -> float | None:
    """Respect the humidity model's feature contract at prediction time."""
    features = [1.0, temperature / 30, power, humidity / 100]
    if model.get("outdoor"):
        if outdoor is None:
            return None
        features.append((outdoor - humidity) / 100)
    return float(sum(c * value for c, value in zip(model["coefficients"], features, strict=True)))


def normal_temperature(value: float) -> float:
    """Use the same explicit lookup grid in validation and planning."""
    return round(value / NORMAL_TEMPERATURE_RESOLUTION_C) * NORMAL_TEMPERATURE_RESOLUTION_C


def _minute_of_day(local: datetime) -> int:
    return local.hour * 60 + local.minute


def _clock_distance_minutes(first: datetime, second: datetime) -> int:
    difference = abs(_minute_of_day(first) - _minute_of_day(second))
    return min(difference, 1440 - difference)


def _is_weekend(local: datetime) -> bool:
    return local.weekday() >= 5


def normal_history_for_slot(
    rows: list[dict[str, Any]] | NormalHistoryIndex,
    sample: dict[str, Any],
    timezone: str,
) -> list[dict[str, Any]]:
    """Prefilter reusable time/weather/occupancy support before thermal lookup."""
    at = instant(sample.get("at"))
    if at is None:
        return []
    local = at.astimezone(ZoneInfo(timezone))
    if isinstance(rows, NormalHistoryIndex):
        rows = rows.candidates(local)
    matches: list[dict[str, Any]] = []
    for row in rows:
        previous = instant(row.get("at"))
        if (
            row.get("provenance") != "normal"
            or previous is None
            or previous >= at
            or at - previous > timedelta(days=HISTORY_DAYS)
            or row.get("occupied") != sample.get("occupied")
            or row.get("mode") not in {sample.get("mode"), "off"}
        ):
            continue
        other = previous.astimezone(local.tzinfo)
        if _is_weekend(other) != _is_weekend(local):
            continue
        minutes = _clock_distance_minutes(other, local)
        outdoor = abs(float(row["outdoor"]) - float(sample["outdoor"]))
        if minutes <= NORMAL_HISTORY_WINDOW_MINUTES and outdoor <= 5:
            matches.append(row)
    return matches


class NormalHistoryIndex:
    """Select candidate history by local weekday class and hour."""

    def __init__(self, rows: list[dict[str, Any]], timezone: str) -> None:
        zone = ZoneInfo(timezone)
        self._buckets: defaultdict[tuple[bool, int], list[tuple[int, dict[str, Any]]]] = defaultdict(list)
        for index, row in enumerate(rows):
            if row.get("provenance") == "normal" and (at := instant(row.get("at"))) is not None:
                local = at.astimezone(zone)
                self._buckets[_is_weekend(local), local.hour].append((index, row))

    def candidates(self, local: datetime) -> list[dict[str, Any]]:
        """Return the relevant hours in source order for a local slot time."""
        weekend = _is_weekend(local)
        minute = _minute_of_day(local)
        first = (minute - NORMAL_HISTORY_WINDOW_MINUTES) // 60
        last = (minute + NORMAL_HISTORY_WINDOW_MINUTES) // 60
        # Overnight lookups still use the sample's weekday class.
        candidates = sorted(
            candidate for hour in range(first, last + 1) for candidate in self._buckets.get((weekend, hour % 24), ())
        )
        return [row for _, row in candidates]
