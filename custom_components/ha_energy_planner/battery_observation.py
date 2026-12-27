"""Local readiness and metered evidence for Enphase battery schedules."""

from datetime import datetime, timedelta
from math import isfinite
from typing import Any

from .battery_policy import OBSERVED, POWER, SWITCH, strategies
from .battery_schedules import Record
from .const import (
    CONF_BATTERY_MAX_CHARGE_KW,
    CONF_BATTERY_MAX_DISCHARGE_KW,
    CONF_BATTERY_SOC,
    CONF_BATTERY_USABLE_CAPACITY_KWH,
)

# A directional reading is an average over an energy-counter interval. The first
# interval after dispatch can overlap pre-dispatch activity and cannot prove it.
_MAX_INTERVAL = 360
_MAX_AGE = 180


def _fresh(state: Any, now: datetime, seconds: int, *, report: bool = False) -> datetime:
    attrs = state.attributes
    stamp = attrs.get("sampled_at_utc") or attrs.get("live_status_received_at_utc")
    at: datetime = state.last_reported if report and stamp is None else datetime.fromisoformat(stamp)
    if not 0 <= (now - at).total_seconds() <= seconds or attrs.get("using_cached"):
        raise ValueError("Stale battery measurement")
    return at


def _value(state: Any) -> float:
    value = float(state.state)
    if not isfinite(value):
        raise ValueError("Invalid battery measurement")
    return value


def _power(state: Any, now: datetime, seconds: int = _MAX_AGE) -> tuple[float, datetime]:
    scale = {"W": 1, "kW": 1000}[state.attributes["unit_of_measurement"]]
    return _value(state) * scale, _fresh(state, now, seconds)


def _floor(states: Record, now: datetime) -> float:
    limits = []
    for key in ("battery_reserve", "battery_shutdown_level"):
        _fresh(states[key], now, 900, report=True)
        value = _value(states[key])
        if not 0 <= value <= 100:
            raise ValueError("Unverified reserve")
        limits.append(value)
    return max(limits)


def _ratings(options: Record, coord: Any) -> bool:
    """Reject overestimates against optional nameplate limits, never transient availability."""
    summary = getattr(coord, "battery_status_summary", None) or {}
    capacity = summary.get("site_max_capacity_kwh")
    if capacity is None:
        capacity = summary.get("max_capacity_kwh")
    for key, ceiling in (
        (CONF_BATTERY_USABLE_CAPACITY_KWH, capacity),
        (CONF_BATTERY_MAX_DISCHARGE_KW, summary.get("site_max_power_kw")),
        (CONF_BATTERY_MAX_CHARGE_KW, summary.get("site_max_power_kw")),
    ):
        rating = float(options[key])
        if not isfinite(rating) or rating <= 0:
            raise ValueError("Invalid configured battery rating")
        if ceiling is not None and not rating <= float(ceiling):
            if key == CONF_BATTERY_MAX_CHARGE_KW:
                return False
            raise ValueError("Configured battery rating exceeds reported maximum")
    return True


def readiness(owner: Any, device: Record, now: datetime, *, profile_locked: bool = False) -> Record:
    """Check shared protections before evaluating each enabled family independently."""
    states, coord = device["states"], device["coord"]
    if not all(owner.hass.services.has_service("enphase_ev", name) for name in
               ("add_schedule", "update_schedule", "delete_schedule", "validate_schedule")):
        raise ValueError("Schedule services unavailable")
    for protection in ("grid_mode", "storm_alert", "battery_overall_status"):
        _fresh(states[protection], now, _MAX_AGE, report=True)
    if (states["grid_mode"].state != "on_grid" or states["storm_alert"].state != "inactive"
            or states["storm_alert"].attributes.get("critical_alert_override")
            or states["battery_overall_status"].state != "normal"):
        raise ValueError("Grid, storm or backup protection")
    vpp = coord.vpp_runtime
    # Polling is opt-in. Disabled polling provides no proof of non-participation.
    if vpp.enrollment_state != "unenrolled":
        if vpp.enrollment_state != "enrolled" or not vpp.enabled or not vpp.available or vpp.snapshot.truncated or any(
            event.actionable(now) and event.start < now + timedelta(hours=24) for event in vpp.events
        ):
            raise ValueError("Grid services commitment or unknown event status")
    floor = _floor(states, now)
    soc_source = owner.hass.states.get(owner.entry_data[CONF_BATTERY_SOC])
    soc_at = _fresh(soc_source, now, _MAX_AGE, report=True)
    soc = _value(soc_source)
    if not floor <= soc <= 100:
        raise ValueError("Unverified reserve")
    grid, grid_at = _power(states["site_grid_power"], now)
    battery, battery_at = _power(states["site_battery_power"], now)
    charge_ok = _ratings(owner.options, coord)
    readings, blockers = {}, {}
    for kind in sorted(strategies(owner.options, execute=True)):
        controls = [states.get(SWITCH[kind])]
        if kind == "cfg":
            controls.append(states.get("charge_from_grid"))
        if any(not control or (not profile_locked and control.state not in ("on", "off")) for control in controls):
            blockers[kind] = "Schedule control is unavailable"
            continue
        if not profile_locked and any(control.attributes.get("read_only") for control in controls):
            blockers[kind] = "Schedule control is read-only"
            continue
        if kind == "cfg" and (not charge_ok or (not profile_locked
                                                and not coord.charge_from_grid_force_schedule_available)):
            blockers[kind] = "Verify grid charging support and configured charge power"
            continue
        try:
            source = states[POWER[kind]]
            span = float(source.attributes["last_window_seconds"])
            if not 0 < span <= _MAX_INTERVAL:
                raise ValueError
            power, at = _power(source, now, max(_MAX_AGE, int(span) + 30))
            if power < 0:
                raise ValueError
            readings[kind] = (power, at - timedelta(seconds=span), at)
        except (AttributeError, KeyError, ValueError, TypeError):
            blockers[kind] = f"Verify fresh directional power from {POWER[kind]}"
    info: Record = {"reserve": floor, "schedule_ready": list(readings), "readings": readings, "soc": soc,
                    "grid": grid, "soc_at": soc_at, "grid_at": grid_at, "battery": battery, "battery_at": battery_at,
                    "blockers": blockers, "verification": "directional", "activation_seconds": 60}
    try:
        info["solar"], info["solar_at"] = _power(states["current_production_power"], now)
    except (AttributeError, KeyError, ValueError, TypeError):
        pass
    if any(at - start > timedelta(seconds=_MAX_AGE) for _, start, at in readings.values()):
        info["verification"] = "delayed_directional"
    return info


def _interim(info: Record, kind: str, since: datetime, delta: float) -> bool:
    """Only bridge counter latency when aligned aggregate flows support the requested direction."""
    if "solar" not in info or info["solar"] < 0:
        return False
    stamps = [info[key] for key in ("solar_at", "battery_at", "grid_at", "soc_at")]
    if min(stamps) < since or max(stamps) - min(stamps) > timedelta(seconds=60):
        return False
    grid, battery, solar = info["grid"], info["battery"], info["solar"]
    return {
        "cfg": grid > 0 and -battery > solar and delta > 0,
        "dtg": -grid > solar and battery > 0 and delta < 0,
        "rbd": grid > 0 and battery <= 0 and delta >= 0,
    }[kind]


def _delivery(saved: Record, info: Record, now: datetime) -> Record:
    """Track only actual directional samples. Aggregate flows never certify delivery."""
    op = saved["operation"]
    kind = op["schedule_type"]
    began, end = datetime.fromisoformat(op["start"]), datetime.fromisoformat(op["end"])
    last = datetime.fromisoformat(saved.get("observed_end", op["start"]))
    grace = timedelta(seconds=_MAX_AGE)
    if kind in info["readings"]:
        power, sampled, at = info["readings"][kind]
        interval = at - sampled
        # Remember an in-window snapshot when the energy counter lags the
        # live sensors. Never use a post-window SOC to certify a past trade.
        delayed = interval > timedelta(seconds=_MAX_AGE)
        if delayed and max(began, end - timedelta(seconds=60)) <= info["soc_at"] <= end:
            saved = {**saved, "aligned": {"soc": info["soc"], "soc_at": info["soc_at"].isoformat(),
                                          "grid": info["grid"], "grid_at": info["grid_at"].isoformat()}}
        if delayed and (sample := saved.get("aligned")) and info["soc_at"] > end:
            info = {**info, **sample, "grid_at": datetime.fromisoformat(sample["grid_at"]),
                    "soc_at": datetime.fromisoformat(sample["soc_at"])}
        delta = info["soc"] - op["initial_soc"]
        if interval > grace and _interim(info, kind, last, delta):
            grace = interval * (1 if "observed_end" in saved else 2) + timedelta(seconds=30)
        if sampled > last + grace:
            return {**saved, "delivery_failed": True}
        until = min(at, end)
        if kind == "rbd":
            direction = (power == 0 and delta >= 0 and op["demand_kw"] > 0 and info["grid"] > 0
                         and sampled <= info["grid_at"] <= until)
        else:
            direction = power >= 100 and (delta > 0 if kind == "cfg" else delta < 0)
        if (began <= sampled < end and until > last and direction
                and sampled <= info["soc_at"] <= until):
            if sampled > last:
                saved = {**saved, "observed_start": sampled.isoformat(), "incomplete": True}
            saved = {**saved, "status": OBSERVED[kind],
                     "observed_start": saved.get("observed_start", sampled.isoformat()),
                     "observed_end": until.isoformat()}
            if kind != "rbd" and power < op["expected_kw"] * 1000:
                full = op.get("expected_full_kw", op["expected_kw"])
                saved["observed_power_kw"] = full - op["expected_kw"] + power / 1000
            last = until
        if delayed and saved.get("aligned") and at < end <= now < end + timedelta(seconds=60):
            return {**saved, "awaiting_direction": True}
    if now - last > grace or (now >= end and last < end):
        return {**saved, "delivery_failed": True}
    return saved


def settle(state: Record, info: Record, now: datetime) -> Record:
    """Collect a delayed final counter after withdrawal without extending control."""
    final = datetime.fromisoformat(state["last_outcome"]["end"])
    if now >= final + timedelta(seconds=60):
        info = {"readings": {}}
    check = _delivery(state["verification"], info, now)
    if check.get("awaiting_direction") and not check.get("delivery_failed"):
        return state
    state = dict(state)
    state.pop("verification")
    result = "failed" if check.get("delivery_failed") else "cancelled" if check.get("incomplete") else "completed"
    state["last_outcome"] = {**state["last_outcome"], "status": result}
    return state
