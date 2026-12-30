"""Pure HVAC lifecycle policy with explicit options and thermal model inputs."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from math import ceil, isfinite
from typing import Any

from .const import (
    CONF_HVAC_MIN_CYCLE_MINUTES,
    CONF_HVAC_POLICY,
    CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY,
    CONF_HVAC_PRECONDITION_LEAD_MINUTES,
    CONF_HVAC_PRECONDITION_MIN_PRICE_DELTA,
    CONF_HVAC_PRECONDITION_WHILE_AWAY,
    CONF_HVAC_SUPPRESSION_MIN_PRICE_DELTA,
    CONF_PLANNING_INTERVAL_MINUTES,
)
from .forecasts import import_interval_status
from .hvac_direction import fallback_direction, mode_allowed
from .models import (
    ActionAsset,
    ActionKind,
    DecisionContext,
    InputHealth,
    OccupancyState,
    PlanAction,
)
from .planner_confidence import _confidence_rejection_reason, confidence_from_context
from .planner_values import finite_float as _finite_number
from .planning_grid import slot_end, slot_hours
from .safety import strict_bool
from .thermal_learning import bounded_lead_slots, timing
from .thermal_learning import rate as learned_rate
from .thermal_model import (
    thermal_active_temperature_rate_c_per_hour,
    thermal_hvac_load_kw,
    thermal_model_summary,
)
from .weather_control import bound_weather_actions, continuation_rejection, weather_degraded
from .zone_control import desired_fields, shared_room_at_limit
from .zone_temperature import bounds, comfort_breached, control_temperature, feedback_missing, temperatures
from .zone_temperature import target_reached as rooms_reached

HVAC_PRECONDITION_PROJECTED_LOAD_KW = 1.0
THERMAL_SHIFT_FALLBACK_DRIFT_C_PER_HOUR = 0.5


class HVACPlanningPolicy:
    """Calculate climate actions and projections without coordinator or Store state."""

    def __init__(self, options: Mapping[str, Any], thermal_model: Mapping[str, Any]) -> None:
        self.options = options
        self.thermal_model = dict(thermal_model)
        if not strict_bool(options.get("hvac_thermal_learning_enabled"), default=True):
            # Disabling temperature adaptation must not discard measured watts.
            self.thermal_model.update(enabled=False, learning_enabled=False)
            for key in (
                "active_heat_rate_c_per_hour",
                "active_cool_rate_c_per_hour",
                "passive_indoor_drift_c_per_hour",
            ):
                self.thermal_model.pop(key, None)

    @staticmethod
    def _hvac_away_off_action(
        context: DecisionContext,
        execute_not_before: datetime,
        execute_not_after: datetime,
    ) -> PlanAction:
        """Return the conservative immediate away HVAC action."""
        return PlanAction(
            action_id=f"{context.plan_id}-hvac-away-off",
            plan_id=context.plan_id,
            execute_not_before=execute_not_before,
            execute_not_after=execute_not_after,
            asset=ActionAsset.DAIKIN,
            kind=ActionKind.SET_HVAC,
            desired_state={"hvac_mode": "off"},
            hard_constraints=["occupancy_away", "manual_hvac_override_inactive"],
            reason_codes=["away_hvac_policy"],
            expected_cost_delta=None,
            confidence=confidence_from_context(context),
        )

    def permits_estimated_preparation(self, context: DecisionContext) -> bool:
        """Use the same prerequisites for local acquisition and retention."""
        return (
            context.input_health == InputHealth.HEALTHY
            and context.climate_inputs.get("power_source_type") == "estimated"
            and self.options.get(CONF_HVAC_POLICY) == "automatic"
        )

    def tariff_preparation(self, context: DecisionContext, *, retaining: bool = False) -> PlanAction | None:
        """Return only the current preparation, excluding coast and release."""
        now = context.created_at
        interval = timedelta(minutes=int(self.options[CONF_PLANNING_INTERVAL_MINUTES]))
        # An Amber update may arrive after the clock crosses the price boundary.
        # Forecast-only integrations without a live interval retain their existing checks.
        live = context.climate_inputs.get("import_interval", {})
        current = _finite_number(context.slots[0].import_price) if context.slots else None
        valid, end = import_interval_status(live, now, current)
        if not retaining and not valid:
            _hvac_reject(context, "import_interval_pending", {})
            return None
        # On the private projection copy, require the peak to justify both
        # the original preparation price and what cooling or heating costs now.
        baseline = _finite_number(context.hvac_control.get("baseline_price"))
        if baseline is not None and current is not None:
            context.hvac_control["baseline_price"] = max(baseline, current)
        actions = self._hvac_lifecycle_actions(context, now, now + interval)
        if not actions or actions[0].desired_state.get("phase") != "preconditioning":
            return None
        action = actions[0]
        if not retaining and end is not None:
            action.execute_not_after = min(action.execute_not_after, end)
        if shared_room_at_limit(context, action.desired_state):
            _hvac_reject(context, "shared_room_margin", {})
            return None
        return action

    def _hvac_lifecycle_actions(
        self,
        context: DecisionContext,
        execute_not_before: datetime,
        execute_not_after: datetime,
    ) -> list[PlanAction]:
        """Apply bounded advisory-weather policy to the existing lifecycle."""
        return bound_weather_actions(
            context, self.options, self._lifecycle_actions(context, execute_not_before, execute_not_after)
        )

    def _lifecycle_actions(
        self,
        context: DecisionContext,
        execute_not_before: datetime,
        execute_not_after: datetime,
    ) -> list[PlanAction]:
        """Plan precondition, peak-coast, and release lifecycle actions."""
        context.climate_legacy_decision = {}
        active = dict(context.hvac_control or {})
        if active.get("economic_policy_version"):
            return []
        now = context.created_at
        if active.get("mode") in {"heat", "cool"} and not mode_allowed(self.options, active["mode"]):
            return [
                self._hvac_release_action(
                    context,
                    now,
                    now + timedelta(minutes=int(self.options[CONF_PLANNING_INTERVAL_MINUTES])),
                    "hvac_preconditioning_mode_changed",
                )
            ]
        if feedback_missing(context):
            _hvac_reject(context, "zone_temperature_unavailable", {})
            return (
                [
                    self._hvac_release_action(
                        context,
                        now,
                        now + timedelta(minutes=int(self.options[CONF_PLANNING_INTERVAL_MINUTES])),
                        "hvac_required_evidence_lost",
                    )
                ]
                if active
                else []
            )
        low = context.occupied_temperature_low_c
        high = context.occupied_temperature_high_c
        current = control_temperature(context, str(active.get("mode", "")))
        interval = timedelta(minutes=int(self.options[CONF_PLANNING_INTERVAL_MINUTES]))
        released_until = _datetime_value(active.get("released_until"))
        if released_until is not None and set(active) == {"released_until"}:
            # A hold survives release, but does not represent actuator ownership.
            # Resolve it before comfort/override checks can emit another release.
            if now < released_until:
                _hvac_reject(context, "release_hold", {"until": released_until.isoformat()})
                return []
            active = {}

        active_override = any(
            override.kind == "manual_hvac" and (override.expires_at is None or now < override.expires_at)
            for override in context.active_overrides
        )
        if active_override:
            return [self._hvac_release_action(context, now, now + interval, "manual_hvac_override")] if active else []

        if active.get("required_evidence_lost"):
            return [
                self._hvac_release_action(
                    context,
                    now,
                    now + interval,
                    "hvac_required_evidence_lost",
                )
            ]

        if (
            active.get("phase") in {"preconditioning", "pre_peak_coast", "peak_coast"}
            and _confidence_rejection_reason(ActionAsset.DAIKIN, context, self.options) is not None
            and not (weather_degraded(context) and continuation_rejection(context, now) is None)
        ):
            return [
                self._hvac_release_action(
                    context,
                    now,
                    now + interval,
                    (
                        continuation_rejection(context, now)
                        if weather_degraded(context)
                        else "hvac_confidence_below_threshold"
                    )
                    or "hvac_confidence_below_threshold",
                )
            ]

        precondition_while_away = strict_bool(
            self.options.get(CONF_HVAC_PRECONDITION_WHILE_AWAY, False),
            default=False,
        )
        away_off_ownership_active = bool(
            active.get("phase") == "away_off" and context.occupancy_state == OccupancyState.AWAY
        )
        away_off_started_at = _datetime_value(active.get("started_at")) if away_off_ownership_active else None
        if active.get("phase") == "away_off" and context.occupancy_state == OccupancyState.OCCUPIED:
            return [self._hvac_release_action(context, now, now + interval, "hvac_occupancy_returned")]
        if away_off_ownership_active and precondition_while_away:
            # Away-off is stable planner ownership, not an active tariff
            # lifecycle. Keep it when no candidate exists, but allow a newly
            # qualifying away-preconditioning window to replace it directly.
            active = {}
        occupancy_allows_preconditioning = context.occupancy_state == OccupancyState.OCCUPIED or (
            context.occupancy_state == OccupancyState.AWAY and precondition_while_away
        )
        if low is None or high is None or current is None or not occupancy_allows_preconditioning:
            return (
                [self._hvac_release_action(context, now, now + interval, "hvac_required_evidence_lost")]
                if active
                else []
            )
        # Owned cycles hand back control outside the comfort band.
        # Use the scheduled boundaries as well as the persisted phase so a
        # stale preconditioning record cannot bypass comfort protection in coast.
        active_period_start = _datetime_value(active.get("period_start"))
        active_precondition_end = _datetime_value(active.get("precondition_end")) or active_period_start
        preconditioning_now = (
            active.get("phase") == "preconditioning"
            and active_period_start is not None
            and active_precondition_end is not None
            and now < min(active_period_start, active_precondition_end)
        )
        coasting = active.get("phase") in {"pre_peak_coast", "peak_coast"} or (active and not preconditioning_now)
        comfort_boundary_breached = comfort_breached(context, str(active.get("mode", "")), coasting=bool(coasting))
        if comfort_boundary_breached and active:
            active_end = _datetime_value(active.get("period_end"))
            return [
                self._hvac_release_action(
                    context,
                    now,
                    now + interval,
                    "hvac_comfort_handoff",
                    released_until=active_end,
                )
            ]

        released_until = _datetime_value(active.get("released_until"))
        if released_until is not None and now < released_until:
            _hvac_reject(context, "release_hold", {"until": released_until.isoformat()})
            return []

        if active:
            period_start = _datetime_value(active.get("period_start"))
            period_end = _datetime_value(active.get("period_end"))
            baseline = _finite_number(active.get("baseline_price"))
            persisted_precondition_delta = _finite_number(active.get("precondition_min_price_delta"))
            persisted_suppression_delta = _finite_number(active.get("suppression_min_price_delta"))
            precondition_delta = (
                float(self.options[CONF_HVAC_PRECONDITION_MIN_PRICE_DELTA])
                if persisted_precondition_delta is None
                else persisted_precondition_delta
            )
            suppression_delta = (
                float(self.options[CONF_HVAC_SUPPRESSION_MIN_PRICE_DELTA])
                if persisted_suppression_delta is None
                else persisted_suppression_delta
            )
            if period_start is None or period_end is None or baseline is None or now >= period_end:
                return [self._hvac_release_action(context, now, now + interval, "hvac_expensive_period_ended")]
            configuration = active.get("configuration_identity")
            # Older cycles may predate the configuration fingerprint.
            if int(self.options[CONF_HVAC_PRECONDITION_LEAD_MINUTES]) <= 0 or (
                isinstance(configuration, str)
                and configuration.startswith("legacy:")
                and configuration != _legacy_configuration_id(context, self.options)
            ):
                return [self._hvac_release_action(context, now, now + interval, "hvac_configuration_changed")]
            if now < period_start and not _persisted_hvac_period_qualifies(
                context,
                period_start,
                period_end,
                baseline,
                precondition_delta,
                suppression_delta,
            ):
                return [self._hvac_release_action(context, now, now + interval, "hvac_tariff_period_changed")]
            current_slot = context.slots[0] if context.slots else None
            if current_slot is None or current_slot.import_price is None:
                return [self._hvac_release_action(context, now, now + interval, "hvac_tariff_evidence_lost")]
            if now >= period_start and float(current_slot.import_price) < baseline + suppression_delta:
                return [self._hvac_release_action(context, now, now + interval, "hvac_expensive_period_ended")]
            mode = str(active.get("mode") or "")
            if mode not in {"heat", "cool"}:
                return [self._hvac_release_action(context, now, now + interval, "hvac_mode_evidence_lost")]
            if not _tariff_evidence_covers_period(context, period_end, interval):
                return [self._hvac_release_action(context, now, now + interval, "hvac_tariff_evidence_lost")]
            precondition_end = _datetime_value(active.get("precondition_end")) or period_start
            context.climate_legacy_decision["thermal_timing"] = timing(
                context,
                self.options,
                mode,
                self.thermal_model,
                available_minutes=max((precondition_end - now).total_seconds() / 60, 0),
            )
            target_reached = rooms_reached(
                context, mode, float(active.get("precondition_target") or (high if mode == "heat" else low))
            )
            if active.get("phase") in {"pre_peak_coast", "peak_coast"} or target_reached:
                precondition_end = min(precondition_end, now)
            phase = (
                "peak_coast"
                if now >= period_start
                else "pre_peak_coast"
                if now >= precondition_end
                else "preconditioning"
            )
            target = (
                float(low if mode == "heat" else high)
                if phase in {"pre_peak_coast", "peak_coast"}
                else float(high if mode == "heat" else low)
            )
            precondition_target = float(high if mode == "heat" else low)
            coast_target = float(low if mode == "heat" else high)
            projected_precondition_end_temperature = _finite_number(
                active.get("projected_precondition_end_temperature")
            )
            if projected_precondition_end_temperature is None:
                projected_precondition_end_temperature = (
                    precondition_target
                    if thermal_active_temperature_rate_c_per_hour(self.thermal_model, mode)
                    else coast_target
                )
            if phase == "preconditioning":
                self._project_active_hvac_slots(
                    context,
                    phase=phase,
                    mode=mode,
                    active_until=precondition_end,
                    comfort_boundary=coast_target,
                )
                self._project_hvac_coast_slots(
                    context,
                    mode=mode,
                    coast_started_at=precondition_end,
                    active_until=period_end,
                    starting_temperature=projected_precondition_end_temperature,
                    comfort_boundary=coast_target,
                    room_temperatures={
                        zone: row["predicted_finishing_temperature"]
                        for zone, row in context.climate_legacy_decision["thermal_timing"]["zones"].items()
                    },
                )
            else:
                self._project_active_hvac_slots(
                    context,
                    phase=phase,
                    mode=mode,
                    active_until=period_end,
                    comfort_boundary=coast_target,
                )
            common: dict[str, Any] = {
                "lifecycle_id": active.get("lifecycle_id"),
                "phase_transition_reason": "target_reached"
                if target_reached and preconditioning_now
                else active.get("phase_transition_reason"),
                "period_start": period_start,
                "period_end": period_end,
                "precondition_end": precondition_end,
                "baseline_price": baseline,
                "precondition_min_price_delta": precondition_delta,
                "suppression_min_price_delta": suppression_delta,
                "precondition_target": _finite_number(active.get("precondition_target")) or precondition_target,
                "coast_target": _finite_number(active.get("coast_target")) or coast_target,
                "projected_precondition_end_temperature": (
                    projected_precondition_end_temperature
                    if context.climate_legacy_decision.get("thermal_timing", {}).get("finishing_temperature_known")
                    else None
                ),
            }
            actions = [
                self._hvac_control_action(
                    context,
                    now,
                    now + interval,
                    phase=phase,
                    mode=mode,
                    target=target,
                    **common,
                )
            ]
            if phase == "preconditioning" and precondition_end < period_start:
                actions.append(
                    self._hvac_control_action(
                        context,
                        precondition_end,
                        precondition_end + interval,
                        phase="pre_peak_coast",
                        mode=mode,
                        target=coast_target,
                        **common,
                    )
                )
            if phase in {"preconditioning", "pre_peak_coast"}:
                actions.append(
                    self._hvac_control_action(
                        context,
                        period_start,
                        period_start + interval,
                        phase="peak_coast",
                        mode=mode,
                        target=coast_target,
                        **common,
                    )
                )
            actions.append(
                self._hvac_release_action(
                    context,
                    period_end,
                    period_end + interval,
                    "hvac_expensive_period_ended",
                )
            )
            return actions

        earliest_start = None
        allow_immediate_start = False
        if context.occupancy_state == OccupancyState.AWAY:
            minimum_cycle = timedelta(minutes=int(self.options[CONF_HVAC_MIN_CYCLE_MINUTES]))
            if away_off_ownership_active:
                earliest_start = (away_off_started_at or now) + minimum_cycle
            else:
                # This plan will first acquire away-off ownership now, so a
                # later start must respect the rest period that action creates;
                # an immediate start does not issue the away-off action.
                earliest_start = now + minimum_cycle
                allow_immediate_start = True
        candidate = self._next_hvac_period(
            context,
            earliest_start=earliest_start,
            allow_immediate_start=allow_immediate_start,
        )
        if candidate is None:
            return []
        precondition_start = candidate["precondition_start"]
        precondition_end = candidate["precondition_end"]
        period_start = candidate["period_start"]
        period_end = candidate["period_end"]
        mode = candidate["mode"]
        precondition_target = float(high if mode == "heat" else low)
        coast_target = float(low if mode == "heat" else high)
        common = {
            "period_start": period_start,
            "period_end": period_end,
            "precondition_end": precondition_end,
            "baseline_price": candidate["baseline_price"],
            "precondition_min_price_delta": candidate["precondition_min_price_delta"],
            "suppression_min_price_delta": candidate["suppression_min_price_delta"],
            "precondition_target": precondition_target,
            "coast_target": coast_target,
            "projected_precondition_end_temperature": candidate["projected_precondition_end_temperature"],
        }
        actions = [
            self._hvac_control_action(
                context,
                precondition_start,
                precondition_start + interval,
                phase="preconditioning",
                mode=mode,
                target=precondition_target,
                **common,
            ),
        ]
        if precondition_end < period_start:
            actions.append(
                self._hvac_control_action(
                    context,
                    precondition_end,
                    precondition_end + interval,
                    phase="pre_peak_coast",
                    mode=mode,
                    target=coast_target,
                    **common,
                )
            )
        actions.extend(
            [
                self._hvac_control_action(
                    context,
                    period_start,
                    period_start + interval,
                    phase="peak_coast",
                    mode=mode,
                    target=coast_target,
                    **common,
                ),
                self._hvac_release_action(
                    context,
                    period_end,
                    period_end + interval,
                    "hvac_expensive_period_ended",
                ),
            ]
        )
        return actions

    def _next_hvac_period(
        self,
        context: DecisionContext,
        *,
        earliest_start: datetime | None = None,
        allow_immediate_start: bool = False,
    ) -> dict[str, Any] | None:
        """Return the earliest thermally feasible relative-price period."""
        if len(context.slots) < 2:
            _hvac_reject(context, "forecast_too_short", {"available_slots": len(context.slots), "required_slots": 2})
            return None
        low = context.occupied_temperature_low_c
        high = context.occupied_temperature_high_c
        current = control_temperature(context)
        if low is None or high is None or current is None:
            _hvac_reject(context, "comfort_inputs_missing", {})
            return None
        interval_minutes = int(self.options[CONF_PLANNING_INTERVAL_MINUTES])
        lead_minutes = int(self.options[CONF_HVAC_PRECONDITION_LEAD_MINUTES])
        if lead_minutes <= 0:
            _hvac_reject(context, "lead_time_disabled", {"lead_minutes": lead_minutes})
            return None
        start_delta = max(
            float(self.options[CONF_HVAC_PRECONDITION_MIN_PRICE_DELTA]),
            float(self.options[CONF_HVAC_SUPPRESSION_MIN_PRICE_DELTA]),
        )
        suppression_delta = float(self.options[CONF_HVAC_SUPPRESSION_MIN_PRICE_DELTA])
        index = 1
        while index < len(context.slots):
            slot = context.slots[index]
            if slot.import_price is None:
                _hvac_reject(context, "forecast_gap", {"at": slot.valid_at.isoformat()})
                index += 1
                continue
            # Price qualification must use the same bounded adaptive window as
            # candidate generation, including newly available earlier cheap slots.
            current = control_temperature(context)
            assert current is not None
            mode = fallback_direction(context, self.options, self.thermal_model, slot)
            if mode is not None and not mode_allowed(self.options, mode):
                _hvac_reject(context, "preconditioning_mode_not_allowed", {})
                index += 1
                continue
            thermal_timing = timing(
                context,
                self.options,
                mode or "cool",
                self.thermal_model,
                deadline_minutes=max((slot.valid_at - context.created_at).total_seconds() / 60, 0),
            )
            lead_slots = bounded_lead_slots(thermal_timing, self.options)
            if lead_slots == 0:
                _hvac_reject(context, "preparation_time", {"maximum_minutes": thermal_timing["maximum_lead_minutes"]})
                return None
            earliest = slot.valid_at - timedelta(minutes=lead_slots * interval_minutes)
            window_start = next((j for j in range(index) if context.slots[j].valid_at >= earliest), index)

            priced_window = [
                (position, _known_float(context.slots[position].import_price))
                for position in range(window_start, index)
                if context.slots[position].import_price is not None
            ]
            if not priced_window:
                _hvac_reject(context, "forecast_gap", {"at": slot.valid_at.isoformat()})
                index += 1
                continue
            baseline = min(price for _position, price in priced_window)
            if float(slot.import_price) < baseline + start_delta:
                _hvac_reject(
                    context,
                    "price_difference",
                    {"actual_delta": round(float(slot.import_price) - baseline, 6), "required_delta": start_delta},
                )
                index += 1
                continue
            end_index = index + 1
            while (
                end_index < len(context.slots)
                and context.slots[end_index].import_price is not None
                and _known_float(context.slots[end_index].import_price) >= baseline + suppression_delta
            ):
                end_index += 1
            if mode is None:
                _hvac_reject(
                    context,
                    context.climate_legacy_decision.get("direction", {}).get("reason", "thermal_direction"),
                    {"current_temperature": current, "comfort_low": low, "comfort_high": high},
                )
                index = end_index
                continue
            current = control_temperature(context, mode)
            assert current is not None  # The same immutable room snapshot passed the input check above.
            if temperatures(context) and comfort_breached(context, mode, coasting=False):
                _hvac_reject(context, "zone_comfort_boundary", {})
                index = end_index
                continue
            context.climate_legacy_decision["thermal_timing"] = thermal_timing
            target = high if mode == "heat" else low
            rate = thermal_active_temperature_rate_c_per_hour(self.thermal_model, mode)
            if any(row["evidence_selection"] == "candidate_regime" for row in thermal_timing["zones"].values()):
                # Current-regime aggregates cannot bypass prospective qualification.
                rate = (
                    min(
                        (
                            row["rate_c_per_hour"]
                            for row in thermal_timing["zones"].values()
                            if row["preparation_active"] and row["rate_c_per_hour"] is not None
                        ),
                        default=None,
                    )
                    if thermal_timing["rates_ready"]
                    else None
                )
            best_start: int | None = None
            best_required_slots: int | None = None
            best_projected_end_temperature = target
            best_baseline = baseline
            best_end_index = end_index
            best_cost: float | None = None
            passive_drift = _effective_passive_drift_c_per_hour(context, mode, self.thermal_model)
            for possible_start in range(window_start, index):
                possible_start_at = context.slots[possible_start].valid_at
                if (
                    earliest_start is not None
                    and possible_start_at < earliest_start
                    and not (allow_immediate_start and possible_start_at <= context.created_at)
                ):
                    _hvac_reject(context, "minimum_cycle", {"earliest_start": earliest_start.isoformat()})
                    continue
                if thermal_timing["rates_ready"]:
                    delay = max((possible_start_at - context.created_at).total_seconds() / 60, 0)
                    delayed_timing = timing(context, self.options, mode, self.thermal_model, delay_minutes=delay)
                    if delayed_timing["required_minutes"] <= 0:
                        _hvac_reject(context, "comfort_target_reached", {})
                        continue
                    required_slots = max(1, ceil(delayed_timing["required_minutes"] / interval_minutes))
                elif rate is None or rate <= 0:
                    required_slots = lead_slots
                else:
                    hours_to_start = max(
                        (context.slots[possible_start].valid_at - context.created_at).total_seconds() / 3600,
                        0.0,
                    )
                    projected_start_temperature = current
                    if passive_drift is not None:
                        projected_start_temperature += passive_drift * hours_to_start
                    if mode == "heat" and projected_start_temperature >= high:
                        _hvac_reject(
                            context,
                            "comfort_target_reached",
                            {"projected_temperature": projected_start_temperature, "target": high},
                        )
                        continue
                    if mode == "cool" and projected_start_temperature <= low:
                        _hvac_reject(
                            context,
                            "comfort_target_reached",
                            {"projected_temperature": projected_start_temperature, "target": low},
                        )
                        continue
                    required_slots = max(
                        1,
                        ceil(abs(target - projected_start_temperature) / rate / (interval_minutes / 60)),
                    )
                required_minutes = required_slots * interval_minutes
                completion = possible_start
                while (
                    completion < index
                    and sum(
                        slot_hours(item, interval_minutes) * 60 for item in context.slots[possible_start:completion]
                    )
                    < required_minutes
                ):
                    completion += 1
                actual_minutes = sum(
                    slot_hours(item, interval_minutes) * 60 for item in context.slots[possible_start:completion]
                )
                required_slots = completion - possible_start
                if actual_minutes < required_minutes or actual_minutes > thermal_timing["maximum_lead_minutes"]:
                    _hvac_reject(
                        context,
                        "preparation_time",
                        {
                            "required_minutes": required_minutes,
                            "available_minutes": sum(
                                slot_hours(item, interval_minutes) * 60 for item in context.slots[possible_start:index]
                            ),
                        },
                    )
                    continue
                run = context.slots[possible_start : possible_start + required_slots]
                if any(item.import_price is None for item in run):
                    _hvac_reject(context, "forecast_gap", {"at": possible_start_at.isoformat()})
                    continue
                run_baseline = min(_known_float(item.import_price) for item in run)
                if float(slot.import_price) < run_baseline + start_delta:
                    continue
                completion = possible_start + required_slots
                coast_hours = (slot.valid_at - context.slots[completion].valid_at).total_seconds() / 3600
                if coast_hours > 0:
                    available_coast = _room_coast_hours(
                        context,
                        self.thermal_model,
                        mode,
                        target,
                        low if mode == "heat" else high,
                        {
                            zone: bounds(context, room)[1 if mode == "heat" else 0]
                            for zone, room in temperatures(context).items()
                        },
                    )
                    if available_coast is None or available_coast < coast_hours:
                        _hvac_reject(
                            context,
                            "thermal_coast",
                            {"available_hours": available_coast, "required_hours": coast_hours},
                        )
                        continue
                cost = sum(_known_float(item.import_price) * slot_hours(item, interval_minutes) for item in run)
                if (
                    best_cost is None
                    or cost < best_cost
                    or (cost == best_cost and (best_start is None or possible_start > best_start))
                ):
                    best_cost = cost
                    best_start = possible_start
                    best_required_slots = required_slots
                    best_baseline = run_baseline
                    best_end_index = index + 1
                    while (
                        best_end_index < len(context.slots)
                        and context.slots[best_end_index].import_price is not None
                        and _known_float(context.slots[best_end_index].import_price) >= run_baseline + suppression_delta
                    ):
                        best_end_index += 1
            if best_start is None:
                # A missed refresh or temporarily blocked command must not make
                # the remainder of an otherwise valuable preconditioning
                # window unusable. Start at the earliest allowed priced slot
                # and use all remaining time before the expensive period.
                for possible_start in range(window_start, index):
                    possible_start_at = context.slots[possible_start].valid_at
                    if (
                        earliest_start is not None
                        and possible_start_at < earliest_start
                        and not (allow_immediate_start and possible_start_at <= context.created_at)
                    ):
                        _hvac_reject(context, "minimum_cycle", {"earliest_start": earliest_start.isoformat()})
                        continue
                    hours_to_start = max(
                        (possible_start_at - context.created_at).total_seconds() / 3600,
                        0.0,
                    )
                    projected_start_temperature = current
                    if passive_drift is not None:
                        projected_start_temperature += passive_drift * hours_to_start
                    if mode == "heat" and projected_start_temperature >= high:
                        _hvac_reject(
                            context,
                            "comfort_target_reached",
                            {"projected_temperature": projected_start_temperature, "target": high},
                        )
                        continue
                    if mode == "cool" and projected_start_temperature <= low:
                        _hvac_reject(
                            context,
                            "comfort_target_reached",
                            {"projected_temperature": projected_start_temperature, "target": low},
                        )
                        continue
                    if (
                        thermal_timing["rates_ready"]
                        and timing(
                            context,
                            self.options,
                            mode,
                            self.thermal_model,
                            delay_minutes=hours_to_start * 60,
                        )["required_minutes"]
                        <= 0
                    ):
                        _hvac_reject(context, "comfort_target_reached", {})
                        continue
                    run = context.slots[possible_start:index]
                    if not run or any(item.import_price is None for item in run):
                        _hvac_reject(context, "forecast_gap", {"at": possible_start_at.isoformat()})
                        continue
                    tail_baseline = min(_known_float(item.import_price) for item in run)
                    if float(slot.import_price) < tail_baseline + start_delta:
                        continue
                    tail_end_index = index + 1
                    while (
                        tail_end_index < len(context.slots)
                        and context.slots[tail_end_index].import_price is not None
                        and _known_float(context.slots[tail_end_index].import_price)
                        >= tail_baseline + suppression_delta
                    ):
                        tail_end_index += 1
                    best_start = possible_start
                    best_required_slots = len(run)
                    best_baseline = tail_baseline
                    best_end_index = tail_end_index
                    if rate is None or rate <= 0:
                        # A shortened fallback without a learned active rate
                        # cannot claim any thermal reserve. Project peak load
                        # from the comfort boundary instead.
                        best_projected_end_temperature = low if mode == "heat" else high
                    else:
                        active_delta = rate * sum(slot_hours(item, interval_minutes) for item in run)
                        best_projected_end_temperature = (
                            min(projected_start_temperature + active_delta, target)
                            if mode == "heat"
                            else max(projected_start_temperature - active_delta, target)
                        )
                    break
            if best_start is None or best_required_slots is None:
                index = end_index
                continue
            selected_timing = timing(
                context,
                self.options,
                mode,
                self.thermal_model,
                delay_minutes=max((context.slots[best_start].valid_at - context.created_at).total_seconds() / 60, 0),
                available_minutes=sum(
                    slot_hours(item, interval_minutes) * 60
                    for item in context.slots[best_start : best_start + best_required_slots]
                ),
            )
            context.climate_legacy_decision["thermal_timing"] = selected_timing
            predictions = [row["predicted_finishing_temperature"] for row in selected_timing["zones"].values()]
            if predictions and all(value is not None for value in predictions):
                best_projected_end_temperature = min(predictions) if mode == "heat" else max(predictions)
            context.climate_legacy_decision.update(
                reason="schedule_selected", summary="A thermally feasible tariff window was selected."
            )
            required_slots = best_required_slots
            baseline = best_baseline
            end_index = best_end_index
            projected_load = thermal_hvac_load_kw(self.thermal_model, HVAC_PRECONDITION_PROJECTED_LOAD_KW)
            for projected in context.slots[best_start : best_start + required_slots]:
                projected.projected_hvac_load_kw = max(projected.projected_hvac_load_kw, projected_load)
            period_end = (
                context.slots[end_index].valid_at
                if end_index < len(context.slots)
                else slot_end(context.slots[-1], interval_minutes)
            )
            self._project_hvac_coast_slots(
                context,
                mode=mode,
                coast_started_at=context.slots[best_start + required_slots].valid_at,
                active_until=period_end,
                starting_temperature=best_projected_end_temperature,
                comfort_boundary=low if mode == "heat" else high,
                room_temperatures={
                    zone: row["predicted_finishing_temperature"] for zone, row in selected_timing["zones"].items()
                },
            )
            return {
                "precondition_start": context.slots[best_start].valid_at,
                "precondition_end": (
                    context.slots[best_start + required_slots].valid_at
                    if best_start + required_slots < len(context.slots)
                    else slot_end(context.slots[-1], interval_minutes)
                ),
                "period_start": slot.valid_at,
                "period_end": period_end,
                "baseline_price": round(baseline, 4),
                "precondition_min_price_delta": float(self.options[CONF_HVAC_PRECONDITION_MIN_PRICE_DELTA]),
                "suppression_min_price_delta": suppression_delta,
                "mode": mode,
                "projected_precondition_end_temperature": (
                    best_projected_end_temperature if selected_timing["finishing_temperature_known"] else None
                ),
            }
        return None

    def _hvac_control_action(
        self,
        context: DecisionContext,
        start: datetime,
        end: datetime,
        *,
        phase: str,
        mode: str,
        target: float,
        period_start: datetime,
        period_end: datetime,
        precondition_end: datetime,
        baseline_price: float,
        precondition_min_price_delta: float,
        suppression_min_price_delta: float,
        precondition_target: float | None = None,
        coast_target: float | None = None,
        projected_precondition_end_temperature: float | None = None,
        lifecycle_id: str | None = None,
        phase_transition_reason: str | None = None,
    ) -> PlanAction:
        """Build one lifecycle HVAC control action."""
        thermal_summary = thermal_model_summary(self.thermal_model)
        phase_end = {
            "preconditioning": precondition_end,
            "pre_peak_coast": period_start,
            "peak_coast": period_end,
        }[phase]
        return PlanAction(
            action_id=f"{context.plan_id}-hvac-{phase}",
            plan_id=context.plan_id,
            execute_not_before=start,
            execute_not_after=min(end, phase_end),
            asset=ActionAsset.DAIKIN,
            kind=ActionKind.SET_HVAC,
            desired_state={
                "power": "on",
                "hvac_mode": mode,
                "target_temperature": float(target),
                "phase": phase,
                "lifecycle_id": lifecycle_id
                or _legacy_lifecycle_id(context, self.options, period_start, period_end, mode),
                "phase_transition_reason": phase_transition_reason or "scheduled_boundary",
                "configuration_identity": _legacy_configuration_id(context, self.options),
                "period_start": period_start,
                "period_end": period_end,
                "precondition_end": precondition_end,
                "baseline_price": baseline_price,
                "precondition_min_price_delta": precondition_min_price_delta,
                "suppression_min_price_delta": suppression_min_price_delta,
                "mode": mode,
                "precondition_target": precondition_target if precondition_target is not None else target,
                "coast_target": coast_target if coast_target is not None else target,
                "projected_precondition_end_temperature": projected_precondition_end_temperature,
                "suppress_automations": True,
                "enable_zones": True,
                "configured_zones_only": bool(self.options.get(CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY, False)),
                "controlled_zones": list(context.climate_zone_entities),
                "projected_hvac_load_kw": thermal_hvac_load_kw(self.thermal_model, HVAC_PRECONDITION_PROJECTED_LOAD_KW),
                "thermal_model_enabled": thermal_summary["enabled"],
                "thermal_model_sample_count": thermal_summary["active_sample_count"],
                "active_heat_rate_c_per_hour": thermal_summary["active_heat_rate_c_per_hour"],
                "active_cool_rate_c_per_hour": thermal_summary["active_cool_rate_c_per_hour"],
                "passive_indoor_drift_c_per_hour": thermal_summary["passive_indoor_drift_c_per_hour"],
                **desired_fields(
                    context, mode, precondition_target if precondition_target is not None else target, phase
                ),
            },
            hard_constraints=[
                (
                    "away_preconditioning_enabled"
                    if context.occupancy_state == OccupancyState.AWAY
                    else "occupied_comfort_within_bounds"
                ),
                "manual_hvac_override_inactive",
                "hvac_min_cycle",
            ],
            reason_codes=[f"hvac_{phase}"],
            expected_cost_delta=None,
            confidence=confidence_from_context(context),
        )

    def _project_active_hvac_slots(
        self,
        context: DecisionContext,
        *,
        phase: str,
        mode: str,
        active_until: datetime,
        comfort_boundary: float,
    ) -> None:
        """Rebuild HVAC load projection from persisted lifecycle ownership."""
        projected_load = thermal_hvac_load_kw(
            self.thermal_model,
            HVAC_PRECONDITION_PROJECTED_LOAD_KW,
        )
        if phase == "preconditioning":
            for slot in context.slots:
                if slot.valid_at >= active_until:
                    break
                slot.projected_hvac_load_kw = max(
                    slot.projected_hvac_load_kw,
                    projected_load,
                )
            return
        starting_temperature = control_temperature(context, mode)
        if starting_temperature is None:
            return
        self._project_hvac_coast_slots(
            context,
            mode=mode,
            coast_started_at=context.created_at,
            active_until=active_until,
            starting_temperature=starting_temperature,
            comfort_boundary=comfort_boundary,
            room_temperatures={zone: room.get("temperature") for zone, room in temperatures(context).items()},
        )

    def _project_hvac_coast_slots(
        self,
        context: DecisionContext,
        *,
        mode: str,
        coast_started_at: datetime,
        active_until: datetime,
        starting_temperature: float,
        comfort_boundary: float,
        room_temperatures: Mapping[str, Any] | None = None,
    ) -> None:
        """Project maintenance load after thermal reserve is exhausted."""
        projected_load = thermal_hvac_load_kw(
            self.thermal_model,
            HVAC_PRECONDITION_PROJECTED_LOAD_KW,
        )
        coast_hours = _room_coast_hours(
            context,
            self.thermal_model,
            mode,
            starting_temperature,
            comfort_boundary,
            room_temperatures,
        )
        for slot in context.slots:
            if slot.valid_at < coast_started_at:
                continue
            if slot.valid_at >= active_until:
                break
            elapsed_hours = max(
                (slot.valid_at - coast_started_at).total_seconds() / 3600,
                0.0,
            )
            if coast_hours is None or elapsed_hours >= coast_hours:
                slot.projected_hvac_load_kw = max(
                    slot.projected_hvac_load_kw,
                    projected_load,
                )

    @staticmethod
    def _hvac_release_action(
        context: DecisionContext,
        start: datetime,
        end: datetime,
        reason: str,
        *,
        released_until: datetime | None = None,
    ) -> PlanAction:
        """Build a safety release action."""
        return PlanAction(
            action_id=f"{context.plan_id}-hvac-release",
            plan_id=context.plan_id,
            execute_not_before=start,
            execute_not_after=end,
            asset=ActionAsset.DAIKIN,
            kind=ActionKind.RELEASE_HVAC,
            desired_state={"release_reason": reason, "released_until": released_until},
            hard_constraints=[],
            reason_codes=[reason],
            expected_cost_delta=0.0,
            confidence=confidence_from_context(context),
        )


def _datetime_value(value: Any) -> datetime | None:
    """Return a timezone-aware lifecycle timestamp when valid."""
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
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _known_float(value: float | None) -> float:
    """Return a float after the caller has established it is present."""
    assert value is not None
    return float(value)


def _persisted_hvac_period_qualifies(
    context: DecisionContext,
    period_start: datetime,
    period_end: datetime,
    baseline: float,
    precondition_delta: float,
    suppression_delta: float,
) -> bool:
    """Confirm that a future persisted peak still exists in valid tariff evidence."""
    slots = context.hvac_tariff_slots if context.hvac_tariff_slots is not None else context.slots
    if len(slots) < 2:
        return False
    interval = slots[1].valid_at - slots[0].valid_at
    if interval <= timedelta(0):
        return False
    period_slots = [
        slot
        for slot in slots
        if slot.valid_at < period_end and slot_end(slot, interval.total_seconds() / 60) > period_start
    ]
    if (
        not period_slots
        or not period_slots[0].valid_at <= period_start < slot_end(period_slots[0], interval.total_seconds() / 60)
        or any(
            right.valid_at != slot_end(left, interval.total_seconds() / 60)
            for left, right in zip(period_slots, period_slots[1:], strict=False)
        )
        or slot_end(period_slots[-1], interval.total_seconds() / 60) < period_end
    ):
        return False
    if period_slots[0].import_price is None or float(period_slots[0].import_price) < baseline + max(
        precondition_delta,
        suppression_delta,
    ):
        return False
    if any(
        slot.import_price is None or float(slot.import_price) < baseline + suppression_delta for slot in period_slots
    ):
        return False
    return True


def _tariff_evidence_covers_period(
    context: DecisionContext,
    period_end: datetime,
    interval: timedelta,
) -> bool:
    """Return whether contiguous priced tariff evidence covers the persisted period."""
    slots = context.hvac_tariff_slots if context.hvac_tariff_slots is not None else context.slots
    remaining_slots = [slot for slot in slots if slot.valid_at < period_end]
    if not remaining_slots or interval <= timedelta(0):
        return False
    if any(slot.import_price is None for slot in remaining_slots):
        return False
    if any(
        right.valid_at != slot_end(left, interval.total_seconds() / 60)
        for left, right in zip(remaining_slots, remaining_slots[1:], strict=False)
    ):
        return False
    return slot_end(remaining_slots[-1], interval.total_seconds() / 60) >= period_end


def _room_coast_hours(
    context: DecisionContext,
    model: Mapping[str, Any],
    mode: str,
    starting_temperature: float,
    comfort_boundary: float,
    room_temperatures: Mapping[str, Any] | None = None,
) -> float | None:
    """The first participating room to reach its comfort limit bounds coast."""
    rooms = temperatures(context)
    if not rooms:
        return _thermal_coast_hours(
            mode=mode,
            target_temperature=starting_temperature,
            comfort_boundary=comfort_boundary,
            passive_drift_c_per_hour=_effective_passive_drift_c_per_hour(context, mode, model),
        )
    available = []
    for zone, room in rooms.items():
        low, high = bounds(context, room)
        boundary = low if mode == "heat" else high
        if boundary is None:
            return None
        initial = _finite_number((room_temperatures or {}).get(zone))
        if room_temperatures is not None and zone in room_temperatures and initial is None:
            return None  # An explicitly unknown room cannot inherit a shared target.
        initial = starting_temperature if initial is None else initial
        drift = learned_rate(dict(model), zone, "passive", context.created_at)
        hours = _thermal_coast_hours(
            mode=mode,
            target_temperature=initial,
            comfort_boundary=boundary,
            passive_drift_c_per_hour=drift,
        )
        if hours is None:
            return None
        available.append(hours)
    return min(available)


def _effective_passive_drift_c_per_hour(
    context: DecisionContext,
    mode: str,
    thermal_model: Mapping[str, Any],
) -> float | None:
    """Retain equipment-only heuristics without inventing mapped room trends."""
    if temperatures(context):
        return None  # Per-room qualified evidence belongs to timing() and _room_coast_hours().
    summary = thermal_model_summary(thermal_model)
    drift = summary.get("passive_indoor_drift_c_per_hour")
    if isinstance(drift, int | float) and isfinite(float(drift)):
        return float(drift)
    controlled = control_temperature(context, mode)
    if context.current_outdoor_temperature_c is None or controlled is None:
        return None
    outdoor_delta = float(context.current_outdoor_temperature_c) - float(controlled)
    if mode == "heat" and outdoor_delta < -0.5:
        return -THERMAL_SHIFT_FALLBACK_DRIFT_C_PER_HOUR
    if mode == "cool" and outdoor_delta > 0.5:
        return THERMAL_SHIFT_FALLBACK_DRIFT_C_PER_HOUR
    return None


def _thermal_coast_hours(
    *,
    mode: str,
    target_temperature: float,
    comfort_boundary: float,
    passive_drift_c_per_hour: float | None,
) -> float | None:
    """Return estimated hours before a preheated/precooled room reaches comfort boundary."""
    if passive_drift_c_per_hour is None or passive_drift_c_per_hour == 0:
        return None
    if mode == "heat" and passive_drift_c_per_hour < 0:
        return max((target_temperature - comfort_boundary) / abs(passive_drift_c_per_hour), 0.0)
    if mode == "cool" and passive_drift_c_per_hour > 0:
        return max((comfort_boundary - target_temperature) / passive_drift_c_per_hour, 0.0)
    return None


_LEGACY_REASONS = {
    "zone_temperature_unavailable": "A configured zone temperature or comfort input is missing, invalid or stale.",
    "price_difference": "The forecast price difference is below the configured minimum.",
    "thermal_direction": "The temperature forecast does not support heating or cooling preconditioning.",
    "room_demand_unproven": "Room feedback does not establish a need for preconditioning.",
    "conflicting_room_demand": "Rooms have different heating needs; normal comfort controls retain authority.",
    "room_target_reached": "The participating rooms already meet the requested preparation target.",
    "preconditioning_mode_not_allowed": "The selected preconditioning mode does not permit this HVAC direction.",
    "preparation_time": "The candidate leaves insufficient time to reach the preconditioning target.",
    "thermal_coast": "The candidate cannot coast to the peak within the thermal limits.",
    "comfort_target_reached": "The projected temperature already reaches the preconditioning target.",
    "minimum_cycle": "The minimum climate rest period prevents this candidate from starting.",
    "forecast_gap": "A candidate is missing tariff prices needed for preconditioning.",
    "forecast_too_short": "At least two tariff slots are needed to compare a preconditioning window.",
    "comfort_inputs_missing": "Climate temperature or comfort limits are unavailable.",
    "lead_time_disabled": "The configured preconditioning lead time is zero.",
    "release_hold": "A previous comfort handoff is holding off preconditioning until this tariff period ends.",
    "import_interval_pending": "Waiting for an import price covering the current interval.",
    "shared_room_margin": "A room sharing airflow is too close to its comfort limit for preconditioning.",
    "zone_comfort_boundary": "A participating room is beyond the opposite comfort boundary; takeover is withheld.",
}


def _hvac_reject(context: DecisionContext, reason: str, evidence: dict[str, Any]) -> None:
    """Keep bounded counts and one sample per cause, prioritising actionable blockers."""
    decision = context.climate_legacy_decision
    rejected = decision.setdefault("rejected", {})
    previous = rejected.get(reason, {})
    rejected[reason] = {"count": previous.get("count", 0) + 1, "evidence": evidence}
    primary = max(rejected, key=list(_LEGACY_REASONS).index)
    decision.update(reason=primary, summary=_LEGACY_REASONS[primary])


def _legacy_lifecycle_id(
    context: DecisionContext, options: Mapping[str, Any], start: datetime, end: datetime, mode: str
) -> str:
    """Identify the source tariff opportunity independently of refresh time."""
    intervals = context.climate_inputs.get("tariff_intervals", [])

    def source_boundary(at: datetime) -> str:
        for interval in intervals:
            left, right = _datetime_value(interval.get("start")), _datetime_value(interval.get("end"))
            if left is not None and right is not None and left <= at < right:
                return left.isoformat()
        # Compatibility contexts have no source intervals. Their deterministic
        # five-minute grids still tolerate refresh seconds without changing ID.
        return at.replace(minute=at.minute // 5 * 5, second=0, microsecond=0).isoformat()

    return sha256(
        str((source_boundary(start), source_boundary(end), mode, _legacy_configuration_id(context, options))).encode()
    ).hexdigest()[:24]


def _legacy_configuration_id(context: DecisionContext, options: Mapping[str, Any]) -> str:
    """Track material tariff policy and comfort changes separately from grid drift."""
    policy = tuple((key, str(value)) for key, value in sorted(options.items()) if key.startswith("hvac_"))
    identity = (
        context.climate_inputs.get("identity", ""),
        policy,
        context.occupied_temperature_low_c,
        context.occupied_temperature_high_c,
    )
    return "legacy:" + sha256(str(identity).encode()).hexdigest()[:24]
