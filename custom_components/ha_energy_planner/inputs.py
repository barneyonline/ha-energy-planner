"""Input normalization for Energy Planner."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, fields
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, TypeGuard
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from homeassistant.const import SUN_EVENT_SUNRISE, SUN_EVENT_SUNSET, EntityStateAttribute
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from . import battery_policy
from .climate_inputs import hvac_feedback_is_observed, read_climate_inputs
from .const import (
    CONF_AMBER_EXPORT_PRICE,
    CONF_AMBER_IMPORT_PRICE,
    CONF_BATTERY_NET_POWER,
    CONF_BATTERY_SOC,
    CONF_CARBON_INTENSITY_FORECAST,
    CONF_CLIMATE_TARGET_HIGH,
    CONF_CLIMATE_TARGET_LOW,
    CONF_CLIMATE_ZONES,
    CONF_DAIKIN_CLIMATE,
    CONF_DAIKIN_POWER,
    CONF_DEFAULT_READY_BY,
    CONF_ENPHASE_AI_PROFILE,
    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_ENTITY,
    CONF_ENPHASE_FULL_BACKUP_PROFILE,
    CONF_ENPHASE_PROFILE,
    CONF_ENPHASE_SELF_CONSUMPTION_PROFILE,
    CONF_EV_CHARGING,
    CONF_EV_CONNECTED,
    CONF_EV_DAYLIGHT_LOWEST_COST_CHARGING_ENABLED,
    CONF_EV_SMART_CHARGING_READY_BY,
    CONF_EV_SMART_CHARGING_TARGET_SOC,
    CONF_EV_SOC,
    CONF_FORECAST_FRESHNESS_MINUTES,
    CONF_GRID_NET_POWER,
    CONF_HOUSEHOLD_LOAD,
    CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES,
    CONF_PERSON_ENTITIES,
    CONF_PLANNING_HORIZON_HOURS,
    CONF_PLANNING_INTERVAL_MINUTES,
    CONF_PRICE_FRESHNESS_MINUTES,
    CONF_PV_FORECAST,
    CONF_PV_FORECAST_SECONDARY,
    CONF_PV_OBSERVED,
    CONF_WEATHER,
    DEFAULT_ENPHASE_AI_PROFILE,
    DEFAULT_ENPHASE_FULL_BACKUP_PROFILE,
    DEFAULT_ENPHASE_SELF_CONSUMPTION_PROFILE,
    PERCENT_SENSOR_UNITS,
    STATE_UNKNOWN_VALUES,
)
from .enphase_profiles import profile_name as _profile_name
from .ev import ev_charger_control_entity, ev_charging_state, ev_vehicle_suspended
from .ev_resilience import load_sample_deadline, load_sample_timestamp, stale_load_source_since
from .ev_runtime import timestamp
from .ev_telemetry import current_sample_reported_at, measured, synchronized_power
from .export_limit_policy import (
    ExportTariffSource,
    export_tariff_is_fresh,
    export_tariff_issued_at,
    parse_export_tariff,
    tariff_blocks_from_source,
)
from .forecast_calibration import apply_forecast_calibration
from .forecasts import (
    ForecastSource,
    TariffForecast,
    TariffSnapshotMatch,
    capture_tariff_source_attributes,
    forecast_coverage_details,
    forecast_series_from_source,
    forecast_series_from_state,
    forecast_timestamp_status_from_state,
    interval_value_at,
    latest_forecast_valid_at_from_state,
    normalize_scalar_value,
    parse_forecast_source,
    tariff_intervals_from_source,
    tariff_snapshot_has_native_values,
    tariff_snapshot_matches,
    tariff_source_attributes,
)
from .load_forecast import STALE_MODEL_AGE, LoadIntervalCache, load_forecast_from_model, normalize_power_kw
from .models import (
    AIEvidence,
    BatteryExportEvidence,
    DaylightWindow,
    DecisionContext,
    DecisionSlot,
    InputHealth,
    OccupancyState,
    Override,
)
from .planner_values import finite_float as _finite_float_or_none
from .planner_values import split_entity_values as _split_entity_values
from .planning_grid import planning_starts
from .safety import FORCED_AREAS, is_restored_state
from .weather import WEATHER_TEMPERATURE_KEYS, weather_issued_at

_CALIBRATION_FIELDS_BY_CONFIG = {
    CONF_PV_FORECAST: "pv_forecast_kw",
}
_OBSERVATION_FIELDS_BY_CONFIG = {
    CONF_PV_OBSERVED: "pv_forecast_kw",
}
_FORECAST_VALUE_KEYS_BY_CONFIG = {
    CONF_PV_FORECAST: ("pv_forecast_kw", "pv_estimate", "estimate", "power", "watts", "value"),
    CONF_PV_FORECAST_SECONDARY: ("pv_forecast_kw", "pv_estimate", "estimate", "power", "watts", "value"),
    CONF_CARBON_INTENSITY_FORECAST: (
        "carbon_intensity_g_per_kwh",
        "carbon_intensity",
        "forecast",
        "value",
    ),
}
_OPTIONAL_NUMERIC_KINDS_BY_CONFIG = {
    CONF_DAIKIN_POWER: ("power", "power"),
    CONF_PV_FORECAST: ("power", "power"),
    CONF_HOUSEHOLD_LOAD: ("power", "power"),
    CONF_PV_OBSERVED: ("power", "power"),
}
_POINT_SENSOR_CONFIDENCE = 0.7
_TARIFF_VALUE_KEYS_BY_CONFIG = {
    CONF_AMBER_IMPORT_PRICE: ("import_price", "general_price", "per_kwh", "price", "value"),
    CONF_AMBER_EXPORT_PRICE: ("export_price", "feed_in_price", "per_kwh", "price", "value"),
}


def _daylight_windows(
    hass: HomeAssistant,
    start: datetime,
    horizon_end: datetime,
) -> list[DaylightWindow]:
    """Return sunrise-to-sunset windows intersecting the planning horizon."""
    try:
        timezone = ZoneInfo(str(getattr(hass.config, "time_zone", None) or "UTC"))
    except ZoneInfoNotFoundError:
        timezone = ZoneInfo("UTC")
    first_date = start.astimezone(timezone).date()
    last_date = horizon_end.astimezone(timezone).date()
    windows: list[DaylightWindow] = []
    current_date: date = first_date
    while current_date <= last_date:
        try:
            sunrise = get_astral_event_date(hass, SUN_EVENT_SUNRISE, current_date)
            sunset = get_astral_event_date(hass, SUN_EVENT_SUNSET, current_date)
        except (AttributeError, ValueError):
            sunrise = None
            sunset = None
        if sunrise is not None and sunset is not None and sunrise < sunset:
            sunrise = sunrise.astimezone(UTC)
            sunset = sunset.astimezone(UTC)
            if sunset > start and sunrise < horizon_end:
                windows.append(DaylightWindow(start=sunrise, end=sunset))
        current_date += timedelta(days=1)
    return windows


_REQUIRED_FORECAST_CONFIGS = {
    CONF_AMBER_IMPORT_PRICE,
    CONF_AMBER_EXPORT_PRICE,
    CONF_PV_FORECAST,
}

_LOAD_FALLBACK_SUMMARIES = {
    "live_source_available": "The live household-load sensor is available; outage fallback is not needed.",
    "source_missing": "Fallback is unavailable because the configured household-load entity is missing.",
    "source_non_numeric": "Fallback is unavailable because the household-load value is not numeric.",
    "outage_ineligible": "Missing or invalid readings made this outage ineligible; a numeric recovery is required.",
    "outage_start_unknown": "Fallback is unavailable because the outage start time cannot be verified.",
    "outage_start_in_future": "Fallback is unavailable because the outage start time is in the future.",
    "grace_disabled": "Household-load outage fallback is disabled by the configured grace period.",
    "grace_expired": "The household-load outage has exceeded the configured grace period.",
    "model_not_ready": "Fallback is unavailable because the load model is not current and quality-approved.",
    "forecast_incomplete": "Fallback is unavailable because the model does not cover the whole planning horizon.",
    "model_covering_outage": "The quality-approved load model is covering a temporary live-sensor outage.",
}


@dataclass(slots=True)
class _InputReadCache:
    """State snapshots and source parsing shared by both grids of one build."""

    states: dict[str, State | None] = field(default_factory=dict)
    load_intervals: LoadIntervalCache = field(default_factory=dict)
    forecast_sources: dict[tuple[str, tuple[str, ...], str], ForecastSource] = field(default_factory=dict)
    tariff_payloads: dict[str, TariffForecast] = field(default_factory=dict)
    tariff_sources: dict[str, ForecastSource] = field(default_factory=dict)
    export_tariffs: dict[str, ExportTariffSource | None] = field(default_factory=dict)
    ai_tariff_digests: dict[str, str] = field(default_factory=dict)
    point_tariff_prices: dict[str, float] = field(default_factory=dict)
    secondary_forecast_status: dict[tuple[str, tuple[str, ...], datetime, int], str] = field(default_factory=dict)


@dataclass(slots=True)
class _TariffInput:
    """One detached attribute snapshot and the price columns needed from it."""

    attributes: dict[str, Any]
    price_columns: set[tuple[str, ...]] = field(default_factory=set)
    export_last_updated: datetime | None = None
    shares_fingerprint: bool = False


def tariff_state_attributes(attributes: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize Home Assistant's built-in attribute names at the tariff boundary."""
    return {
        str(key) if type(key) is EntityStateAttribute else key: value
        for key, value in tariff_source_attributes(attributes).items()
    }


def _tariff_age_band(age: timedelta, timeout: timedelta) -> str:
    """Return the age classification used by price freshness and validity checks."""
    if age < timedelta():
        return "future"
    return "stale" if age > timeout else "fresh"


def _prepare_tariff_sources(
    inputs: dict[str, _TariffInput],
    interval: int,
    export_entity: str | None,
    incomplete_tariff_fingerprint_entities: Collection[str] = (),
) -> _InputReadCache:
    """Validate full tariff sources before sampling any planning horizon."""
    cache = _InputReadCache()
    for entity_id, source in inputs.items():
        tariff = TariffForecast(source.attributes)
        cache.tariff_sources[entity_id] = tariff.boundary_source(interval)
        for value_keys in source.price_columns:
            cache.forecast_sources[entity_id, value_keys, "price"] = tariff.source(interval, value_keys)
    if export_entity is not None:
        export = inputs.get(export_entity)
        cache.export_tariffs[export_entity] = (
            parse_export_tariff(export.attributes, export.export_last_updated)
            if export is not None and export.export_last_updated is not None
            else None
        )
    for entity_id in inputs.keys() & incomplete_tariff_fingerprint_entities:
        source = inputs[entity_id]
        if not tariff_snapshot_has_native_values(source.attributes):
            # Do not grant AI authority on a provider object that can change in place.
            continue
        export_tariff = cache.export_tariffs.get(entity_id)
        evidence = {
            "boundaries": _forecast_source_evidence(cache.tariff_sources[entity_id]),
            "prices": [
                (keys, _forecast_source_evidence(cache.forecast_sources[entity_id, keys, "price"]))
                for keys in sorted(source.price_columns)
            ],
            "export": (
                export_tariff.rows,
                export_tariff.confidence,
                export_tariff.issue,
                export_tariff_issued_at(source.attributes),
            )
            if export_tariff
            else None,
        }
        encoded = json.dumps(evidence, separators=(",", ":"), default=str).encode()
        cache.ai_tariff_digests[entity_id] = hashlib.sha256(encoded).hexdigest()
    return cache


def _forecast_source_evidence(source: ForecastSource) -> dict[str, Any]:
    """Include the parsed rows and cadence independent of the moving planning grid."""
    return {member.name: getattr(source, member.name) for member in fields(source)}


class InputManager:
    """Build normalized planner inputs from configured Home Assistant entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_data: Mapping[str, Any],
        options: Mapping[str, Any],
        forecast_calibration: Mapping[str, Any] | None = None,
        load_forecast_model: Mapping[str, Any] | None = None,
        load_forecast_update_reason: str | None = None,
        load_source_outage: Mapping[str, Any] | None = None,
        weather_forecast: Mapping[str, Any] | None = None,
        weather_forecast_details: Mapping[str, Any] | None = None,
        *,
        read_cache: _InputReadCache | None = None,
        observe_export_limit: bool = False,
        fingerprint_tariffs: Mapping[str, dict[str, Any] | None] | None = None,
        incomplete_tariff_fingerprint_entities: Collection[str] = (),
    ) -> None:
        """Initialize input manager."""
        self.hass = hass
        self.entry_data = dict(entry_data)
        self.options = dict(options)
        self._observe_export_limit = (
            observe_export_limit or self.options.get(CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED) is True
        )
        self.forecast_calibration = dict(forecast_calibration or {})
        self.load_forecast_model = dict(load_forecast_model or {})
        self.load_forecast_update_reason = load_forecast_update_reason
        self.load_source_outage = dict(load_source_outage or {})
        self.weather_forecast = dict(weather_forecast or {})
        self.weather_forecast_details = dict(weather_forecast_details or {})
        self.load_forecast_details: dict[str, Any] = {}
        self._fallback_until: datetime | None = None
        self.forecast_training_slots: list[dict[str, Any]] = []
        self.forecast_confidence_details: list[dict[str, Any]] = []
        self.forecast_coverage_details: list[dict[str, Any]] = []
        self._raw_forecast_series: dict[str, list[float | None]] = {}
        self._conservative_forecast_series: dict[str, list[float | None]] = {}
        self._forecast_source_issued_at: dict[str, datetime] = {}
        self._forecast_confidence_scores: list[float] = []
        self._read_cache = read_cache or _InputReadCache()
        self._tariff_inputs: dict[str, tuple[State | None, _TariffInput | None]] = {}
        self._tariff_context_at: datetime | None = None
        self._fingerprint_tariffs = fingerprint_tariffs or {}
        self._incomplete_tariff_fingerprint_entities = tuple(sorted(incomplete_tariff_fingerprint_entities))

    def build_context(self, overrides: list[Override] | None = None) -> DecisionContext:
        """Build planner inputs synchronously for offline callers."""
        return self._build_context_with_extension(overrides, _InputReadCache(), dt_util.utcnow())

    async def async_build_context(self, overrides: list[Override] | None = None) -> DecisionContext | None:
        """Capture tariff state on the loop and validate its complete payload in a worker."""
        states: dict[str, State | None] = {}
        captured: dict[str, _TariffInput] = {}
        export_entity = self.entry_data.get(CONF_AMBER_EXPORT_PRICE)
        if not export_entity or not self._observe_export_limit:
            export_entity = None
        for config_key, keys in _TARIFF_VALUE_KEYS_BY_CONFIG.items():
            entity = self.entry_data.get(config_key)
            if not entity:
                continue
            entity_id = str(entity)
            if entity_id not in states:
                states[entity_id] = self.hass.states.get(entity_id)
            state = states[entity_id]
            if state is not None:
                if entity_id not in captured:
                    attributes = tariff_state_attributes(state.attributes or {})
                    reusable = self._fingerprint_tariffs.get(entity_id)
                    if reusable is not None and tariff_snapshot_matches(
                        attributes,
                        reusable,
                        acyclic_snapshot=True,
                        match=TariffSnapshotMatch.SHARED,
                    ):
                        captured[entity_id] = _TariffInput(reusable, shares_fingerprint=True)
                    else:
                        captured[entity_id] = _TariffInput(capture_tariff_source_attributes(attributes))
                if self._valid_state(state):
                    captured[entity_id].price_columns.add(keys)
                    if entity_id == export_entity:
                        captured[entity_id].export_last_updated = state.last_updated
        self._tariff_inputs = {entity_id: (state, captured.get(entity_id)) for entity_id, state in states.items()}
        self._tariff_context_at = None
        cache = _InputReadCache()
        if captured or export_entity is not None:
            cache = await self.hass.async_add_executor_job(
                _prepare_tariff_sources,
                captured,
                int(self.options[CONF_PLANNING_INTERVAL_MINUTES]),
                export_entity,
                self._incomplete_tariff_fingerprint_entities,
            )
            if not self.tariff_inputs_current():
                return None
        cache.states = states
        # Pin the clock used for sampling so publication and dispatch can
        # detect that a still-identical State passed its freshness deadline.
        self._tariff_context_at = dt_util.utcnow()
        return self._build_context_with_extension(overrides, cache, self._tariff_context_at)

    def tariff_inputs_current(self, *, matched_fingerprint_entity_ids: set[str] | None = None) -> bool:
        """Check current input and report fingerprint rows matched by this call."""
        now = dt_util.utcnow()
        if matched_fingerprint_entity_ids is not None:
            matched_fingerprint_entity_ids.clear()
        matched_ids: set[str] = set()
        for entity_id, (state, snapshot) in self._tariff_inputs.items():
            current = self.hass.states.get(entity_id)
            if state is None or current is None:
                if state is not current:
                    return False
                continue
            assert snapshot is not None
            if current.state != state.state or is_restored_state(current) != is_restored_state(state):
                return False
            attributes = tariff_state_attributes(current.attributes or {})
            if snapshot.shares_fingerprint and tariff_snapshot_matches(
                attributes,
                snapshot.attributes,
                acyclic_snapshot=True,
                match=TariffSnapshotMatch.SHARED,
            ):
                matched_ids.add(entity_id)
            elif not tariff_snapshot_matches(attributes, snapshot.attributes, acyclic_snapshot=True):
                # A provider can mutate nested attributes without replacing the
                # State or emitting a state change event.
                return False
            if not self._tariff_update_times_agree(
                snapshot,
                state.last_updated,
                current.last_updated,
                now=now,
            ):
                return False
        if matched_fingerprint_entity_ids is not None:
            matched_fingerprint_entity_ids.update(matched_ids)
        return True

    def ai_tariff_identity(self) -> dict[str, Any] | None:
        """Tie AI to parsed tariff evidence when the raw refresh fingerprint is unavailable."""
        sampled_at = self._tariff_context_at
        assert sampled_at is not None
        timeout = timedelta(minutes=int(self.options[CONF_PRICE_FRESHNESS_MINUTES]))
        identity = {}
        for entity_id in self._incomplete_tariff_fingerprint_entities:
            if (digest := self._read_cache.ai_tariff_digests.get(entity_id)) is None:
                return None
            state, _ = self._tariff_inputs[entity_id]
            assert state is not None
            export_tariff = self._read_cache.export_tariffs.get(entity_id)
            identity[entity_id] = {
                "digest": digest,
                "state": state.state,
                "point_price": self._read_cache.point_tariff_prices.get(entity_id),
                "freshness": _tariff_age_band(sampled_at - state.last_updated, timeout),
                "export_fresh": export_tariff_is_fresh(export_tariff.updated_at, sampled_at, self.options)
                if export_tariff is not None
                else None,
            }
        return identity

    def ai_evidence(self, context: DecisionContext, targets: dict[str, str]) -> AIEvidence:
        """Bound AI authority by the freshness of evidence used for offered areas."""
        now = context.created_at
        meter_until = None
        deadlines: list[datetime] = []
        price_age = timedelta(minutes=int(self.options[CONF_PRICE_FRESHNESS_MINUTES]))
        forecast_age = timedelta(minutes=int(self.options[CONF_FORECAST_FRESHNESS_MINUTES]))
        if "export_limit" in targets:
            entity_id = self.entry_data.get(CONF_AMBER_EXPORT_PRICE)
            if entity_id and (captured := self._tariff_inputs.get(entity_id)) is not None:
                state, snapshot = captured
                if state is not None and snapshot is not None:
                    issued = export_tariff_issued_at(snapshot.attributes, state.last_updated)
                    if issued is not None:
                        deadlines.append(issued + price_age)
        if set(targets) - {"export_limit"}:
            for key in (CONF_AMBER_IMPORT_PRICE, CONF_AMBER_EXPORT_PRICE):
                entity_id = self.entry_data.get(key)
                if entity_id and (captured := self._tariff_inputs.get(entity_id)) and captured[0] is not None:
                    deadlines.append(captured[0].last_updated + price_age)
            for key in (CONF_PV_FORECAST, CONF_PV_FORECAST_SECONDARY):
                if (state := self._state(self.entry_data.get(key))) is not None and self._valid_state(state):
                    # Timestamped PV can remain usable through its own forecast coverage.
                    # Optional stale sources and sources already replaced by fallback are independent.
                    deadline = state.last_updated + forecast_age
                    if deadline >= now:
                        deadlines.append(deadline)
            if self.load_forecast_details.get("fallback_applied"):
                # Never reconstruct authority from a rounded display countdown.
                deadlines.append(self._fallback_until or now)
            elif entity_id := self.entry_data.get(CONF_HOUSEHOLD_LOAD):
                # Only an unmapped or explicitly substituted meter is optional.
                load = self._state(entity_id)
                meter_until = now
                if self.sampled_household_power_kw() is not None:
                    # HA can advance last_reported on the cached State while
                    # the coordinator awaits other work after building context.
                    # Source timestamps still belong to the captured reading.
                    meter_until = load_sample_deadline(load, now, self.options, observed_at=dt_util.utcnow()) or now
        if {"heat", "cool"} & targets.keys():
            if expires := context.weather_evidence.get("grace_expires_at"):
                if (weather_deadline := dt_util.parse_datetime(str(expires))) is not None and weather_deadline.tzinfo:
                    deadlines.append(weather_deadline)
        return AIEvidence(min(deadlines, default=None), meter_until)

    def ai_power_snapshot(self, now: datetime) -> dict[str, float | None]:
        """Read optional telemetry without changing input health or dispatch evidence."""

        def power(key: str, *, signed: bool = False) -> float | None:
            state = self._state(self.entry_data.get(key))
            if not self._valid_state(state):
                return None
            reported = self.sampled_power_at(self.entry_data.get(key))
            if reported is None or not timedelta(0) <= now - reported <= timedelta(minutes=5):
                return None
            value = _finite_float_or_none(state.state)
            if value is None or (not signed and value < 0):
                return None
            unit = _attribute_value(state.attributes, "unit_of_measurement", "unit")
            magnitude = normalize_power_kw(abs(value), str(unit or ""))
            return -magnitude if magnitude is not None and value < 0 else magnitude

        return {
            "household": power(CONF_HOUSEHOLD_LOAD),
            "solar": power(CONF_PV_OBSERVED),
            "grid": power(CONF_GRID_NET_POWER, signed=True),
            "battery": power(CONF_BATTERY_NET_POWER, signed=True),
            "hvac": power(CONF_DAIKIN_POWER),
        }

    def sampled_power_at(self, entity_id: str | None) -> datetime | None:
        """Use the same cached meter state for the timestamp and the power value."""
        state = self._state(entity_id)
        # Enphase publishes one live status snapshot as separate HA states.
        # Their HA publication times differ even for a single physical sample.
        if (
            state is not None
            and "sampled_at_utc" not in state.attributes
            and "live_status_received_at_utc" in state.attributes
        ):
            return timestamp(state.attributes["live_status_received_at_utc"])
        return load_sample_timestamp(state) if state is not None else None

    def sampled_ev_power_with_load(self, now: datetime) -> float | None:
        """Only compare EV deltas when both meters share a source timestamp."""
        gross_at = self.sampled_power_at(self.entry_data.get(CONF_HOUSEHOLD_LOAD))
        ev = self._state(self.entry_data.get("ev_power_entity"))
        return synchronized_power(ev, gross_at, now)

    def sampled_household_power_kw(self) -> float | None:
        """Return the same raw load sample used to build this refresh."""
        state = self._state(self.entry_data.get(CONF_HOUSEHOLD_LOAD))
        if not self._valid_state(state):
            return None
        unit = _attribute_value(state.attributes or {}, "unit_of_measurement", "unit")
        return normalize_power_kw(state.state, str(unit or ""))

    def _tariff_update_times_agree(
        self,
        snapshot: _TariffInput,
        previous: datetime,
        current: datetime,
        *,
        now: datetime,
    ) -> bool:
        """Check that tariff freshness still agrees with the sampled context."""
        sampled_at = self._tariff_context_at or now
        if snapshot.export_last_updated is not None:
            # Export Limit uses the provider issue time when supplied and
            # independently requires an exact HA update time on fallback.
            issued_at = export_tariff_issued_at(snapshot.attributes, previous)
            if previous != current and issued_at != export_tariff_issued_at(snapshot.attributes, current):
                return False
            if export_tariff_is_fresh(issued_at, sampled_at, self.options) != export_tariff_is_fresh(
                issued_at,
                now,
                self.options,
            ):
                return False
        timeout = timedelta(minutes=int(self.options[CONF_PRICE_FRESHNESS_MINUTES]))
        before, after = sampled_at - previous, now - current
        # The ordinary price planner uses both past freshness and the
        # not-in-the-future check for coverage diagnostics and validity retry.
        return _tariff_age_band(before, timeout) == _tariff_age_band(after, timeout)

    def _build_context_with_extension(
        self,
        overrides: list[Override] | None,
        cache: _InputReadCache,
        now: datetime,
    ) -> DecisionContext:
        """Extend EV forecasts without weakening the configured control-health horizon."""
        from math import ceil

        from .planner_ev import _next_ready_by

        self._read_cache = cache
        context = self._build_context(overrides, now=now)
        if (
            not self.entry_data.get(CONF_EV_SOC)
            or context.ev_target_soc_percent is None
            or context.ev_connected is False
        ):
            return context
        ready = _next_ready_by(context.created_at, context.ev_ready_by or "07:00", context.local_timezone)
        configured = int(self.options[CONF_PLANNING_HORIZON_HOURS])
        horizon = min(48, max(configured, ceil((ready - context.created_at).total_seconds() / 3600)))
        if horizon <= configured:
            return context
        extended_manager = InputManager(
            self.hass,
            self.entry_data,
            {**self.options, CONF_PLANNING_HORIZON_HOURS: horizon},
            forecast_calibration=self.forecast_calibration,
            load_forecast_model=self.load_forecast_model,
            load_forecast_update_reason=self.load_forecast_update_reason,
            load_source_outage=self.load_source_outage,
            weather_forecast=self.weather_forecast,
            weather_forecast_details=self.weather_forecast_details,
            read_cache=self._read_cache,
        )
        extended = extended_manager._build_context(overrides, now=context.created_at, ev_extension=True)
        context.slots[-1] = extended.slots[len(context.slots) - 1]
        context.slots.extend(extended.slots[len(context.slots) :])
        context.daylight_windows = extended.daylight_windows
        context.ev_evidence["requested_horizon_hours"] = horizon
        context.ev_evidence["extended_forecast_issues"] = extended.input_issues[:12]
        if context.battery_export_evidence:
            context.battery_export_evidence["extension_unsafe"] = extended.input_health != InputHealth.HEALTHY
            context.battery_export_evidence["extension_confidence"] = extended.forecast_confidence
        return context

    def _build_context(
        self,
        overrides: list[Override] | None = None,
        *,
        now: datetime | None = None,
        ev_extension: bool = False,
    ) -> DecisionContext:
        """Build one detached context at an explicit shared forecast origin."""
        now = now or dt_util.utcnow()
        self._forecast_confidence_scores = []
        self.forecast_confidence_details = []
        self.forecast_coverage_details = []
        interval = int(self.options[CONF_PLANNING_INTERVAL_MINUTES])
        horizon = int(self.options[CONF_PLANNING_HORIZON_HOURS])
        tariffs = []
        import_intervals = None
        self._tariff_source_details: dict[str, dict[str, Any]] = {}
        self._read_cache.point_tariff_prices.clear()
        for key in _TARIFF_VALUE_KEYS_BY_CONFIG:
            entity = self.entry_data.get(key)
            state = self._state(entity)
            if state is not None:
                source_key = str(entity)
                if (source := self._read_cache.tariff_sources.get(source_key)) is None:
                    source = self._read_cache.tariff_sources[source_key] = self._tariff_forecast(
                        source_key,
                        state,
                    ).boundary_source(interval)
                details: dict[str, Any] = {}
                intervals = tariff_intervals_from_source(
                    source,
                    details=details,
                    slot_starts=[now, now + timedelta(hours=horizon)],
                )
                if key == CONF_AMBER_IMPORT_PRICE:
                    import_intervals = intervals
                timeout = timedelta(minutes=int(self.options[CONF_PRICE_FRESHNESS_MINUTES]))
                fresh = _tariff_age_band(now - state.last_updated, timeout) == "fresh"
                details.update(source_freshness="fresh" if fresh else "stale", next_retry_at=None)
                # Retry only a known, imminent validity boundary, never poll for
                # missing data. Coverage remains unsafe until that instant.
                if (
                    fresh
                    and intervals
                    and not any(
                        datetime.fromisoformat(row["start"]) <= now < datetime.fromisoformat(row["end"])
                        for row in intervals
                    )
                ):
                    upcoming = [
                        datetime.fromisoformat(row["start"])
                        for row in intervals
                        if now < datetime.fromisoformat(row["start"]) <= now + timedelta(seconds=2)
                    ]
                    if upcoming:
                        details["next_retry_at"] = min(upcoming).isoformat()
                self._tariff_source_details[key] = details
                tariffs.extend(intervals)
        self._slot_starts = planning_starts(now, horizon, interval, tariffs)
        import_prices, import_issue = self._required_series(
            CONF_AMBER_IMPORT_PRICE,
            _TARIFF_VALUE_KEYS_BY_CONFIG[CONF_AMBER_IMPORT_PRICE],
            "price",
            now,
            horizon,
            interval,
        )
        export_prices, export_issue = self._required_series(
            CONF_AMBER_EXPORT_PRICE,
            _TARIFF_VALUE_KEYS_BY_CONFIG[CONF_AMBER_EXPORT_PRICE],
            "price",
            now,
            horizon,
            interval,
        )
        pv_forecasts, pv_issue = self._required_series(
            CONF_PV_FORECAST,
            _FORECAST_VALUE_KEYS_BY_CONFIG[CONF_PV_FORECAST],
            "power",
            now,
            horizon,
            interval,
            secondary_config_key=CONF_PV_FORECAST_SECONDARY,
        )
        baseline_loads, load_issue = self._built_in_load_series(
            now,
            horizon,
            interval,
        )
        carbon_intensities, carbon_issue = self._optional_series(
            CONF_CARBON_INTENSITY_FORECAST,
            _FORECAST_VALUE_KEYS_BY_CONFIG[CONF_CARBON_INTENSITY_FORECAST],
            "carbon_intensity",
            now,
            horizon,
            interval,
        )
        carbon_issue = _advisory_issue(carbon_issue)
        training_indices = _forecast_training_indices(horizon, interval, self._slot_starts)
        self.forecast_training_slots = [
            {
                "valid_at": self._slot_starts[index],
                "pv_forecast_kw_issued_at": self._forecast_source_issued_at.get("pv_forecast_kw"),
                "pv_forecast_kw": _series_value(self._raw_forecast_series.get("pv_forecast_kw", pv_forecasts), index),
                "baseline_load_forecast_kw_issued_at": self._forecast_source_issued_at.get("baseline_load_forecast_kw"),
                "baseline_load_forecast_kw": _series_value(
                    self._raw_forecast_series.get("baseline_load_forecast_kw", baseline_loads),
                    index,
                ),
            }
            for index in training_indices
        ]
        battery_soc, battery_issue = self._numeric_state(CONF_BATTERY_SOC)
        if not self.entry_data.get(CONF_BATTERY_SOC) and not self.options.get("enphase_control_enabled"):
            from .enphase_charger import charger_entities

            if charger_entities(self.hass, self.entry_data):
                battery_issue = None
        ev_soc, ev_issue = self._optional_numeric_state(CONF_EV_SOC)
        if self.entry_data.get(CONF_EV_CONNECTED):
            ev_connected, ev_connected_issue = self._optional_bool_state(CONF_EV_CONNECTED)
        else:
            ev_connected = None
            ev_connected_issue = None
        ev_charging, ev_charging_issue = self._optional_bool_state(CONF_EV_CHARGING)
        ev_control = self._state(ev_charger_control_entity(self.entry_data))
        ev_power_kw = measured(self._state(self.entry_data.get("ev_power_entity")), now, "power")
        if self.entry_data.get(CONF_EV_SMART_CHARGING_TARGET_SOC):
            ev_target_soc, ev_target_soc_issue = self._optional_soc_state(CONF_EV_SMART_CHARGING_TARGET_SOC)
        else:
            ev_target_soc = None
            ev_target_soc_issue = None
        if self.entry_data.get(CONF_EV_SMART_CHARGING_READY_BY):
            ev_ready_by, ev_ready_by_issue = self._optional_ready_by_state(CONF_EV_SMART_CHARGING_READY_BY)
        else:
            ev_ready_by = str(self.options.get(CONF_DEFAULT_READY_BY, "07:00"))
            ev_ready_by_issue = None
        if not self.entry_data.get("ev_policy_allowed", True):
            ev_issue = ev_connected_issue = ev_charging_issue = ev_target_soc_issue = ev_ready_by_issue = None
        enphase_profile, enphase_profile_issue = self._optional_string_state(CONF_ENPHASE_PROFILE)
        hvac_mode, hvac_temperature, hvac_issue = self._optional_climate_state(CONF_DAIKIN_CLIMATE)
        hvac_power, hvac_power_issue = self._optional_numeric_state(CONF_DAIKIN_POWER)
        outdoor_temperature, weather_forecasts, weather_issue = self._optional_weather_temperatures(
            CONF_WEATHER,
            now,
            horizon,
            interval,
        )
        weather_issue = _advisory_issue(weather_issue)
        comfort_low, comfort_low_issue = self._optional_numeric_state(CONF_CLIMATE_TARGET_LOW)
        comfort_high, comfort_high_issue = self._optional_numeric_state(CONF_CLIMATE_TARGET_HIGH)

        slots = []
        for index, at in enumerate(self._slot_starts):
            slots.append(
                DecisionSlot(
                    valid_at=at,
                    end_at=(
                        self._slot_starts[index + 1]
                        if index + 1 < len(self._slot_starts)
                        else now + timedelta(hours=horizon)
                    ),
                    import_price=_series_value(import_prices, index),
                    export_price=_series_value(export_prices, index),
                    pv_forecast_kw=_series_value(pv_forecasts, index),
                    baseline_load_forecast_kw=_series_value(baseline_loads, index),
                    pv_forecast_lower_kw=_series_value(
                        self._conservative_forecast_series.get("pv_forecast_kw", pv_forecasts), index
                    ),
                    baseline_load_forecast_upper_kw=_series_value(
                        self._conservative_forecast_series.get("baseline_load_forecast_kw", baseline_loads), index
                    ),
                    carbon_intensity_g_per_kwh=_series_value(carbon_intensities, index),
                    outdoor_temperature_forecast_c=_series_value(weather_forecasts, index),
                    occupied=None,
                )
            )

        issues = [
            issue
            for issue in [
                import_issue,
                export_issue,
                pv_issue,
                load_issue,
                carbon_issue,
                battery_issue,
                ev_issue,
                ev_connected_issue,
                ev_charging_issue,
                ev_target_soc_issue,
                ev_ready_by_issue,
                enphase_profile_issue,
                hvac_issue,
                hvac_power_issue,
                weather_issue,
                comfort_low_issue,
                comfort_high_issue,
                *self._freshness_issues(now),
            ]
            if issue
        ]

        occupancy_state = self._occupancy_state()
        if occupancy_state == OccupancyState.UNKNOWN:
            issues.append("occupancy_unknown")
        health_issues = issues
        if self.options.get(FORCED_AREAS):
            # A shorter forecast must still cover the interval being controlled.
            current = slots[0]
            for key, value in (
                (CONF_AMBER_IMPORT_PRICE, current.import_price),
                (CONF_AMBER_EXPORT_PRICE, current.export_price),
                (CONF_PV_FORECAST, current.pv_forecast_kw),
                (CONF_HOUSEHOLD_LOAD, current.baseline_load_forecast_kw),
            ):
                if value is None:
                    issues.append(f"{key}_missing_current_interval")
            health_issues = [issue for issue in issues if not issue.endswith("_incomplete_horizon")]
        input_health = self._health_from_issues(health_issues)
        forecast_confidence = _combined_confidence(self._forecast_confidence_scores)
        forecast_confidence_by_source = {
            str(item["config_key"]): float(item["confidence"])
            for item in self.forecast_confidence_details
            if item.get("config_key") is not None
        }
        daylight_windows = (
            _daylight_windows(self.hass, now, now + timedelta(hours=horizon))
            if bool(self.options.get(CONF_EV_DAYLIGHT_LOWEST_COST_CHARGING_ENABLED, False))
            else []
        )
        export_limit = self._export_limit_evidence(now) if not ev_extension and self._observe_export_limit else {}
        return DecisionContext(
            export_limit=export_limit,
            battery_export_evidence=self.battery_export_evidence(now),
            created_at=now,
            plan_id=uuid4().hex,
            slots=slots,
            current_battery_soc_percent=battery_soc,
            current_ev_soc_percent=ev_soc,
            occupancy_state=occupancy_state,
            input_health=input_health,
            current_enphase_profile=enphase_profile,
            enphase_ai_profile=_profile_name(self.entry_data, CONF_ENPHASE_AI_PROFILE, DEFAULT_ENPHASE_AI_PROFILE),
            enphase_arbitrage_profile=_profile_name(
                self.entry_data,
                CONF_ENPHASE_SELF_CONSUMPTION_PROFILE,
                DEFAULT_ENPHASE_SELF_CONSUMPTION_PROFILE,
            ),
            enphase_self_consumption_profile=_profile_name(
                self.entry_data,
                CONF_ENPHASE_SELF_CONSUMPTION_PROFILE,
                DEFAULT_ENPHASE_SELF_CONSUMPTION_PROFILE,
            ),
            enphase_full_backup_profile=_profile_name(
                self.entry_data,
                CONF_ENPHASE_FULL_BACKUP_PROFILE,
                DEFAULT_ENPHASE_FULL_BACKUP_PROFILE,
            ),
            current_hvac_mode=hvac_mode,
            current_hvac_temperature_c=hvac_temperature,
            current_hvac_power_kw=hvac_power,
            current_outdoor_temperature_c=outdoor_temperature,
            ev_detection_reason=self.entry_data.get("ev_detection_reason"),
            ev_policy_allowed=self.entry_data.get("ev_policy_allowed", True),
            ev_vehicle_id=self.entry_data.get("ev_vehicle_id"),
            ev_session_generation=self.entry_data.get("ev_session_generation"),
            ev_connected=ev_connected,
            ev_charging=ev_charging,
            ev_evidence={
                "vehicle_suspended": ev_vehicle_suspended(
                    getattr(self._state(self.entry_data.get(CONF_EV_CHARGING)), "state", None)
                ),
                "start_control_off": getattr(ev_control, "state", None) == "off",
                "measured_charging": bool(ev_power_kw),
            },
            ev_target_soc_percent=ev_target_soc,
            ev_ready_by=ev_ready_by,
            occupied_temperature_low_c=comfort_low,
            occupied_temperature_high_c=comfort_high,
            active_overrides=overrides or [],
            climate_zone_entities=_split_entity_values(self.entry_data.get(CONF_CLIMATE_ZONES)),
            input_issues=issues,
            forecast_confidence=forecast_confidence,
            forecast_confidence_by_source=forecast_confidence_by_source,
            local_timezone=str(getattr(getattr(self.hass, "config", None), "time_zone", None) or "UTC"),
            daylight_windows=daylight_windows,
            weather_evidence=dict(self.weather_forecast_details),
            climate_inputs={}
            if ev_extension
            else read_climate_inputs(
                self.hass,
                dict(self.entry_data),
                dict(self.options),
                now,
                now + timedelta(hours=horizon),
                {
                    **self.load_forecast_details,
                    "hvac_power_subtracted": self.load_forecast_model.get("cleaning", {}).get("hvac_power_subtracted"),
                },
                tariff_intervals=import_intervals if import_intervals is not None else [],
                read_state=self._state,
            ),
        )

    def battery_export_evidence(self, now: datetime) -> BatteryExportEvidence:
        """Read only for recommendations. Leave tariff authority and other models untouched."""
        if not battery_policy.enabled(self.options):
            return {}
        from .enphase_export_limit import feedback

        def stale(key: str) -> bool:
            state = self._state(self.entry_data.get(key))
            return current_sample_reported_at(state, now, max_age_seconds=15 * 60) is None

        result: BatteryExportEvidence = {
            "soc_stale": stale(CONF_BATTERY_SOC),
            "profile_stale": stale(CONF_ENPHASE_PROFILE),
        }
        profile = self._state(self.entry_data.get(CONF_ENPHASE_PROFILE))
        status = (getattr(profile, "attributes", {}) or {}).get("control_update_status")
        result["profile_unsettled"] = status not in ("idle", "confirmed")
        soc = self._state(self.entry_data.get(CONF_BATTERY_SOC))
        unit = _attribute_value(getattr(soc, "attributes", {}) or {}, "unit_of_measurement", "unit")
        result["invalid_soc_unit"] = str(unit).strip().lower() not in PERCENT_SENSOR_UNITS
        cleaning = self.load_forecast_model.get("cleaning", {})
        result["load_excludes_ev"] = cleaning.get("ev_clean_all_chunks") is True
        result["load_excludes_hvac"] = cleaning.get("hvac_clean_all_chunks") is True
        if not self._observe_export_limit and (entity := self.entry_data.get(CONF_ENPHASE_EXPORT_LIMIT_ENTITY)):
            observed, issue = feedback(self.hass, entity, now)
            result["gateway_unsettled"] = bool(issue or observed.get("pending"))
            result["gateway_cap_kw"] = None if observed.get("watts") is None else observed["watts"] / 1000
        return result

    def _export_limit_evidence(self, now: datetime) -> dict[str, Any]:
        from .enphase_export_limit import evidence, evidence_for_tariff

        data, options = dict(self.entry_data), dict(self.options)
        entity = data.get(CONF_AMBER_EXPORT_PRICE)
        if entity in self._read_cache.export_tariffs:
            blocks = tariff_blocks_from_source(self._read_cache.export_tariffs[entity], now, options)
            return evidence_for_tariff(self.hass, data, now, blocks)
        return evidence(self.hass, data, options, now)

    def _numeric_state(self, config_key: str) -> tuple[float | None, str | None]:
        entity_id = self.entry_data.get(config_key)
        if not entity_id:
            return None, f"{config_key}_not_configured"
        state = self._state(entity_id)
        if not self._valid_state(state):
            return None, f"{config_key}_unavailable"
        value = _finite_float_or_none(state.state)
        if value is None:
            return None, f"{config_key}_non_numeric"
        return value, None

    def retained_hvac_tariff_slots(self, context: DecisionContext) -> list[DecisionSlot] | None:
        """Resample fresh tariffs on the owned cycle's original grid, including after restart.

        Rebuilding the grid at each refresh makes the preceding cheap slot overlap
        a persisted peak by seconds. Keep the cycle's time origin, not its prices.
        None means no legacy cycle; an empty list means its evidence is missing.
        """
        control = context.hvac_control
        if not control.get("period_start") or control.get("economic_policy_version"):
            return None
        try:
            peak = datetime.fromisoformat(str(control["period_start"]).replace("Z", "+00:00"))
            if peak.tzinfo is None:
                return []
        except (TypeError, ValueError):
            return []
        if (
            context.climate_inputs.get("tariff_intervals")
            and context.slots
            and all(slot.end_at is not None for slot in context.slots)
        ):
            # Native boundaries already remain stable between refreshes. Keep
            # every provider boundary, including short price intervals.
            return list(context.slots)
        interval_minutes = int(self.options[CONF_PLANNING_INTERVAL_MINUTES])
        interval = timedelta(minutes=interval_minutes)
        origin = peak + ((context.created_at - peak) // interval) * interval
        entity = self.entry_data.get(CONF_AMBER_IMPORT_PRICE)
        state = self._state(entity)
        if not self._valid_state(state):
            return []
        value_keys = _TARIFF_VALUE_KEYS_BY_CONFIG[CONF_AMBER_IMPORT_PRICE]
        source = self._read_cache.forecast_sources.get((str(entity), value_keys, "price"))
        if source is None:
            source = parse_forecast_source(state, interval_minutes, value_keys, "price")
        prices = forecast_series_from_source(
            source,
            issued_at=origin,
            horizon_hours=int(self.options[CONF_PLANNING_HORIZON_HOURS]) + 1,
            interval_minutes=interval_minutes,
            require_timestamped=True,
        )
        if not prices:
            return []
        # A provider can discard the source interval containing the old origin.
        # Only the remaining current interval needs coverage, which the ordinary
        # current-time input parser has already evaluated. Never fill future gaps.
        if prices[0] is None and origin < context.created_at and context.slots:
            prices[0] = context.slots[0].import_price
        return [DecisionSlot(origin + index * interval, price, None, None, None) for index, price in enumerate(prices)]

    def _required_series(
        self,
        config_key: str,
        value_keys: tuple[str, ...],
        value_kind: str,
        now: datetime,
        horizon: int,
        interval: int,
        *,
        secondary_config_key: str | None = None,
    ) -> tuple[list[float | None], str | None]:
        entity_id = self.entry_data.get(config_key)
        slot_count = len(getattr(self, "_slot_starts", [])) or int((horizon * 60) / interval)
        if not entity_id:
            return [None] * slot_count, f"{config_key}_not_configured"
        state = self._state(entity_id)
        if not self._valid_state(state):
            return [None] * slot_count, f"{config_key}_unavailable"
        calibration_field = _CALIBRATION_FIELDS_BY_CONFIG.get(config_key)
        source_states = [(config_key, str(entity_id), state)]
        secondary_entity_id = self.entry_data.get(secondary_config_key) if secondary_config_key else None
        secondary_state = self._state(secondary_entity_id) if secondary_entity_id else None
        if secondary_config_key and secondary_entity_id:
            secondary_status = self._secondary_forecast_status(
                str(secondary_entity_id),
                secondary_state,
                now,
                value_keys,
                interval,
            )
            if secondary_status == "usable":
                assert secondary_state is not None
                source_states.append((secondary_config_key, str(secondary_entity_id), secondary_state))
            else:
                self.forecast_coverage_details.append(
                    {
                        "config_key": secondary_config_key,
                        "entity_id": str(secondary_entity_id),
                        "classification": secondary_status,
                        "first_timestamp": None,
                        "last_timestamp": None,
                        "covered_hours": 0.0,
                        "continuous_hours": 0.0,
                        "leading_missing_slots": slot_count,
                        "trailing_missing_slots": slot_count,
                        "internal_missing_slots": 0,
                    }
                )
        source_issued_at = _forecast_source_issued_at(state, now)
        if calibration_field:
            self._forecast_source_issued_at[calibration_field] = source_issued_at

        source_forecasts = []
        for source_config, source_entity, source_state in source_states:
            source = self._parsed_forecast_source(source_entity, source_state, interval, value_keys, value_kind)
            source_forecasts.append(
                forecast_series_from_source(
                    source,
                    issued_at=now,
                    horizon_hours=horizon,
                    interval_minutes=interval,
                    require_timestamped=source_config != config_key,
                    slot_starts=getattr(self, "_slot_starts", None),
                )
            )
        forecasts = [item for item in source_forecasts if item]
        forecast = _stitch_forecast_series(forecasts, slot_count) if forecasts else None
        if forecast:
            primary_forecast = source_forecasts[0]
            raw_forecast = list(primary_forecast or [None] * slot_count)
            coverage_details = forecast_coverage_details(
                forecast,
                starts_at=now,
                interval_minutes=interval,
                slot_starts=getattr(self, "_slot_starts", None),
                horizon_end=now + timedelta(hours=horizon),
            )
            coverage_details.update(getattr(self, "_tariff_source_details", {}).get(config_key, {}))
            coverage = float(coverage_details["coverage_ratio"])
            self._record_forecast_confidence(
                min(_state_confidence(source_state, default=1.0) for _, _, source_state in source_states) * coverage,
                config_key=config_key,
                entity_id=",".join(item[1] for item in source_states),
                source=(
                    "forecast_series_stitched"
                    if len(forecasts) > 1
                    else "forecast_series"
                    if coverage == 1.0
                    else "forecast_series_partial"
                ),
                details={
                    **coverage_details,
                    "source_count": len(forecasts),
                },
            )
            padded = list(forecast[:slot_count])
            if calibration_field:
                self._raw_forecast_series[calibration_field] = list(raw_forecast[:slot_count])
                lead_offset_minutes = (now - source_issued_at).total_seconds() / 60
                if lead_offset_minutes >= 0:
                    starts = getattr(
                        self, "_slot_starts", [now + timedelta(minutes=i * interval) for i in range(len(padded))]
                    )
                    slot_leads = [(at - source_issued_at).total_seconds() / 60 for at in starts]
                    uncertainty_mode = "lower" if calibration_field == "pv_forecast_kw" else "upper"
                    conservative = apply_forecast_calibration(
                        padded,
                        self.forecast_calibration,
                        calibration_field,
                        interval_minutes=interval,
                        lead_offset_minutes=lead_offset_minutes,
                        slot_lead_minutes=slot_leads,
                        uncertainty_mode=uncertainty_mode,
                    )
                    expected = apply_forecast_calibration(
                        padded,
                        self.forecast_calibration,
                        calibration_field,
                        interval_minutes=interval,
                        lead_offset_minutes=lead_offset_minutes,
                        slot_lead_minutes=slot_leads,
                    )
                    self._conservative_forecast_series[calibration_field] = _retain_uncalibrated_secondary_slots(
                        padded,
                        conservative,
                        raw_forecast,
                    )
                    padded = _retain_uncalibrated_secondary_slots(padded, expected, raw_forecast)
            classification = str(coverage_details["classification"])
            issue = (
                None
                if classification == "healthy"
                else f"{config_key}_forecast_coverage_degraded"
                if classification == "degraded"
                else f"{config_key}_incomplete_horizon"
            )
            return padded, issue

        value = _finite_float_or_none(state.state)
        if value is None:
            self._record_forecast_confidence(
                0.0,
                config_key=config_key,
                entity_id=str(entity_id),
                source="invalid_state",
            )
            return [None] * slot_count, f"{config_key}_non_numeric"
        attributes = getattr(state, "attributes", {}) or {}
        unit = str(_attribute_value(attributes, "unit_of_measurement", "unit") or "")
        value = normalize_scalar_value(value, value_kind=value_kind, value_key=value_keys[0], unit=unit)
        if config_key in _TARIFF_VALUE_KEYS_BY_CONFIG:
            self._read_cache.point_tariff_prices[str(entity_id)] = value
        if config_key in _REQUIRED_FORECAST_CONFIGS:
            point_series = [value, *([None] * max(slot_count - 1, 0))]
            coverage_details = forecast_coverage_details(
                point_series,
                starts_at=now,
                interval_minutes=interval,
                slot_starts=getattr(self, "_slot_starts", None),
                horizon_end=now + timedelta(hours=horizon),
            )
            self._record_forecast_confidence(
                _POINT_SENSOR_CONFIDENCE * float(coverage_details["coverage_ratio"]),
                config_key=config_key,
                entity_id=str(entity_id),
                source="point_value_only",
                details={**coverage_details, "source_count": 0, "point_value_only": True},
            )
            return point_series, f"{config_key}_incomplete_horizon"
        self._record_forecast_confidence(
            _POINT_SENSOR_CONFIDENCE,
            config_key=config_key,
            entity_id=str(entity_id),
            source="point_value_repeated",
        )
        return [value] * slot_count, None

    def _built_in_load_series(
        self,
        now: datetime,
        horizon: int,
        interval: int,
    ) -> tuple[list[float | None], str | None]:
        """Return the Recorder-trained household baseline load forecast."""
        slot_count = len(getattr(self, "_slot_starts", [])) or int(horizon * 60 / interval)
        entity_id = str(self.entry_data.get(CONF_HOUSEHOLD_LOAD, "") or "").strip()
        if not entity_id:
            return [None] * slot_count, f"{CONF_HOUSEHOLD_LOAD}_not_configured"
        state = self._state(entity_id)
        source_issue: str | None = None
        current_load: float | None = None
        if not self._valid_state(state):
            source_issue = f"{CONF_HOUSEHOLD_LOAD}_unavailable"
        else:
            attributes = getattr(state, "attributes", {}) or {}
            current_load = normalize_power_kw(
                getattr(state, "state", None),
                str(_attribute_value(attributes, "unit_of_measurement", "unit") or ""),
            )
            if current_load is None:
                source_issue = f"{CONF_HOUSEHOLD_LOAD}_non_numeric"

        if current_load is not None and stale_load_source_since(state, now, self.options) is not None:
            source_issue = f"{CONF_HOUSEHOLD_LOAD}_stale"
            current_load = None
        current_ev_charging, _ev_issue = self._optional_bool_state(CONF_EV_CHARGING)
        hvac_entity_id = self.entry_data.get(CONF_DAIKIN_POWER)
        hvac_state = self._state(hvac_entity_id) if hvac_entity_id else None
        hvac_attributes = getattr(hvac_state, "attributes", {}) or {}
        current_hvac_power = (
            normalize_power_kw(
                getattr(hvac_state, "state", None),
                str(_attribute_value(hvac_attributes, "unit_of_measurement", "unit") or ""),
            )
            if self._valid_state(hvac_state)
            else None
        )
        recent_load_is_clean = not (self.entry_data.get(CONF_EV_CHARGING) and current_ev_charging is None) and not (
            self.entry_data.get(CONF_DAIKIN_POWER) and current_hvac_power is None
        )
        clean_current_load = max(current_load - (current_hvac_power or 0.0), 0.0) if current_load is not None else None
        if self.load_source_outage.get("recovering"):
            clean_current_load = None
        result = load_forecast_from_model(
            self.load_forecast_model,
            now=now,
            timezone=str(getattr(getattr(self.hass, "config", None), "time_zone", None) or "UTC"),
            horizon_hours=horizon,
            interval_minutes=interval,
            source_entity_id=entity_id,
            slot_starts=getattr(self, "_slot_starts", None),
            current_load_kw=clean_current_load if recent_load_is_clean else None,
            current_ev_charging=current_ev_charging,
            interval_cache=self._read_cache.load_intervals,
        )
        if self.load_source_outage.get("recovering"):
            source_issue = f"{CONF_HOUSEHOLD_LOAD}_unavailable"
        fallback_active, outage_seconds, fallback_reason = self._load_model_fallback_status(
            state,
            now=now,
            source_issue=source_issue,
            model_status=result.status,
            expected=result.expected_kw,
            upper=result.upper_kw,
        )
        if fallback_active:
            source_issue = "household_load_model_fallback_active"
        from .ev_resilience import LOAD_UNCERTAINTY_KW

        conservative_load = [
            value + LOAD_UNCERTAINTY_KW if fallback_active and value is not None else value for value in result.upper_kw
        ]
        grace_seconds = max(int(self.options.get(CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES, 360)), 0) * 60
        fallback_details = {
            "fallback_status": "active" if fallback_active else "unavailable" if source_issue else "not_needed",
            "fallback_reason": fallback_reason,
            "fallback_remaining_seconds": (
                None if outage_seconds is None else round(max(grace_seconds - outage_seconds, 0), 3)
            ),
            "fallback_summary": (
                "Waiting for a fresh consumption reading."
                if self.load_source_outage.get("recovering")
                else _LOAD_FALLBACK_SUMMARIES[fallback_reason]
            ),
            "recovery_pending": bool(self.load_source_outage.get("recovering")),
            "recovery_stage": self.load_source_outage.get("recovery_stage", "normal"),
            "sample_max_age_seconds": self.load_source_outage.get("sample_max_age_seconds"),
            "uncertainty_margin_kw": LOAD_UNCERTAINTY_KW if fallback_active else 0.0,
            "cost_estimates_degraded": fallback_active,
        }
        self.load_forecast_details = {
            **result.details,
            **fallback_details,
            "update_reason": self.load_forecast_update_reason,
            "live_source_status": (
                "model_fallback" if fallback_active else "unavailable" if source_issue else "available"
            ),
            "live_source_outage_seconds": outage_seconds,
            "outage_grace_minutes": int(self.options.get(CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES, 360)),
            "current_correction_applied": (
                current_load is not None
                and recent_load_is_clean
                and current_ev_charging is not True
                and not self.load_source_outage.get("recovering")
            ),
            "fallback_applied": fallback_active,
        }
        confidence = (
            0.65
            if fallback_active
            else 0.0
            if source_issue
            else {"ready": 1.0, "degraded": 0.65}.get(result.status, 0.0)
        )
        temporal_coverage = forecast_coverage_details(
            result.expected_kw,
            starts_at=now,
            interval_minutes=interval,
            slot_starts=getattr(self, "_slot_starts", None),
            horizon_end=now + timedelta(hours=horizon),
        )
        coverage_details = {
            **result.details,
            **fallback_details,
            "classification": "degraded"
            if fallback_active
            else source_issue or ("healthy" if result.status == "ready" else result.status),
            "live_source_outage_seconds": outage_seconds,
            "outage_grace_minutes": int(self.options.get(CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES, 360)),
            "current_correction_applied": (
                current_load is not None
                and recent_load_is_clean
                and current_ev_charging is not True
                and not self.load_source_outage.get("recovering")
            ),
            "fallback_applied": fallback_active,
            "covered_hours": temporal_coverage["covered_hours"],
            "continuous_hours": temporal_coverage["continuous_hours"],
        }
        self._record_forecast_confidence(
            confidence,
            config_key=CONF_HOUSEHOLD_LOAD,
            entity_id=entity_id,
            source="built_in_recorder_history",
            details=coverage_details,
        )
        self._raw_forecast_series["baseline_load_forecast_kw"] = list(result.expected_kw)
        self._conservative_forecast_series["baseline_load_forecast_kw"] = conservative_load
        trained_at = dt_util.parse_datetime(str(result.details.get("trained_at") or ""))
        if trained_at is not None:
            self._forecast_source_issued_at["baseline_load_forecast_kw"] = dt_util.as_utc(trained_at)
        issue = {
            "ready": None,
            "degraded": f"advisory_{CONF_HOUSEHOLD_LOAD}_forecast_degraded",
            "learning": f"{CONF_HOUSEHOLD_LOAD}_forecast_learning",
            "stale": f"{CONF_HOUSEHOLD_LOAD}_forecast_stale",
            "failed": f"{CONF_HOUSEHOLD_LOAD}_forecast_unusable",
        }.get(result.status, f"{CONF_HOUSEHOLD_LOAD}_forecast_failed")
        unusable_since = dt_util.parse_datetime(str(result.details.get("unusable_since") or ""))
        if (
            result.status == "failed"
            and unusable_since is not None
            and now - dt_util.as_utc(unusable_since) >= STALE_MODEL_AGE
        ):
            issue = f"{CONF_HOUSEHOLD_LOAD}_forecast_failed"
        if (
            result.status in {"stale", "failed"}
            and isinstance(self.load_forecast_update_reason, str)
            and "recorder_unavailable" in self.load_forecast_update_reason
        ):
            issue = f"{CONF_HOUSEHOLD_LOAD}_recorder_unavailable"
        elif (
            result.status in {"stale", "failed"}
            and isinstance(self.load_forecast_update_reason, str)
            and "history_limit_exceeded" in self.load_forecast_update_reason
        ):
            issue = f"{CONF_HOUSEHOLD_LOAD}_history_limit_exceeded"
        return result.expected_kw, source_issue or issue

    def _load_model_fallback_status(
        self,
        state: State | None,
        *,
        now: datetime,
        source_issue: str | None,
        model_status: str,
        expected: list[float | None],
        upper: list[float | None],
    ) -> tuple[bool, float | None, str]:
        """Return whether a bounded live-source outage may use the safe model."""
        self._fallback_until = None
        if state is None:
            return False, None, "source_missing"
        if source_issue is None:
            return False, None, "live_source_available"
        if source_issue not in {f"{CONF_HOUSEHOLD_LOAD}_unavailable", f"{CONF_HOUSEHOLD_LOAD}_stale"}:
            return False, None, "source_non_numeric"
        if (
            not self.load_source_outage.get("recovering")
            and str(getattr(state, "state", "")).lower() not in {"unknown", "unavailable"}
            and source_issue != f"{CONF_HOUSEHOLD_LOAD}_stale"
        ):
            return False, None, "source_non_numeric"
        entity_id = str(self.entry_data.get(CONF_HOUSEHOLD_LOAD, "") or "").strip()
        changed_at: Any = None
        if self.load_source_outage.get("entity_id") == entity_id:
            if self.load_source_outage.get("fallback_eligible") not in (None, True):
                return False, None, "outage_ineligible"
            changed_at = dt_util.parse_datetime(str(self.load_source_outage.get("started_at") or ""))
            if changed_at is None:
                return False, None, "outage_start_unknown"
        else:
            changed_at = (
                stale_load_source_since(state, now, self.options)
                if source_issue == f"{CONF_HOUSEHOLD_LOAD}_stale"
                else getattr(state, "last_changed", None)
            )
        if not isinstance(changed_at, datetime):
            return False, None, "outage_start_unknown"
        if changed_at.tzinfo is None:
            changed_at = changed_at.replace(tzinfo=UTC)
        outage_seconds = (dt_util.as_utc(now) - dt_util.as_utc(changed_at)).total_seconds()
        if outage_seconds < 0:
            return False, None, "outage_start_in_future"
        grace_minutes = max(int(self.options.get(CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES, 360)), 0)
        fallback_until = dt_util.as_utc(changed_at) + timedelta(minutes=grace_minutes)
        outage_seconds = round(outage_seconds, 3)
        if grace_minutes == 0:
            return False, outage_seconds, "grace_disabled"
        if dt_util.as_utc(now) >= fallback_until:
            return False, outage_seconds, "grace_expired"
        if model_status != "ready":
            return False, outage_seconds, "model_not_ready"
        complete = (
            bool(expected) and len(expected) == len(upper) and all(value is not None for value in (*expected, *upper))
        )
        if not complete:
            return False, outage_seconds, "forecast_incomplete"
        self._fallback_until = fallback_until
        return True, outage_seconds, "model_covering_outage"

    def _optional_series(
        self,
        config_key: str,
        value_keys: tuple[str, ...],
        value_kind: str,
        now: datetime,
        horizon: int,
        interval: int,
    ) -> tuple[list[float | None], str | None]:
        """Return an optional forecast series without penalizing absent configuration."""
        if not self.entry_data.get(config_key):
            return [None] * int((horizon * 60) / interval), None
        values, issue = self._required_series(config_key, value_keys, value_kind, now, horizon, interval)
        if issue is not None and not any(
            detail.get("config_key") == config_key for detail in self.forecast_confidence_details
        ):
            self._record_forecast_confidence(
                0.0,
                config_key=config_key,
                entity_id=str(self.entry_data[config_key]),
                source="unavailable_state",
            )
        return values, issue

    def _optional_numeric_state(self, config_key: str) -> tuple[float | None, str | None]:
        entity_id = self.entry_data.get(config_key)
        if not entity_id:
            return None, None
        state = self._state(entity_id)
        if not self._valid_state(state):
            return None, f"{config_key}_unavailable"
        value = _finite_float_or_none(state.state)
        if value is None:
            return None, f"{config_key}_non_numeric"
        value_kind = _OPTIONAL_NUMERIC_KINDS_BY_CONFIG.get(config_key)
        if value_kind is not None:
            attributes = getattr(state, "attributes", {}) or {}
            unit = str(_attribute_value(attributes, "unit_of_measurement", "unit") or "")
            value = normalize_scalar_value(value, value_kind=value_kind[0], value_key=value_kind[1], unit=unit)
        return value, None

    def _optional_bool_state(self, config_key: str) -> tuple[bool | None, str | None]:
        entity_id = self.entry_data.get(config_key)
        if not entity_id:
            return None, None
        state = self._state(entity_id)
        if not self._valid_state(state):
            return None, f"{config_key}_unavailable"
        value = str(state.state).lower()
        if config_key == CONF_EV_CHARGING:
            charging = ev_charging_state(value)
            if charging is not None:
                return charging, None
        if value in {
            "on",
            "true",
            "1",
            "connected",
            "charging",
            "home",
            "plugged_in",
            "connected_not_charging",
            "fully_charged",
        }:
            return True, None
        if value in {
            "off",
            "false",
            "0",
            "disconnected",
            "not_home",
            "idle",
            "unplugged",
            "not_plugged_in",
            "vehicle_not_connected",
        }:
            return False, None
        return None, f"{config_key}_unsupported_state"

    def _optional_soc_state(self, config_key: str) -> tuple[float | None, str | None]:
        entity_id = self.entry_data.get(config_key)
        if not entity_id:
            return None, None
        state = self._state(entity_id)
        if not self._valid_state(state):
            return None, f"{config_key}_unavailable"
        value = _percent_float_or_none(state.state)
        if value is None:
            return None, f"{config_key}_non_numeric"
        if value < 0 or value > 100:
            return None, f"{config_key}_out_of_range"
        return value, None

    def _optional_ready_by_state(self, config_key: str) -> tuple[str | None, str | None]:
        entity_id = self.entry_data.get(config_key)
        if not entity_id:
            return None, None
        state = self._state(entity_id)
        if not self._valid_state(state):
            return None, f"{config_key}_unavailable"
        ready_by = _ready_by_time_or_none(state.state)
        if ready_by is None:
            if str(state.state).strip().lower() in {"", "none", "unknown", "unavailable"}:
                return None, None
            return None, f"{config_key}_invalid_time"
        return ready_by, None

    def _optional_string_state(self, config_key: str) -> tuple[str | None, str | None]:
        entity_id = self.entry_data.get(config_key)
        if not entity_id:
            return None, None
        state = self._state(entity_id)
        if not self._valid_state(state):
            return None, f"{config_key}_unavailable"
        return str(state.state), None

    def _optional_climate_state(self, config_key: str) -> tuple[str | None, float | None, str | None]:
        entity_id = self.entry_data.get(config_key)
        if not entity_id:
            return None, None, None
        state = self._state(entity_id)
        if not hvac_feedback_is_observed(state):
            return None, None, f"{config_key}_unavailable"
        attributes = getattr(state, "attributes", {}) or {}
        # Climate readback normally follows the HA system unit. Do not infer
        # Celsius demand from a head whose command units are incompatible.
        units = getattr(getattr(self.hass, "config", None), "units", None)
        system_unit = getattr(units, "temperature_unit", None)
        head_unit = _attribute_value(attributes, "temperature_unit", "unit_of_measurement")
        if any(unit not in (None, "°C", "C") for unit in (system_unit, head_unit)):
            return str(state.state), None, None
        temperature = _finite_float_or_none(_attribute_value(attributes, "current_temperature"))
        return str(state.state), temperature, None

    def _optional_weather_temperatures(
        self,
        config_key: str,
        now: datetime,
        horizon: int,
        interval: int,
    ) -> tuple[float | None, list[float | None], str | None]:
        entity_id = self.entry_data.get(config_key)
        slot_count = len(getattr(self, "_slot_starts", [])) or int((horizon * 60) / interval)
        if not entity_id:
            return None, [None] * slot_count, None
        state = self._state(entity_id)
        details = self.weather_forecast_details
        freshness = timedelta(minutes=int(self.options.get(CONF_FORECAST_FRESHNESS_MINUTES, 120)))
        good_at = dt_util.parse_datetime(str(details.get("last_good_at", "")))
        expires = dt_util.parse_datetime(str(details.get("grace_expires_at", "")))
        if good_at is not None and expires is not None:
            details["cache_age_seconds"] = max((now - good_at).total_seconds(), 0.0)
            details["grace_remaining_seconds"] = max((expires - now).total_seconds(), 0.0)
            if not self._valid_state(state):
                details["availability"] = "cached"
            # A successful poll can return old provider evidence. Check its age
            # again after waiting for the planner, independently of outage grace.
            if (
                details.get("entity_id") != entity_id
                or good_at > now
                or now - good_at > freshness
                or (details.get("availability") == "cached" and now >= expires)
            ):
                self.weather_forecast = {}
                details["availability"] = "unavailable"
        legacy_forecast = None
        if details.get("availability") == "unavailable" and self._valid_state(state):
            attributes = getattr(state, "attributes", {}) or {}
            try:
                provider_issued = weather_issued_at(attributes, now)
                legacy_at = provider_issued or _forecast_source_issued_at(state, now)
            except ValueError:
                legacy_at = None
            if legacy_at is not None and timedelta(0) <= now - legacy_at <= freshness:
                candidate = forecast_series_from_state(
                    state,
                    issued_at=legacy_at,
                    horizon_hours=horizon,
                    interval_minutes=interval,
                    value_keys=WEATHER_TEMPERATURE_KEYS,
                    value_kind="temperature",
                    slot_starts=getattr(self, "_slot_starts", None)
                    or [now + timedelta(minutes=i * interval) for i in range(slot_count)],
                )
                if candidate and any(value is not None for value in candidate):
                    legacy_forecast = candidate
                    self.weather_forecast = {}
                    details.update(
                        availability="live",
                        last_good_at=legacy_at.isoformat(),
                        observation_at=getattr(state, "last_updated", legacy_at).isoformat(),
                        provider_issued_at=provider_issued.isoformat() if provider_issued is not None else None,
                        original_fetched_at=None,
                        last_successful_fetch_at=None,
                        cache_age_seconds=max((now - legacy_at).total_seconds(), 0.0),
                        grace_expires_at=None,
                        grace_remaining_seconds=None,
                    )
        cached_weather = details.get("availability") == "cached"
        service_forecast = self.weather_forecast.get("forecast")
        if (
            not self._valid_state(state)
            and not (cached_weather and service_forecast)
            or details.get("availability") == "unavailable"
        ):
            self.weather_forecast_details = {
                **self.weather_forecast_details,
                "source_type": "unavailable_state",
                "point_count": 0,
                "coverage_start": None,
                "coverage_end": None,
                "classification": "unsafe",
                "covered_hours": 0.0,
                "continuous_hours": 0.0,
                "requested_hours": float(horizon),
            }
            self._record_forecast_confidence(
                0.0,
                config_key=config_key,
                entity_id=str(entity_id),
                source="unavailable_state",
                details=self.weather_forecast_details,
            )
            return None, [None] * slot_count, f"{config_key}_unavailable"
        attributes = (
            self.weather_forecast_details.get("forecast_attributes", {})
            if cached_weather
            else getattr(state, "attributes", {}) or {}
        )
        value = _attribute_value(attributes, "temperature", "native_temperature", "current_temperature", "temp")
        if value is None:
            value = state.state if state is not None and not cached_weather else None
        current_temperature = _finite_float_or_none(value)
        if current_temperature is not None:
            unit = str(_attribute_value(attributes, "unit_of_measurement", "unit", "temperature_unit") or "")
            current_temperature = normalize_scalar_value(current_temperature, value_kind="temperature", unit=unit)

        forecast_state: Any = state
        service_forecast = self.weather_forecast.get("forecast")
        if isinstance(service_forecast, list) and service_forecast:
            forecast_state = SimpleNamespace(
                attributes={**attributes, "forecast_interval_minutes": 60, "forecast": service_forecast},
            )
        forecast = (
            legacy_forecast
            if legacy_forecast is not None
            else forecast_series_from_state(
                forecast_state,
                issued_at=now,
                horizon_hours=horizon,
                interval_minutes=interval,
                value_keys=WEATHER_TEMPERATURE_KEYS,
                value_kind="temperature",
                slot_starts=getattr(self, "_slot_starts", None),
            )
        )
        if forecast:
            coverage_details = forecast_coverage_details(
                forecast,
                starts_at=now,
                interval_minutes=interval,
                slot_starts=getattr(self, "_slot_starts", None),
                horizon_end=now + timedelta(hours=horizon),
            )
            coverage = float(coverage_details["coverage_ratio"])
            source = (
                "weather_service_hourly_cache"
                if cached_weather
                else "weather_service_hourly"
                if forecast_state is not state and coverage == 1.0
                else "weather_service_hourly_partial"
                if forecast_state is not state
                else "forecast_series"
                if coverage == 1.0
                else "forecast_series_partial"
            )
            self.weather_forecast_details = {
                **self.weather_forecast_details,
                **coverage_details,
                "source_type": (
                    source
                    if forecast_state is not state
                    else "legacy_entity_attributes"
                    if coverage == 1.0
                    else "legacy_entity_attributes_partial"
                ),
                "point_count": (
                    self.weather_forecast_details.get(
                        "point_count",
                        sum(value is not None for value in forecast),
                    )
                    if forecast_state is not state
                    else sum(value is not None for value in forecast)
                ),
                "coverage_start": coverage_details.get("first_timestamp"),
                "coverage_end": coverage_details.get("last_timestamp"),
            }
            self._record_forecast_confidence(
                0.0 if cached_weather or state is None else _state_confidence(state, default=1.0) * coverage,
                config_key=config_key,
                entity_id=str(entity_id),
                source=source,
                details=self.weather_forecast_details,
            )
            padded = list(forecast[:slot_count])
            self.weather_forecast_details["values_start_at"] = now.isoformat()
            continuous_slots = next((i for i, value in enumerate(padded) if value is None), len(padded))
            starts = getattr(self, "_slot_starts", [])
            continuous_until = (
                starts[continuous_slots]
                if starts and continuous_slots < len(starts)
                else min(now + timedelta(minutes=continuous_slots * interval), now + timedelta(hours=horizon))
            )
            self.weather_forecast_details["continuous_until"] = continuous_until.isoformat()
            issue = (
                f"{config_key}_cached_outage"
                if cached_weather
                else None
                if coverage == 1.0
                else f"{config_key}_incomplete_horizon"
            )
            return current_temperature, padded, issue
        if current_temperature is not None:
            self.weather_forecast_details = {
                **self.weather_forecast_details,
                "source_type": "point_value_repeated",
                "point_count": 1,
                "coverage_start": now.isoformat(),
                "coverage_end": now.isoformat(),
                "classification": "point_value_only",
                "covered_hours": 0.0,
                "continuous_hours": 0.0,
                "requested_hours": float(horizon),
            }
            self._record_forecast_confidence(
                _POINT_SENSOR_CONFIDENCE,
                config_key=config_key,
                entity_id=str(entity_id),
                source="point_value_repeated",
                details=self.weather_forecast_details,
            )
            return current_temperature, [current_temperature] * slot_count, None
        self.weather_forecast_details = {
            **self.weather_forecast_details,
            "source_type": "invalid_state",
            "point_count": 0,
            "coverage_start": None,
            "coverage_end": None,
            "classification": "unsafe",
            "covered_hours": 0.0,
            "continuous_hours": 0.0,
            "requested_hours": float(horizon),
        }
        self._record_forecast_confidence(
            0.0,
            config_key=config_key,
            entity_id=str(entity_id),
            source="invalid_state",
            details=self.weather_forecast_details,
        )
        return None, [None] * slot_count, f"{config_key}_non_numeric_temperature"

    def _freshness_issues(self, now: datetime) -> list[str]:
        issues: list[str] = []
        price_timeout = timedelta(minutes=int(self.options[CONF_PRICE_FRESHNESS_MINUTES]))
        forecast_timeout = timedelta(minutes=int(self.options[CONF_FORECAST_FRESHNESS_MINUTES]))
        interval = int(self.options[CONF_PLANNING_INTERVAL_MINUTES])
        for key in (CONF_AMBER_IMPORT_PRICE, CONF_AMBER_EXPORT_PRICE):
            entity_id = self.entry_data.get(key)
            state = self._state(entity_id) if entity_id else None
            if state and now - state.last_updated > price_timeout:
                issues.append(f"{key}_stale")
        for key in (
            CONF_PV_FORECAST,
            CONF_CARBON_INTENSITY_FORECAST,
        ):
            entity_id = self.entry_data.get(key)
            state = self._state(entity_id) if entity_id else None
            if (
                state
                and now - state.last_updated > forecast_timeout
                and not _has_current_forecast_data(
                    state,
                    now,
                    _FORECAST_VALUE_KEYS_BY_CONFIG[key],
                    interval_minutes=interval,
                    source=self._parsed_forecast_source(
                        str(entity_id),
                        state,
                        interval,
                        _FORECAST_VALUE_KEYS_BY_CONFIG[key],
                        "power",
                    )
                    if key == CONF_PV_FORECAST
                    else None,
                )
                and not (key == CONF_PV_FORECAST and self._secondary_pv_covers_now(now))
            ):
                issue = f"{key}_stale"
                if key == CONF_CARBON_INTENSITY_FORECAST:
                    issues.append(f"advisory_{issue}")
                else:
                    issues.append(issue)
        load_entity = self.entry_data.get(CONF_HOUSEHOLD_LOAD)
        load_state = self._state(load_entity) if load_entity else None
        if (
            load_state
            and stale_load_source_since(load_state, now, self.options) is not None
            and not self.load_forecast_details.get("fallback_applied")
        ):
            issues.append(f"{CONF_HOUSEHOLD_LOAD}_stale")
        return issues

    def _parsed_forecast_source(
        self,
        entity_id: str,
        state: State,
        interval: int,
        value_keys: tuple[str, ...],
        value_kind: str,
    ) -> ForecastSource:
        key = (entity_id, value_keys, value_kind)
        if (source := self._read_cache.forecast_sources.get(key)) is None:
            source = (
                self._tariff_forecast(entity_id, state).source(interval, value_keys)
                if value_kind == "price"
                else parse_forecast_source(state, interval, value_keys, value_kind)
            )
            self._read_cache.forecast_sources[key] = source
        return source

    def _tariff_forecast(self, entity_id: str, state: State) -> TariffForecast:
        if (tariff := self._read_cache.tariff_payloads.get(entity_id)) is None:
            tariff = self._read_cache.tariff_payloads[entity_id] = TariffForecast(state.attributes or {})
        return tariff

    def _secondary_forecast_status(
        self,
        entity_id: str,
        state: State | None,
        now: datetime,
        value_keys: tuple[str, ...],
        interval: int,
    ) -> str:
        if not self._valid_state(state):
            return "unavailable"
        key = (entity_id, value_keys, now, interval)
        if (status := self._read_cache.secondary_forecast_status.get(key)) is None:
            source = self._parsed_forecast_source(entity_id, state, interval, value_keys, "power")
            status = self._read_cache.secondary_forecast_status[key] = _forecast_source_status(
                state,
                now=now,
                freshness_minutes=int(self.options[CONF_FORECAST_FRESHNESS_MINUTES]),
                value_keys=value_keys,
                require_timestamped=True,
                interval_minutes=interval,
                source=source,
            )
        return status

    def _secondary_pv_covers_now(self, now: datetime) -> bool:
        """Use the same validated secondary source admitted by PV stitching."""
        entity_id = self.entry_data.get(CONF_PV_FORECAST_SECONDARY)
        if not entity_id:
            return False
        state = self._state(entity_id)
        value_keys = _FORECAST_VALUE_KEYS_BY_CONFIG[CONF_PV_FORECAST]
        interval = int(self.options[CONF_PLANNING_INTERVAL_MINUTES])
        if self._secondary_forecast_status(str(entity_id), state, now, value_keys, interval) != "usable":
            return False
        assert state is not None
        return _has_current_forecast_slot(
            state,
            now,
            value_keys,
            interval_minutes=interval,
            source=self._parsed_forecast_source(str(entity_id), state, interval, value_keys, "power"),
        )

    def current_forecast_observations(self) -> dict[str, dict[str, Any] | None]:
        """Return timestamped observed power from dedicated ground-truth entities."""
        observations: dict[str, dict[str, Any] | None] = {}
        for config_key, observation_field in _OBSERVATION_FIELDS_BY_CONFIG.items():
            value, _issue = self._optional_numeric_state(config_key)
            entity_id = self.entry_data.get(config_key)
            state = self._state(entity_id) if entity_id else None
            observed_at = getattr(state, "last_updated", None)
            observations[observation_field] = (
                {"value": value, "observed_at": observed_at}
                if value is not None and isinstance(observed_at, datetime)
                else None
            )
        return observations

    def thermal_sample(self, context: DecisionContext) -> dict[str, Any]:
        """Return compact current thermal-model sample."""
        return {
            "sampled_at": context.created_at,
            "hvac_mode": context.current_hvac_mode,
            "indoor_temperature_c": context.current_hvac_temperature_c,
            "outdoor_temperature_c": context.current_outdoor_temperature_c,
            "hvac_power_kw": context.current_hvac_power_kw,
        }

    def _occupancy_state(self) -> OccupancyState:
        entity_ids = self._list_from_config(CONF_PERSON_ENTITIES)
        if not entity_ids:
            return OccupancyState.UNKNOWN
        states = [self._state(entity_id) for entity_id in entity_ids]
        if any(not self._valid_state(state) for state in states):
            return OccupancyState.UNKNOWN
        if any(state and state.state == "home" for state in states):
            return OccupancyState.OCCUPIED
        return OccupancyState.AWAY

    def _list_from_config(self, key: str) -> list[str]:
        value = self.entry_data.get(key)
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        if isinstance(value, list):
            return [str(item) for item in value if str(item).strip()]
        return []

    def _state(self, entity_id: Any) -> State | None:
        """Return a cached Home Assistant state for this refresh."""
        if not entity_id:
            return None
        cache_key = str(entity_id)
        if cache_key not in self._read_cache.states:
            self._read_cache.states[cache_key] = self.hass.states.get(cache_key)
        return self._read_cache.states[cache_key]

    @staticmethod
    def _valid_state(state: State | None) -> TypeGuard[State]:
        return state is not None and state.state not in STATE_UNKNOWN_VALUES and not is_restored_state(state)

    @staticmethod
    def _health_from_issues(issues: list[str]) -> InputHealth:
        blocking_issues = [issue for issue in issues if not issue.startswith("advisory_")]
        required_fragments = ("import_price", "export_price", "pv_forecast", "household_load", "battery_soc")
        required_issues = [
            issue for issue in blocking_issues if any(fragment in issue for fragment in required_fragments)
        ]
        if any(
            not issue.endswith(("_forecast_coverage_degraded", "_forecast_degraded"))
            and issue != "household_load_model_fallback_active"
            for issue in required_issues
        ):
            return InputHealth.UNSAFE
        if blocking_issues:
            return InputHealth.DEGRADED
        return InputHealth.HEALTHY

    def _record_forecast_confidence(
        self,
        value: float,
        *,
        config_key: str | None = None,
        entity_id: str | None = None,
        source: str = "unknown",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        confidence = _clamp_confidence(value)
        self._forecast_confidence_scores.append(confidence)
        if config_key is not None:
            self.forecast_confidence_details.append(
                {
                    "config_key": config_key,
                    "entity_id": entity_id,
                    "source": source,
                    "confidence": confidence,
                }
            )
            if details is not None:
                self.forecast_coverage_details.append(
                    {
                        "config_key": config_key,
                        "entity_id": entity_id,
                        **dict(details),
                    }
                )


def _advisory_issue(issue: str | None) -> str | None:
    """Mark an optional-source issue as advisory without double-prefixing."""
    if issue is None or issue.startswith("advisory_"):
        return issue
    return f"advisory_{issue}"


def _series_value(series: list[float | None], index: int) -> float | None:
    if not series:
        return None
    if index < len(series):
        return series[index]
    return series[-1]


def _stitch_forecast_series(
    forecasts: list[list[float | None]],
    slot_count: int,
) -> list[float | None]:
    """Merge aligned forecast sources, retaining primary-source precedence."""
    stitched: list[float | None] = []
    for index in range(slot_count):
        stitched.append(
            next(
                (forecast[index] for forecast in forecasts if index < len(forecast) and forecast[index] is not None),
                None,
            )
        )
    return stitched


def _retain_uncalibrated_secondary_slots(
    original: list[float | None],
    calibrated: list[float | None],
    primary: list[float | None],
) -> list[float | None]:
    """Apply calibration only where the primary source supplied the slot."""
    return [
        calibrated[index] if index < len(primary) and primary[index] is not None else value
        for index, value in enumerate(original)
    ]


def _forecast_training_indices(
    horizon_hours: int,
    interval_minutes: int,
    slot_starts: list[datetime] | None = None,
) -> list[int]:
    """Sample forecast leads across the full horizon without growing snapshots."""
    slot_count = len(slot_starts) if slot_starts is not None else max(int(horizon_hours * 60 / interval_minutes), 0)
    if slot_count == 0:
        return []
    target_minutes = (0, 30, 60, 120, 240, 480, 720, 1080, horizon_hours * 60 - interval_minutes)
    if slot_starts is not None:
        return sorted(
            set(range(min(12, slot_count)))
            | {slot_count - 1}
            | {
                min(
                    range(slot_count),
                    key=lambda i: abs((slot_starts[i] - slot_starts[0]).total_seconds() / 60 - minutes),
                )
                for minutes in target_minutes
                if minutes >= 0
            }
        )
    return sorted(
        set(range(min(12, slot_count)))
        | {min(max(round(minutes / interval_minutes), 0), slot_count - 1) for minutes in target_minutes if minutes >= 0}
    )


def _percent_float_or_none(value: Any) -> float | None:
    if isinstance(value, str):
        value = value.strip().removesuffix("%").strip()
        if "," in value and "." not in value:
            value = value.replace(",", ".")
    return _finite_float_or_none(value)


def _ready_by_time_or_none(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if "T" in text:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None:
            return f"{parsed.hour:02d}:{parsed.minute:02d}"
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?", text)
    if match is None:
        return None
    return f"{int(match.group(1)):02d}:{int(match.group(2)):02d}"


def _attribute_value(attributes: Mapping[str, Any], *keys: str) -> Any:
    if not attributes:
        return None
    canonical = {str(key): value for key, value in attributes.items()}
    for key, value in attributes.items():
        canonical.setdefault(_canonical_key(key), value)
    for key in keys:
        if key in canonical:
            return canonical[key]
        canonical_key = _canonical_key(key)
        if canonical_key in canonical:
            return canonical[canonical_key]
    return None


def _forecast_source_issued_at(state: State, fallback: datetime) -> datetime:
    """Return stable per-source issue time, preferring payload metadata."""
    attributes = getattr(state, "attributes", {}) or {}
    raw = _attribute_value(
        attributes,
        "forecast_issued_at",
        "issued_at",
        "generated_at",
        "generated_time",
        "forecast_generated_at",
    )
    parsed: datetime | None = None
    if isinstance(raw, datetime):
        parsed = raw
    elif isinstance(raw, str):
        parsed = dt_util.parse_datetime(raw)
    state_updated = getattr(state, "last_updated", None)
    value = parsed or (state_updated if isinstance(state_updated, datetime) else fallback)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return dt_util.as_utc(value)


def _canonical_key(value: Any) -> str:
    raw = str(value)
    separated = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", raw)
    separated = re.sub(r"[^0-9A-Za-z]+", "_", separated)
    return separated.strip("_").lower()


def _state_confidence(state: State, *, default: float) -> float:
    attributes = getattr(state, "attributes", {}) or {}
    for key in ("confidence", "confidence_percent", "forecast_confidence", "forecast_confidence_percent"):
        if key not in attributes:
            continue
        number = _finite_float_or_none(attributes[key])
        if number is None:
            continue
        if number > 1:
            number /= 100
        return _clamp_confidence(number)
    return default


def _combined_confidence(values: list[float]) -> float:
    if not values:
        return 1.0
    return round(min(values), 4)


def _has_current_forecast_data(
    state: State,
    now: datetime,
    value_keys: tuple[str, ...],
    *,
    interval_minutes: int,
    source: ForecastSource | None = None,
) -> bool:
    latest_valid_at = latest_forecast_valid_at_from_state(state, value_keys=value_keys)
    return latest_valid_at is not None and (
        latest_valid_at >= now
        or _has_current_forecast_slot(state, now, value_keys, interval_minutes=interval_minutes, source=source)
    )


def _has_current_forecast_slot(
    state: State,
    now: datetime,
    value_keys: tuple[str, ...],
    *,
    interval_minutes: int,
    source: ForecastSource | None = None,
) -> bool:
    """Respect the same final-interval cadence and exclusive end as planning."""
    if source is None:
        source = parse_forecast_source(state, interval_minutes, value_keys, "power")
    if source.energy_intervals is not None:
        # Freshness concerns the current instant, independent of how much
        # of the planning horizon is covered by subsequent energy buckets.
        return interval_value_at(now, source.energy_intervals) is not None
    series = forecast_series_from_source(
        source,
        issued_at=now,
        horizon_hours=1,
        interval_minutes=interval_minutes,
        require_timestamped=True,
        slot_starts=[now],
    )
    return bool(series and series[0] is not None)


def _forecast_source_status(
    state: State,
    *,
    now: datetime,
    freshness_minutes: int,
    value_keys: tuple[str, ...],
    require_timestamped: bool = False,
    interval_minutes: int = 5,
    source: ForecastSource | None = None,
) -> str:
    """Classify a present forecast source without affecting usable siblings."""
    if now - state.last_updated > timedelta(minutes=freshness_minutes) and not _has_current_forecast_data(
        state,
        now,
        value_keys,
        interval_minutes=interval_minutes,
        source=source,
    ):
        return "stale"
    if require_timestamped:
        timestamp_status = forecast_timestamp_status_from_state(state, value_keys=value_keys)
        if timestamp_status != "aware_timestamps":
            return timestamp_status
        if source is not None and not source.points:
            return "untimestamped"
    return "usable"


def _clamp_confidence(value: float) -> float:
    return min(max(float(value), 0.0), 1.0)
