"""Config flow for Energy Planner."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import probatio as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import Optional, Required, SectionConfig, section
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.field_visibility import ConditionOperator, is_field_visible
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    ObjectSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
)
from probatio import Invalid

if TYPE_CHECKING:
    from homeassistant.helpers.field_visibility import FieldCondition
    from homeassistant.helpers.selector import EntityWithDeviceFilterSelectorConfig

from .climate_inputs import validate_climate_config
from .const import (
    CONF_AI_ADVISOR_SERVICE,
    CONF_AI_PLANNING_MIN_INTERVAL,
    CONF_AI_PLANNING_PROVIDER,
    CONF_AI_PLANNING_REFRESH_INTERVAL,
    CONF_AI_TASK_ENTITY,
    CONF_AI_TIMEOUT_SECONDS,
    CONF_AMBER_EXPORT_PRICE,
    CONF_AMBER_IMPORT_PRICE,
    CONF_BASELINE_LOAD_FORECAST,
    CONF_BASELINE_LOAD_OBSERVED,
    CONF_BATTERY_MAX_CHARGE_KW,
    CONF_BATTERY_MAX_DISCHARGE_KW,
    CONF_BATTERY_MIN_SOC_PERCENT,
    CONF_BATTERY_ROUND_TRIP_EFFICIENCY_PERCENT,
    CONF_BATTERY_SOC,
    CONF_BATTERY_USABLE_CAPACITY_KWH,
    CONF_CARBON_INTENSITY_FORECAST,
    CONF_CLIMATE_AUTOMATIONS,
    CONF_CLIMATE_CHANGE_FROM_SCHEDULER,
    CONF_CLIMATE_MANUAL_OVERRIDE,
    CONF_CLIMATE_SCHEDULER_GUARD_TIMER,
    CONF_CLIMATE_TARGET_HIGH,
    CONF_CLIMATE_TARGET_LOW,
    CONF_CLIMATE_ZONES,
    CONF_COMMAND_RATE_LIMIT_SECONDS,
    CONF_DAIKIN_CLIMATE,
    CONF_DAIKIN_POWER,
    CONF_DECISION_SOURCE,
    CONF_DEFAULT_READY_BY,
    CONF_ENPHASE_AI_PROFILE,
    CONF_ENPHASE_EXPORT_LIMIT_ENTITY,
    CONF_ENPHASE_FULL_BACKUP_PROFILE,
    CONF_ENPHASE_MIN_SAVINGS,
    CONF_ENPHASE_PROFILE,
    CONF_ENPHASE_PROFILE_MIN_HOLD_MINUTES,
    CONF_ENPHASE_SELF_CONSUMPTION_PROFILE,
    CONF_EV_CHARGE_RATE_KW,
    CONF_EV_CHARGER,
    CONF_EV_CHARGING,
    CONF_EV_CONFIRMATION_RETRIES,
    CONF_EV_CONFIRMATION_TIMEOUT_SECONDS,
    CONF_EV_CONNECTED,
    CONF_EV_DAYLIGHT_LOWEST_COST_CHARGING_ENABLED,
    CONF_EV_EARLIEST_START,
    CONF_EV_KEEP_CHARGER_ON,
    CONF_EV_LOW_PRICE_CHARGING_ENABLED,
    CONF_EV_LOW_PRICE_THRESHOLD,
    CONF_EV_MAX_IMPORT_PRICE,
    CONF_EV_MAX_SOC_PERCENT,
    CONF_EV_MIN_SOC_PERCENT,
    CONF_EV_PRICE_LIMIT_ENABLED,
    CONF_EV_SMART_CHARGING,
    CONF_EV_SMART_CHARGING_READY_BY,
    CONF_EV_SMART_CHARGING_TARGET_SOC,
    CONF_EV_SOC,
    CONF_EV_SOC_PER_KWH,
    CONF_FORECAST_FRESHNESS_MINUTES,
    CONF_GRID_EXPORT_LIMIT_KW,
    CONF_GRID_IMPORT_LIMIT_KW,
    CONF_HOUSEHOLD_LOAD,
    CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES,
    CONF_HVAC_ARRIVAL,
    CONF_HVAC_COP_TABLE,
    CONF_HVAC_HUMIDITY,
    CONF_HVAC_IRRADIANCE,
    CONF_HVAC_IRRADIANCE_FORECAST,
    CONF_HVAC_MAX_HUMIDITY,
    CONF_HVAC_MIN_CYCLE_MINUTES,
    CONF_HVAC_MIN_SAVING,
    CONF_HVAC_OBSERVATION_CADENCE,
    CONF_HVAC_POLICY,
    CONF_HVAC_POWER_SOURCE_TYPE,
    CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY,
    CONF_HVAC_PRECONDITION_LEAD_MINUTES,
    CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES,
    CONF_HVAC_PRECONDITION_MIN_PRICE_DELTA,
    CONF_HVAC_PRECONDITION_WHILE_AWAY,
    CONF_HVAC_PRECONDITIONING_MODE,
    CONF_HVAC_SAFE_OFF_START,
    CONF_HVAC_SUPPRESSION_MIN_PRICE_DELTA,
    CONF_HVAC_THERMAL_LEARNING_ENABLED,
    CONF_HVAC_ZONE_CONTROL,
    CONF_HVAC_ZONE_MAPPINGS,
    CONF_INSTANCE_NAME,
    CONF_LOAD_RECOVERY_MAX_AGE_MINUTES,
    CONF_MANUAL_HVAC_OVERRIDE_MINUTES,
    CONF_MATERIAL_CHANGE_THRESHOLD_PERCENT,
    CONF_MAX_DAILY_CLIMATE_ACTIONS,
    CONF_MAX_DAILY_ENPHASE_ACTIONS,
    CONF_MAX_DAILY_EV_ACTIONS,
    CONF_MAX_DAILY_EXPORT_LIMIT_ACTIONS,
    CONF_MIN_CLIMATE_CONFIDENCE,
    CONF_MIN_ENPHASE_CONFIDENCE,
    CONF_MIN_EV_CONFIDENCE,
    CONF_MIN_LOAD_CONFIDENCE,
    CONF_MIN_SOLAR_CONFIDENCE,
    CONF_MIN_TARIFF_CONFIDENCE,
    CONF_OCCUPIED_TEMP_TOLERANCE_PERCENT,
    CONF_PERSON_ENTITIES,
    CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED,
    CONF_PLANNING_HORIZON_HOURS,
    CONF_PLANNING_INTERVAL_MINUTES,
    CONF_PRICE_FRESHNESS_MINUTES,
    CONF_PRIORITY_WEIGHTS,
    CONF_PV_FORECAST,
    CONF_PV_FORECAST_SECONDARY,
    CONF_PV_OBSERVED,
    CONF_WEATHER,
    DEFAULT_ENPHASE_AI_PROFILE,
    DEFAULT_ENPHASE_FULL_BACKUP_PROFILE,
    DEFAULT_ENPHASE_SELF_CONSUMPTION_PROFILE,
    DEFAULT_OPTIONS,
    DOMAIN,
    HVAC_PRECONDITION_LEAD_LIMIT_MINUTES,
    INTEGRATION_NAME,
)
from .entry_data import combined_entry_data
from .ev_policy import EV_DEFAULTS, finite, power_capability, strategy
from .subentry_migration import async_migrate_subentries_to_entry_data
from .type_defs import EnergyPlannerConfigEntry
from .vehicles import AUTO, HOME, MANUAL, PORT, VEHICLES

SUBENTRY_ENERGY = "energy"
SUBENTRY_CLIMATE = "climate"
SUBENTRY_PRESENCE = "presence"
SUBENTRY_ENPHASE = "enphase"
SUBENTRY_AI = "ai"
SUBENTRY_EV = "ev"

_ALLOWED_PRIORITY_WEIGHTS = {
    "cost",
    "comfort",
    "ev_readiness",
    "battery_reserve",
    "solar_self_consumption",
    "carbon",
}
_PRIORITY_OBJECTIVES = (
    "cost",
    "comfort",
    "ev_readiness",
    "battery_reserve",
    "solar_self_consumption",
    "carbon",
)
_PRICE_SENSOR_UNITS = ("$/kWh", "AUD/kWh", "A$/kWh", "c/kWh", "¢/kWh", "cent/kWh", "cents/kWh")
_POWER_SENSOR_UNITS = ("W", "kW", "MW")
_FORECAST_SENSOR_UNITS = (*_POWER_SENSOR_UNITS, "Wh", "kWh", "MWh")
_PERCENT_SENSOR_UNITS = ("%", "percent", "percentage")
_CARBON_INTENSITY_SENSOR_UNITS = (
    "gCO2/kWh",
    "gCO₂/kWh",
    "kgCO2/kWh",
    "kgCO₂/kWh",
)
_EV_TARGET_SOC_FILTER: list[EntityWithDeviceFilterSelectorConfig] = [
    {"domain": ["number", "input_number", "select", "input_select"]},
    {"domain": "sensor", "device_class": "battery", "unit_of_measurement": list(_PERCENT_SENSOR_UNITS)},
    {"domain": "sensor", "unit_of_measurement": list(_PERCENT_SENSOR_UNITS)},
]


def _sensor_filter(units: tuple[str, ...]) -> EntityWithDeviceFilterSelectorConfig:
    """Return a selector filter for sensors that expose one of the expected units."""
    return {"domain": "sensor", "unit_of_measurement": list(units)}


def _entity_selector(
    domain: str | list[str] | None = None,
    *,
    multiple: bool = False,
    entity_filter: (
        EntityWithDeviceFilterSelectorConfig
        | list[EntityWithDeviceFilterSelectorConfig]
        | None
    ) = None,
) -> EntitySelector:
    config = EntitySelectorConfig(multiple=multiple)
    if entity_filter is not None:
        config["filter"] = entity_filter
    elif domain is not None:
        config["domain"] = domain
    return EntitySelector(config)


STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_INSTANCE_NAME, default=INTEGRATION_NAME): TextSelector(TextSelectorConfig()),
    }
)

ENERGY_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_AMBER_IMPORT_PRICE): _entity_selector(entity_filter=_sensor_filter(_PRICE_SENSOR_UNITS)),
        vol.Required(CONF_AMBER_EXPORT_PRICE): _entity_selector(entity_filter=_sensor_filter(_PRICE_SENSOR_UNITS)),
        vol.Optional(CONF_PV_FORECAST): _entity_selector(entity_filter=_sensor_filter(_FORECAST_SENSOR_UNITS)),
        vol.Optional(CONF_PV_FORECAST_SECONDARY): _entity_selector(
            entity_filter=_sensor_filter(_FORECAST_SENSOR_UNITS)
        ),
        vol.Optional(CONF_HOUSEHOLD_LOAD): _entity_selector(entity_filter=_sensor_filter(_POWER_SENSOR_UNITS)),
        vol.Optional(CONF_CARBON_INTENSITY_FORECAST): _entity_selector(
            entity_filter=_sensor_filter(_CARBON_INTENSITY_SENSOR_UNITS)
        ),
        vol.Optional(CONF_PV_OBSERVED): _entity_selector(entity_filter=_sensor_filter(_POWER_SENSOR_UNITS)),
        vol.Optional(CONF_BATTERY_SOC): _entity_selector(entity_filter=_sensor_filter(_PERCENT_SENSOR_UNITS)),
    }
)

_ENPHASE_PROFILE_DEFAULTS = {
    CONF_ENPHASE_AI_PROFILE: DEFAULT_ENPHASE_AI_PROFILE,
    CONF_ENPHASE_SELF_CONSUMPTION_PROFILE: DEFAULT_ENPHASE_SELF_CONSUMPTION_PROFILE,
    CONF_ENPHASE_FULL_BACKUP_PROFILE: DEFAULT_ENPHASE_FULL_BACKUP_PROFILE,
}

ENPHASE_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_ENPHASE_EXPORT_LIMIT_ENTITY): _entity_selector(
            entity_filter={"domain": ["select", "sensor"], "integration": "enphase_ev"}
        ),
        vol.Optional(CONF_ENPHASE_PROFILE): _entity_selector(["select", "input_select"]),
        vol.Optional(CONF_ENPHASE_AI_PROFILE, default=DEFAULT_ENPHASE_AI_PROFILE): TextSelector(),
        vol.Optional(
            CONF_ENPHASE_SELF_CONSUMPTION_PROFILE,
            default=DEFAULT_ENPHASE_SELF_CONSUMPTION_PROFILE,
        ): TextSelector(),
        vol.Optional(CONF_ENPHASE_FULL_BACKUP_PROFILE, default=DEFAULT_ENPHASE_FULL_BACKUP_PROFILE): TextSelector(),
    }
)

AI_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_AI_TASK_ENTITY): _entity_selector("ai_task"),
    }
)

CLIMATE_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_HVAC_ARRIVAL): _entity_selector(["input_datetime", "sensor"]),
        vol.Optional(CONF_HVAC_HUMIDITY): _entity_selector("sensor"),
        vol.Optional(CONF_HVAC_IRRADIANCE): _entity_selector("sensor"),
        vol.Optional(CONF_HVAC_IRRADIANCE_FORECAST): _entity_selector("sensor"),
        vol.Optional(CONF_HVAC_MAX_HUMIDITY): NumberSelector(NumberSelectorConfig(min=1, max=100, step=1)),
        vol.Optional(CONF_HVAC_ZONE_MAPPINGS): ObjectSelector(),
        vol.Optional(CONF_HVAC_ZONE_CONTROL): ObjectSelector(),
        vol.Optional(CONF_HVAC_COP_TABLE): ObjectSelector(),
        vol.Required(CONF_DAIKIN_CLIMATE): _entity_selector("climate"),
        vol.Optional(CONF_HVAC_POWER_SOURCE_TYPE, default="auto"): SelectSelector(
            SelectSelectorConfig(options=["auto", "measured", "estimated"])
        ),
        vol.Optional(CONF_DAIKIN_POWER): _entity_selector(entity_filter=_sensor_filter(_POWER_SENSOR_UNITS)),
        vol.Optional(CONF_WEATHER): _entity_selector("weather"),
        vol.Optional(CONF_CLIMATE_AUTOMATIONS): _entity_selector("automation", multiple=True),
        vol.Optional(CONF_CLIMATE_ZONES): _entity_selector(["switch", "input_boolean", "climate"], multiple=True),
        vol.Optional(CONF_CLIMATE_CHANGE_FROM_SCHEDULER): _entity_selector("input_boolean"),
        vol.Optional(CONF_CLIMATE_SCHEDULER_GUARD_TIMER): _entity_selector("timer"),
        vol.Optional(CONF_CLIMATE_MANUAL_OVERRIDE): _entity_selector("input_boolean"),
        vol.Required(CONF_CLIMATE_TARGET_LOW): _entity_selector("input_number"),
        vol.Required(CONF_CLIMATE_TARGET_HIGH): _entity_selector("input_number"),
    }
)

PRESENCE_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PERSON_ENTITIES): _entity_selector("person", multiple=True),
    }
)

EV_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional("ev_power_entity"): _entity_selector(entity_filter=_sensor_filter(_POWER_SENSOR_UNITS)),
        vol.Optional("ev_energy_entity"): _entity_selector("sensor"),
        vol.Optional("ev_power_limit_entity"): _entity_selector("number"),
        vol.Optional(CONF_EV_SOC): _entity_selector(entity_filter=_sensor_filter(_PERCENT_SENSOR_UNITS)),
        vol.Optional(CONF_EV_CHARGING): _entity_selector(["binary_sensor", "sensor", "switch"]),
        vol.Optional(CONF_EV_CONNECTED): _entity_selector(["binary_sensor", "sensor"]),
        vol.Optional(CONF_EV_SMART_CHARGING_TARGET_SOC): _entity_selector(entity_filter=_EV_TARGET_SOC_FILTER),
        vol.Optional(CONF_EV_CHARGER): _entity_selector(["switch", "input_boolean"]),
    }
)

PLANNER_SUBENTRY_SCHEMAS: dict[str, vol.Schema] = {
    SUBENTRY_ENERGY: ENERGY_DATA_SCHEMA,
    SUBENTRY_CLIMATE: CLIMATE_DATA_SCHEMA,
    SUBENTRY_PRESENCE: PRESENCE_DATA_SCHEMA,
    SUBENTRY_ENPHASE: ENPHASE_DATA_SCHEMA,
    SUBENTRY_AI: AI_DATA_SCHEMA,
    SUBENTRY_EV: EV_DATA_SCHEMA,
}

INPUT_STEP_ENERGY = "energy_inputs"
INPUT_STEP_CLIMATE = "climate_inputs"
INPUT_STEP_PRESENCE = "presence_inputs"
INPUT_STEP_ENPHASE = "enphase_inputs"
INPUT_STEP_AI = "ai_inputs"
INPUT_STEP_EV = "ev_inputs"
PV_FORECAST_SOURCES = "pv_forecast_sources"
PRECONDITION_TIMING = "preconditioning_timing"
ZONE_CONTROL_MODE = "zone_control_mode"

_HOUSEHOLD_ACTUATOR_KEYS = (
    CONF_DAIKIN_CLIMATE,
    CONF_CLIMATE_AUTOMATIONS,
    CONF_CLIMATE_ZONES,
    CONF_CLIMATE_MANUAL_OVERRIDE,
    CONF_ENPHASE_PROFILE,
    CONF_ENPHASE_EXPORT_LIMIT_ENTITY,
)
_EV_ACTUATOR_KEYS = (
    "ev_power_limit_entity",
    CONF_EV_CHARGER,
    CONF_EV_SMART_CHARGING,
)
_ACTUATOR_KEYS = (*_HOUSEHOLD_ACTUATOR_KEYS, *_EV_ACTUATOR_KEYS)
_SUBENTRY_ACTUATOR_KEYS = {
    SUBENTRY_CLIMATE: frozenset(
        {
            CONF_DAIKIN_CLIMATE,
            CONF_CLIMATE_AUTOMATIONS,
            CONF_CLIMATE_ZONES,
            CONF_CLIMATE_MANUAL_OVERRIDE,
        }
    ),
    SUBENTRY_ENPHASE: frozenset({CONF_ENPHASE_PROFILE, CONF_ENPHASE_EXPORT_LIMIT_ENTITY}),
    SUBENTRY_EV: frozenset(_EV_ACTUATOR_KEYS),
}

_MULTI_ENTITY_KEYS = {CONF_CLIMATE_AUTOMATIONS, CONF_CLIMATE_ZONES, CONF_PERSON_ENTITIES}

POLICY_STEP_SCHEDULE = "schedule"
POLICY_STEP_EV_BATTERY_GRID = "ev_battery_grid"
POLICY_STEP_CLIMATE = "climate"
POLICY_STEP_ENPHASE = "enphase"
POLICY_STEP_AI_SAFETY = "ai_safety"
POLICY_STEP_DATA_HEALTH = "data_health"
POLICY_STEP_PRIORITIES = "priorities"

_SETTINGS_SECTION_INPUT_TYPES = {
    INPUT_STEP_ENERGY: (SUBENTRY_ENERGY,),
    INPUT_STEP_CLIMATE: (SUBENTRY_CLIMATE, SUBENTRY_PRESENCE),
    INPUT_STEP_ENPHASE: (SUBENTRY_ENPHASE,),
    INPUT_STEP_AI: (SUBENTRY_AI,),
    INPUT_STEP_EV: (SUBENTRY_EV,),
    POLICY_STEP_PRIORITIES: (),
}

_EV_DEPARTURE_POLICY_FIELDS = ("ev_price_policy", "ev_emergency_price", "ev_emergency_budget")

_SETTINGS_SECTION_OPTION_FIELDS = {
    INPUT_STEP_ENERGY: (
        CONF_BATTERY_MIN_SOC_PERCENT,
        CONF_BATTERY_USABLE_CAPACITY_KWH,
        CONF_BATTERY_ROUND_TRIP_EFFICIENCY_PERCENT,
        CONF_BATTERY_MAX_CHARGE_KW,
        CONF_BATTERY_MAX_DISCHARGE_KW,
        CONF_GRID_IMPORT_LIMIT_KW,
        CONF_GRID_EXPORT_LIMIT_KW,
        CONF_PRICE_FRESHNESS_MINUTES,
        CONF_FORECAST_FRESHNESS_MINUTES,
        CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES,
        CONF_LOAD_RECOVERY_MAX_AGE_MINUTES,
        CONF_MATERIAL_CHANGE_THRESHOLD_PERCENT,
        CONF_MIN_TARIFF_CONFIDENCE,
        CONF_MIN_SOLAR_CONFIDENCE,
        CONF_MIN_LOAD_CONFIDENCE,
        CONF_MIN_CLIMATE_CONFIDENCE,
        CONF_MIN_EV_CONFIDENCE,
        CONF_MIN_ENPHASE_CONFIDENCE,
    ),
    INPUT_STEP_CLIMATE: (
        CONF_HVAC_POLICY,
        CONF_HVAC_PRECONDITIONING_MODE,
        CONF_HVAC_MIN_SAVING,
        CONF_HVAC_OBSERVATION_CADENCE,
        CONF_OCCUPIED_TEMP_TOLERANCE_PERCENT,
        CONF_HVAC_SUPPRESSION_MIN_PRICE_DELTA,
        PRECONDITION_TIMING,
        CONF_HVAC_PRECONDITION_LEAD_MINUTES,
        CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES,
        ZONE_CONTROL_MODE,
        CONF_HVAC_PRECONDITION_MIN_PRICE_DELTA,
        CONF_HVAC_SAFE_OFF_START,
        CONF_HVAC_PRECONDITION_WHILE_AWAY,
        CONF_HVAC_MIN_CYCLE_MINUTES,
        CONF_MANUAL_HVAC_OVERRIDE_MINUTES,
    ),
    INPUT_STEP_ENPHASE: (
        CONF_ENPHASE_PROFILE_MIN_HOLD_MINUTES,
        CONF_ENPHASE_MIN_SAVINGS,
    ),
    INPUT_STEP_AI: (
            CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED,
        CONF_AI_TIMEOUT_SECONDS,
        CONF_DECISION_SOURCE,
        CONF_AI_PLANNING_PROVIDER,
        CONF_AI_PLANNING_MIN_INTERVAL,
        CONF_AI_PLANNING_REFRESH_INTERVAL,
        CONF_COMMAND_RATE_LIMIT_SECONDS,
        CONF_MAX_DAILY_EV_ACTIONS,
        CONF_MAX_DAILY_CLIMATE_ACTIONS,
        CONF_MAX_DAILY_ENPHASE_ACTIONS,
        CONF_MAX_DAILY_EXPORT_LIMIT_ACTIONS,
    ),
    INPUT_STEP_EV: (
        CONF_DEFAULT_READY_BY,
        CONF_EV_CHARGE_RATE_KW,
        CONF_EV_SOC_PER_KWH,
        *(field for field in EV_DEFAULTS if field not in _EV_DEPARTURE_POLICY_FIELDS),
        CONF_EV_EARLIEST_START,
        CONF_EV_MAX_IMPORT_PRICE,
        *_EV_DEPARTURE_POLICY_FIELDS,
        CONF_EV_LOW_PRICE_THRESHOLD,
        CONF_EV_DAYLIGHT_LOWEST_COST_CHARGING_ENABLED,
        CONF_EV_KEEP_CHARGER_ON,
        CONF_EV_CONFIRMATION_TIMEOUT_SECONDS,
        CONF_EV_CONFIRMATION_RETRIES,
    ),
    POLICY_STEP_PRIORITIES: (
        CONF_PLANNING_HORIZON_HOURS,
        CONF_PLANNING_INTERVAL_MINUTES,
        CONF_PRIORITY_WEIGHTS,
    ),
}

# Existing non-default values remain editable during the compatibility period.
_LEGACY_TUNING_FIELDS = frozenset({
    CONF_PRICE_FRESHNESS_MINUTES,
    CONF_FORECAST_FRESHNESS_MINUTES,
    CONF_LOAD_RECOVERY_MAX_AGE_MINUTES,
    CONF_MATERIAL_CHANGE_THRESHOLD_PERCENT,
    CONF_MIN_TARIFF_CONFIDENCE,
    CONF_MIN_SOLAR_CONFIDENCE,
    CONF_MIN_LOAD_CONFIDENCE,
    CONF_MIN_CLIMATE_CONFIDENCE,
    CONF_MIN_EV_CONFIDENCE,
    CONF_MIN_ENPHASE_CONFIDENCE,
    CONF_PLANNING_HORIZON_HOURS,
    CONF_PLANNING_INTERVAL_MINUTES,
    CONF_HVAC_MIN_SAVING,
    CONF_HVAC_OBSERVATION_CADENCE,
    CONF_OCCUPIED_TEMP_TOLERANCE_PERCENT,
    CONF_HVAC_SUPPRESSION_MIN_PRICE_DELTA,
    CONF_HVAC_PRECONDITION_MIN_PRICE_DELTA,
    CONF_ENPHASE_PROFILE_MIN_HOLD_MINUTES,
    CONF_ENPHASE_MIN_SAVINGS,
    CONF_AI_TIMEOUT_SECONDS,
    CONF_AI_PLANNING_MIN_INTERVAL,
    CONF_AI_PLANNING_REFRESH_INTERVAL,
    CONF_EV_CONFIRMATION_TIMEOUT_SECONDS,
    CONF_EV_CONFIRMATION_RETRIES,
    "ev_readiness_buffer_minutes",
    "ev_schedule_min_saving",
    "ev_schedule_min_saving_percent",
    "ev_min_dwell_minutes",
})

_ADVANCED_FIELDS = _LEGACY_TUNING_FIELDS | frozenset({
    CONF_BATTERY_ROUND_TRIP_EFFICIENCY_PERCENT,
    CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES,
    CONF_PRIORITY_WEIGHTS,
    CONF_HVAC_POLICY,
    CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES,
    CONF_HVAC_MIN_CYCLE_MINUTES,
    CONF_MANUAL_HVAC_OVERRIDE_MINUTES,
    CONF_HVAC_POWER_SOURCE_TYPE,
    CONF_HVAC_IRRADIANCE,
    CONF_HVAC_IRRADIANCE_FORECAST,
    CONF_HVAC_COP_TABLE,
    CONF_ENPHASE_AI_PROFILE,
    CONF_ENPHASE_SELF_CONSUMPTION_PROFILE,
    CONF_ENPHASE_FULL_BACKUP_PROFILE,
    CONF_COMMAND_RATE_LIMIT_SECONDS,
    CONF_MAX_DAILY_EV_ACTIONS,
    CONF_MAX_DAILY_CLIMATE_ACTIONS,
    CONF_MAX_DAILY_ENPHASE_ACTIONS,
    CONF_MAX_DAILY_EXPORT_LIMIT_ACTIONS,
})

_BATTERY_ONLY_FIELDS = (
    CONF_BATTERY_MIN_SOC_PERCENT, CONF_BATTERY_USABLE_CAPACITY_KWH,
    CONF_BATTERY_MAX_CHARGE_KW, CONF_BATTERY_MAX_DISCHARGE_KW,
)
_PRICE_TOGGLES = {
    CONF_EV_MAX_IMPORT_PRICE: CONF_EV_PRICE_LIMIT_ENABLED,
    CONF_EV_LOW_PRICE_THRESHOLD: CONF_EV_LOW_PRICE_CHARGING_ENABLED,
}
_PRICE_CAP: FieldCondition = {"field": CONF_EV_MAX_IMPORT_PRICE, "operator": ConditionOperator.EXISTS}
_DEPARTURE_PRIORITY: list[FieldCondition] = [
    _PRICE_CAP, {"field": "ev_price_policy", "value": "departure_priority"},
]
_FORM_ONLY_OPTIONS = frozenset({PRECONDITION_TIMING, ZONE_CONTROL_MODE})
_OPTION_VISIBILITY: dict[str, FieldCondition | list[FieldCondition]] = {
    CONF_AI_PLANNING_PROVIDER: {"field": CONF_DECISION_SOURCE, "value": "ai"},
    "ev_price_policy": _PRICE_CAP,
    "ev_emergency_price": _DEPARTURE_PRIORITY,
    "ev_emergency_budget": _DEPARTURE_PRIORITY,
    **{key: {"field": CONF_BATTERY_SOC, "operator": ConditionOperator.EXISTS}
       for key in _BATTERY_ONLY_FIELDS},
    **{key: {"field": "ev_power_limit_entity", "operator": ConditionOperator.EXISTS}
       for key in ("ev_limit_min", "ev_limit_max", "ev_voltage", "ev_phases")},
    CONF_HVAC_ARRIVAL: {"field": CONF_HVAC_PRECONDITION_WHILE_AWAY, "value": True},
    CONF_HVAC_MAX_HUMIDITY: {"field": CONF_HVAC_HUMIDITY, "operator": ConditionOperator.EXISTS},
    CONF_HVAC_PRECONDITION_LEAD_MINUTES: {
        "field": PRECONDITION_TIMING, "operator": ConditionOperator.IN, "value": ["adaptive", "fixed"],
    },
}


def _options_section_schema(
    options: dict[str, Any], data: dict[str, Any], fields: tuple[str, ...],
) -> dict[Any, Any]:
    """Build fields from persisted values without editing hidden settings."""
    form_values = {**DEFAULT_OPTIONS, **options}
    form_values["ev_charging_strategy"] = strategy(form_values)
    lead = form_values[CONF_HVAC_PRECONDITION_LEAD_MINUTES]
    form_values[PRECONDITION_TIMING] = (
        "off" if lead == 0 else "adaptive" if form_values[CONF_HVAC_THERMAL_LEARNING_ENABLED] else "fixed"
    )
    form_values[ZONE_CONTROL_MODE] = (
        "independent" if data.get(CONF_HVAC_ZONE_CONTROL)
        else "synchronised" if form_values[CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY]
        else "shared"
    )
    schema: dict[Any, Any] = {}
    for field in fields:
        key: vol.Optional | vol.Required
        visibility = _OPTION_VISIBILITY.get(field, True)
        value = form_values[field]
        if field in _PRICE_TOGGLES:
            suggested = {"suggested_value": value} if form_values[_PRICE_TOGGLES[field]] else None
            key = vol.Optional(field, description=suggested)
        elif field == CONF_AI_PLANNING_PROVIDER:
            key = Optional(field, visible=visibility)
            if value and value != data.get(CONF_AI_TASK_ENTITY):
                key.description = {"suggested_value": value}
        else:
            key = Required(field, default=value, visible=visibility)
        schema[key] = _option_selector(field)
    return schema


def _option_selector(field: str) -> Any:
    """Return the selector for a policy option."""
    if field in EV_DEFAULTS:
        choices = {
            "ev_charging_strategy": ["continuous", "split", "adaptive"],
            "ev_price_policy": ["hard_ceiling", "departure_priority"],
        }
        if field in choices:
            return SelectSelector(SelectSelectorConfig(options=choices[field], mode=SelectSelectorMode.DROPDOWN))
        limits = {"ev_limit_min": (0, 1_000_000, 0.01), "ev_limit_max": (0, 1_000_000, 0.01),
                  "ev_voltage": (100, 300, 1), "ev_phases": (1, 3, 2),
                  "ev_readiness_buffer_minutes": (0, 240, 5), "ev_min_dwell_minutes": (0, 120, 1),
                  "ev_schedule_min_saving_percent": (0, 100, 1)}
        low, high, step = limits.get(field, (0, 1000, 0.01))
        return NumberSelector(NumberSelectorConfig(min=low, max=high, step=step, mode=NumberSelectorMode.BOX))
    selectors: dict[str, Any] = {
        CONF_AI_PLANNING_PROVIDER: _entity_selector("ai_task"),
        CONF_PRIORITY_WEIGHTS: TextSelector(),
        PRECONDITION_TIMING: SelectSelector(SelectSelectorConfig(
            options=["off", "adaptive", "fixed"], translation_key=PRECONDITION_TIMING,
        )),
        ZONE_CONTROL_MODE: SelectSelector(SelectSelectorConfig(
            options=["shared", "synchronised", "independent"], translation_key=ZONE_CONTROL_MODE,
        )),
        CONF_PLANNING_HORIZON_HOURS: NumberSelector(
            NumberSelectorConfig(min=1, max=48, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_PLANNING_INTERVAL_MINUTES: NumberSelector(
            NumberSelectorConfig(min=5, max=60, step=5, mode=NumberSelectorMode.BOX)
        ),
        CONF_DEFAULT_READY_BY: TextSelector(TextSelectorConfig()),
        CONF_BATTERY_MIN_SOC_PERCENT: NumberSelector(
            NumberSelectorConfig(min=0, max=100, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_BATTERY_USABLE_CAPACITY_KWH: NumberSelector(
            NumberSelectorConfig(min=0, max=100, step=0.1, mode=NumberSelectorMode.BOX)
        ),
        CONF_BATTERY_ROUND_TRIP_EFFICIENCY_PERCENT: NumberSelector(
            NumberSelectorConfig(min=1, max=100, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_BATTERY_MAX_CHARGE_KW: NumberSelector(
            NumberSelectorConfig(min=0, max=50, step=0.1, mode=NumberSelectorMode.BOX)
        ),
        CONF_BATTERY_MAX_DISCHARGE_KW: NumberSelector(
            NumberSelectorConfig(min=0, max=50, step=0.1, mode=NumberSelectorMode.BOX)
        ),
        CONF_EV_CHARGE_RATE_KW: NumberSelector(
            NumberSelectorConfig(min=0.1, max=50, step=0.1, mode=NumberSelectorMode.BOX)
        ),
        CONF_EV_SOC_PER_KWH: NumberSelector(
            NumberSelectorConfig(min=0.1, max=50, step=0.1, mode=NumberSelectorMode.BOX)
        ),
        CONF_EV_DAYLIGHT_LOWEST_COST_CHARGING_ENABLED: BooleanSelector(),
        CONF_EV_EARLIEST_START: TextSelector(TextSelectorConfig()),
        CONF_EV_MAX_IMPORT_PRICE: NumberSelector(
            NumberSelectorConfig(min=-10, max=10, step=0.01, mode=NumberSelectorMode.BOX)
        ),
        CONF_EV_LOW_PRICE_THRESHOLD: NumberSelector(
            NumberSelectorConfig(min=-10, max=10, step=0.01, mode=NumberSelectorMode.BOX)
        ),
        CONF_EV_KEEP_CHARGER_ON: BooleanSelector(),
        CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: NumberSelector(
            NumberSelectorConfig(min=0, max=120, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_EV_CONFIRMATION_RETRIES: NumberSelector(
            NumberSelectorConfig(min=0, max=3, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_GRID_IMPORT_LIMIT_KW: NumberSelector(
            NumberSelectorConfig(min=0, max=100, step=0.1, mode=NumberSelectorMode.BOX)
        ),
        CONF_GRID_EXPORT_LIMIT_KW: NumberSelector(
            NumberSelectorConfig(min=0, max=100, step=0.1, mode=NumberSelectorMode.BOX)
        ),
        CONF_OCCUPIED_TEMP_TOLERANCE_PERCENT: NumberSelector(
            NumberSelectorConfig(min=0, max=50, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_HVAC_POLICY: SelectSelector(SelectSelectorConfig(options=["automatic", "observe", "legacy"])),
        CONF_HVAC_PRECONDITIONING_MODE: SelectSelector(SelectSelectorConfig(
            options=["automatic", "cooling_only", "heating_only"], translation_key="hvac_preconditioning_mode",
        )),
        CONF_HVAC_MIN_SAVING: NumberSelector(NumberSelectorConfig(min=0, max=100, step=0.01)),
        CONF_HVAC_OBSERVATION_CADENCE: NumberSelector(NumberSelectorConfig(min=1, max=100, step=1)),
        CONF_HVAC_SUPPRESSION_MIN_PRICE_DELTA: NumberSelector(
            NumberSelectorConfig(min=0, max=5, step=0.01, mode=NumberSelectorMode.BOX)
        ),
        CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES: NumberSelector(
            NumberSelectorConfig(min=0, max=HVAC_PRECONDITION_LEAD_LIMIT_MINUTES, step=5, mode=NumberSelectorMode.BOX)
        ),
        CONF_HVAC_PRECONDITION_LEAD_MINUTES: NumberSelector(
            NumberSelectorConfig(min=0, max=HVAC_PRECONDITION_LEAD_LIMIT_MINUTES, step=5, mode=NumberSelectorMode.BOX)
        ),
        CONF_HVAC_PRECONDITION_MIN_PRICE_DELTA: NumberSelector(
            NumberSelectorConfig(min=0, max=5, step=0.01, mode=NumberSelectorMode.BOX)
        ),
        CONF_HVAC_SAFE_OFF_START: BooleanSelector(),
        CONF_HVAC_PRECONDITION_WHILE_AWAY: BooleanSelector(),
        CONF_HVAC_MIN_CYCLE_MINUTES: NumberSelector(
            NumberSelectorConfig(min=0, max=240, step=5, mode=NumberSelectorMode.BOX)
        ),
        CONF_MANUAL_HVAC_OVERRIDE_MINUTES: NumberSelector(
            NumberSelectorConfig(min=1, max=1440, step=5, mode=NumberSelectorMode.BOX)
        ),
        CONF_ENPHASE_PROFILE_MIN_HOLD_MINUTES: NumberSelector(
            NumberSelectorConfig(min=1, max=240, step=5, mode=NumberSelectorMode.BOX)
        ),
        CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED: BooleanSelector(),
        CONF_AI_TIMEOUT_SECONDS: NumberSelector(
            NumberSelectorConfig(min=1, max=120, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_DECISION_SOURCE: SelectSelector(SelectSelectorConfig(
            options=["deterministic", "ai"], translation_key="decision_source",
        )),
        CONF_AI_PLANNING_MIN_INTERVAL: NumberSelector(NumberSelectorConfig(min=1, max=60, step=1)),
        CONF_AI_PLANNING_REFRESH_INTERVAL: NumberSelector(NumberSelectorConfig(min=1, max=120, step=1)),
        CONF_PRICE_FRESHNESS_MINUTES: NumberSelector(
            NumberSelectorConfig(min=1, max=240, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_FORECAST_FRESHNESS_MINUTES: NumberSelector(
            NumberSelectorConfig(min=1, max=1440, step=5, mode=NumberSelectorMode.BOX)
        ),
        CONF_LOAD_RECOVERY_MAX_AGE_MINUTES: NumberSelector(
            NumberSelectorConfig(min=1, max=30, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES: NumberSelector(
            NumberSelectorConfig(min=0, max=1440, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_MATERIAL_CHANGE_THRESHOLD_PERCENT: NumberSelector(
            NumberSelectorConfig(min=0, max=100, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_MIN_TARIFF_CONFIDENCE: NumberSelector(
            NumberSelectorConfig(min=0, max=100, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_MIN_SOLAR_CONFIDENCE: NumberSelector(
            NumberSelectorConfig(min=0, max=100, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_MIN_LOAD_CONFIDENCE: NumberSelector(
            NumberSelectorConfig(min=0, max=100, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_MIN_CLIMATE_CONFIDENCE: NumberSelector(
            NumberSelectorConfig(min=0, max=100, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_MIN_EV_CONFIDENCE: NumberSelector(
            NumberSelectorConfig(min=0, max=100, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_MIN_ENPHASE_CONFIDENCE: NumberSelector(
            NumberSelectorConfig(min=0, max=100, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_ENPHASE_MIN_SAVINGS: NumberSelector(
            NumberSelectorConfig(min=0, max=10, step=0.01, mode=NumberSelectorMode.BOX)
        ),
        CONF_COMMAND_RATE_LIMIT_SECONDS: NumberSelector(
            NumberSelectorConfig(min=0, max=3600, step=5, mode=NumberSelectorMode.BOX)
        ),
        CONF_MAX_DAILY_EV_ACTIONS: NumberSelector(
            NumberSelectorConfig(min=0, max=48, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_MAX_DAILY_CLIMATE_ACTIONS: NumberSelector(
            NumberSelectorConfig(min=0, max=48, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_MAX_DAILY_EXPORT_LIMIT_ACTIONS: NumberSelector(
            NumberSelectorConfig(min=0, max=100, step=1, mode=NumberSelectorMode.BOX)
        ),
        CONF_MAX_DAILY_ENPHASE_ACTIONS: NumberSelector(
            NumberSelectorConfig(min=0, max=48, step=1, mode=NumberSelectorMode.BOX)
        ),
    }
    return selectors[field]


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Energy Planner."""

    VERSION = 5
    MINOR_VERSION = 3

    @classmethod
    def async_get_supported_subentry_types(
        cls, config_entry: EnergyPlannerConfigEntry,
    ) -> dict[str, type[config_entries.ConfigSubentryFlow]]:
        """Keep planner and vehicle devices directly on the service entry."""
        return {}

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Repair an older entry's missing vehicle target without replacing it."""
        from .migration_recovery import (
            async_create_migration_issue,
            async_save_vehicle_target,
        )

        entry = self.hass.config_entries.async_get_entry(self.context.get("entry_id", ""))
        if entry is None or entry.domain != DOMAIN:
            return self.async_abort(reason="entry_removed")
        if entry.version > self.VERSION:
            return self.async_abort(reason="unsupported_version")
        if not hasattr(self, "_repairing_migration"):
            self._repairing_migration = entry.version < 4
        if self._repairing_migration and entry.version >= 4:
            return self.async_abort(reason="already_repaired")
        if entry.disabled_by:
            return self.async_abort(reason="entry_disabled")
        errors: dict[str, str] = {}
        if user_input is not None:
            if entry.version < 4 and entry.state is not config_entries.ConfigEntryState.MIGRATION_ERROR:
                errors["base"] = "retry_not_ready"
            else:
                errors = async_save_vehicle_target(self.hass, entry, user_input)
            if not errors:
                if entry.state is config_entries.ConfigEntryState.MIGRATION_ERROR or entry.version < 4:
                    async_create_migration_issue(self.hass, entry)
                    return self.async_abort(reason="repair_required")
                if not entry.update_listeners:
                    self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_abort(reason="reconfigure_successful")
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema({
                vol.Required(CONF_EV_SMART_CHARGING_TARGET_SOC): _entity_selector(entity_filter=_EV_TARGET_SOC_FILTER),
            }),
            errors=errors,
        )

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Handle the initial step."""
        if user_input is not None:
            title = str(user_input.get(CONF_INSTANCE_NAME, INTEGRATION_NAME)).strip()
            if not title:
                return self.async_show_form(
                    step_id="user",
                    data_schema=STEP_USER_DATA_SCHEMA,
                    errors={CONF_INSTANCE_NAME: "instance_name_required"},
                )
            current_entries = self._async_current_entries() if getattr(self, "hass", None) is not None else []
            if any(entry.title == title for entry in current_entries):
                return self.async_show_form(
                    step_id="user",
                    data_schema=STEP_USER_DATA_SCHEMA,
                    errors={CONF_INSTANCE_NAME: "instance_name_in_use"},
                )
            return self.async_create_entry(
                title=title,
                data={CONF_INSTANCE_NAME: title},
                options={**DEFAULT_OPTIONS, "ev_price_policy": "departure_priority"},
            )
        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors={},
        )

    @staticmethod
    def async_get_options_flow(config_entry: EnergyPlannerConfigEntry) -> OptionsFlow:
        """Return options flow."""
        return OptionsFlow(config_entry)

class OptionsFlow(config_entries.OptionsFlow):
    """Handle central Energy Planner settings."""

    def __init__(self, config_entry: EnergyPlannerConfigEntry) -> None:
        """Initialize options flow."""
        self._config_entry = config_entry
        self._data = {**getattr(config_entry, "data", {}), **combined_entry_data(config_entry)}
        self._options = dict(config_entry.options)
        self._vehicle_id: str | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Choose central settings or vehicle profile management."""
        profiles = combined_entry_data(self._config_entry).get(VEHICLES)
        menu = ["settings", "advanced"]
        if self._data.get(CONF_CLIMATE_ZONES):
            menu.append("rooms")
        if profiles is None:
            menu.append("dedicated_vehicle")
        menu.append("add_vehicle")
        if profiles:
            menu.extend(("edit_vehicle", "remove_vehicle"))
        return self.async_show_menu(step_id="init", menu_options=menu)

    async def async_step_rooms(
        self, user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Edit room evidence and optional verified independent-zone topology."""
        from .zone_control import read_topology

        zones = _entity_values(self._data.get(CONF_CLIMATE_ZONES))
        if not zones:
            return self.async_abort(reason="no_climate_zones")
        control = self._data.get(CONF_HVAC_ZONE_CONTROL, {})
        pairs = control.get("pairs", {})
        mappings = self._data.get(CONF_HVAC_ZONE_MAPPINGS, {})
        safe_open_sets = "safe_open_sets"
        pairing = "thermostat"
        temperature = "temperature"
        offset = "cooling_equipment_offset_c"
        fields: dict[Any, Any] = {vol.Optional(safe_open_sets): ObjectSelector()}
        common = {
            vol.Optional(temperature): _entity_selector(entity_filter=_sensor_filter(("°C", "°F"))),
            vol.Optional("humidity"): _entity_selector("sensor"),
            vol.Optional("presence"): _entity_selector(["binary_sensor", "input_boolean"]),
            vol.Optional("low"): _entity_selector("input_number"),
            vol.Optional("high"): _entity_selector("input_number"),
            Optional("maximum_humidity", visible={"field": "humidity", "operator": ConditionOperator.EXISTS}):
                NumberSelector(NumberSelectorConfig(min=1, max=100, step=1)),
            vol.Optional(offset): NumberSelector(NumberSelectorConfig(
                min=-2, max=0, step=0.5, mode=NumberSelectorMode.BOX,
            )),
        }
        for zone in zones:
            row = dict(mappings.get(zone, {}))
            row_fields = dict(common)
            if zone in pairs.values():
                row.pop(offset, None)
                row_fields.pop(vol.Optional(offset))
            if zone.startswith("switch."):
                row_fields[vol.Optional(pairing)] = _entity_selector("climate")
                if zone in pairs:
                    row[pairing] = pairs[zone]
                    if offset in mappings.get(pairs[zone], {}):
                        row.setdefault(offset, mappings[pairs[zone]][offset])
            fields[vol.Required(zone)] = section(
                self.add_suggested_values_to_schema(vol.Schema(row_fields), row),
                SectionConfig(collapsed=True),
            )
        if safe_open_sets in control:
            fields = self.add_suggested_values_to_schema(vol.Schema(fields), {
                safe_open_sets: control[safe_open_sets],
            }).schema
        errors: dict[str, str] = {}
        if user_input is not None:
            new_pairs = {
                zone: row[pairing] for zone, row in user_input.items()
                if zone in zones and zone.startswith("switch.") and row.get(pairing)
            }
            updated = dict(self._data)
            updated[CONF_HVAC_ZONE_MAPPINGS] = {}
            for zone in zones:
                row = {key: value for key, value in user_input.get(zone, {}).items() if key != pairing}
                if row:
                    updated[CONF_HVAC_ZONE_MAPPINGS][zone] = row
                if entity := row.get(temperature):
                    state = self.hass.states.get(entity)
                    if (not str(entity).startswith("sensor.") or state is None
                            or state.attributes.get("unit_of_measurement") not in {"°C", "°F", "C", "F"}):
                        errors[zone] = "invalid_unit"
            if new_pairs or user_input.get(safe_open_sets):
                for actuator, climate in new_pairs.items():
                    store = updated[CONF_HVAC_ZONE_MAPPINGS]
                    if offset in store.get(actuator, {}) and climate in store:
                        store[climate].setdefault(offset, store[actuator][offset])
                updated[CONF_HVAC_ZONE_CONTROL] = {
                    "pairs": new_pairs, safe_open_sets: user_input.get(safe_open_sets),
                }
            else:
                updated.pop(CONF_HVAC_ZONE_CONTROL, None)
            if validate_climate_config(updated) or (
                CONF_HVAC_ZONE_CONTROL in updated and updated[CONF_HVAC_ZONE_CONTROL] != control
                and not read_topology(self.hass, updated)["supported"]
            ):
                errors["base"] = "invalid_climate_configuration"
            if not errors:
                options = dict(self._config_entry.options)
                if CONF_HVAC_ZONE_CONTROL in updated:
                    options[CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY] = False
                self._async_save_entry_data(updated)
                return self.async_create_entry(title="", data=options)
        return self.async_show_form(step_id="rooms", data_schema=vol.Schema(fields), errors=errors)

    async def async_step_dedicated_vehicle(
        self, user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Edit the vehicle that uses a dedicated charger and preserve legacy adapters."""
        if VEHICLES in combined_entry_data(self._config_entry):
            return self.async_abort(reason="no_dedicated_vehicle")
        keys = (CONF_EV_SOC, CONF_EV_SMART_CHARGING_TARGET_SOC)
        combined = combined_entry_data(self._config_entry)
        options = {**DEFAULT_OPTIONS, **self._config_entry.options}
        fields = _vehicle_settings_fields()
        if combined.get(CONF_EV_SMART_CHARGING_READY_BY):
            fields.pop(vol.Required(CONF_DEFAULT_READY_BY))
        seed_fields = vol.Schema({vol.Optional(CONF_EV_SOC_PER_KWH): _option_selector(CONF_EV_SOC_PER_KWH)})
        fields[vol.Optional("advanced")] = section(
            self.add_suggested_values_to_schema(seed_fields, options), SectionConfig(collapsed=True),
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            mappings = {key: user_input[key] for key in keys if user_input.get(key)}
            errors.update(_validate_config(self.hass, mappings))
            if mappings:
                for key in keys:
                    if key not in mappings:
                        errors[key] = "ev_planning_sensor_required"
            ready_by = str(user_input.get(CONF_DEFAULT_READY_BY, options[CONF_DEFAULT_READY_BY]))
            if not _ready_by_valid(ready_by):
                errors[CONF_DEFAULT_READY_BY] = "invalid_ready_by"
            if not errors:
                async_migrate_subentries_to_entry_data(self.hass, self._config_entry)
                updated = {key: value for key, value in self._config_entry.data.items() if key not in keys}
                self._async_save_entry_data({**updated, **mappings})
                options[CONF_DEFAULT_READY_BY] = ready_by
                options.update(user_input.get("advanced", {}))
                return self.async_create_entry(title="", data=options)
        return self.async_show_form(
            step_id="dedicated_vehicle",
            data_schema=self.add_suggested_values_to_schema(vol.Schema(fields), {**combined, **options}),
            errors=errors,
        )

    async def async_step_settings(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Show the installation settings and everyday preferences."""
        return await self._async_settings_form("settings", user_input)

    async def async_step_advanced(
        self, user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Edit optional equipment overrides and planner tuning."""
        return await self._async_settings_form("advanced", user_input)

    async def _async_settings_form(
        self, step: str, user_input: dict[str, Any] | None,
    ) -> config_entries.ConfigFlowResult:
        advanced = step == "advanced"
        errors: dict[str, str] = {}
        if user_input is not None:
            settings_schema = self._settings_schema(advanced=advanced)
            allowed_fields = {
                marker.schema: _schema_field_names(group.schema)
                for marker, group in settings_schema.schema.items()
            }
            stored_data = {**getattr(self._config_entry, "data", {}), **combined_entry_data(self._config_entry)}
            updated_data = dict(stored_data)
            stored_options = dict(self._config_entry.options)
            updated_options = {**DEFAULT_OPTIONS, **stored_options}
            updated_options[CONF_PRIORITY_WEIGHTS] = ",".join(_priority_values_from_options(updated_options))
            for step_id, input_types in _SETTINGS_SECTION_INPUT_TYPES.items():
                if step_id not in user_input or step_id not in allowed_fields:
                    continue
                submitted = {
                    key: value for key, value in user_input[step_id].items()
                    if key in allowed_fields[step_id]
                }
                visible = {
                    key for key in allowed_fields[step_id]
                    if is_field_visible(_OPTION_VISIBILITY.get(key, True), submitted)
                }
                submitted = {key: value for key, value in submitted.items() if key in visible}
                updated_options.update({
                    key: value for key, value in submitted.items()
                    if key in _SETTINGS_SECTION_OPTION_FIELDS[step_id] and key not in _FORM_ONLY_OPTIONS
                })
                if step_id == INPUT_STEP_EV and not advanced:
                    if updated_options["ev_charging_strategy"] == strategy(stored_options):
                        updated_options["ev_charging_strategy"] = stored_options.get("ev_charging_strategy", "legacy")
                    for field, toggle in _PRICE_TOGGLES.items():
                        updated_options[toggle] = field in submitted
                if PRECONDITION_TIMING in submitted:
                    timing = submitted[PRECONDITION_TIMING]
                    if timing == "off":
                        updated_options[CONF_HVAC_PRECONDITION_LEAD_MINUTES] = 0
                    else:
                        updated_options[CONF_HVAC_THERMAL_LEARNING_ENABLED] = timing == "adaptive"
                        lead = updated_options[CONF_HVAC_PRECONDITION_LEAD_MINUTES] or DEFAULT_OPTIONS[
                            CONF_HVAC_PRECONDITION_LEAD_MINUTES
                        ]
                        updated_options[CONF_HVAC_PRECONDITION_LEAD_MINUTES] = lead
                        updated_options[CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES] = max(
                            lead, updated_options[CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES],
                        )
                for input_type in input_types:
                    data_schema = PLANNER_SUBENTRY_SCHEMAS[input_type]
                    section_fields = _schema_field_names(data_schema) & visible
                    submitted_data = {key: value for key, value in submitted.items() if key in section_fields}
                    if input_type == SUBENTRY_ENERGY and PV_FORECAST_SOURCES in allowed_fields[step_id]:
                        sources = submitted.get(PV_FORECAST_SOURCES, [])
                        if len(sources) > 2 or len(sources) != len(set(sources)):
                            errors.setdefault("base", "invalid_pv_forecast_sources")
                            continue
                        section_fields.update((CONF_PV_FORECAST, CONF_PV_FORECAST_SECONDARY))
                        submitted_data.update(
                            zip((CONF_PV_FORECAST, CONF_PV_FORECAST_SECONDARY), sources, strict=False),
                        )
                    if input_type == SUBENTRY_ENPHASE and not advanced and (
                        (profile := submitted_data.get(CONF_ENPHASE_PROFILE))
                        and profile != stored_data.get(CONF_ENPHASE_PROFILE)
                    ):
                        state = self.hass.states.get(profile)
                        offered = _entity_values(state.attributes.get("options")) if state is not None else []
                        for role, default in _ENPHASE_PROFILE_DEFAULTS.items():
                            normalized = _profile_label(default)
                            matched = [value for value in offered if _profile_label(value) == normalized]
                            if role not in updated_data and len(matched) == 1:
                                submitted_data[role] = matched[0]
                    if input_type == SUBENTRY_AI and not advanced:
                        section_fields.add(CONF_AI_ADVISOR_SERVICE)
                        submitted_data = _normalize_ai_config(submitted_data)
                    if input_type == SUBENTRY_CLIMATE and ZONE_CONTROL_MODE in submitted:
                        zone_mode = submitted[ZONE_CONTROL_MODE]
                        updated_options[CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY] = zone_mode == "synchronised"
                        if zone_mode != "independent":
                            section_fields.add(CONF_HVAC_ZONE_CONTROL)
                        elif not updated_data.get(CONF_HVAC_ZONE_CONTROL):
                            errors.setdefault("base", "configure_independent_rooms")
                    entity_fields = section_fields - {CONF_AI_ADVISOR_SERVICE}
                    mappings_changed = any(
                        submitted_data.get(key) != stored_data.get(key)
                        for key in entity_fields
                    )
                    section_errors = (
                        _validate_subentry_config(
                            self.hass,
                            self._config_entry,
                            {**{
                                key: stored_data[key] for key in _schema_field_names(data_schema) - section_fields
                                if key in stored_data
                            }, **submitted_data},
                            subentry_type=input_type,
                            options=updated_options,
                        )
                        if mappings_changed
                        else {}
                    )
                    if section_errors:
                        errors.setdefault("base", next(iter(section_errors.values())))
                        continue
                    updated_data = {
                        key: value
                        for key, value in updated_data.items()
                        if key not in section_fields
                    }
                    updated_data.update(submitted_data)

            duplicate_errors = _duplicate_household_actuator_errors(
                self.hass,
                self._config_entry,
                updated_data,
            )
            if duplicate_errors:
                errors.setdefault("base", next(iter(duplicate_errors.values())))

            if INPUT_STEP_AI in user_input and not advanced and updated_options[CONF_DECISION_SOURCE] == "ai":
                updated_options[CONF_AI_PLANNING_PROVIDER] = (
                    user_input[INPUT_STEP_AI].get(CONF_AI_PLANNING_PROVIDER)
                    or updated_data.get(CONF_AI_TASK_ENTITY, "")
                )
            option_errors = _validate_options(updated_options)
            if updated_options.get(CONF_DECISION_SOURCE) == "ai":
                provider = str(updated_options.get(CONF_AI_PLANNING_PROVIDER, ""))
                if _validate_entity(self.hass, provider, {"ai_task"}) is not None:
                    option_errors[CONF_AI_PLANNING_PROVIDER] = "ai_planning_provider_required"
            if not _ev_keep_on_control_compatible(updated_data, updated_options):
                option_errors[CONF_EV_KEEP_CHARGER_ON] = "ev_keep_on_requires_persistent_control"
            if not _zone_only_preconditioning_compatible(updated_data, updated_options):
                option_errors[CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY] = (
                    "zone_only_preconditioning_requires_climate_zone"
                )
            if option_errors:
                errors.setdefault("base", next(iter(option_errors.values())))

            if not errors:
                self._async_save_entry_data(updated_data)
                self._options = _normalize_options_input(updated_options)
                return self.async_create_entry(title="", data=self._options)

        return self.async_show_form(
            step_id=step,
            data_schema=self._settings_schema(advanced=advanced),
            errors=errors,
            last_step=True,
        )

    async def async_step_add_vehicle(
        self, user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Add a tracked vehicle to the service's flat device list."""
        return await self._async_vehicle_form(user_input, reconfigure=False)

    async def async_step_edit_vehicle(
        self, user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Select the profile to edit."""
        if user_input is not None:
            self._vehicle_id = user_input["vehicle_id"]
            return await self.async_step_vehicle()
        return self._vehicle_selection_form("edit_vehicle")

    async def async_step_vehicle(
        self, user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Edit a profile without changing its identity or calibration."""
        return await self._async_vehicle_form(user_input, reconfigure=True)

    async def async_step_remove_vehicle(
        self, user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Remove a selected profile while retaining tracked-vehicle mode."""
        if user_input is not None:
            entry = self._config_entry
            profiles = combined_entry_data(entry).get(VEHICLES, [])
            if not any(p["id"] == user_input["vehicle_id"] for p in profiles):
                return self.async_abort(reason="vehicle_not_found")
            self._async_save_vehicle_profiles([p for p in profiles if p["id"] != user_input["vehicle_id"]])
            return self.async_create_entry(title="", data=dict(entry.options))
        return self._vehicle_selection_form("remove_vehicle")

    def _async_save_vehicle_profiles(self, profiles: list[dict[str, Any]]) -> None:
        """Consolidate old subentries before applying a profile edit or removal."""
        entry = self._config_entry
        # Options remain available while an entry is disabled, before setup has
        # migrated its subentries. Otherwise those old profiles override this save.
        async_migrate_subentries_to_entry_data(self.hass, entry)
        self.hass.config_entries.async_update_entry(
            entry, data={**entry.data, VEHICLES: profiles, "ev_vehicle_mode": True},
        )

    def _vehicle_selection_form(self, step_id: str) -> config_entries.ConfigFlowResult:
        """Offer named profiles without exposing their internal identifiers."""
        profiles = combined_entry_data(self._config_entry).get(VEHICLES, [])
        if not profiles:
            return self.async_abort(reason="no_vehicles")
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({vol.Required("vehicle_id"): SelectSelector(SelectSelectorConfig(
                options=[SelectOptionDict(value=p["id"], label=p["name"]) for p in profiles],
                mode=SelectSelectorMode.DROPDOWN,
            ))}),
        )

    async def _async_vehicle_form(
        self, user_input: dict[str, Any] | None, *, reconfigure: bool,
    ) -> config_entries.ConfigFlowResult:
        entry = self._config_entry
        profiles = combined_entry_data(entry).get(VEHICLES, [])
        current = next((p for p in profiles if p["id"] == self._vehicle_id), None) if reconfigure else None
        if reconfigure and current is None:
            return self.async_abort(reason="vehicle_not_found")
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = dict(user_input)
            advanced = user_input.pop("advanced", {})
            user_input[CONF_EV_SOC_PER_KWH] = advanced.get(
                CONF_EV_SOC_PER_KWH,
                user_input.get(CONF_EV_SOC_PER_KWH, (current or {}).get(
                    CONF_EV_SOC_PER_KWH, DEFAULT_OPTIONS[CONF_EV_SOC_PER_KWH],
                )),
            )
            name = str(user_input.get("name", "")).strip()
            if not name or name in {AUTO, MANUAL} or any(
                p["name"] == name and p != current for p in profiles
            ):
                errors["name"] = "vehicle_name_in_use"
            for key in (CONF_EV_SOC, CONF_EV_SMART_CHARGING_TARGET_SOC, PORT, HOME):
                entity_id = str(user_input.get(key, ""))
                state = self.hass.states.get(entity_id)
                allowed = {"sensor"} if key in {CONF_EV_SOC, CONF_EV_SMART_CHARGING_TARGET_SOC} else (
                    {"sensor", "binary_sensor"} if key == PORT
                    else {"sensor", "binary_sensor", "device_tracker", "person"}
                )
                if state is None or entity_id.split(".", 1)[0] not in allowed:
                    errors[key] = "entity_not_found"
            for key in (CONF_EV_SOC, PORT):
                if any(
                    p != current and p.get(key) == user_input.get(key)
                    for p in profiles
                ):
                    errors[key] = "vehicle_entity_in_use"
            try:
                cv.time(user_input.get(CONF_DEFAULT_READY_BY))
                for key in (CONF_EV_CHARGE_RATE_KW, CONF_EV_SOC_PER_KWH):
                    if key == CONF_EV_CHARGE_RATE_KW and key not in user_input:
                        continue
                    value = float(user_input.get(key, 0))
                    if not 0 < value <= (50 if key == CONF_EV_CHARGE_RATE_KW else 10):
                        raise ValueError
            except (vol.Invalid, ValueError, TypeError):
                errors["base"] = "invalid_vehicle_settings"
            if not combined_entry_data(entry).get(CONF_EV_CONNECTED):
                errors["base"] = "vehicle_requires_charger_connection"
            if not errors:
                profile = {**user_input, "name": name, "id": current["id"] if current else uuid4().hex}
                updated = [profile if p["id"] == profile["id"] else p for p in profiles]
                if current is None:
                    updated.append(profile)
                self._async_save_vehicle_profiles(updated)
                return self.async_create_entry(title="", data=dict(entry.options))
        defaults = dict(current) if current else {
            CONF_DEFAULT_READY_BY: "07:00",
            CONF_EV_SOC_PER_KWH: DEFAULT_OPTIONS[CONF_EV_SOC_PER_KWH],
        }
        suggested = dict(user_input if user_input is not None else defaults)
        calibration = suggested.pop(CONF_EV_SOC_PER_KWH, DEFAULT_OPTIONS[CONF_EV_SOC_PER_KWH])
        advanced_schema = self.add_suggested_values_to_schema(
            vol.Schema({vol.Optional(CONF_EV_SOC_PER_KWH): _option_selector(CONF_EV_SOC_PER_KWH)}),
            {CONF_EV_SOC_PER_KWH: calibration},
        )
        schema = vol.Schema({
            vol.Required("name"): TextSelector(),
            vol.Required(PORT): _entity_selector(["sensor", "binary_sensor"]),
            vol.Required(HOME): _entity_selector(["sensor", "binary_sensor", "device_tracker", "person"]),
            **_vehicle_settings_fields(shared=True),
            vol.Optional(CONF_EV_CHARGE_RATE_KW): _option_selector(CONF_EV_CHARGE_RATE_KW),
            vol.Optional("advanced"): section(advanced_schema, SectionConfig(collapsed=True)),
        })
        return self.async_show_form(
            step_id="vehicle" if reconfigure else "add_vehicle",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
        )

    def _settings_schema(self, *, advanced: bool = False) -> vol.Schema:
        """Build the normal or advanced view from the same setting definitions."""
        schema: dict[Any, Any] = {}
        for step_id, input_types in _SETTINGS_SECTION_INPUT_TYPES.items():
            nested_fields = {}
            current = {}
            for input_type in input_types:
                for marker, selector in _optional_settings_fields(PLANNER_SUBENTRY_SCHEMAS[input_type]).items():
                    field = marker.schema
                    if (field in _ADVANCED_FIELDS) != advanced or field in {
                        CONF_PV_FORECAST, CONF_PV_FORECAST_SECONDARY, CONF_HVAC_ZONE_MAPPINGS, CONF_HVAC_ZONE_CONTROL,
                    }:
                        continue
                    if field in _OPTION_VISIBILITY:
                        marker = Optional(field, visible=_OPTION_VISIBILITY[field])
                    nested_fields[marker] = selector
                    if field in self._data:
                        current[field] = self._data[field]
            if step_id == INPUT_STEP_ENERGY and not advanced:
                nested_fields[vol.Optional(PV_FORECAST_SOURCES)] = _entity_selector(
                    entity_filter=_sensor_filter(_FORECAST_SENSOR_UNITS), multiple=True,
                )
                current[PV_FORECAST_SOURCES] = [
                    self._data[key] for key in (CONF_PV_FORECAST, CONF_PV_FORECAST_SECONDARY) if self._data.get(key)
                ]
            option_fields = tuple(
                field for field in _SETTINGS_SECTION_OPTION_FIELDS[step_id]
                if (field in _ADVANCED_FIELDS) == advanced
                and (field not in _LEGACY_TUNING_FIELDS or self._options.get(field, DEFAULT_OPTIONS[field])
                     != DEFAULT_OPTIONS[field])
            )
            if step_id == INPUT_STEP_ENPHASE and advanced and not self._data.get(CONF_ENPHASE_PROFILE):
                continue
            if step_id == INPUT_STEP_EV and (limit := self._data.get("ev_power_limit_entity")):
                states = getattr(getattr(self, "hass", None), "states", None)
                state = states.get(limit) if states is not None else None
                if state is not None and state.attributes.get("unit_of_measurement") in {"W", "kW"}:
                    option_fields = tuple(field for field in option_fields if field not in {"ev_voltage", "ev_phases"})
            nested_fields.update(_options_section_schema(self._options, self._data, option_fields))
            nested = vol.Schema({
                marker: value for marker, value in nested_fields.items()
                if marker.schema not in {CONF_EV_SOC, CONF_EV_SMART_CHARGING_TARGET_SOC,
                                         CONF_EV_SOC_PER_KWH, CONF_DEFAULT_READY_BY}
            })
            if nested.schema:
                schema[vol.Required(step_id)] = section(
                    self.add_suggested_values_to_schema(nested, _form_suggested_values(current)),
                    SectionConfig(collapsed=True),
                )
        return vol.Schema(schema)

    def _async_save_entry_data(self, data: dict[str, Any]) -> None:
        """Persist central input settings with the completed options form."""
        latest = getattr(self._config_entry, "data", {})
        data = {**data, **{key: latest[key] for key in (VEHICLES, "ev_vehicle_mode") if key in latest}}
        self._data = {
            key: value
            for key, value in data.items()
            if key not in {CONF_BASELINE_LOAD_FORECAST, CONF_BASELINE_LOAD_OBSERVED}
        }
        hass = getattr(self, "hass", None)
        config_entries_manager = getattr(hass, "config_entries", None)
        async_update_entry = getattr(config_entries_manager, "async_update_entry", None)
        if callable(async_update_entry):
            if getattr(self._config_entry, "subentries", {}):
                async_migrate_subentries_to_entry_data(self.hass, self._config_entry)
            async_update_entry(self._config_entry, data=self._data)


def _profile_label(option: str) -> str:
    """Match standard Enphase role names to native Select options."""
    return option.casefold().replace("optimization", "optimisation").replace("_", " ").replace("-", " ")


def _vehicle_settings_fields(*, shared: bool = False) -> dict[Any, Any]:
    """Return the vehicle mappings and completion deadline for either charger mode."""
    marker = vol.Required if shared else vol.Optional
    return {
        marker(CONF_EV_SOC): _entity_selector(entity_filter=_sensor_filter(_PERCENT_SENSOR_UNITS)),
        marker(CONF_EV_SMART_CHARGING_TARGET_SOC): _entity_selector("sensor") if shared
        else _entity_selector(entity_filter=_EV_TARGET_SOC_FILTER),
        vol.Required(CONF_DEFAULT_READY_BY): TextSelector(),
    }


def _form_suggested_values(data: dict[str, Any]) -> dict[str, Any]:
    """Return values shaped for config forms."""
    values = dict(data)
    for key in _MULTI_ENTITY_KEYS:
        if key in values:
            values[key] = _entity_values(values[key])
    return values


def _optional_settings_fields(schema: vol.Schema) -> dict[Any, Any]:
    """Return input mappings as removable fields inside combined settings sections."""
    fields: dict[Any, Any] = {}
    for marker, validator in schema.schema.items():
        if isinstance(marker, vol.Required):
            marker = vol.Optional(marker.schema)
        fields[marker] = validator
    return fields


def _schema_field_names(schema: vol.Schema) -> set[str]:
    """Return field names declared by a Probatio form schema."""
    return {str(getattr(field, "schema", field)) for field in schema.schema}


def _normalize_ai_config(user_input: dict[str, Any]) -> dict[str, Any]:
    """Return stored AI config from the selected AI Task entity."""
    data = dict(user_input)
    task_entity = str(data.get(CONF_AI_TASK_ENTITY, "") or "").strip()
    data.pop("ai_agent_id", None)
    data.pop(CONF_AI_ADVISOR_SERVICE, None)
    if task_entity:
        data[CONF_AI_TASK_ENTITY] = task_entity
    else:
        data.pop(CONF_AI_TASK_ENTITY, None)
    return data


def _normalize_options_input(user_input: dict[str, Any]) -> dict[str, Any]:
    """Return persisted options from the policy form."""
    data = dict(user_input)
    data.pop(CONF_EV_MIN_SOC_PERCENT, None)
    data.pop(CONF_EV_MAX_SOC_PERCENT, None)
    data[CONF_PRIORITY_WEIGHTS] = ",".join(_priority_values_from_options(data))
    return data


def _validate_options(user_input: dict[str, Any]) -> dict[str, str]:
    """Validate policy options that selectors alone cannot prove."""
    errors: dict[str, str] = {}
    if user_input.get(CONF_DECISION_SOURCE, "deterministic") not in {"deterministic", "ai"}:
        errors[CONF_DECISION_SOURCE] = "invalid_decision_source"
    minimum = finite(user_input.get(CONF_AI_PLANNING_MIN_INTERVAL, 5))
    refresh = finite(user_input.get(CONF_AI_PLANNING_REFRESH_INTERVAL, 15))
    if (minimum is None or refresh is None or not minimum.is_integer() or not refresh.is_integer()
            or not 1 <= minimum <= 60 or not minimum <= refresh <= 120):
        errors[CONF_AI_PLANNING_REFRESH_INTERVAL] = "invalid_ai_planning_cadence"
    if user_input.get(CONF_HVAC_PRECONDITIONING_MODE, "automatic") not in {
        "automatic", "cooling_only", "heating_only",
    }:
        errors[CONF_HVAC_PRECONDITIONING_MODE] = "invalid_preconditioning_mode"
    if not _ready_by_valid(str(user_input[CONF_DEFAULT_READY_BY])):
        errors[CONF_DEFAULT_READY_BY] = "invalid_ready_by"
    earliest_start = str(user_input[CONF_EV_EARLIEST_START])
    if earliest_start.lower() != "none" and not _ready_by_valid(earliest_start):
        errors[CONF_EV_EARLIEST_START] = "invalid_ready_by"
    priority_order = user_input.get(CONF_PRIORITY_WEIGHTS, DEFAULT_OPTIONS[CONF_PRIORITY_WEIGHTS])
    priority_values = _priority_values_from_string(str(priority_order))
    if not _priority_weights_valid(priority_values):
        errors["base"] = "invalid_priority_weights"
    try:
        load_grace = float(user_input[CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES])
    except (KeyError, TypeError, ValueError):
        load_grace = -1
    if not 0 <= load_grace <= 1440:
        errors[CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES] = "invalid_load_outage_grace"
    recovery_age = finite(user_input.get(CONF_LOAD_RECOVERY_MAX_AGE_MINUTES, 15))
    if recovery_age is None or not 1 <= recovery_age <= 30:
        errors[CONF_LOAD_RECOVERY_MAX_AGE_MINUTES] = "invalid_load_recovery_age"
    lead = finite(user_input.get(CONF_HVAC_PRECONDITION_LEAD_MINUTES, 90))
    maximum = finite(user_input.get(CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES, 180))
    if (
        lead is None or maximum is None
        or not 0 <= lead <= HVAC_PRECONDITION_LEAD_LIMIT_MINUTES
        or not 0 <= maximum <= HVAC_PRECONDITION_LEAD_LIMIT_MINUTES
        or maximum < lead
    ):
        errors[CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES] = "invalid_precondition_lead"
    for key, default in EV_DEFAULTS.items():
        if isinstance(default, (int, float)) and key in user_input:
            value = finite(user_input[key])
            if value is None or value < 0:
                errors[key] = "invalid_ev_policy"
    if user_input.get("ev_charging_strategy", "legacy") not in {"legacy", "continuous", "split", "adaptive"}:
        errors["ev_charging_strategy"] = "invalid_ev_policy"
    if user_input.get("ev_price_policy", "hard_ceiling") not in {"hard_ceiling", "departure_priority"}:
        errors["ev_price_policy"] = "invalid_ev_policy"
    if (user_input.get("ev_price_policy") == "departure_priority" and user_input.get(CONF_EV_PRICE_LIMIT_ENABLED)
            and ((finite(user_input.get("ev_emergency_price")) or 0)
                 <= (finite(user_input.get(CONF_EV_MAX_IMPORT_PRICE)) or 0)
                 or (finite(user_input.get("ev_emergency_budget")) or 0) <= 0)):
        errors["ev_emergency_price"] = "invalid_ev_policy"
    return errors


def _validate_config(hass: HomeAssistant, user_input: dict[str, Any]) -> dict[str, str]:
    """Validate configured entities without calling device services."""
    errors: dict[str, str] = {}
    errors.update(validate_climate_config(user_input))
    scheduler_guard = bool(user_input.get(CONF_CLIMATE_CHANGE_FROM_SCHEDULER))
    scheduler_timer = bool(user_input.get(CONF_CLIMATE_SCHEDULER_GUARD_TIMER))
    if scheduler_guard != scheduler_timer:
        missing_key = (
            CONF_CLIMATE_SCHEDULER_GUARD_TIMER
            if scheduler_guard
            else CONF_CLIMATE_CHANGE_FROM_SCHEDULER
        )
        errors[missing_key] = "climate_scheduler_guard_pair_required"
    for observed_key, forecast_key in ((CONF_PV_OBSERVED, CONF_PV_FORECAST),):
        if user_input.get(observed_key) and user_input.get(observed_key) == user_input.get(forecast_key):
            errors[observed_key] = "observation_must_differ_from_forecast"
    if user_input.get(CONF_PV_FORECAST_SECONDARY) and user_input.get(CONF_PV_FORECAST_SECONDARY) == user_input.get(
        CONF_PV_FORECAST
    ):
        errors[CONF_PV_FORECAST_SECONDARY] = "forecast_sources_must_differ"
    if user_input.get(CONF_PV_OBSERVED) and user_input.get(CONF_PV_OBSERVED) == user_input.get(
        CONF_PV_FORECAST_SECONDARY
    ):
        errors[CONF_PV_OBSERVED] = "observation_must_differ_from_forecast"
    for key in (CONF_AI_ADVISOR_SERVICE,):
        value = user_input.get(key)
        if not value:
            continue
        service_error = _validate_service(hass, str(value))
        if service_error:
            errors[key] = service_error
    for key, expected_domains in _ENTITY_DOMAIN_RULES.items():
        if key in errors:
            continue
        for entity_id in _entity_values(user_input.get(key)):
            entity_error = _validate_entity(hass, entity_id, expected_domains)
            if entity_error:
                errors[key] = entity_error
                break
            unit_error = _validate_entity_unit(hass, entity_id, key)
            if unit_error:
                errors[key] = unit_error
                break
    entity = user_input.get(CONF_ENPHASE_EXPORT_LIMIT_ENTITY)
    if entity and CONF_ENPHASE_EXPORT_LIMIT_ENTITY not in errors:
        from .enphase_export_limit import target_identity

        if target_identity(hass, str(entity)) is None:
            errors[CONF_ENPHASE_EXPORT_LIMIT_ENTITY] = "invalid_export_limit_entity"
    return errors


def _validate_subentry_config(
    hass: HomeAssistant,
    entry: EnergyPlannerConfigEntry,
    user_input: dict[str, Any],
    *,
    subentry_type: str | None = None,
    options: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Validate one subentry, including cross-entry actuator ownership."""
    errors = _validate_config(hass, user_input)
    duplicate_errors = _duplicate_household_actuator_errors(
        hass,
        entry,
        user_input,
        subentry_type=subentry_type,
    )
    for key, error in duplicate_errors.items():
        errors.setdefault(key, error)
    if subentry_type == SUBENTRY_EV and not _ev_keep_on_control_compatible(
        user_input,
        {**DEFAULT_OPTIONS, **(dict(getattr(entry, "options", {})) if options is None else options)},
    ):
        errors.setdefault("base", "ev_keep_on_requires_persistent_control")
    if subentry_type == SUBENTRY_EV:
        vehicle_fields = (CONF_EV_SOC, CONF_EV_SMART_CHARGING_TARGET_SOC)
        required = [CONF_EV_CHARGING] if any(user_input.values()) else []
        if any(user_input.get(key) for key in vehicle_fields):
            required.extend(vehicle_fields)
        for key in required:
            if not user_input.get(key):
                errors.setdefault(key, "ev_planning_sensor_required")
    if subentry_type == SUBENTRY_EV and VEHICLES in combined_entry_data(entry):
        for required_key in (CONF_EV_CONNECTED, CONF_EV_CHARGING):
            if not user_input.get(required_key):
                errors.setdefault(required_key, "ev_planning_sensor_required")
    if user_input.get("ev_power_limit_entity"):
        capability = power_capability(hass.states.get(user_input["ev_power_limit_entity"]),
                                     {**DEFAULT_OPTIONS, **(options or dict(getattr(entry, "options", {})))})
        if capability is None or not user_input.get("ev_power_entity"):
            errors["ev_power_limit_entity"] = "invalid_ev_policy"
    return errors


def _duplicate_household_actuator_errors(
    hass: HomeAssistant,
    current_entry: EnergyPlannerConfigEntry,
    user_input: dict[str, Any],
    *,
    subentry_type: str | None = None,
) -> dict[str, str]:
    """Reject actuators assigned to more than one planner control."""
    from .enphase_export_limit import target_identity

    export_entity = user_input.get(CONF_ENPHASE_EXPORT_LIMIT_ENTITY)
    export_identity = target_identity(hass, str(export_entity)) if export_entity else None
    requested = {
        key: set(_entity_values(user_input.get(key)))
        for key in _ACTUATOR_KEYS
        if user_input.get(key)
    }
    errors: dict[str, str] = {}
    for key, requested_entities in requested.items():
        other_requested_entities = {
            entity_id
            for other_key, entity_ids in requested.items()
            if other_key != key
            for entity_id in entity_ids
        }
        if requested_entities.intersection(other_requested_entities):
            errors[key] = "household_actuator_in_use"

    config_entries = getattr(hass, "config_entries", None)
    async_entries = getattr(config_entries, "async_entries", None)
    if not callable(async_entries):
        return errors
    current_entry_id = str(getattr(current_entry, "entry_id", ""))
    current_subentry_keys = (
        _SUBENTRY_ACTUATOR_KEYS.get(subentry_type, frozenset())
        if subentry_type is not None
        else frozenset(key for key in _ACTUATOR_KEYS if key in user_input)
    )
    for other_entry in async_entries(DOMAIN):
        is_current_entry = other_entry is current_entry or (
            current_entry_id
            and str(getattr(other_entry, "entry_id", "")) == current_entry_id
        )
        other_data = combined_entry_data(other_entry)
        other_actuator_entities = {
            entity_id
            for other_key in _ACTUATOR_KEYS
            if not (is_current_entry and other_key in current_subentry_keys)
            for entity_id in _entity_values(other_data.get(other_key))
        }
        for key, requested_entities in requested.items():
            if requested_entities.intersection(other_actuator_entities):
                errors[key] = "household_actuator_in_use"
        if export_identity and not (is_current_entry and CONF_ENPHASE_EXPORT_LIMIT_ENTITY in current_subentry_keys):
            other_export = other_data.get(CONF_ENPHASE_EXPORT_LIMIT_ENTITY)
            other_identity = target_identity(hass, str(other_export)) if other_export else None
            if other_identity and all(
                export_identity[key] == other_identity[key] for key in ("config_entry_id", "unique_id")
            ):
                errors[CONF_ENPHASE_EXPORT_LIMIT_ENTITY] = "household_actuator_in_use"
    return errors


def _ev_keep_on_control_compatible(
    entry_data: dict[str, Any],
    options: dict[str, Any],
) -> bool:
    """Return whether keep-on has an authoritative persistent charger control."""
    if options.get(CONF_EV_KEEP_CHARGER_ON) is not True:
        return True
    entity_id = entry_data.get(CONF_EV_CHARGER) or entry_data.get(CONF_EV_SMART_CHARGING)
    return bool(
        entity_id
        and str(entity_id).split(".", 1)[0] in {"switch", "input_boolean"}
    )


def _zone_only_preconditioning_compatible(
    entry_data: dict[str, Any],
    options: dict[str, Any],
) -> bool:
    """Return whether zone-only targeting has at least one target thermostat."""
    if options.get(CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY) is not True:
        return True
    return any(
        entity_id.split(".", 1)[0] == "climate"
        for entity_id in _entity_values(entry_data.get(CONF_CLIMATE_ZONES))
    )


_ENTITY_DOMAIN_RULES = {
    CONF_HVAC_ARRIVAL: {"input_datetime", "sensor"},
    CONF_HVAC_HUMIDITY: {"sensor"},
    CONF_HVAC_IRRADIANCE: {"sensor"},
    CONF_HVAC_IRRADIANCE_FORECAST: {"sensor"},
    "ev_power_entity": {"sensor"},
    "ev_energy_entity": {"sensor"},
    "ev_power_limit_entity": {"number"},
    CONF_AMBER_IMPORT_PRICE: {"sensor"},
    CONF_AMBER_EXPORT_PRICE: {"sensor"},
    CONF_PV_FORECAST: {"sensor"},
    CONF_PV_FORECAST_SECONDARY: {"sensor"},
    CONF_HOUSEHOLD_LOAD: {"sensor"},
    CONF_CARBON_INTENSITY_FORECAST: {"sensor"},
    CONF_PV_OBSERVED: {"sensor"},
    CONF_BATTERY_SOC: {"sensor"},
    CONF_ENPHASE_PROFILE: {"select", "input_select"},
    CONF_ENPHASE_EXPORT_LIMIT_ENTITY: {"select", "sensor"},
    CONF_DAIKIN_CLIMATE: {"climate"},
    CONF_DAIKIN_POWER: {"sensor"},
    CONF_CLIMATE_AUTOMATIONS: {"automation"},
    CONF_CLIMATE_ZONES: {"switch", "input_boolean", "climate"},
    CONF_CLIMATE_CHANGE_FROM_SCHEDULER: {"input_boolean"},
    CONF_CLIMATE_SCHEDULER_GUARD_TIMER: {"timer"},
    CONF_CLIMATE_MANUAL_OVERRIDE: {"input_boolean"},
    CONF_CLIMATE_TARGET_LOW: {"input_number"},
    CONF_CLIMATE_TARGET_HIGH: {"input_number"},
    CONF_PERSON_ENTITIES: {"person"},
    CONF_EV_SOC: {"sensor"},
    CONF_EV_CHARGING: {"binary_sensor", "sensor", "switch"},
    CONF_EV_CONNECTED: {"binary_sensor", "sensor"},
    CONF_EV_CHARGER: {"switch", "input_boolean"},
    CONF_EV_SMART_CHARGING: {"switch", "input_boolean"},
    CONF_EV_SMART_CHARGING_TARGET_SOC: {"number", "input_number", "sensor", "select", "input_select"},
    CONF_EV_SMART_CHARGING_READY_BY: {"time", "input_datetime", "input_text", "select", "input_select"},
    CONF_AI_TASK_ENTITY: {"ai_task"},
    CONF_WEATHER: {"weather"},
}


def _validate_service(hass: HomeAssistant, service_name: str) -> str | None:
    if "." not in service_name:
        return "invalid_service_name"
    domain, service = service_name.split(".", 1)
    if not domain or not service:
        return "invalid_service_name"
    has_service = getattr(hass.services, "has_service", None)
    if callable(has_service) and not has_service(domain, service):
        return "service_not_found"
    return None


def _validate_entity(hass: HomeAssistant, entity_id: str, expected_domains: set[str]) -> str | None:
    try:
        cv.entity_id(entity_id)
    except Invalid:
        return "invalid_entity_id"
    domain = entity_id.split(".", 1)[0]
    if domain not in expected_domains:
        return "invalid_entity_domain"
    if hass.states.get(entity_id) is None:
        return "entity_not_found"
    return None


def _validate_entity_unit(hass: HomeAssistant, entity_id: str, config_key: str) -> str | None:
    expected_units = _ENTITY_UNIT_RULES.get(config_key)
    if not expected_units:
        return None
    state = hass.states.get(entity_id)
    attributes = getattr(state, "attributes", {}) or {}
    unit = attributes.get("unit_of_measurement") or attributes.get("unit")
    if unit is None:
        return None
    if _normalize_unit(str(unit)) not in expected_units:
        return "invalid_unit"
    return None


def _normalize_unit(unit: str) -> str:
    return unit.strip().lower().replace(" ", "").replace("₂", "2").replace("aud", "$").replace("a$", "$")


def _entity_values(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _ready_by_valid(value: str) -> bool:
    parts = value.strip().split(":")
    if len(parts) not in {2, 3}:
        return False
    try:
        hour = int(parts[0])
        minute = int(parts[1])
        second = int(parts[2]) if len(parts) == 3 else 0
    except ValueError:
        return False
    return 0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59


def _priority_values_from_options(options: dict[str, Any]) -> list[str]:
    """Return a complete priority order from persisted options."""
    values = _priority_values_from_string(
        str(options.get(CONF_PRIORITY_WEIGHTS, DEFAULT_OPTIONS[CONF_PRIORITY_WEIGHTS]))
    )
    return [*values, *[value for value in _PRIORITY_OBJECTIVES if value not in values]]


def _priority_values_from_string(value: str) -> list[str]:
    """Return unique supported priorities from a comma-separated value."""
    values: list[str] = []
    for item in value.split(","):
        text = item.strip()
        if text in _ALLOWED_PRIORITY_WEIGHTS and text not in values:
            values.append(text)
    return values


def _priority_weights_valid(values: list[str]) -> bool:
    return (
        len(values) == len(_PRIORITY_OBJECTIVES)
        and len(values) == len(set(values))
        and all(item in _ALLOWED_PRIORITY_WEIGHTS for item in values)
    )


_PRICE_UNITS = {"$/kwh", "c/kwh", "¢/kwh", "cent/kwh", "cents/kwh"}
_POWER_UNITS = {"w", "kw", "mw", "watt", "watts", "kilowatt", "kilowatts"}
_ENERGY_UNITS = {
    "wh",
    "kwh",
    "mwh",
    "watt-hour",
    "watthour",
    "watt-hours",
    "watthours",
    "kilowatt-hour",
    "kilowatthour",
    "kilowatt-hours",
    "kilowatthours",
    "megawatt-hour",
    "megawatthour",
    "megawatt-hours",
    "megawatthours",
}
_PERCENT_UNITS = {"%", "percent", "percentage"}
_CARBON_INTENSITY_UNITS = {"gco2/kwh", "kgco2/kwh"}

_ENTITY_UNIT_RULES = {
    "ev_power_entity": {"w", "kw"},
    "ev_energy_entity": {"wh", "kwh"},
    "ev_power_limit_entity": {"a", "w", "kw"},
    CONF_AMBER_IMPORT_PRICE: _PRICE_UNITS,
    CONF_AMBER_EXPORT_PRICE: _PRICE_UNITS,
    CONF_PV_FORECAST: _POWER_UNITS | _ENERGY_UNITS,
    CONF_PV_FORECAST_SECONDARY: _POWER_UNITS | _ENERGY_UNITS,
    CONF_HOUSEHOLD_LOAD: _POWER_UNITS,
    CONF_CARBON_INTENSITY_FORECAST: _CARBON_INTENSITY_UNITS,
    CONF_PV_OBSERVED: _POWER_UNITS,
    CONF_BATTERY_SOC: _PERCENT_UNITS,
    CONF_DAIKIN_POWER: _POWER_UNITS,
    CONF_EV_SOC: _PERCENT_UNITS,
}
