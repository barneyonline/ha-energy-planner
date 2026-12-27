"""Non-commanding active-mode preflight checks."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .ai_ownership import minimum_window
from .battery_policy import strategies
from .const import (
    AI_PLANNING_OPTIONS,
    CONF_AI_ADVISOR_SERVICE,
    CONF_AI_PLANNING_PROVIDER,
    CONF_AMBER_EXPORT_PRICE,
    CONF_BATTERY_CHARGE,
    CONF_BATTERY_DISCHARGE,
    CONF_BATTERY_NET_POWER,
    CONF_BATTERY_PRESERVE,
    CONF_BATTERY_WEAR_COST,
    CONF_BYPASS_SAFETY_GATES,
    CONF_CLIMATE_AUTOMATIONS,
    CONF_CLIMATE_CONTROL_ENABLED,
    CONF_CLIMATE_ZONES,
    CONF_DAIKIN_CLIMATE,
    CONF_DECISION_SOURCE,
    CONF_DEFAULT_READY_BY,
    CONF_DRY_RUN,
    CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED,
    CONF_ENPHASE_BATTERY_IMPORT_CONTROL_ENABLED,
    CONF_ENPHASE_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_ENTITY,
    CONF_ENPHASE_PROFILE,
    CONF_EV_CHARGER,
    CONF_EV_CONTROL_ENABLED,
    CONF_EV_KEEP_CHARGER_ON,
    CONF_EV_SMART_CHARGING,
    CONF_GRID_NET_POWER,
    CONF_HOUSEHOLD_LOAD,
    CONF_MAX_DAILY_EXPORT_LIMIT_ACTIONS,
    CONF_PERSON_ENTITIES,
    CONF_PLANNER_ENABLED,
    CONF_PRECONDITION_RESUME_LEAD_MINUTES,
    CONF_UPDATE_INTERVAL_MINUTES,
)
from .discovery import CapabilityDiscovery
from .enphase_export_limit import EXPORT_IDENTITY_ISSUES, EXPORT_SERVICES, current_tariff_blocks
from .entry_data import combined_entry_data, remove_retired_config_keys
from .ev_policy import EV_DEFAULTS
from .export_limit_cooldown import same_control
from .export_limit_policy import EXPORT_ASSET, ExportTariffCache, area_safe
from .load_forecast import FORECAST_CONTRACT_VERSION
from .models import ActionAsset
from .planner import confidence_eligible_control_areas
from .planner_values import as_utc as _as_utc
from .planner_values import parse_utc_datetime, split_entity_ids
from .safety import (
    DRY_RUN_READY_CYCLES_REQUIRED,
    FORCED_AREAS,
    control_pause_status,
    is_restored_state,
    parse_production_state,
    partition_control_areas_by_pause,
    strict_bool,
)
from .storage import audit_records

_EVIDENCE_OPTION_EXCLUSIONS = {
    *AI_PLANNING_OPTIONS,
    CONF_AI_ADVISOR_SERVICE,
    CONF_DEFAULT_READY_BY,
    CONF_PRECONDITION_RESUME_LEAD_MINUTES,
    CONF_UPDATE_INTERVAL_MINUTES, CONF_BATTERY_DISCHARGE, CONF_BATTERY_CHARGE, CONF_BATTERY_PRESERVE,
    CONF_ENPHASE_BATTERY_IMPORT_CONTROL_ENABLED,
    CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED, CONF_BATTERY_WEAR_COST,
    "ai_enabled",
    "ai_timeout_seconds",
    CONF_DRY_RUN,
    CONF_PLANNER_ENABLED,
    CONF_EV_CONTROL_ENABLED,
    CONF_CLIMATE_CONTROL_ENABLED,
    CONF_ENPHASE_CONTROL_ENABLED,
    "ev_connected_helper",
    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
    CONF_MAX_DAILY_EXPORT_LIMIT_ACTIONS,
}
_OPTIONAL_POWER_METERS = {CONF_GRID_NET_POWER, CONF_BATTERY_NET_POWER}
_EVIDENCE_ENTRY_EXCLUSIONS = {
    *_OPTIONAL_POWER_METERS,
    CONF_AI_ADVISOR_SERVICE,
    "ai_task_entity",
    "haeo_config_entry_id",
    "haeo_entry_id",
    "haeo_optimize_service",
}


@dataclass(slots=True)
class PreflightEvidence:
    """One current evaluation of automatic control readiness."""

    entry_data: dict[str, Any]
    options: dict[str, Any]
    control_areas: dict[str, Any]
    discovery: dict[str, Any]
    current_plan: dict[str, Any]
    production: dict[str, Any]
    recorder: dict[str, Any]
    recorder_required: bool
    control_paused: bool
    control_area_blocking: bool
    safe_to_activate_now: bool
    active_control_ready: bool

    @property
    def authorized_areas(self) -> list[str]:
        """Only armed control can use the currently operational areas."""
        return list(self.control_areas["operational"]) if self.active_control_ready else []


def evaluate_preflight(
    hass: HomeAssistant,
    coordinator: Any,
    *,
    options_override: dict[str, Any] | None = None,
    export_limit_override: dict[str, Any] | None = None,
    require_export_write_gate: bool = False,
    now: datetime | None = None,
) -> PreflightEvidence:
    """Evaluate live authority and per-area readiness from the same evidence."""
    entry_data = combined_entry_data(coordinator.entry)
    options = coordinator.options if options_override is None else {**coordinator.options, **options_override}
    forced_areas = getattr(coordinator, "forced_areas", ())
    if forced_areas:
        options = {**options, FORCED_AREAS: tuple(forced_areas)}
    now = dt_util.utcnow() if now is None else now
    plan = getattr(coordinator, "data", None)
    if plan is not None and export_limit_override is not None:
        plan = replace(plan, control_area_health={**plan.control_area_health, EXPORT_ASSET: export_limit_override})
    export_write_blocked = require_export_write_gate and _export_activation_blocked(coordinator)
    control_areas, discovery = _runtime_control_area_report(
        hass,
        entry_data,
        options,
        plan=plan,
        pause=coordinator.store.data.get("control_pause"),
        now=now,
        export_ownership=coordinator.store.data.get("ownership", {}).get(EXPORT_ASSET, {}),
        export_reconciliation_pending=getattr(coordinator, "_export_reconcile_pending", False),
        export_plan_unconfirmed=_export_plan_unconfirmed(coordinator),
        export_write_blocked=export_write_blocked,
        check_export_tariff=True,
        export_tariff_cache=getattr(coordinator, "_preflight_tariff_cache", None),
    )
    recorder = _recorder_report(hass)
    recorder_required = bool(entry_data.get(CONF_HOUSEHOLD_LOAD)) and control_areas["required"] != [EXPORT_ASSET]
    evidence_fingerprint = production_evidence_fingerprint(entry_data, options)
    production = _production_report(
        coordinator.store.data,
        options,
        control_areas,
        expected_evidence_fingerprint=evidence_fingerprint,
        now=now,
    )
    current_plan = _current_plan_report(
        plan,
        now=now,
        last_refresh_metadata=getattr(coordinator, "last_refresh_metadata", None),
    )
    export_safe = (EXPORT_ASSET in control_areas["confidence_eligible"]
                   and area_safe(plan)
                   and current_plan["fresh"] and current_plan["last_refresh_succeeded"])
    # An override cannot make an unsafe, stale or empty plan usable. Export
    # retains its separate tariff, gateway and readback requirements.
    forced_ready = [
        area for area in control_areas["confidence_eligible"]
        if area in forced_areas and area != EXPORT_ASSET
        and current_plan.get("current") and current_plan.get("input_health_safe")
        and current_plan["fresh"] and current_plan["last_refresh_succeeded"]
        and (current_plan.get("usable_optimization_horizon_hours") or 0) > 0
    ]
    normal_ready = control_areas["confidence_eligible"]
    if forced_areas:
        normal_options = {key: value for key, value in options.items() if key != FORCED_AREAS}
        normal_ready = confidence_eligible_control_areas(plan, control_areas["available"], normal_options)
        # Only the overridden asset's own hold can delay retiring its exception.
        context = getattr(coordinator, "_last_decision_context", None)
        ownership = coordinator.store.data.get("ownership", {})
        for asset, changed in (
            (ActionAsset.EV, getattr(context, "ev_evidence", {}).get("last_transition_at")),
            (ActionAsset.ENPHASE, ownership.get("enphase_profile_changed_at")),
        ):
            transition = parse_utc_datetime(changed)
            if (asset in forced_areas and transition
                    and now < transition + minimum_window(asset, normal_options)):
                normal_ready = [area for area in normal_ready if area != asset]
    general_ready = current_plan["safe"] and (not recorder_required or recorder["available"])
    control_areas["normal_ready"] = [
        area for area in normal_ready if (export_safe if area == EXPORT_ASSET else general_ready)
    ]
    control_areas["operational"] = [
        area for area in control_areas["confidence_eligible"]
        if area in control_areas["normal_ready"] or area in forced_ready
    ]
    recorder_required = recorder_required and not export_safe and not forced_ready
    current_plan["forced_ready"] = forced_ready
    if forced_ready and not general_ready:
        current_plan["safe"] = True
        current_plan["message"] = "Force Active permits a fresh plan with limited planning evidence."
    current_plan["legacy_safe"] = current_plan["safe"]
    current_plan["export_limit_safe"] = bool(export_safe)
    if export_safe:
        current_plan["safe"] = True
        current_plan["message"] = "Export Limit has fresh tariff and gateway readback evidence."
    if options.get(CONF_DECISION_SOURCE) == "ai" and (plan is None or not coordinator._ai_plan_current(plan)):
        current_plan["safe"] = False
        current_plan["waiting_for_ai"] = True
        current_plan["message"] = "Waiting for a valid AI schedule."
        control_areas["operational"] = []
        control_areas["normal_ready"] = []
    control_paused = bool(control_areas["ready"] and not control_areas["available"])
    control_area_blocking = bool(control_areas["required"] and not control_areas["ready"])
    safe_to_activate_now = (
        not control_area_blocking
        and (not recorder_required or recorder["available"])
        and bool(control_areas["available"])
        and production["dry_run_evidence_complete"]
        and current_plan["safe"]
        and bool(control_areas["confidence_eligible"])
        and production["device_controls_enabled"]
        and not control_paused
    )
    production["safe_to_activate_now"] = safe_to_activate_now
    production["safety_gates_bypassed"] = False
    arm_confirmed = not require_export_write_gate or getattr(coordinator, "_operator_arm_confirmed", lambda: True)()
    active_control_ready = safe_to_activate_now and production["armed"] and arm_confirmed and not (
        export_write_blocked and control_areas["required"] == [EXPORT_ASSET]
    )
    return PreflightEvidence(
        entry_data=entry_data, options=options, control_areas=control_areas, discovery=discovery,
        current_plan=current_plan, production=production, recorder=recorder, recorder_required=recorder_required,
        control_paused=control_paused, control_area_blocking=control_area_blocking,
        safe_to_activate_now=safe_to_activate_now, active_control_ready=active_control_ready,
    )


def build_preflight_report(
    hass: HomeAssistant,
    coordinator: Any,
    *,
    options_override: dict[str, Any] | None = None,
    export_limit_override: dict[str, Any] | None = None,
    require_export_write_gate: bool = False,
) -> dict[str, Any]:
    """Return a redacted readiness report without calling device services."""
    evidence = evaluate_preflight(
        hass, coordinator, options_override=options_override, export_limit_override=export_limit_override,
        require_export_write_gate=require_export_write_gate,
    )
    control_areas, current_plan, production = evidence.control_areas, evidence.current_plan, evidence.production
    entity_report = _entity_report(
        hass, evidence.entry_data, required_areas=control_areas["required"],
        planning_provider=(evidence.options.get(CONF_AI_PLANNING_PROVIDER)
                           if current_plan.get("waiting_for_ai") else None),
    )
    service_report = _service_report(hass, control_areas["required"])
    safety = _safety_report(evidence.options)
    confidence_eligible_areas = control_areas["confidence_eligible"]
    checks = [
        {
            "check": "safe_first_run_mode",
            "ok": safety["safe_first_run_mode"],
            "blocking": False,
            "message": (
                "Planner is disabled and dry-run is enabled."
                if safety["safe_first_run_mode"]
                else "Planner is not in the default first-run safe mode."
            ),
        },
        {
            "check": "configured_entities_available",
            "ok": not entity_report["missing"] and not entity_report["unavailable"],
            "blocking": evidence.control_area_blocking,
            "message": _availability_message(
                "All configured entities are present and available.",
                missing=entity_report["missing"],
                unavailable=entity_report["unavailable"],
            ),
        },
        {
            "check": "configured_services_available",
            "ok": not service_report["missing"] and not service_report["unavailable"],
            "blocking": evidence.control_area_blocking,
            "message": _availability_message(
                "All configured services are registered.",
                missing=service_report["missing"],
                unavailable=service_report["unavailable"],
            ),
        },
        {
            "check": "required_control_areas_supported",
            "ok": not evidence.control_area_blocking,
            "blocking": True,
            "message": _control_area_message(control_areas, evidence.discovery),
        },
        {
            "check": "recorder_available",
            "ok": evidence.recorder["available"],
            "blocking": evidence.recorder_required,
            "message": "Recorder is available for history imports."
            if evidence.recorder["available"]
            else "Recorder is not detected.",
        },
        {
            "check": "dry_run_evidence_complete",
            "ok": production["dry_run_evidence_complete"],
            "blocking": False,
            "message": _production_gate_message(production),
        },
        {
            "check": "production_gate_ready",
            "ok": production["dry_run_evidence_complete"],
            "blocking": False,
            "deprecated_alias_for": "dry_run_evidence_complete",
            "message": _production_gate_message(production),
        },
        {
            "check": "control_not_paused",
            "ok": not evidence.control_paused,
            "blocking": True,
            "message": (
                "At least one ready control area is not paused."
                if not evidence.control_paused
                else "Every ready control area is paused."
            ),
        },
        {
            "check": "current_plan_safe",
            "ok": current_plan["safe"],
            "blocking": True,
            "message": current_plan["message"],
        },
        {
            "check": "control_area_confidence_eligible",
            "ok": bool(confidence_eligible_areas),
            "blocking": True,
            "message": (
                f"Confidence-eligible control areas: {_bounded_join(confidence_eligible_areas)}."
                if confidence_eligible_areas
                else "No ready, unpaused control area clears its configured confidence thresholds."
            ),
        },
        {
            "check": "production_control_armed",
            "ok": production["armed"],
            "blocking": False,
            "message": (
                "Production control is armed."
                if production["armed"]
                else (
                    "Production control has not been armed. Review preflight, then use Arm production control "
                    "when ready."
                )
            ),
        },
    ]
    return {
        "ok": evidence.active_control_ready,
        "active_control_ready": evidence.active_control_ready,
        "safe_to_activate_now": evidence.safe_to_activate_now,
        "safety_gates_bypassed": False,
        "current_plan": current_plan,
        "mode": safety,
        "production": production,
        "checks": checks,
        "entities": entity_report,
        "services": service_report,
        "recorder": evidence.recorder,
        "control_areas": control_areas,
        "discovery": evidence.discovery,
        "audit": _audit_report(coordinator.store.data),
    }


def _apply_ev_keep_on_preflight(
    discovery: dict[str, Any],
    entry_data: dict[str, Any],
    options: dict[str, Any],
) -> None:
    """Block production readiness when keep-on lacks persistent control."""
    if not strict_bool(options.get(CONF_EV_KEEP_CHARGER_ON), default=False):
        return
    entity_id = entry_data.get(CONF_EV_CHARGER) or entry_data.get(CONF_EV_SMART_CHARGING)
    ev_discovery = discovery["ev"]
    persistent_control = ev_discovery.get("details", {}).get(
        "persistent_control", {}
    )
    if (
        entity_id
        and str(entity_id).split(".", 1)[0] in {"switch", "input_boolean"}
        and persistent_control.get("available") is True
    ):
        return
    issues = list(ev_discovery.get("issues", []))
    issue = (
        "ev_keep_on_control_unavailable"
        if persistent_control.get("stateful") is True
        else "ev_keep_on_requires_stateful_control"
    )
    if issue not in issues:
        issues.append(issue)
    ev_discovery["issues"] = issues
    ev_discovery["supported"] = False


def _availability_message(success_message: str, *, missing: list[str], unavailable: list[str]) -> str:
    """Return a concise availability check message."""
    details = []
    if missing:
        details.append(f"missing: {_bounded_join(missing)}")
    if unavailable:
        details.append(f"unavailable: {_bounded_join(unavailable)}")
    if not details:
        return success_message
    return f"Configured references are not ready; {'; '.join(details)}."


def _production_gate_message(production: dict[str, Any]) -> str:
    """Return a concise production gate readiness message."""
    if production.get("dry_run_evidence_complete", production.get("ready_to_arm", False)) is True:
        return "Production gate has enough dry-run evidence and the configured control areas are explicitly enabled."

    details: list[str] = []
    dry_run_ready_cycles = parse_production_state(production).dry_run_ready_cycles
    if dry_run_ready_cycles < DRY_RUN_READY_CYCLES_REQUIRED:
        details.append(f"{dry_run_ready_cycles}/{DRY_RUN_READY_CYCLES_REQUIRED} healthy dry-run cycles recorded")
    required_areas = list(production.get("required_control_areas", []))
    if "required_control_areas" in production and not required_areas:
        details.append("no configured control areas are enabled")
    if not details:
        return "Production gate is not ready to arm yet."
    return f"Production gate is not ready to arm yet; {'; '.join(details)}."


def _current_plan_report(
    plan: Any,
    *,
    now: datetime | None = None,
    last_refresh_metadata: Any = None,
) -> dict[str, Any]:
    """Return whether a current plan has enough priced coverage for activation."""
    now = _as_utc(now or dt_util.utcnow())
    if plan is None:
        return {
            "present": False,
            "healthy": False,
            "current": False,
            "adequate_coverage": False,
            "usable_optimization_horizon_hours": None,
            "required_optimization_horizon_hours": 8.0,
            "fresh": False,
            "last_refresh_succeeded": False,
            "safe": False,
            "message": "No current plan is available.",
        }
    health = str(getattr(plan, "health", ""))
    status = str(getattr(plan, "status", ""))
    confidence = float(getattr(plan, "confidence", 0.0) or 0.0)
    interval_minutes = max(int(getattr(plan, "interval_minutes", 5) or 5), 1)
    max_age = timedelta(minutes=max(interval_minutes * 2, 15))
    created_at = parse_utc_datetime(getattr(plan, "created_at", None))
    plan_age = None if created_at is None else now - created_at
    fresh = bool(plan_age is not None and timedelta(0) <= plan_age <= max_age)
    refresh = dict(last_refresh_metadata) if isinstance(last_refresh_metadata, dict) else {}
    refresh_completed_at = parse_utc_datetime(refresh.get("completed_at"))
    refresh_age = None if refresh_completed_at is None else now - refresh_completed_at
    last_refresh_succeeded = bool(
        refresh.get("succeeded") is True and refresh_age is not None and timedelta(0) <= refresh_age <= max_age
    )
    configured_horizon = max(float(getattr(plan, "horizon_hours", 0.0) or 0.0), 0.0)
    required_horizon = min(configured_horizon, 8.0) if configured_horizon else 8.0
    usable_horizon_value = getattr(plan, "estimated_cost_horizon_hours", None)
    try:
        usable_horizon = float(usable_horizon_value) if usable_horizon_value is not None else None
    except (TypeError, ValueError):
        usable_horizon = None
    issues = [str(issue) for issue in list(getattr(plan, "input_issues", []) or [])]
    healthy = health == "healthy"
    input_health_safe = health in {"healthy", "degraded"}
    current = status == "current"
    adequate_coverage = bool(
        usable_horizon is not None
        and usable_horizon >= required_horizon
        and not any("incomplete_horizon" in issue for issue in issues if not issue.startswith("advisory_"))
    )
    safe = input_health_safe and current and confidence > 0 and adequate_coverage and fresh and last_refresh_succeeded
    if safe:
        health_label = "healthy" if healthy else "degraded"
        message = f"Current {health_label} plan has {usable_horizon:g} usable priced hours."
    elif not input_health_safe:
        message = "Current plan has unsafe required inputs."
    elif not current:
        message = "The latest plan is not current."
    elif not fresh:
        message = "The latest plan is older than the allowed refresh age."
    elif not last_refresh_succeeded:
        message = "No recent successful coordinator refresh confirms the current plan."
    elif not adequate_coverage:
        shown = "unknown" if usable_horizon is None else f"{usable_horizon:g}"
        message = f"Usable priced coverage is {shown} hours; at least {required_horizon:g} hours are required."
    else:
        message = "Current plan confidence is zero."
    return {
        "present": True,
        "healthy": healthy,
        "input_health_safe": input_health_safe,
        "current": current,
        "confidence": confidence,
        "adequate_coverage": adequate_coverage,
        "fresh": fresh,
        "age_seconds": None if plan_age is None else round(plan_age.total_seconds(), 3),
        "maximum_age_seconds": round(max_age.total_seconds(), 3),
        "last_refresh_succeeded": last_refresh_succeeded,
        "last_successful_refresh_at": None if refresh_completed_at is None else refresh_completed_at.isoformat(),
        "usable_optimization_horizon_hours": usable_horizon,
        "required_optimization_horizon_hours": required_horizon,
        "safe": safe,
        "message": message,
    }


def _bounded_join(values: list[str], *, limit: int = 5) -> str:
    """Return a short comma-separated list."""
    visible = [str(value) for value in values[:limit]]
    if len(values) > limit:
        visible.append(f"{len(values) - limit} more")
    return ", ".join(visible)


def _entity_report(
    hass: HomeAssistant,
    entry_data: dict[str, Any],
    *,
    required_areas: list[str] | None = None,
    include_shared: bool = True,
    planning_provider: str | None = None,
) -> dict[str, Any]:
    configured = _configured_entities(
        entry_data,
        required_areas=required_areas,
        include_shared=include_shared,
    )
    if planning_provider and planning_provider not in configured:
        configured.append(planning_provider)
    advisory_entities: set[str] = set()
    missing: list[str] = []
    unavailable: list[str] = []
    advisory_missing: list[str] = []
    advisory_unavailable: list[str] = []
    for entity_id in configured:
        state = hass.states.get(entity_id)
        if state is None:
            target = advisory_missing if entity_id in advisory_entities else missing
            target.append(entity_id)
        elif (is_restored_state(state)
              or _entity_unavailable(entity_id, getattr(state, "state", ""))):
            target = (
                advisory_unavailable
                if entity_id in advisory_entities
                else unavailable
            )
            target.append(entity_id)
    return {
        "configured": configured,
        "missing": missing,
        "unavailable": unavailable,
        "advisory_missing": advisory_missing,
        "advisory_unavailable": advisory_unavailable,
        "available_count": (
            len(configured)
            - len(missing)
            - len(unavailable)
            - len(advisory_missing)
            - len(advisory_unavailable)
        ),
    }


def _entity_unavailable(entity_id: str, state_value: Any) -> bool:
    """Return true when a configured entity cannot be used for preflight."""
    state = str(state_value or "").lower()
    domain = entity_id.split(".", 1)[0]
    # AI Tasks and momentary controls can remain unknown until first use.
    if domain in {"ai_task", "button", "input_button"}:
        return state == "unavailable"
    return state in {"unknown", "unavailable"}


def _service_report(hass: HomeAssistant, required_areas: list[str]) -> dict[str, Any]:
    configured = (
        [f"enphase_ev.{name}" for name in EXPORT_SERVICES] if EXPORT_ASSET in required_areas else []
    )
    unavailable: list[str] = []
    for service_name in configured:
        domain, service = service_name.split(".", 1)
        has_service = getattr(hass.services, "has_service", None)
        if callable(has_service) and not has_service(domain, service):
            unavailable.append(service_name)
    return {
        "configured": configured,
        "missing": [],
        "unavailable": unavailable,
    }

def _recorder_report(hass: HomeAssistant) -> dict[str, Any]:
    components: Collection[str] = getattr(getattr(hass, "config", None), "components", set())
    data = getattr(hass, "data", {})
    available = "recorder" in components or (isinstance(data, dict) and "recorder" in data)
    return {"available": available}


def _safety_report(options: dict[str, Any]) -> dict[str, Any]:
    planner_enabled = strict_bool(options.get(CONF_PLANNER_ENABLED), default=False)
    dry_run = strict_bool(options.get(CONF_DRY_RUN), default=True)
    return {
        "planner_enabled": planner_enabled,
        "dry_run": dry_run,
        "safe_first_run_mode": not planner_enabled and dry_run,
        "active_mode_requested": planner_enabled and not dry_run,
    }


def _requires_enphase_control(options: dict[str, Any]) -> bool:
    """Profile control and automatic import strategies share Enphase preflight."""
    return strict_bool(options.get(CONF_ENPHASE_CONTROL_ENABLED), default=False) or bool(
        strategies(options, execute=True) & {"cfg", "rbd"}
    )


def _production_report(
    store_data: dict[str, Any],
    options: dict[str, Any],
    control_areas: dict[str, Any],
    *,
    expected_evidence_fingerprint: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return production readiness state."""
    production_state = parse_production_state(store_data.get("production"))
    production = production_state.raw
    pause = control_pause_status(
        store_data.get("control_pause", {}),
        now or dt_util.utcnow(),
    )
    device_controls = {
        "ev": strict_bool(options.get(CONF_EV_CONTROL_ENABLED), default=False),
        "climate": strict_bool(options.get(CONF_CLIMATE_CONTROL_ENABLED), default=False),
        "enphase": _requires_enphase_control(options),
        EXPORT_ASSET: strict_bool(options.get(CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED), default=False),
    }
    required_control_areas = list(control_areas.get("required", []))
    dry_run_ready_cycles = production_state.dry_run_ready_cycles
    any_required_area_configured = any(
        bool(control_areas.get("details", {}).get(area, {}).get("configured")) for area in required_control_areas
    )
    dry_run_evidence_complete = (
        dry_run_ready_cycles >= DRY_RUN_READY_CYCLES_REQUIRED
        and bool(required_control_areas)
        and any_required_area_configured
        and bool(expected_evidence_fingerprint)
        and production_state.dry_run_evidence_fingerprint == expected_evidence_fingerprint
    )
    return {
        "armed": production_state.armed,
        "armed_at": production.get("armed_at"),
        "acknowledged_at": production.get("acknowledged_at"),
        "dry_run_ready_cycles": dry_run_ready_cycles,
        "last_dry_run_ready_at": production.get("last_dry_run_ready_at"),
        "dry_run_evidence_fingerprint_matches": bool(
            expected_evidence_fingerprint
            and production_state.dry_run_evidence_fingerprint == expected_evidence_fingerprint
        ),
        "dry_run_evidence_complete": dry_run_evidence_complete,
        # Retained for one release for consumers of the old response schema.
        "ready_to_arm": dry_run_evidence_complete,
        "device_controls": device_controls,
        "device_controls_enabled": bool(required_control_areas),
        "required_control_areas": required_control_areas,
        "pause": pause,
    }


def production_evidence_fingerprint(entry_data: dict[str, Any], options: dict[str, Any]) -> str:
    """Bind dry-run evidence to the currently configured control contract."""
    entry_data = remove_retired_config_keys(entry_data.get("_ev_configuration", entry_data))
    # Preserve the hash of existing evidence recorded with normal safety gates.
    options = {**options.get("_ev_shared_options", options), CONF_BYPASS_SAFETY_GATES: False}
    if "ev_vehicles" in entry_data:
        entry_data["ev_vehicles"] = [
            {key: value for key, value in profile.items() if key != CONF_DEFAULT_READY_BY}
            for profile in entry_data["ev_vehicles"]
        ]
    aliases = {
        CONF_EV_CHARGER: CONF_EV_SMART_CHARGING,
    }
    for current_key, legacy_key in aliases.items():
        if not entry_data.get(current_key) and entry_data.get(legacy_key):
            entry_data[current_key] = entry_data[legacy_key]
    control_areas = _control_area_report(entry_data, options)
    configured = list(control_areas["configured"])
    payload = {
        # Runtime participation switches narrow or widen the currently active
        # surface but do not change the reviewed device mappings and policies.
        "configured_control_areas": configured,
        "details": {area: {"configured": True} for area in configured},
        "entry_data": {key: entry_data[key] for key in sorted(entry_data) if key not in _EVIDENCE_ENTRY_EXCLUSIONS},
        "load_forecast_contract_version": FORECAST_CONTRACT_VERSION,
        "options": {key: options[key] for key in sorted(options) if key != FORCED_AREAS
                    and key not in _EVIDENCE_OPTION_EXCLUSIONS
                    and not (key in EV_DEFAULTS and options[key] == EV_DEFAULTS[key])},
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _control_area_report(entry_data: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
    """Return configured, enabled, and required control surfaces."""
    configured = {
        "ev": any(
            bool(str(entry_data.get(key, "") or "").strip())
            for key in (
                CONF_EV_CHARGER,
                CONF_EV_SMART_CHARGING,
            )
        ),
        "hvac": bool(str(entry_data.get(CONF_DAIKIN_CLIMATE, "") or "").strip()),
        "enphase": bool(str(entry_data.get(CONF_ENPHASE_PROFILE, "") or "").strip()),
        EXPORT_ASSET: bool(entry_data.get(CONF_ENPHASE_EXPORT_LIMIT_ENTITY)),
    }
    enabled = {
        "ev": strict_bool(options.get(CONF_EV_CONTROL_ENABLED), default=False),
        "hvac": strict_bool(options.get(CONF_CLIMATE_CONTROL_ENABLED), default=False),
        "enphase": _requires_enphase_control(options),
        EXPORT_ASSET: strict_bool(options.get(CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED), default=False),
    }
    required = [area for area in ("ev", "hvac", "enphase", EXPORT_ASSET) if enabled[area]]
    return {
        "configured": [area for area, value in configured.items() if value],
        "enabled": [area for area, value in enabled.items() if value],
        "required": required,
        "details": {
            area: {
                "configured": configured[area],
                "enabled": enabled[area],
                "required": area in required,
            }
            for area in ("ev", "hvac", "enphase", EXPORT_ASSET)
        },
    }


def _runtime_control_area_report(
    hass: HomeAssistant,
    entry_data: dict[str, Any],
    options: dict[str, Any],
    *,
    plan: Any,
    pause: Any,
    now: datetime,
    export_ownership: dict[str, Any],
    export_reconciliation_pending: bool = False,
    export_plan_unconfirmed: bool = False,
    export_write_blocked: bool = False,
    check_export_tariff: bool = False,
    export_tariff_cache: ExportTariffCache | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return shared capability, pause, and confidence readiness by area."""
    control_areas = _control_area_report(entry_data, options)
    report = CapabilityDiscovery(hass, entry_data, options).inspect(export_ownership=export_ownership)
    export = report.enphase_export_limit
    tariff_issue = None
    if EXPORT_ASSET in control_areas["required"]:
        if export_reconciliation_pending:
            export.supported = False
            export.issues.append("export_reconciliation_pending")
        elif export_plan_unconfirmed:
            export.supported = False
            export.issues.append("current_plan_refresh_unconfirmed")
        elif export_write_blocked:
            export.supported = False
            export.issues.append("export_activation_pending")
        elif export.supported and area_safe(plan):
            planned = plan.control_area_health[EXPORT_ASSET]
            if not _export_feedback_matches_plan(planned.get("feedback"), export.details):
                export.supported = False
                export.issues.append("current_plan_refresh_unconfirmed")
            elif check_export_tariff:
                blocks, tariff_issue = current_tariff_blocks(
                    hass, entry_data.get(CONF_AMBER_EXPORT_PRICE), options, now,
                    preflight_cache=export_tariff_cache,
                )
                planned_blocks = planned.get("blocks")
                if tariff_issue is None and planned_blocks and planned_blocks[0] != blocks[0]:
                    tariff_issue = "export_tariff_changed"
            if tariff_issue is not None:
                export.supported = False
                export.issues.append(tariff_issue)
    discovery = report.as_dict()
    _apply_ev_keep_on_preflight(discovery, entry_data, options)
    _apply_control_area_readiness(hass, entry_data, control_areas, discovery)
    if EXPORT_ASSET in control_areas["required"]:
        for issue in export.issues:
            if issue == tariff_issue or issue in EXPORT_IDENTITY_ISSUES or issue in {
                "export_reconciliation_pending", "current_plan_refresh_unconfirmed", "export_activation_pending",
            }:
                control_areas["details"][EXPORT_ASSET]["reason"] = issue
                break
    ready = list(control_areas.get("ready", []))
    available, paused = partition_control_areas_by_pause(pause, now, ready)
    confidence_eligible = confidence_eligible_control_areas(plan, available, options)
    if area_safe(plan) and (str(getattr(plan, "health", "")) not in {"healthy", "degraded"}
                           or str(getattr(plan, "status", "")) != "current"):
        confidence_eligible = [area for area in confidence_eligible if area == EXPORT_ASSET]
    control_areas.update(
        {
            "available": available,
            "paused": paused,
            "confidence_eligible": confidence_eligible,
            "confidence_blocked": [
                area for area in available if area not in confidence_eligible
            ],
        }
    )
    return control_areas, discovery


def _export_feedback_matches_plan(planned: Any, observed: dict[str, Any]) -> bool:
    """Check that live feedback belongs to the control and gateway that informed the plan."""
    if not isinstance(planned, dict) or not planned.get("identity"):
        return False
    live_identity = observed.get("identity")
    return bool(
        live_identity and same_control(planned["identity"], live_identity)
        and planned.get("gateway_identity") == observed.get("gateway_identity")
    )


def _export_activation_blocked(coordinator: Any) -> bool:
    """Read the current Export Limit write gate for runtime-facing reports."""
    blocked = getattr(coordinator, "_export_write_blocked", None)
    return callable(blocked) and blocked()


def _export_plan_unconfirmed(coordinator: Any) -> bool:
    """Check whether the last attempt confirms the current Export Limit plan."""
    generation = getattr(coordinator, "_refresh_generation", None)
    refresh = getattr(coordinator, "last_refresh_metadata", None)
    return isinstance(refresh, dict) and (
        refresh.get("succeeded") is False
        or (generation is not None and refresh.get("generation", generation) != generation)
    )


def _apply_control_area_readiness(
    hass: HomeAssistant,
    entry_data: dict[str, Any],
    control_areas: dict[str, Any],
    discovery: dict[str, Any],
) -> None:
    """Annotate enabled areas so one device outage does not stop the others."""
    ready: list[str] = []
    blocked: list[str] = []
    details = control_areas.get("details", {})
    for area in control_areas.get("required", []):
        entities = _entity_report(
            hass,
            entry_data,
            required_areas=[area],
            include_shared=False,
        )
        supported = bool(discovery.get(area, {}).get("supported"))
        area_ready = bool(
            details.get(area, {}).get("configured")
            and supported
            and not entities["missing"]
            and not entities["unavailable"]
        )
        area_details = details.setdefault(area, {})
        area_details.update(
            {
                "ready": area_ready,
                "missing_entities": entities["missing"],
                "unavailable_entities": entities["unavailable"],
            }
        )
        (ready if area_ready else blocked).append(area)
    control_areas["ready"] = ready
    control_areas["blocked"] = blocked


def _control_area_message(control_areas: dict[str, Any], discovery: dict[str, Any]) -> str:
    """Return a concise capability message for required control areas."""
    required = list(control_areas.get("required", []))
    if not required:
        return "No configured control areas are enabled; capability discovery is advisory."
    ready = list(control_areas.get("ready", []))
    blocked = list(control_areas.get("blocked", []))
    if ready and not blocked:
        return f"Required control areas are supported: {_bounded_join(ready)}."
    if ready:
        return (
            f"Ready control areas: {_bounded_join(ready)}; "
            f"blocked areas remain isolated: {_bounded_join(blocked)}."
        )
    unsupported = [area for area in required if not bool(discovery[area]["supported"])]
    return f"Required control areas are unsupported: {_bounded_join(unsupported or blocked)}."


def _audit_report(store_data: dict[str, Any]) -> dict[str, Any]:
    entries = audit_records(store_data)
    recent = [_bounded_audit_entry(entry) for entry in entries[-10:]]
    return {
        "outcome_count": len(entries),
        "recent_outcomes": recent,
        "last_outcome": recent[-1] if recent else None,
    }


def _configured_entities(
    entry_data: dict[str, Any],
    *,
    required_areas: list[str] | None = None,
    include_shared: bool = True,
) -> list[str]:
    entity_ids: set[str] = set()
    for key, value in entry_data.items():
        if key in _OPTIONAL_POWER_METERS:
            continue
        control_area = _entity_control_area(key)
        if required_areas is not None and control_area is None and not include_shared:
            continue
        if required_areas is not None and control_area is not None and control_area not in required_areas:
            continue
        if key.endswith("_entity") or key in {CONF_CLIMATE_AUTOMATIONS, CONF_CLIMATE_ZONES, CONF_PERSON_ENTITIES}:
            entity_ids.update(split_entity_ids(value))
    return sorted(entity_ids)


def _entity_control_area(config_key: str) -> str | None:
    """Return the optional device-control area owning an entity mapping."""
    if config_key == CONF_PERSON_ENTITIES:
        return "hvac"
    if config_key.startswith("ai_"):
        return "ai"
    if config_key.startswith("ev_"):
        return "ev"
    if config_key.startswith(("daikin_", "climate_", "weather_")):
        return "hvac"
    if config_key == CONF_ENPHASE_EXPORT_LIMIT_ENTITY:
        return EXPORT_ASSET
    if config_key.startswith("enphase_"):
        return "enphase"
    return None


def _bounded_audit_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Project a record already validated by the canonical audit boundary."""
    allowed = {
        "attempted_at",
        "plan_id",
        "action_id",
        "asset",
        "kind",
        "result",
        "reason",
        "service_target",
    }
    return {key: entry.get(key) for key in allowed if key in entry}
