"""Typed data contracts for Energy Planner."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, NotRequired, TypedDict


@dataclass(frozen=True, slots=True)
class AIEvidence:
    """Fixed input limits and separately renewable live meter freshness."""

    fixed_until: datetime | None = None
    meter_until: datetime | None = None


class VehicleDetection(StrEnum):
    """Reason for the current tracked vehicle selection."""

    WAITING = "waiting_for_vehicle"
    RECONNECT = "waiting_for_vehicle_disconnect"
    CONFLICT = "conflicting_vehicle_power"
    MULTIPLE = "multiple_vehicles_connected"
    UNKNOWN = "vehicle_evidence_unknown"
    CHARGER_UNKNOWN = "charger_connection_unknown"
    MANUAL = "manual"
    SELECTED = "selected_manually"
    REMOVED = "vehicle_removed"
    UNPLUGGED = "unplugged"
    AUTO = "detected_automatically"
    INPUTS_MISSING = "vehicle_soc_or_target_unavailable"


class OccupancyState(StrEnum):
    """Known occupancy states."""

    OCCUPIED = "occupied"
    AWAY = "away"
    UNKNOWN = "unknown"


class InputHealth(StrEnum):
    """Input health classification."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNSAFE = "unsafe"


class PlannerMode(StrEnum):
    """Global execution mode."""

    DISABLED = "DISABLED"
    DRY_RUN = "DRY_RUN"
    ACTIVE_HEALTHY = "ACTIVE_HEALTHY"
    ACTIVE_DEGRADED = "ACTIVE_DEGRADED"
    MANUAL_HVAC_OVERRIDE = "MANUAL_HVAC_OVERRIDE"
    FAILSAFE_RESTORE = "FAILSAFE_RESTORE"


class ActionAsset(StrEnum):
    """Controllable asset classes."""

    ENPHASE = "enphase"
    ENPHASE_EXPORT_LIMIT = "enphase_export_limit"
    DAIKIN = "daikin"
    EV = "ev"


class ActionKind(StrEnum):
    """Supported plan action kinds."""

    SET_EXPORT_LIMIT = "set_export_limit"
    DISABLE_EXPORT_LIMIT = "disable_export_limit"
    RESTORE_EXPORT_LIMIT = "restore_export_limit"
    SET_PROFILE = "set_profile"
    RESTORE_AI = "restore_ai"
    SET_HVAC = "set_hvac"
    RELEASE_HVAC = "release_hvac"
    EV_START = "ev_start"
    EV_STOP = "ev_stop"
    EV_SCHEDULE = "ev_schedule"


class OutcomeResult(StrEnum):
    """Execution result values."""

    PENDING = "pending"
    APPLIED = "applied"
    SKIPPED = "skipped"
    REJECTED = "rejected"
    FAILED = "failed"
    RESTORED = "restored"


@dataclass(slots=True)
class ForecastPoint:
    """Normalized forecast point."""

    issued_at: datetime
    valid_at: datetime
    source: str
    value: float
    unit: str
    confidence: float | None
    fresh_until: datetime


@dataclass(slots=True)
class Override:
    """Planner override state."""

    kind: str
    source: str
    expires_at: datetime | None
    reason: str


@dataclass(slots=True)
class DecisionSlot:
    """Timestamped decision interval, including partial current/tail intervals."""

    valid_at: datetime
    import_price: float | None
    export_price: float | None
    pv_forecast_kw: float | None
    baseline_load_forecast_kw: float | None
    projected_ev_load_kw: float = 0.0
    projected_hvac_load_kw: float = 0.0
    outdoor_temperature_forecast_c: float | None = None
    occupied: bool | None = None
    pv_forecast_lower_kw: float | None = None
    baseline_load_forecast_upper_kw: float | None = None
    carbon_intensity_g_per_kwh: float | None = None
    end_at: datetime | None = None
    projected_battery_kw: float = 0.0
    projected_battery_soc_percent: float | None = None
    planned_battery_profile: str | None = None
    confirmed_export_cap_kw: float | None = None
    expected_ev_kw: float | None = None
    expected_hvac_kw: float | None = None
    expected_ev_until: datetime | None = None
    upper_hvac_kw: float = 0.0

    @property
    def expected_ev_load_kw(self) -> float:
        """Exclude reservations that are only protecting grid headroom."""
        return self.projected_ev_load_kw if self.expected_ev_kw is None else self.expected_ev_kw

    @property
    def expected_hvac_load_kw(self) -> float:
        """Exclude HVAC snapshots with no corresponding forecast window."""
        return self.projected_hvac_load_kw if self.expected_hvac_kw is None else self.expected_hvac_kw

    def project_load(self, *, ev_kw: float = 0, hvac_kw: float = 0, reserve_only: bool = False) -> None:
        """Keep unbounded headroom reservations separate from scheduled demand."""
        if ev_kw > 0:
            expected = self.expected_ev_load_kw
            self.expected_ev_kw = expected if reserve_only else max(expected, ev_kw)
            self.projected_ev_load_kw = max(self.projected_ev_load_kw, ev_kw)
        if hvac_kw > 0:
            expected = self.expected_hvac_load_kw
            self.expected_hvac_kw = expected if reserve_only else max(expected, hvac_kw)
            self.projected_hvac_load_kw = max(self.projected_hvac_load_kw, hvac_kw)


@dataclass(slots=True)
class DaylightWindow:
    """Local sunrise-to-sunset window expressed as absolute instants."""

    start: datetime
    end: datetime


class DischargeTrial(TypedDict):
    """Incremental dollars and directional energy in kWh for one forecast."""

    benefit: float
    battery: float
    grid: float


class BatteryExportWindow(TypedDict):
    """One simulated discharge against the preceding prefix of the plan."""

    start: str
    end: str
    net_grid_kw: float
    battery_discharge_kw: float
    net_grid_kwh: float
    battery_to_grid_kwh: float
    start_soc_percent: float
    end_soc_percent: float
    floor_percent: float
    feed_in: float
    operation: NotRequired[str]
    expected_direction_kw: NotRequired[float]
    expected_household_net_kw: NotRequired[float]
    target_soc_percent: NotRequired[int]
    bill_delta: NotRequired[float]
    wear_delta: NotRequired[float]
    grid_import_kwh: NotRequired[float]
    purchase_cost: NotRequired[float]
    import_price: NotRequired[float]
    avoided_import_cost: NotRequired[float]
    interval_count: NotRequired[int]
    intervals: NotRequired[list[dict[str, Any]]]
    dispatch_trials: NotRequired[list[DischargeTrial]]
    import_limit_conflict: bool
    possible_displaced_pv_credit: float
    gross_revenue: float
    incremental_revenue: float
    replacement_import_cost: float
    terminal_cost: float
    incremental_wear: float
    uncertainty_cost: float
    net_benefit: float
    confidence: float
    reason: str


class BatteryExportAdvice(TypedDict):
    """Local estimate only. Withheld comparisons have no financial figures."""

    status: Literal["withheld", "retain", "planned"]
    reason: str
    execution_blocker: str
    realised_benefit: None
    windows: list[BatteryExportWindow]
    timing: NotRequired[Literal["now", "later", "retain"]]
    normal_grid_bill: NotRequired[float]
    planned_grid_bill: NotRequired[float]
    coverage_hours: NotRequired[float]
    coverage_shortfall_hours: NotRequired[float]
    deliverable_kwh: NotRequired[float]
    incumbent_gain: NotRequired[float]
    incremental_wear: NotRequired[float]
    current_soc_percent: NotRequired[float]
    high_solar_net_benefit: NotRequired[float]
    residual_value: NotRequired[float]
    baseline_cost: NotRequired[float]
    baseline_end_soc_percent: NotRequired[float]
    scenario_end_soc_percent: NotRequired[float]
    terminal_value_per_kwh: NotRequired[float]
    net_benefit: NotRequired[float]
    central_net_benefit: NotRequired[float]
    conservative_net_benefit: NotRequired[float]
    risk_adjusted_cost: NotRequired[float]
    immediate_trial: NotRequired[BatteryExportWindow]
    discharge: NotRequired[BatteryExportWindow]


class BatteryExportEvidence(TypedDict, total=False):
    """Read-only observations and blockers for the battery comparison."""

    reserve: float
    earliest_schedule: datetime
    schedule_ready: list[str]
    incumbent: dict[str, Any]
    schedule_inventory: dict[str, Any]
    schedule_zone: str
    schedule_blocker: str
    active_discharge_end: datetime
    soc_stale: bool
    profile_stale: bool
    profile_unsettled: bool
    invalid_soc_unit: bool
    load_excludes_ev: bool
    load_excludes_hvac: bool
    gateway_unsettled: bool
    gateway_cap_kw: float | None
    extension_unsafe: bool
    extension_confidence: float
    projection_failed: bool
    profile_conflict: bool
    other_ev_kw: float
    grid_limit_kw: float


@dataclass(slots=True)
class DecisionContext:
    """Planner input context for a rolling horizon."""

    created_at: datetime
    plan_id: str
    slots: list[DecisionSlot]
    current_battery_soc_percent: float | None
    current_ev_soc_percent: float | None
    occupancy_state: OccupancyState
    input_health: InputHealth
    current_enphase_profile: str | None = None
    enphase_ai_profile: str | None = None
    enphase_arbitrage_profile: str | None = None
    enphase_self_consumption_profile: str | None = None
    enphase_full_backup_profile: str | None = None
    current_hvac_mode: str | None = None
    current_hvac_temperature_c: float | None = None
    current_hvac_power_kw: float | None = None
    current_outdoor_temperature_c: float | None = None
    ev_policy_allowed: bool = True
    ev_detection_reason: VehicleDetection | None = None
    ev_vehicle_id: str | None = None
    ev_session_generation: int | None = None
    ev_connected: bool | None = None
    ev_charging: bool | None = None
    ev_target_soc_percent: float | None = None
    ev_ready_by: str | None = None
    occupied_temperature_low_c: float | None = None
    occupied_temperature_high_c: float | None = None
    active_overrides: list[Override] = field(default_factory=list)
    hvac_control: dict[str, Any] = field(default_factory=dict)
    hvac_cycle: dict[str, Any] = field(default_factory=dict)
    hvac_tariff_slots: list[DecisionSlot] | None = None
    climate_zone_entities: list[str] = field(default_factory=list)
    input_issues: list[str] = field(default_factory=list)
    forecast_confidence: float = 1.0
    forecast_confidence_by_source: dict[str, float] = field(default_factory=dict)
    local_timezone: str = "UTC"
    daylight_windows: list[DaylightWindow] = field(default_factory=list)
    climate_inputs: dict[str, Any] = field(default_factory=dict)
    climate_engine: dict[str, Any] = field(default_factory=dict)
    climate_decision: dict[str, Any] = field(default_factory=dict)
    climate_legacy_decision: dict[str, Any] = field(default_factory=dict)
    weather_evidence: dict[str, Any] = field(default_factory=dict)
    ev_evidence: dict[str, Any] = field(default_factory=dict)
    export_limit: dict[str, Any] = field(default_factory=dict)
    battery_export_evidence: BatteryExportEvidence = field(default_factory=BatteryExportEvidence)
    dry_during_provisional_off_start: bool = False
    ai_results: list[dict[str, str]] = field(default_factory=list)
    ai_previous_windows: list[dict[str, Any]] = field(default_factory=list)
    ai_last_rejection: str | None = None
    ai_power_kw: dict[str, float | None] = field(default_factory=dict)
    ai_forecast_errors: dict[str, float | None] = field(default_factory=dict)

    @property
    def ev_charging_for_planning(self) -> bool | None:
        """Use measured draw before the switch and raw confirmation states."""
        if self.ev_evidence.get("measured_charging") is True:
            return True
        return False if self.ev_evidence.get("start_control_off") is True else self.ev_charging


@dataclass(slots=True)
class PlanAction:
    """A planned action eligible for future execution."""

    action_id: str
    plan_id: str
    execute_not_before: datetime
    execute_not_after: datetime
    asset: ActionAsset
    kind: ActionKind
    desired_state: dict[str, Any]
    hard_constraints: list[str]
    reason_codes: list[str]
    expected_cost_delta: float | None
    confidence: float


@dataclass(slots=True)
class ActionOutcome:
    """Compact execution/audit result."""

    action_id: str
    attempted_at: datetime
    result: OutcomeResult
    reason: str
    pre_state: dict[str, Any]
    post_state: dict[str, Any]
    plan_id: str
    asset: str | None = None
    kind: str | None = None
    service_target: str | None = None
    desired_state: dict[str, Any] | None = None
    command_sent: bool | None = None
    capability_issues: list[str] = field(default_factory=list)
    ev_start_dispatched_at: datetime | None = None
    decision_source: str | None = None


@dataclass(slots=True)
class ConstraintViolation:
    """A hard-constraint violation detected during planning or execution."""

    code: str
    message: str
    asset: ActionAsset | None = None
    action_id: str | None = None
    blocking: bool = True


@dataclass(slots=True)
class EnergyPlan:
    """Current deterministic energy plan."""

    plan_id: str
    created_at: datetime
    horizon_hours: int
    interval_minutes: int
    status: str
    health: InputHealth
    mode: PlannerMode
    summary: str
    confidence: float
    estimated_daily_cost: float | None
    actions: list[PlanAction]
    preview: list[dict[str, Any]]
    input_issues: list[str] = field(default_factory=list)
    device_plans: dict[str, Any] = field(default_factory=dict)
    decision_audit: dict[str, Any] = field(default_factory=dict)
    rejected_actions: list[dict[str, Any]] = field(default_factory=list)
    timeline_card: list[dict[str, Any]] = field(default_factory=list)
    confidence_breakdown: dict[str, Any] = field(default_factory=dict)
    estimated_cost_horizon_hours: float | None = None
    control_area_health: dict[str, Any] = field(default_factory=dict)

    @property
    def next_action(self) -> PlanAction | None:
        """Return the earliest planned action."""
        if not self.actions:
            return None
        return min(self.actions, key=lambda action: action.execute_not_before)


def to_jsonable(value: Any) -> Any:
    """Convert dataclass and datetime values to Store-friendly structures."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, StrEnum):
        return str(value)
    if isinstance(value, list):
        return [to_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {key: to_jsonable(item) for key, item in value.items()}
    if hasattr(value, "__dataclass_fields__"):
        return to_jsonable(asdict(value))
    return value
