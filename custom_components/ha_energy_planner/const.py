"""Constants for Energy Planner."""

from __future__ import annotations

from .ev_policy import EV_DEFAULTS

STARTUP_WARMUP_SECONDS = 30 * 60
DAIKIN_ZONE_TARGET_DELTA_C = 2
HVAC_ZONE_DIRECT_SETTLE_SECONDS = 120
HVAC_ZONE_SETTLE_SECONDS = 150
HVAC_ZONE_SETTLE_MAX_SECONDS = 180
HVAC_PRECONDITION_LEAD_LIMIT_MINUTES = 360
HVAC_DRY_ZONE_TARGETS_ABSENT = "climate_zone_targets_absent_in_dry_mode"
HVAC_DRY_TAKEOVER_SUMMARY = "HVAC takeover paused while Daikin is in Dry mode"
HVAC_PENDING_AUTOMATION_OFF = "pending_automation_off"
HVAC_DRY_RELEASE_DURING_OFF_START = "dry_release_during_off_start"
HVAC_ROLLBACK_TARGET_FAULTS = frozenset({
    "main_climate_target_unavailable",
    "climate_zone_target_unavailable",
})
HVAC_CAPABILITY_ISSUES = HVAC_ROLLBACK_TARGET_FAULTS | {
    HVAC_DRY_ZONE_TARGETS_ABSENT,
    "daikin_climate_not_configured",
    "daikin_climate_unavailable",
    "climate_automation_unavailable",
    "climate_zone_unavailable",
    "climate_manual_override_unavailable",
    "climate_scheduler_guard_incomplete",
    "climate_scheduler_guard_unavailable",
}

DOMAIN = "ha_energy_planner"
INTEGRATION_NAME = "Energy Planner"
LEGACY_INTEGRATION_NAME = f"HA {INTEGRATION_NAME}"
CONF_INSTANCE_NAME = "instance_name"

PLATFORMS = ["sensor", "binary_sensor", "switch", "button", "calendar", "select"]

CONF_AMBER_IMPORT_PRICE = "amber_import_price_entity"
CONF_AMBER_EXPORT_PRICE = "amber_export_price_entity"
CONF_PV_FORECAST = "pv_forecast_entity"
CONF_PV_FORECAST_SECONDARY = "pv_forecast_secondary_entity"
# Legacy load keys are read only by entry migration. Runtime planning uses the
# measured whole-home sensor and the built-in Recorder-backed model.
CONF_BASELINE_LOAD_FORECAST = "baseline_load_forecast_entity"
CONF_CARBON_INTENSITY_FORECAST = "carbon_intensity_forecast_entity"
CONF_BATTERY_NET_POWER = "battery_net_power_entity"
CONF_GRID_NET_POWER = "grid_net_power_entity"
CONF_PV_OBSERVED = "pv_observed_entity"
CONF_BASELINE_LOAD_OBSERVED = "baseline_load_observed_entity"
CONF_HOUSEHOLD_LOAD = "household_load_entity"
PERCENT_SENSOR_UNITS = ("%", "percent", "percentage")
CONF_BATTERY_SOC = "battery_soc_entity"
CONF_ENPHASE_EXPORT_LIMIT_ENTITY = "enphase_export_limit_entity"
CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED = "enphase_export_limit_control_enabled"
CONF_MAX_DAILY_EXPORT_LIMIT_ACTIONS = "max_daily_export_limit_actions"
CONF_ENPHASE_PROFILE = "enphase_profile_entity"
CONF_ENPHASE_PROFILE_CONTROL_SERVICE = "enphase_profile_control_service"
CONF_ENPHASE_AI_PROFILE = "enphase_ai_profile"
CONF_ENPHASE_ARBITRAGE_PROFILE = "enphase_arbitrage_profile"
CONF_ENPHASE_SELF_CONSUMPTION_PROFILE = "enphase_self_consumption_profile"
CONF_ENPHASE_FULL_BACKUP_PROFILE = "enphase_full_backup_profile"
CONF_DAIKIN_CLIMATE = "daikin_climate_entity"
CONF_DAIKIN_POWER = "daikin_power_entity"
CONF_CLIMATE_AUTOMATIONS = "climate_automation_entities"
CONF_CLIMATE_ZONES = "climate_zone_entities"
CONF_CLIMATE_CHANGE_FROM_SCHEDULER = "climate_change_from_scheduler_entity"
CONF_CLIMATE_SCHEDULER_GUARD_TIMER = "climate_scheduler_guard_timer_entity"
CONF_CLIMATE_MANUAL_OVERRIDE = "climate_manual_override_entity"
CONF_CLIMATE_TARGET_LOW = "climate_target_low_entity"
CONF_CLIMATE_TARGET_HIGH = "climate_target_high_entity"
CONF_PERSON_ENTITIES = "person_entities"
CONF_EV_SOC = "ev_soc_entity"
CONF_EV_CHARGING = "ev_charging_entity"
CONF_EV_CONNECTED = "ev_connected_entity"
CONF_EV_KEEP_CHARGER_ON = "ev_keep_charger_on"
# One stateful charger control; the legacy single-control alias remains readable.
# Separate start/stop constants identify retired mappings for upgrade cleanup.
CONF_EV_CHARGER = "ev_charger_entity"
CONF_EV_CHARGER_START = "ev_charger_start_entity"
CONF_EV_CHARGER_STOP = "ev_charger_stop_entity"
CONF_EV_SMART_CHARGING = "ev_smart_charging_entity"
CONF_EV_SMART_CHARGING_START = "ev_smart_charging_start_entity"
CONF_EV_SMART_CHARGING_STOP = "ev_smart_charging_stop_entity"
CONF_EV_SMART_CHARGING_TARGET_SOC = "ev_smart_charging_target_soc_entity"
CONF_EV_SMART_CHARGING_READY_BY = "ev_smart_charging_ready_by_entity"
CONF_AI_ADVISOR_SERVICE = "ai_advisor_service"
CONF_AI_TASK_ENTITY = "ai_task_entity"
CONF_WEATHER = "weather_entity"

DEFAULT_ENPHASE_AI_PROFILE = "AI Optimisation"
DEFAULT_ENPHASE_SELF_CONSUMPTION_PROFILE = "Self-Consumption"
DEFAULT_ENPHASE_FULL_BACKUP_PROFILE = "Full Backup"
ENPHASE_PROFILE_DEFAULTS = {
    CONF_ENPHASE_AI_PROFILE: DEFAULT_ENPHASE_AI_PROFILE,
    CONF_ENPHASE_SELF_CONSUMPTION_PROFILE: DEFAULT_ENPHASE_SELF_CONSUMPTION_PROFILE,
    CONF_ENPHASE_FULL_BACKUP_PROFILE: DEFAULT_ENPHASE_FULL_BACKUP_PROFILE,
}

CONF_PLANNING_HORIZON_HOURS = "planning_horizon_hours"
BATTERY_TRADING_MINUTES = 5
CONF_UPDATE_INTERVAL_MINUTES = "update_interval_minutes"
CONF_PLANNING_INTERVAL_MINUTES = "planning_interval_minutes"
CONF_DEFAULT_READY_BY = "default_ready_by"
CONF_BATTERY_MIN_SOC_PERCENT = "battery_min_soc_percent"
CONF_BATTERY_USABLE_CAPACITY_KWH = "battery_usable_capacity_kwh"
CONF_BATTERY_ROUND_TRIP_EFFICIENCY_PERCENT = "battery_round_trip_efficiency_percent"
CONF_BATTERY_MAX_CHARGE_KW = "battery_max_charge_kw"
BATTERY_DISPATCH_TERMINAL = ("completed", "cancelled", "failed", "superseded")
CONF_ENPHASE_BATTERY_IMPORT_CONTROL_ENABLED = "enphase_battery_import_control_enabled"
CONF_BATTERY_CHARGE = "battery_charge_enabled"
CONF_BATTERY_PRESERVE = "battery_preserve_enabled"
CONF_GRID_HEADROOM = "grid_import_headroom_percent"
CONF_BATTERY_DISCHARGE = "battery_discharge_enabled"
CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED = "enphase_battery_export_control_enabled"
CONF_BATTERY_WEAR_COST = "battery_wear_cost"
CONF_BATTERY_MAX_DISCHARGE_KW = "battery_max_discharge_kw"
# Retained only so config-entry migration can discard the legacy SOC options.
CONF_EV_MIN_SOC_PERCENT = "ev_min_soc_percent"
CONF_EV_MAX_SOC_PERCENT = "ev_max_soc_percent"
# Legacy option removed in config-entry version 4. Keep the key for migration only.
CONF_EV_FALLBACK_TARGET_SOC_PERCENT = "ev_fallback_target_soc_percent"
CONF_EV_CHARGE_RATE_KW = "ev_charge_rate_kw"
CONF_DEDICATED_EV_CHARGE_RATE_KW = "dedicated_ev_charge_rate_kw"
CONF_EV_SOC_PER_KWH = "ev_soc_per_kwh"
CONF_EV_CONTINUOUS_CHARGING = "ev_continuous_charging"
CONF_EV_DAYLIGHT_LOWEST_COST_CHARGING_ENABLED = "ev_daylight_lowest_cost_charging_enabled"
CONF_EV_EARLIEST_START = "ev_earliest_start"
CONF_EV_PRICE_LIMIT_ENABLED = "ev_price_limit_enabled"
CONF_EV_MAX_IMPORT_PRICE = "ev_max_import_price"
CONF_EV_LOW_PRICE_CHARGING_ENABLED = "ev_low_price_charging_enabled"
CONF_EV_LOW_PRICE_THRESHOLD = "ev_low_price_threshold"
CONF_EV_CONFIRMATION_TIMEOUT_SECONDS = "ev_confirmation_timeout_seconds"
CONF_EV_CONFIRMATION_RETRIES = "ev_confirmation_retries"
CONF_GRID_IMPORT_LIMIT_KW = "grid_import_limit_kw"
CONF_GRID_EXPORT_LIMIT_KW = "grid_export_limit_kw"
CONF_OCCUPIED_TEMP_TOLERANCE_PERCENT = "occupied_temperature_tolerance_percent"
CONF_HVAC_SUPPRESSION_MIN_PRICE_DELTA = "hvac_suppression_min_price_delta"
CONF_HVAC_THERMAL_LEARNING_ENABLED = "hvac_thermal_learning_enabled"
CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES = "hvac_precondition_max_lead_minutes"
CONF_HVAC_PRECONDITION_LEAD_MINUTES = "hvac_precondition_lead_minutes"
DETERMINISTIC_HVAC_TIMING_OPTIONS = frozenset({
    CONF_HVAC_PRECONDITION_LEAD_MINUTES, CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES, CONF_HVAC_THERMAL_LEARNING_ENABLED,
})
CONF_PRECONDITION_RESUME_LEAD_MINUTES = "precondition_resume_lead_minutes"
CONF_HVAC_PRECONDITION_MIN_PRICE_DELTA = "hvac_precondition_min_price_delta"
CONF_HVAC_SAFE_OFF_START = "hvac_safe_off_start"
CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY = "hvac_precondition_configured_zones_only"
CONF_HVAC_PRECONDITION_WHILE_AWAY = "hvac_precondition_while_away"
CONF_HVAC_POLICY = "hvac_decision_policy"
CONF_HVAC_PRECONDITIONING_MODE = "hvac_preconditioning_mode"
CONF_HVAC_MIN_SAVING = "hvac_minimum_saving"
CONF_HVAC_OBSERVATION_CADENCE = "hvac_observation_cadence"
CONF_HVAC_ARRIVAL = "hvac_arrival_entity"
CONF_HVAC_HUMIDITY = "hvac_humidity_entity"
CONF_HVAC_MAX_HUMIDITY = "hvac_maximum_humidity"
CONF_HVAC_IRRADIANCE = "hvac_irradiance_entity"
CONF_HVAC_IRRADIANCE_FORECAST = "hvac_irradiance_forecast_entity"
CONF_HVAC_ZONE_MAPPINGS = "hvac_zone_mappings"
CONF_HVAC_ZONE_CONTROL = "hvac_zone_control"
CONF_HVAC_COP_TABLE = "hvac_cop_table"
CONF_HVAC_MIN_CYCLE_MINUTES = "hvac_min_cycle_minutes"
CONF_MANUAL_HVAC_OVERRIDE_MINUTES = "manual_hvac_override_minutes"
CONF_ENPHASE_PROFILE_MIN_HOLD_MINUTES = "enphase_profile_min_hold_minutes"
CONF_PLANNER_ENABLED = "planner_enabled"
CONF_DRY_RUN = "dry_run"
CONF_AI_ENABLED = "ai_enabled"
CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED = "plan_fallback_notifications_enabled"
CONF_EV_CONTROL_ENABLED = "ev_control_enabled"
CONF_CLIMATE_CONTROL_ENABLED = "climate_control_enabled"
CONF_ENPHASE_CONTROL_ENABLED = "enphase_control_enabled"
CONF_AI_TIMEOUT_SECONDS = "ai_timeout_seconds"
CONF_DECISION_SOURCE = "decision_source"
CONF_AI_PLANNING_PROVIDER = "ai_planning_provider"
CONF_AI_PLANNING_PROVIDER_INHERITED = "ai_planning_provider_inherited"
AI_INTERVAL_MIN_MINUTES = 1
AI_INTERVAL_MAX_MINUTES = 240
CONF_AI_PLANNING_MIN_INTERVAL = "ai_planning_min_interval"
CONF_AI_PLANNING_REFRESH_INTERVAL = "ai_planning_refresh_interval"
AI_END = "ai_end_at"
AI_ESTIMATED_PRECONDITIONING = "estimated_preconditioning"
AI_WINDOW = "ai_schedule_window"
AI_CONTINUATION = "ai_continue_from_end_at"
AI_PLANNING_OPTIONS = frozenset({
    CONF_DECISION_SOURCE, CONF_AI_PLANNING_PROVIDER, CONF_AI_PLANNING_PROVIDER_INHERITED,
    CONF_AI_PLANNING_MIN_INTERVAL, CONF_AI_PLANNING_REFRESH_INTERVAL,
})
CONF_PRICE_FRESHNESS_MINUTES = "price_freshness_minutes"
CONF_FORECAST_FRESHNESS_MINUTES = "forecast_freshness_minutes"
CONF_LOAD_RECOVERY_MAX_AGE_MINUTES = "load_recovery_max_age_minutes"
CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES = "household_load_outage_grace_minutes"
CONF_MATERIAL_CHANGE_THRESHOLD_PERCENT = "material_change_threshold_percent"
CONF_ENPHASE_MIN_SAVINGS = "enphase_minimum_savings"
CONF_COMMAND_RATE_LIMIT_SECONDS = "command_rate_limit_seconds"
CONF_MAX_DAILY_EV_ACTIONS = "max_daily_ev_actions"
CONF_MAX_DAILY_CLIMATE_ACTIONS = "max_daily_climate_actions"
CONF_MAX_DAILY_ENPHASE_ACTIONS = "max_daily_enphase_actions"
CONF_PRIORITY_WEIGHTS = "priority_weights"
CONF_MIN_TARIFF_CONFIDENCE = "minimum_tariff_confidence"
CONF_MIN_SOLAR_CONFIDENCE = "minimum_solar_confidence"
CONF_MIN_LOAD_CONFIDENCE = "minimum_load_confidence"
CONF_MIN_CLIMATE_CONFIDENCE = "minimum_climate_confidence"
CONF_MIN_EV_CONFIDENCE = "minimum_ev_confidence"
CONF_MIN_ENPHASE_CONFIDENCE = "minimum_enphase_confidence"
CONF_BYPASS_SAFETY_GATES = "bypass_safety_gates"

DEFAULT_OPTIONS = {
    CONF_PLANNING_HORIZON_HOURS: 24,
    CONF_ENPHASE_BATTERY_IMPORT_CONTROL_ENABLED: False,
    CONF_BATTERY_CHARGE: False,
    CONF_BATTERY_PRESERVE: False,
    CONF_GRID_HEADROOM: 10.0,
    CONF_PLANNING_INTERVAL_MINUTES: 5,
    CONF_UPDATE_INTERVAL_MINUTES: 0,
    CONF_DEFAULT_READY_BY: "07:00",
    CONF_BATTERY_MIN_SOC_PERCENT: 10.0,
    CONF_BATTERY_USABLE_CAPACITY_KWH: 10.0,
    CONF_BATTERY_ROUND_TRIP_EFFICIENCY_PERCENT: 90.0,
    CONF_BATTERY_MAX_CHARGE_KW: 5.0,
    CONF_BATTERY_DISCHARGE: False,
    CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED: False,
    CONF_BATTERY_WEAR_COST: 0.05,
    CONF_BATTERY_MAX_DISCHARGE_KW: 5.0,
    CONF_EV_CHARGE_RATE_KW: 7.0,
    # Approximately a 50 kWh usable EV battery. The previous 5%/kWh default
    # materially underestimated charging time for typical battery EVs.
    CONF_EV_SOC_PER_KWH: 2.0,
    CONF_EV_CONTINUOUS_CHARGING: True,
    CONF_EV_DAYLIGHT_LOWEST_COST_CHARGING_ENABLED: False,
    CONF_EV_EARLIEST_START: "None",
    CONF_EV_PRICE_LIMIT_ENABLED: False,
    CONF_EV_MAX_IMPORT_PRICE: 1.0,
    CONF_EV_LOW_PRICE_CHARGING_ENABLED: False,
    CONF_EV_LOW_PRICE_THRESHOLD: 0.0,
    CONF_EV_KEEP_CHARGER_ON: False,
    CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: 30,
    CONF_EV_CONFIRMATION_RETRIES: 1,
    CONF_GRID_IMPORT_LIMIT_KW: 10.0,
    CONF_GRID_EXPORT_LIMIT_KW: 10.0,
    CONF_OCCUPIED_TEMP_TOLERANCE_PERCENT: 10.0,
    CONF_HVAC_SUPPRESSION_MIN_PRICE_DELTA: 0.20,
    CONF_HVAC_PRECONDITION_LEAD_MINUTES: 90,
    CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES: 180,
    CONF_HVAC_THERMAL_LEARNING_ENABLED: True,
    CONF_HVAC_PRECONDITION_MIN_PRICE_DELTA: 0.20,
    CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: False,
    CONF_HVAC_SAFE_OFF_START: False,
    CONF_HVAC_PRECONDITION_WHILE_AWAY: False,
    CONF_HVAC_POLICY: "automatic",
    CONF_HVAC_PRECONDITIONING_MODE: "automatic",
    CONF_HVAC_MIN_SAVING: 0.25,
    CONF_HVAC_OBSERVATION_CADENCE: 10,
    CONF_HVAC_MIN_CYCLE_MINUTES: 20,
    CONF_MANUAL_HVAC_OVERRIDE_MINUTES: 60,
    CONF_ENPHASE_PROFILE_MIN_HOLD_MINUTES: 30,
    CONF_PLANNER_ENABLED: False,
    CONF_DRY_RUN: True,
    CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED: True,
    CONF_EV_CONTROL_ENABLED: False,
    CONF_CLIMATE_CONTROL_ENABLED: False,
    CONF_ENPHASE_CONTROL_ENABLED: False,
    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED: False,
    CONF_MAX_DAILY_EXPORT_LIMIT_ACTIONS: 0,
    CONF_AI_TIMEOUT_SECONDS: 20,
    CONF_DECISION_SOURCE: "deterministic",
    CONF_AI_PLANNING_PROVIDER: "",
    CONF_AI_PLANNING_REFRESH_INTERVAL: 15,
    CONF_PRICE_FRESHNESS_MINUTES: 30,
    CONF_FORECAST_FRESHNESS_MINUTES: 120,
    CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES: 360,
    CONF_LOAD_RECOVERY_MAX_AGE_MINUTES: 15,
    CONF_MATERIAL_CHANGE_THRESHOLD_PERCENT: 5.0,
    CONF_ENPHASE_MIN_SAVINGS: 0.25,
    CONF_COMMAND_RATE_LIMIT_SECONDS: 60,
    CONF_MAX_DAILY_EV_ACTIONS: 10,
    CONF_MAX_DAILY_CLIMATE_ACTIONS: 12,
    CONF_MAX_DAILY_ENPHASE_ACTIONS: 6,
    CONF_PRIORITY_WEIGHTS: "cost,comfort,ev_readiness,battery_reserve,solar_self_consumption,carbon",
    CONF_MIN_TARIFF_CONFIDENCE: 50.0,
    CONF_MIN_SOLAR_CONFIDENCE: 50.0,
    CONF_MIN_LOAD_CONFIDENCE: 50.0,
    CONF_MIN_CLIMATE_CONFIDENCE: 50.0,
    CONF_MIN_EV_CONFIDENCE: 50.0,
    CONF_MIN_ENPHASE_CONFIDENCE: 50.0,
}

DEBOUNCE_SECONDS = 20
MIN_NON_MANUAL_REFRESH_INTERVAL_SECONDS = 60
AI_ADVICE_MIN_INTERVAL_SECONDS = 300

STORE_VERSION = 1
STORE_KEY = f"{DOMAIN}_state"

SERVICE_REPLAN = "replan"
SERVICE_RESTORE_SAFE_STATE = "restore_safe_state"
SERVICE_SET_EV_READY_BY = "set_ev_ready_by"
SERVICE_SET_MANUAL_HVAC_OVERRIDE = "set_manual_hvac_override"
SERVICE_EXPORT_DIAGNOSTICS = "export_diagnostics"
SERVICE_EXPORT_SUPPORT_BUNDLE = "export_support_bundle"
SERVICE_RUN_PREFLIGHT = "run_preflight"
SERVICE_ARM_PRODUCTION_CONTROL = "arm_production_control"
SERVICE_DISARM_PRODUCTION_CONTROL = "disarm_production_control"
SERVICE_PAUSE_CONTROL = "pause_control"
SERVICE_RESUME_CONTROL = "resume_control"

ATTR_REASON = "reason"
ATTR_READY_BY = "ready_by"
ATTR_DURATION_MINUTES = "duration_minutes"
ATTR_ASSET = "asset"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"

STATE_UNKNOWN_VALUES = {"unknown", "unavailable", None}
EV_RESERVATION_RETAIN_WHEN_UNLOADED = "retain_when_unloaded"
EV_RESERVATION_HANDOFF_PENDING = "handoff_persistence_pending"
EV_SIGNAL_CLOCK_HANDOFFS = "ev_signal_clock_handoffs"
EV_RESERVATION_EXTERNAL_BASELINE = "external_baseline"
EV_RESERVATION_EXTERNAL_POWER_OPTIONS = "external_power_options"
EV_RESERVATION_EXTERNAL_TOPOLOGY = "external_topology"

# Optional EV policies preserve legacy booleans and hard ceilings on upgrade.

DEFAULT_OPTIONS.update(EV_DEFAULTS)

CONF_HVAC_POWER_SOURCE_TYPE = "hvac_power_source_type"
