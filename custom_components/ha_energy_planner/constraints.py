"""Hard-constraint validation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import Any

from .battery_policy import planning_limit
from .climate_inputs import finite
from .command_models import ev_action_wants_power
from .const import (
    CONF_BATTERY_MIN_SOC_PERCENT,
    CONF_DRY_RUN,
    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
    CONF_ENPHASE_MIN_SAVINGS,
    CONF_ENPHASE_PROFILE_MIN_HOLD_MINUTES,
    CONF_GRID_EXPORT_LIMIT_KW,
    CONF_HVAC_MIN_CYCLE_MINUTES,
    CONF_HVAC_PRECONDITION_WHILE_AWAY,
    CONF_OCCUPIED_TEMP_TOLERANCE_PERCENT,
    CONF_PLANNER_ENABLED,
)
from .export_limit_policy import area_safe
from .hvac_cycle import cycle_active
from .hvac_cycle import instant as cycle_instant
from .hvac_direction import fallback_direction, mode_allowed
from .models import (
    ActionAsset,
    ActionKind,
    ConstraintViolation,
    DecisionContext,
    EnergyPlan,
    InputHealth,
    OccupancyState,
    PlanAction,
    PlannerMode,
)
from .ownership import EnphaseProfileGuard, OwnershipState
from .safety import forced, strict_bool


class ConstraintValidator:
    """Validate shared planning and execution hard constraints."""

    def __init__(self, options: Mapping[str, Any]) -> None:
        """Initialize validator."""
        self.options = options

    def validate_plan(self, context: DecisionContext, plan: EnergyPlan) -> list[str]:
        """Return hard-constraint violations for a plan."""
        return [violation.code for violation in self.evaluate_plan(context, plan)]

    def evaluate_plan(self, context: DecisionContext, plan: EnergyPlan) -> list[ConstraintViolation]:
        """Return hard-constraint violations for a plan."""
        violations: list[ConstraintViolation] = []
        if context.input_health not in {InputHealth.HEALTHY, InputHealth.DEGRADED}:
            violations.append(_violation("input_health_unsafe", "Required inputs are stale, missing, or invalid."))
        battery_floor = float(self.options[CONF_BATTERY_MIN_SOC_PERCENT])
        if context.current_battery_soc_percent is not None and context.current_battery_soc_percent < battery_floor:
            violations.append(
                _violation(
                    "battery_soc_below_floor",
                    (
                        f"Current battery SOC {context.current_battery_soc_percent:.1f}% "
                        f"is below floor {battery_floor:.1f}%."
                    ),
                    ActionAsset.ENPHASE,
                )
            )
        if plan.actions and plan.mode == PlannerMode.DISABLED:
            violations.append(
                _violation(
                    "disabled_plan_must_not_generate_control_actions",
                    "Disabled plans must not emit control actions.",
                )
            )
        violations.extend(self._evaluate_grid_limits(context))
        return violations

    def _evaluate_grid_limits(self, context: DecisionContext) -> list[ConstraintViolation]:
        violations: list[ConstraintViolation] = []
        import_limit_kw = planning_limit(self.options)
        ev_evidence = getattr(context, "ev_evidence", {})
        import_limit_kw = min(import_limit_kw, float(ev_evidence.get("ai_grid_limit_kw", import_limit_kw)))
        other_ev_kw = float(ev_evidence.get("ai_other_ev_kw", 0))
        export_limit_kw = float(self.options[CONF_GRID_EXPORT_LIMIT_KW])
        import_exceeded = False
        export_exceeded = False
        for slot in context.slots:
            import_kw, export_kw = _projected_grid_flows_kw(slot)
            if import_kw is not None and other_ev_kw:
                import_kw += other_ev_kw
            if not import_exceeded and import_kw is not None and import_kw > import_limit_kw:
                violations.append(
                    _violation(
                        "grid_import_limit_exceeded",
                        f"Projected grid import {import_kw:.2f} kW exceeds limit {import_limit_kw:.2f} kW.",
                    )
                )
                import_exceeded = True
            if not export_exceeded and export_kw is not None and export_kw > export_limit_kw:
                violations.append(
                    _violation(
                        "grid_export_limit_exceeded",
                        f"Projected grid export {export_kw:.2f} kW exceeds limit {export_limit_kw:.2f} kW.",
                    )
                )
                export_exceeded = True
            if import_exceeded and export_exceeded:
                break
        return violations

    def validate_action(
        self,
        context: DecisionContext,
        plan: EnergyPlan,
        action: PlanAction,
        *,
        now: datetime,
        ownership: OwnershipState | None = None,
    ) -> list[str]:
        """Return hard-constraint violation codes for an action."""
        return [
            violation.code for violation in self.evaluate_action(context, plan, action, now=now, ownership=ownership)
        ]

    def evaluate_action(
        self,
        context: DecisionContext,
        plan: EnergyPlan,
        action: PlanAction,
        *,
        now: datetime,
        ownership: OwnershipState | None = None,
    ) -> list[ConstraintViolation]:
        """Validate a single action immediately before execution."""
        ownership = ownership or OwnershipState()
        violations: list[ConstraintViolation] = []
        if not strict_bool(self.options.get(CONF_PLANNER_ENABLED), default=False):
            violations.append(_action_violation(action, "planner_disabled", "Planner execution is disabled."))
        if strict_bool(self.options.get(CONF_DRY_RUN), default=True):
            violations.append(_action_violation(action, "dry_run_enabled", "Dry run is enabled."))
        if action.asset == ActionAsset.ENPHASE_EXPORT_LIMIT:
            if not self.options.get(CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED) or not area_safe(plan):
                violations.append(_action_violation(action, "export_limit_not_ready", "Export Limit is not ready."))
            if not action.execute_not_before <= now < action.execute_not_after:
                violations.append(_action_violation(action, "action_outside_execution_window", "Tariff block expired."))
            return violations
        if context.input_health not in {InputHealth.HEALTHY, InputHealth.DEGRADED}:
            violations.append(_action_violation(action, "input_health_not_healthy", "Required inputs are unsafe."))
        if not _action_window_contains(action, now):
            violations.append(
                _action_violation(action, "action_outside_execution_window", "Action is not currently due.")
            )
        if _plan_is_expired(plan, now):
            violations.append(_action_violation(action, "plan_expired", "Plan is older than the configured horizon."))
        # Plan-wide grid projections and unrelated asset constraints belong to
        # plan health, not to an individual command rejection. In particular,
        # a neutral Enphase restore must not be blamed for an existing grid
        # limit violation that it did not cause.
        if action.kind != ActionKind.RESTORE_AI:
            violations.extend(
                violation
                for violation in self.evaluate_plan(context, replace(plan, actions=[]))
                if violation.asset == action.asset
            )
        if action.asset == ActionAsset.ENPHASE:
            violations.extend(self._evaluate_enphase_action(action, now, ownership))
        manual_hvac_conflict = action.asset == ActionAsset.DAIKIN and (
            ownership.manual_hvac_override_active(now)
            or any(
                override.kind == "manual_hvac" and (override.expires_at is None or now < override.expires_at)
                for override in context.active_overrides
            )
        )
        if manual_hvac_conflict:
            violations.append(
                _action_violation(action, "manual_hvac_override_active", "Manual HVAC override is active.")
            )
        if action.asset == ActionAsset.DAIKIN and not manual_hvac_conflict:
            violations.extend(self._evaluate_hvac_action(context, action, now, ownership))
        if action.asset == ActionAsset.EV:
            violations.extend(self._evaluate_ev_action(context, action))
        return violations

    def _evaluate_enphase_action(
        self,
        action: PlanAction,
        now: datetime,
        ownership: OwnershipState,
    ) -> list[ConstraintViolation]:
        if action.kind not in {ActionKind.SET_PROFILE, ActionKind.RESTORE_AI}:
            return []
        violations: list[ConstraintViolation] = []
        if action.kind == ActionKind.SET_PROFILE:
            expected_savings = action.expected_cost_delta
            min_savings = float(self.options[CONF_ENPHASE_MIN_SAVINGS])
            if expected_savings is None or expected_savings < min_savings:
                violations.append(
                    _action_violation(
                        action,
                        "enphase_takeover_savings_below_threshold",
                        "Expected Enphase takeover savings are below the configured threshold.",
                    )
                )
        guard = EnphaseProfileGuard(
            min_hold=timedelta(minutes=int(self.options[CONF_ENPHASE_PROFILE_MIN_HOLD_MINUTES])),
            last_changed_at=ownership.enphase_profile_changed_at,
        )
        if guard.can_change(now) or forced(self.options, action.asset):
            return violations
        violations.append(
            _action_violation(
                action,
                "enphase_profile_hold_active",
                "Enphase profile minimum hold period has not elapsed.",
            )
        )
        return violations

    def _evaluate_ev_action(self, context: DecisionContext, action: PlanAction) -> list[ConstraintViolation]:
        violations: list[ConstraintViolation] = []
        if context.ev_connected is False:
            violations.append(
                _action_violation(
                    action,
                    "ev_not_connected",
                    "EV action cannot run while the vehicle is disconnected.",
                )
            )
        desired_soc = action.desired_state.get("target_soc_percent")
        if desired_soc is None:
            return violations
        if not 0.0 <= float(desired_soc) <= 100.0:
            violations.append(
                _action_violation(
                    action,
                    "ev_target_soc_outside_bounds",
                    f"EV target SOC {float(desired_soc):.1f}% is outside physical bounds.",
                )
            )
        if (
            not action.desired_state.get("keep_charger_on")
            and action.desired_state.get("charging_required_now") is not False
            and context.current_ev_soc_percent is not None
            and float(desired_soc) < context.current_ev_soc_percent
        ):
            violations.append(
                _action_violation(
                    action,
                    "ev_target_soc_below_current",
                    "EV target SOC is below current SOC.",
                )
            )
        return violations

    def _evaluate_hvac_action(
        self,
        context: DecisionContext,
        action: PlanAction,
        now: datetime,
        ownership: OwnershipState,
    ) -> list[ConstraintViolation]:
        violations: list[ConstraintViolation] = []
        desired_mode = action.desired_state.get("hvac_mode")
        if action.desired_state.get("weather_continuation"):
            from .weather_control import continuation_rejection, intent_rejection

            reason = continuation_rejection(context, now) or intent_rejection(
                action.desired_state,
                context.hvac_control.get("weather_safe_intent", {}),
                now,
                context.current_hvac_mode,
            )
            if reason is not None:
                violations.append(_action_violation(action, reason, "Weather continuation authority was lost."))
        if desired_mode in {"heat", "cool"} and not mode_allowed(self.options, desired_mode):
            violations.append(
                _action_violation(
                    action,
                    "preconditioning_mode_not_allowed",
                    "The current preconditioning mode does not permit this HVAC direction.",
                )
            )
        if context.occupancy_state == OccupancyState.UNKNOWN:
            return [
                _action_violation(
                    action,
                    "occupancy_unknown_for_hvac",
                    "HVAC action cannot run while occupancy is unknown.",
                )
            ]
        if action.desired_state.get("economic_policy_version") and (
            action.desired_state["economic_policy_version"] != 1
            or context.climate_engine.get("status") != "active"
            or action.desired_state.get("configuration_identity") != context.climate_inputs.get("identity")
            or action.desired_state.get("lifecycle_id") != context.climate_decision.get("lifecycle_id")
        ):
            violations.append(
                _action_violation(
                    action,
                    "economic_climate_authority_missing",
                    "Economic climate actions require current validated authority.",
                )
            )
        away_preconditioning_allowed = (
            context.occupancy_state == OccupancyState.AWAY
            and strict_bool(self.options.get(CONF_HVAC_PRECONDITION_WHILE_AWAY, False), default=False)
            and _is_verified_away_preconditioning_action(action)
        )
        if (
            context.occupancy_state == OccupancyState.AWAY
            and desired_mode != "off"
            and not away_preconditioning_allowed
        ):
            violations.append(
                _action_violation(
                    action,
                    "hvac_action_not_allowed_while_away",
                    "HVAC comfort action cannot run while all configured people are away.",
                )
            )
        lifecycle_continuation = _is_same_hvac_lifecycle(context, action, ownership)
        if (
            desired_mode in {"heat", "cool"}
            and not lifecycle_continuation
            and action.desired_state.get("phase") == "preconditioning"
            and not action.desired_state.get("economic_policy_version")
        ):
            deadline = action.desired_state.get("period_start")
            if not isinstance(deadline, datetime) or deadline.tzinfo is None:
                deadline = None
            peak = next((slot for slot in context.slots if slot.valid_at == deadline), None)
            direction = fallback_direction(
                context,
                self.options,
                context.climate_inputs.get("thermal_model", {}),
                peak,
            )
            if direction != desired_mode:
                label = "heating" if desired_mode == "heat" else "cooling"
                violations.append(
                    _action_violation(
                        action,
                        f"hvac_{label}_need_unproven",
                        f"Current room evidence does not justify fallback {label} acquisition.",
                    )
                )
        zone_coast_stop = bool(
            lifecycle_continuation
            and desired_mode == "off"
            and action.desired_state.get("zone_stop")
            and action.desired_state.get("phase") in {"pre_peak_coast", "peak_coast"}
        )
        if cycle_active(
            context.hvac_cycle,
            now,
            int(self.options[CONF_HVAC_MIN_CYCLE_MINUTES]),
            desired_mode,
            context.current_hvac_mode,
        ) or (
            cycle_instant(context.hvac_cycle.get("changed_at")) is None
            and not isinstance(context.hvac_cycle.get("pending"), dict)
            and desired_mode not in {None, "off", context.current_hvac_mode}
            and not lifecycle_continuation
            and _hvac_min_cycle_active(
                now,
                ownership,
                timedelta(minutes=int(self.options[CONF_HVAC_MIN_CYCLE_MINUTES])),
            )
        ):
            violations.append(
                _action_violation(
                    action,
                    "hvac_min_cycle_active",
                    "HVAC minimum cycle/rest period has not elapsed.",
                )
            )
        if (
            action.desired_state.get("suppress_automations")
            and not zone_coast_stop
            and not (
                _hvac_suppression_is_directionally_safe(
                    context,
                    desired_mode,
                    float(self.options[CONF_OCCUPIED_TEMP_TOLERANCE_PERCENT]),
                )
            )
        ):
            violations.append(
                _action_violation(
                    action,
                    "hvac_comfort_not_valid_for_suppression",
                    "HVAC automation suppression requires occupied comfort to remain valid.",
                )
            )
        target = action.desired_state.get("target_temperature")
        if action.desired_state.get("equipment_compensation"):
            from .zone_control import desired_fields

            room_target = finite(action.desired_state.get("precondition_target"))
            fields = (
                desired_fields(context, str(desired_mode), room_target, "preconditioning")
                if room_target is not None
                else {}
            )
            if (
                desired_mode != "cool"
                or action.desired_state.get("phase") != "preconditioning"
                or fields.get("equipment_compensation") is not True
                or not action.desired_state.get("zone_intent")
                or any(
                    action.desired_state.get(key) != fields.get(key)
                    for key in (
                        "target_temperature",
                        "zone_targets",
                        "zone_power",
                        "configured_zones_only",
                        "zone_stop",
                    )
                )
            ):
                violations.append(
                    _action_violation(
                        action,
                        "hvac_equipment_compensation_invalid",
                        "Equipment compensation requires current bounded room and airflow intent.",
                    )
                )
            else:
                target = room_target
        if (context.occupancy_state == OccupancyState.OCCUPIED or away_preconditioning_allowed) and target is not None:
            if context.occupied_temperature_low_c is None or context.occupied_temperature_high_c is None:
                violations.append(
                    _action_violation(
                        action,
                        "hvac_comfort_bounds_unavailable",
                        "Occupied HVAC comfort target helpers are unavailable.",
                    )
                )
            else:
                tolerance = float(self.options[CONF_OCCUPIED_TEMP_TOLERANCE_PERCENT]) / 100.0
                low = context.occupied_temperature_low_c * (1 - tolerance)
                high = context.occupied_temperature_high_c * (1 + tolerance)
                if not low <= float(target) <= high:
                    violations.append(
                        _action_violation(
                            action,
                            "hvac_target_outside_comfort_bounds",
                            "HVAC target temperature is outside the configured occupied comfort bounds.",
                        )
                    )
        return violations


def _violation(
    code: str,
    message: str,
    asset: ActionAsset | None = None,
) -> ConstraintViolation:
    return ConstraintViolation(code=code, message=message, asset=asset)


def _action_violation(action: PlanAction, code: str, message: str) -> ConstraintViolation:
    return ConstraintViolation(
        code=code,
        message=message,
        asset=action.asset,
        action_id=action.action_id,
    )


def _is_verified_away_preconditioning_action(action: PlanAction) -> bool:
    """Return whether an HVAC-on action carries a complete tariff lifecycle."""
    desired = action.desired_state
    phase = desired.get("phase")
    mode = desired.get("mode")
    period_start = desired.get("period_start")
    period_end = desired.get("period_end")
    precondition_end = desired.get("precondition_end")
    lifecycle_numbers = (
        desired.get("target_temperature"),
        desired.get("baseline_price"),
        desired.get("precondition_min_price_delta"),
        desired.get("suppression_min_price_delta"),
    )
    valid_numbers = all(
        isinstance(value, int | float) and not isinstance(value, bool) and isfinite(float(value))
        for value in lifecycle_numbers
    )
    valid_window = False
    if (
        isinstance(period_start, datetime)
        and period_start.tzinfo is not None
        and isinstance(period_end, datetime)
        and period_end.tzinfo is not None
        and isinstance(precondition_end, datetime)
        and precondition_end.tzinfo is not None
    ):
        valid_window = precondition_end <= period_start < period_end
    return bool(
        phase in {"preconditioning", "pre_peak_coast", "peak_coast"}
        and desired.get("hvac_mode") == mode
        and mode in {"heat", "cool"}
        and valid_numbers
        and desired.get("suppress_automations") is True
        and valid_window
        and "away_preconditioning_enabled" in action.hard_constraints
        and f"hvac_{phase}" in action.reason_codes
    )


def _is_same_hvac_lifecycle(
    context: DecisionContext,
    action: PlanAction,
    ownership: OwnershipState,
) -> bool:
    """Return whether an action continues the exact persisted tariff lifecycle."""
    persisted = context.hvac_control
    desired = action.desired_state
    lifecycle_phases = {"preconditioning", "pre_peak_coast", "peak_coast"}
    if not (
        ownership.planner_takeover_started_at is not None
        and ownership.hvac_control_phase in lifecycle_phases
        and desired.get("phase") in lifecycle_phases
        and persisted.get("phase") in lifecycle_phases
        and persisted.get("mode") in {"heat", "cool"}
        and desired.get("mode") == persisted.get("mode")
        and (
            desired.get("hvac_mode") == persisted.get("mode")
            or (
                desired.get("hvac_mode") == "off"
                and desired.get("zone_stop")
                and context.climate_inputs.get("zone_topology", {}).get("supported")
                and desired.get("zone_intent", {}).get("pairs") == context.climate_inputs["zone_topology"]["pairs"]
            )
        )
    ):
        return False
    if persisted.get("lifecycle_id") and desired.get("lifecycle_id"):
        return bool(persisted["lifecycle_id"] == desired["lifecycle_id"])
    return all(
        _lifecycle_datetime(persisted.get(key)) == _lifecycle_datetime(desired.get(key)) is not None
        for key in ("period_start", "period_end")
    )


def _lifecycle_datetime(value: Any) -> datetime | None:
    """Normalize stored and in-memory lifecycle timestamps for comparison."""
    parsed: datetime | None = None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _action_window_contains(action: PlanAction, now: datetime) -> bool:
    """HVAC phases and EV charging permission expire at their exclusive end."""
    exclusive = action.kind == ActionKind.SET_HVAC or ev_action_wants_power(action)
    return action.execute_not_before <= now <= action.execute_not_after and (
        not exclusive or now < action.execute_not_after
    )


def _plan_is_expired(plan: EnergyPlan, now: datetime) -> bool:
    return now > plan.created_at + timedelta(hours=plan.horizon_hours)


def _hvac_min_cycle_active(now: datetime, ownership: OwnershipState, min_cycle: timedelta) -> bool:
    if min_cycle <= timedelta(0) or ownership.planner_takeover_started_at is None:
        return False
    return now < ownership.planner_takeover_started_at + min_cycle


def _hvac_suppression_is_directionally_safe(
    context: DecisionContext,
    desired_mode: Any,
    tolerance_percent: float,
) -> bool:
    """Return whether direct HVAC control moves away from a dangerous extreme."""
    if (
        context.current_hvac_temperature_c is None
        or context.occupied_temperature_low_c is None
        or context.occupied_temperature_high_c is None
    ):
        return False
    tolerance = tolerance_percent / 100.0
    low = context.occupied_temperature_low_c * (1 - tolerance)
    high = context.occupied_temperature_high_c * (1 + tolerance)
    from .zone_temperature import control_temperature

    temperature = (
        control_temperature(context, str(desired_mode))
        if context.climate_inputs.get("zone_topology", {}).get("supported")
        else context.current_hvac_temperature_c
    )
    if temperature is None:
        return False
    current = float(temperature)
    if desired_mode == "heat":
        return current <= high
    if desired_mode == "cool":
        return current >= low
    if desired_mode == "off":
        return context.occupancy_state == OccupancyState.AWAY
    return low <= current <= high


def _projected_grid_flows_kw(slot: Any) -> tuple[float | None, float | None]:
    flexible_load_kw = max(float(slot.projected_ev_load_kw or 0.0), 0.0) + max(
        float(slot.projected_hvac_load_kw or 0.0),
        0.0,
    )
    expected_load_kw = slot.baseline_load_forecast_kw
    upper_load_kw = getattr(slot, "baseline_load_forecast_upper_kw", None)
    expected_pv_kw = slot.pv_forecast_kw
    lower_pv_kw = getattr(slot, "pv_forecast_lower_kw", None)
    if expected_load_kw is None or expected_pv_kw is None:
        return None, None
    conservative_import_kw = (
        float(upper_load_kw if upper_load_kw is not None else expected_load_kw)
        + flexible_load_kw
        - float(lower_pv_kw if lower_pv_kw is not None else expected_pv_kw)
    )
    expected_net_kw = float(expected_load_kw) + flexible_load_kw - float(expected_pv_kw)
    # Planned battery behavior improves the estimate. It cannot be required to
    # absorb surplus or offset demand for admitting another device acquisition.
    export_kw = max(-expected_net_kw, 0.0)
    if (confirmed_cap := getattr(slot, "confirmed_export_cap_kw", None)) is not None:
        export_kw = min(export_kw, confirmed_cap)
    return max(conservative_import_kw, 0.0), export_kw
