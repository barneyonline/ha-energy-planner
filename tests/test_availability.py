"""Safe actionable availability details."""

from custom_components.ha_energy_planner.availability import availability_details


def test_known_input_and_discovery_issues_resolve_bounded_entity_mappings() -> None:
    assert sorted(availability_details([
        "household_load_entity_unavailable", "main_climate_target_unavailable",
        "climate_scheduler_guard_unavailable", "pv_forecast_entity_stale",
    ], {
        "household_load_entity": " sensor.house ",
        "daikin_climate_entity": "climate.main",
        "climate_change_from_scheduler_entity": "input_boolean.guard",
        "climate_scheduler_guard_timer_entity": "timer.guard",
        "pv_forecast_entity": "sensor.pv",
    }).values()) == [
        "issue=climate_scheduler_guard_unavailable entities=input_boolean.guard,timer.guard",
        "issue=household_load_entity_unavailable entities=sensor.house",
        "issue=main_climate_target_unavailable entities=climate.main",
        "issue=pv_forecast_entity_stale entities=sensor.pv",
    ]


def test_log_details_exclude_arbitrary_issues_values_and_advisories() -> None:
    details = sorted(availability_details([
        "private_entity_unavailable_token=secret", "input_health_unsafe",
        "advisory_household_load_entity_forecast_stale", "household_load_model_fallback_active",
        "household_load_entity_unavailable", "main_climate_target_unavailable",
        "climate_zone_unavailable", "climate_automation_unavailable",
    ], {
        "household_load_entity": "https://secret@example.com, token=secret",
        "daikin_climate_entity": 42,
        "climate_zone_entities": [None, "bad value", *[f"switch.zone_{i}" for i in range(8)]],
    }).values())
    assert details == [
        "issue=climate_automation_unavailable entities=not_configured",
        "issue=climate_zone_unavailable entities=switch.zone_0,switch.zone_1,switch.zone_2,switch.zone_3",
        "issue=household_load_entity_unavailable entities=not_configured",
        "issue=main_climate_target_unavailable entities=not_configured",
        "issue=required_evidence_missing entities=unidentified",
    ]
    assert "secret" not in str(details)


def test_availability_identity_groups_reasons_and_discovery_aliases() -> None:
    entries = {"daikin_climate_entity": "climate.main"}
    first = availability_details(["daikin_climate_unavailable"], entries)
    multiple = availability_details(["main_climate_target_unavailable", "daikin_climate_entity_stale"], entries)
    assert first.keys() == multiple.keys()
    assert len(multiple) == 1
    assert "main_climate_target_unavailable" in next(iter(multiple.values()))
    assert "daikin_climate_entity_stale" in next(iter(multiple.values()))


def test_specific_evidence_failures_keep_their_source() -> None:
    entries = {
        "ev_power_entity": "sensor.charger_power",
        "household_load_entity": "sensor.load",
        "amber_export_price_entity": "sensor.feed_in",
    }
    for issue, entity in (
        ("ev_power_feedback_unavailable", "sensor.charger_power"),
        ("household_load_entity_forecast_stale", "sensor.load"),
        ("household_load_entity_recorder_unavailable", "sensor.load"),
        ("amber_export_price_entity_missing_current_interval", "sensor.feed_in"),
    ):
        assert list(availability_details([issue], entries).values()) == [f"issue={issue} entities={entity}"]


def test_power_control_and_comfort_bounds_use_only_valid_mappings() -> None:
    details = availability_details(["ev_power_control_unavailable", "hvac_comfort_bounds_unavailable"], {
        "ev_power_limit_entity": "number.charger_current",
        "climate_target_low_entity": "input_number.low",
        "climate_target_high_entity": "input_number.high",
    })
    assert sorted(details.values()) == [
        "issue=ev_power_control_unavailable entities=number.charger_current",
        "issue=hvac_comfort_bounds_unavailable entities=input_number.high,input_number.low",
    ]
    assert list(availability_details(["ev_power_feedback_unavailable"], {
        "ev_power_entity": "sensor.private token=secret",
    }).values()) == ["issue=ev_power_feedback_unavailable entities=not_configured"]
