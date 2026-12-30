"""Shared AI schedule replay and state listener helpers."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from custom_components.ha_energy_planner.const import (
    CONF_DRY_RUN,
    CONF_EV_CONTROL_ENABLED,
    CONF_PLANNER_ENABLED,
    DEFAULT_OPTIONS,
)
from custom_components.ha_energy_planner.models import DecisionContext, DecisionSlot, InputHealth, OccupancyState

_FIXTURE = Path(__file__).parent / "fixtures" / "ai_schedule" / "mixed_site.json"


def start_state_listener(owner: Any, monkeypatch: Any) -> Any:
    """Capture the coordinator's decision listener separately from meter listeners."""
    callbacks = []
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.coordinator.async_track_state_change_event",
        lambda hass, ids, callback: callbacks.append(callback) or (lambda: None),
    )
    owner.async_start_listeners()
    return next(callback for callback in callbacks if callback.__name__ == "_handle_state_change")


def mixed_site_snapshot(start: datetime) -> tuple[DecisionContext, dict[str, Any], dict[str, Any], datetime]:
    """Read the sanitized fixture and return the site, options, response, and horizon end."""
    fixture = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    horizon = fixture["horizon_minutes"]
    baseline = fixture["owned_baseline"]

    def at(minutes: int) -> datetime:
        return start + timedelta(minutes=minutes)

    slots = []
    for minute in range(0, horizon, 5):
        row = next(row for row in reversed(fixture["forecast"]) if row["start_minute"] <= minute)
        slots.append(
            DecisionSlot(
                at(minute),
                row["import_price"],
                row["export_price"],
                row["solar_kw"],
                row["household_kw"],
                outdoor_temperature_forecast_c=10,
            )
        )
    export_start = fixture["forecast"][-1]["start_minute"]
    context = DecisionContext(
        created_at=start,
        plan_id="mixed-site",
        slots=slots,
        current_battery_soc_percent=35,
        current_ev_soc_percent=baseline["ev_soc_percent"],
        ev_target_soc_percent=80,
        ev_ready_by="07:00",
        ev_connected=True,
        ev_charging=False,
        ev_vehicle_id="private-vehicle-id",
        occupancy_state=OccupancyState.OCCUPIED,
        input_health=InputHealth.HEALTHY,
        current_enphase_profile=baseline["battery"],
        enphase_full_backup_profile=baseline["battery"],
        enphase_self_consumption_profile="Self Consumption",
        current_hvac_mode="heat",
        current_hvac_temperature_c=baseline["temperature_c"],
        current_outdoor_temperature_c=10,
        occupied_temperature_low_c=19,
        occupied_temperature_high_c=24,
        climate_inputs={"load_excludes_hvac": True, "target": 21, "battery_configured": True},
        climate_engine={
            "model": {
                "normal": [
                    {
                        "at": (at(minute) - timedelta(weeks=week)).isoformat(),
                        "temperature": 21,
                        "outdoor": 10,
                        "power_kw": 1,
                        "low": 19,
                        "high": 24,
                        "occupied": "occupied",
                        "mode": "heat",
                        "target": 21,
                        "provenance": "normal",
                    }
                    for week in range(1, 5)
                    for minute in range(0, horizon, 15)
                ],
                "physical": {
                    mode: {
                        "coefficients": [0, 0],
                        "outdoor_low": 0,
                        "outdoor_high": 40,
                        "enhanced": False,
                        "active_power": 1,
                    }
                    for mode in ("heat", "off")
                },
                "validation": {"heat": {"blockers": [], "temperature_p90": 0, "energy_error": 0}},
            }
        },
        export_limit={
            "ready": True,
            "feedback_ready": True,
            "feedback": {"watts": None},
            "blocks": [
                {
                    "start": at(export_start).isoformat(),
                    "end": at(horizon).isoformat(),
                    "watts": 0,
                    "price": fixture["forecast"][-1]["export_price"],
                    "confidence": 1,
                }
            ],
        },
    )
    options = {
        **DEFAULT_OPTIONS,
        **fixture["options"],
        CONF_PLANNER_ENABLED: True,
        CONF_DRY_RUN: True,
        CONF_EV_CONTROL_ENABLED: True,
    }
    response = fixture["model_response"]
    for action in response["actions"]:
        action["start"] = at(action.pop("start_minute")).isoformat()
        action["end"] = at(action.pop("end_minute")).isoformat()
    return context, options, response, at(horizon)


def powercalc_afternoon(start: datetime) -> tuple[DecisionContext, dict[str, Any]]:
    """An occupied afternoon with estimated cooling power and a peak in 90 minutes."""
    context = DecisionContext(
        created_at=start,
        plan_id="local-plan-id",
        current_battery_soc_percent=60,
        current_ev_soc_percent=None,
        occupancy_state=OccupancyState.OCCUPIED,
        input_health=InputHealth.HEALTHY,
        slots=[],
    )
    context.current_hvac_mode = "cool"
    context.current_hvac_power_kw = 4.64
    context.current_hvac_temperature_c = 22
    context.current_outdoor_temperature_c = 28
    context.occupied_temperature_low_c = 19
    context.occupied_temperature_high_c = 22
    context.climate_inputs = {"power_source_type": "estimated", "power_source_reason": "synthetic_source"}
    context.export_limit = {"ready": True, "feedback_ready": True, "feedback": {"watts": 0}}
    context.slots = [
        DecisionSlot(
            start + timedelta(minutes=i * 5),
            0.045 if i < 18 else 0.34,
            -0.017 if i < 18 else 0.08,
            1.0,
            2.0,
            outdoor_temperature_forecast_c=29,
        )
        for i in range(48)
    ]
    options = {
        **DEFAULT_OPTIONS,
        CONF_PLANNER_ENABLED: True,
        "dry_run": False,
        "climate_control_enabled": True,
        "decision_source": "ai",
        "hvac_precondition_lead_minutes": 240,
        "ev_control_enabled": False,
        "enphase_export_limit_control_enabled": True,
    }
    return context, options


def request_snapshot(instructions: str) -> dict[str, Any]:
    """Decode the structured snapshot appended to the provider instructions."""
    return json.loads(instructions.splitlines()[-1])
