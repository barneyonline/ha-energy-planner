"""Tests for diagnostics payload redaction."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data

from custom_components.ha_energy_planner.diagnostics import (
    ISSUE_KEYS_TO_REDACT,
    _load_forecast_summary,
    async_get_config_entry_diagnostics,
)
from custom_components.ha_energy_planner.models import (
    ActionAsset,
    ActionKind,
    EnergyPlan,
    InputHealth,
    PlanAction,
    PlannerMode,
)


def test_repair_reason_redacted_only_in_diagnostics() -> None:
    """Keep schedule times in the repair UI and out of exported placeholders."""
    reason = "Recovery pending (CHARGE 01:00 – 03:00)"
    placeholders = {"reason": reason, "status": "pending"}

    assert async_redact_data(placeholders, ISSUE_KEYS_TO_REDACT) == {"reason": REDACTED, "status": "pending"}
    assert placeholders["reason"] == reason


@dataclass(slots=True)
class FakeStore:
    """Minimal store wrapper."""

    data: dict[str, Any]


@dataclass(slots=True)
class FakeCoordinator:
    """Minimal coordinator shape used by diagnostics."""

    data: EnergyPlan
    store: FakeStore
    last_refresh_metadata: dict[str, Any] | None = None
    refresh_metrics: dict[str, Any] | None = None
    automatic_control_requested: bool = False
    active_control: bool = False
    effective_control: bool = False
    weather_forecast_diagnostics: dict[str, Any] | None = None


@dataclass(slots=True)
class FakeEntry:
    """Minimal config entry shape used by diagnostics."""

    data: dict[str, Any]
    options: dict[str, Any]
    runtime_data: FakeCoordinator


def test_diagnostics_redacts_sensitive_keys() -> None:
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=datetime(2026, 6, 27, tzinfo=UTC),
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.DRY_RUN,
        summary="test",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[],
        preview=[],
    )
    entry = FakeEntry(
        data={"api_token": "secret-value", "latitude": -37.8, "safe": "value"},
        options={"password": "hidden", "dry_run": True},
        runtime_data=FakeCoordinator(
            data=plan,
            store=FakeStore(
                {
                    "ai_decisions": [{"summary": {"status": "ai_accepted", "response": "raw-ai-text"}}],
                    "execution_audit": [
                        {
                            "decision_source": "ai",
                            "plan_id": "plan-1",
                            "reason": "ai_action_dwell",
                            "attempted_at": "2026-12-12T08:00:00+00:00",
                            "occurrence_count": 2,
                            "last_attempted_at": "2026-12-12T08:05:00+00:00",
                            "planning_source": "local_tariff",
                            "command_sent": False,
                            "pre_state": {"unneeded": 42},
                        }
                    ],
                    "discovery": {"longitude": 145.1, "status": "ok"},
                    "forecast_snapshots": [
                        {
                            "plan_id": "plan-1",
                            "built_in_load_forecast": {
                                "fallback_status": "active",
                                "fallback_reason": "model_covering_outage",
                                "fallback_remaining_seconds": 420,
                                "fallback_summary": "The model is covering a temporary outage.",
                                "api_token": "secret-value",
                            },
                        }
                    ],
                    "haeo_runs": [{"baseline": {"status": "stale"}}],
                    "production": {
                        "startup_auto_recovery": {
                            "status": "validating",
                            "successful_runs": 2,
                        }
                    },
                    "control_pause": {
                        "active": True,
                        "until": "2020-01-01T00:00:00+00:00",
                        "reason": "historical_failure",
                        "assets": ["daikin"],
                    },
                    "load_source_outage": {
                        "entity_id": "sensor.house",
                        "started_at": "2026-08-25T00:00:00+00:00",
                        "last_observed_state": "unavailable",
                    },
                }
            ),
            weather_forecast_diagnostics={
                "last_successful_fetch_at": plan.created_at,
                "fetch_status": "cached_after_error",
                "cache_age_seconds": 901,
                "failure_reason": "HomeAssistantError:unavailable",
            },
        ),
    )

    transitions = [
        {
            "status": "pending",
            "reason": "awaiting_readback",
            "at": f"2026-12-22T08:00:{i:02d}+00:00",
            "end": "2026-12-22T08:05:00+00:00",
        }
        for i in range(25)
    ]
    entry.runtime_data.store.data["battery_dispatch"] = {
        "history": [{**row, "command_id": "private-command", "site": "private-site"} for row in transitions],
        "request": {"command_id": "private-command", "site": "private-site"},
    }
    diagnostics = asyncio.run(async_get_config_entry_diagnostics(None, entry))
    assert diagnostics["plan"]["battery_dispatch_history"] == transitions[-20:]
    assert "private-command" not in str(diagnostics) and "private-site" not in str(diagnostics)
    json.dumps(diagnostics)
    assert diagnostics["weather_forecast"]["last_successful_fetch_at"] == plan.created_at.isoformat()
    assert diagnostics["ai_decisions"][0]["summary"]["status"] == "ai_accepted"
    assert "raw-ai-text" not in str(diagnostics["ai_decisions"])
    (outcome,) = diagnostics["ai_execution"]
    assert outcome["planning_source"] == "local_tariff"
    assert outcome["reason"] == "ai_action_dwell" and outcome["command_sent"] is False
    assert outcome["occurrence_count"] == 2
    assert outcome["last_attempted_at"] == "2026-12-12T08:05:00+00:00"
    assert "pre_state" not in outcome

    assert diagnostics["load_forecast"]["fallback_remaining_seconds"] == 420
    assert diagnostics["load_forecast"]["fallback_reason"] == "model_covering_outage"
    assert "api_token" not in diagnostics["load_forecast"]
    assert diagnostics["entry"]["data"]["api_token"] == "**REDACTED**"
    assert diagnostics["entry"]["data"]["latitude"] == "**REDACTED**"
    assert diagnostics["entry"]["data"]["safe"] == "value"
    assert diagnostics["entry"]["options"]["password"] == "**REDACTED**"
    assert diagnostics["store"]["discovery"]["longitude"] == "**REDACTED**"
    assert diagnostics["store"]["discovery"]["status"] == "ok"
    assert diagnostics["startup_auto_recovery"] == {"status": "validating", "successful_runs": 2}
    assert diagnostics["automatic_control"] == {"requested": False, "running": False}
    assert diagnostics["weather_forecast"]["fetch_status"] == "cached_after_error"
    assert diagnostics["weather_forecast"]["cache_age_seconds"] == 901
    assert diagnostics["store"]["control_pause"]["active"] is False
    assert diagnostics["store"]["control_pause"]["expired"] is True
    assert diagnostics["store"]["control_pause"]["reason"] == "historical_failure"
    assert diagnostics["store"]["load_source_outage"]["entity_id"] == "sensor.house"


def test_diagnostics_redacts_prompts_addresses_and_raw_model_payloads() -> None:
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=datetime(2026, 6, 27, tzinfo=UTC),
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.DRY_RUN,
        summary="test",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[],
        preview=[],
    )
    entry = FakeEntry(
        data={"home_address": "1 Secret St", "safe": "value"},
        options={"access_token": "token-value"},
        runtime_data=FakeCoordinator(
            data=plan,
            store=FakeStore(
                {
                    "discovery": {"raw_prompt": "full prompt"},
                    "outcomes": [{"raw_response": {"text": "model output"}}],
                    "ev_charge_calibration": {
                        "status": "ready",
                        "soc_per_kwh": 1.8,
                        "samples": [{"soc_gain_percent": 14}],
                    },
                }
            ),
        ),
    )

    diagnostics = asyncio.run(async_get_config_entry_diagnostics(None, entry))

    assert diagnostics["entry"]["data"]["home_address"] == "**REDACTED**"
    assert diagnostics["entry"]["data"]["safe"] == "value"
    assert diagnostics["entry"]["options"]["access_token"] == "**REDACTED**"
    assert diagnostics["store"]["discovery"]["raw_prompt"] == "**REDACTED**"
    assert diagnostics["recent_outcomes"][0]["raw_response"] == "**REDACTED**"
    assert diagnostics["store"]["ev_charge_calibration"]["status"] == "ready"
    assert diagnostics["store"]["ev_charge_calibration"]["soc_per_kwh"] == 1.8
    assert "samples" not in diagnostics["store"]["ev_charge_calibration"]


def test_diagnostics_exposes_compact_operational_metadata() -> None:
    action = PlanAction(
        action_id="action-1",
        plan_id="plan-1",
        execute_not_before=datetime(2026, 6, 27, tzinfo=UTC),
        execute_not_after=datetime(2026, 6, 27, 0, 5, tzinfo=UTC),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_SCHEDULE,
        desired_state={"target_soc_percent": 80},
        hard_constraints=["ready_by"],
        reason_codes=["ev_soc_below_target"],
        expected_cost_delta=None,
        confidence=0.8,
    )
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=datetime(2026, 6, 27, tzinfo=UTC),
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.DRY_RUN,
        summary="test summary",
        confidence=0.8,
        estimated_daily_cost=3.25,
        actions=[action],
        preview=[],
        input_issues=["ev_soc_missing"],
    )
    entry = FakeEntry(
        data={
            "amber_import_price_entity": "sensor.import",
            "haeo_optimize_service": "retired.value",
            "plain_setting": "ignored",
        },
        options={},
        runtime_data=FakeCoordinator(
            data=plan,
            store=FakeStore(
                {
                    "active_plan": {"plan_id": "plan-1"},
                    "outcomes": [{"action_id": f"old-{index}"} for index in range(12)],
                    "forecast_snapshots": [{}, {}],
                    "ai_recommendations": [{}],
                    "built_in_load_forecast": {
                        "status": "ready",
                        "source_entity_id": "sensor.house_load",
                        "profiles": {"weekday": [1.0]},
                        "load_history": {"days": {"2026-06-26": [0.42] * 96}},
                    },
                }
            ),
            last_refresh_metadata={"duration_ms": 25.0},
            refresh_metrics={
                "refreshes_per_hour": 12.0,
                "trigger_counts": {"boundary": 10, "state": 2},
                "skipped_count": 3,
                "coalesced_count": 4,
            },
            automatic_control_requested=True,
            active_control=True,
            effective_control=False,
        ),
    )

    diagnostics = asyncio.run(async_get_config_entry_diagnostics(None, entry))

    assert diagnostics["entity_mapping"] == {
        "amber_import_price_entity": "sensor.import",
    }
    assert diagnostics["input_health"] == {
        "health": "healthy",
        "confidence": 0.8,
        "issues": ["ev_soc_missing"],
    }
    assert diagnostics["plan"]["summary"] == "test summary"
    assert diagnostics["plan"]["estimated_daily_cost"] == 3.25
    assert diagnostics["plan"]["action_count"] == 1
    assert diagnostics["plan"]["next_action"]["action_id"] == "action-1"
    assert diagnostics["plan"]["next_action"]["desired_state"] == {"target_soc_percent": 80}
    assert diagnostics["refresh_performance"] == {
        "refreshes_per_hour": 12.0,
        "trigger_counts": {"boundary": 10, "state": 2},
        "skipped_count": 3,
        "coalesced_count": 4,
        "latest": {"duration_ms": 25.0},
    }
    assert diagnostics["store"]["active_plan_present"] is True
    assert diagnostics["store"]["forecast_snapshot_count"] == 2
    assert diagnostics["store"]["ai_recommendation_count"] == 1
    assert diagnostics["store"]["built_in_load_forecast"] == {
        "status": "ready",
        "source_entity_id": "sensor.house_load",
    }
    assert diagnostics["automatic_control"] == {"requested": True, "running": False}
    assert len(diagnostics["recent_outcomes"]) == 10
    assert diagnostics["recent_outcomes"][0]["action_id"] == "old-2"
    assert _load_forecast_summary([]) == {}


def test_climate_diagnostics_distinguish_learning_from_failed_execution() -> None:
    from types import SimpleNamespace

    from custom_components.ha_energy_planner.diagnostics import climate_diagnostics

    release = {"asset": "daikin", "kind": "release_hvac", "reason": "hvac_release_failed"}
    rejection = {"asset": "daikin", "kind": "set_hvac", "reason": "manual_hvac_override_active"}
    store = {
        "climate_engine": {
            "status": "learning",
            "modes": {"heat": {"blockers": ["history_days"]}},
            "observations": [
                {"at": "2026-09-17T00:00:00", "provenance": "normal"},
                {"at": "2026-09-17T00:05:00", "provenance": "manual"},
            ],
            "model": {"trained_at": "2026-09-17", "validation": {"heat": {"windows": 0, "residuals": [1] * 1000}}},
        },
        "ownership": {
            "hvac_control": {
                "required_evidence_lost": "hvac_release_failed",
                "zone_states": {},
                "command_confirmation": {"entity_id": "climate.daikin", "deadline": "bounded"},
            }
        },
        "execution_audit": [release, rejection],
    }
    plan = SimpleNamespace(device_plans={"climate": {"economics": {"status": "learning"}}})
    result = climate_diagnostics(store, plan)
    assert result["economic_status"] == "learning"
    assert result["observation_count"] == 2
    assert result["normal_observation_count"] == result["normal_history_days"] == 1
    assert result["last_release"] == release
    assert result["last_outcome"] == rejection
    assert result["validation"] == {"heat": {"windows": 0}}
    assert result["pending_restore"]["required_evidence_lost"] == "hvac_release_failed"
    assert result["command_confirmation"] == {"entity_id": "climate.daikin", "deadline": "bounded"}
    assert climate_diagnostics({}, None)["last_release"] is None


def test_climate_cap_diagnostics_explain_allowance_and_settings(monkeypatch):
    from datetime import timedelta
    from types import SimpleNamespace

    from custom_components.ha_energy_planner import diagnostics

    now = datetime(2026, 9, 20, tzinfo=UTC)
    monkeypatch.setattr(diagnostics.dt_util, "utcnow", lambda: now)
    store = {
        "action_attempts": [
            {"asset": "daikin", "kind": "set_hvac", "result": "applied", "attempted_at": now.isoformat()}
        ],
        "preconditioning_history": {
            "pending": {
                "last_outcome": {"plan_id": "p", "result": "skipped", "reason": "climate_daily_action_cap_reached"}
            }
        },
    }
    plan = SimpleNamespace(plan_id="p", device_plans={})
    status = diagnostics.climate_diagnostics(store, plan, {"max_daily_climate_actions": 1})["preconditioning"]
    assert status["summary"] == "Climate action limit reached: 1 of 1 used."
    assert (now + timedelta(hours=24)).isoformat() in status["next_step"]
    assert "Safety and troubleshooting" in status["next_step"]


def test_expired_climate_cap_message_requests_fresh_evaluation():
    from types import SimpleNamespace

    from custom_components.ha_energy_planner.diagnostics import climate_diagnostics

    store = {
        "preconditioning_history": {
            "pending": {
                "last_outcome": {
                    "plan_id": "p",
                    "result": "rejected",
                    "reason": "climate_daily_action_cap_reached",
                }
            }
        }
    }
    status = climate_diagnostics(
        store, SimpleNamespace(plan_id="p", device_plans={}), {"max_daily_climate_actions": 12}
    )["preconditioning"]
    assert "now available" in status["summary"]
    assert "None" not in status["next_step"]
