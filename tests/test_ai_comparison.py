"""Keep the recorded decision-source comparison reproducible from sanitized inputs."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

from ai_schedule_test_helpers import mixed_site_snapshot

from custom_components.ha_energy_planner.ai_projection import permitted_targets, project
from custom_components.ha_energy_planner.ai_schedule import ScheduleError, decode_schedule
from custom_components.ha_energy_planner.climate_optimizer import simulate
from custom_components.ha_energy_planner.models import (
    ActionAsset,
    ActionKind,
    DecisionContext,
    EnergyPlan,
    InputHealth,
)
from custom_components.ha_energy_planner.planner import DryRunPlanner

_REPORT = Path(__file__).parents[1] / "docs" / "ai-decision-comparison.md"
_START = datetime(2026, 12, 11, tzinfo=UTC)


def _comfort(plan: EnergyPlan, context: DecisionContext, options: dict) -> str:
    climate = plan.device_plans["climate"]
    proposed = climate.get("ai_comfort", {}).get("proposed")
    if proposed is not None:
        low, high = proposed["min_temperature_c"], proposed["max_temperature_c"]
        return f"{low:.2f}–{high:.2f} °C / {proposed['occupied_shortfall_c']:.2f} °C"
    temperatures = climate.get("economics", {}).get("temperatures", [])
    if not temperatures and not any(action.asset == ActionAsset.DAIKIN for action in plan.actions):
        normal = simulate(context, context.climate_engine["model"], options, mode="heat")
        if normal is not None:
            temperatures = normal.temperatures
    if not temperatures:
        return "Unavailable"
    low, high = min(temperatures), max(temperatures)
    shortfall = max(0, context.occupied_temperature_low_c - low, high - context.occupied_temperature_high_c)
    return f"{low:.2f}–{high:.2f} °C / {shortfall:.2f} °C"


def _projected_actuator_writes(plan: EnergyPlan) -> int:
    """Count ideal start and restore writes for the fixture's single-device topology."""
    supported = {ActionKind.EV_SCHEDULE, ActionKind.SET_HVAC, ActionKind.SET_PROFILE, ActionKind.SET_EXPORT_LIMIT}
    assert all(action.kind in supported for action in plan.actions)

    # Each of the fixture's non-EV settings changes its baseline and later restores it.
    writes = 2 * sum(action.kind != ActionKind.EV_SCHEDULE for action in plan.actions)
    ev_windows = sorted(
        (datetime.fromisoformat(slot["interval_start"]), datetime.fromisoformat(slot["interval_end"]))
        for action in plan.actions if action.kind == ActionKind.EV_SCHEDULE
        for slot in action.desired_state["allocated_slots"] if slot["charge_kw"] > 0
    )
    running_until = None
    for start, end in ev_windows:
        if running_until is None or start > running_until:
            writes += 2  # One switch-on and one switch-off per continuous window.
        running_until = end if running_until is None else max(running_until, end)
    return writes


def _metrics(plan: EnergyPlan, context: DecisionContext, options: dict, *, accepted: bool) -> tuple[str, ...]:
    if not accepted:
        return "Unavailable", "Unavailable", "Unavailable", "0", "0"
    cost = "Unavailable" if plan.estimated_daily_cost is None else f"{plan.estimated_daily_cost:.4f}"
    added_soc = sum(
        slot["added_soc_percent"]
        for action in plan.actions if action.asset == ActionAsset.EV
        for slot in action.desired_state.get("allocated_slots", ())
    )
    soc = min(100, context.current_ev_soc_percent + added_soc)
    shortfall = max(0, context.ev_target_soc_percent - soc)
    return (
        cost, _comfort(plan, context, options), f"{soc:.2f}% / {shortfall:.2f} pp",
        str(len(plan.actions)), str(_projected_actuator_writes(plan)),
    )


def test_same_input_comparison_matches_recorded_results() -> None:
    baseline, options, response, end = mixed_site_snapshot(_START)
    rows = []
    for scenario in ("Favorable tariffs", "Missing tariff slot", "Provider outage", "Explicit no action"):
        snapshot = deepcopy(baseline)
        if scenario == "Missing tariff slot":
            snapshot.slots[5].import_price = None
            snapshot.input_health = InputHealth.DEGRADED
        deterministic_context = deepcopy(snapshot)
        deterministic = DryRunPlanner(options).create_plan(deterministic_context)
        skipped = ", ".join(item["device"] for item in deterministic.rejected_actions)
        outcomes = [(
            "Deterministic", deterministic.status,
            _metrics(deterministic, deterministic_context, options, accepted=True),
            f"{len(deterministic.rejected_actions)} skipped ({skipped})" if skipped else "0",
        )]
        ai_context = deepcopy(snapshot)
        reason = None
        schedule = None
        if scenario == "Provider outage":
            reason = "ai_provider_unavailable"
        else:
            data = ({"version": 1, "outcome": "no_action", "rationale": "no_opportunity", "actions": []}
                    if scenario == "Explicit no action" else response)
            schedule = decode_schedule(
                {"data": data}, targets=permitted_targets(ai_context, options), start=_START, end=end,
            )
        try:
            ai, projected = project(DryRunPlanner(options), ai_context, schedule,
                                    status=reason or "ai_accepted", new_response=True)
        except ScheduleError as error:
            reason = str(error)
            ai, projected = project(DryRunPlanner(options), ai_context, None, status=reason)
        blocked = f"{len(schedule.actions)} ({reason})" if reason and schedule is not None else reason or "0"
        outcomes.append(("AI fixture", ai.status, _metrics(ai, projected, options, accepted=reason is None), blocked))
        rows.extend("| " + " | ".join((scenario, source, status, *metrics, blocked)) + " |"
                    for source, status, metrics, blocked in outcomes)

    recorded = [line for line in _REPORT.read_text(encoding="utf-8").splitlines()
                if line.startswith(("| Favorable", "| Missing", "| Provider", "| Explicit"))]
    assert recorded == rows, "\n".join(rows)
