"""EV charging-state, calibration, and scheduling helpers."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum, auto
from math import ceil, isfinite
from typing import Any

from .const import CONF_EV_CHARGER, CONF_EV_SMART_CHARGING
from .ev_policy import finite
from .export_limit_policy import EVExportHold, capped_export
from .models import DaylightWindow
from .planning_grid import slot_end, slot_hours

EV_CHARGE_CALIBRATION_MODEL_VERSION = 1
MIN_EV_CHARGE_CALIBRATION_MINUTES = 30
MIN_EV_CHARGE_CALIBRATION_SOC_GAIN = 3.0
MIN_EV_CHARGE_CALIBRATION_TOTAL_MINUTES = 60
EV_CHARGE_CALIBRATION_SAFETY_FACTOR = 0.9
MAX_EV_CHARGE_CALIBRATION_SAMPLES = 60

_EV_ACTIVE_CHARGING_STATES = frozenset(
    {
        "on",
        "true",
        "1",
        "charging",
        "finishing",
    }
)
_EV_INACTIVE_CHARGING_STATES = frozenset(
    {
        "off",
        "false",
        "0",
        "idle",
        "not_charging",
        "connected_not_charging",
        "fully_charged",
        "available",
        "preparing",
        "reserved",
        "unavailable",
        "faulted",
        "plugged",
        "connected",
        "occupied",
        "suspended",
        "suspended_ev",
        "suspendedev",
        "suspended_evse",
        "suspendedevse",
        "disconnected",
        "unplugged",
        "not_plugged_in",
    }
)
_EV_SAFE_CONNECTED_INACTIVE_STATES = frozenset(
    {
        "off",
        "false",
        "0",
        "idle",
        "not_charging",
        "connected_not_charging",
        "fully_charged",
        "suspended",
        "suspended_ev",
        "suspendedev",
        "suspended_evse",
        "suspendedevse",
    }
)


def ev_charger_control_entity(entry_data: Mapping[str, str]) -> str | None:
    """Resolve the stateful EV control, including the legacy mapping."""
    return entry_data.get(CONF_EV_CHARGER) or entry_data.get(CONF_EV_SMART_CHARGING)


def ev_charging_state(value: object) -> bool | None:
    """Normalize charger feedback into active or inactive power delivery."""
    normalized = str(value).strip().lower()
    if normalized in _EV_ACTIVE_CHARGING_STATES:
        return True
    if normalized in _EV_INACTIVE_CHARGING_STATES:
        return False
    return None


def ev_charging_state_proves_safe(value: object) -> bool:
    """Return whether feedback proves no charging while connection may remain."""
    return str(value).strip().lower() in _EV_SAFE_CONNECTED_INACTIVE_STATES


def ev_charging_state_for_stop(value: object) -> bool | None:
    """Interpret charger feedback for stop confirmation, including OCPP Finishing."""
    return False if str(value).strip().lower() == "finishing" else ev_charging_state(value)


def ev_charging_state_proves_active(value: object) -> bool:
    """Require charging feedback, excluding OCPP's stopped Finishing state."""
    return ev_charging_state(value) is True and str(value).strip().lower() != "finishing"


def ev_vehicle_suspended(value: object) -> bool:
    """Recognize vehicle refusal without inferring a full battery or charger fault."""
    return str(value).strip().lower() in {"suspended_ev", "suspendedev"}


@dataclass(slots=True)
class EVChargeAllocation:
    """Allocated EV charging slot."""

    valid_at: datetime
    charge_kw: float
    added_soc_percent: float
    import_price: float
    effective_price: float | None = None
    solar_surplus_used_kw: float = 0.0
    grid_import_used_kw: float = 0.0
    carbon_intensity_g_per_kwh: float | None = None
    estimated_carbon_g: float | None = None
    allocation_source: str = "ready_by"
    interval_end: datetime = field(kw_only=True)
    physical_power_kw: float = field(kw_only=True)


class EVStartAuthorization(Enum):
    """Whether the schedule authorizes a new automatic start."""

    CONTINUATION_ONLY = auto()
    START_ALLOWED = auto()
    CURRENT_EXPORT_REQUIRED = auto()


@dataclass(slots=True)
class EVChargeSchedule:
    """Least-cost EV charging schedule."""

    allocations: list[EVChargeAllocation]
    target_soc_percent: float
    scheduled_soc_percent: float
    required_charge_percent: float
    infeasible: bool
    reason: str
    daylight_window: DaylightWindow | None = None
    start_authorization: EVStartAuthorization = EVStartAuthorization.CONTINUATION_ONLY


def build_ev_charge_calibration(
    charging_states: list[Any],
    soc_states: list[Any],
    *,
    charge_rate_kw: float,
    trained_at: datetime,
    charging_entity_id: str,
    soc_entity_id: str,
) -> dict[str, Any]:
    """Build a conservative effective SOC-per-kWh model from charging sessions."""
    samples = _ev_charge_calibration_samples(
        charging_states,
        soc_states,
        charge_rate_kw=charge_rate_kw,
    )
    total_duration_minutes = sum(float(sample["duration_minutes"]) for sample in samples)
    total_energy_kwh = sum(float(sample["estimated_energy_kwh"]) for sample in samples)
    total_soc_gain = sum(float(sample["soc_gain_percent"]) for sample in samples)
    ready = bool(
        total_duration_minutes >= MIN_EV_CHARGE_CALIBRATION_TOTAL_MINUTES
        and total_energy_kwh > 0
        and total_soc_gain >= MIN_EV_CHARGE_CALIBRATION_SOC_GAIN
    )
    raw_soc_per_kwh = total_soc_gain / total_energy_kwh if total_energy_kwh > 0 else None
    learned_soc_per_kwh = (
        round(raw_soc_per_kwh * EV_CHARGE_CALIBRATION_SAFETY_FACTOR, 4)
        if ready and raw_soc_per_kwh is not None
        else None
    )
    return {
        "model_version": EV_CHARGE_CALIBRATION_MODEL_VERSION,
        "status": "ready" if ready else "insufficient_history",
        "trained_at": trained_at.isoformat(),
        "charging_entity_id": charging_entity_id,
        "soc_entity_id": soc_entity_id,
        "charge_rate_kw": round(float(charge_rate_kw), 4),
        "sample_count": len(samples),
        "total_duration_minutes": round(total_duration_minutes, 3),
        "total_soc_gain_percent": round(total_soc_gain, 3),
        "raw_soc_per_kwh": round(raw_soc_per_kwh, 4) if raw_soc_per_kwh is not None else None,
        "soc_per_kwh": learned_soc_per_kwh,
        "safety_factor": EV_CHARGE_CALIBRATION_SAFETY_FACTOR,
        "samples": samples[-MAX_EV_CHARGE_CALIBRATION_SAMPLES:],
    }


def effective_ev_soc_per_kwh(
    calibration: dict[str, Any] | None,
    fallback_soc_per_kwh: float,
    *,
    charging_entity_id: str | None,
    soc_entity_id: str | None,
    charge_rate_kw: float,
) -> tuple[float, str]:
    """Return the learned effective rate or the conservative bootstrap fallback."""
    model = calibration if isinstance(calibration, dict) else {}
    learned = _float_or_none(model.get("soc_per_kwh"))
    if (
        ev_charge_calibration_matches(
            model,
            charging_entity_id=charging_entity_id,
            soc_entity_id=soc_entity_id,
            charge_rate_kw=charge_rate_kw,
        )
        and model.get("status") == "ready"
        and learned is not None
        and learned > 0
    ):
        return learned, "recorder_charging_history"
    fallback = _float_or_none(fallback_soc_per_kwh)
    return (fallback if fallback is not None and fallback > 0 else 2.0), "configured_fallback"


def ev_charge_calibration_matches(
    calibration: dict[str, Any] | None,
    *,
    charging_entity_id: str | None,
    soc_entity_id: str | None,
    charge_rate_kw: float,
) -> bool:
    """Return whether a learned model belongs to the current EV configuration."""
    model = calibration if isinstance(calibration, dict) else {}
    expected_charging_entity = str(charging_entity_id or "").strip()
    expected_soc_entity = str(soc_entity_id or "").strip()
    if not expected_charging_entity or not expected_soc_entity:
        return False
    stored_charge_rate = _float_or_none(model.get("charge_rate_kw"))
    expected_charge_rate = _float_or_none(charge_rate_kw)
    return bool(
        model.get("model_version") == EV_CHARGE_CALIBRATION_MODEL_VERSION
        and model.get("charging_entity_id") == expected_charging_entity
        and model.get("soc_entity_id") == expected_soc_entity
        and stored_charge_rate is not None
        and expected_charge_rate is not None
        and isfinite(stored_charge_rate)
        and isfinite(expected_charge_rate)
        and stored_charge_rate > 0
        and expected_charge_rate > 0
        and abs(stored_charge_rate - expected_charge_rate) < 0.0001
    )


def _ev_charge_calibration_samples(
    charging_states: list[Any],
    soc_states: list[Any],
    *,
    charge_rate_kw: float,
) -> list[dict[str, Any]]:
    if charge_rate_kw <= 0:
        return []
    charging_events = sorted(
        (
            (timestamp, charging)
            for state in charging_states
            if (timestamp := _state_timestamp(state)) is not None
            and (charging := ev_charging_state(getattr(state, "state", None))) is not None
        ),
        key=lambda item: item[0],
    )
    soc_points = sorted(
        (
            (timestamp, soc)
            for state in soc_states
            if (timestamp := _state_timestamp(state)) is not None
            and (soc := _float_or_none(getattr(state, "state", None))) is not None
            and 0 <= soc <= 100
        ),
        key=lambda item: item[0],
    )
    active_start: datetime | None = None
    samples: list[dict[str, Any]] = []
    for timestamp, charging in charging_events:
        if charging:
            active_start = active_start or timestamp
            continue
        if active_start is None or timestamp <= active_start:
            active_start = None
            continue
        duration_minutes = (timestamp - active_start).total_seconds() / 60.0
        active_start_value = active_start
        active_start = None
        if duration_minutes < MIN_EV_CHARGE_CALIBRATION_MINUTES or duration_minutes > 12 * 60:
            continue
        start_soc = _soc_at_or_before(soc_points, active_start_value)
        end_soc = _soc_at_or_before(soc_points, timestamp)
        if start_soc is None or end_soc is None:
            continue
        soc_gain = end_soc - start_soc
        if soc_gain < MIN_EV_CHARGE_CALIBRATION_SOC_GAIN:
            continue
        energy_kwh = charge_rate_kw * duration_minutes / 60.0
        soc_per_kwh = soc_gain / energy_kwh if energy_kwh > 0 else 0.0
        if not 0.1 <= soc_per_kwh <= 10.0:
            continue
        samples.append(
            {
                "started_at": active_start_value.isoformat(),
                "ended_at": timestamp.isoformat(),
                "duration_minutes": round(duration_minutes, 3),
                "start_soc_percent": round(start_soc, 3),
                "end_soc_percent": round(end_soc, 3),
                "soc_gain_percent": round(soc_gain, 3),
                "estimated_energy_kwh": round(energy_kwh, 4),
                "soc_per_kwh": round(soc_per_kwh, 4),
            }
        )
    return samples[-MAX_EV_CHARGE_CALIBRATION_SAMPLES:]


def _soc_at_or_before(
    points: list[tuple[datetime, float]],
    timestamp: datetime,
) -> float | None:
    index = bisect_right(points, timestamp, key=lambda point: point[0]) - 1
    point = points[index] if index >= 0 else None
    if point is None or timestamp - point[0] > timedelta(minutes=15):
        return None
    return point[1]


def allocate_least_cost_charging(
    slots: list[Any],
    *,
    current_soc_percent: float,
    target_soc_percent: float,
    ready_by: datetime,
    charge_rate_kw: float,
    soc_per_kwh: float,
    interval_minutes: int,
    carbon_weight: float = 0.0,
    earliest_start: datetime | None = None,
    continuous: bool = False,
    force_current: bool = False,
    continue_current: bool = False,
    max_import_price: float | None = None,
    allocation_source: str = "ready_by",
) -> EVChargeSchedule:
    """Allocate EV charging to cheapest feasible slots before ready-by.

    Slot ranking is solar-aware: surplus PV is valued at the foregone feed-in
    price, and any remaining charge power is valued at the grid import price.
    A forced current slot may bypass ``earliest_start`` for immediate minimum-
    SOC recovery or opportunistic low-price charging; all later slots continue
    to honour the configured charging window. An observed continuous charging
    session may also retain its current pre-window slot, but it never bypasses
    the maximum import price.
    """
    required = max(target_soc_percent - current_soc_percent, 0.0)
    if required == 0:
        return EVChargeSchedule([], target_soc_percent, current_soc_percent, 0.0, False, "already_at_target")

    soc_per_slot = max(charge_rate_kw, 0.0) * (interval_minutes / 60.0) * max(soc_per_kwh, 0.0)
    if soc_per_slot <= 0:
        return EVChargeSchedule([], target_soc_percent, current_soc_percent, required, True, "ev_charge_rate_invalid")

    candidate_slots = [
        slot
        for slot in slots
        if slot.valid_at < ready_by and slot.import_price is not None
    ]
    current_slot = min(candidate_slots, key=lambda slot: slot.valid_at, default=None)
    regular_slots = [
        slot
        for slot in candidate_slots
        if earliest_start is None or slot.valid_at >= earliest_start
    ]
    current_outside_window = bool(
        (force_current or continue_current)
        and current_slot is not None
        and earliest_start is not None
        and current_slot.valid_at < earliest_start
    )
    feasible_slots = (
        [current_slot, *regular_slots]
        if current_outside_window and current_slot is not None
        else regular_slots
    )
    price_eligible = [
        slot
        for slot in feasible_slots
        if max_import_price is None
        or float(slot.import_price) <= max_import_price
        or (force_current and slot is current_slot)
    ]
    anchor_current = bool(
        force_current
        or (
            continue_current
            and current_slot is not None
            and current_slot in price_eligible
        )
    )
    ranked = _rank_charging_slots(price_eligible, charge_rate_kw, carbon_weight)
    if continuous:
        required_slots = ceil(required / soc_per_slot)
        if current_slot is not None and current_outside_window and current_slot in price_eligible:
            current_capacity = soc_per_slot * slot_hours(current_slot, interval_minutes) / (interval_minutes / 60)
            remaining_required = max(required - current_capacity, 0.0)
            regular_price_eligible = [slot for slot in price_eligible if slot is not current_slot]
            ordered = [
                current_slot,
                *_best_continuous_slots(
                    regular_price_eligible,
                    required_slots=ceil(remaining_required / soc_per_slot),
                    interval_minutes=interval_minutes,
                    force_current=False,
                    charge_rate_kw=charge_rate_kw,
                    required_soc_percent=remaining_required,
                    soc_per_slot=soc_per_slot,
                    carbon_weight=carbon_weight,
                ),
            ]
        else:
            ordered = _best_continuous_slots(
                price_eligible,
                required_slots=required_slots,
                interval_minutes=interval_minutes,
                force_current=anchor_current,
                charge_rate_kw=charge_rate_kw,
                required_soc_percent=required,
                soc_per_slot=soc_per_slot,
                carbon_weight=carbon_weight,
            )
    elif force_current and current_slot in ranked:
        ordered = [current_slot, *(slot for slot in ranked if slot is not current_slot)]
    else:
        ordered = ranked
    remaining = required
    allocations: list[EVChargeAllocation] = []
    for slot in ordered:
        if remaining <= 0:
            break
        capacity = soc_per_slot * slot_hours(slot, interval_minutes) / (interval_minutes / 60)
        added_soc = min(capacity, remaining)
        charge_fraction = added_soc / capacity
        charge_kw = round(charge_rate_kw * charge_fraction, 6)
        effective_price, solar_kw, grid_kw = _charge_cost_components(slot, charge_kw)
        carbon_intensity = _float_or_none(getattr(slot, "carbon_intensity_g_per_kwh", None))
        estimated_carbon = (
            round(grid_kw * slot_hours(slot, interval_minutes) * carbon_intensity, 3)
            if carbon_intensity is not None else None
        )
        allocations.append(
            EVChargeAllocation(
                valid_at=slot.valid_at,
                charge_kw=charge_kw,
                added_soc_percent=round(added_soc, 6),
                import_price=float(slot.import_price),
                effective_price=effective_price,
                solar_surplus_used_kw=solar_kw,
                grid_import_used_kw=grid_kw,
                carbon_intensity_g_per_kwh=carbon_intensity,
                estimated_carbon_g=estimated_carbon,
                allocation_source=allocation_source,
                interval_end=slot_end(slot, interval_minutes),
                physical_power_kw=charge_rate_kw,
            )
        )
        remaining -= added_soc

    scheduled = target_soc_percent - max(remaining, 0.0)
    infeasible = remaining > 0.000001
    used_solar_surplus = any(allocation.solar_surplus_used_kw > 0 for allocation in allocations)
    return EVChargeSchedule(
        allocations=allocations,
        target_soc_percent=round(target_soc_percent, 3),
        scheduled_soc_percent=round(scheduled, 3),
        required_charge_percent=round(required, 3),
        infeasible=infeasible,
        reason="infeasible_before_ready_by_or_price_limit"
        if infeasible and max_import_price is not None
        else "infeasible_before_ready_by"
        if infeasible
        else "continuous_charging_window_before_ready_by"
        if continuous
        else "least_cost_solar_aware_slots_before_ready_by"
        if used_solar_surplus
        else "least_cost_slots_before_ready_by",
    )


def _best_continuous_slots(
    feasible_slots: list[Any],
    *,
    required_slots: int,
    interval_minutes: int,
    force_current: bool,
    charge_rate_kw: float,
    required_soc_percent: float,
    soc_per_slot: float,
    carbon_weight: float,
) -> list[Any]:
    """Minimize whole-window cost/carbon, including a partial final slot."""
    chronological = sorted(feasible_slots, key=lambda slot: slot.valid_at)
    if required_slots <= 0 or not chronological:
        return []
    windows: list[list[Any]] = []
    for index in range(len(chronological)):
        window: list[Any] = []
        capacity = 0.0
        for slot in chronological[index:]:
            if window and slot_end(window[-1], interval_minutes) != slot.valid_at:
                break
            window.append(slot)
            capacity += soc_per_slot * slot_hours(slot, interval_minutes) / (interval_minutes / 60)
            if capacity >= required_soc_percent - 1e-9:
                windows.append(window)
                break
    if force_current:
        windows = [window for window in windows if window[0] is chronological[0]]
    if windows:
        return _lowest_cost_window(
            windows,
            charge_rate_kw, required_soc_percent, soc_per_slot, interval_minutes, carbon_weight,
        )

    # Missing/price-ineligible slots can make a full continuous window
    # impossible. Return the best contiguous partial run so allocation is
    # explicitly infeasible instead of silently cycling across gaps.
    runs: list[list[Any]] = []
    for slot in chronological:
        if (
            not runs
            or slot_end(runs[-1][-1], interval_minutes) != slot.valid_at
        ):
            runs.append([slot])
        else:
            runs[-1].append(slot)
    if force_current:
        runs = [run for run in runs if run[0] is chronological[0]]
    candidates = [run for run in runs if run]
    longest = max(sum(slot_hours(slot, interval_minutes) for slot in run) for run in candidates)
    return _lowest_cost_window(
        [run for run in candidates if sum(slot_hours(slot, interval_minutes) for slot in run) == longest],
        charge_rate_kw, required_soc_percent, soc_per_slot, interval_minutes, carbon_weight,
    )


def _lowest_cost_window(
    windows: list[list[Any]],
    charge_rate_kw: float,
    required_soc_percent: float,
    soc_per_slot: float,
    interval_minutes: int,
    carbon_weight: float,
) -> list[Any]:
    """Score complete alternatives by money and grid emissions, not price ranks."""
    known_intensities = [
        value for window in windows for slot in window
        if (value := _float_or_none(getattr(slot, "carbon_intensity_g_per_kwh", None))) is not None
    ]
    worst_intensity = max(known_intensities, default=0.0)
    rows = []
    for window in windows:
        remaining = required_soc_percent
        cost = carbon = 0.0
        for slot in window:
            capacity = soc_per_slot * slot_hours(slot, interval_minutes) / (interval_minutes / 60)
            added = min(capacity, remaining)
            charge_kw = charge_rate_kw * added / capacity
            _effective, solar_kw, grid_kw = _charge_cost_components(slot, charge_kw)
            hours = slot_hours(slot, interval_minutes)
            cost += hours * (solar_kw * (slot.export_price or 0.0) + grid_kw * slot.import_price)
            intensity = _float_or_none(getattr(slot, "carbon_intensity_g_per_kwh", None))
            carbon += hours * grid_kw * (worst_intensity if intensity is None else intensity)
            remaining -= added
        rows.append((window, cost, carbon if known_intensities else None))
    weighted_carbon = min(max(float(carbon_weight), 0.0), 1.0)
    emissions = [carbon for _window, _cost, carbon in rows if carbon is not None]
    if not emissions or weighted_carbon == 0:
        return min(rows, key=lambda row: (row[1], row[0][0].valid_at))[0]
    costs = [cost for _window, cost, _carbon in rows]
    min_cost, max_cost = min(costs), max(costs)
    min_carbon, max_carbon = min(emissions), max(emissions)

    def score(row: tuple[list[Any], float, float | None]) -> tuple[float, float, datetime]:
        window, cost, carbon = row
        return (
            (1.0 - weighted_carbon) * _normalize_range(cost, min_cost, max_cost)
            + weighted_carbon * _normalize_range(
                max_carbon if carbon is None else carbon, min_carbon, max_carbon
            ),
            cost,
            window[0].valid_at,
        )

    return min(rows, key=score)[0]


def _rank_charging_slots(slots: list[Any], charge_kw: float, carbon_weight: float) -> list[Any]:
    """Rank slots by normalized effective cost and grid carbon intensity."""
    weighted_carbon = min(max(float(carbon_weight), 0.0), 1.0)
    rows = []
    for slot in slots:
        cost = _effective_charge_price(slot, charge_kw)
        _effective, _solar_kw, grid_kw = _charge_cost_components(slot, charge_kw)
        intensity = _float_or_none(getattr(slot, "carbon_intensity_g_per_kwh", None))
        carbon = intensity * (grid_kw / charge_kw) if intensity is not None and charge_kw > 0 else None
        rows.append((slot, cost, carbon))
    available_carbon = [carbon for _slot, _cost, carbon in rows if carbon is not None]
    if not available_carbon or weighted_carbon == 0:
        return [row[0] for row in sorted(rows, key=lambda row: (row[1], row[0].valid_at))]
    costs = [cost for _slot, cost, _carbon in rows]
    min_cost, max_cost = min(costs), max(costs)
    min_carbon, max_carbon = min(available_carbon), max(available_carbon)

    def score(row: tuple[Any, float, float | None]) -> tuple[float, float, datetime]:
        slot, cost, carbon = row
        normalized_cost = _normalize_range(cost, min_cost, max_cost)
        normalized_carbon = _normalize_range(
            max_carbon if carbon is None else carbon,
            min_carbon,
            max_carbon,
        )
        return (
            (1.0 - weighted_carbon) * normalized_cost + weighted_carbon * normalized_carbon,
            cost,
            slot.valid_at,
        )

    return [row[0] for row in sorted(rows, key=score)]


def _normalize_range(value: float, minimum: float, maximum: float) -> float:
    if maximum <= minimum:
        return 0.0
    return (value - minimum) / (maximum - minimum)


def _effective_charge_price(slot: Any, charge_kw: float) -> float:
    """Return the effective unit price for EV charging in one slot."""
    effective_price, _solar_kw, _grid_kw = _charge_cost_components(slot, charge_kw)
    if effective_price is not None:
        return effective_price
    return float(slot.import_price)


def _charge_cost_components(slot: Any, charge_kw: float) -> tuple[float | None, float, float]:
    """Return effective price plus solar/grid split for one charging slot."""
    if charge_kw <= 0:
        return None, 0.0, 0.0
    return ChargeEconomics.from_slot(slot).components(charge_kw)


@dataclass(frozen=True, slots=True)
class ChargeEconomics:
    """Forecast values shared by all charging candidates for one slot."""

    import_price: float | None
    export_price: float
    surplus_kw: float
    export_limit_kw: float | EVExportHold | None = None
    point_surplus_kw: float | None = None

    @classmethod
    def from_slot(
        cls, slot: Any, export_limit_kw: float | EVExportHold | None = None, *, include_point_forecast: bool = False,
    ) -> ChargeEconomics:
        import_price = _float_or_none(getattr(slot, "import_price", None))
        if import_price is None:
            return cls(None, 0.0, 0.0)
        return cls(
            import_price, _float_or_none(getattr(slot, "export_price", None)) or 0.0,
            solar_surplus_kw(slot) or 0.0, export_limit_kw,
            solar_surplus_kw(slot, use_forecast_bounds=False)
            if include_point_forecast or export_limit_kw is not None else None,
        )

    def components(self, charge_kw: float, hours: float | None = None) -> tuple[float | None, float, float]:
        if charge_kw <= 0:
            return None, 0.0, 0.0
        prices = self.unit_prices(charge_kw, hours)
        if prices is None:
            return None, 0.0, round(charge_kw, 6)
        solar_kw = min(charge_kw, self.surplus_kw)
        return max(prices), round(solar_kw, 6), self.grid_import_kw(charge_kw)

    def grid_import_kw(self, charge_kw: float) -> float:
        return round(max(charge_kw - self.surplus_kw, 0.0), 6)

    def unit_prices(self, charge_kw: float, hours: float | None = None) -> tuple[float, float] | None:
        """Return prices under conservative and point forecasts, in that order."""
        if charge_kw <= 0 or self.import_price is None:
            return None
        conservative = self._cost(charge_kw, self.surplus_kw, self.import_price, hours)
        point = conservative
        if self.point_surplus_kw is not None:
            point = self._cost(charge_kw, self.point_surplus_kw, self.import_price, hours)
        return round(conservative / charge_kw, 6), round(point / charge_kw, 6)

    def _cost(self, charge_kw: float, surplus_kw: float, import_price: float, hours: float | None) -> float:
        remaining = surplus_kw - charge_kw
        limit = self.export_limit_kw
        if isinstance(limit, EVExportHold):
            displaced_export = limit.average_export_kw(surplus_kw, hours) - limit.average_export_kw(remaining, hours)
        else:
            displaced_export = capped_export(surplus_kw, limit) - capped_export(remaining, limit)
        return displaced_export * self.export_price + max(-remaining, 0.0) * import_price


def slot_pv_and_baseline_kw(slot: Any, *, use_forecast_bounds: bool = True) -> tuple[float | None, float | None]:
    """Resolve PV generation and baseline load on the same forecast assumptions."""
    pv_value = getattr(slot, "pv_forecast_lower_kw", None) if use_forecast_bounds else None
    load_value = getattr(slot, "baseline_load_forecast_upper_kw", None) if use_forecast_bounds else None
    pv = getattr(slot, "pv_forecast_kw", None) if pv_value is None else pv_value
    load = getattr(slot, "baseline_load_forecast_kw", None) if load_value is None else load_value
    return finite(pv), finite(load)


def solar_surplus_kw(slot: Any, *, use_forecast_bounds: bool = True) -> float | None:
    """Return forecast PV surplus available for flexible EV charging."""
    pv_kw, load_kw = slot_pv_and_baseline_kw(slot, use_forecast_bounds=use_forecast_bounds)
    if pv_kw is None or load_kw is None:
        return None
    existing_flexible_load_kw = (_float_or_none(getattr(slot, "projected_hvac_load_kw", None)) or 0.0) + (
        _float_or_none(getattr(slot, "projected_ev_load_kw", None)) or 0.0
    )
    return round(max(pv_kw - load_kw - existing_flexible_load_kw, 0.0), 6)


def _float_or_none(value: Any) -> float | None:
    if isinstance(value, str):
        value = value.strip().removesuffix("%").strip()
        if "," in value and "." not in value:
            value = value.replace(",", ".")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _state_timestamp(state: Any) -> datetime | None:
    for attr in ("last_changed", "last_updated"):
        value = getattr(state, attr, None)
        if isinstance(value, datetime):
            return value
    return None
