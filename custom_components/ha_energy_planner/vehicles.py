"""Vehicle identity and session boundaries for a shared home charger."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import Any, NamedTuple

from .const import (
    CONF_DEFAULT_READY_BY,
    CONF_EV_CHARGE_RATE_KW,
    CONF_EV_CHARGING,
    CONF_EV_CONNECTED,
    CONF_EV_SMART_CHARGING_READY_BY,
    CONF_EV_SMART_CHARGING_TARGET_SOC,
    CONF_EV_SOC,
    CONF_EV_SOC_PER_KWH,
)
from .ev_policy import finite
from .models import VehicleDetection
from .safety import is_restored_state

VEHICLE = "vehicle"
VEHICLES = "ev_vehicles"
VEHICLE_POWER_UNITS = ("W", "kW")
VEHICLE_POWER = "vehicle_charging_power_entity"
PORT = "port_entity"
HOME = "home_entity"
AUTO = "Auto"
MANUAL = "Manual — no tracked charging"


def vehicle_charge_rate_kw(charger_rate: float, vehicle_rate: Any = None) -> float:
    """Use a verified lower vehicle limit within the charger rating."""
    limit = finite(vehicle_rate)
    return min(limit, charger_rate) if limit is not None and limit > 0 else charger_rate


def vehicle_power_options(options: dict[str, Any], limit: Any) -> dict[str, Any]:
    """Apply a vehicle planning limit while retaining the charger safety contract."""
    return {
        **options,
        "_ev_shared_options": options,
        CONF_EV_CHARGE_RATE_KW: vehicle_charge_rate_kw(options[CONF_EV_CHARGE_RATE_KW], limit),
    }


def connection(value: Any) -> bool | None:
    """Normalize raw vehicle/charger connection states, preserving unknown."""
    value = str(value).strip().lower()
    if value in {"on", "true", "1", "connected", "plugged_in", "plugged in", "plugged"}:
        return True
    if value in {"off", "false", "0", "disconnected", "unplugged", "not_plugged_in"}:
        return False
    return None


def state_value(hass: Any, entity_id: Any) -> str:
    """Read a mapped state without treating absence as a negative result."""
    return _live_value(hass.states.get(entity_id)) if entity_id else "unknown"


def _live_value(state: Any) -> str:
    """A restored reading cannot prove either connection or disconnection."""
    return "unknown" if is_restored_state(state) else str(getattr(state, "state", "unknown"))


def home_state(value: Any) -> bool | None:
    """Accept HA zone states or an explicitly mapped home binary sensor."""
    normalized = str(value).strip().lower()
    if normalized in {"", "unknown", "unavailable", "none"}:
        return None
    return normalized in {"home", "on", "true", "1"}


class VehicleInputs(NamedTuple):
    power: set[str]
    connection: set[str]
    targets: set[str]
    soc: set[str]


def vehicle_inputs(data: Mapping[str, Any]) -> VehicleInputs:
    """Collect each profile's roles, including vehicles that are not selected."""
    inputs = VehicleInputs(set(), set(), set(), set())
    roles = {
        VEHICLE_POWER: inputs.power, PORT: inputs.connection, HOME: inputs.connection,
        CONF_EV_SMART_CHARGING_TARGET_SOC: inputs.targets, CONF_EV_SOC: inputs.soc,
    }
    for profile in data.get(VEHICLES, []):
        for key, entities in roles.items():
            if entity := profile.get(key):
                entities.add(str(entity))
    return inputs


def identify(
    hass: Any, data: Mapping[str, Any], selection: str,
) -> tuple[dict[str, Any] | None, VehicleDetection]:
    """Require unique home connection evidence; manual identity never starts power."""
    profiles = data.get(VEHICLES, [])
    if selection == MANUAL:
        return None, VehicleDetection.MANUAL
    plugged = connection(state_value(hass, data.get(CONF_EV_CONNECTED)))
    if plugged is not True:
        return None, VehicleDetection.UNPLUGGED if plugged is False else VehicleDetection.CHARGER_UNKNOWN
    if selection != AUTO:
        profile = next((p for p in profiles if p["id"] == selection), None)
        return profile, VehicleDetection.SELECTED if profile else VehicleDetection.REMOVED
    candidates = []
    uncertain = False
    for profile in profiles:
        port = connection(state_value(hass, profile.get(PORT)))
        home = home_state(state_value(hass, profile.get(HOME)))
        if port is False or home is False:
            continue
        if port is True and home is True:
            candidates.append(profile)
        else:
            uncertain = True
    if len(candidates) > 1:
        return None, VehicleDetection.MULTIPLE
    if uncertain:
        return None, VehicleDetection.UNKNOWN
    if not candidates:
        return None, VehicleDetection.WAITING
    return candidates[0], VehicleDetection.AUTO


def uses_charger_feedback(entity: str, data: Mapping[str, Any]) -> bool:
    """Keep vehicle evidence independent of the shared charger."""
    return entity in (data.get("ev_power_entity"), data.get(CONF_EV_CHARGING))


def _vehicle_power_sample(power: Any, connected_at: datetime, now: datetime) -> datetime | None:
    """Even delayed samples can contradict identity if taken in this cable session."""
    from .ev_runtime import timestamp

    if power is None or is_restored_state(power):
        return None
    sample = timestamp(power.attributes.get("sampled_at_utc", power.attributes.get("timestamp")))
    if (sample is None or not connected_at < sample <= power.last_updated <= now
            or power.attributes.get("unit_of_measurement") not in VEHICLE_POWER_UNITS
            or (finite(power.state) or 0) <= 0):
        return None
    return sample


def _charger_confirms(hass: Any, data: Mapping[str, Any], profile: dict[str, Any]) -> bool:
    """Require active feedback from the current connection before recovering."""
    from .ev import ev_charging_state_proves_active
    from .ev_telemetry import current_sample_reported_at

    charging = hass.states.get(data[CONF_EV_CHARGING]) if data.get(CONF_EV_CHARGING) else None
    plug = hass.states.get(data[CONF_EV_CONNECTED])
    if charging is None or not ev_charging_state_proves_active(charging.state) or any(
        is_restored_state(state)
        for state in (plug, charging, hass.states.get(profile[PORT]), hass.states.get(profile[HOME]))
    ):
        return False
    report = current_sample_reported_at(charging, datetime.now(UTC))
    return report is not None and report >= plug.last_changed


def valid_soc(hass: Any, entity_id: Any) -> bool:
    """Require finite measured SOC and target values, never a configured fallback."""
    try:
        value = float(state_value(hass, entity_id).strip().removesuffix("%").strip())
    except ValueError:
        return False
    return isfinite(value) and 0 <= value <= 100


class _PowerConfirmation(NamedTuple):
    vehicle_id: str
    charger_on_since: datetime


class _SessionSignature(NamedTuple):
    ownership: tuple[bool | None, str, str | None, bool]
    target: str | None
    ready_by: str | None
    soc: str | None


class VehicleSession:
    """Track selection and invalidate all commands at identity/connection boundaries."""

    def __init__(self, saved: Mapping[str, Any] | None = None) -> None:
        from .ev_runtime import timestamp

        saved = saved or {}
        self.selection = str(saved.get("selection", AUTO))
        self.was_plugged = saved.get("was_plugged") is True
        self.connected_vehicle_ids = set(saved.get("connected_vehicle_ids", []))
        self.blocked_vehicle_ids = set(saved.get("blocked_vehicle_ids", []))
        self.power_claims = set(saved.get("power_claims", []))
        self.reconnected_at = timestamp(saved.get("reconnected_at"))
        self.power_confirmation: _PowerConfirmation | None = None
        self.generation = 0
        self.projection_generation = 0
        self.signature: _SessionSignature | None = None
        self.profile: dict[str, Any] | None = None
        self.reason = VehicleDetection.WAITING
        self.allowed = False

    def note_unplug(self) -> None:
        """Do not reuse a vehicle's old connected signal for the next cable session."""
        self.power_claims.clear()
        self.power_confirmation = None
        self.reconnected_at = None
        self.blocked_vehicle_ids.update(self.connected_vehicle_ids)
        self.selection = AUTO
        self.signature = None
        self.generation += 1
        self.projection_generation = self.generation

    def note_vehicle_report(self, data: Mapping[str, Any], entity: str, state: Any) -> None:
        """Retain transient evidence even if a later report already replaced the HA state."""
        if (self.blocked_vehicle_ids and entity == data.get(CONF_EV_CONNECTED)
                and connection(_live_value(state)) is True):
            # A queued first reconnect may predate the latest availability change.
            self._remember_reconnection(state.last_changed)
        for car in data[VEHICLES]:
            if car.get(PORT) == entity:
                self._note_port(car["id"], connection(_live_value(state)))
            if self.reconnected_at is not None and car.get(VEHICLE_POWER) == entity:
                if _vehicle_power_sample(state, self.reconnected_at, datetime.now(UTC)) is not None:
                    # Queued samples can veto identity. Only current states can authorise it.
                    self.power_claims.add(car["id"])

    def _remember_reconnection(self, reported: datetime) -> datetime:
        """Keep the first on report since the last confirmed unplug for conflict checks."""
        self.reconnected_at = min(self.reconnected_at or reported, reported)
        return self.reconnected_at

    def _note_port(self, vehicle_id: str, connected: bool | None) -> None:
        """Unknown port feedback cannot establish a disconnect."""
        if connected is True:
            self.connected_vehicle_ids.add(vehicle_id)
        elif connected is False:
            self.connected_vehicle_ids.discard(vehicle_id)
            self.blocked_vehicle_ids.discard(vehicle_id)

    def update(self, hass: Any, data: Mapping[str, Any]) -> bool:
        """Recheck before planning and every command; return whether the session changed."""
        plugged = connection(state_value(hass, data.get(CONF_EV_CONNECTED)))
        if plugged is False and self.was_plugged:
            self.note_unplug()
        for car in data.get(VEHICLES, []):
            self._note_port(car["id"], connection(state_value(hass, car.get(PORT))))
        if plugged is not None:
            self.was_plugged = plugged
        self.profile, self.reason = identify(hass, data, self.selection)
        if self.blocked_vehicle_ids and (plugged or self.reconnected_at is not None):
            self._check_reconnection(hass, data)
        self.allowed = self.profile is not None and all(
            valid_soc(hass, self.profile.get(key)) for key in (CONF_EV_SOC, CONF_EV_SMART_CHARGING_TARGET_SOC)
        )
        if self.profile is not None and not self.allowed:
            self.reason = VehicleDetection.INPUTS_MISSING
        # Include target and SOC values: an in-flight start must not survive a
        # target reduction or an update proving that the vehicle is already full.
        signature = _SessionSignature(
            ownership=(plugged, self.selection, self.profile["id"] if self.profile else None, self.allowed),
            target=state_value(hass, self.profile.get(CONF_EV_SMART_CHARGING_TARGET_SOC)) if self.profile else None,
            ready_by=self.profile.get(CONF_DEFAULT_READY_BY) if self.profile else None,
            soc=state_value(hass, self.profile.get(CONF_EV_SOC)) if self.profile else None,
        )
        changed = signature != self.signature
        if changed:
            self.generation += 1
            # Only a fresh local projection can reuse a schedule across SOC reports.
            # The command generation still advances on every change.
            if self.signature is None or self.signature._replace(soc=signature.soc) != signature:
                self.projection_generation = self.generation
            self.signature = signature
        return changed

    def _check_reconnection(self, hass: Any, data: Mapping[str, Any]) -> None:
        """Remember contradictory reports even while selection is manual or ambiguous."""
        now = datetime.now(UTC)
        # Availability changes reset HA last_changed. They do not start a new
        # cable session for vetoes, but confirmation must follow the latest on.
        plug = hass.states.get(data[CONF_EV_CONNECTED])
        connected_at = self.reconnected_at or self._remember_reconnection(plug.last_changed)
        samples = {
            car["id"]: sample for car in data[VEHICLES] if (entity := car.get(VEHICLE_POWER))
            and (sample := _vehicle_power_sample(hass.states.get(entity), connected_at, now)) is not None
        }
        self.power_claims.update(samples)
        if self.selection != AUTO or not self.profile or self.profile["id"] not in self.blocked_vehicle_ids:
            return
        candidate = self.profile["id"]
        power_entity = self.profile.get(VEHICLE_POWER)
        if self.power_claims - {candidate}:
            self.profile, self.reason = None, VehicleDetection.CONFLICT
            return
        if power_entity and not uses_charger_feedback(power_entity, data):
            confirmation = _PowerConfirmation(candidate, plug.last_changed)
            if self.power_confirmation == confirmation:
                return
            if (candidate in samples and samples[candidate] > plug.last_changed
                    and now - samples[candidate] <= timedelta(minutes=5)
                    and _charger_confirms(hass, data, self.profile)):
                self.power_confirmation = confirmation
                return
        self.profile, self.reason = None, VehicleDetection.RECONNECT

    def snapshot(self) -> dict[str, Any]:
        """Persist session identities without location or raw vehicle telemetry."""
        return {
            "selection": self.selection,
            "was_plugged": self.was_plugged,
            "connected_vehicle_ids": sorted(self.connected_vehicle_ids),
            "blocked_vehicle_ids": sorted(self.blocked_vehicle_ids),
            "power_claims": sorted(self.power_claims),
            "reconnected_at": self.reconnected_at.isoformat() if self.reconnected_at else None,
        }

    def resolve(self, data: dict[str, Any]) -> dict[str, Any]:
        """Adapt a selected profile to the existing single-charger planner contract."""
        resolved = dict(data)
        resolved["_ev_configuration"] = data
        resolved["ev_detection_reason"] = self.reason
        resolved["ev_policy_allowed"] = self.allowed
        resolved["ev_vehicle_id"] = self.profile["id"] if self.profile else None
        resolved["ev_session_generation"] = self.generation
        for key in (CONF_EV_SOC, CONF_EV_SMART_CHARGING_TARGET_SOC, CONF_EV_SMART_CHARGING_READY_BY):
            resolved.pop(key, None)
        if self.profile and self.allowed:
            for key in (CONF_EV_SOC, CONF_EV_SMART_CHARGING_TARGET_SOC):
                resolved[key] = self.profile[key]
        return resolved

    def options(self, options: dict[str, Any]) -> dict[str, Any]:
        """Keep ready-by and charging characteristics with their vehicle."""
        if not self.profile:
            return options
        return {
            **vehicle_power_options(options, self.profile.get(CONF_EV_CHARGE_RATE_KW)),
            **{
                key: self.profile[key]
                for key in (
                    CONF_DEFAULT_READY_BY,
                    CONF_EV_SOC_PER_KWH,
                )
            },
        }


class VehicleCalibration:
    """Learn only intervals observed under an identified local vehicle session."""

    def __init__(self) -> None:
        self.pending: tuple[str, Any, float] | None = None

    def note_charging_change(self, old: Any, new: Any) -> None:
        """Discard interrupted intervals even when feedback events are coalesced."""
        from .ev import ev_charging_state

        previous, current = ev_charging_state(old), ev_charging_state(new)
        if current is None or (current is True and previous is not True):
            self.pending = None

    def observe(
        self,
        hass: Any,
        session: VehicleSession,
        data: dict[str, Any],
        model: dict[str, Any],
        now: Any,
        *,
        charge_rate_kw: float | None = None,
    ) -> dict[str, Any] | None:
        """Close a measured charging interval; interruptions discard partial learning."""
        from datetime import datetime
        from types import SimpleNamespace

        from .ev import build_ev_charge_calibration, ev_charge_calibration_matches, ev_charging_state

        profile = session.profile
        charging_value = state_value(hass, data.get(CONF_EV_CHARGING)).strip().lower()
        charging = None if charging_value in {"unknown", "unavailable"} else ev_charging_state(charging_value)
        if not session.allowed or not profile or charging is None:
            self.pending = None
            return None
        rate = charge_rate_kw if charge_rate_kw is not None else profile.get(CONF_EV_CHARGE_RATE_KW)
        if rate is None:
            self.pending = None
            return None
        vehicle_id = profile["id"]
        soc = float(state_value(hass, profile[CONF_EV_SOC]).strip().removesuffix("%").strip())
        if charging:
            if self.pending is None or self.pending[0] != vehicle_id:
                self.pending = (vehicle_id, now, soc)
            return None
        pending, self.pending = self.pending, None
        if pending is None or pending[0] != vehicle_id:
            return None
        samples = (
            model.get("samples", [])
            if ev_charge_calibration_matches(
                model,
                charging_entity_id=data.get(CONF_EV_CHARGING),
                soc_entity_id=profile[CONF_EV_SOC],
                charge_rate_kw=rate,
            )
            else []
        )
        points = [
            (
                datetime.fromisoformat(s["started_at"]),
                datetime.fromisoformat(s["ended_at"]),
                s["start_soc_percent"],
                s["end_soc_percent"],
            )
            for s in samples
        ]
        points.append((pending[1], now, pending[2], soc))
        charging_states, soc_states = [], []
        for start, end, start_soc, end_soc in points:
            charging_states.extend(
                [SimpleNamespace(state="on", last_updated=start), SimpleNamespace(state="off", last_updated=end)]
            )
            soc_states.extend(
                [
                    SimpleNamespace(state=str(start_soc), last_updated=start),
                    SimpleNamespace(state=str(end_soc), last_updated=end),
                ]
            )
        return build_ev_charge_calibration(
            charging_states,
            soc_states,
            charge_rate_kw=rate,
            trained_at=now,
            charging_entity_id=data[CONF_EV_CHARGING],
            soc_entity_id=profile[CONF_EV_SOC],
        )
