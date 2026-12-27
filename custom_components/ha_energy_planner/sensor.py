"""Sensor platform for Energy Planner."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from math import isfinite
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import MATCH_ALL, EntityCategory, UnitOfPower, UnitOfTemperature, UnitOfTime
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import battery_policy, battery_runtime
from .ai_advisor import ai_rejection_detail, ai_target_detail
from .climate_inputs import climate_storage_value
from .const import (
    CONF_AI_TASK_ENTITY,
    CONF_CLIMATE_AUTOMATIONS,
    CONF_CLIMATE_CONTROL_ENABLED,
    CONF_CLIMATE_ZONES,
    CONF_DAIKIN_CLIMATE,
    CONF_ENPHASE_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_ENTITY,
    CONF_ENPHASE_PROFILE,
    CONF_EV_CHARGER,
    CONF_EV_CHARGING,
    CONF_EV_CONNECTED,
    CONF_EV_CONTROL_ENABLED,
    CONF_EV_SMART_CHARGING,
    CONF_EV_SOC,
    CONF_WEATHER,
)
from .coordinator import (
    STARTUP_AUTO_RECOVERY_ACTIVE_STATUSES,
    EnergyPlannerCoordinator,
    _ai_recommendation_fingerprint,
    _material_plan_fingerprint,
)
from .diagnostics import climate_diagnostics
from .discovery import CapabilityDiscovery
from .entity import PlannerStatusEntity, recorder_safe_attributes
from .entry_data import combined_entry_data
from .hvac_control import has_hvac_ownership
from .load_forecast import MIN_UPPER_COVERAGE
from .models import ActionAsset, EnergyPlan, InputHealth, PlanAction, to_jsonable
from .plan_presentation import (
    action_label,
    action_load_forecast_attrs,
    asset_name,
    bounded_json,
    built_in_load_forecast_attrs,
    decision_data_quality_attrs,
    decision_source_attrs,
    display_state,
    export_limit_status,
    latest_forecast_snapshot,
    plain_action,
    plain_reason,
    planning_status,
)
from .recovery_presentation import recovery_details
from .safety import (
    parse_production_state,
    strict_bool,
)
from .storage import audit_records
from .type_defs import EnergyPlannerConfigEntry
from .vehicles import VEHICLES

# Read-only entities receive coordinator updates.
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class PlannerSensorDescription(SensorEntityDescription):
    """Sensor description."""

    value_fn: Callable[[EnergyPlannerCoordinator], Any]
    attrs_fn: Callable[[EnergyPlannerCoordinator], dict[str, Any]] = lambda coordinator: {}
    sensor_type: type[PlannerSensor] | None = None


def _mode_state(coordinator: EnergyPlannerCoordinator) -> str:
    """Return the visible automatic-control lifecycle state."""
    production = parse_production_state(coordinator.store.data.get("production"))
    recovery = production.raw.get("startup_auto_recovery")
    recovery_status = str(recovery.get("status", "")) if isinstance(recovery, dict) else ""
    automatic_control_requested = bool(getattr(coordinator, "automatic_control_requested", coordinator.active_control))
    forced = bool(getattr(coordinator, "forced_areas", ()))
    if (automatic_control_requested and not coordinator.effective_control
            and bool(getattr(coordinator, "pending_areas", ()))):
        return "recovery_forced" if forced else "recovery"
    if (
        automatic_control_requested
        and getattr(getattr(coordinator, "hass", None), "state", None) == CoreState.running
        and recovery_status in STARTUP_AUTO_RECOVERY_ACTIVE_STATUSES
    ):
        return "recovery_forced" if forced else "recovery"
    if not coordinator.effective_control:
        return "recovery_forced" if forced and automatic_control_requested else "review"
    if getattr(coordinator, "pending_areas", ()):
        return "active_forced_partial" if forced else "active_partial"
    return "active_forced" if forced else "active"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnergyPlannerConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up sensors."""
    coordinator: EnergyPlannerCoordinator = entry.runtime_data
    async_add_entities(
        (description.sensor_type or PlannerSensor)(coordinator, description)
        for description in SENSORS
    )
    from .vehicle_entities import METRICS, VehicleMetric, profiles

    if vehicles := profiles(hass, entry):
        async_add_entities([VehicleMetric(coordinator, car, key) for car in vehicles for key in METRICS])
    if VEHICLES in combined_entry_data(entry):
        async_add_entities([ActiveVehicleSensor(coordinator, "active_ev_vehicle")])


class PlannerSensor(PlannerStatusEntity, SensorEntity):
    """Planner sensor."""

    entity_description: PlannerSensorDescription

    def __init__(
        self,
        coordinator: EnergyPlannerCoordinator,
        description: PlannerSensorDescription,
    ) -> None:
        """Initialize sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description
        if description.key == "battery_forecast_benefit":
            self._attr_native_unit_of_measurement = getattr(getattr(coordinator.hass, "config", None), "currency", None)

    _status_for_write: tuple[Any, dict[str, Any]] | None = None

    def _status_value(self, attributes: dict[str, Any]) -> Any:
        return self.entity_description.value_fn(self.coordinator)

    @callback
    def _async_write_ha_state(self) -> None:
        """Use one control snapshot for comparison and publication."""
        previous = self._status_for_write
        description = self.entity_description
        if self.available:
            attrs = description.attrs_fn(self.coordinator)
            value = self._status_value(attrs)
            self._status_for_write = value, recorder_safe_attributes(attrs)
        try:
            super()._async_write_ha_state()
        finally:
            self._status_for_write = previous

    @property
    def native_value(self) -> Any:
        """Return native value."""
        if self._status_for_write is not None:
            return self._status_for_write[0]
        return self.entity_description.value_fn(self.coordinator)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return state attributes."""
        if self._status_for_write is not None:
            return self._status_for_write[1]
        return recorder_safe_attributes(self.entity_description.attrs_fn(self.coordinator))


_PLAN_IDENTITY = ("plan_id", "plan_created_at")
_PLAN_SNAPSHOT_METADATA = frozenset({
    "battery_export", "battery_dispatch",
    "attributes_truncated", "available_attribute_keys", *_PLAN_IDENTITY,
})


_RECOVERY_CLOCKS = ("evaluated_at", "sampled_at", "sample_age_seconds", "elapsed_seconds")


class _SummarySensor(PlannerSensor):
    """Publish the summary from the same snapshot as the evidence."""

    @staticmethod
    def _status_value(attributes: dict[str, Any]) -> str:
        return str(attributes["summary"])

    @classmethod
    def description(
        cls, key: str, attrs_fn: Callable[[EnergyPlannerCoordinator], dict[str, Any]],
    ) -> PlannerSensorDescription:
        """Share the same summary source for direct reads and entity writes."""
        return PlannerSensorDescription(
            sensor_type=cls, key=key, translation_key=key,
            value_fn=lambda coordinator: cls._status_value(attrs_fn(coordinator)), attrs_fn=attrs_fn,
        )


class RecoverySensor(_SummarySensor):
    """Record recovery progress and reasons without repeated sample telemetry."""

    _status_clocks = _RECOVERY_CLOCKS

    _unrecorded_attributes = frozenset({
        "attributes_truncated",
        "available_attribute_keys",
        "source_state",
        *_RECOVERY_CLOCKS,
    })


class EVChargingStatusSensor(_SummarySensor):
    """Record charging and recovery transitions without the fallback countdown."""

    _status_clocks = ("fallback_remaining_seconds",)
    _unrecorded_attributes = frozenset(_status_clocks)


_LOAD_CLOCKS = ("model_age_hours", "live_source_outage_seconds", "fallback_remaining_seconds")


_IGNORED_SNAPSHOT_FIELDS = {
    "planning_status": ("last_completed_at", "plan_age_seconds"),
    "load_forecast": _LOAD_CLOCKS,
    "weather_forecast": ("cache_age_seconds", "grace_remaining_seconds"),
    "data_quality": ("plan_id",),
    "pending_request": ("elapsed_seconds",),
    "preconditioning": ("evaluated_at",),
}


class _PlanSnapshotSensor(PlannerSensor):
    """Keep the last published plan identity when only refresh metadata changes."""

    def _status_attributes(self) -> dict[str, Any]:
        attributes = super()._status_attributes()
        plan_id = attributes.get("plan_id")
        plan_id_prefix = f"{plan_id}-" if plan_id else ""
        created_at = attributes.get("plan_created_at")

        def normalize(value: Any, section: str) -> Any:
            if isinstance(value, list):
                return [normalize(row, section) for row in value]
            if isinstance(value, dict):
                skipped = _IGNORED_SNAPSHOT_FIELDS.get(section, ())
                # For ongoing actions, the first forecast slot starts at the
                # refresh clock. Keep independently timed future slots.
                if section == "load_forecast" and created_at and value.get("valid_at") == created_at:
                    skipped = (*skipped, "valid_at")
                return {key: normalize(item, key) for key, item in value.items() if key not in skipped}
            if section == "action_id" and isinstance(value, str):
                return value.removeprefix(plan_id_prefix)
            return value

        return {key: normalize(value, key) for key, value in attributes.items() if key not in _PLAN_IDENTITY}


class CurrentStateSensor(_PlanSnapshotSensor):
    """Record control summaries with mode and health."""

    _unrecorded_attributes = _PLAN_SNAPSHOT_METADATA | frozenset({
        "planning_status",
        "controlled_assets",
        "export_limit",
        "climate_capability",
        "weather_forecast",
        "load_forecast",
    })


class NextActionsSensor(_PlanSnapshotSensor):
    """Record planned summaries with mode, health and action count."""

    _unrecorded_attributes = _PLAN_SNAPSHOT_METADATA | frozenset({
        "planning_status",
        "data_quality",
        "decision_summary",
        "policy_order",
        "marginal_budget",
        "load_forecast",
        "actions",
        "ai_explanation",
        "decision_source",
        "ai_schedule_status",
        "ai_schedule_rationale",
        "ai_schedule_valid_until",
        "ai_schedule_refresh_pending",
        "ai_tariff_fingerprint_issues",
        "export_limit",
        "climate_capability",
        "weather_forecast",
    })


class DecisionSummarySensor(_PlanSnapshotSensor):
    """Record decision counts while keeping evidence available live."""

    _unrecorded_attributes = _PLAN_SNAPSHOT_METADATA | frozenset({
        "summary",
        "policy_order",
        "marginal_budget",
        "planned_actions",
        "rejected_actions",
        "climate",
        "ev_optimization",
        "ev_start_comparison",
        "ev_last_start_dispatch",
        "estimated_cost",
        "estimated_cost_horizon_hours",
    })


class PlanHealthSensor(_PlanSnapshotSensor):
    """Record health and issue history with bounded issue details."""

    _unrecorded_attributes = _PLAN_SNAPSHOT_METADATA | frozenset({
        "summary",
        "confidence_percent",
        "planning_status",
        "export_limit",
        "pending_hvac_restore",
        "data_quality",
    })


class CurrentLoadForecastSensor(PlannerSensor):
    """Record forecast values and model status without refresh clocks."""

    _status_clocks = (*_PLAN_IDENTITY, "valid_at", *_LOAD_CLOCKS)
    _unrecorded_attributes = _PLAN_SNAPSHOT_METADATA | frozenset({
        *_status_clocks, "recent_correction_factor",
    })


class PlanningDurationSensor(PlannerSensor):
    """Record the duration value and its standard sensor metadata."""

    _unrecorded_attributes = frozenset({MATCH_ALL})


def _optimisation(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Keep schedule recovery visible even after the user disables planning."""
    journal = battery_runtime.journal(coordinator)
    advice = _battery_advice(coordinator).get("battery_export", {})
    windows = advice.get("windows", [])
    status = journal.get("status")
    if not status or (status == "confirmed" and not journal.get("operation")):
        if not battery_policy.enabled(coordinator.options):
            return {"status": "disabled"}
        if windows:
            status = battery_policy.PLANNED[windows[0].get("operation", "dtg")]
        else:
            status = "self_consumption" if advice.get("status") == "retain" else "blocked"
    operation = journal.get("operation")
    return {**advice, **getattr(coordinator, "_battery_capabilities", {}), "status": status,
            "schedule": {k: v for k, v in operation.items() if k != "external_id"} if operation else None,
            "recovery": journal.get("reason"), "last_outcome": journal.get("last_outcome")}


SENSORS: tuple[PlannerSensorDescription, ...] = (
    PlannerSensorDescription(
        key="battery_optimisation", translation_key="battery_optimisation",
        device_class=SensorDeviceClass.ENUM,
        options=["disabled", "self_consumption", "blocked", *battery_policy.PLANNED.values(),
                 "requested", "pending", "confirmed", *battery_policy.OBSERVED.values(),
                 "suspended", "recovering", "completed", "cancelled", "failed"],
        value_fn=lambda c: _optimisation(c)["status"], attrs_fn=_optimisation,
    ),
    PlannerSensorDescription(
        key="battery_forecast_benefit", translation_key="battery_forecast_benefit",
        device_class=SensorDeviceClass.MONETARY,
        value_fn=lambda c: _optimisation(c).get("net_benefit"),
        attrs_fn=lambda c: {k: v for k, v in _optimisation(c).items()
                            if k in ("coverage_hours", "execution_blocker", "baseline_cost", "status", "scope")},
    ),
    RecoverySensor.description("recovery", lambda coordinator: recovery_details(coordinator, dt_util.utcnow())),
    EVChargingStatusSensor.description("ev_charging_status", lambda coordinator: _ev_charging_status(coordinator)),
    PlannerSensorDescription(
        key="mode",
        translation_key="mode",
        device_class=SensorDeviceClass.ENUM,
        options=["review", "recovery", "active", "active_partial", "active_forced",
                 "active_forced_partial", "recovery_forced"],
        value_fn=lambda coordinator: _mode_state(coordinator),
    ),
    PlannerSensorDescription(
        sensor_type=CurrentStateSensor,
        key="current_state",
        translation_key="system_current_state",
        value_fn=lambda coordinator: _controlled_state_summary(coordinator),
        attrs_fn=lambda coordinator: _controlled_state_attrs(coordinator),
    ),
    PlannerSensorDescription(
        sensor_type=NextActionsSensor,
        key="next_actions",
        translation_key="next_actions",
        value_fn=lambda coordinator: _next_actions_state(coordinator),
        attrs_fn=lambda coordinator: _next_actions_attrs(coordinator),
    ),
    PlannerSensorDescription(
        key="load_forecast_coverage_score",
        translation_key="load_forecast_coverage_score",
        native_unit_of_measurement="%",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda coordinator: _load_forecast_coverage_score(coordinator),
        attrs_fn=lambda coordinator: _load_forecast_coverage_attrs(coordinator),
    ),
    PlannerSensorDescription(
        sensor_type=DecisionSummarySensor,
        key="decision_summary",
        translation_key="decision_summary",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda coordinator: _decision_summary_state(coordinator),
        attrs_fn=lambda coordinator: _decision_summary_attrs(coordinator),
    ),
    PlannerSensorDescription(
        sensor_type=PlanHealthSensor,
        key="plan_health",
        translation_key="plan_health",
        device_class=SensorDeviceClass.ENUM,
        options=["healthy", "degraded", "unsafe"],
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda coordinator: _plan_health_state(coordinator),
        attrs_fn=lambda coordinator: _plan_health_attrs(coordinator),
    ),
    PlannerSensorDescription(
        sensor_type=CurrentLoadForecastSensor,
        key="current_load_forecast",
        translation_key="current_load_forecast",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda coordinator: _current_load_forecast_value(coordinator),
        attrs_fn=lambda coordinator: _current_load_forecast_attrs(coordinator),
    ),
    PlannerSensorDescription(
        sensor_type=PlanningDurationSensor,
        key="planning_duration",
        translation_key="planning_duration",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MILLISECONDS,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda coordinator: _planning_duration_value(coordinator),
        attrs_fn=lambda coordinator: _planning_duration_attrs(coordinator),
    ),
)


def _ev_charging_status(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    from .ev_resilience import charging_status

    return charging_status(
        getattr(coordinator, "_last_decision_context", None),
        getattr(coordinator, "overrides", []), dt_util.utcnow(),
    )


def _battery_advice(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    from .battery_discharge import presentation

    dispatch = presentation(coordinator)
    advice = getattr(coordinator.data, "decision_audit", {}).get("battery_export")
    if not advice or not battery_policy.enabled(coordinator.options):
        return dispatch
    preview = []
    for window in advice["windows"][:6]:
        if "intervals" in window:
            intervals = window["intervals"][:3]
            window = dict(window)
            window["intervals"] = [
                {key: value for key, value in interval.items()
                 if key in {"start", "end", "feed_in", "import_price", "net_grid_kwh", "net_benefit"}}
                for interval in intervals
            ]
        preview.append(window)
    return {**dispatch, "battery_export": {
        **advice, "window_count": len(advice["windows"]), "windows": preview,
        "scope": "executable" if advice.get("execution_blocker") == "" else "advisory",
    }}


def _decision_summary_state(coordinator: EnergyPlannerCoordinator) -> str:
    """Return concise accepted/planned and rejected decision counts."""
    plan = coordinator.data
    if plan is None:
        return "Unknown"
    planned = len(plan.actions)
    rejected = len(plan.rejected_actions) if isinstance(plan.rejected_actions, list) else 0
    return f"{planned} planned, {rejected} rejected"


def _decision_summary_attrs(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Return bounded evidence explaining the current planning result."""
    plan = coordinator.data
    if plan is None:
        return {}
    audit = plan.decision_audit if isinstance(plan.decision_audit, dict) else {}
    rejected = plan.rejected_actions if isinstance(plan.rejected_actions, list) else []
    accepted = _accepted_decisions(plan)
    ev_state = next((action.desired_state for action in plan.actions if action.asset == ActionAsset.EV), {})
    return {
        "plan_id": plan.plan_id,
        "plan_created_at": plan.created_at.isoformat(),
        **_battery_advice(coordinator),
        "summary": audit.get("summary") or plan.summary,
        "policy_order": bounded_json(audit.get("policy_order", [])),
        "marginal_budget": bounded_json(audit.get("marginal_budget", {})),
        "planned_action_count": len(plan.actions),
        "planned_actions": [
            _action_with_determination(action, accepted, audit) for action in _ordered_actions(plan)[:12]
        ],
        "rejected_action_count": len(rejected),
        "rejected_actions": bounded_json([item for item in rejected if isinstance(item, dict)][:12]),
        "climate": {
            key: bounded_json(value)
            for key, value in climate_diagnostics(coordinator.store.data, plan, coordinator.options).items()
        },
        "ev_optimization": bounded_json(ev_state.get("optimization", {})),
        "ev_start_comparison": bounded_json(ev_state.get("start_comparison", {})),
        "ev_last_start_dispatch": _last_ev_start_dispatch(coordinator.store.data),
        "estimated_cost": plan.estimated_daily_cost,
        "estimated_cost_horizon_hours": plan.estimated_cost_horizon_hours,
    }


def _last_ev_start_dispatch(store_data: dict[str, Any]) -> dict[str, Any]:
    """Keep the last issued automatic idle start visible after the plan is refreshed."""
    for row in reversed(audit_records(store_data)):
        desired = row.get("desired_state")
        dispatched_at = row.get("ev_start_dispatched_at")
        if dispatched_at is None and row.get("result") == "applied" and row.get("reason") == "ev_charging_confirmed":
            # Older audit rows only identify dispatch reliably through charging confirmation.
            dispatched_at = row.get("attempted_at")
        if (row.get("asset") == "ev" and isinstance(dispatched_at, str) and row.get("command_sent") is True
                and isinstance(desired, dict)
                and desired.get("charging_required_now") is True and (comparison := desired.get("start_comparison"))):
            return {
                "dispatched_at": dispatched_at,
                "result": row.get("result"),
                "reason": row.get("reason"),
                "comparison": bounded_json(comparison),
            }
    return {}


def _plan_health_state(coordinator: EnergyPlannerCoordinator) -> str | None:
    """Return the current input-health classification."""
    plan = coordinator.data
    if plan is None:
        return None
    health = str(plan.health)
    export = export_limit_status(coordinator)
    export_blocked = coordinator.options.get(CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED) is True and export.get("reason")
    if health == str(InputHealth.HEALTHY) and (
        _pending_hvac_restore(coordinator) or export_blocked or planning_status(coordinator).get("stalled")
    ):
        return str(InputHealth.DEGRADED)
    return health if health in {str(item) for item in InputHealth} else None


def _plan_health_attrs(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Return actionable health and data-quality evidence."""
    plan = coordinator.data
    if plan is None:
        return {}
    issue_codes = [str(issue) for issue in plan.input_issues[:20]]
    pending_restore = _pending_hvac_restore(coordinator)
    if pending_restore:
        issue_codes.append("hvac_release_failed")
    runtime = planning_status(coordinator)
    export = export_limit_status(coordinator)
    if runtime.get("stalled"):
        issue_codes.append("planning_refresh_stale")
    if coordinator.options.get(CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED) is True and export.get("reason"):
        issue_codes.append(str(export["reason"]))
    return {
        "plan_id": plan.plan_id,
        "plan_created_at": plan.created_at.isoformat(),
        **_battery_advice(coordinator),
        "plan_status": "stale" if runtime.get("stalled") else plan.status,
        "mode": str(plan.mode),
        "summary": plan.summary,
        "confidence_percent": round(plan.confidence * 100, 1),
        "issue_count": len(plan.input_issues) + len(issue_codes) - len(plan.input_issues[:20]),
        "planning_status": runtime,
        "export_limit": export,
        "input_health": str(plan.health),
        "pending_hvac_restore": pending_restore,
        "issues": [{"code": issue, "description": plain_reason(issue)} for issue in issue_codes],
        "data_quality": decision_data_quality_attrs(coordinator),
    }


def _pending_hvac_restore(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Expose unresolved durable restoration independently of input quality."""
    store = getattr(getattr(coordinator, "store", None), "data", {})
    ownership = store.get("ownership", {})
    control = ownership.get("hvac_control", {})
    if not isinstance(control, dict) or control.get("required_evidence_lost") != "hvac_release_failed":
        return {}
    main_state = control.get("main_state")
    recovery_blocker = main_state.get("zone_recovery_blocker") if isinstance(main_state, dict) else None
    return {
        "reason": "hvac_release_failed",
        **({"recovery_blocker": recovery_blocker} if recovery_blocker else {}),
        "zone_targets": to_jsonable(control.get("zone_states", {})),
        "main_target": to_jsonable(control.get("main_state", {})),
        "automations": to_jsonable(ownership.get("climate_automations", {})),
    }


def _current_load_forecast_value(
    coordinator: EnergyPlannerCoordinator,
) -> float | None:
    """Return expected household load for the current planning interval."""
    return _finite_number(built_in_load_forecast_attrs(coordinator).get("first_expected_kw"))


def _current_load_forecast_attrs(
    coordinator: EnergyPlannerCoordinator,
) -> dict[str, Any]:
    """Return current expected and conservative load-forecast evidence."""
    latest = latest_forecast_snapshot(coordinator)
    model = built_in_load_forecast_attrs(coordinator)
    if not model:
        return {}
    coverage = _finite_number(model.get("forecast_coverage"))
    return {
        "plan_id": latest.get("plan_id"),
        "valid_at": to_jsonable(latest.get("created_at")),
        "forecast_interval_minutes": None if coordinator.data is None else coordinator.data.interval_minutes,
        "conservative_forecast_kw": _finite_number(model.get("first_upper_kw")),
        "forecast_horizon_coverage_percent": None if coverage is None else round(coverage * 100, 1),
        "model_status": model.get("status"),
        "model_age_hours": model.get("model_age_hours"),
        "last_training_history": model.get("last_training_history", {}),
        "last_training_quality_failures": model.get("last_training_quality_failures", []),
        "trained_at": model.get("trained_at"),
        "source_entity_id": model.get("source_entity_id"),
        "live_source_status": model.get("live_source_status"),
        "recent_correction_factor": model.get("recent_correction_factor"),
        "current_correction_applied": model.get("current_correction_applied"),
        "fallback_applied": model.get("fallback_applied"),
        "live_source_outage_seconds": model.get("live_source_outage_seconds"),
        "outage_grace_minutes": model.get("outage_grace_minutes"),
        "fallback_status": model.get("fallback_status"),
        "fallback_reason": model.get("fallback_reason"),
        "fallback_summary": model.get("fallback_summary"),
        "fallback_remaining_seconds": model.get("fallback_remaining_seconds"),
        "update_reason": model.get("update_reason"),
        "quality_failures": model.get("quality_failures", []),
    }


def _planning_duration_value(coordinator: EnergyPlannerCoordinator) -> float | None:
    """Return the last completed coordinator refresh duration."""
    metrics = getattr(coordinator, "refresh_metrics", None)
    if isinstance(metrics, dict):
        duration = _finite_number(metrics.get("last_duration_ms"))
        if duration is not None:
            return duration
    latest = getattr(coordinator, "last_refresh_metadata", None)
    return _finite_number(latest.get("duration_ms")) if isinstance(latest, dict) else None


def _planning_duration_attrs(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Return refresh throughput, trigger, and phase timing telemetry."""
    metrics = getattr(coordinator, "refresh_metrics", None)
    metrics = metrics if isinstance(metrics, dict) else {}
    latest = getattr(coordinator, "last_refresh_metadata", None)
    latest = latest if isinstance(latest, dict) else {}
    if not metrics and not latest:
        return {}
    counter_keys = (
        "requested",
        "completed",
        "succeeded",
        "failed",
        "coalesced",
        "fingerprint_skipped",
        "computed",
        "teardown_skipped",
    )
    return {
        "planning_status": planning_status(coordinator),
        "last_refresh_succeeded": latest.get("succeeded"),
        "last_completed_at": to_jsonable(latest.get("completed_at")),
        "last_trigger": metrics.get("last_trigger", latest.get("trigger")),
        "refreshes_last_hour": metrics.get("refreshes_last_hour"),
        "counters": {key: metrics[key] for key in counter_keys if key in metrics},
        "trigger_counts": bounded_json(metrics.get("trigger_counts", {})),
        "phase_durations_ms": bounded_json(metrics.get("phase_durations_ms", latest.get("phases", {}))),
        **({"exclusive_phases_ms": bounded_json(latest["exclusive_phases_ms"]),
            "request_age_ms": latest.get("request_age_ms"),
            "export_reconciliation_pending": metrics.get("export_reconciliation_pending", False),
            "export_reconciliation": bounded_json(metrics.get("export_reconciliation", {}))}
           if "exclusive_phases_ms" in latest else {}),
    }


def _finite_number(value: Any) -> float | None:
    """Return a finite numeric value while rejecting booleans and corrupt data."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return None
    number = float(value)
    return number if isfinite(number) else None


def _controlled_state_summary(coordinator: EnergyPlannerCoordinator) -> str:
    """Return one concise state covering every configured controlled asset."""
    groups = _controlled_state_groups(coordinator)
    if not groups:
        return "No controls configured"
    summary = " | ".join(f"{group['asset']}: {group['state']}" for group in groups)
    if planning_status(coordinator).get("stalled"):
        summary = "Planning stale | " + summary
    return summary[:255]


def _controlled_state_attrs(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Return actual entity snapshots grouped by controlled asset."""
    plan = coordinator.data
    attrs: dict[str, Any] = {
        "plan_id": None if plan is None else plan.plan_id,
        "plan_created_at": None if plan is None else plan.created_at.isoformat(),
        "mode": "Unknown" if plan is None else display_state(plan.mode),
        "health": "Unknown" if plan is None else display_state(_plan_health_state(coordinator)),
        **_battery_advice(coordinator),
        "controlled_assets": _controlled_state_groups(coordinator),
    }
    runtime = planning_status(coordinator)
    if runtime:
        attrs["planning_status"] = runtime
    if coordinator.entry_data.get(CONF_ENPHASE_EXPORT_LIMIT_ENTITY):
        attrs["export_limit"] = export_limit_status(coordinator)
    if coordinator.entry_data.get(CONF_DAIKIN_CLIMATE):
        attrs["climate_capability"] = _climate_capability_attrs(coordinator)
    if coordinator.entry_data.get(CONF_WEATHER):
        attrs["weather_forecast"] = _weather_forecast_attrs(coordinator)
    load_forecast = built_in_load_forecast_attrs(coordinator)
    if load_forecast:
        attrs["load_forecast"] = load_forecast
    return {key: value for key, value in attrs.items() if value is not None}


def _controlled_state_groups(coordinator: EnergyPlannerCoordinator) -> list[dict[str, Any]]:
    """Return current state and live entities for each enabled actuator group."""
    entry_data = dict(coordinator.entry_data)
    plan = coordinator.data
    groups: list[dict[str, Any]] = []
    configured: tuple[tuple[ActionAsset, list[tuple[str, Any]]], ...] = (
        (
            ActionAsset.DAIKIN,
            [
                ("climate", entry_data.get(CONF_DAIKIN_CLIMATE)),
                ("zone", entry_data.get(CONF_CLIMATE_ZONES)),
                ("automation", entry_data.get(CONF_CLIMATE_AUTOMATIONS)),
            ],
        ),
        (
            ActionAsset.EV,
            [
                ("charger", entry_data.get(CONF_EV_CHARGER) or entry_data.get(CONF_EV_SMART_CHARGING)),
                ("charging feedback", entry_data.get(CONF_EV_CHARGING)),
                ("connection feedback", entry_data.get(CONF_EV_CONNECTED)),
                ("state of charge", entry_data.get(CONF_EV_SOC)),
            ],
        ),
        (ActionAsset.ENPHASE, [("profile", entry_data.get(CONF_ENPHASE_PROFILE))]),
        (ActionAsset.ENPHASE_EXPORT_LIMIT, [("export limit", entry_data.get(CONF_ENPHASE_EXPORT_LIMIT_ENTITY))]),
    )
    for asset, configured_entities in configured:
        if not _asset_control_enabled(coordinator, asset):
            continue
        snapshots = [
            _live_entity_snapshot(coordinator, entity_id, role)
            for role, value in configured_entities
            for entity_id in _entity_id_values(value)
        ]
        entity_rows = [snapshot for snapshot, _ in snapshots]
        actuator_roles = {"climate", "charger", "start command", "stop command", "profile", "export limit"}
        if not any(row["role"] in actuator_roles for row in entity_rows):
            continue
        if asset == ActionAsset.EV:
            state = _ev_current_charge_state(coordinator)
        else:
            state = _asset_current_state(plan, asset)
        if asset == ActionAsset.DAIKIN:
            # The configured climate head precedes zones and automations.
            head, unit = snapshots[0]
            if unit not in (None, UnitOfTemperature.CELSIUS):
                # The stored plan label assumes Celsius. Show the live reading in its own unit.
                state = display_state(head["state"])
                if (temperature := _finite_number(head["details"].get("current_temperature"))) is not None:
                    state = f"{state} ({temperature:g} {unit})"
        if asset == ActionAsset.ENPHASE_EXPORT_LIMIT:
            export = export_limit_status(coordinator)
            state = export.get("current_state_label", state)
            reason = export.get("reason")
            if reason:
                state += f" (control blocked: {plain_reason(reason)})"
        groups.append(
            {
                "asset": asset_name(asset),
                "state": state,
                "entities": entity_rows[:16],
                "planner_owns_control": _asset_owned(coordinator.store.data, asset),
            }
        )
    return groups


def _asset_control_enabled(
    coordinator: EnergyPlannerCoordinator,
    asset: ActionAsset,
) -> bool:
    """Return whether the asset's device-control switch is enabled."""
    option_by_asset = {
        ActionAsset.DAIKIN: CONF_CLIMATE_CONTROL_ENABLED,
        ActionAsset.EV: CONF_EV_CONTROL_ENABLED,
        ActionAsset.ENPHASE: CONF_ENPHASE_CONTROL_ENABLED,
        ActionAsset.ENPHASE_EXPORT_LIMIT: CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
    }
    return strict_bool(coordinator.options.get(option_by_asset[asset]), default=False)


def _entity_id_values(value: Any) -> list[str]:
    """Return normalized entity IDs from scalar or multi-entity configuration."""
    values = value if isinstance(value, (list, tuple, set)) else str(value or "").split(",")
    return [str(item).strip() for item in values if str(item).strip()]


def _live_entity_snapshot(
    coordinator: EnergyPlannerCoordinator,
    entity_id: str,
    role: str,
) -> tuple[dict[str, Any], str | None]:
    """Return a compact state snapshot and the reported climate unit for its summary."""
    states = getattr(getattr(coordinator, "hass", None), "states", None)
    state = states.get(entity_id) if states is not None else None
    attributes = dict(getattr(state, "attributes", {}) or {})
    temperature_attributes = ("current_temperature", "temperature", "target_temp_low", "target_temp_high")
    details = {
        key: value
        for key in (*temperature_attributes, "hvac_action", "unit_of_measurement")
        if isinstance(value := climate_storage_value(attributes.get(key)), str | int | float)
    }
    reported_unit = attributes.get("temperature_unit")
    unit = None
    if (
        entity_id.startswith("climate.")
        and isinstance(reported_unit, str)
        and reported_unit in UnitOfTemperature
    ):
        unit = reported_unit
        if details.keys() & temperature_attributes:
            details["temperature_unit"] = unit
    result = {
        "entity_id": entity_id,
        "name": attributes.get("friendly_name", entity_id),
        "role": role,
        "state": "missing" if state is None else str(state.state),
        "details": bounded_json(details),
    }
    return result, unit


def _asset_owned(store_data: dict[str, Any], asset: ActionAsset) -> bool:
    """Return whether persisted ownership currently belongs to one asset."""
    ownership = dict(store_data.get("ownership", {}))
    if asset == ActionAsset.DAIKIN:
        return has_hvac_ownership(ownership)
    if asset == ActionAsset.EV:
        reservation = store_data.get("ev_grid_reservation", {})
        return bool(
            ownership.get("ev_smart_charging_state") or (isinstance(reservation, dict) and reservation.get("active"))
        )
    if asset == ActionAsset.ENPHASE_EXPORT_LIMIT:
        return bool(ownership.get("enphase_export_limit", {}).get("baseline"))
    return bool(ownership.get("enphase_profile") or ownership.get("enphase_profile_changed_at"))


def _next_actions_state(coordinator: EnergyPlannerCoordinator) -> str:
    """Return the next planned state for every configured controlled asset."""
    plan = coordinator.data
    if plan is None:
        return "Unknown"
    if planning_status(coordinator).get("stalled"):
        return "Planning stale; awaiting a successful refresh"
    asset_by_name = {asset_name(asset): asset for asset in ActionAsset}
    summaries = [
        f"{group['asset']}: {_next_control_summary(coordinator, asset_by_name[group['asset']])}"
        for group in _controlled_state_groups(coordinator)
        if group["asset"] in asset_by_name
    ]
    if not summaries:
        return "No controls configured"
    return " | ".join(summaries)[:255]


def _next_control_summary(coordinator: EnergyPlannerCoordinator, asset: ActionAsset) -> str:
    if asset == ActionAsset.ENPHASE_EXPORT_LIMIT:
        reason = export_limit_status(coordinator).get("reason")
        if reason:
            return f"Blocked: {plain_reason(reason)}"
    assert coordinator.data is not None
    return _next_asset_summary(coordinator.data, asset)


def _next_asset_summary(plan: EnergyPlan, asset: ActionAsset) -> str:
    """Return a useful next state even when a legacy device plan lacks a label."""
    state = _asset_next_state(plan, asset)
    if state not in {"Unknown", "Idle"}:
        return state
    action = next((item for item in _ordered_actions(plan) if item.asset == asset), None)
    return "No planned change" if action is None else action_label(action)


def _next_actions_attrs(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Return ordered actions with the evidence used to determine each one."""
    result: dict[str, Any] = {"actions": []}
    if coordinator.entry_data.get(CONF_DAIKIN_CLIMATE):
        result["climate_capability"] = _climate_capability_attrs(coordinator)
    plan = coordinator.data
    if plan is None:
        return result
    audit = dict(plan.decision_audit or {})
    accepted = _accepted_decisions(plan)
    enabled_actions = [action for action in _ordered_actions(plan) if _asset_control_enabled(coordinator, action.asset)]
    actions = [_action_with_determination(action, accepted, audit) for action in enabled_actions[:12]]
    load_forecast = built_in_load_forecast_attrs(coordinator)
    for action in actions:
        determination = action["determination"]
        action_forecast = action_load_forecast_attrs(
            coordinator,
            str(action.get("action_id", "")),
        )
        if action_forecast:
            determination["load_forecast"] = action_forecast
    result.update({
        "plan_id": plan.plan_id,
        "plan_created_at": plan.created_at.isoformat(),
        "mode": display_state(plan.mode),
        "health": display_state(_plan_health_state(coordinator)),
        "planning_status": planning_status(coordinator),
        "data_quality": decision_data_quality_attrs(coordinator),
        **_battery_advice(coordinator),
        "decision_summary": audit.get("summary"),
        "policy_order": bounded_json(audit.get("policy_order", [])),
        "marginal_budget": bounded_json(audit.get("marginal_budget", {})),
        "load_forecast": load_forecast,
        "action_count": len(enabled_actions),
        "actions": actions,
        "ai_explanation": _ai_advice_attrs(coordinator),
        **decision_source_attrs(plan, coordinator),
    })
    if coordinator.entry_data.get(CONF_ENPHASE_EXPORT_LIMIT_ENTITY):
        result["export_limit"] = export_limit_status(coordinator)
    if coordinator.entry_data.get(CONF_WEATHER):
        result["weather_forecast"] = _weather_forecast_attrs(coordinator)
    return result


def _climate_capability_attrs(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Return actionable rollback-target evidence for current and next views."""
    if coordinator.hass is None:
        return {
            "available": False,
            "issues": ["home_assistant_unavailable"],
            "unavailable_zones": [],
            "main_target_unavailable": [],
            "zone_targets_unavailable": [],
            "zone_targets_deferred": [],
            "zone_targets_absent_in_dry_mode": [],
            "synchronize_zone_temperatures": False,
        }
    evidence = (
        CapabilityDiscovery(
            coordinator.hass,
            coordinator.entry_data,
            coordinator.options,
        )
        .inspect()
        .hvac
    )
    return {
        "available": evidence.supported,
        "issues": list(evidence.issues),
        "unavailable_zones": list(evidence.details.get("unavailable_zones", [])),
        "main_target_unavailable": list(evidence.details.get("main_target_unavailable", [])),
        "zone_targets_unavailable": list(evidence.details.get("zone_targets_unavailable", [])),
        "zone_targets_deferred": list(evidence.details.get("zone_targets_deferred", [])),
        "zone_targets_absent_in_dry_mode": list(evidence.details.get("zone_targets_absent_in_dry_mode", [])),
        "synchronize_zone_temperatures": evidence.details.get("synchronize_zone_temperatures", False),
    }


def _weather_forecast_attrs(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Return the latest service/cache evidence even when the plan was unchanged."""
    bounded = bounded_json(dict(getattr(coordinator, "weather_forecast_diagnostics", {}) or {}))
    return dict(bounded) if isinstance(bounded, dict) else {}


def _ordered_actions(plan: EnergyPlan | None) -> list[PlanAction]:
    """Return plan actions in execution order."""
    return [] if plan is None else sorted(plan.actions, key=lambda action: action.execute_not_before)


def _action_with_determination(
    action: PlanAction,
    accepted: list[dict[str, Any]],
    audit: dict[str, Any],
) -> dict[str, Any]:
    """Return one action with user-readable decision evidence."""
    accepted_row = next((item for item in accepted if item.get("action_id") == action.action_id), {})
    return {
        "action_id": action.action_id,
        "asset": asset_name(action.asset),
        "kind": str(action.kind),
        "start": action.execute_not_before.isoformat(),
        "end": action.execute_not_after.isoformat(),
        **plain_action(action),
        "determination": {
            "reason_codes": list(action.reason_codes),
            "reasons": [plain_reason(reason) for reason in action.reason_codes],
            "hard_constraints": list(action.hard_constraints),
            "constraints": [plain_reason(constraint) for constraint in action.hard_constraints],
            "accepted_decision": bounded_json(accepted_row),
            "policy_order": bounded_json(audit.get("policy_order", [])),
        },
    }


def _accepted_decisions(plan: EnergyPlan) -> list[dict[str, Any]]:
    """Return accepted decision rows from the plan audit."""
    accepted = dict(plan.decision_audit or {}).get("accepted", [])
    return [dict(item) for item in accepted if isinstance(item, dict)] if isinstance(accepted, list) else []


def _asset_current_state(plan: EnergyPlan | None, asset: ActionAsset) -> str:
    """Return the current state label for an asset plan."""
    if plan is None:
        return "Unknown"
    device_plan = _device_plan_for_asset(plan, asset)
    label = device_plan.get("current_state_label")
    if isinstance(label, str) and label.strip():
        return label
    current = _asset_timeline_state(device_plan, "current")
    return _timeline_state_label(current)


def _asset_next_state(plan: EnergyPlan | None, asset: ActionAsset) -> str:
    """Return the next planned state label for an asset plan."""
    if plan is None:
        return "Unknown"
    device_plan = _device_plan_for_asset(plan, asset)
    label = device_plan.get("next_planned_state_label")
    if isinstance(label, str) and label.strip():
        return label
    next_state = _asset_timeline_state(device_plan, "next")
    return _timeline_state_label(next_state)


def _asset_timeline_state(device_plan: dict[str, Any], kind: str) -> dict[str, Any]:
    """Return the current or next compressed timeline segment for a device plan."""
    timeline = device_plan.get("timeline", [])
    if not isinstance(timeline, list) or not timeline:
        return {"state": "unknown"}
    current = timeline[0] if isinstance(timeline[0], dict) else {"state": "unknown"}
    if kind == "current":
        return dict(current)
    for item in timeline[1:]:
        if not isinstance(item, dict):
            continue
        if item.get("state") != current.get("state") or _timeline_payload_without_times(
            item
        ) != _timeline_payload_without_times(current):
            return dict(item)
    return {"state": "idle"}


def _timeline_payload_without_times(item: dict[str, Any]) -> dict[str, Any]:
    """Return timeline payload without period timestamps."""
    return {key: value for key, value in item.items() if key not in {"start", "end"}}


def _timeline_state_label(state: dict[str, Any]) -> str:
    """Return a concise label for a timeline state."""
    state_text = display_state(state.get("state", "unknown"))
    if state_text == "Unknown":
        return state_text
    profile = state.get("profile")
    if profile:
        return f"{state_text}: {profile}"
    target_soc = state.get("target_soc_percent")
    if target_soc is not None:
        return f"{state_text} to {target_soc}%"
    if state.get("charge_kw") is not None:
        return f"{state_text} ({state['charge_kw']} kW)"
    if state.get("battery_charge_kw") is not None:
        return f"{state_text} ({state['battery_charge_kw']} kW)"
    if state.get("battery_discharge_kw") is not None:
        return f"{state_text} ({state['battery_discharge_kw']} kW)"
    if state.get("hvac_mode") and state_text not in {"Off", "Idle"}:
        return f"{state_text}: {display_state(state['hvac_mode'])}"
    return state_text


def _ev_current_charge_state(coordinator: EnergyPlannerCoordinator) -> str:
    """Return current EV charge state from live input or the active plan."""
    live_state = _configured_state_value(coordinator, CONF_EV_CHARGING)
    if live_state is not None:
        label = _charge_state_label_from_raw(live_state)
        if label is not None:
            return label
    if coordinator.data is None:
        return "Unknown"
    return _charge_timeline_state_label(
        _asset_timeline_state(_device_plan_for_asset(coordinator.data, ActionAsset.EV), "current")
    )


def _configured_entity_id(coordinator: EnergyPlannerCoordinator, config_key: str) -> str | None:
    """Return configured entity ID for a config key."""
    entry_data = getattr(coordinator, "entry_data", {}) or {}
    entity_id = entry_data.get(config_key)
    return str(entity_id) if entity_id else None


def _configured_state_value(coordinator: EnergyPlannerCoordinator, config_key: str) -> str | None:
    """Return the raw state for a configured entity."""
    entity_id = _configured_entity_id(coordinator, config_key)
    hass = getattr(coordinator, "hass", None)
    states = getattr(hass, "states", None)
    get_state = getattr(states, "get", None)
    if not entity_id or not callable(get_state):
        return None
    state = get_state(entity_id)
    if state is None:
        return None
    return str(getattr(state, "state", "") or "")


def _charge_state_label_from_raw(value: str) -> str | None:
    """Return a readable charge state from a live EV charging entity state."""
    text = value.strip().lower().replace(" ", "_")
    if text in {"on", "true", "1", "charging"}:
        return "Charging"
    if text in {"connected_not_charging", "fully_charged"}:
        return display_state(text)
    if text in {"off", "false", "0", "idle", "not_charging", "disconnected", "unplugged", "not_plugged_in"}:
        return "Not Charging"
    if text in {"unknown", "unavailable", ""}:
        return None
    return display_state(text)


def _charge_timeline_state_label(state: dict[str, Any]) -> str:
    """Return a readable charge state from an EV plan timeline segment."""
    raw_state = str(state.get("state", "unknown") or "unknown")
    if raw_state == "charging":
        target_soc = state.get("target_soc_percent")
        if target_soc is not None:
            return f"Charging to {target_soc}%"
        charge_kw = state.get("charge_kw")
        if charge_kw is not None:
            return f"Charging ({charge_kw} kW)"
        return "Charging"
    if raw_state == "idle":
        return "Not Charging"
    return _timeline_state_label(state)


def _ai_advice_attrs(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Return the latest bounded explain-or-troubleshoot result."""
    capability = _ai_capability_attrs(coordinator)
    plan = coordinator.data
    fingerprint = (
        _material_plan_fingerprint(plan)
        if coordinator.entry_data.get(CONF_AI_TASK_ENTITY) and plan is not None
        and plan.health != InputHealth.UNSAFE and plan.status != "unsafe"
        else None
    )
    current = _current_ai_recommendation(coordinator, fingerprint=fingerprint)
    if current is None:
        attributes: dict[str, Any] = {
            **capability,
            "result": None,
        }
        pending = _current_ai_pending(coordinator, fingerprint=fingerprint)
        if pending is not None:
            attributes.update(pending)
        return attributes
    latest = dict(current)
    accepted = latest.get("accepted")
    if not isinstance(accepted, dict):
        accepted = {}
    rejected_detail = latest.get("rejected_detail")
    if not isinstance(rejected_detail, dict):
        rejected_reason = latest.get("rejected_reason")
        rejected_detail = ai_rejection_detail(rejected_reason) if isinstance(rejected_reason, str) else {}
    current_plan_id = getattr(getattr(coordinator, "data", None), "plan_id", None)
    source_plan_id = latest.get("plan_id")
    result: dict[str, Any] = {
        **capability,
        "created_at": latest.get("created_at"),
        "plan_id": source_plan_id,
        "reused_for_current_plan": bool(source_plan_id and source_plan_id != current_plan_id),
        "status": latest.get("status"),
        "service_called": latest.get("service_called"),
        "ai_task_entity": latest.get(CONF_AI_TASK_ENTITY),
        "rejected_reason": latest.get("rejected_reason"),
        "rejected_detail": bounded_json(rejected_detail),
        "outcome": accepted.get("outcome"),
        "summary": accepted.get("summary"),
    }
    if accepted.get("outcome") == "action_required" and isinstance(accepted.get("affected_item"), str):
        result["recommended_action"] = {
            "affected_item": ai_target_detail(accepted["affected_item"], coordinator.entry_data, coordinator.options),
            "problem": accepted.get("problem"),
            "next_step": accepted.get("next_step"),
            "expected_benefit": accepted.get("expected_benefit"),
            "verification": accepted.get("verification"),
        }
    return result


def _ai_capability_attrs(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Return effective AI provider availability from entity and service evidence."""
    task_entity = str(coordinator.entry_data.get(CONF_AI_TASK_ENTITY, "") or "").strip()
    if coordinator.hass is None:
        return {
            "configured": bool(task_entity),
            "available": bool(task_entity),
            "availability_reason": None if task_entity else "ai_task_entity_not_configured",
        }
    evidence = (
        CapabilityDiscovery(
            coordinator.hass,
            coordinator.entry_data,
            coordinator.options,
        )
        .inspect()
        .ai
    )
    return {
        "configured": bool(task_entity),
        "available": evidence.supported,
        "availability_reason": evidence.issues[0] if evidence.issues else None,
    }


def _current_ai_recommendation(
    coordinator: EnergyPlannerCoordinator, *, fingerprint: str | None,
) -> dict[str, Any] | None:
    """Return exact or materially equivalent advice for the safe current plan."""
    # The caller computes this only for a configured provider and a safe plan.
    if fingerprint is None:
        return None
    recommendations = coordinator.store.data.get("ai_recommendations", [])
    if not isinstance(recommendations, list):
        return None
    provider = coordinator.entry_data.get(CONF_AI_TASK_ENTITY)
    plan_id = getattr(coordinator.data, "plan_id", None)
    for item in reversed(recommendations):
        if not isinstance(item, dict) or item.get(CONF_AI_TASK_ENTITY, provider) != provider:
            continue
        if item.get("plan_id") == plan_id and item.get("plan_fingerprint") == fingerprint:
            return item
    latest = recommendations[-1] if recommendations else None
    if (isinstance(latest, dict) and latest.get(CONF_AI_TASK_ENTITY, provider) == provider
            and _ai_recommendation_fingerprint(latest) == fingerprint):
        return latest
    return None


def _current_ai_pending(
    coordinator: EnergyPlannerCoordinator, *, fingerprint: str | None,
) -> dict[str, Any] | None:
    """Return pending metadata only when it belongs to the safe current plan."""
    # The caller computes this only for a configured provider and a safe plan.
    if fingerprint is None:
        return None
    if getattr(coordinator, "_ai_advice_pending_fingerprint", None) != fingerprint:
        return None
    return {
        "pending_reason": getattr(coordinator, "_ai_advice_pending_reason", None) or "request_in_flight",
    }


def _load_forecast_coverage_score(
    coordinator: EnergyPlannerCoordinator,
) -> float | None:
    """Return the current conservative-bound holdout coverage percentage."""
    model = coordinator.store.data.get("built_in_load_forecast", {})
    score, _source, _evaluated_at = _load_forecast_coverage_details(model)
    return score


def _load_forecast_coverage_details(
    model: Any,
) -> tuple[float | None, str, Any]:
    """Return the latest evaluated coverage score and its provenance."""
    if not isinstance(model, dict):
        return None, "unavailable", None
    latest_validation = model.get("last_training_validation", {})
    latest_score = _coverage_percent(latest_validation)
    if latest_score is not None:
        return latest_score, "latest_training_attempt", model.get("last_attempt_at")
    active_score = _coverage_percent(model.get("validation", {}))
    if active_score is not None:
        return active_score, "active_model", model.get("trained_at")
    return None, "unavailable", model.get("last_attempt_at") or model.get("trained_at")


def _coverage_percent(validation: Any) -> float | None:
    """Normalize a model validation coverage fraction to a percentage."""
    coverage = validation.get("upper_coverage") if isinstance(validation, dict) else None
    if not isinstance(coverage, int | float) or isinstance(coverage, bool):
        return None
    if not 0 <= float(coverage) <= 1:
        return None
    return round(float(coverage) * 100, 1)


def _load_forecast_coverage_attrs(
    coordinator: EnergyPlannerCoordinator,
) -> dict[str, Any]:
    """Return the safety threshold and explicit bypass state."""
    model = coordinator.store.data.get("built_in_load_forecast", {})
    model = model if isinstance(model, dict) else {}
    score, score_source, score_evaluated_at = _load_forecast_coverage_details(model)
    active_model_score = _coverage_percent(model.get("validation", {}))
    return {
        "required_threshold_percent": MIN_UPPER_COVERAGE * 100,
        "meets_threshold": None if score is None else score >= MIN_UPPER_COVERAGE * 100,
        "score_source": score_source,
        "score_evaluated_at": score_evaluated_at,
        "active_model_score_percent": active_model_score,
        "bypass_enabled": False,
        "bypass_applied_to_model": model.get("safety_gates_bypassed") is True,
        "model_status": model.get("status", "unknown"),
        "quality_failures": list(model.get("quality_failures", []))[:8]
        if isinstance(model.get("quality_failures"), list)
        else [],
    }


def _device_plan_for_asset(plan: EnergyPlan, asset: ActionAsset) -> dict[str, Any]:
    """Return the stored 24-hour device plan for an asset."""
    key_by_asset = {
        ActionAsset.DAIKIN: "climate",
        ActionAsset.ENPHASE: "enphase",
        ActionAsset.ENPHASE_EXPORT_LIMIT: "enphase_export_limit",
        ActionAsset.EV: "ev",
    }
    device_plan = plan.device_plans.get(key_by_asset[asset], {})
    return device_plan if isinstance(device_plan, dict) else {}


class ActiveVehicleSensor(PlannerStatusEntity, SensorEntity):
    """Expose resolved identity separately from the Auto/manual selector."""

    _attr_translation_key = "active_ev_vehicle"

    @property
    def native_value(self) -> str | None:
        profile = self.coordinator.vehicle_session.profile
        return profile["name"] if profile else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        session = self.coordinator.vehicle_session
        return {"detection_reason": session.reason, "vehicle_inputs_ready": session.allowed}
