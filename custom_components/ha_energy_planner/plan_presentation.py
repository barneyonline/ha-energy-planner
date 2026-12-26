"""Pure plan presentation shared by sensors and calendars."""

from __future__ import annotations

from datetime import datetime
from itertools import islice
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .climate_inputs import instant
from .const import CONF_DECISION_SOURCE, CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED, CONF_ENPHASE_EXPORT_LIMIT_ENTITY
from .enphase_export_limit import (
    COMPANION_UPGRADE_REQUIRED,
    EXPORT_IDENTITY_ISSUES,
    GATEWAY_CHANGED,
    GATEWAY_UNVERIFIED,
    TARGET_CHANGED,
    expected_setting_matches,
    feedback,
    owned_feedback_issue,
    pending_feedback_is_current,
    pending_submission_time,
    retry_status,
    target_identity,
)
from .export_limit_cooldown import cooldown_status
from .export_limit_policy import EXPORT_LIMIT_UNCONFIRMED, confirmed_setting_label
from .models import ActionAsset, ActionKind, EnergyPlan, InputHealth, PlanAction, to_jsonable
from .preflight import _current_plan_report
from .safety import control_pause_reason

if TYPE_CHECKING:
    from .coordinator import EnergyPlannerCoordinator


def planning_status(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Expose freshness independently of whether another refresh can complete."""
    latest = getattr(coordinator, "last_refresh_metadata", None)
    if coordinator.data is None or not isinstance(latest, dict) or not latest.get("completed_at"):
        return {}
    report = _current_plan_report(coordinator.data, last_refresh_metadata=latest)
    stalled = not report["fresh"] or not report["last_refresh_succeeded"]
    return {
        "stalled": stalled,
        "reason": "planning_refresh_stale" if stalled else None,
        "plan_age_seconds": report["age_seconds"],
        "maximum_age_seconds": report["maximum_age_seconds"],
        "last_completed_at": to_jsonable(latest["completed_at"]),
        "summary": "Planning is stale; automatic control is waiting for a successful refresh."
        if stalled else "Planning is current.",
        "next_step": "Replan; if it continues waiting, restart Home Assistant and inspect planner diagnostics."
        if stalled else None,
    }


def decision_source_attrs(plan: EnergyPlan, coordinator: EnergyPlannerCoordinator | None = None) -> dict[str, Any]:
    """Expose bounded provenance without publishing a provider prompt or response."""
    audit = plan.decision_audit
    source = audit.get("source", "deterministic")
    selected = getattr(coordinator, "options", {}).get(CONF_DECISION_SOURCE, "deterministic")
    attrs: dict[str, Any] = {"decision_source": source}
    if coordinator is not None and "ai" in {selected, source}:
        attrs["selected_decision_source"] = selected
        check = getattr(coordinator, "_ai_plan_current", None)
        valid_until = instant(audit.get("ai_valid_until"))
        attrs["ai_schedule_authority"] = (
            "source_changed" if selected != source else
            "valid" if callable(check) and check(plan) else
            "expired" if valid_until is not None and valid_until <= dt_util.utcnow() else "unavailable"
        )
    if source != "ai":
        return attrs
    return {**attrs,
        "ai_schedule_status": audit.get("ai_status"),
        "ai_schedule_rationale": audit.get("ai_rationale"),
        "ai_schedule_valid_until": audit.get("ai_valid_until"),
        "ai_schedule_refresh_pending": audit.get("ai_refresh_pending", False),
        "ai_tariff_fingerprint_issues": audit.get("ai_tariff_fingerprint_issues", []),
        "ai_ev_readiness": plan.device_plans.get("ev", {}).get("ai_readiness"),
        "ai_climate_comfort": plan.device_plans.get("climate", {}).get("ai_comfort"),
    }


def export_limit_status(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Combine planned tariff intent with current durable execution blockers."""
    now = dt_util.utcnow()
    plan = coordinator.data
    status = dict(plan.device_plans.get("enphase_export_limit", {})) if plan is not None else {}
    ownership = coordinator.store.data.get("ownership", {}).get("enphase_export_limit", {})
    runtime_reason: str | None = None
    if isinstance(ownership, dict) and ownership:
        status["ownership"] = dict(ownership)
        runtime_reason = ownership.get("pause") or (
            "export_limit_pending" if ownership.get("pending") else
            "export_limit_restoration_pending" if ownership.get("restoring") else None
        )
        if runtime_reason:
            status.update(ready=False, reason=runtime_reason)
    if getattr(coordinator, "options", {}).get(CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED) is True:
        pause = control_pause_reason(coordinator.store.data.get("control_pause"), now,
                                     asset="enphase_export_limit")
        if pause:
            runtime_reason = pause
            status.update(ready=False, reason=pause)
    hass = getattr(coordinator, "hass", None)
    entity = getattr(coordinator, "entry_data", {}).get(CONF_ENPHASE_EXPORT_LIMIT_ENTITY)
    identity = target_identity(hass, entity) if hass is not None and entity else None
    if identity is None and isinstance(ownership, dict):
        identity = ownership.get("identity")
    observed: dict[str, Any] = {}
    evidence_issue: str | None = None
    if hass is not None and isinstance(ownership, dict):
        observed, evidence_issue = feedback(hass, entity, now)
        evidence_issue = owned_feedback_issue(ownership, observed, evidence_issue)
        if evidence_issue in EXPORT_IDENTITY_ISSUES:
            runtime_reason = evidence_issue
            status.update(ready=False, feedback_ready=False, reason=evidence_issue,
                          summary=plain_reason(evidence_issue))
    if isinstance(ownership, dict) and isinstance(pending := ownership.get("pending"), dict) and "watts" in pending:
        status["pending_request"] = _export_pending_request(pending, observed if evidence_issue is None else {}, now)
    timing = cooldown_status(coordinator.store.data, identity,
                             getattr(coordinator, "options", {}), now)
    status.update(timing)
    if (status.get("reason") == EXPORT_LIMIT_UNCONFIRMED and not runtime_reason and not evidence_issue
            and observed.get("gateway_identity") and not observed["pending"]
            and ownership.get("gateway_identity") == observed["gateway_identity"]
            and ownership.get("expected") and expected_setting_matches(ownership, observed)):
        # The previous plan can still be published while durable reconciliation has already settled the request.
        label = confirmed_setting_label(observed)
        status.update(ready=False, reason=timing.get("cooldown_reason") or "export_reconciliation_pending",
                      current_state_label=label, confirmed_setting=label, feedback=observed, feedback_ready=True,
                      summary="Waiting for the next plan to use the confirmed setting.")
    if timing.get("deferred"):
        status.update(ready=False, reason=(timing["cooldown_reason"]
            if status.get("reason") in {None, "export_limit_restoration_pending"} else status["reason"]))
        if status["reason"] in EXPORT_IDENTITY_ISSUES:
            status["summary"] = plain_reason(status["reason"])
        else:
            status["summary"] = ("Export setting changes are deferred until "
                                 f"{timing['next_eligible_change_at']}; latest tariff and feedback will be rechecked.")
    if getattr(coordinator, "_export_reconcile_pending", False):
        status.update(ready=False, reconciliation_pending=True)
        if runtime_reason and status.get("reason") == runtime_reason:
            # Queueing does not replace a durable pause or outstanding readback.
            status["summary"] = plain_reason(runtime_reason)
        elif not timing.get("deferred"):
            status.update(reason="export_reconciliation_pending",
                          summary="Waiting for serialized control reconciliation; planning continues.")
    if status.get("reason") in {"export_limit_pending", "export_limit_restoration_pending"}:
        status["summary"] = "Waiting for gateway confirmation; the planned setting is not yet confirmed."
    retry = (
        retry_status(ownership, running=getattr(coordinator, "_export_retry_running", False))
        if isinstance(ownership, dict) else {}
    )
    if retry:
        scheduled = getattr(coordinator, "_export_retry_at", None) if retry["state"] == "scheduled" else None
        retry["next_attempt_at"] = scheduled.isoformat() if scheduled is not None else None
        if retry["state"] == "scheduled" and scheduled is None:
            retry["state"] = "suspended"
        if status.get("reason") in EXPORT_IDENTITY_ISSUES:
            status["summary"] = plain_reason(status["reason"])
        elif retry.get("operator_action"):
            status["summary"] = retry["operator_action"]
        status["retry"] = retry
    return status


def _export_pending_request(pending: dict[str, Any], observed: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Present recorded request timing and attributable confirmed settings."""
    details = {"requested_watts": pending["watts"]}
    if (submitted_at := pending_submission_time(pending, now)) is not None:
        details.update(requested_at=submitted_at.isoformat(), elapsed_seconds=int((now - submitted_at).total_seconds()))
    confirmed = pending.get("last_confirmed") or pending.get("pre_state") or {}
    if pending_feedback_is_current(pending, observed, now):
        confirmed = observed
    if "watts" in confirmed:
        details["last_confirmed_watts"] = confirmed["watts"]
    return details


def plain_action(action: PlanAction) -> dict[str, Any]:
    """Return action metadata in a user-readable shape."""
    attrs = {
        "action": action_label(action),
        "decision": action_sentence(action),
        "when": action_window(action),
        "why": reason_summary(action.reason_codes) + ev_decision_explanation(action.desired_state),
        "constraints": [plain_reason(item) for item in action.hard_constraints[:8]],
        "desired_state": plain_state_details(action.desired_state),
        "estimated_value": action.expected_cost_delta,
    }
    return {key: value for key, value in attrs.items() if value not in (None, [], {})}


def ev_decision_explanation(desired: dict[str, Any]) -> str:
    """Render factual readiness evidence without relying on an AI explanation."""
    if desired.get("vehicle_mode"):
        from .ev_modes import decision_text

        limit = desired.get("power_limit", {})
        surplus = desired.get("forecast_surplus_kw")
        text = f" {decision_text(desired)}."
        if surplus is not None:
            text += f" Forecast surplus {surplus:.2f} kW."
        if limit:
            text += f" Current limit {limit['value']:g} {limit['unit']}."
        return text
    evidence = desired.get("optimization")
    if not isinstance(evidence, dict):
        return ""
    status = plain_key(str(evidence.get("search_status", "unknown")))
    margin = evidence.get("readiness_margin_minutes")
    readiness = (f" Conservative readiness margin: {margin:g} minutes."
                 if isinstance(margin, int | float) else " Completion before departure is not established.")
    degraded = (
        " Consumption is unavailable; cost estimates are degraded and charging is limited using the forecast."
        if evidence.get("cost_estimates_degraded") else ""
    )
    comparison = desired.get("start_comparison")
    start_reason = f" {plain_reason(comparison['reason'])}" if isinstance(comparison, dict) and comparison.get(
        "reason"
    ) else ""
    return f" {status}." + readiness + start_reason + " Savings and completion are modelled estimates." + degraded


def plain_state_details(state: dict[str, Any]) -> dict[str, Any]:
    """Return readable details for a current, planned, or desired state."""
    details: dict[str, Any] = {}
    for key, value in state.items():
        if value is None:
            continue
        if key in {"reason_codes", "issues"} and isinstance(value, list):
            details[plain_key(key)] = [plain_reason(item) for item in value]
        elif key in {"state", "action", "hvac_mode", "arbitrage_direction", "arbitrage_source"}:
            details[plain_key(key)] = display_state(value)
        elif key in {
            "start",
            "end",
            "execute_not_before",
            "execute_not_after",
            "daylight_window_start_utc",
            "daylight_window_end_utc",
        }:
            details[plain_key(key)] = date_time_label(value) or value
        elif key == "daylight_lowest_cost" and isinstance(value, dict):
            details[plain_key(key)] = plain_daylight_evidence(value)
        elif key == "allocation_source_now":
            details[plain_key(key)] = plain_allocation_source(value)
        elif key == "allocated_slots" and isinstance(value, list):
            details["Charging windows"] = len(value)
            allocation_sources = list(
                dict.fromkeys(
                    plain_allocation_source(item.get("allocation_source"))
                    for item in value
                    if isinstance(item, dict) and item.get("allocation_source")
                )
            )
            if allocation_sources:
                details["Charging allocation sources"] = allocation_sources
        else:
            details[plain_key(key)] = bounded_json(value)
    return details


def plain_daylight_evidence(value: dict[str, Any]) -> dict[str, Any]:
    """Return daylight scheduling evidence with readable labels and values."""
    details: dict[str, Any] = {}
    for key, item in value.items():
        if item is None:
            continue
        if key in {"window_start_utc", "window_end_utc"}:
            label = "Sunrise" if key == "window_start_utc" else "Sunset"
            details[label] = date_time_label(item) or item
        elif key == "reason":
            details["Status"] = plain_reason(item)
        else:
            details[plain_key(key)] = bounded_json(item)
    return details


def plain_allocation_source(value: Any) -> str:
    """Return a readable EV charging allocation source."""
    labels = {
        "daylight": "Daylight preference",
        "ready_by": "Ready-by schedule",
        "ready_by_fallback": "Ready-by fallback",
    }
    text = str(value or "ready_by")
    return labels.get(text, display_state(text))


def action_sentence(action: PlanAction) -> str:
    """Return a one-sentence explanation of a planned action."""
    desired = action.desired_state
    if action.asset == ActionAsset.ENPHASE_EXPORT_LIMIT:
        return "Enable Export Limit at 0 W" if action.desired_state.get("watts") == 0 else "Disable Export Limit"
    if action.kind == ActionKind.SET_PROFILE:
        return f"Switch Enphase profile to {desired.get('profile', 'the selected profile')}."
    if action.kind == ActionKind.RESTORE_AI:
        return f"Restore Enphase to {desired.get('profile', 'the AI profile')}."
    if action.kind == ActionKind.SET_HVAC:
        mode = display_state(desired.get("hvac_mode", "climate"))
        target = desired.get("target_temperature")
        if target is not None:
            if desired.get("equipment_compensation") and desired.get("precondition_target") is not None:
                return (f"Cool with a room preparation target of {float(desired['precondition_target']):g} C "
                        f"and shared equipment at {float(target):g} C.")
            return f"Set climate to {mode} at {target} C."
        return f"Set climate to {mode}."
    if action.kind == ActionKind.RELEASE_HVAC:
        return "Release climate control to the configured automations."
    if action.kind == ActionKind.EV_SCHEDULE:
        if vehicle_mode := desired.get("vehicle_mode"):
            return f"{plain_key(vehicle_mode)} ·{ev_decision_explanation(desired)}"
        target = desired.get("target_soc_percent")
        ready_by = desired.get("ready_by")
        target_text = f" to {target}%" if target is not None else ""
        ready_text = f" by {ready_by}" if ready_by else ""
        return f"Schedule EV charging{target_text}{ready_text}."
    return action_label(action)


def action_label(action: PlanAction) -> str:
    """Return a short user-facing action label."""
    labels = {
        ActionKind.SET_PROFILE: "Switch Enphase profile",
        ActionKind.SET_EXPORT_LIMIT: "Enable zero export",
        ActionKind.DISABLE_EXPORT_LIMIT: "Disable Export Limit",
        ActionKind.RESTORE_EXPORT_LIMIT: "Restore Export Limit",
        ActionKind.RESTORE_AI: "Restore AI profile",
        ActionKind.SET_HVAC: "Change climate state",
        ActionKind.RELEASE_HVAC: "Release climate control",
        ActionKind.EV_START: "Start EV charging",
        ActionKind.EV_STOP: "Stop EV charging",
        ActionKind.EV_SCHEDULE: "Schedule EV charging",
    }
    return labels.get(action.kind, display_state(action.kind))


def action_window(action: PlanAction) -> str:
    """Return a concise action execution window."""
    start = local_datetime(action.execute_not_before)
    end = local_datetime(action.execute_not_after)
    if start is None or end is None:
        return "Next planning window"
    start_label = date_time_label(start)
    if start.date() == end.date():
        return f"{start_label}-{end:%H:%M}"
    return f"{start_label}-{date_time_label(end)}"


def decision_data_quality_attrs(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Explain material input limitations without exposing internal safety weights."""
    if coordinator.data is None:
        return {}
    issue_codes = [issue for issue in coordinator.data.input_issues if not str(issue).startswith("advisory_")][:12]
    sources = confidence_sources(coordinator)
    numeric_sources = [source for source in sources if isinstance(source.get("confidence"), int | float)]
    weakest_score = min((float(source["confidence"]) for source in numeric_sources), default=1.0)
    limiting_sources = [
        limiting_source_evidence(coordinator, source)
        for source in numeric_sources
        if weakest_score < 1.0 and float(source["confidence"]) == weakest_score
    ][:8]

    if str(coordinator.data.health) == InputHealth.UNSAFE or coordinator.data.confidence <= 0:
        status = "Unsafe inputs"
        summary = "Inputs are not safe enough for automatic control."
    elif issue_codes:
        status = "Input issue"
        summary = f"{len(issue_codes)} input issue{'s are' if len(issue_codes) != 1 else ' is'} limiting this plan."
    elif limiting_sources:
        status = "Fallback data"
        names = ", ".join(str(source["input"]) for source in limiting_sources[:3])
        suffix = " and other inputs" if len(limiting_sources) > 3 else ""
        verb = "uses" if len(limiting_sources) == 1 else "use"
        summary = f"{names}{suffix} {verb} the weakest data source in this plan."
    elif coordinator.data.confidence < 1.0:
        status = "Limited data"
        summary = "Plan data quality is reduced, but no specific limiting source was recorded."
    else:
        status = "Good"
        summary = "No material input-quality limitation affected this plan."

    return {
        "plan_id": coordinator.data.plan_id,
        "status": status,
        "summary": summary,
        "limiting_inputs": limiting_sources,
        "input_issues": [{"code": str(issue), "description": plain_reason(str(issue))} for issue in issue_codes],
        "improvement_actions": confidence_improvement_actions(
            coordinator.data.confidence,
            confidence_health_score(coordinator.data.health),
            forecast_source_confidence(coordinator),
            sources,
            confidence_issue_groups(issue_codes),
        ),
    }


def limiting_source_evidence(
    coordinator: EnergyPlannerCoordinator,
    source: dict[str, Any],
) -> dict[str, Any]:
    """Return useful evidence for an input that limits the plan."""
    coverage = next(
        (item for item in forecast_coverage_sources(coordinator) if item.get("entity_id") == source.get("entity_id")),
        {},
    )
    evidence = {
        "input": source.get("input"),
        "entity_id": source.get("entity_id"),
        "source": source.get("source"),
        "reason": source.get("reason"),
        "coverage": coverage_summary(
            coverage,
            coordinator.data.horizon_hours if coordinator.data is not None else 0.0,
        ),
    }
    return {key: value for key, value in evidence.items() if value not in (None, "", {})}


def coverage_summary(coverage: dict[str, Any], horizon_hours: float) -> str | None:
    """Return a short forecast coverage explanation."""
    covered = coverage.get("covered_hours")
    if not isinstance(covered, int | float):
        return None
    return f"{float(covered):g} of {float(horizon_hours):g} planning hours available"


def confidence_issue_groups(issues: list[str]) -> dict[str, Any]:
    """Group input issues for existing improvement guidance."""
    groups = {
        "price": ("amber_import_price_", "amber_export_price_"),
        "pv": ("pv_forecast_",),
        "load": ("baseline_load_forecast_",),
        "battery": ("battery_soc_",),
        "ev": ("ev_",),
        "climate": ("daikin_", "climate_", "weather_"),
        "occupancy": ("person_", "occupancy_"),
    }
    return {
        name: {"issues": [issue for issue in issues if any(issue.startswith(prefix) for prefix in prefixes)][:8]}
        for name, prefixes in groups.items()
    }


def confidence_health_score(health: InputHealth | str) -> float:
    """Return confidence score contributed by input health."""
    if str(health) == InputHealth.HEALTHY:
        return 1.0
    if str(health) == InputHealth.DEGRADED:
        return 0.65
    return 0.0


def forecast_source_confidence(coordinator: EnergyPlannerCoordinator) -> float | None:
    """Return the forecast-source confidence used by the current plan when known."""
    latest = latest_forecast_snapshot(coordinator)
    confidence = latest.get("confidence") if isinstance(latest, dict) else None
    if isinstance(confidence, dict):
        value = confidence.get("forecast_source_confidence")
        if isinstance(value, int | float):
            return round(float(value), 4)
    if coordinator.data is None:
        return None
    health_score = confidence_health_score(coordinator.data.health)
    if coordinator.data.confidence < health_score:
        return coordinator.data.confidence
    return None


def confidence_sources(coordinator: EnergyPlannerCoordinator) -> list[dict[str, Any]]:
    """Return bounded source confidence evidence from the latest forecast snapshot."""
    latest = latest_forecast_snapshot(coordinator)
    confidence = latest.get("confidence") if isinstance(latest, dict) else None
    sources = confidence.get("sources") if isinstance(confidence, dict) else []
    if not isinstance(sources, list):
        return []
    return [
        {
            "input": confidence_source_label(source),
            "entity_id": source.get("entity_id"),
            "source": display_state(source.get("source", "unknown")),
            "confidence": source.get("confidence"),
            "confidence_percent": round(float(source.get("confidence", 0.0) or 0.0) * 100, 1),
            "reason": confidence_source_reason(source),
        }
        for source in sources[:12]
        if isinstance(source, dict)
    ]


def forecast_coverage_sources(coordinator: EnergyPlannerCoordinator) -> list[dict[str, Any]]:
    """Return bounded per-input temporal coverage from the current snapshot."""
    latest = latest_forecast_snapshot(coordinator)
    sources = latest.get("forecast_coverage") if isinstance(latest, dict) else []
    if not isinstance(sources, list):
        return []
    keys = (
        "config_key",
        "entity_id",
        "classification",
        "first_timestamp",
        "last_timestamp",
        "covered_hours",
        "continuous_hours",
        "longest_continuous_hours",
        "leading_missing_slots",
        "trailing_missing_slots",
        "internal_missing_slots",
        "leading_gap_filled_slots",
        "leading_gap_filled_hours",
    )
    return [
        {key: source.get(key) for key in keys if key in source} for source in sources[:12] if isinstance(source, dict)
    ]


def built_in_load_forecast_attrs(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Return bounded built-in model evidence without exposing stored profiles."""
    latest = latest_forecast_snapshot(coordinator)
    value = latest.get("built_in_load_forecast") if isinstance(latest, dict) else None
    if not isinstance(value, dict):
        value = {}
    keys = (
        "source",
        "source_entity_id",
        "status",
        "model_version",
        "contract_version",
        "trained_at",
        "last_attempt_at",
        "last_attempt_source_entity_id",
        "last_training_history",
        "last_training_status",
        "last_training_quality_failures",
        "last_training_validation",
        "unusable_since",
        "model_age_hours",
        "history_started_on",
        "history_ended_on",
        "history_days",
        "training_days",
        "complete_days",
        "fully_observed_days",
        "minimum_training_day_coverage",
        "history_coverage",
        "forecast_coverage",
        "recent_correction_factor",
        "first_expected_kw",
        "first_upper_kw",
        "quality_failures",
        "safety_gates_bypassed",
        "validation",
        "cleaning",
        "update_reason",
        "live_source_status",
        "live_source_outage_seconds",
        "outage_grace_minutes",
        "current_correction_applied",
        "fallback_applied",
        "fallback_status",
        "fallback_reason",
        "fallback_summary",
        "fallback_remaining_seconds",
        "recovery_pending",
        "recovery_stage",
        "sample_max_age_seconds",
        "uncertainty_margin_kw",
        "cost_estimates_degraded",
    )
    return {key: bounded_json(value.get(key)) for key in keys if value.get(key) is not None}


def action_load_forecast_attrs(
    coordinator: EnergyPlannerCoordinator,
    action_id: str,
) -> dict[str, Any]:
    """Return model health and load evidence aligned to one action."""
    latest = latest_forecast_snapshot(coordinator)
    rows = latest.get("action_load_forecasts") if isinstance(latest, dict) else None
    if not isinstance(rows, list):
        return {}
    row = next(
        (item for item in rows if isinstance(item, dict) and str(item.get("action_id", "")) == action_id),
        None,
    )
    if row is None:
        return {}
    model = built_in_load_forecast_attrs(coordinator)
    model.pop("first_expected_kw", None)
    model.pop("first_upper_kw", None)
    return {
        **model,
        "valid_at": bounded_json(row.get("valid_at")),
        "expected_kw": bounded_json(row.get("expected_kw")),
        "conservative_kw": bounded_json(row.get("conservative_kw")),
    }


def latest_forecast_snapshot(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Return forecast evidence belonging only to the published plan."""
    plan_id = None if coordinator.data is None else coordinator.data.plan_id
    if plan_id is None:
        return {}
    snapshots = coordinator.store.data.get("forecast_snapshots", [])
    if not isinstance(snapshots, list):
        return {}
    for item in reversed(snapshots):
        if isinstance(item, dict) and item.get("plan_id") == plan_id:
            return item
    retained = getattr(coordinator, "_retained_forecast_snapshot", {})
    if retained.get("plan_id") == plan_id:
        return retained
    return {}


def confidence_improvement_actions(
    overall: float,
    health_score: float,
    forecast_confidence: float | None,
    sources: list[dict[str, Any]],
    breakdown: dict[str, Any],
) -> list[str]:
    """Return prioritized actions to improve plan confidence."""
    actions: list[str] = []
    if forecast_confidence is not None and forecast_confidence <= health_score and forecast_confidence < 1.0:
        limiting_sources = [source for source in sources if source.get("confidence") == forecast_confidence]
        for source in limiting_sources[:4]:
            if source.get("source") == "Point Value Repeated":
                actions.append(
                    f"Replace {source['input']} ({source.get('entity_id')}) with an entity that exposes forecast data "
                    "for the planning horizon, or add source confidence metadata."
                )
            elif source.get("source") == "Invalid State":
                actions.append(f"Fix {source['input']} ({source.get('entity_id')}) so it has a numeric usable state.")
            else:
                actions.append(
                    f"Improve {source['input']} ({source.get('entity_id')}) source confidence or data quality."
                )
    if overall == health_score and health_score < 1.0:
        for name, details in breakdown.items():
            issues = details.get("issues", []) if isinstance(details, dict) else []
            if issues:
                actions.append(f"Resolve {name} input issue(s): {', '.join(str(issue) for issue in issues[:3])}.")
    if not actions and overall < 1.0:
        actions.append(
            "Use forecast-capable entities with confidence metadata for price, PV, load, and weather inputs."
        )
    if not actions:
        actions.append("Confidence is already at 100%; no action is needed.")
    return actions[:8]


def confidence_source_label(source: dict[str, Any]) -> str:
    """Return a readable configured input label."""
    labels = {
        "amber_import_price_entity": "Amber import price",
        "amber_export_price_entity": "Amber export price",
        "pv_forecast_entity": "PV forecast",
        "pv_forecast_secondary_entity": "Second PV forecast",
        "household_load_entity": "Built-in household load forecast",
        "weather_entity": "Weather forecast",
    }
    config_key = str(source.get("config_key", "unknown"))
    return labels.get(config_key, config_key.replace("_", " ").capitalize())


def confidence_source_reason(source: dict[str, Any]) -> str:
    """Return a readable reason for one confidence source score."""
    source_kind = source.get("source")
    if source_kind == "forecast_series":
        return "Forecast series found; confidence comes from entity metadata when present, otherwise 100%."
    if source_kind == "forecast_series_stitched":
        return "Timestamped forecast series were stitched, with the primary source taking precedence on overlap."
    if source_kind == "forecast_series_partial":
        return (
            "Forecast series coverage is shorter than the displayed planning horizon; coverage thresholds limit health."
        )
    if source_kind == "built_in_recorder_history":
        return "A local deterministic forecast learned from measured household load in Home Assistant Recorder."
    if source_kind == "point_value_repeated":
        return (
            "Only a current point value was found, so it is repeated across the planning horizon with a "
            "conservative fallback weight."
        )
    if source_kind == "point_value_only":
        return (
            "Only a current point value was found; required forecast coverage is unavailable and planning fails closed."
        )
    if source_kind == "invalid_state":
        return "The entity state could not be converted into usable forecast data."
    return "Confidence source was not classified."


def asset_name(asset: ActionAsset) -> str:
    """Return a readable asset name."""
    names = {
        ActionAsset.DAIKIN: "Climate",
        ActionAsset.ENPHASE: "Enphase", ActionAsset.ENPHASE_EXPORT_LIMIT: "Enphase Export Limit",
        ActionAsset.EV: "EV",
    }
    return names.get(asset, display_state(asset))


def reason_summary(reasons: Any) -> str:
    """Return a readable reason summary from one or more reason codes."""
    if isinstance(reasons, str):
        reasons = [reasons]
    if not isinstance(reasons, list):
        return ""
    readable = [plain_reason(reason) for reason in reasons[:4]]
    return "; ".join(reason for reason in readable if reason)


def plain_reason(value: Any) -> str:
    """Return a plain-English explanation for an internal reason or issue code."""
    text = str(value or "").strip()
    labels = {
        COMPANION_UPGRADE_REQUIRED: "Upgrade Enphase Energy to enable verified Export Limit recovery.",
        GATEWAY_CHANGED: "Export Limit ownership belongs to a different gateway.",
        TARGET_CHANGED: "Export Limit ownership belongs to a different mapped control.",
        GATEWAY_UNVERIFIED: "Waiting for Export Limit readback verified against the active gateway.",
        "ev_load_fallback_continue": "Consumption unavailable; continuing with conservative forecast limits.",
        "ev_load_fallback_waiting": "Waiting for a fresh consumption reading before starting.",
        "ev_load_fallback_capacity_pause": "Charging paused: conservative household capacity is insufficient.",
        "away_hvac_policy": "Nobody is home, so climate control can be reduced.",
        "occupied_comfort_within_bounds": "The home is occupied and temperature is already within the comfort range.",
        "manual_hvac_override_inactive": "No manual climate override is active.",
        "hvac_min_cycle": "The climate minimum cycle time is being respected.",
        "hvac_precondition_before_expensive_period": "Preconditioning before a more expensive electricity period.",
        "hvac_thermal_shift_before_expensive_period": (
            "Heating or cooling now because electricity is cheap and the home can coast through a later "
            "expensive period."
        ),
        "enphase_price_spread_above_threshold": "The forecast price spread is above the Enphase savings threshold.",
        "enphase_forecast_solar_export_value_above_threshold": (
            "Forecast solar surplus value is above the Enphase savings threshold."
        ),
        "enphase_insufficient_arbitrage_evidence_below_threshold": (
            "There is not enough forecast battery or solar value to justify Enphase profile ownership."
        ),
        "enphase_arbitrage_below_threshold": "The expected Enphase value is below the configured savings threshold.",
        "ev_vehicle_suspended": "The vehicle declined or paused charging; its SOC target remains separate.",
        "ev_wait_schedule_unvalidated": "The planner found no later schedule that reaches the target.",
        "ev_wait_misses_readiness_buffer": "Starting now protects the readiness buffer.",
        "ev_start_preserves_readiness_margin": "Starting now keeps more time before the ready-by deadline.",
        "ev_start_respects_dwell": "Starting now avoids a short charging or pause window.",
        "ev_start_preferred_by_constraints": "Starting now better satisfies the charging constraints.",
        "ev_start_preferred_by_policy": "Starting now follows the configured carbon or daylight preference.",
        "ev_start_clear_saving": "Starting now costs less across the modelled scenarios.",
        "ev_wait_preferred_by_constraints": "Waiting better satisfies the charging constraints.",
        "ev_wait_lower_cost": "Waiting costs less across the modelled scenarios.",
        "ev_wait_saving_uncertain": "The cost advantage of starting now depends on the energy source.",
        "ev_wait_no_clear_start_saving": "Waiting preserves readiness with no demonstrated saving from starting now.",
        "ev_wait_preferred_by_policy": "Waiting follows the configured scheduling preferences.",
        "minimum_dwell_active": "The current charging or pause period is still within its minimum duration.",
        "saving_below_schedule_change_threshold": "The modelled saving is below the schedule-change threshold.",
        "ev_soc_below_target": "The EV battery is below the target state of charge.",
        "least_cost_slots_before_ready_by": "Charging was placed in the cheapest slots before the ready-by time.",
        "least_cost_solar_aware_slots_before_ready_by": (
            "Charging was placed in the lowest effective-cost slots, including forecast solar surplus."
        ),
        "daylight_lowest_effective_cost_slots": (
            "Charging was placed in the lowest effective-cost complete daylight window."
        ),
        "daylight_lowest_effective_cost_with_ready_by_fallback": (
            "Daylight and ready-by charging were combined after comparing their estimated effective cost."
        ),
        "ev_daylight_lowest_cost_selected": "A complete lowest-cost daylight charging window was selected.",
        "ev_daylight_candidate_not_selected": (
            "The daylight candidate was not selected after checking capacity, readiness and estimated cost."
        ),
        "ev_daylight_lowest_cost_charge_now": "The EV is in its selected lowest-cost daylight window.",
        "ev_daylight_lowest_cost_with_ready_by_fallback": (
            "Daylight and ready-by charging were combined after checking capacity, readiness and estimated cost."
        ),
        "ev_daylight_forecast_incomplete": (
            "The complete remaining sunrise-to-sunset forecast is not available, so ready-by scheduling is used."
        ),
        "ev_daylight_window_not_before_ready_by": (
            "No complete daylight window ends before the next ready-by deadline."
        ),
        "ev_daylight_continuous_capacity_insufficient": (
            "Daylight cannot fit one complete continuous session, so ready-by scheduling is used."
        ),
        "ev_daylight_no_eligible_charge": ("No daylight slot is eligible under the configured charging constraints."),
        "ev_daylight_deferred_active_session": (
            "The confirmed continuous charging session takes precedence over daylight replanning."
        ),
        "ev_daylight_deferred_opportunistic_charge": (
            "The current opportunistic-price charging request takes precedence over daylight scheduling."
        ),
        "configured_target": "The configured EV target state of charge is being used.",
        "history_max_daily_consumption": "Trip history raised the EV target to cover recent driving.",
        "battery_floor": "The battery reserve limit must be respected.",
        "enphase_min_savings": "The Enphase savings threshold must be met.",
        "enphase_profile_hold": "The Enphase profile hold period must be respected.",
        "ready_by": "The EV ready-by time must be respected.",
        "comfort": "The climate comfort range must be respected.",
    }
    if text in labels:
        return labels[text]
    return display_state(text)


def plain_key(value: Any) -> str:
    """Return a readable attribute key."""
    labels = {
        "reason_codes": "Reasons",
        "hvac_mode": "Climate mode",
        "target_temperature": "Target temperature C",
        "current_temperature": "Current temperature C",
        "current_power_kw": "Current power kW",
        "outdoor_temperature": "Outdoor temperature C",
        "occupied_temperature_low": "Comfort low C",
        "occupied_temperature_high": "Comfort high C",
        "target_soc_percent": "Target SOC percent",
        "ready_by": "Ready by",
        "daylight_lowest_cost_enabled": "Daylight lowest-cost enabled",
        "daylight_lowest_cost_applicable": "Daylight window applicable",
        "daylight_forecast_complete": "Daylight forecast complete",
        "daylight_lowest_cost_selected": "Daylight schedule selected",
        "daylight_window_start_utc": "Sunrise",
        "daylight_window_end_utc": "Sunset",
        "daylight_lowest_cost_reason": "Daylight scheduling status",
        "daylight_lowest_cost": "Daylight lowest-cost charging",
        "allocation_source": "Allocation source",
        "allocation_source_now": "Current allocation source",
        "arbitrage_value": "Estimated value",
        "arbitrage_source": "Value source",
        "arbitrage_direction": "Battery strategy",
        "execute_not_before": "Start",
        "execute_not_after": "End",
    }
    text = str(value)
    return labels.get(text, display_state(text))


def date_time_label(value: Any) -> str | None:
    """Return an explicit local date and time for a planned action."""
    parsed = local_datetime(value)
    if parsed is None:
        return value if isinstance(value, str) and value else None
    return f"{parsed:%a} {parsed.day} {parsed:%b}, {parsed:%H:%M}"


def local_datetime(value: Any) -> datetime | None:
    """Return a datetime converted to Home Assistant's configured timezone."""
    parsed: datetime
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        return parsed
    return dt_util.as_local(parsed)


def display_state(value: Any) -> str:
    """Return a short user-facing state string."""
    text = str(value or "unknown").strip().replace("_", " ")
    if not text:
        return "Unknown"
    words = []
    for word in text.split():
        upper = word.upper()
        words.append(upper if upper in {"AI", "EV", "HVAC", "PV", "SOC"} else word.capitalize())
    return " ".join(words)


def bounded_json(value: Any, *, depth: int = 0) -> Any:
    """Convert retained evidence without walking the discarded payload."""
    if depth >= 4:
        return "<truncated>"
    if isinstance(value, dict):
        return {str(key): bounded_json(item, depth=depth + 1) for key, item in islice(value.items(), 16)}
    if isinstance(value, list):
        items = [bounded_json(item, depth=depth + 1) for item in value[:12]]
        if len(value) > 12:
            items.append({"truncated_count": len(value) - 12})
        return items
    normalized = to_jsonable(value)
    if isinstance(normalized, dict | list):
        return bounded_json(normalized, depth=depth)
    return normalized
