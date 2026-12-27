"""Tests for the read-only plan calendar."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from custom_components.ha_energy_planner import calendar as calendar_module
from custom_components.ha_energy_planner.calendar import EnergyPlannerCalendar
from custom_components.ha_energy_planner.const import (
    AI_END,
    CONF_CLIMATE_CONTROL_ENABLED,
    CONF_DAIKIN_CLIMATE,
    CONF_ENPHASE_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
    CONF_ENPHASE_PROFILE,
    CONF_EV_CHARGING,
    CONF_EV_CONTROL_ENABLED,
)
from custom_components.ha_energy_planner.models import (
    ActionAsset,
    ActionKind,
    EnergyPlan,
    InputHealth,
    PlanAction,
    PlannerMode,
)


def test_calendar_exposes_current_and_upcoming_actions() -> None:
    now = datetime.now(UTC)
    first = _action("ev-start", now + timedelta(minutes=10), now + timedelta(minutes=15))
    second = replace(
        first,
        action_id="climate-precondition",
        execute_not_before=now + timedelta(hours=1),
        execute_not_after=now + timedelta(hours=1, minutes=5),
        asset=ActionAsset.DAIKIN,
        kind=ActionKind.SET_HVAC,
        desired_state={"hvac_mode": "heat", "target_temperature": 21},
        reason_codes=["precondition_before_peak"],
    )
    coordinator = _coordinator(_plan([second, first]))
    coordinator.store.data["forecast_snapshots"] = [
        {
            "plan_id": "plan-1",
            "built_in_load_forecast": {
                "source": "built_in_recorder_history",
                "status": "ready",
                "first_expected_kw": 1.2,
                "first_upper_kw": 1.5,
            },
            "action_load_forecasts": [
                {
                    "action_id": "ev-start",
                    "valid_at": (now + timedelta(minutes=10)).isoformat(),
                    "expected_kw": 1.4,
                    "conservative_kw": 1.8,
                },
                {
                    "action_id": "climate-precondition",
                    "valid_at": (now + timedelta(hours=1)).isoformat(),
                    "expected_kw": 2.2,
                    "conservative_kw": 2.7,
                },
            ],
        }
    ]
    entity = EnergyPlannerCalendar(coordinator)

    assert entity.event is not None
    assert entity.event.uid == "ev-start"
    assert entity.event.summary == "EV: Start EV charging"
    assert "Why\n• " in (entity.event.description or "")
    assert "Confidence:" not in (entity.event.description or "")
    assert "Data quality\n• " in (entity.event.description or "")
    assert "Constraints\n• " in (entity.event.description or "")
    assert ("Load forecast\n• Status: Ready\n• Expected load: 1.40 kW\n• Conservative load: 1.80 kW") in (
        entity.event.description or ""
    )

    events = asyncio.run(
        entity.async_get_events(
            coordinator.hass,
            now,
            now + timedelta(hours=2),
        )
    )

    assert [event.uid for event in events] == ["ev-start", "climate-precondition"]
    assert "Planned state\n" in (events[1].description or "")
    assert "• Expected load: 2.20 kW\n• Conservative load: 2.70 kW" in (events[1].description or "")


@pytest.mark.parametrize("explicit_plan", [False, True])
def test_calendar_reuses_live_inputs_per_build(explicit_plan) -> None:
    now = datetime.now(UTC)
    actions = [
        _action(f"ev-{index}", now + timedelta(minutes=index * 10), now + timedelta(minutes=index * 10 + 5))
        for index in range(1, 9)
    ]
    plan = _plan(actions)

    class CountedCoordinator(SimpleNamespace):
        mapping_reads = 0
        option_reads = 0
        state_reads = 0

        @property
        def entry_data(self):
            self.mapping_reads += 1
            return {CONF_EV_CHARGING: "binary_sensor.charging"}

        @property
        def options(self):
            self.option_reads += 1
            return {CONF_EV_CONTROL_ENABLED: True}

        def read_state(self, entity_id):
            assert entity_id == "binary_sensor.charging"
            self.state_reads += 1
            return SimpleNamespace(state="off")

    coordinator = CountedCoordinator(data=plan, store=SimpleNamespace(data={}))
    coordinator.hass = SimpleNamespace(states=SimpleNamespace(get=coordinator.read_state))
    for build_count in (1, 2):
        events = calendar_module.calendar_event_records(coordinator, plan if explicit_plan else None)
        assert [event["uid"] for event in events] == [action.action_id for action in actions]
        assert (coordinator.mapping_reads, coordinator.option_reads, coordinator.state_reads) == (build_count,) * 3


def test_calendar_handles_empty_plan_and_requested_ranges() -> None:
    now = datetime.now(UTC)
    coordinator = _coordinator(None)
    entity = EnergyPlannerCalendar(coordinator)

    assert entity.event is None
    assert asyncio.run(entity.async_get_events(coordinator.hass, now, now + timedelta(hours=1))) == []


def test_calendar_expands_ev_schedule_into_complete_charging_windows() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    action = replace(
        _action("ev-schedule", now, now + timedelta(minutes=5)),
        kind=ActionKind.EV_SCHEDULE,
        desired_state={
            "target_soc_percent": 80,
            "ready_by": "07:00",
            "daylight_lowest_cost": {
                "selected": True,
                "window_start_utc": (now + timedelta(minutes=20)).isoformat(),
                "window_end_utc": (now + timedelta(hours=8)).isoformat(),
            },
            "allocated_slots": [
                {
                    "valid_at": (now + timedelta(minutes=30)).isoformat(),
                    "charge_kw": 7,
                    "allocation_source": "daylight",
                },
                {
                    "valid_at": (now + timedelta(minutes=35)).isoformat(),
                    "charge_kw": 6,
                    "allocation_source": "daylight",
                },
                {
                    "valid_at": (now + timedelta(minutes=50)).isoformat(),
                    "charge_kw": 7,
                    "allocation_source": "daylight",
                },
            ],
        },
    )
    coordinator = _coordinator(_plan([action]))
    entity = EnergyPlannerCalendar(coordinator)

    events = asyncio.run(
        entity.async_get_events(
            coordinator.hass,
            now,
            now + timedelta(hours=2),
        )
    )

    assert [event.summary for event in events] == ["EV: Charging window", "EV: Charging window"]
    assert [(event.start, event.end) for event in events] == [
        (now + timedelta(minutes=30), now + timedelta(minutes=40)),
        (now + timedelta(minutes=50), now + timedelta(minutes=55)),
    ]
    assert entity.event == events[0]
    assert events[0].uid == "ev-schedule-window-1"
    assert "Start charging:" in (events[0].description or "")
    assert "Stop charging:" in (events[0].description or "")
    assert "+00:00" not in (events[0].description or "")
    assert "Schedule\n• Start charging:" in (events[0].description or "")
    assert "Charging\n• Power: 6-7 kW" in (events[0].description or "")
    assert "Estimated energy: 1.08 kWh" in (events[0].description or "")
    assert "Target SOC: 80%" in (events[0].description or "")
    assert "Ready by: 07:00" in (events[0].description or "")
    assert "Policy: Lowest effective-cost daylight charging" in (events[0].description or "")
    assert "Sunrise:" in (events[0].description or "")
    assert "Sunset:" in (events[0].description or "")
    assert "Power: 7 kW" in (events[1].description or "")


def test_calendar_separates_daylight_and_ready_by_fallback_windows() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    action = replace(
        _action("ev-mixed-schedule", now, now + timedelta(minutes=5)),
        kind=ActionKind.EV_SCHEDULE,
        desired_state={
            "daylight_lowest_cost": {
                "selected": True,
                "window_start_utc": now.isoformat(),
                "window_end_utc": (now + timedelta(minutes=5)).isoformat(),
            },
            "allocated_slots": [
                {
                    "valid_at": now.isoformat(),
                    "charge_kw": 7,
                    "allocation_source": "daylight",
                },
                {
                    "valid_at": (now + timedelta(minutes=5)).isoformat(),
                    "charge_kw": 7,
                    "allocation_source": "ready_by_fallback",
                },
            ],
        },
    )

    events = calendar_module._calendar_events(_coordinator(_plan([action])))

    assert len(events) == 2
    assert "Allocation: Daylight preference" in (events[0].description or "")
    assert "Sunset:" in (events[0].description or "")
    assert "Allocation: Ready-by fallback" in (events[1].description or "")
    assert "Sunrise:" not in (events[1].description or "")


def test_calendar_omits_ev_schedule_without_allocated_charging() -> None:
    now = datetime.now(UTC)
    action = replace(
        _action("ev-idle", now, now + timedelta(minutes=5)),
        kind=ActionKind.EV_SCHEDULE,
        desired_state={"charging_required_now": False, "allocated_slots": []},
    )
    coordinator = _coordinator(_plan([action]))

    assert EnergyPlannerCalendar(coordinator).event is None


def test_calendar_omits_actions_for_disabled_device_controls() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    ev_action = _action("ev-start", now, now + timedelta(minutes=5))
    climate_action = replace(
        ev_action,
        action_id="climate-precondition",
        asset=ActionAsset.DAIKIN,
        kind=ActionKind.SET_HVAC,
    )
    enphase_action = replace(
        ev_action,
        action_id="enphase-profile",
        asset=ActionAsset.ENPHASE,
        kind=ActionKind.SET_PROFILE,
    )
    coordinator = _coordinator(_plan([ev_action, climate_action, enphase_action]))
    coordinator.options.update(
        {
            CONF_EV_CONTROL_ENABLED: False,
            CONF_CLIMATE_CONTROL_ENABLED: True,
            CONF_ENPHASE_CONTROL_ENABLED: False,
        }
    )

    events = calendar_module._calendar_events(coordinator)

    assert [event.uid for event in events] == ["climate-precondition"]


def test_calendar_omits_ev_charging_windows_when_ev_control_is_disabled() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    action = replace(
        _action("ev-schedule", now, now + timedelta(minutes=5)),
        kind=ActionKind.EV_SCHEDULE,
        desired_state={
            "allocated_slots": [
                {"valid_at": (now + timedelta(minutes=30)).isoformat(), "charge_kw": 7},
            ],
        },
    )
    coordinator = _coordinator(_plan([action]))
    coordinator.options[CONF_EV_CONTROL_ENABLED] = False

    assert calendar_module._calendar_events(coordinator) == []


def test_calendar_ignores_malformed_ev_slots() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    action = replace(
        _action("ev-invalid-slots", now, now + timedelta(minutes=5)),
        kind=ActionKind.EV_SCHEDULE,
        desired_state={
            "allocated_slots": [
                None,
                {"valid_at": "not-a-date", "charge_kw": 7},
                {"valid_at": now.replace(tzinfo=None).isoformat(), "charge_kw": 7},
                {"valid_at": now.isoformat(), "charge_kw": "invalid"},
                {"valid_at": now.isoformat(), "charge_kw": {"unexpected": 7}},
                {"valid_at": now.isoformat(), "charge_kw": "nan"},
                {"valid_at": now.isoformat(), "charge_kw": 0},
                {"valid_at": now.isoformat(), "charge_kw": 7},
            ]
        },
    )

    events = calendar_module._calendar_events(_coordinator(_plan([action])))

    assert len(events) == 1
    assert events[0].start == now


def test_calendar_renders_missing_action_load_values_as_unknown() -> None:
    now = datetime.now(UTC)
    action = _action("ev-start", now + timedelta(minutes=10), now + timedelta(minutes=15))
    coordinator = _coordinator(_plan([action]))
    coordinator.store.data["forecast_snapshots"] = [
        {
            "plan_id": "plan-1",
            "built_in_load_forecast": {"status": "learning"},
            "action_load_forecasts": [
                {
                    "action_id": action.action_id,
                    "valid_at": action.execute_not_before.isoformat(),
                    "expected_kw": None,
                    "conservative_kw": None,
                }
            ],
        }
    ]

    description = EnergyPlannerCalendar(coordinator).event.description or ""

    assert "Expected load: Unknown" in description
    assert "Conservative load: Unknown" in description


def test_calendar_description_uses_readable_sections_and_local_time(monkeypatch: object) -> None:
    local_zone = ZoneInfo("Australia/Melbourne")
    monkeypatch.setattr(
        calendar_module.dt_util,
        "as_local",
        lambda value: value.astimezone(local_zone),
    )
    period_start = datetime(2026, 8, 15, 11, 38, tzinfo=UTC)
    action = replace(
        _action("climate-precondition", period_start, period_start + timedelta(minutes=15)),
        asset=ActionAsset.DAIKIN,
        kind=ActionKind.SET_HVAC,
        desired_state={
            "hvac_mode": "heat",
            "target_temperature": 24.0,
            "period_start": period_start.isoformat(),
            "period_end": (period_start + timedelta(hours=1)).isoformat(),
            "enable_zones": True,
            "controlled_zones": ["switch.bedrooms", "switch.main"],
            "reason": "internal_duplicate_reason",
        },
    )

    description = calendar_module._calendar_events(_coordinator(_plan([action])))[0].description or ""

    assert (
        "Schedule\n• Period Start: Sat 15 Aug 2026, 9:38 PM AEST\n• Period End: Sat 15 Aug 2026, 10:38 PM AEST"
    ) in description
    assert (
        "Planned state\n"
        "• Climate mode: Heat\n"
        "• Target temperature: 24 °C\n"
        "• Enable Zones: Yes\n"
        "• Controlled Zones: switch.bedrooms, switch.main"
    ) in description
    assert "Internal Duplicate Reason" not in description
    assert "+00:00" not in description
    assert "2026-08-15T" not in description


def test_calendar_detail_formatting_handles_units_and_nested_values() -> None:
    now = datetime(2026, 8, 15, tzinfo=UTC)

    assert calendar_module._calendar_detail("Projected HVAC load kW", 1.5) == ("Projected HVAC load: 1.5 kW")
    assert calendar_module._calendar_detail("Target SOC percent", 80) == "Target SOC: 80%"
    assert calendar_module._calendar_value_text(False) == "No"
    assert calendar_module._calendar_value_text({"enabled": True, "at": now}) == (
        f"enabled: Yes; at: {calendar_module._local_datetime_text(now)}"
    )
    assert calendar_module._calendar_datetime(now.replace(tzinfo=None)) is None


def test_calendar_event_metadata_is_bounded_for_recorder() -> None:
    now = datetime.now(UTC)
    huge_text = "calendar evidence ⚡ " * 2_000
    action = replace(
        _action(huge_text, now + timedelta(minutes=10), now + timedelta(minutes=15)),
        desired_state={"detail": huge_text},
        hard_constraints=[huge_text],
        reason_codes=[huge_text],
    )

    event = EnergyPlannerCalendar(_coordinator(_plan([action]))).event

    assert event is not None
    assert len((event.summary or "").encode("utf-8")) <= 255
    assert len((event.description or "").encode("utf-8")) <= 4_096
    assert len((event.location or "").encode("utf-8")) <= 255
    assert len((event.uid or "").encode("utf-8")) <= 255


def test_calendar_platform_adds_one_system_calendar(monkeypatch: object) -> None:
    coordinator = _coordinator(_plan([]))
    entry = SimpleNamespace(runtime_data=coordinator)
    added: list[object] = []

    asyncio.run(calendar_module.async_setup_entry(coordinator.hass, entry, added.extend))

    assert len(added) == 1
    assert isinstance(added[0], EnergyPlannerCalendar)
    assert added[0].translation_key == "plan"


def _action(action_id: str, start: datetime, end: datetime) -> PlanAction:
    return PlanAction(
        action_id=action_id,
        plan_id="plan-1",
        execute_not_before=start,
        execute_not_after=end,
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={"charge_kw": 7},
        hard_constraints=["grid_import_limit"],
        reason_codes=["ev_soc_below_target"],
        expected_cost_delta=0.25,
        confidence=0.9,
    )


def _plan(actions: list[PlanAction]) -> EnergyPlan:
    return EnergyPlan(
        plan_id="plan-1",
        created_at=datetime.now(UTC),
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="test",
        confidence=0.9,
        estimated_daily_cost=2.0,
        actions=actions,
        preview=[],
    )


def _coordinator(plan: EnergyPlan | None) -> SimpleNamespace:
    return SimpleNamespace(
        data=plan,
        options={
            CONF_EV_CONTROL_ENABLED: True,
            CONF_CLIMATE_CONTROL_ENABLED: True,
            CONF_ENPHASE_CONTROL_ENABLED: True,
        },
        store=SimpleNamespace(data={}),
        entry=SimpleNamespace(entry_id="entry-1"),
        hass=SimpleNamespace(),
    )


def test_ev_calendar_includes_factual_readiness_and_physical_power():
    now = datetime.now(UTC)
    action = _action("ev", now, now + timedelta(minutes=5))
    action.kind = ActionKind.EV_SCHEDULE
    action.desired_state = {"allocated_slots": [{"valid_at": now.isoformat(), "charge_kw": 2}], "optimization": {
        "strategy": "adaptive", "search_status": "valid_schedule", "readiness_margin_minutes": 30,
        "physical_power_by_time": {now.isoformat(): 6}, "emergency_budget_remaining": 1,
    }}
    action.desired_state["start_comparison"] = {
        "reason": "ev_wait_schedule_unvalidated",
        "start_now": {
            "start": now.isoformat(), "conservative_completion": (now + timedelta(minutes=5)).isoformat(),
            "estimated_cost": 0.14, "projected_soc": 80,
        },
        "wait": {"start": (now + timedelta(minutes=5)).isoformat(), "conservative_completion": None,
                 "estimated_cost": 0.08, "projected_soc": 76},
    }
    event = calendar_module._ev_charging_events(action, 5)[0]
    assert "Physical limit: 6-6 kW; modelled average: 2 kW" in event.description
    assert "Strategy: adaptive" in event.description
    assert "Conservative readiness margin: 30 minutes" in event.description
    assert "Emergency budget remaining: 1" in event.description
    assert "Start now: start " in event.description
    assert "estimated cost 0.1400" in event.description
    assert "projected SOC 76%" in event.description
    assert "The planner found no later schedule that reaches the target." in event.description
    action.desired_state["optimization"]["readiness_margin_minutes"] = None
    action.desired_state["optimization"]["physical_power_by_time"] = {}
    action.desired_state["start_comparison"]["wait"] = None
    description = calendar_module._ev_charging_events(action, 5)[0].description
    assert "not established" in description
    assert "Wait: no schedule validated" in description


def test_owned_ai_ev_window_stays_confirmed_after_plan_replacement(monkeypatch) -> None:
    now = datetime(2026, 12, 11, tzinfo=UTC)
    start, end = now - timedelta(minutes=5), now + timedelta(minutes=20)
    coordinator = _coordinator(_plan([]))
    coordinator.entry_data = {CONF_EV_CHARGING: "binary_sensor.charging"}
    coordinator.hass.states = {"binary_sensor.charging": SimpleNamespace(state="on", last_changed=start)}
    coordinator.store.data["ownership"] = {"ai_control_ends": {
        "ev": {"reserved_at": (start - timedelta(seconds=1)).isoformat(), "end": end.isoformat()},
    }}
    monkeypatch.setattr(calendar_module.dt_util, "utcnow", lambda: now)
    (record,) = calendar_module.calendar_event_records(coordinator, confirmed_only=True)
    assert record["confirmed_start"] == start.isoformat()
    assert record["end"] == end.isoformat()


def test_calendar_does_not_confirm_an_ai_extension_before_durable_update(monkeypatch) -> None:
    now = datetime(2026, 12, 11, tzinfo=UTC)
    start, committed_end, proposed_end = (now + timedelta(minutes=offset) for offset in (-5, 20, 35))
    proposal = _action("plan-ai-ev-extension", now, now + timedelta(minutes=5))
    proposal.desired_state[AI_END] = proposed_end.isoformat()
    coordinator = _coordinator(_plan([proposal]))
    coordinator.entry_data = {CONF_EV_CHARGING: "binary_sensor.charging"}
    coordinator.hass.states = {"binary_sensor.charging": SimpleNamespace(state="on", last_changed=start)}
    coordinator.store.data["ownership"] = {"ai_control_ends": {
        "ev": {"reserved_at": start.isoformat(), "end": committed_end.isoformat()},
    }}
    monkeypatch.setattr(calendar_module.dt_util, "utcnow", lambda: now)
    confirmed, planned = calendar_module.calendar_event_records(coordinator)
    assert confirmed["end"] == committed_end.isoformat()
    assert confirmed["confirmed_start"] == start.isoformat()
    assert planned["end"] == proposed_end.isoformat()
    assert "confirmed_start" not in planned


def test_ai_calendar_attempt_requires_receipt_of_a_sent_command() -> None:
    coordinator = _coordinator(_plan([]))
    now = datetime(2026, 12, 11, tzinfo=UTC)
    receipt = {"action_id": "opaque-command", "asset": "daikin", "result": "failed",
               "attempted_at": now.isoformat(), "command_sent": True, "decision_source": "ai"}
    coordinator.store.data["execution_audit"] = [
        {**receipt, "command_sent": False},
        {**receipt, "action_id": "plan-ai-daikin-now", "decision_source": "deterministic"},
        {**receipt, "asset": "unrecognized_asset"},
        receipt,
    ]
    (record,) = calendar_module._ai_attempt_records(coordinator)
    assert record["summary"] == "Climate: Command attempted"
    assert record["start"] == now.isoformat()


@pytest.mark.parametrize("feedback", ["active", "predates_reservation", "unmatched"])
@pytest.mark.parametrize("asset", [ActionAsset.DAIKIN, ActionAsset.ENPHASE])
def test_calendar_reports_owned_climate_and_battery_from_matching_feedback(monkeypatch, asset, feedback) -> None:
    now = datetime(2026, 12, 11, tzinfo=UTC)
    start, end = now - timedelta(minutes=5), now + timedelta(minutes=20)
    reserved = now if feedback == "predates_reservation" else start
    coordinator = _coordinator(_plan([]))
    if asset == ActionAsset.DAIKIN:
        entity_id = "climate.hvac"
        coordinator.entry_data = {CONF_DAIKIN_CLIMATE: entity_id}
        state = "heat" if feedback != "unmatched" else "off"
        owner = {"hvac_control": {"phase_started_at": start.isoformat(), "main_state_committed": True}}
        intent = {"intent": {"hvac_mode": "heat"}}
        summary = "Climate: Conditioning (confirmed)"
    else:
        entity_id = "select.profile"
        coordinator.entry_data = {CONF_ENPHASE_PROFILE: entity_id}
        state = "Full Backup" if feedback != "unmatched" else "Self Consumption"
        owner = {}
        intent = {"confirmed": True, "entity_id": entity_id, "profile": "Full Backup"}
        summary = "Enphase: Profile active (confirmed)"
    coordinator.hass.states = {entity_id: SimpleNamespace(state=state, last_changed=start, attributes={})}
    coordinator.store.data["ownership"] = {**owner, "ai_control_ends": {asset: {
        **intent, "end": end.isoformat(), "reserved_at": reserved.isoformat(),
    }}}
    monkeypatch.setattr(calendar_module.dt_util, "utcnow", lambda: now)
    records = calendar_module.calendar_event_records(coordinator, confirmed_only=True)
    if feedback == "active":
        (record,) = records
        assert record["summary"] == summary
        assert record["confirmed_start"] == start.isoformat()
        assert record["end"] == end.isoformat()
    else:
        assert not records


def test_calendar_keeps_only_one_confirmed_ev_event_and_a_distinct_battery_plan(monkeypatch) -> None:
    now = datetime(2026, 12, 11, tzinfo=UTC)
    start, end = now - timedelta(minutes=5), now + timedelta(minutes=20)
    ev = _action("ev", start, now)
    ev.desired_state[AI_END] = end.isoformat()
    battery = replace(_action("battery", now, now + timedelta(minutes=5)), asset=ActionAsset.ENPHASE,
                      kind=ActionKind.SET_PROFILE, desired_state={"profile": "Full Backup", AI_END: end.isoformat()})
    coordinator = _coordinator(_plan([ev, battery]))
    coordinator.entry_data = {CONF_EV_CHARGING: "binary_sensor.charging"}
    coordinator.hass.states = {"binary_sensor.charging": SimpleNamespace(state="on", last_changed=start)}
    coordinator.store.data["ownership"] = {"ai_control_ends": {"ev": {
        "reserved_at": start.isoformat(), "end": end.isoformat(),
    }}}
    monkeypatch.setattr(calendar_module.dt_util, "utcnow", lambda: now)
    charging, profile = calendar_module.calendar_event_records(coordinator)
    assert charging["confirmed_start"] == start.isoformat()
    assert profile["uid"] == "battery-window"
    assert "confirmed_start" not in profile


def test_fragmented_ev_calendar_bounds_presentation_work_without_stale_metadata(monkeypatch) -> None:
    """A full-horizon schedule renders shared evidence once, with fresh reads."""
    now = datetime(2026, 10, 31, tzinfo=UTC)
    action = replace(
        _action("fragmented", now, now + timedelta(minutes=5)),
        kind=ActionKind.EV_SCHEDULE,
        desired_state={
            "target_soc_percent": 80,
            "allocated_slots": [
                {"valid_at": (now + timedelta(minutes=index * 5)).isoformat(), "charge_kw": 7 if index % 2 == 0 else 0}
                for index in range(576)
            ],
        },
    )
    calls = []
    original = calendar_module.plain_action
    comparison_calls = []
    original_comparison = calendar_module._ev_start_comparison_details

    def presentation(value):
        calls.append(value.action_id)
        return original(value)

    def comparison(value: Any) -> list[str]:
        comparison_calls.append(value)
        return original_comparison(value)

    monkeypatch.setattr(calendar_module, "plain_action", presentation)
    monkeypatch.setattr(calendar_module, "_ev_start_comparison_details", comparison)
    events = calendar_module._ev_charging_events(action, 5)
    assert len(events) == 288
    assert calls == ["fragmented"]
    assert comparison_calls == [None]
    assert all("Target SOC: 80%" in event.description for event in events)
    assert events[-1].start == now + timedelta(minutes=574 * 5)

    action.desired_state["target_soc_percent"] = 90
    action.reason_codes = ["history_max_daily_consumption"]
    refreshed = calendar_module._ev_charging_events(action, 5)
    assert calls == ["fragmented", "fragmented"]
    assert comparison_calls == [None, None]
    assert all("Target SOC: 90%" in event.description for event in refreshed)
    assert all("Trip history raised the EV target" in event.description for event in refreshed)


def test_partial_ev_slot_calendar_uses_actual_duration_and_energy():
    now = datetime.now(UTC)
    action = _action("ev", now, now + timedelta(minutes=5))
    action.kind = ActionKind.EV_SCHEDULE
    item = {"valid_at": now.isoformat(), "charge_kw": 3, "interval_start": (now+timedelta(minutes=2)).isoformat(),
            "interval_end": (now+timedelta(minutes=4)).isoformat(), "energy_kwh": 0.15}
    action.desired_state = {"allocated_slots": [item]}
    event = calendar_module._ev_charging_events(action, 5)[0]
    assert event.start == now + timedelta(minutes=2)
    assert event.end == now + timedelta(minutes=4)
    assert "0.15 kWh" in event.description
    item["energy_kwh"] = "invalid"
    assert "0.25 kWh" in calendar_module._ev_charging_events(action, 5)[0].description


def _running_coordinator(now, *, climate=False):
    start = now - timedelta(minutes=20)
    action = _action("current", now, now + timedelta(minutes=15))
    if climate:
        action.asset, action.kind = ActionAsset.DAIKIN, ActionKind.SET_HVAC
        action.desired_state = {"phase": "preconditioning", "hvac_mode": "cool", "target_temperature": 19}
    else:
        action.kind = ActionKind.EV_SCHEDULE
        action.desired_state = {"allocated_slots": [
            {"valid_at": now.isoformat(), "charge_kw": 7},
            {"valid_at": (now + timedelta(hours=2)).isoformat(), "charge_kw": 7},
        ]}
    coordinator = _coordinator(_plan([action]))
    state = SimpleNamespace(state="cool" if climate else "CHARGING", last_changed=start)
    coordinator.hass.states = SimpleNamespace(get=lambda entity_id: state)
    coordinator.entry_data = {"ev_charging_entity": "sensor.charging", "daikin_climate_entity": "climate.main"}
    coordinator.store.data["ownership"] = {"hvac_control": {
        "main_state_committed": True, "phase": "preconditioning", "phase_started_at": start.isoformat(),
    }}
    return coordinator, action, state, start


@pytest.mark.parametrize("climate", [False, True])
def test_running_calendar_start_and_uid_survive_replans_and_reload(monkeypatch, climate):
    now = datetime.now(UTC)
    monkeypatch.setattr(calendar_module.dt_util, "utcnow", lambda: now)
    coordinator, action, state, start = _running_coordinator(now, climate=climate)
    events = calendar_module._calendar_events(coordinator)
    assert events[0].start == start
    assert "Actual start:" in events[0].description
    uid = events[0].uid
    now += timedelta(minutes=1)
    action.action_id = "different-plan"
    action.execute_not_before = now
    action.execute_not_after = now + timedelta(minutes=15)
    if not climate:
        action.desired_state["allocated_slots"][0]["valid_at"] = now.isoformat()
    # No calendar cache: a fresh coordinator wrapper has the same identity.
    coordinator = SimpleNamespace(**vars(coordinator))
    replanned = calendar_module._calendar_events(coordinator)
    assert replanned[0].start == start and replanned[0].uid == uid
    assert replanned[0].end > events[0].end
    if not climate:
        assert replanned[1].start == events[1].start
        assert "Estimates cover remaining" in replanned[0].description
        state.state = "SUSPENDED_EVSE"
        assert calendar_module._calendar_events(coordinator)[0].start == now
        state.state, state.last_changed = "CHARGING", now
        restarted = calendar_module._calendar_events(coordinator)[0]
        assert restarted.start == now and restarted.uid != uid


@pytest.mark.parametrize("change", ["missing_mapping", "missing_state", "unknown", "naive", "future",
                                   "uncommitted", "lost", "wrong_phase", "no_phase", "no_stamp", "off", "wrong_mode"])
def test_calendar_never_invents_confirmed_start(monkeypatch, change):
    now = datetime.now(UTC)
    coordinator, action, state, start = _running_coordinator(now, climate=True)
    control = coordinator.store.data["ownership"]["hvac_control"]
    if change == "missing_mapping":
        coordinator.entry_data = {}
    elif change == "missing_state":
        coordinator.hass.states.get = lambda entity_id: None
    elif change == "unknown":
        state.state = "unavailable"
    elif change == "naive":
        control["phase_started_at"] = now.replace(tzinfo=None).isoformat()
    elif change == "future":
        control["phase_started_at"] = (now + timedelta(minutes=1)).isoformat()
    elif change == "uncommitted":
        control["main_state_committed"] = False
    elif change == "lost":
        control["required_evidence_lost"] = "outage"
    elif change == "wrong_phase":
        control["phase"] = "peak_coast"
    elif change == "no_phase":
        action.desired_state = {}
    elif change == "no_stamp":
        control.pop("phase_started_at")
    elif change == "off":
        state.state = "off"
    elif change == "wrong_mode":
        state.state = "heat"
    assert calendar_module._actual_start(coordinator, action, now) is None
    action.asset = ActionAsset.ENPHASE
    assert calendar_module._actual_start(coordinator, action, now) is None


def test_ev_start_requires_live_charging_mapping_and_aware_time():
    now = datetime.now(UTC)
    coordinator, action, state, _ = _running_coordinator(now)
    for stamp in (None, now.replace(tzinfo=None), now + timedelta(minutes=1)):
        state.last_changed = stamp
        assert calendar_module._actual_start(coordinator, action, now) is None
    coordinator.entry_data = {}
    assert calendar_module._actual_start(coordinator, action, now) is None


def test_calendar_handles_legacy_non_mapping_climate_ownership():
    now = datetime.now(UTC)
    coordinator, action, _, _ = _running_coordinator(now, climate=True)
    coordinator.store.data["ownership"]["hvac_control"] = "legacy"
    assert calendar_module._actual_start(coordinator, action, now) is None


def test_calendar_requires_observed_hvac_feedback_for_actual_start():
    now = datetime.now(UTC)
    coordinator, action, state, start = _running_coordinator(now, climate=True)
    assert calendar_module._actual_start(coordinator, action, now) == start
    state.attributes = {"assumed_state": True}
    assert calendar_module._actual_start(coordinator, action, now) is None


def test_committed_off_coasting_phase_keeps_actual_start():
    now = datetime.now(UTC)
    coordinator, action, state, start = _running_coordinator(now, climate=True)
    action.desired_state.update(phase="peak_coast", hvac_mode="off")
    coordinator.store.data["ownership"]["hvac_control"]["phase"] = "peak_coast"
    state.state = "off"
    assert calendar_module._actual_start(coordinator, action, now) == start


def test_calendar_returns_persistent_history_after_replan_and_without_live_plan(monkeypatch):
    from custom_components.ha_energy_planner.calendar_history import update_calendar_history

    now = datetime(2026, 9, 30, 12, tzinfo=UTC)
    monkeypatch.setattr(calendar_module.dt_util, "utcnow", lambda: now)
    old = _action("past", now - timedelta(hours=2), now - timedelta(hours=1))
    coordinator = _coordinator(_plan([old]))
    observed = calendar_module.calendar_event_records(coordinator)
    observed[0]["confirmed_start"] = observed[0]["start"]
    coordinator.store.data["calendar_history"] = update_calendar_history({}, observed, now)
    # History remains visible even when that control area is disabled or no plan exists.
    coordinator.options[CONF_EV_CONTROL_ENABLED] = False
    coordinator.data = None
    entity = EnergyPlannerCalendar(coordinator)
    assert entity.event is None
    events = asyncio.run(entity.async_get_events(coordinator.hass, now - timedelta(days=1), now))
    assert len(events) == 1 and events[0].uid == "past"
    assert "Start EV charging" in events[0].summary
    assert asyncio.run(entity.async_get_events(coordinator.hass, old.execute_not_after, now)) == []
    assert asyncio.run(entity.async_get_events(coordinator.hass, now - timedelta(days=1), old.execute_not_before)) == []


def test_calendar_history_and_live_plan_have_no_duplicate_elapsed_event(monkeypatch):
    from custom_components.ha_energy_planner.calendar_history import update_calendar_history

    now = datetime(2026, 9, 30, 12, tzinfo=UTC)
    monkeypatch.setattr(calendar_module.dt_util, "utcnow", lambda: now)
    action = _action("past", now - timedelta(hours=2), now - timedelta(hours=1))
    coordinator = _coordinator(_plan([action]))
    observed = calendar_module.calendar_event_records(coordinator)
    observed[0]["confirmed_start"] = observed[0]["start"]
    coordinator.store.data["calendar_history"] = update_calendar_history({}, observed, now)
    entity = EnergyPlannerCalendar(coordinator)
    assert len(asyncio.run(entity.async_get_events(coordinator.hass, now - timedelta(days=1), now))) == 1


def test_committed_calendar_snapshot_uses_new_plan_evidence_without_mutating_coordinator():
    now = datetime.now(UTC)
    coordinator = _coordinator(None)
    new = _plan([_action("new", now, now + timedelta(minutes=5))])
    new.confidence = 0.0
    new.health = InputHealth.UNSAFE
    records = calendar_module.calendar_event_records(coordinator, new)
    assert "Inputs are not safe enough" in records[0]["description"]
    assert coordinator.data is None


def test_current_event_and_range_agree_after_discrete_execution(monkeypatch):
    from custom_components.ha_energy_planner.calendar_history import confirm_calendar_action, update_calendar_history

    now = datetime(2026, 9, 30, 12, tzinfo=UTC)
    monkeypatch.setattr(calendar_module.dt_util, "utcnow", lambda: now)
    action = replace(_action("profile", now - timedelta(minutes=1), now + timedelta(minutes=4)),
                     asset=ActionAsset.ENPHASE, kind=ActionKind.SET_PROFILE, desired_state={"profile": "Full Backup"})
    future = _action("future", now + timedelta(hours=1), now + timedelta(hours=2))
    coordinator = _coordinator(_plan([action, future]))
    state = update_calendar_history({}, calendar_module.calendar_event_records(coordinator), now)
    coordinator.store.data["calendar_history"] = confirm_calendar_action(state, {
        "result": "applied", "kind": "set_profile", "action_id": "profile",
        "attempted_at": (now - timedelta(seconds=5)).isoformat(),
    })
    entity = EnergyPlannerCalendar(coordinator)
    assert entity.event.uid == "future"
    events = asyncio.run(entity.async_get_events(coordinator.hass, now - timedelta(days=1), now + timedelta(days=1)))
    assert [event.uid for event in events] == ["profile", "future"]
    assert events[0].end < now
    assert events[1] == entity.event


def test_export_calendar_combines_planned_windows_and_distinguishes_saved_confirmation(monkeypatch):
    from copy import deepcopy

    now = datetime(2026, 10, 6, 8, 41, tzinfo=UTC)
    start = now.replace(minute=30)
    confirmed_at = now.replace(minute=35, second=1)
    monkeypatch.setattr(calendar_module.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(
        calendar_module.dt_util, "as_local", lambda stamp: stamp.astimezone(ZoneInfo("Australia/Melbourne")),
    )
    plan = _plan([])
    plan.device_plans["enphase_export_limit"] = {
        "confirmed_setting": "Disabled", "current_state_label": "Disabled",
        "blocks": [
            {"start": start.isoformat(), "end": (start + timedelta(minutes=30)).isoformat(),
             "watts": None, "price": 0.1015},
            {"start": (start + timedelta(minutes=30)).isoformat(), "end": (start + timedelta(hours=1)).isoformat(),
             "watts": None, "price": 0.097},
        ],
    }
    coordinator = _coordinator(plan)
    coordinator.options[CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED] = True
    coordinator.store.data["calendar_history"] = {"history": [{
        "uid": "previous-plan-disable", "summary": "Enphase Export Limit: Disabled",
        "location": "Enphase Export Limit", "confirmed_action": "true",
        "start": confirmed_at.isoformat(), "end": (confirmed_at + timedelta(seconds=1)).isoformat(),
        "confirmed_start": confirmed_at.isoformat(),
    }]}
    saved = deepcopy(coordinator.store.data)
    entity = EnergyPlannerCalendar(coordinator)
    events = asyncio.run(entity.async_get_events(coordinator.hass, start, start + timedelta(hours=1)))
    assert [event.summary for event in events] == [
        "Enphase Export Limit: Disabled (planned)", "Enphase Export Limit: Disabled (confirmed)",
    ]
    assert events[0].start == start and events[0].end == start + timedelta(hours=1)
    assert events[1].start == confirmed_at and events[1].uid == "previous-plan-disable"
    assert events[0] == entity.event
    assert "7:30 PM" in events[0].description and "8:30 PM" in events[0].description
    assert "10.15 c/kWh" in events[0].description and "9.7 c/kWh" in events[0].description
    # A date-range beginning inside the second tariff interval still finds the combined window.
    later = asyncio.run(entity.async_get_events(
        coordinator.hass, start + timedelta(minutes=45), start + timedelta(hours=1),
    ))
    assert later == [events[0]]
    assert coordinator.store.data == saved


def test_snapshot_vehicle_transition_updates_live_generation_and_override():
    from test_vehicles import make_coordinator, setup

    from custom_components.ha_energy_planner.models import Override

    hass, data = setup()
    coordinator = make_coordinator(hass, data)
    coordinator.entry.options[CONF_EV_CONTROL_ENABLED] = True
    coordinator._update_vehicle_session()
    generation = coordinator._refresh_generation
    coordinator.overrides = [Override("manual_ev_charging", "service", None, "manual_request")]
    hass.states.values.update({"sensor.a_port": "DISCONNECTED", "sensor.b_port": "CONNECTED"})
    now = datetime.now(UTC)
    plan = _plan([_action("next", now, now + timedelta(minutes=5))])
    calendar_module.calendar_event_records(coordinator, plan)
    assert coordinator.vehicle_session.profile["id"] == "B"
    assert coordinator._refresh_generation > generation
    assert coordinator.overrides == []


@pytest.mark.parametrize("start_offset,end_offset,phase_start_offset,confirmed", [
    (-10, -5, -6, True), (-10, -5, -5, True), (-10, -5, -4, False), (5, 10, -6, False),
])
def test_late_phase_confirmation_preserves_elapsed_activity_without_confirming_new_or_future_phases(
    monkeypatch, start_offset, end_offset, phase_start_offset, confirmed,
):
    now = datetime(2026, 9, 30, 12, tzinfo=UTC)
    monkeypatch.setattr(calendar_module.dt_util, "utcnow", lambda: now)
    phase_start = now + timedelta(minutes=phase_start_offset)
    action = replace(_action("phase", now + timedelta(minutes=start_offset), now + timedelta(minutes=end_offset)),
                     asset=ActionAsset.DAIKIN, kind=ActionKind.SET_HVAC,
                     desired_state={"phase": "preconditioning", "hvac_mode": "cool"})
    coordinator = _coordinator(_plan([action]))
    coordinator.entry_data = {CONF_DAIKIN_CLIMATE: "climate.main"}
    coordinator.hass.states = SimpleNamespace(get=lambda entity_id: SimpleNamespace(state="cool"))
    coordinator.store.data["ownership"] = {"hvac_control": {
        "main_state_committed": True, "phase": "preconditioning", "phase_started_at": phase_start.isoformat(),
    }}
    record = calendar_module.calendar_event_records(coordinator)[0]
    assert ("confirmed_start" in record) is confirmed
    if confirmed:
        assert record["confirmed_start"] == phase_start.isoformat()
        assert datetime.fromisoformat(record["end"]) > phase_start
    else:
        assert record["start"] == action.execute_not_before.isoformat()


def test_phase_feedback_recovery_after_deadline_keeps_one_history_event(monkeypatch):
    from custom_components.ha_energy_planner.calendar_history import update_calendar_history

    start = datetime(2026, 9, 30, 12, tzinfo=UTC)
    clock = [start]
    monkeypatch.setattr(calendar_module.dt_util, "utcnow", lambda: clock[0])
    action = replace(_action("phase", start - timedelta(minutes=1), start + timedelta(minutes=5)),
                     asset=ActionAsset.DAIKIN, kind=ActionKind.SET_HVAC,
                     desired_state={"phase": "preconditioning", "hvac_mode": "cool"})
    coordinator = _coordinator(_plan([action]))
    coordinator.entry_data = {CONF_DAIKIN_CLIMATE: "climate.main"}
    state = SimpleNamespace(state="cool")
    coordinator.hass.states = SimpleNamespace(get=lambda entity_id: state)
    coordinator.store.data["ownership"] = {"hvac_control": {
        "main_state_committed": True, "phase": "preconditioning", "phase_started_at": start.isoformat(),
    }}
    saved = update_calendar_history({}, calendar_module.calendar_event_records(coordinator), clock[0])
    clock[0] += timedelta(minutes=2)
    state.state = "unavailable"
    saved = update_calendar_history(saved, calendar_module.calendar_event_records(coordinator), clock[0],
                                    replace_plan=False, location="Climate")
    assert len(saved["history"]) == 1
    clock[0] += timedelta(minutes=4)
    state.state = "cool"
    saved = update_calendar_history(saved, calendar_module.calendar_event_records(coordinator), clock[0],
                                    replace_plan=False, location="Climate")
    assert len(saved["history"]) == 1
    assert saved["history"][0]["end"] == action.execute_not_after.isoformat()
    coordinator.store.data["calendar_history"] = saved
    events = asyncio.run(EnergyPlannerCalendar(coordinator).async_get_events(
        coordinator.hass, start - timedelta(days=1), start + timedelta(days=1),
    ))
    assert len(events) == 1


@pytest.mark.parametrize("in_next_window", [False, True])
def test_queued_ev_start_is_retained_after_expiry_without_duplicate_active_window(monkeypatch, in_next_window):
    from custom_components.ha_energy_planner.calendar_history import update_calendar_history

    boundary = datetime(2026, 9, 30, 12, 5, tzinfo=UTC)
    now = boundary + (timedelta(minutes=5, seconds=1) if in_next_window else timedelta(seconds=1))
    actual = boundary - timedelta(seconds=1)
    monkeypatch.setattr(calendar_module.dt_util, "utcnow", lambda: now)
    action = _action("schedule", boundary - timedelta(minutes=5), boundary)
    action.kind = ActionKind.EV_SCHEDULE
    action.desired_state = {"allocated_slots": [
        {"valid_at": (boundary - timedelta(minutes=5)).isoformat(), "charge_kw": 7},
        {"valid_at": (boundary + timedelta(minutes=5)).isoformat(), "charge_kw": 7},
    ]}
    coordinator = _coordinator(_plan([action]))
    coordinator.entry_data = {"ev_charging_entity": "sensor.charging"}
    # The callback delivers earlier on-state evidence after the slot boundary.
    coordinator.hass.states = SimpleNamespace(get=lambda entity_id: SimpleNamespace(state="off"))
    records = calendar_module.calendar_event_records(coordinator, state_overrides={
        "sensor.charging": SimpleNamespace(state="on", last_changed=actual),
    })
    confirmed = [record for record in records if "confirmed_start" in record]
    assert len(confirmed) == 1
    assert confirmed[0]["confirmed_start"] == actual.isoformat()
    state = update_calendar_history({}, records, now)
    actual_events = [record for record in [*state["history"], *state["pending"]] if "confirmed_start" in record]
    assert len(actual_events) == 1


@pytest.mark.parametrize("slot_offset", [-10, 5])
def test_late_ev_feedback_does_not_confirm_future_or_preceding_allocations(monkeypatch, slot_offset):
    now = datetime(2026, 9, 30, 12, tzinfo=UTC)
    monkeypatch.setattr(calendar_module.dt_util, "utcnow", lambda: now)
    action = _action("schedule", now - timedelta(minutes=1), now + timedelta(minutes=5))
    action.kind = ActionKind.EV_SCHEDULE
    action.desired_state = {"allocated_slots": [{
        "valid_at": (now + timedelta(minutes=slot_offset)).isoformat(), "charge_kw": 7,
    }]}
    coordinator = _coordinator(_plan([action]))
    coordinator.entry_data = {"ev_charging_entity": "sensor.charging"}
    coordinator.hass.states = SimpleNamespace(get=lambda entity_id: SimpleNamespace(
        state="on", last_changed=now - timedelta(minutes=1),
    ))
    assert all("confirmed_start" not in record for record in calendar_module.calendar_event_records(coordinator))


@pytest.mark.parametrize('phase,label,end_key', [
    ('preconditioning', 'Pre-cool', 'precondition_end'),
    ('pre_peak_coast', 'Coast', 'period_start'),
    ('peak_coast', 'Coast', 'period_end'),
])
def test_climate_calendar_displays_phase_duration_and_separate_command_deadline(phase, label, end_key):
    start = datetime(2026, 10, 19, 3, 30, tzinfo=UTC)
    action = replace(_action('phase', start, start + timedelta(minutes=15)),
        asset=ActionAsset.DAIKIN, kind=ActionKind.SET_HVAC,
        desired_state={'phase': phase, 'hvac_mode': 'cool', 'target_temperature': 19,
                       end_key: start + timedelta(minutes=90)})
    event = calendar_module._calendar_event(action, _coordinator(_plan([action])))
    assert event.end == start + timedelta(minutes=90)
    verb = 'to' if phase == 'preconditioning' else 'at'
    assert event.summary == f'Climate: {label} {verb} 19 °C (planned)'
    assert 'Command eligibility' in event.description
    assert 'not the operating duration' in event.description


def test_climate_release_is_a_point_event_not_a_fifteen_minute_phase():
    start = datetime(2026, 10, 19, 10, tzinfo=UTC)
    action = replace(_action('release', start, start + timedelta(minutes=15)),
                     asset=ActionAsset.DAIKIN, kind=ActionKind.RELEASE_HVAC)
    event = calendar_module._calendar_event(action, _coordinator(_plan([action])))
    assert event.end == start + timedelta(seconds=1)
    assert event.summary.endswith('(planned)')


def test_away_off_calendar_is_a_discrete_policy_action():
    start = datetime(2026, 10, 19, 0, tzinfo=UTC)
    action = replace(_action('away', start, start + timedelta(minutes=15)),
                     asset=ActionAsset.DAIKIN, kind=ActionKind.SET_HVAC, desired_state={'hvac_mode': 'off'})
    event = calendar_module._calendar_event(action, _coordinator(_plan([action])))
    assert event.summary == 'Climate: Keep off while away (planned)'
    assert event.end == start + timedelta(seconds=1)


def test_battery_calendar_currency():
    owner = SimpleNamespace(hass=SimpleNamespace(config=SimpleNamespace(currency="EUR")),
                            entry=SimpleNamespace(entry_id="home"), store=SimpleNamespace(data={}),
                            options={"enphase_battery_import_control_enabled": True})
    timing = {"start": "2026-12-24T00:00:00+00:00", "end": "2026-12-24T00:05:00+00:00"}
    proposed = {**timing, "operation": "cfg", "target_soc_percent": 60, "bill_delta": -.75, "reason": "Charge"}
    plan = SimpleNamespace(decision_audit={"battery_export": {
        "windows": [proposed], "execution_blocker": "", "net_benefit": .5}})
    now = datetime.fromisoformat(timing["start"])
    event = calendar_module._battery_windows(owner, plan, now, False)[0][0]
    assert "0.50 EUR" in event.description and "-0.75 EUR" in event.description
    owner.store.data["battery_schedule"] = {
        "status": "confirmed", "operation": {**timing, "schedule_type": "cfg", "limit": 60, "gain": .5}}
    event = calendar_module._battery_windows(owner, plan, now, False)[0][0]
    assert "0.50 EUR" in event.description
