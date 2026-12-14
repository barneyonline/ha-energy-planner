"""Optional climate observations with explicit units, identity and provenance."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Literal, TypeGuard

from .const import (
    CONF_AMBER_IMPORT_PRICE,
    CONF_BATTERY_SOC,
    CONF_CLIMATE_AUTOMATIONS,
    CONF_CLIMATE_TARGET_HIGH,
    CONF_CLIMATE_TARGET_LOW,
    CONF_CLIMATE_ZONES,
    CONF_DAIKIN_CLIMATE,
    CONF_DAIKIN_POWER,
    CONF_DECISION_SOURCE,
    CONF_FORECAST_FRESHNESS_MINUTES,
    CONF_HVAC_ARRIVAL,
    CONF_HVAC_COP_TABLE,
    CONF_HVAC_HUMIDITY,
    CONF_HVAC_IRRADIANCE,
    CONF_HVAC_IRRADIANCE_FORECAST,
    CONF_HVAC_MAX_HUMIDITY,
    CONF_HVAC_POWER_SOURCE_TYPE,
    CONF_HVAC_ZONE_MAPPINGS,
    CONF_PERSON_ENTITIES,
    CONF_PLANNING_HORIZON_HOURS,
    CONF_PLANNING_INTERVAL_MINUTES,
    CONF_WEATHER,
    DEFAULT_OPTIONS,
    DETERMINISTIC_HVAC_TIMING_OPTIONS,
    STATE_UNKNOWN_VALUES,
)
from .forecasts import live_import_interval, tariff_source_intervals
from .planner_values import finite_float

if TYPE_CHECKING:
    from homeassistant.core import State


def hvac_feedback_is_assumed(state: State | None) -> bool:
    """Identify a provider's optimistic HVAC state."""
    return bool((getattr(state, "attributes", None) or {}).get("assumed_state"))


def hvac_feedback_is_observed(state: State | None) -> TypeGuard[State]:
    """Require available, non-optimistic feedback for physical HVAC evidence."""
    return state is not None and state.state not in STATE_UNKNOWN_VALUES and not hvac_feedback_is_assumed(state)


def finite(value: Any) -> float | None:
    """Return a finite numerical input, rejecting booleans."""
    return None if isinstance(value, bool) else finite_float(value)


ClimateMeasurementKind = Literal["temperature", "humidity", "irradiance"]


def climate_measurement(
    kind: ClimateMeasurementKind, reading: Any, unit: Any, *, helper: bool = False,
) -> float | None:
    """Validate a mapped climate reading and normalize temperatures to Celsius."""
    value = finite(reading)
    if value is None:
        return None
    if kind == "temperature":
        if unit in ("°F", "F"):
            return (value - 32) * 5 / 9
        return value if helper or unit in ("°C", "C") else None
    if kind == "humidity":
        return value if unit == "%" and 0 <= value <= 100 else None
    return value if kind == "irradiance" and value >= 0 and unit in ("W/m²", "W/m2") else None


def irradiance_forecast_rows(state: Any) -> list[dict[str, Any]]:
    """Select the fields used by climate planning, independent of attribute order."""
    rows = (getattr(state, "attributes", None) or {}).get("forecast", [])
    return [
        {"valid_at": row.get("valid_at"), "irradiance": row.get("irradiance")}
        for row in rows[:288] if isinstance(row, dict)
    ] if isinstance(rows, list) else []


def temperature_targets_match(observed: Any, expected: Any) -> bool:
    """Compare two finite thermostat readings within the readback tolerance."""
    observed_number, expected_number = finite_float(observed), finite_float(expected)
    return observed_number is not None and expected_number is not None and abs(observed_number - expected_number) < 0.05


def climate_storage_value(value: Any) -> Any:
    """Drop integers outside the range supported by Home Assistant's JSON store."""
    return None if type(value) is int and not -(2**63) <= value < 2**64 else value


def instant(value: Any) -> datetime | None:
    """Require an absolute instant; callers explicitly normalize local helpers."""
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return result.astimezone(UTC) if result.tzinfo is not None else None


def climate_identity(
    data: dict[str, Any], options: dict[str, Any], *, include_deterministic_timing: bool = False,
) -> str:
    """Invalidate learning on changes to sources, control and comfort policy."""
    keys = {
        CONF_DAIKIN_CLIMATE,
        CONF_DAIKIN_POWER,
        CONF_CLIMATE_AUTOMATIONS,
        CONF_CLIMATE_TARGET_LOW,
        CONF_CLIMATE_TARGET_HIGH,
        CONF_CLIMATE_ZONES,
        CONF_PERSON_ENTITIES,
    }
    payload = {
        key: value
        for key, value in data.items()
        if key != CONF_HVAC_POWER_SOURCE_TYPE and (key in keys or key.startswith("hvac_") or key.startswith("weather"))
    }
    timing_defaults = {} if include_deterministic_timing else {
        key: DEFAULT_OPTIONS[key] for key in DETERMINISTIC_HVAC_TIMING_OPTIONS
    }
    payload["options"] = {
        key: timing_defaults.get(key, value)
        for key, value in options.items()
        if key.startswith("hvac_")
        or key.startswith("occupied_temperature")
        or key in {CONF_PLANNING_HORIZON_HOURS, CONF_PLANNING_INTERVAL_MINUTES}
    }
    return sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _zone_enabled(zone: State | None) -> bool:
    """Use the same observed state for mapped rooms and anonymous thermostats."""
    return hvac_feedback_is_observed(zone) and zone.state != "off"


def configured_zones(data: dict[str, Any]) -> list[str]:
    """Normalize configured actuator and thermostat IDs for capture and dispatch."""
    configured = data.get(CONF_CLIMATE_ZONES, [])
    if isinstance(configured, str):
        configured = configured.split(",")
    if not isinstance(configured, list):
        return []
    return [value.strip() for value in configured if isinstance(value, str) and value.strip()]


def validate_climate_config(data: dict[str, Any]) -> dict[str, str]:
    """Validate structured optional mappings before they reach a model."""
    errors: dict[str, str] = {}
    from .zone_control import CONFIG_KEY, topology
    configured_topology = topology(data, include_disabled=True)
    if data.get(CONFIG_KEY) and not configured_topology["supported"]:
        errors[CONFIG_KEY] = "invalid_climate_configuration"
    if data.get(CONF_HVAC_POWER_SOURCE_TYPE, "auto") not in {"auto", "measured", "estimated"}:
        errors[CONF_HVAC_POWER_SOURCE_TYPE] = "invalid_climate_configuration"
    maximum = data.get(CONF_HVAC_MAX_HUMIDITY)
    if maximum is not None and (finite(maximum) is None or not 0 < float(maximum) <= 100):
        errors[CONF_HVAC_MAX_HUMIDITY] = "invalid_climate_configuration"
    table = data.get(CONF_HVAC_COP_TABLE, {})
    if not isinstance(table, dict) or set(table) - {"heat", "cool"}:
        errors[CONF_HVAC_COP_TABLE] = "invalid_climate_configuration"
    else:
        for rows in table.values():
            if not isinstance(rows, list) or len(rows) < 2 or len(rows) > 30:
                errors[CONF_HVAC_COP_TABLE] = "invalid_climate_configuration"
                continue
            previous = -float("inf")
            for row in rows:
                if (
                    not isinstance(row, dict)
                    or set(row) != {"temperature", "cop"}
                    or finite(row.get("temperature")) is None
                    or finite(row.get("cop")) is None
                ):
                    errors[CONF_HVAC_COP_TABLE] = "invalid_climate_configuration"
                    break
                temperature, cop = float(row["temperature"]), float(row["cop"])
                if temperature <= previous or not 0 < cop <= 20:
                    errors[CONF_HVAC_COP_TABLE] = "invalid_climate_configuration"
                previous = temperature
    zones = data.get(CONF_HVAC_ZONE_MAPPINGS, {})
    configured = configured_zones(data)
    if not isinstance(zones, dict) or len(zones) > 16:
        errors[CONF_HVAC_ZONE_MAPPINGS] = "invalid_climate_configuration"
    else:
        domains = {
            "temperature": {"sensor"},
            "humidity": {"sensor"},
            "presence": {"binary_sensor", "input_boolean"},
            "low": {"input_number"},
            "high": {"input_number"},
        }
        for entity, mapping in zones.items():
            if (
                entity not in configured
                or not isinstance(mapping, dict)
                or set(mapping) - {*domains, "maximum_humidity", "cooling_equipment_offset_c"}
            ):
                errors[CONF_HVAC_ZONE_MAPPINGS] = "invalid_climate_configuration"
                continue
            for key, value in mapping.items():
                if key == "cooling_equipment_offset_c":
                    offset = finite(value)
                    if (isinstance(value, bool) or offset is None or not -2 <= offset <= 0
                            or offset * 2 != int(offset * 2)):
                        errors[CONF_HVAC_ZONE_MAPPINGS] = "invalid_climate_configuration"
                elif key == "maximum_humidity":
                    if finite(value) is None or not 0 < float(value) <= 100:
                        errors[CONF_HVAC_ZONE_MAPPINGS] = "invalid_climate_configuration"
                elif not isinstance(value, str) or value.split(".")[0] not in domains[key]:
                    errors[CONF_HVAC_ZONE_MAPPINGS] = "invalid_climate_configuration"
        offsets = {key: row["cooling_equipment_offset_c"] for key, row in zones.items()
                   if isinstance(row, dict) and "cooling_equipment_offset_c" in row}
        if any(finite(value) != 0 for value in offsets.values()) and not configured_topology["supported"]:
            errors[CONF_HVAC_ZONE_MAPPINGS] = "invalid_climate_configuration"
        for actuator, climate in configured_topology.get("pairs", {}).items():
            if actuator in offsets and climate in offsets and offsets[actuator] != offsets[climate]:
                errors[CONF_HVAC_ZONE_MAPPINGS] = "invalid_climate_configuration"
    return errors


def power_provenance(hass: Any, data: dict[str, Any]) -> dict[str, Any]:
    """Physical watts need provenance; HA measurement metadata alone proves no meter."""
    entity = data.get(CONF_DAIKIN_POWER)
    item = hass.states.get(entity) if entity else None
    attributes = getattr(item, "attributes", {}) or {}
    declared = data.get(CONF_HVAC_POWER_SOURCE_TYPE, "auto")
    synthetic = str(attributes.get("integration", "")).lower() == "powercalc" or attributes.get("calculation_mode") in {
        "fixed",
        "linear",
        "lut",
        "playbook",
    }
    registry = (
        getattr(hass, "data", {}).get("entity_registry") if isinstance(getattr(hass, "data", None), dict) else None
    )
    registered = registry.async_get(entity) if registry is not None and entity else None
    synthetic |= getattr(registered, "platform", None) == "powercalc"
    effective = (
        "estimated" if synthetic or declared == "estimated" else "measured" if declared == "measured" else "unknown"
    )
    conflict = synthetic and declared == "measured"
    return {
        "power_source_type": effective,
        "power_source_declared": declared,
        "power_source_conflict": conflict,
        "power_source_reason": "synthetic_source_conflict"
        if conflict
        else "synthetic_source"
        if synthetic
        else "explicit_declaration"
        if declared != "auto"
        else "physical_provenance_unavailable",
    }


def read_climate_inputs(
    hass: Any, data: dict[str, Any], options: dict[str, Any], now: datetime, end: datetime,
    load_details: dict[str, Any],
    *, tariff_intervals: list[dict[str, Any]] | None = None, read_state: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Read only mapped sensors; missing optional evidence stays explicitly absent."""
    from .zone_control import read_topology, topology
    sources: dict[str, Any] = {}
    freshness = timedelta(minutes=float(options.get(CONF_FORECAST_FRESHNESS_MINUTES, 120)))

    get_state = hass.states.get if read_state is None else read_state

    def state(entity: Any) -> Any:
        return get_state(entity) if isinstance(entity, str) and entity else None

    def number(entity: Any, kind: ClimateMeasurementKind) -> float | None:
        item = state(entity)
        if item is None:
            if isinstance(entity, str) and entity:
                sources[entity] = {"updated_at": None, "fresh": False, "status": "missing"}
            return None
        updated = instant(getattr(item, "last_reported", getattr(item, "last_updated", None)))
        helper = str(entity).startswith("input_number.")
        valid = helper or (
            updated is not None and timedelta(0) <= now - updated <= freshness
        )
        sources[str(entity)] = {"updated_at": updated.isoformat() if updated else None, "fresh": valid}
        value = climate_measurement(
            kind, item.state, (getattr(item, "attributes", None) or {}).get("unit_of_measurement"), helper=helper,
        )
        sources[str(entity)]["fresh"] = False
        sources[str(entity)]["status"] = "invalid" if valid else "stale"
        if not valid or value is None:
            return None
        sources[str(entity)]["fresh"] = True
        sources[str(entity)]["status"] = "ready"
        return value

    main = state(data.get(CONF_DAIKIN_CLIMATE))
    attrs = main.attributes if hvac_feedback_is_observed(main) else {}
    reported = instant(getattr(main, "last_reported", getattr(main, "last_updated", None)))
    arrival_state = state(data.get(CONF_HVAC_ARRIVAL))
    arrival = None
    if arrival_state is not None:
        # input_datetime supplies an absolute timestamp, avoiding ambiguous DST wall times.
        timestamp = finite(arrival_state.attributes.get("timestamp"))
        if (
            timestamp is not None
            and arrival_state.attributes.get("has_date", True)
            and arrival_state.attributes.get("has_time", True)
        ):
            try:
                arrival = datetime.fromtimestamp(timestamp, UTC)
            except (OverflowError, OSError, ValueError):
                arrival = None
        else:
            arrival = instant(arrival_state.state)
        if arrival is not None and not now < arrival <= end:
            arrival = None
    zones: dict[str, Any] = {}
    mappings = data.get(CONF_HVAC_ZONE_MAPPINGS, {})
    if not validate_climate_config(data):
        for entity, mapping in mappings.items():
            zone = state(entity)
            presence = state(mapping.get("presence"))
            zones[entity] = {
                "temperature": number(mapping.get("temperature"), "temperature"),
                "temperature_entity": mapping.get("temperature"),
                "temperature_source": dict(sources.get(mapping.get("temperature"), {})),
                "humidity": number(mapping.get("humidity"), "humidity"),
                "low": number(mapping.get("low"), "temperature"),
                "low_entity": mapping.get("low"),
                "high": number(mapping.get("high"), "temperature"),
                "high_entity": mapping.get("high"),
                "occupied": (presence.state == "on") if presence and presence.state in {"on", "off"} else None,
                "maximum_humidity": finite(mapping.get("maximum_humidity")),
                **({"cooling_equipment_offset_c": finite(mapping["cooling_equipment_offset_c"])}
                   if "cooling_equipment_offset_c" in mapping else {}),
                "enabled": _zone_enabled(zone),
            }
    forecast: list[dict[str, Any]] = []
    forecast_state = state(data.get(CONF_HVAC_IRRADIANCE_FORECAST))
    if forecast_state is not None:
        issued = instant(forecast_state.attributes.get("issued_at"))
        if issued and timedelta(0) <= now - issued <= freshness:
            for row in irradiance_forecast_rows(forecast_state):
                at, value = instant(row.get("valid_at")), finite(row.get("irradiance"))
                if at and value is not None and value >= 0 and now - freshness <= at <= end:
                    forecast.append({"at": at.isoformat(), "value": value})
    weather = state(data.get(CONF_WEATHER))
    outdoor_humidity = finite(weather.attributes.get("humidity")) if weather else None
    weather_at = instant(getattr(weather, "last_reported", getattr(weather, "last_updated", None)))
    if outdoor_humidity is not None and (
        not 0 <= outdoor_humidity <= 100 or weather_at is None or not timedelta(0) <= now - weather_at <= freshness
    ):
        outdoor_humidity = None
    tariff = state(data.get(CONF_AMBER_IMPORT_PRICE))
    tariff_attrs = tariff.attributes if tariff else {}
    unit = str(tariff.attributes.get("unit_of_measurement", "")) if tariff else ""
    currency = unit.split("/")[0].strip() if "/" in unit else None
    if currency is not None and currency.lower() in {"c", "¢", "cent", "cents"}:
        # Forecast prices have already been divided by 100 into whole currency.
        currency = tariff.attributes.get("currency") or getattr(getattr(hass, "config", None), "currency", None)
    return {
        "identity": climate_identity(data, options),
        "head_entity": data.get(CONF_DAIKIN_CLIMATE),
        "head_reported_at": reported.isoformat() if reported else None,
        **power_provenance(hass, data),
        "import_interval": live_import_interval(tariff_attrs, getattr(tariff, "state", None)),
        "ai_mode": options.get(CONF_DECISION_SOURCE) == "ai",
        "tariff_intervals": tariff_intervals if tariff_intervals is not None else tariff_source_intervals(
            tariff, int(options.get(CONF_PLANNING_INTERVAL_MINUTES, 5)), slot_starts=[now, end],
        ),
        "target": finite(climate_storage_value(attrs.get("temperature"))),
        "temperature_step": finite(attrs.get("target_temp_step")) or 0.5,
        "minimum_temperature": finite(attrs.get("min_temp")),
        "maximum_temperature": finite(attrs.get("max_temp")),
        "arrival": arrival.isoformat() if arrival else None,
        "humidity": number(data.get(CONF_HVAC_HUMIDITY), "humidity"),
        "outdoor_humidity": outdoor_humidity,
        "maximum_humidity": finite(data.get(CONF_HVAC_MAX_HUMIDITY)),
        "irradiance": number(data.get(CONF_HVAC_IRRADIANCE), "irradiance"),
        "irradiance_forecast": forecast,
        "zones": zones,
        "thermostat_enabled": [
            _zone_enabled(state(entity))
            for entity in configured_zones(data) if entity.startswith("climate.")
        ],
        "zone_topology": read_topology(hass, data),
        "zone_actuator_states": {
            entity: current.state if hvac_feedback_is_observed(current := state(entity)) else None
            for entity in topology(data).get("pairs", {})
        },
        "sources": sources,
        "cop_table": {
            mode: [{"temperature": float(row["temperature"]), "cop": float(row["cop"])} for row in rows]
            for mode, rows in data.get(CONF_HVAC_COP_TABLE, {}).items()
        }
        if not validate_climate_config(data)
        else {},
        "configuration_valid": not bool(validate_climate_config(data)),
        "zone_temperature_inputs_configured": any(
            isinstance(mapping, dict) and bool(mapping.get("temperature"))
            for mapping in mappings.values()
        ) if isinstance(mappings, dict) else False,
        "battery_configured": bool(data.get(CONF_BATTERY_SOC)),
        "load_excludes_hvac": load_details.get("hvac_power_subtracted") is True,
        "currency": currency,
    }
