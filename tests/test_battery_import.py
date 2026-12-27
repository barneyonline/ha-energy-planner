"""Grid charging, preservation and schedule restoration without vendor writes."""

import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from custom_components.ha_energy_planner import battery_runtime as runtime
from custom_components.ha_energy_planner.ai_advisor import battery_export_advice
from custom_components.ha_energy_planner.battery_export import recommendation
from custom_components.ha_energy_planner.battery_policy import planning_limit, strategies
from custom_components.ha_energy_planner.battery_schedules import KEY, fields, inventory, transition, window
from custom_components.ha_energy_planner.const import (
    CONF_BATTERY_CHARGE,
    CONF_BATTERY_DISCHARGE,
    CONF_BATTERY_PRESERVE,
    CONF_BATTERY_SOC,
    CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED,
    CONF_ENPHASE_BATTERY_IMPORT_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
    CONF_ENPHASE_PROFILE,
    DEFAULT_OPTIONS,
)
from custom_components.ha_energy_planner.models import DecisionContext, DecisionSlot, InputHealth, OccupancyState
from custom_components.ha_energy_planner.planner import DryRunPlanner
from custom_components.ha_energy_planner.sensor import _optimisation

NOW = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
OPTIONS = {**DEFAULT_OPTIONS, CONF_ENPHASE_BATTERY_IMPORT_CONTROL_ENABLED: True, CONF_BATTERY_CHARGE: True,
           "battery_round_trip_efficiency_percent": 100, "battery_max_charge_kw": 6,
           "battery_max_discharge_kw": 6, "planner_enabled": True}
BOTH = {**OPTIONS, CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED: True, CONF_BATTERY_DISCHARGE: True,
        CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED: True, CONF_BATTERY_PRESERVE: True}


def home(*prices, soc=10):
    slots = [DecisionSlot(NOW + timedelta(minutes=i*5), price, 0, 0, 0,
                          end_at=NOW + timedelta(minutes=(i+1)*5)) for i, price in enumerate(prices)]
    return DecisionContext(NOW, "home", slots, soc, None, OccupancyState.OCCUPIED, InputHealth.HEALTHY,
                           battery_export_evidence={"load_excludes_ev": True, "load_excludes_hvac": True},
                           current_enphase_profile="Self", enphase_self_consumption_profile="Self")


def test_import_economics():
    c = home(.1, .1, .9, .9)
    assert recommendation(c, OPTIONS, [])["status"] == "retain"
    for s in c.slots[2:]:
        s.baseline_load_forecast_kw = 6
    a = recommendation(c, OPTIONS, [])
    assert a["net_benefit"] == pytest.approx(.75)
    w, = a["windows"]
    assert w["operation"] == "cfg" and w["target_soc_percent"] == 20
    assert w["purchase_cost"] == pytest.approx(.1)
    assert w["grid_import_kwh"] == pytest.approx(1)
    assert w["end"] == c.slots[2].valid_at.isoformat()
    c.slots[1].pv_forecast_kw = 6
    c.slots[0].pv_forecast_kw = 6
    assert recommendation(c, OPTIONS, [])["status"] == "retain"


def test_adverse_pv_and_demand():
    c = home(.01, .85)
    c.slots[-1].baseline_load_forecast_kw = 6
    c.slots[-1].baseline_load_forecast_upper_kw = 12
    assert recommendation(c, OPTIONS, [])["status"] == "retain"
    c.slots[-1].baseline_load_forecast_upper_kw = 6
    c.slots[0].pv_forecast_kw = 3
    c.slots[0].pv_forecast_lower_kw = 0
    assert recommendation(c, OPTIONS, [])["status"] == "retain"


def test_preserve_and_joint():
    c = home(.01, .9, soc=15)
    for s in c.slots:
        s.baseline_load_forecast_kw = 6
    a = recommendation(c, OPTIONS, [])
    assert a["windows"][0]["operation"] == "rbd"
    assert a["net_benefit"] == pytest.approx(.445)
    c = home(.1, .9)
    c.slots[-1].export_price = 1
    a = recommendation(c, BOTH, [])
    assert [w["operation"] for w in a["windows"]] == ["cfg", "dtg"]
    assert a["net_benefit"] == pytest.approx(.425)
    c.slots[1].export_price = -.1
    assert recommendation(c, BOTH, [])["status"] == "retain"
    c = home(.2, -.5, soc=100)
    c.slots[0].export_price = .1
    assert [w["operation"] for w in recommendation(c, BOTH, [])["windows"]] == ["dtg", "cfg"]


def test_partial_and_limits():
    c = home(-.5, None, -3)
    a = recommendation(c, OPTIONS, [])
    assert a["coverage_hours"] == pytest.approx(1/12)
    assert a["net_benefit"] == pytest.approx(.25)
    c.ev_ready_by = "01:00"
    c.ev_target_soc_percent = 80
    assert recommendation(c, OPTIONS, [])["status"] == "withheld"
    c = home(-.5)
    c.battery_export_evidence["other_ev_kw"] = 3.1
    assert recommendation(c, OPTIONS, [])["status"] == "retain"
    assert planning_limit(OPTIONS, 8) == pytest.approx(7.2)
    assert strategies(BOTH, execute=True) == {"cfg", "dtg", "rbd"}
    assert strategies(OPTIONS, execute=True) == {"cfg"}
    assert strategies(DEFAULT_OPTIONS, execute=True) == set()


def test_ui():
    c = home(-1)
    plan = DryRunPlanner(OPTIONS).create_plan(c)
    owner = NS(data=plan, options=OPTIONS, store=NS(data={}))
    assert _optimisation(owner)["status"] == "import_planned"
    assert battery_export_advice(plan)["battery_optimisation"]["net_benefit"] == pytest.approx(.5)
    plan.decision_audit["battery_export"]["windows"] = []
    assert _optimisation(owner)["status"] == "blocked"
    owner.store.data[KEY] = {"status": "recovering"}
    assert _optimisation(owner)["status"] == "recovering"


def make_window(at=NOW, duration=10, delay=0, zone="UTC"):
    return window({"start": at.isoformat(), "end": (at+timedelta(minutes=duration)).isoformat(),
                   "operation": "cfg", "target_soc_percent": 60}, NOW, zone, delay, .5)


def live():
    return inventory("a/site", "UTC", [], {"profile": "Self", "grid": True})


def step(state, snapshot, desired, seconds=0, release=False, resume=False):
    return transition(state, snapshot, desired, NOW+timedelta(seconds=seconds), release=release,
                      cooldown=60, self_profile="Self", resume=resume)


def test_wall_time_and_latency():
    assert make_window(NOW+timedelta(minutes=6)) is None
    assert make_window(duration=1, delay=60) is None
    assert make_window(delay=70)["start_time"] == "00:02"
    assert make_window(zone="Atlantic/Azores") is not None
    assert window({"start": NOW.isoformat(), "end": NOW.isoformat()}, NOW, "UTC", 1, 1) is None
    start = NOW.replace(hour=5, minute=30)
    assert window({"start": start.isoformat(), "end": (start+timedelta(minutes=10)).isoformat()},
                  start, "America/New_York", 0, 1) is None
    assert window({"start": NOW.isoformat(), "end": (NOW+timedelta(minutes=10)).isoformat(),
                   "target_soc_percent": 3}, NOW, "UTC", 0, 1) is None


def test_takeover_restore():
    w = make_window()
    original = dict(fields(w), schedule_id="original", schedule_status="active", enabled=True, timezone="UTC")
    with pytest.raises(ValueError):
        inventory("a/site", "UTC", [{**original, "enabled": False}], {})
    before = inventory("a/site", "UTC", [original], {"profile": "Savings", "grid": False})
    snapshot = deepcopy(before)
    state, cmd = step({}, snapshot, w)
    assert cmd == {"service": "profile", "value": "Self"}
    snapshot = deepcopy(snapshot)
    snapshot["settings"]["profile"] = "Self"
    state, cmd = step(state, snapshot, w, 10)
    assert cmd is None
    state, cmd = step(state, snapshot, w, 65)
    assert cmd["schedule_id"] == "original"
    snapshot = {**snapshot, "records": {}}
    state, _ = step(state, snapshot, w, 70)
    state, cmd = step(state, snapshot, w, 130)
    assert cmd["service"] == "add_schedule"
    snapshot = {**live(), "records": {"new": fields(w)}}
    state, cmd = step(state, snapshot, w, 155)
    assert state["owned"] == "new" and not cmd
    assert state["original"] == before
    revised = {**w, "limit": 70, "gain": .51}
    assert not step(state, snapshot, revised, 210)[1]
    state, cmd = step(state, snapshot, {**revised, "gain": .60}, 210)
    assert cmd["service"] == "update_schedule"
    snapshot = {**snapshot, "records": {"new": fields(revised)}}
    state, cmd = step(state, snapshot, None, 230, release=True)
    assert cmd["schedule_id"] == "new"
    state, cmd = step(state, live(), None, 240)
    assert cmd["restore"] == "original"
    snapshot = {**live(), "records": {"replacement": fields(w)}}
    state, cmd = step(state, snapshot, None, 250)
    assert cmd == {"service": "grid", "value": False}
    snapshot["settings"]["grid"] = False
    state, cmd = step(state, snapshot, None, 260)
    assert cmd["value"] == "Savings"
    snapshot["settings"]["profile"] = "Savings"
    assert step(state, snapshot, None, 270) == ({}, None)


def test_ambiguous_and_superseded():
    w = make_window()
    state, _ = step({}, live(), w)
    assert not step(state, live(), w, 10)[1]
    assert step(state, live(), w, 200)[0]["status"] == "recovering"
    with pytest.raises(ValueError):
        step(state, {**live(), "site": "other"}, w)
    snapshot = {**live(), "records": {"one": fields(w)}}
    assert not step(state, {**snapshot, "records": {"one": {**fields(w), "limit": 33}}}, w)[1]
    state, _ = step(state, snapshot, w, 20)
    edited = {**snapshot, "records": {"one": {**fields(w), "limit": 55}}}
    paused, cmd = step(state, edited, w, 30)
    assert not cmd and paused["manual"]
    assert step(paused, edited, None, 40, resume=True) == ({}, None)
    foreign = {**snapshot, "records": {**snapshot["records"], "other": fields(w)}}
    assert step(state, foreign, w, 40)[1]["schedule_id"] == "one"
    assert step({}, live(), None) == ({}, None)


@pytest.fixture
def site(monkeypatch):
    from custom_components.ha_energy_planner import storage
    from custom_components.ha_energy_planner.models import PlannerMode

    def state(value, **attrs):
        attrs.setdefault("sampled_at_utc", NOW.isoformat())
        return NS(state=str(value), attributes=attrs, last_reported=NOW)

    fixture = json.loads(Path(__file__).with_name("fixtures").joinpath("enphase/schedule_readback.json").read_text())
    states = {
        "charge_from_grid": state("on", read_only=False),
        "grid_mode": state("on_grid"), "storm_alert": state("inactive"), "battery_overall_status": state("normal"),
        "battery_reserve": state(20), "battery_shutdown_level": state(10),
        "site_battery_power": state(0, unit_of_measurement="W"), "site_grid_power": state(150, unit_of_measurement="W"),
        "profile": state("Self"), "soc": state(50),
    }
    for k, switch in runtime.SWITCH.items():
        states[switch] = state("off")
        states[f"battery_{k}_schedules"] = state(0, schedules=[])
        states[runtime.POWER[k]] = state(0, **fixture["directional"])
    for k, s in states.items():
        s.entity_id = k
    cfg = NS(config_entry_id="entry", platform="enphase_ev")
    entities = [NS(disabled_by=False, platform="enphase_ev", translation_key=k, entity_id=k) for k in states]
    coord = NS(pending=False,
               site_id="site", battery_schedule_read_failed=False, battery_settings_read_failed=False,
               battery_write_access_confirmed=True, charge_from_grid_force_schedule_available=True,
               vpp_runtime=NS(enabled=False, enrollment_state="unenrolled"))
    monkeypatch.setattr(runtime.er, "async_get", lambda _: NS(async_get=lambda k: cfg))
    monkeypatch.setattr(runtime.er, "async_entries_for_config_entry", lambda *_: entities)
    monkeypatch.setattr(runtime, "companion_coordinator", lambda *_: coord)
    monkeypatch.setattr(runtime, "evaluate_preflight", lambda *_a, **_kw: NS(authorized_areas=["enphase"]))
    monkeypatch.setattr(storage, "Store", lambda *_a, **_kw: NS(async_save=AsyncMock()))
    calls = AsyncMock()
    monkeypatch.setattr(runtime, "async_call_device_service", calls)
    timers = []
    monkeypatch.setattr(runtime, "async_call_later", lambda _, sec, cb: timers.append(cb) or (lambda: None))
    repairs = []
    monkeypatch.setattr(runtime.ir, "async_create_issue", lambda *_a, **kw: repairs.append(kw))
    monkeypatch.setattr(runtime.ir, "async_delete_issue", lambda *_a: repairs.clear())
    clock = [NOW]
    monkeypatch.setattr(runtime.dt_util, "utcnow", lambda: clock[0])
    context = home(-1, -1, soc=50)
    services = NS(has_service=lambda *_: True, async_call=AsyncMock(return_value={"valid": True}))
    owner = NS(entry=NS(entry_id="planner"), hass=NS(states=states, config=NS(time_zone="UTC"), services=services),
               entry_data={CONF_BATTERY_SOC: "soc", CONF_ENPHASE_PROFILE: "profile"}, store=storage.PlannerStore(None),
               automatic_control_requested=True,
               options=dict(OPTIONS), effective_control=True, forced_areas=(), pending_areas=(), overrides=[],
               _export_reconcile_pending=False, last_update_success=True, _tearing_down=False,
               _last_decision_context=context, _schedule_debounced_refresh=lambda *_a, **kw: None)
    async def refresh(_hass, entry, now):
        families = {}
        for k, switch in runtime.SWITCH.items():
            rows = states[f"battery_{k}_schedules"].attributes["schedules"]
            families[k] = {"schedules": rows, "count": len(rows), "enabled": states[switch].state == "on"}
        return {"families": families, "refreshed_at": now.isoformat(), "any_schedule_pending": coord.pending}

    async def create(hass, entry, command):
        await calls(hass, "enphase_ev", "add_schedule", {"config_entry_id": entry, **command})
        fixture["inventory"]["ownership"] = {"owner": "ha_energy_planner", "external_id": command["external_id"],
                                             "settings_write_completed": True, "ownership_verified": True,
                                             "externally_modified": False}
        return {"schedule_id": "own", "id_source": "api_response", "ownership_verified": True}

    monkeypatch.setattr(runtime.actions, "refresh", refresh)
    monkeypatch.setattr(runtime.actions, "create", create)
    runtime_observe(owner, context)
    services.async_call.reset_mock()
    advice = recommendation(context, owner.options, [])
    advice["execution_blocker"] = ""
    plan = NS(mode=PlannerMode.ACTIVE_HEALTHY, health=InputHealth.HEALTHY, decision_audit={"battery_export": advice})
    return NS(fixture=fixture, owner=owner, coord=coord, states=states, calls=calls, timers=timers,
              repairs=repairs, clock=clock,
              plan=plan, context=context, advice=advice, entities=entities, cfg=cfg)


def runtime_observe(owner, context):
    asyncio.run(runtime.observe(owner, context))


def execute(site, **kw):
    asyncio.run(runtime.run(site.owner, site.plan, kw.pop("current", lambda: True), **kw))


def acknowledge(site):
    cmd = runtime.journal(site.owner)["pending"]
    source = site.states["battery_cfg_schedules"]
    source.state = "1"
    assert fields(cmd) == fields(site.fixture["inventory"])
    source.attributes["schedules"] = [site.fixture["inventory"]]
    site.states["charge_from_grid_schedule"].state = "on"
    site.clock[0] += timedelta(seconds=10)
    execute(site)


@pytest.mark.parametrize("source", ["inventory", "unresolved"])
def test_later_ownership_allows_release(site, monkeypatch, source):
    create = runtime.actions.create

    async def indirect_create(hass, entry, command):
        await create(hass, entry, command)
        return {"schedule_id": None if source == "unresolved" else "candidate",
                "id_source": source, "ownership_verified": False}

    monkeypatch.setattr(runtime.actions, "create", indirect_create)
    execute(site)
    assert runtime.journal(site.owner)["pending"]["created_id"] is None
    acknowledge(site)
    assert runtime.journal(site.owner)["owned"] == "own"
    execute(site, release=True)
    assert site.calls.await_args.args[2] == "delete_schedule"


def test_service_lifecycle(site):
    assert site.context.battery_export_evidence["schedule_ready"] == ["cfg"]
    execute(site)
    assert site.calls.await_args.args[2] == "add_schedule"
    assert site.calls.await_args.args[3]["config_entry_id"] == "entry"
    site.timers[-1](NOW)
    execute(site)
    assert site.calls.await_count == 1
    acknowledge(site)
    assert runtime.journal(site.owner)["owned"] == "own"
    site.clock[0] = NOW + timedelta(seconds=180)
    meter = site.states["battery_power_from_grid"]
    meter.attributes.update(sampled_at_utc=site.clock[0].isoformat())
    meter.state = "6000"
    site.states["soc"].state = "50.5"
    execute(site)
    assert runtime.journal(site.owner)["status"] == "confirmed"
    site.states["soc"].attributes["sampled_at_utc"] = site.clock[0].isoformat()
    execute(site)
    assert runtime.journal(site.owner)["status"] == "importing"
    execute(site, release=True)
    assert site.calls.await_args.args[2] == "delete_schedule"
    site.states["battery_cfg_schedules"].attributes["schedules"] = []
    site.clock[0] += timedelta(seconds=1)
    site.states["battery_cfg_schedules"].state = "0"
    site.states["charge_from_grid_schedule"].state = "off"
    execute(site, release=True)
    assert not runtime.journal(site.owner) and not site.repairs


def test_unverified_operation_and_timeout(site):
    execute(site)
    acknowledge(site)
    site.clock[0] += timedelta(minutes=5)
    for s in site.states.values():
        s.last_reported = site.clock[0]
        s.attributes["sampled_at_utc"] = site.clock[0].isoformat()
    site.states["battery_power_from_grid"].attributes.update(sampled_at_utc=site.clock[0].isoformat())
    execute(site)
    assert site.repairs and site.calls.await_args.args[2] == "delete_schedule"


def test_stale_generation_or_dispatch_failure(site):
    checks = iter([True, False])
    execute(site, current=lambda: next(checks))
    assert not runtime.journal(site.owner)
    site.calls.assert_not_awaited()
    site.calls.side_effect = TimeoutError
    execute(site)
    assert runtime.journal(site.owner)["rollback"] and site.repairs
    site.owner._tearing_down = True
    execute(site)
    assert site.calls.await_count == 1


def test_observation_interlocks(site):
    def observe():
        site.context.battery_export_evidence.clear()
        runtime_observe(site.owner, site.context)
        return site.context.battery_export_evidence["schedule_blocker"]

    site.owner.effective_control = False
    assert "Review" in observe()
    site.owner.effective_control = True
    meter = site.states["battery_power_from_grid"]
    meter.attributes["last_window_seconds"] = 400
    assert "directional" in observe()
    meter.attributes.clear()
    assert "directional" in observe()
    meter.attributes["unit_of_measurement"] = "W"
    assert "directional" in observe()
    site.states["charge_from_grid"].attributes["read_only"] = True
    assert "read-only" in observe()
    site.states["soc"].state = "0"
    assert "Verify" in observe()
    site.states["soc"].state = "nan"
    assert "Verify" in observe()
    site.coord.vpp_runtime = NS(enabled=True, enrollment_state="enrolled", available=False)
    assert "Verify" in observe()
    site.states["grid_mode"].state = "off_grid"
    assert "Verify" in observe()
    site.states["charge_from_grid"].state = "unknown"
    assert "Verify" in observe()
    site.states["charge_from_grid_schedule"].state = "on"
    assert "Verify" in observe()
    site.coord.battery_schedule_read_failed = True
    assert "Verify" in observe()
    site.cfg.platform = "other"
    assert "Verify" in observe()


def test_publication_and_profile(site, monkeypatch):
    site.advice["windows"][0]["start"] = (NOW + timedelta(minutes=8)).isoformat()
    execute(site)
    assert site.timers and not site.calls.await_count
    site.owner.options[CONF_BATTERY_CHARGE] = False
    execute(site)
    assert not site.calls.await_count
    adapter = NS(async_restore_profile=AsyncMock(return_value=NS(applied=True)))
    monkeypatch.setattr(runtime, "EnphaseProfileAdapter", lambda *_: adapter)
    asyncio.run(runtime._apply(site.owner, {}, {"service": "profile", "value": "Self"}))
    adapter.async_restore_profile.return_value = NS(applied=False, command_sent=True)
    with pytest.raises(ValueError):
        asyncio.run(runtime._apply(site.owner, {}, {"service": "profile", "value": "Self"}))
    adapter.async_restore_profile.return_value.command_sent = False
    with pytest.raises(runtime.ServiceValidationError):
        asyncio.run(runtime._apply(site.owner, {}, {"service": "profile", "value": "Self"}))
    asyncio.run(runtime._apply(site.owner, {"states": site.states}, {"service": "grid", "value": False}))
    assert site.calls.await_args.args[2] == "turn_off"


def test_executable_and_advisory_costs():
    c = home(-1, soc=40)
    c.current_enphase_profile = "Savings"
    c.battery_export_evidence["schedule_ready"] = ["cfg"]
    p = DryRunPlanner({**OPTIONS, "dry_run": False}).create_plan(c)
    assert p.estimated_daily_cost == pytest.approx(-.5)
    assert p.decision_audit["normal_household_cost"] == 0
    c.battery_export_evidence = {"schedule_blocker": "locked"}
    p = DryRunPlanner(OPTIONS).create_plan(c)
    assert p.decision_audit["battery_export"]["execution_blocker"] == "locked"


def test_partial_minute_margin_and_limits():
    c = home(-.01)
    assert recommendation(c, OPTIONS, [])["status"] == "retain"
    c.slots[0].end_at = NOW + timedelta(seconds=29)
    assert recommendation(c, OPTIONS, [])["status"] == "retain"
    c = home(.1, .1, soc=15)
    c.slots[0].export_price = 2
    c.slots[1].baseline_load_forecast_kw = 10
    assert recommendation(c, BOTH, [])["status"] == "retain"


def test_registry_and_observation_edges(site):
    site.entities.append(site.entities[-1])
    site.entities.append(NS(disabled_by=True, translation_key="ignore", platform="enphase_ev"))
    site.coord.vpp_runtime = NS(enabled=True, enrollment_state="enrolled", available=True,
                                snapshot=NS(truncated=False), events=[])
    site.owner.overrides = [1]
    execute(site)
    site.owner.overrides = []
    site.states["soc"].state = "60"
    execute(site)
    assert not site.calls.await_count
    site.states["soc"].state = "50"
    site.entities.pop()
    site.entities.pop()
    execute(site)
    acknowledge(site)
    site.clock[0] = NOW + timedelta(seconds=125)
    execute(site)
    assert runtime.journal(site.owner)["status"] == "confirmed"
    site.owner.store.data.clear()
    site.cfg.platform = "wrong"
    execute(site)
    assert not site.repairs


def test_wait_for_profile():
    site = live()
    site["settings"]["profile"] = "Savings"
    state, _ = step({}, site, make_window())
    assert step(state, site, make_window(), 1)[1] is None


def test_calendar_economics_and_observed_status(monkeypatch):
    from custom_components.ha_energy_planner import calendar
    from custom_components.ha_energy_planner.calendar import calendar_event_records
    from custom_components.ha_energy_planner.entity import recorder_safe_attributes

    monkeypatch.setattr(calendar.dt_util, "utcnow", lambda: NOW + timedelta(minutes=4))
    c = home(-.75, .40, .60, soc=10)
    plan = DryRunPlanner(OPTIONS).create_plan(c)
    owner = NS(data=plan, options=OPTIONS, store=NS(data={}), entry=NS(entry_id="home"))
    assert "Target" in calendar_event_records(owner)[0]["description"]
    owner.store.data[KEY] = {"operation": make_window(), "status": "confirmed"}
    assert len(calendar_event_records(owner)) == 1
    assert calendar_event_records(owner, confirmed_only=True) == []
    owner.store.data[KEY]["status"] = "importing"
    start, end = (NOW + timedelta(minutes=1)).isoformat(), (NOW + timedelta(minutes=3)).isoformat()
    owner.store.data[KEY].update(observed_start=start, observed_end=end)
    measured, remaining = calendar_event_records(owner)
    assert measured["confirmed_start"] == measured["start"] == start
    assert measured["end"] == remaining["start"] == end
    assert "confirmed_start" not in remaining
    assert calendar_event_records(owner, confirmed_only=True) == [measured]
    owner.store.data[KEY]["observed_end"] = (NOW + timedelta(minutes=6)).isoformat()
    assert not calendar_event_records(owner, confirmed_only=True)
    owner.store.data.clear()
    advice = plan.decision_audit["battery_export"]
    assert _optimisation(owner)["scope"] == "advisory"
    advice["execution_blocker"] = ""
    advice["windows"][0]["intervals"] *= 12
    advice["windows"][0]["interval_count"] = 500
    advice["windows"] *= 10
    preview = _optimisation(owner)
    assert preview["scope"] == "executable"
    assert len(preview["windows"]) == 6 and preview["window_count"] >= 10
    assert preview["windows"][0]["interval_count"] == 500
    assert len(preview["windows"][0]["intervals"]) == 3
    assert len(advice["windows"][0]["intervals"]) >= 12
    assert recorder_safe_attributes(preview) == preview


def test_recheck_before_write(site, monkeypatch):
    observed = runtime.readiness(site.owner, asyncio.run(runtime.discover(site.owner, NOW))[1], NOW)
    measurements = iter([observed, {**observed, "soc": 55}])
    monkeypatch.setattr(runtime, "readiness", lambda *_, **kw: next(measurements))
    execute(site)
    assert not site.calls.await_count
    assert not runtime.journal(site.owner)


def test_takeover_interrupted_before_installation():
    w = make_window()
    snapshot = {**live(), "records": {"original": fields(w)}}
    state, cmd = step({}, snapshot, w)
    assert cmd["service"] == "delete_schedule"
    state, _ = step(state, live(), None, 10)
    assert state["rollback"]
    assert step(state, live(), None, 20)[1]["restore"] == "original"


def test_resume_pricing_and_disallowed_plan(site):
    execute(site, release=True)
    site.states["soc"].state = "60"
    execute(site)
    site.calls.assert_not_awaited()
    site.owner.store.data[KEY] = {"operation": make_window()}
    site.context.battery_export_evidence.clear()
    runtime_observe(site.owner, site.context)
    assert "earliest_schedule" not in site.context.battery_export_evidence
    assert site.context.battery_export_evidence["schedule_ready"] == ["cfg"]


def test_activation_delay_consumes_entire_opportunity():
    c = home(-1, .1, soc=40)
    c.battery_export_evidence.update(schedule_ready=["cfg"], earliest_schedule=c.slots[1].valid_at)
    p = DryRunPlanner({**OPTIONS, "dry_run": False}).create_plan(c)
    assert p.decision_audit["battery_export"]["windows"] == []
    assert "normal_household_cost" not in p.decision_audit


def test_concurrent_profile_edit_and_abandoned_takeover():
    w = make_window()
    state, _ = step({}, live(), w)
    snapshot = {**live(), "records": {"own": fields(w)}}
    snapshot["settings"]["profile"] = "Savings"
    state, cmd = step(state, snapshot, w, 10)
    assert state["manual"] and cmd["schedule_id"] == "own"
    snapshot["records"] = {}
    state, _ = step({}, snapshot, w)
    state, _ = step(state, live(), None, 10)
    assert state["rollback"]
    assert step(state, live(), None, 20)[1] == {"service": "profile", "value": "Savings"}


def test_reprice_integer_limit_and_recheck_peak():
    from custom_components.ha_energy_planner.battery_export import Model, Period
    from custom_components.ha_energy_planner.battery_optimisation import Path, _reprice

    # Five minutes would earn 5.1 cents, but SOC 15.9 rounds down to 15.
    assert recommendation(home(-.102, soc=10.9), OPTIONS, [])["status"] == "retain"
    a = recommendation(home(-1, -1, soc=10.9), OPTIONS, [])
    assert a["windows"][0]["target_soc_percent"] == 20
    assert a["net_benefit"] == pytest.approx(.91)
    battery = {"capacity_kwh": 10, "max_charge_kw": 6, "max_discharge_kw": 6,
               "reserve_soc_percent": 10, "round_trip_efficiency": 1}
    m = Model(battery, 1, 1, 6, 0, 0, 1, 9)
    sale = Period(NOW, 1/12, 0, 0, 1, 6, True, True, 0, 0)
    peak = Period(NOW+timedelta(minutes=5), 1/12, 10, .1, 0, 6, True, True, 10, 10)
    initial = Path((1.5,), (0.,))
    path = Path((1.,), (0.,), Path((1.,), (-.5,), initial, "dtg", 5))
    assert _reprice(m, [(sale,), (peak,)], path, initial) is initial


@pytest.mark.parametrize("prices", [(.2, .1, .9), (.6, .7, .8), (-.5, .15, .5), (.1, .2, .2)])
def test_small_plan_against_exhaustive_minute_search(prices):
    from itertools import product

    c = home(*prices)
    c.slots[-1].baseline_load_forecast_kw = 6
    # At 6 kW and unity efficiency a minute buys 0.1 kWh. The last slot
    # has five minutes of demand. Additional inventory has no cash value.
    best = max(.1 * (min(a+b, 5) * (prices[-1] - .05) - a * prices[0] - b * prices[1])
               for a, b in product(range(6), repeat=2))
    assert recommendation(c, OPTIONS, [])["net_benefit"] == pytest.approx(best if best >= .05 else 0)


def test_unsupported_or_inconsistent_site_evidence(site, monkeypatch):
    site.owner.hass.services.has_service = lambda *_: False
    runtime_observe(site.owner, site.context)
    assert "schedule_ready" not in site.context.battery_export_evidence
    site.owner.hass.services.has_service = lambda *_: True
    site.coord.battery_schedule_read_failed = True
    with pytest.raises(ValueError, match="access"):
        asyncio.run(runtime.discover(site.owner, NOW))
    site.coord.battery_schedule_read_failed = False
    monkeypatch.setattr(runtime, "evaluate_preflight", lambda *_a, **_kw: NS(authorized_areas=["enphase_export_limit"]))
    runtime_observe(site.owner, site.context)
    assert "schedule_ready" not in site.context.battery_export_evidence
    site.calls.assert_not_awaited()


def test_pending_readback_waits_and_warns(site):
    execute(site)
    site.states["charge_from_grid_schedule"].attributes["write_pending"] = True
    execute(site)
    assert not site.repairs and not runtime.journal(site.owner).get("rollback")
    site.clock[0] += timedelta(seconds=181)
    execute(site)
    assert site.repairs and site.calls.await_count == 1


def test_late_dispatch_and_unreachable_second_leg(site):
    site.clock[0] += timedelta(seconds=61)
    execute(site)
    assert not site.calls.await_count
    site.clock[0] += timedelta(minutes=10)
    execute(site)
    assert not site.calls.await_count
    c = home(.1, .9)
    c.slots[-1].export_price = 1
    c.battery_export_evidence["schedule_ready"] = ["cfg", "dtg"]
    plan = DryRunPlanner({**BOTH, "dry_run": False}).create_plan(c)
    assert "timing" in plan.decision_audit["battery_export"]["execution_blocker"]
    assert "normal_household_cost" not in plan.decision_audit
    c.slots[0].import_price = None
    plan = DryRunPlanner({**BOTH, "dry_run": False}).create_plan(c)
    assert plan.decision_audit["battery_export"]["execution_blocker"]


def test_rejection_releases_intent_for_rollback(site):
    site.calls.side_effect = runtime.ServiceNotFound("enphase_ev", "add_schedule")
    execute(site)
    state = runtime.journal(site.owner)
    assert state["rollback"] and "pending" not in state and site.repairs
    execute(site)
    assert not runtime.journal(site.owner)


def test_negligible_power_blocks_repeat_and_stop_requires_proof(site):
    execute(site)
    acknowledge(site)
    site.clock[0] = NOW + timedelta(seconds=310)
    for s in site.states.values():
        s.last_reported = site.clock[0]
        s.attributes["sampled_at_utc"] = site.clock[0].isoformat()
    meter = site.states["battery_power_from_grid"]
    meter.attributes["sampled_at_utc"] = site.clock[0].isoformat()
    meter.state = "1"
    site.states["soc"].state = "50.5"
    execute(site)
    assert site.calls.await_args.args[2] == "delete_schedule"
    site.states["battery_cfg_schedules"].attributes["schedules"] = []
    site.clock[0] += timedelta(seconds=1)
    site.states["battery_cfg_schedules"].state = "0"
    site.states["charge_from_grid_schedule"].state = "off"
    site.coord.pending = None
    execute(site)
    assert runtime.journal(site.owner)["owned"]
    site.coord.pending = False
    site.plan.decision_audit["battery_export"] = {}
    execute(site)
    assert runtime.journal(site.owner)["last_outcome"]["status"] == "failed"
    site.context.created_at = site.clock[0]
    runtime_observe(site.owner, site.context)
    assert "schedule_ready" not in site.context.battery_export_evidence


def test_read_only_reserve_without_write_evidence(site):
    site.owner.options[CONF_BATTERY_CHARGE] = False
    site.coord.battery_write_access_confirmed = False
    site.context.battery_export_evidence.clear()
    runtime_observe(site.owner, site.context)
    assert site.context.battery_export_evidence == {"reserve": 20}
    site.owner.options[CONF_BATTERY_CHARGE] = True
    runtime_observe(site.owner, site.context)
    assert site.context.battery_export_evidence["reserve"] == 20
    assert "schedule_ready" not in site.context.battery_export_evidence


def test_quarantined_schedule_requires_manual_repair(site):
    site.owner.store.data[KEY] = {"reason": "Damaged schedule journal", "retained": []}
    execute(site)
    assert site.repairs and not site.timers and not site.calls.await_count


def test_missing_services_and_unconfirmed_validation(site):
    services = site.owner.hass.services
    services.has_service = lambda *_: False
    execute(site)
    services.has_service = lambda *_: True
    services.async_call.return_value = {}
    execute(site)
    assert not site.calls.await_count and not runtime.journal(site.owner)
    services.async_call.assert_awaited_once()


def test_active_storm_withdraws_despite_previous_plan(site):
    execute(site)
    acknowledge(site)
    site.states["storm_alert"].state = "active"
    execute(site)
    assert site.calls.await_args.args[2] == "delete_schedule"


def test_expired_unobserved_trade_does_not_claim_completion(site):
    execute(site)
    acknowledge(site)
    site.clock[0] = NOW + timedelta(minutes=10)
    for s in site.states.values():
        s.last_reported = site.clock[0]
        s.attributes["sampled_at_utc"] = site.clock[0].isoformat()
    site.plan.decision_audit["battery_export"] = {}
    execute(site)
    assert runtime.journal(site.owner)["delivery_failed"] and site.repairs
    assert site.calls.await_args.args[2] == "delete_schedule"


def test_missing_read_only_reserve_without_permission(site):
    site.owner.options[CONF_BATTERY_CHARGE] = False
    site.cfg.platform = "other"
    runtime_observe(site.owner, site.context)
    assert "schedule_ready" not in site.context.battery_export_evidence


def test_replan_on_create_acknowledgement_and_in_final_minute(site):
    execute(site)
    source = site.states["battery_cfg_schedules"]
    source.state = "1"
    source.attributes["schedules"] = [site.fixture["inventory"]]
    site.states["charge_from_grid_schedule"].state = "on"
    for seconds in (10, 555):
        now = site.clock[0] = NOW + timedelta(seconds=seconds)
        for state in site.states.values():
            state.last_reported = now
            state.attributes["sampled_at_utc"] = now.isoformat()
        power = site.states["battery_power_from_grid"]
        power.attributes["sampled_at_utc"] = now.isoformat()
        context = home(-1, -1, soc=50)
        if seconds == 555:
            site.owner.store.data[KEY].update(observed_start=(NOW+timedelta(minutes=2)).isoformat(),
                                              observed_end=(now-timedelta(minutes=1)).isoformat())
            power.state = "6000"
            context.slots.pop(0)
            site.states["soc"].state = "57.25"
            context.current_battery_soc_percent = 57.25
        context.created_at = context.slots[0].valid_at = now
        runtime_observe(site.owner, context)
        plan = DryRunPlanner({**OPTIONS, "dry_run": False}).create_plan(context)
        advice = plan.decision_audit["battery_export"]
        assert advice["incumbent_gain"] > 0 and not advice["execution_blocker"]
        site.plan.decision_audit["battery_export"] = advice
        execute(site)
        assert runtime.journal(site.owner)["owned"] == "own"
        assert site.calls.await_count == 1


def test_final_check_exception_cannot_leave_unsent_command(site, monkeypatch):
    original = runtime.discover
    attempts = iter((False, True))

    def discover(*args):
        if next(attempts):
            raise runtime.PendingReadback
        return original(*args)

    monkeypatch.setattr(runtime, "discover", discover)
    execute(site)
    assert not runtime.journal(site.owner) and not site.calls.await_count


def test_gap_and_offset_samples():
    saved = {"operation": dict(make_window(), initial_soc=10, expected_kw=6, demand_kw=0)}
    end = NOW + timedelta(minutes=10)
    info = {"soc": 20, "soc_at": end, "readings": {}}
    assert runtime._delivery(saved, info, end)["delivery_failed"]
    info["readings"]["cfg"] = (6000, end-timedelta(seconds=50), end+timedelta(seconds=10))
    assert runtime._delivery(saved, info, end+timedelta(seconds=10))["delivery_failed"]
    saved.update(observed_start=NOW.isoformat(), observed_end=(end-timedelta(seconds=50)).isoformat())
    assert runtime._delivery(saved, info, end+timedelta(seconds=10))["observed_end"] == end.isoformat()
    saved.update(observed_end=(end-timedelta(seconds=80)).isoformat())
    assert runtime._delivery(saved, info, end+timedelta(seconds=10))["incomplete"]


def test_unrelated_readonly_switch_and_independent_export(site):
    site.states["restrict_battery_discharge_schedule"].attributes["read_only"] = True
    runtime_observe(site.owner, site.context)
    assert site.context.battery_export_evidence["schedule_ready"] == ["cfg"]
    assert site.owner._battery_capabilities["charge_from_grid_available"]


def test_validation_cannot_consume_lead_time(site):
    async def slow(*_args, **_kwargs):
        site.clock[0] += timedelta(seconds=15)
        return {"valid": True}

    site.clock[0] = NOW + timedelta(seconds=55)
    site.owner.hass.services.async_call.side_effect = slow
    execute(site)
    assert not site.calls.await_count and not runtime.journal(site.owner)


def test_authorised_export_survives_blocked_import(site, monkeypatch):
    site.owner.options = BOTH
    monkeypatch.setattr(runtime, "evaluate_preflight", lambda *_a, **_kw: NS(authorized_areas=["enphase_export_limit"]))
    runtime_observe(site.owner, site.context)
    assert site.context.battery_export_evidence["schedule_ready"] == ["dtg"]


def test_no_schedule_admission_during_rollback(site):
    site.owner.store.data[KEY] = {"rollback": True}
    runtime_observe(site.owner, site.context)
    assert "schedule_ready" not in site.context.battery_export_evidence


@pytest.mark.parametrize("kind", ["cfg", "rbd"])
def test_post_window_sample_is_not_proof(kind):
    op = dict(make_window(), schedule_type=kind, initial_soc=10, expected_kw=6, demand_kw=2)
    end = datetime.fromisoformat(op["end"])
    last = end - timedelta(seconds=50)
    saved = {"operation": op, "observed_start": op["start"], "observed_end": last.isoformat()}
    late = end + timedelta(seconds=9)
    info = {"soc": 20, "grid": 2, "soc_at": late if kind == "cfg" else end, "grid_at": late,
            "readings": {kind: (6000 if kind == "cfg" else 0, last, late)}}
    assert runtime._delivery(saved, info, late)["delivery_failed"]


@pytest.mark.parametrize("seconds", [80, 140])
def test_moved_update_rechecks_lead_after_save(site, monkeypatch, seconds):
    execute(site)
    acknowledge(site)
    state = runtime.journal(site.owner)
    if seconds == 140:
        # A later incumbent is initially safe to update, but the proposed
        # earlier start becomes unreachable while the intent is persisted.
        later = (NOW + timedelta(minutes=5)).isoformat()
        state["operation"].update(start=later, start_time="00:05")
        state["expected"]["own"]["start_time"] = "00:05"
        site.fixture["inventory"]["start_time"] = "00:05"
    site.clock[0] = NOW + timedelta(seconds=seconds)
    site.advice["windows"][0].update(start=(NOW+timedelta(minutes=4)).isoformat(), target_soc_percent=57)
    save = site.owner.store.async_save_schedule

    async def slow_save(value):
        await save(value)
        site.clock[0] += timedelta(seconds=45)

    monkeypatch.setattr(site.owner.store, "async_save_schedule", slow_save)
    execute(site)
    assert site.calls.await_count == 2 and site.calls.await_args.args[2] == "delete_schedule"
    assert runtime.journal(site.owner)["pending"] == {"service": "delete_schedule", "schedule_id": "own"}


def test_creation_must_be_attributed_and_remain_verified(site):
    execute(site)
    pending = runtime.journal(site.owner)["pending"]
    assert pending["created_id"] == "own" and pending["external_id"]
    site.fixture["inventory"]["ownership"]["external_id"] = "unrelated"
    acknowledge(site)
    assert site.repairs and not runtime.journal(site.owner).get("owned")
    assert site.calls.await_count == 1


def test_ownership_revoked_after_confirmation(site):
    execute(site)
    acknowledge(site)
    state = runtime.journal(site.owner)
    state["observed_power_kw"] = 2.
    runtime_observe(site.owner, site.context)
    assert site.context.battery_export_evidence["incumbent"]["observed_power_kw"] == 2
    site.owner.data = site.plan
    assert "external_id" not in _optimisation(site.owner)["schedule"]
    site.fixture["inventory"]["ownership"]["externally_modified"] = True
    execute(site)
    assert runtime.journal(site.owner)["manual"] and "owned" not in runtime.journal(site.owner)
    assert site.repairs and site.calls.await_count == 1


def test_foreign_and_overlapping_schedules(site):
    family = site.states["battery_dtg_schedules"]
    other = dict(site.fixture["inventory"], schedule_type="dtg", enabled=False, schedule_id="other")
    family.attributes["schedules"] = [other]
    runtime_observe(site.owner, site.context)
    plan = DryRunPlanner({**OPTIONS, "dry_run": False}).create_plan(site.context)
    assert "overlap" in plan.decision_audit["battery_export"]["execution_blocker"]
    execute(site)
    assert not site.calls.await_count
    site.states["discharge_to_grid_schedule"].state = "on"
    site.states["discharge_to_grid_schedule"].attributes["read_only"] = True
    runtime_observe(site.owner, site.context)
    assert "suspend" in site.context.battery_export_evidence["schedule_blocker"]
    other["ownership"] = {"owner": "third_party"}
    runtime_observe(site.owner, site.context)
    assert "read-only" in site.context.battery_export_evidence["schedule_blocker"]


def test_disabled_schedule_borrow_and_restore(site):
    site.owner.options["command_rate_limit_seconds"] = 0
    row = dict(site.fixture["inventory"], start_time="12:15", end_time="13:00", enabled=False)
    site.states["battery_cfg_schedules"].attributes["schedules"] = [row]
    runtime_observe(site.owner, site.context)
    assert site.owner._battery_capabilities["existing_disabled_schedules"] == 1
    execute(site)
    assert site.calls.await_args.args[2] == "update_schedule"
    row.update(fields(runtime.journal(site.owner)["pending"]))
    site.clock[0] += timedelta(seconds=10)
    execute(site)
    assert site.calls.await_args.args[2] == "turn_on"
    site.states["charge_from_grid_schedule"].state = "on"
    site.clock[0] += timedelta(seconds=10)
    execute(site, release=True)
    assert site.calls.await_args.args[2] == "turn_off"
    site.states["charge_from_grid_schedule"].state = "off"
    site.clock[0] += timedelta(seconds=10)
    execute(site, release=True)
    assert site.calls.await_args.args[2] == "update_schedule"
    assert site.calls.await_args.args[3]["start_time"] == "12:15"
    row.update(fields(runtime.journal(site.owner)["pending"]))
    site.clock[0] += timedelta(seconds=10)
    execute(site, release=True)
    assert not runtime.journal(site.owner)


def test_ai_transition_requires_permission_and_unlocked_readback(site, monkeypatch):
    site.states["profile"].state = "AI"
    site.states["charge_from_grid_schedule"].state = "unavailable"
    site.context.current_enphase_profile = site.context.enphase_ai_profile = "AI"
    site.states["charge_from_grid_schedule"].attributes["read_only"] = True
    runtime_observe(site.owner, site.context)
    assert "schedule_ready" not in site.context.battery_export_evidence
    site.owner.options["enphase_control_enabled"] = True
    site.owner.options["command_rate_limit_seconds"] = 0
    runtime_observe(site.owner, site.context)
    assert site.context.battery_export_evidence["schedule_ready"] == ["cfg"]
    plan = DryRunPlanner({**site.owner.options, "dry_run": False}).create_plan(site.context)
    assert not plan.decision_audit["battery_export"]["execution_blocker"]
    adapter = NS(async_restore_profile=AsyncMock(return_value=NS(applied=True)))
    monkeypatch.setattr(runtime, "EnphaseProfileAdapter", lambda *_: adapter)
    execute(site)
    adapter.async_restore_profile.assert_awaited_once_with("Self")
    site.owner.hass.services.async_call.assert_not_awaited()
    site.states["profile"].state = "Self"
    site.clock[0] += timedelta(seconds=10)
    execute(site)
    assert runtime.journal(site.owner)["rollback"]
    site.clock[0] += timedelta(seconds=10)
    execute(site)
    adapter.async_restore_profile.assert_awaited_with("AI")
    site.calls.assert_not_awaited()


def test_stale_takeover_cannot_suspend_original(site):
    row = dict(site.fixture["inventory"], start_time="12:15", end_time="13:00")
    site.states["battery_cfg_schedules"].attributes["schedules"] = [row]
    site.states["charge_from_grid_schedule"].state = "on"
    checks = iter([True, False])
    execute(site, current=lambda: next(checks))
    site.calls.assert_not_awaited()
    assert not runtime.journal(site.owner)



def test_partial_validation_failure_retains_create_key(site):
    site.calls.side_effect = runtime.ServiceValidationError("settings rejected after creation")
    execute(site)
    state = runtime.journal(site.owner)
    assert state["rollback"] and state["pending"]["external_id"]
    execute(site)
    assert site.calls.await_count == 1 and site.repairs


@pytest.mark.parametrize("received", [True, False])
@pytest.mark.parametrize(("interval", "previous"), [(300, 300), (60, 555), (180, 435)])
def test_delayed_counter_settles_after_withdrawal(site, received, interval, previous):
    execute(site)
    acknowledge(site)
    owner = site.owner
    state = runtime.journal(owner)
    state.update(observed_start=state["operation"]["start"], observed_end=(NOW + timedelta(seconds=previous)).isoformat())
    site.plan.decision_audit["battery_export"] = {}
    meter = site.states["battery_power_from_grid"]
    meter.attributes.update(last_window_seconds=interval, sampled_at_utc=(NOW+timedelta(seconds=previous)).isoformat())
    site.states["soc"].state = "51"
    for seconds in (600, 610, 612, 615 if received else 661):
        now = site.clock[0] = NOW+timedelta(seconds=seconds)
        for s in site.states.values():
            if s is not meter:
                s.attributes["sampled_at_utc"] = now.isoformat()
        if seconds == 610:
            site.states["battery_cfg_schedules"].attributes["schedules"] = []
            site.states["charge_from_grid_schedule"].state = "off"
        if seconds == 615:
            meter.attributes.update(sampled_at_utc=(NOW+timedelta(seconds=previous + interval)).isoformat())
            meter.state = "6000"
        execute(site)
        if seconds == 600:
            assert site.calls.await_args.args[2] == "delete_schedule"
        if seconds in (610, 612):
            assert runtime.journal(owner)["last_outcome"]["status"] == "pending"
    assert runtime.journal(owner)["last_outcome"]["status"] == ("completed" if received else "failed")
    assert bool(site.repairs) is not received


def test_inconclusive_ownership_never_authorises_cleanup(site):
    execute(site)
    acknowledge(site)
    site.fixture["inventory"]["ownership"] = None
    execute(site, release=True)
    assert runtime.journal(site.owner)["rollback"] and site.repairs and site.calls.await_count == 1


def test_preflight_loss_while_dispatching(site, monkeypatch):
    permissions = iter([["enphase"], []])
    monkeypatch.setattr(runtime, "evaluate_preflight", lambda *a, **kw: NS(authorized_areas=next(permissions)))
    execute(site)
    assert not runtime.journal(site.owner) and not site.calls.await_count


@pytest.mark.parametrize("enrollment", ["enrolled", "unknown"])
def test_disabled_polling_cannot_clear_grid_services(site, enrollment):
    site.coord.vpp_runtime = NS(enabled=False, enrollment_state=enrollment)
    runtime_observe(site.owner, site.context)
    assert "Grid services" in site.owner._battery_capabilities["blocker"]
    execute(site)
    site.calls.assert_not_awaited()


def test_manual_suspension_survives_temporary_preflight_loss(site):
    execute(site)
    acknowledge(site)
    site.fixture["inventory"]["ownership"]["externally_modified"] = True
    execute(site)
    site.coord.battery_schedule_read_failed = True
    execute(site)
    assert runtime.journal(site.owner)["manual"] and site.repairs
    site.coord.battery_schedule_read_failed = False
    for active in (False, True):
        site.owner.effective_control = active
        execute(site)
        assert runtime.journal(site.owner)["manual"]
        assert site.calls.await_count == 1
    execute(site, resume=True)
    assert not runtime.journal(site.owner)
    assert site.calls.await_count == 1


def test_known_unsent_profile_restoration_retries(site, monkeypatch):
    site.states["profile"].state = "AI"
    site.owner.options["enphase_control_enabled"] = True
    adapter = NS(async_restore_profile=AsyncMock(side_effect=[
        NS(applied=True), NS(applied=False, command_sent=False), NS(applied=True),
    ]))
    monkeypatch.setattr(runtime, "EnphaseProfileAdapter", lambda *_: adapter)
    execute(site)
    site.states["profile"].state = "Self"
    site.clock[0] += timedelta(seconds=15)
    execute(site, release=True)
    assert site.repairs and "pending" not in runtime.journal(site.owner)
    site.clock[0] += timedelta(seconds=15)
    execute(site, release=True)
    assert runtime.journal(site.owner)["pending"] == {"service": "profile", "value": "AI"}
    site.states["profile"].state = "AI"
    site.clock[0] += timedelta(seconds=15)
    execute(site, release=True)
    assert not site.repairs and not runtime.journal(site.owner)


def test_future_same_target_does_not_extend_incumbent_across_idle_gap(site):
    execute(site)
    acknowledge(site)
    site.clock[0] = NOW + timedelta(seconds=145)
    site.advice.update(incumbent_gain=.06, net_benefit=.15)
    site.advice["windows"][0]["start"] = (NOW + timedelta(minutes=5)).isoformat()
    execute(site)
    assert site.calls.await_args.args[2] == "delete_schedule"


def test_denied_family_excluded_before_joint_pricing_and_rechecked(site):
    async def validate(_domain, _service, data, **kwargs):
        if data["schedule_type"] == "cfg":
            raise runtime.ServiceValidationError("Grid charging denied")
        return {"valid": True}

    site.owner.options[CONF_BATTERY_PRESERVE] = True
    site.owner.hass.services.async_call.side_effect = validate
    runtime_observe(site.owner, site.context)
    assert site.context.battery_export_evidence["schedule_ready"] == ["rbd"]
    assert "eligibility" in site.owner._battery_capabilities["execution_blockers"]["cfg"]
    plan = DryRunPlanner({**site.owner.options, "dry_run": False}).create_plan(site.context)
    assert not plan.decision_audit["battery_export"]["windows"]
    assert "normal_household_cost" not in plan.decision_audit
    site.owner.hass.services.async_call.side_effect = None
    runtime_observe(site.owner, site.context)
    assert site.context.battery_export_evidence["schedule_ready"] == ["cfg", "rbd"]
