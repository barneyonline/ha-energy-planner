"""Read-only recovery explanations using the same evidence as the safety gate."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from .const import CONF_HOUSEHOLD_LOAD
from .ev_resilience import load_sample_max_age, load_sample_timestamp
from .ev_runtime import timestamp
from .load_forecast import normalize_power_kw
from .preflight import _control_area_report, build_preflight_report
from .safety import is_restored_state, parse_production_state, partition_control_areas_by_pause
from .startup_recovery import (
    STARTUP_AUTO_RECOVERY_ACTIVE_STATUSES,
    STARTUP_AUTO_RECOVERY_REQUIRED_RUNS,
    STARTUP_AUTO_RECOVERY_VALIDATION_INTERVAL_SECONDS,
)

if TYPE_CHECKING:
    from .coordinator import EnergyPlannerCoordinator


def recovery_details(coordinator: EnergyPlannerCoordinator, now: datetime) -> dict[str, Any]:
    """Explain sample acceptance separately from startup authority and plan health."""
    stored = coordinator.store.data
    production = parse_production_state(stored.get("production"))
    raw = production.raw.get("startup_auto_recovery")
    startup = raw if isinstance(raw, dict) else {}
    status = startup.get("status", "inactive")
    requested = coordinator.automatic_control_requested
    retrying = requested and status in STARTUP_AUTO_RECOVERY_ACTIVE_STATUSES
    entity_id = coordinator.entry_data.get(CONF_HOUSEHOLD_LOAD)
    raw = stored.get("load_source_outage")
    outage = raw if isinstance(raw, dict) and raw.get("entity_id") == entity_id else {}
    states = getattr(coordinator.hass, "states", None)
    state = states.get(entity_id) if states is not None and entity_id else None
    attrs = getattr(state, "attributes", {}) or {}
    sample = load_sample_timestamp(state)
    started = timestamp(outage.get("started_at"))
    age = (now - sample).total_seconds() if sample else None
    max_age = load_sample_max_age(coordinator.options).total_seconds()
    pending = bool(outage) or bool(getattr(coordinator, "_load_recovery_pending", False))
    reason, summary = "inactive", "No recovery pending"
    if pending and not outage:
        # The source reading has already passed; only the healthy-plan handoff remains.
        reason, summary = "waiting_for_plan", "Consumption readings accepted; waiting for a healthy plan"
    elif outage:
        unit = str(attrs.get("unit_of_measurement") or attrs.get("unit") or "")
        if is_restored_state(state) or normalize_power_kw(getattr(state, "state", None), unit) is None:
            reason, summary = "sample_unavailable", "Waiting for a valid consumption reading"
        elif sample is None:
            reason, summary = "sample_timestamp_missing", "Consumption sample timestamp is missing or invalid"
        elif age is not None and age < 0:
            reason, summary = "sample_in_future", "Consumption sample timestamp is in the future"
        elif age is not None and age > max_age:
            reason, summary = "sample_too_old", "Consumption sample is too old"
        elif started is not None and sample < started:
            reason, summary = "sample_before_outage", "Waiting for a consumption sample taken after the outage"
        else:
            reason, summary = "waiting_for_plan", "Consumption readings ready; waiting for a healthy plan"
    elif retrying:
        summaries = {
            "waiting": "Waiting for startup recovery",
            "waiting_for_home_assistant": "Waiting for Home Assistant to start",
            "grace": "Checking startup dependencies",
            "validating": "Checking whether automatic control can resume",
            "restoring": "Restoring devices before automatic control resumes",
            "waiting_for_safe": "Waiting for a safe plan and ready devices",
        }
        reason, summary = str(status), summaries[str(status)]
    elif status == "recovered" and coordinator.effective_control:
        reason, summary = "recovered", "Recovered; automatic control is active"
    elif requested and status == "failed" and startup.get("last_reason") == "startup_recovery_save_failed":
        reason, summary = "startup_recovery_save_failed", "Could not save startup recovery"
    plan = coordinator.data
    areas = list(getattr(coordinator, "pending_areas", ()))
    forced = list(getattr(coordinator, "forced_areas", ()))
    since = getattr(coordinator, "recovery_since", None)
    ai = coordinator.options.get("decision_source") == "ai"
    if areas or forced:
        report = build_preflight_report(coordinator.hass, coordinator)
        ai_ready = not report["current_plan"].get("waiting_for_ai")
        entities = report["entities"]
        required = report["control_areas"]["required"]
    else:
        ai_ready = not ai or (plan is not None and coordinator._ai_plan_current(plan))
        entities = {}
        required = _control_area_report(coordinator.entry_data, coordinator.options)["required"]
    monitored, paused = partition_control_areas_by_pause(stored.get("control_pause"), now, required)
    issues = list(plan.input_issues) if plan else []
    stale, invalid = set(), set()
    for key, entity in coordinator.entry_data.items():
        if not isinstance(entity, str) or entity not in entities.get("configured", []):
            continue
        if f"{key}_stale" in issues:
            stale.add(entity)
        if f"{key}_invalid" in issues or f"{key}_non_numeric" in issues:
            invalid.add(entity)
        live = coordinator.hass.states.get(entity)
        if live and is_restored_state(live):
            invalid.add(entity)
    if entity_id and reason == "sample_too_old":
        stale.add(entity_id)
    if entity_id and reason in {"sample_in_future", "sample_timestamp_missing", "sample_before_outage"}:
        invalid.add(entity_id)
    if requested and areas:
        retrying = True
        if not ai_ready:
            reason, summary = "ai_schedule_unavailable", "Waiting for a valid AI schedule"
        elif not pending and startup.get("status") not in STARTUP_AUTO_RECOVERY_ACTIVE_STATUSES:
            reason, summary = "waiting_for_dependencies", "Waiting for " + ", ".join(areas)
    return {
        "paused_areas": paused,
        "ready_areas": [area for area in monitored if area not in areas] if coordinator.effective_control else [],
        "pending_areas": areas,
        "missing_entities": entities.get("missing", []),
        "unavailable_entities": entities.get("unavailable", []),
        "stale_entities": sorted(stale),
        "invalid_entities": sorted(invalid),
        "ai_schedule": ("ready" if ai_ready else "waiting") if ai else "not_required",
        "last_ai_wait": getattr(coordinator, "last_ai_wait", None) if ai else None,
        "force_active": bool(forced),
        "forced_areas": forced,
        "bypassed_protections": {
            area: ["confidence", "forecast_coverage", "recorder"]
            + (["minimum_dwell"] if area == "ev" else ["profile_hold"] if area == "enphase" else [])
            for area in forced
        },
        "waiting_since": since,
        "elapsed_seconds": max(0, int((now - since).total_seconds())) if since else None,
        "summary": summary,
        "reason": reason,
        "evaluated_at": now,
        "automatic_control_requested": requested,
        "armed": coordinator.effective_control,
        "automatic_retry": retrying,
        "retry_interval_seconds": (
            STARTUP_AUTO_RECOVERY_VALIDATION_INTERVAL_SECONDS
            if retrying and (areas or status in {"waiting_for_safe", "validating", "restoring"})
            else None
        ),
        "startup_status": status,
        "startup_last_reason": startup.get("last_reason"),
        "successful_checks": startup.get("successful_runs", 0),
        "required_checks": startup.get("required_runs", STARTUP_AUTO_RECOVERY_REQUIRED_RUNS),
        "startup_started_at": startup.get("started_at"),
        "startup_grace_deadline": startup.get("deadline"),
        "recovered_at": startup.get("completed_at"),
        "plan_issues": issues,
        "load_recovery_pending": pending,
        "load_recovery_stage": outage.get("recovery_stage"),
        "source_entity_id": entity_id,
        "source_state": getattr(state, "state", None),
        "source_unit": attrs.get("unit_of_measurement") or attrs.get("unit"),
        "sample_timestamp_source": "sampled_at_utc" if "sampled_at_utc" in attrs else "entity_report_time",
        "sampled_at": sample,
        "sample_age_seconds": round(age, 1) if age is not None else None,
        "sample_max_age_seconds": max_age,
        "outage_started_at": started,
    }
