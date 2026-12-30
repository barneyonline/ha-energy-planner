#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP_DIR="$(mktemp -d "$ROOT_DIR/.ha-smoke.XXXXXX")"
LOG_FILE="$TMP_DIR/docker-console.log"
HA_IMAGE="${HEP_HA_IMAGE:-$(python3 "$ROOT_DIR/scripts/support_policy.py" image)}"
ARTIFACTS_DIR="${HEP_VALIDATION_ARTIFACTS_DIR:-$ROOT_DIR/.validation-artifacts/${TMP_DIR##*/}}"
SMOKE_ASSERTIONS_PASSED=0

cleanup() {
  local status="$?"
  # Only synthetic console output and its warning inventory leave the throwaway
  # config. Never upload HA storage, seeded credentials, or diagnostic payloads.
  if [[ -f "$LOG_FILE" ]]; then
    if mkdir -p "$ARTIFACTS_DIR" && cp "$LOG_FILE" "$ARTIFACTS_DIR/docker-console.log"; then
      if ! python3 "$ROOT_DIR/scripts/report-smoke-warnings.py" \
        "$LOG_FILE" --output-dir "$ARTIFACTS_DIR"; then
        if [[ "$status" == "0" ]]; then
          status=1
        fi
      fi
      echo "Home Assistant smoke evidence: $ARTIFACTS_DIR"
    else
      echo "Could not preserve Home Assistant smoke evidence at $ARTIFACTS_DIR" >&2
      if [[ "$status" == "0" ]]; then
        status=1
      fi
    fi
  fi
  if [[ "${KEEP_HA_SMOKE:-0}" == "1" ]]; then
    echo "Preserving Home Assistant smoke config at $TMP_DIR"
  else
    chmod -R u+rwX "$TMP_DIR" 2>/dev/null || true
    if ! rm -rf "$TMP_DIR" 2>/dev/null; then
      docker run --rm \
        -v "$TMP_DIR:/cleanup" \
        --entrypoint /bin/sh \
        "$HA_IMAGE" \
        -c 'find /cleanup -mindepth 1 -exec rm -rf {} +' >/dev/null 2>&1 || true
      rm -rf "$TMP_DIR" 2>/dev/null || true
    fi
  fi
  if [[ "$status" == "0" && "$SMOKE_ASSERTIONS_PASSED" == "1" ]]; then
    echo "HA Energy Planner Docker smoke test passed"
  fi
  exit "$status"
}
trap cleanup EXIT

mkdir -p "$TMP_DIR/custom_components" "$TMP_DIR/.storage"
cp -R "${HEP_COMPONENT_DIR:-$ROOT_DIR/custom_components/ha_energy_planner}" "$TMP_DIR/custom_components/"
mkdir -p "$TMP_DIR/custom_components/fake_planner_test"
cat > "$TMP_DIR/custom_components/fake_planner_test/manifest.json" <<'JSON'
{
  "domain": "fake_planner_test",
  "name": "Fake Planner Test Helpers",
  "version": "0.1.0",
  "documentation": "https://example.invalid/fake-planner-test",
  "integration_type": "hub",
  "iot_class": "local_push"
}
JSON
cat > "$TMP_DIR/custom_components/fake_planner_test/__init__.py" <<'PY'
"""Test helpers for Docker smoke tests."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.util import dt as dt_util

DOMAIN = "fake_planner_test"
PLATFORMS: list[Platform] = []


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register smoke-test helper services."""
    audit_timeline: dict[tuple, dict] = {}

    async def retain_audit(entry) -> None:
        """Capture durable fixture outcomes before later commands rotate the audit."""
        if entry.data.get("daikin_climate_entity") != "climate.fake_daikin":
            return
        await entry.runtime_data.store.async_flush()
        source = Path(hass.config.path(".storage", f"ha_energy_planner_state_{entry.entry_id}"))
        encoded = await hass.async_add_executor_job(source.read_text, "utf-8")
        for outcome in json.loads(encoded)["data"]["execution_audit"]:
            identity = tuple(outcome.get(key) for key in ("action_id", "attempted_at", "reason", "result"))
            audit_timeline[identity] = outcome

    async def force_ev_calibration_due(call: ServiceCall) -> None:
        """Mark HA Energy Planner EV calibration due for smoke validation."""
        for entry in hass.config_entries.async_entries("ha_energy_planner"):
            coordinator = getattr(entry, "runtime_data", None)
            store = getattr(coordinator, "store", None)
            if store is None:
                continue
            model = dict(store.data.get("ev_charge_calibration", {}))
            model["trained_at"] = "1970-01-01T00:00:00+00:00"
            model.pop("last_attempt_at", None)
            await store.async_save_ev_charge_calibration(model)

    async def seed_due_forecast_snapshot(call: ServiceCall) -> None:
        """Seed one due forecast snapshot for smoke calibration validation."""
        valid_at = dt_util.utcnow()
        issued_at = valid_at - timedelta(minutes=5)
        for entry in hass.config_entries.async_entries("ha_energy_planner"):
            coordinator = getattr(entry, "runtime_data", None)
            store = getattr(coordinator, "store", None)
            if store is None:
                continue
            await store.async_add_forecast_snapshot(
                {
                    "created_at": valid_at.isoformat(),
                    "plan_id": "docker_smoke_calibration",
                    "forecast_calibration_version": 4,
                    "forecast_training_slots": [
                        {
                            "valid_at": valid_at.isoformat(),
                            "pv_forecast_kw_issued_at": issued_at.isoformat(),
                            "pv_forecast_kw": 1.0,
                        }
                    ],
                }
            )

    async def seed_thermal_model_sample(call: ServiceCall) -> None:
        """Seed a recent same-regime anchor on the sensor report clock."""
        from custom_components.ha_energy_planner.thermal_learning import sample, update

        for entry in hass.config_entries.async_entries("ha_energy_planner"):
            coordinator = entry.runtime_data
            context = coordinator._last_decision_context
            previous = sample(context, coordinator.options, hass.states, "climate.fake_daikin")
            if previous["intervention"] or previous["sources"]["head"]["mode"] != "heat":
                raise ValueError(f"Thermal smoke must start in confirmed normal heating: {previous}")
            anchor_times = []
            for reading in previous["sources"].values():
                reported_at = dt_util.parse_datetime(reading["reported_at"] or "")
                if reported_at is None:
                    raise ValueError("Thermal smoke requires a current temperature report")
                anchor = reported_at - timedelta(minutes=5, seconds=1)
                anchor_times.append(anchor)
                reading["temperature"] -= 0.1
                reading["reported_at"] = anchor.isoformat()
            previous["at"] = min(anchor_times).isoformat()
            await coordinator.store.async_save_thermal_model(update({}, previous))

    async def seed_enphase_command_rate_limit(call: ServiceCall) -> None:
        """Seed a future Enphase command cooldown for smoke execution-gate validation."""
        attempted_at = dt_util.utcnow() + timedelta(minutes=5)
        stale_conflict_at = dt_util.utcnow() - timedelta(minutes=5)
        for entry in hass.config_entries.async_entries("ha_energy_planner"):
            coordinator = getattr(entry, "runtime_data", None)
            store = getattr(coordinator, "store", None)
            if store is None:
                continue
            await store.async_save_command_rate_limits({"enphase:set_profile": attempted_at.isoformat()})
            audit = [dict(item) for item in store.data.get("execution_audit", [])]
            for item in audit:
                if item.get("asset") == "enphase" and item.get("result") == "applied":
                    item["attempted_at"] = stale_conflict_at.isoformat()
                    item.pop("last_attempted_at", None)
            store.data["execution_audit"] = audit
            await store._async_save()
            options = dict(entry.options)
            options["command_rate_limit_seconds"] = 1
            options["climate_control_enabled"] = False
            options["ev_control_enabled"] = False
            hass.config_entries.async_update_entry(entry, options=options)

    async def seed_production_evidence(call: ServiceCall) -> None:
        """Bind smoke review evidence to the integration's current production contract."""
        from custom_components.ha_energy_planner.entry_data import combined_entry_data
        from custom_components.ha_energy_planner.preflight import production_evidence_fingerprint

        for entry in hass.config_entries.async_entries("ha_energy_planner"):
            coordinator = getattr(entry, "runtime_data", None)
            store = getattr(coordinator, "store", None)
            if store is None:
                continue
            production = dict(store.data.get("production", {}))
            production["dry_run_ready_cycles"] = 3
            production["dry_run_evidence_fingerprint"] = production_evidence_fingerprint(
                combined_entry_data(coordinator.entry),
                coordinator.options,
            )
            await store.async_save_production(production)

    async def assert_unsafe_arm_rejected(call: ServiceCall) -> None:
        """Verify an unsafe manual arm fails without emitting an expected HA error log."""
        from homeassistant.exceptions import HomeAssistantError

        coordinators = [
            getattr(entry, "runtime_data", None)
            for entry in hass.config_entries.async_entries("ha_energy_planner")
        ]
        coordinators = [coordinator for coordinator in coordinators if coordinator is not None]
        if not coordinators:
            raise RuntimeError("Energy planner coordinator was not loaded")
        for coordinator in coordinators:
            try:
                await coordinator.async_operator_arm_production_control("docker_smoke_reject_unsafe_arm")
            except HomeAssistantError:
                continue
            raise RuntimeError("Unsafe production arm unexpectedly succeeded")

    async def wait_for_planner_idle(call: ServiceCall) -> None:
        """Drain execution and wait for a successful refresh after fixture changes."""
        for entry in hass.config_entries.async_entries("ha_energy_planner"):
            coordinator = getattr(entry, "runtime_data", None)
            if coordinator is None:
                continue
            for _ in range(4):
                await coordinator.async_wait_for_plan_execution()
                await asyncio.sleep(0)
                debounce_cancel = getattr(coordinator, "_debounce_cancel", None)
                if debounce_cancel is not None:
                    debounce_cancel()
                    coordinator._debounce_cancel = None
                await coordinator.async_refresh()
                await coordinator.async_wait_for_plan_execution()
                if coordinator.last_refresh_metadata.get("succeeded"):
                    break
            else:
                raise RuntimeError("Smoke inputs did not settle into a successful planner refresh")
            await retain_audit(entry)

    async def wait_for_ai_explanation(call: ServiceCall) -> None:
        """Wait for Explain's background Store write before requesting another plan."""
        entry = next(iter(hass.config_entries.async_entries("ha_energy_planner")))
        task = entry.runtime_data._ai_advice_task
        if task is None:
            return
        done, _ = await asyncio.wait({task}, timeout=30)
        if not done:
            raise TimeoutError("AI explanation did not complete within 30 seconds")
        if task.cancelled():
            raise RuntimeError("AI explanation was cancelled before completion")
        task.result()

    async def verify_ai_schedule_handoff(call: ServiceCall) -> None:
        """Switch an armed fixture through AI planning using the local fake provider."""
        from homeassistant.components.ai_task import AITaskEntityFeature, GenDataTaskResult
        from homeassistant.components.ai_task.const import DATA_COMPONENT, DATA_PREFERENCES

        entry = next(iter(hass.config_entries.async_entries("ha_energy_planner")))
        coordinator = entry.runtime_data
        previous = dict(entry.options)
        approved = coordinator.store.data["production"]["armed"]
        core_provider_data = {key: hass.data.get(key) for key in (DATA_COMPONENT, DATA_PREFERENCES)}
        previous_ready_by = coordinator.ready_by
        soc = hass.states.get("input_number.ev_soc")
        target = hass.states.get("input_number.ev_target_soc")
        assert soc is not None and target is not None
        await hass.services.async_call(
            "input_number", "set_value", {"entity_id": target.entity_id, "value": 90}, blocking=True,
        )
        await hass.services.async_call(
            "input_number", "set_value", {"entity_id": soc.entity_id, "value": 20}, blocking=True,
        )
        coordinator.ready_by = dt_util.as_local(dt_util.utcnow() + timedelta(hours=3)).strftime("%H:%M")

        async def generate(session, task, context):
            assert task.name == "Energy Planner schedule"
            payload = json.loads(task.instructions.split("\n", 1)[1])
            assert payload["allowed_operations"].get("charge_ev") == "vehicle"
            assert payload["ev"]["soc_percent"] < payload["ev"]["target_percent"]
            now = datetime.fromisoformat(payload["now"])
            start = (now + timedelta(minutes=2)).replace(microsecond=0)
            end = start + timedelta(minutes=20)
            data = {
                "version": 1, "outcome": "schedule", "rationale": "ready_by",
                "actions": [{"operation": "charge_ev", "target": "vehicle",
                             "start": start.isoformat(), "end": end.isoformat()}],
            }
            return GenDataTaskResult("fake-smoke-schedule", task.structure(data))

        provider = SimpleNamespace(
            supported_features=AITaskEntityFeature.GENERATE_DATA, internal_async_generate_data=generate,
        )
        hass.data[DATA_COMPONENT] = SimpleNamespace(
            get_entity=lambda entity_id: provider if entity_id == "ai_task.smoke_advisor" else None,
        )
        hass.data[DATA_PREFERENCES] = SimpleNamespace(gen_data_entity_id=None)
        hass.config_entries.async_update_entry(entry, options={
            **previous, "decision_source": "ai", "ai_planning_provider": "ai_task.smoke_advisor",
        })
        try:
            await coordinator.async_handle_options_update()
            async with asyncio.timeout(30):
                await coordinator.ai_planning.async_wait_for_response()
                await coordinator.async_request_replan()
                await coordinator.async_wait_for_plan_execution()
            plan = coordinator.data
            if (not plan or plan.decision_audit.get("ai_status") != "ai_accepted"
                    or [action.asset for action in plan.actions] != ["ev"]):
                status = plan.decision_audit.get("ai_status") if plan else "no_plan"
                raise RuntimeError(f"The smoke AI Task did not publish a validated EV schedule ({status})")
            if coordinator.store.data["active_plan"]["actions"][0]["desired_state"].get("ai_end_at") is None:
                raise RuntimeError("The acknowledged smoke schedule is missing the EV operating deadline")
            if coordinator.store.data["production"]["armed"] != approved:
                raise RuntimeError("Selecting AI planning lost the existing production approval")
        finally:
            for key, value in core_provider_data.items():
                if value is None:
                    hass.data.pop(key, None)
                else:
                    hass.data[key] = value
            for state in (soc, target):
                await hass.services.async_call(
                    "input_number", "set_value", {"entity_id": state.entity_id, "value": float(state.state)},
                    blocking=True,
                )
            coordinator.ready_by = previous_ready_by
            hass.config_entries.async_update_entry(entry, options=previous)
            await coordinator.async_handle_options_update()
            await coordinator.async_wait_for_plan_execution()

    async def assert_startup_climate_restored(call: ServiceCall) -> None:
        """Check the restored baseline and include actual state on failure."""
        states = {
            entity_id: getattr(hass.states.get(entity_id), "state", None)
            for entity_id in (
                "binary_sensor.energy_planner_climate_control_active",
                "binary_sensor.energy_planner_armed",
                "automation.fake_climate_conflict",
                "climate.fake_daikin",
            )
        }
        ownership = {
            entry.entry_id: entry.runtime_data.store.data.get("ownership", {})
            for entry in hass.config_entries.async_entries("ha_energy_planner")
            if getattr(entry, "runtime_data", None) is not None
        }
        if (
            not ownership
            or states["binary_sensor.energy_planner_climate_control_active"] != "off"
            or states["automation.fake_climate_conflict"] != "on"
        ):
            raise RuntimeError(
                "Startup climate restoration failed: "
                + json.dumps({"states": states, "ownership": ownership}, default=str, sort_keys=True)
            )

    async def wait_for_manual_override_clear(call: ServiceCall) -> None:
        """Wait until the asynchronous helper-off release has completed."""
        deadline = asyncio.get_running_loop().time() + 30
        for entry in hass.config_entries.async_entries("ha_energy_planner"):
            coordinator = getattr(entry, "runtime_data", None)
            if coordinator is None:
                continue
            while any(
                override.kind == "manual_hvac" and getattr(override, "source", None) == "helper"
                for override in coordinator.overrides
            ):
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("Manual HVAC helper override did not clear")
                await asyncio.sleep(0.05)
            await coordinator.async_wait_for_plan_execution()

    async def wait_for_hvac_away_off(call: ServiceCall) -> None:
        """Observe the away transaction before introducing a newer manual override."""
        async with asyncio.timeout(30):
            for entry in hass.config_entries.async_entries("ha_energy_planner"):
                coordinator = entry.runtime_data
                while True:
                    climate = hass.states.get("climate.fake_daikin")
                    applied = any(
                        item.get("result") == "applied"
                        and str(item.get("action_id", "")).endswith("-hvac-away-off")
                        and item.get("reason") == "hvac_action_applied"
                        and item.get("post_state", {}).get("daikin_climate_entity") == "off"
                        for item in coordinator.store.data.get("execution_audit", [])
                    )
                    if applied and climate is not None and climate.state == "off":
                        break
                    # Existing preconditioning ownership is released before
                    # a later plan can acquire away-off ownership. Complete
                    # that transaction, then request its follow-up plan using
                    # the public API instead of relying on incidental timers.
                    await coordinator.async_wait_for_plan_execution()
                    await coordinator.async_refresh()
                    await asyncio.sleep(0.05)

    async def assert_ev_power_control(call: ServiceCall) -> None:
        """Exercise a real HA number service, feedback, and safe limit restoration."""
        from homeassistant.core import callback
        from homeassistant.helpers.event import async_track_state_change_event

        from custom_components.ha_energy_planner.ev_adapter import EVChargerAdapter
        from custom_components.ha_energy_planner.models import ActionAsset, ActionKind, PlanAction
        from custom_components.ha_energy_planner.storage import PlannerStore

        control_id = "input_boolean.ev_power_smoke_charger"
        limit_id = "number.smoke_ev_limit"
        power_id = "sensor.smoke_ev_power"
        attrs = {"unit_of_measurement": "kW", "min": 1, "max": 6, "step": 1}
        hass.states.async_set(limit_id, 6, attrs)

        @callback
        def report_power(_event=None) -> None:
            draw = hass.states.get(limit_id).state if hass.states.get(control_id).state == "on" else 0
            hass.states.async_set(power_id, draw, {"unit_of_measurement": "kW"})

        async def set_limit(command: ServiceCall) -> None:
            assert command.data["entity_id"] == limit_id
            hass.states.async_set(limit_id, command.data["value"], attrs)
            report_power()

        hass.services.async_register("number", "set_value", set_limit)
        adapter = EVChargerAdapter(hass, {
            "ev_charger_entity": control_id,
            "ev_charging_entity": control_id,
            "ev_power_limit_entity": limit_id, "ev_power_entity": power_id,
        }, power_options={"ev_limit_min": 1, "ev_limit_max": 6}, confirmation_timeout_seconds=2)
        now = dt_util.utcnow()
        action = PlanAction("power-smoke", "power-smoke", now, now+timedelta(minutes=5),
            ActionAsset.EV, ActionKind.EV_SCHEDULE, {"charging_required_now": True,
            "power_limit": {"entity_id": limit_id, "unit": "kW", "value": 3, "physical_power_kw": 3}},
            [], [], 0, 1)
        unsubscribe = async_track_state_change_event(hass, [control_id], report_power)
        try:
            report_power()
            result = await adapter.async_execute(action)
            assert result.applied and hass.states.get(limit_id).state in {"3", "3.0"}
            assert hass.states.get(power_id).state in {"3", "3.0"}

            store = PlannerStore(hass, "smoke_ev_power")
            await store.async_save_ownership({"ev_smart_charging_state": result.pre_state})
            await store.async_flush()
            reloaded = PlannerStore(hass, "smoke_ev_power")
            await reloaded.async_load()
            restored = await adapter.async_restore(reloaded.data["ownership"]["ev_smart_charging_state"])
            assert restored.applied and hass.states.get(limit_id).state in {"6", "6.0"}
            assert hass.states.get(control_id).state == "off"
            assert hass.states.get(power_id).state in {"0", "0.0"}
        finally:
            unsubscribe()
        Path(hass.config.config_dir, ".ev_power_smoke_complete").touch()

    async def assert_export_limit_control(call: ServiceCall) -> None:
        """Exercise public Enphase services, durable ownership and sign transitions in HA."""
        from datetime import datetime
        from unittest.mock import patch
        from homeassistant.helpers import entity_registry as er
        from custom_components.ha_energy_planner.enphase_export_limit import ExportLimitControl, evidence
        from custom_components.ha_energy_planner.export_limit_policy import build_actions, EXPORT_ASSET
        from custom_components.ha_energy_planner.models import DecisionContext, InputHealth, OccupancyState
        from custom_components.ha_energy_planner.storage import PlannerStore
        from custom_components.ha_energy_planner.const import DEFAULT_OPTIONS

        entry = next(iter(hass.config_entries.async_entries("ha_energy_planner")))
        registered = er.async_get(hass).async_get_or_create("select", "enphase_ev",
            "smoke_enphase_export_limit", config_entry=entry, suggested_object_id="smoke_export_limit")
        entity = registered.entity_id
        sensor = er.async_get(hass).async_get_or_create("sensor", "enphase_ev",
            "smoke_enphase_export_limit", config_entry=entry, suggested_object_id="smoke_export_feedback").entity_id
        hass.states.async_set(entity, "enable_limit", {"default_limit_watts": 5000})
        mapping = {"enphase_export_limit_entity": entity, "amber_export_price_entity": "sensor.smoke_export_tariff"}
        store = PlannerStore(hass, "smoke_export_limit")
        calls = []
        slew = 77
        clock = dt_util.utcnow()

        class ExportClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock

        def readback(watts):
            hass.states.async_set(sensor, "disabled" if watts is None else "zero_export" if watts == 0 else "limited",
                {"confirmed_watts": watts, "slew_rate": slew, "pending": False,
                 "last_successful_readback": clock.timestamp(), "request_status": "confirmed"})

        async def command(request: ServiceCall):
            assert request.data["entity_id"] == entity
            calls.append(dict(request.data))
            watts = request.data.get("limit_watts")
            readback(watts)

        hass.services.async_register("enphase_ev", "set_export_limit", command)
        hass.services.async_register("enphase_ev", "disable_export_limit", command)
        readback(3000)
        options = {**DEFAULT_OPTIONS, "enphase_export_limit_control_enabled": True}
        def intent(price):
            now = clock
            start = now.replace(minute=0 if now.minute < 30 else 30, second=0, microsecond=0)
            hass.states.async_set("sensor.smoke_export_tariff", price, {"unit_of_measurement": "c/kWh", "issued_at": now.isoformat(),
                "forecasts": [{"start_time": start.isoformat(), "end_time": (start+timedelta(minutes=30)).isoformat(),
                               "per_kwh": price}]})
            return DecisionContext(now, "export-smoke", [], None, None, OccupancyState.UNKNOWN, InputHealth.UNSAFE,
                                   export_limit=evidence(hass, mapping, options, now))

        # Advance only this isolated controller's clock; production keeps its
        # fixed 300-second ceiling and the full smoke gate need not sleep.
        with patch("custom_components.ha_energy_planner.enphase_export_limit.datetime", ExportClock):
            for price in (-10, 0, 20):
                for action in build_actions(intent(price)):
                    control = ExportLimitControl(hass, store, mapping)
                    if calls:
                        before = len(calls)
                        result = await control.execute(action, clock)
                        assert result[1:] == ("export_limit_change_rate_limited", False)
                        assert len(calls) == before and not control.state.get("pending")
                        clock += timedelta(seconds=300)
                        readback(hass.states.get(sensor).attributes["confirmed_watts"])
                        action = build_actions(intent(price))[0]
                    await control.execute(action, clock)
                assert hass.states.get(sensor).attributes["confirmed_watts"] == (0 if price < 0 else None)
            assert len(calls) == 2  # Positive follows zero without a redundant write.
            await store.async_flush()
            recovered = PlannerStore(hass, "smoke_export_limit")
            await recovered.async_load()
            assert recovered.data["ownership"][EXPORT_ASSET]["baseline"] == {"watts": 3000, "slew_rate": slew}
            control = ExportLimitControl(hass, recovered, mapping)
            result = await control.restore(clock)
            assert result[1:] == ("export_limit_change_rate_limited", False)
            assert len(calls) == 2 and control.state["restoring"]
            assert control.state["baseline"] == {"watts": 3000, "slew_rate": slew}
            clock += timedelta(seconds=300)
            readback(None)
            await control.restore(clock)
            assert hass.states.get(sensor).attributes["confirmed_watts"] == 3000
            assert calls[-1]["slew_rate"] == slew
            assert EXPORT_ASSET not in recovered.data["ownership"]
            Path(hass.config.config_dir, ".export_limit_smoke_complete").touch()

    async def mark_smoke_complete(call: ServiceCall) -> None:
        """Preserve the durable audit checkpoints and let Home Assistant shut down."""
        for entry in hass.config_entries.async_entries("ha_energy_planner"):
            await retain_audit(entry)
        path = Path(hass.config.path(".ha_energy_planner_smoke_audit"))
        await hass.async_add_executor_job(path.write_text, json.dumps(list(audit_timeline.values())), "utf-8")
        Path(hass.config.config_dir, ".ha_energy_planner_smoke_complete").touch()

    async def capture_persistent_notification(call: ServiceCall) -> None:
        """Capture persistent notification calls for smoke validation."""
        notification_id = str(call.data.get("notification_id", ""))
        restore_notification_id = "ha_energy_planner_restore_safe_state_01KW3HATESTENERGYPLANNER000"
        if notification_id:
            current = hass.states.get("input_text.planner_restore_notification_seen")
            if (
                getattr(current, "state", None) == restore_notification_id
                and notification_id != restore_notification_id
            ):
                return
            hass.states.async_set(
                "input_text.planner_restore_notification_seen",
                notification_id,
                {
                    "title": call.data.get("title", ""),
                    "message": call.data.get("message", ""),
                },
            )

    async def ai_advice(call: ServiceCall) -> dict:
        """Return a bounded no-action explanation for smoke validation."""
        return {
            "response": json.dumps(
                {
                    "outcome": "no_action_needed",
                    "summary": "The smoke plan has no material user action.",
                }
            )
        }

    hass.services.async_register(
        DOMAIN,
        "ai_advice",
        ai_advice,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        "ai_task",
        "generate_data",
        ai_advice,
        supports_response=SupportsResponse.ONLY,
    )
    hass.states.async_set("ai_task.smoke_advisor", "ready")
    hass.services.async_register(DOMAIN, "force_ev_calibration_due", force_ev_calibration_due)
    hass.services.async_register(DOMAIN, "seed_due_forecast_snapshot", seed_due_forecast_snapshot)
    hass.services.async_register(DOMAIN, "seed_thermal_model_sample", seed_thermal_model_sample)
    hass.services.async_register(DOMAIN, "seed_enphase_command_rate_limit", seed_enphase_command_rate_limit)
    hass.services.async_register(DOMAIN, "seed_production_evidence", seed_production_evidence)
    hass.services.async_register(DOMAIN, "assert_unsafe_arm_rejected", assert_unsafe_arm_rejected)
    hass.services.async_register(DOMAIN, "wait_for_planner_idle", wait_for_planner_idle)
    hass.services.async_register(DOMAIN, "wait_for_ai_explanation", wait_for_ai_explanation)
    hass.services.async_register(DOMAIN, "verify_ai_schedule_handoff", verify_ai_schedule_handoff)
    hass.services.async_register(DOMAIN, "assert_startup_climate_restored", assert_startup_climate_restored)
    hass.services.async_register(DOMAIN, "wait_for_manual_override_clear", wait_for_manual_override_clear)
    hass.services.async_register(DOMAIN, "wait_for_hvac_away_off", wait_for_hvac_away_off)
    hass.services.async_register(DOMAIN, "mark_smoke_complete", mark_smoke_complete)
    hass.services.async_register(DOMAIN, "assert_ev_power_control", assert_ev_power_control)
    hass.services.async_register(DOMAIN, "assert_export_limit_control", assert_export_limit_control)
    hass.services.async_register("persistent_notification", "create", capture_persistent_notification)
    return True
PY

cat > "$TMP_DIR/custom_components/fake_planner_test/weather.py" <<'PY'
"""Deterministic hourly weather provider for real weather service validation."""
from datetime import timedelta

from homeassistant.components.weather import WeatherEntity, WeatherEntityFeature
from homeassistant.const import UnitOfTemperature
from homeassistant.util import dt as dt_util


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    """Load one real weather entity through Home Assistant's platform lifecycle."""
    async_add_entities([SmokeWeather()])


class SmokeWeather(WeatherEntity):
    """Keep the first tariff peak in a deterministic heating regime."""

    _attr_name = "Smoke weather forecast"
    _attr_unique_id = "smoke_weather_forecast"
    _attr_condition = "sunny"
    # Cold now and at peak, with distinct values to detect forecast substitution.
    _attr_native_temperature = 16.0
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_supported_features = WeatherEntityFeature.FORECAST_HOURLY
    _attr_should_poll = False

    async def async_forecast_hourly(self):
        """Cover the planner horizon with timestamped hourly forecast points."""
        start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        # The takeover assertion needs cold weather throughout the first price
        # peak. A cyclic hourly series changes direction with wall-clock time
        # and can defer takeover for hours despite healthy device feedback.
        return [
            {"datetime": (start + timedelta(hours=index)).isoformat(),
             "native_temperature": 17.0, "condition": "sunny"}
            for index in range(73)
        ]
PY

cat > "$TMP_DIR/configuration.yaml" <<'YAML'
default_config:

fake_planner_test:

input_number:
  import_price:
    name: Import price
    min: -5
    max: 5
    step: 0.001
    initial: 0.25
  export_price:
    name: Export price
    min: -5
    max: 5
    step: 0.001
    initial: 0.08
  pv_forecast:
    name: PV forecast
    min: 0
    max: 20
    step: 0.1
    initial: 2.5
  baseline_load:
    name: Baseline load
    unit_of_measurement: kW
    min: 0
    max: 20
    step: 0.1
    initial: 1.2
  battery_soc:
    name: Battery SOC
    min: 0
    max: 100
    step: 1
    initial: 55
  ev_soc:
    name: EV SOC
    min: 0
    max: 100
    step: 1
    initial: 80
  ev_target_soc:
    name: EV target SOC
    min: 0
    max: 100
    step: 1
    initial: 50
  diagnostics_response_seen:
    name: Diagnostics response seen
    min: 0
    max: 1
    step: 1
    initial: 0
  climate_target_low:
    name: Climate target low
    min: 5
    max: 35
    step: 0.5
    initial: 18
  climate_target_high:
    name: Climate target high
    min: 5
    max: 35
    step: 0.5
    initial: 24
  fake_indoor_temperature:
    name: Fake indoor temperature
    min: 5
    max: 35
    step: 0.5
    initial: 21
  daikin_power:
    name: Daikin power
    min: 0
    max: 10
    step: 0.1
    initial: 1.7

input_boolean:
  ev_power_smoke_charger:
    name: Isolated EV power smoke charger
    initial: false
  climate_manual_override:
    name: Climate manual override
  climate_change_from_scheduler:
    name: Climate change from scheduler
  fake_heater:
    name: Fake heater
  fake_climate_zone:
    name: Fake climate zone
  ev_connected:
    name: EV connected
    initial: true
  ev_charging:
    name: EV charging feedback
    initial: false
  ev_charger:
    name: EV charger
    initial: false

timer:
  climate_scheduler_guard:
    name: Climate scheduler guard
    duration: "00:00:30"

input_datetime:
  ev_ready_by:
    name: EV ready by
    has_date: false
    has_time: true
    initial: "06:00"

input_text:
  planner_current_state_seen:
    name: Planner current state seen
    initial: unknown
  planner_next_actions_seen:
    name: Planner next actions seen
    initial: unknown
  planner_armed_seen:
    name: Planner armed seen
    initial: unknown
  planner_calendar_seen:
    name: Planner calendar seen
    initial: unknown
  planner_automatic_control_seen:
    name: Planner automatic control seen
    initial: unknown
  planner_climate_control_off_seen:
    name: Planner climate control off seen
    initial: unknown
  planner_ev_control_off_seen:
    name: Planner EV control off seen
    initial: unknown
  planner_enphase_control_off_seen:
    name: Planner Enphase control off seen
    initial: unknown
  planner_restore_notification_seen:
    name: Planner restore notification seen
    initial: unknown
  diagnostics_data_token_seen:
    name: Diagnostics data token seen
    initial: unknown
  diagnostics_data_address_seen:
    name: Diagnostics data address seen
    initial: unknown
  diagnostics_option_token_seen:
    name: Diagnostics option token seen
    initial: unknown
  manual_override_release_seen:
    name: Manual override release seen
    initial: unknown

input_select:
  fake_person:
    name: Fake person
    options:
      - home
      - not_home
    initial: home
  enphase_profile:
    name: Enphase profile
    options:
      - AI Optimisation
      - Self-Consumption
      - Full Backup
    initial: AI Optimisation

climate:
  - platform: generic_thermostat
    name: Fake Daikin
    heater: input_boolean.fake_heater
    target_sensor: input_number.fake_indoor_temperature
    min_temp: 5
    max_temp: 35
    target_temp: 21

weather:
  - platform: fake_planner_test

template:
  - sensor:
      - name: Smoke import price forecast
        state: "{{ states('input_number.import_price') }}"
        attributes:
          unitOfMeasurement: "c/kWh"
          confidence: "{{ 0.94 }}"
          detailedForecast: >-
            {% set current = ((states('input_number.import_price') | float) * 100) | round(3) %}
            {% set recurring = [current, -5] | max %}
            {{ ([{'perKwh': current}] + ([{'perKwh': 11}, {'perKwh': 12}, {'perKwh': 13},
               {'perKwh': 14}, {'perKwh': -5}, {'perKwh': 60}, {'perKwh': 61}, {'perKwh': 62},
               {'perKwh': 63}, {'perKwh': 64}, {'perKwh': 65}, {'perKwh': recurring}] * 24))[:288] }}
      - name: Smoke export price forecast
        state: "{{ states('input_number.export_price') }}"
        attributes:
          unitOfMeasurement: "c/kWh"
          confidence: "{{ 0.93 }}"
          detailedForecast: "{{ ([{'perKwh': ((states('input_number.export_price') | float) * 100) | round(3)}, {'perKwh': 9}, {'perKwh': 10}, {'perKwh': 11}, {'perKwh': 12}, {'perKwh': 13}, {'perKwh': 14}, {'perKwh': 15}, {'perKwh': 16}, {'perKwh': 17}, {'perKwh': 18}, {'perKwh': 19}] * 24) }}"
      - name: Smoke PV forecast series
        state: "{{ states('input_number.pv_forecast') }}"
        attributes:
          unitOfMeasurement: "W"
          confidence: "{{ 0.92 }}"
          detailedForecast: "{{ ([{'prediction': {'watts': 2500}}, {'prediction': {'watts': 3000}}, {'prediction': {'watts': 3500}}, {'prediction': {'watts': 4000}}, {'prediction': {'watts': 4500}}, {'prediction': {'watts': 5000}}, {'prediction': {'watts': 4500}}, {'prediction': {'watts': 4000}}, {'prediction': {'watts': 3500}}, {'prediction': {'watts': 3000}}, {'prediction': {'watts': 2500}}, {'prediction': {'watts': 2000}}] * 24) }}"

automation:
  - alias: Fake EV charger start feedback
    id: fake_ev_charger_start_feedback
    mode: restart
    triggers:
      - trigger: state
        entity_id: input_boolean.ev_charger
        to: "on"
    actions:
      - action: input_boolean.turn_on
        data:
          entity_id:
            - input_boolean.ev_charging
  - alias: Fake EV charger stop feedback
    id: fake_ev_charger_stop_feedback
    mode: restart
    triggers:
      - trigger: state
        entity_id: input_boolean.ev_charger
        to: "off"
    actions:
      - action: input_boolean.turn_off
        data:
          entity_id:
            - input_boolean.ev_charging
  - alias: Fake climate conflict
    id: fake_climate_conflict
    mode: single
    triggers:
      - trigger: homeassistant
        event: start
    actions:
      - delay: "00:00:00"
  - alias: HA Energy Planner service smoke
    id: ha_energy_planner_service_smoke
    mode: single
    triggers:
      - trigger: homeassistant
        event: start
    actions:
      - wait_template: >-
          {{ states('binary_sensor.energy_planner_armed') not in ['unknown', 'unavailable']
             and states('binary_sensor.energy_planner_climate_control_active') not in ['unknown', 'unavailable'] }}
        timeout: "00:00:30"
        continue_on_timeout: false
      # Explicit arming must not turn a persisted request into apparent command
      # authority before the current plan and reviewed evidence are healthy.
      - action: fake_planner_test.assert_export_limit_control
      - action: fake_planner_test.assert_ev_power_control
      - action: fake_planner_test.assert_unsafe_arm_rejected
      - condition: state
        entity_id: binary_sensor.energy_planner_armed
        state: "off"
      # Entity platforms can finish after the planner's first refresh. Wait for
      # their actual inputs before replanning instead of relying on a later
      # coordinator timer to recover the deliberately unsafe startup snapshot.
      - wait_template: >-
          {{ is_number(states('sensor.smoke_import_price_forecast'))
             and is_number(states('sensor.smoke_export_price_forecast'))
             and is_number(states('sensor.smoke_pv_forecast_series'))
             and states('weather.smoke_weather_forecast') not in ['unknown', 'unavailable']
             and is_number(state_attr('climate.fake_daikin', 'current_temperature'))
             and states('automation.fake_climate_conflict') in ['on', 'off'] }}
        timeout: "00:01:30"
        continue_on_timeout: false
      - action: ha_energy_planner.replan
      - action: fake_planner_test.wait_for_planner_idle
      # The fixture deliberately seeds legacy HVAC ownership. Being disarmed
      # does not release it; restore only once its input entities are available,
      # then drain before asserting that ownership has actually been released.
      - action: ha_energy_planner.restore_safe_state
        data:
          reason: docker_smoke_startup_restore
      - action: fake_planner_test.wait_for_planner_idle
      - action: fake_planner_test.assert_startup_climate_restored
      - wait_template: >-
          {{ state_attr('sensor.energy_planner_next_actions', 'health') == 'Healthy' }}
        timeout: "00:00:30"
        continue_on_timeout: false
      # Establish the synthetic baseline before arming can acquire HVAC
      # ownership. Re-enabling a conflict automation after takeover would
      # correctly cause the planner to release that ownership.
      - action: input_boolean.turn_on
        data:
          entity_id: input_boolean.climate_change_from_scheduler
      - action: climate.set_hvac_mode
        data:
          entity_id: climate.fake_daikin
          hvac_mode: heat
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_boolean.turn_off
        data:
          entity_id: input_boolean.climate_change_from_scheduler
      - action: automation.turn_on
        data:
          entity_id: automation.fake_climate_conflict
      - action: input_number.set_value
        data:
          entity_id: input_number.fake_indoor_temperature
          value: 21
      - action: input_number.set_value
        data:
          entity_id: input_number.import_price
          value: 0.10
      - action: fake_planner_test.wait_for_planner_idle
      - action: fake_planner_test.seed_thermal_model_sample
      - action: ha_energy_planner.replan
      - action: fake_planner_test.wait_for_planner_idle
      - action: fake_planner_test.seed_production_evidence
      - action: ha_energy_planner.arm_production_control
        data:
          reason: docker_smoke_reviewed_contract
      - action: ha_energy_planner.replan
      # Restore only after the coordinated HVAC action and its ownership
      # snapshot have reached the observable actuator state. A fixed delay can
      # race a serialized startup refresh on slower Docker hosts.
      - wait_template: >-
          {{ is_state('automation.fake_climate_conflict', 'off')
             and is_state('input_boolean.fake_climate_zone', 'on')
             and is_state('binary_sensor.energy_planner_climate_control_active', 'on') }}
        timeout: "00:00:30"
        continue_on_timeout: false
      - action: ha_energy_planner.restore_safe_state
        data:
          reason: docker_smoke_hvac_precondition_restore
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_number.set_value
        data:
          entity_id: input_number.fake_indoor_temperature
          value: 21
      - action: input_boolean.turn_on
        data:
          entity_id: input_boolean.climate_change_from_scheduler
      - action: climate.set_hvac_mode
        data:
          entity_id: climate.fake_daikin
          hvac_mode: heat
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_boolean.turn_off
        data:
          entity_id: input_boolean.climate_change_from_scheduler
      - action: automation.turn_on
        data:
          entity_id: automation.fake_climate_conflict
      - action: input_number.set_value
        data:
          entity_id: input_number.import_price
          value: 0.10
      - action: fake_planner_test.wait_for_planner_idle
      - action: ha_energy_planner.replan
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_boolean.turn_on
        data:
          entity_id: input_boolean.climate_manual_override
      - action: fake_planner_test.wait_for_planner_idle
      - condition: state
        entity_id: binary_sensor.energy_planner_climate_control_active
        state: "off"
      - action: input_text.set_value
        target:
          entity_id: input_text.manual_override_release_seen
        data:
          value: >-
            {{ states('automation.fake_climate_conflict') }}|{{ states('input_boolean.fake_climate_zone') }}
      - action: input_boolean.turn_off
        data:
          entity_id: input_boolean.climate_manual_override
      - action: fake_planner_test.wait_for_manual_override_clear
      - action: input_number.set_value
        data:
          entity_id: input_number.import_price
          value: 0.25
      - action: input_select.select_option
        data:
          entity_id: input_select.fake_person
          option: not_home
      - action: ha_energy_planner.replan
      - action: fake_planner_test.wait_for_planner_idle
      - action: fake_planner_test.wait_for_hvac_away_off
      - action: ha_energy_planner.set_manual_hvac_override
        data:
          duration_minutes: 10
          reason: docker_smoke_manual_override
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_select.select_option
        data:
          entity_id: input_select.fake_person
          option: home
      - action: input_select.select_option
        data:
          entity_id: input_select.enphase_profile
          option: AI Optimisation
      # The home battery is at reserve, so the EV's early grid import is valuable across battery scenarios.
      - action: input_number.set_value
        data:
          entity_id: input_number.battery_soc
          value: 10
      # Keep the vehicle above target until ready-by and the cheap tariff are set.
      - action: ha_energy_planner.set_ev_ready_by
        data:
          ready_by: >-
            {% set deadline = now() + timedelta(hours=3) %}
            {{ (deadline + timedelta(minutes=(deadline.strftime('%H:%M') == '07:00') | int)).strftime('%H:%M') }}
      - action: ha_energy_planner.replan
      - action: fake_planner_test.wait_for_planner_idle
      # Review the updated production contract after changing the ready-by option.
      - action: fake_planner_test.seed_production_evidence
      - action: ha_energy_planner.arm_production_control
        data:
          reason: docker_smoke_ev_ready_by_review
      # Give the idle EV a uniquely cheaper current slot to exercise its automatic start.
      - action: input_number.set_value
        data:
          entity_id: input_number.import_price
          value: -2.00
      - action: input_number.set_value
        data:
          entity_id: input_number.ev_soc
          value: 35
      - action: ha_energy_planner.replan
      - action: fake_planner_test.wait_for_planner_idle
      - wait_template: "{{ is_state('input_boolean.ev_charging', 'on') }}"
        timeout: "00:00:30"
        continue_on_timeout: false
      - action: input_number.set_value
        data:
          entity_id: input_number.import_price
          value: 0.25
      - action: input_number.set_value
        data:
          entity_id: input_number.ev_soc
          value: 80
      - action: input_number.set_value
        data:
          entity_id: input_number.battery_soc
          value: 55
      - action: input_boolean.turn_off
        data:
          entity_id: input_boolean.ev_connected
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_number.set_value
        data:
          entity_id: input_number.ev_soc
          value: 72
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_boolean.turn_on
        data:
          entity_id: input_boolean.ev_connected
      - action: fake_planner_test.wait_for_planner_idle
      - action: fake_planner_test.force_ev_calibration_due
      - action: ha_energy_planner.replan
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_number.set_value
        data:
          entity_id: input_number.pv_forecast
          value: 2.0
      - action: input_number.set_value
        data:
          entity_id: input_number.baseline_load
          value: 2.0
      - action: fake_planner_test.seed_due_forecast_snapshot
      - action: ha_energy_planner.replan
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_number.set_value
        data:
          entity_id: input_number.fake_indoor_temperature
          value: 20.5
      - action: input_number.set_value
        data:
          entity_id: input_number.daikin_power
          value: 1.7
      - action: input_boolean.turn_on
        data:
          entity_id: input_boolean.climate_change_from_scheduler
      - action: climate.set_hvac_mode
        data:
          entity_id: climate.fake_daikin
          hvac_mode: heat
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_boolean.turn_off
        data:
          entity_id: input_boolean.climate_change_from_scheduler
      - action: ha_energy_planner.replan
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_select.select_option
        data:
          entity_id: input_select.enphase_profile
          option: Self-Consumption
      - action: fake_planner_test.wait_for_planner_idle
      - action: ha_energy_planner.restore_safe_state
        data:
          reason: docker_smoke_ev_baseline_reset
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_boolean.turn_off
        data:
          entity_id:
            - input_boolean.ev_charger
            - input_boolean.ev_charging
      - action: ha_energy_planner.resume_control
        data:
          reason: docker_smoke_ev_restore_setup
      - action: fake_planner_test.wait_for_planner_idle
      - action: ha_energy_planner.restore_safe_state
        data:
          reason: docker_smoke_restore
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_number.set_value
        data:
          entity_id: input_number.ev_soc
          value: 80
      - action: input_number.set_value
        data:
          entity_id: input_number.import_price
          value: 0.25
      - action: input_number.set_value
        data:
          entity_id: input_number.export_price
          value: 0.08
      - action: input_select.select_option
        data:
          entity_id: input_select.enphase_profile
          option: Self-Consumption
      - action: ha_energy_planner.replan
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_number.set_value
        data:
          entity_id: input_number.ev_soc
          value: 80
      - action: input_number.set_value
        data:
          entity_id: input_number.import_price
          value: 0.25
      - action: input_number.set_value
        data:
          entity_id: input_number.export_price
          value: 0.60
      - action: ha_energy_planner.replan
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_number.set_value
        data:
          entity_id: input_number.import_price
          value: 0.25
      - action: input_number.set_value
        data:
          entity_id: input_number.export_price
          value: 0.08
      - action: ha_energy_planner.restore_safe_state
        data:
          reason: docker_smoke_final_restore
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_number.set_value
        data:
          entity_id: input_number.import_price
          value: 0.25
      - action: input_number.set_value
        data:
          entity_id: input_number.export_price
          value: 0.60
      - action: ha_energy_planner.replan
      - action: fake_planner_test.wait_for_planner_idle
      - action: ha_energy_planner.restore_safe_state
        data:
          reason: docker_smoke_second_arbitrage_restore
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_number.set_value
        data:
          entity_id: input_number.import_price
          value: 0.25
      - action: input_number.set_value
        data:
          entity_id: input_number.export_price
          value: 0.60
      - action: fake_planner_test.seed_enphase_command_rate_limit
      - action: fake_planner_test.wait_for_planner_idle
      - action: ha_energy_planner.resume_control
        data:
          reason: docker_smoke_command_cooldown
      # Require a profile command while the aged audit keeps the independent
      # external-conflict gate clear, so the command cooldown is tested first.
      - action: input_select.select_option
        data:
          entity_id: input_select.enphase_profile
          option: AI Optimisation
      # Arm against the published plan for the updated profile.
      - action: fake_planner_test.wait_for_planner_idle
      - action: fake_planner_test.seed_production_evidence
      - action: ha_energy_planner.arm_production_control
        data:
          reason: docker_smoke_command_cooldown
      - action: ha_energy_planner.replan
      - action: fake_planner_test.wait_for_planner_idle
      - action: button.press
        data:
          entity_id: button.energy_planner_restore_safe_state
      - action: fake_planner_test.wait_for_planner_idle
      - action: switch.turn_off
        data:
          entity_id: switch.energy_planner_automatic_control
      - action: fake_planner_test.wait_for_planner_idle
      # The cooldown fixture isolated Enphase by disabling the other control
      # areas directly. Re-enable them so the switch-off smoke below exercises
      # every real per-area disable and safe-restoration transition.
      - action: switch.turn_on
        target:
          entity_id:
            - switch.energy_planner_climate_control
            - switch.energy_planner_ev_control
      - action: fake_planner_test.wait_for_planner_idle
      - action: switch.turn_off
        target:
          entity_id:
            - switch.energy_planner_climate_control
            - switch.energy_planner_ev_control
            - switch.energy_planner_enphase_profile_control
      - action: input_text.set_value
        data:
          entity_id: input_text.planner_climate_control_off_seen
          value: "{{ states('switch.energy_planner_climate_control') }}"
      - action: input_text.set_value
        data:
          entity_id: input_text.planner_ev_control_off_seen
          value: "{{ states('switch.energy_planner_ev_control') }}"
      - action: input_text.set_value
        data:
          entity_id: input_text.planner_enphase_control_off_seen
          value: "{{ states('switch.energy_planner_enphase_profile_control') }}"
      - action: switch.turn_on
        target:
          entity_id:
            - switch.energy_planner_climate_control
            - switch.energy_planner_ev_control
            - switch.energy_planner_enphase_profile_control
      - action: ha_energy_planner.resume_control
        data:
          reason: docker_smoke_automatic_control
      - action: ha_energy_planner.replan
      - action: fake_planner_test.wait_for_planner_idle
      - action: fake_planner_test.seed_production_evidence
      - action: switch.turn_on
        data:
          entity_id: switch.energy_planner_automatic_control
      - action: fake_planner_test.wait_for_planner_idle
      - action: button.press
        data:
          entity_id: button.energy_planner_explain
      # A materially changed plan cancels an in-flight explanation.
      - action: fake_planner_test.wait_for_ai_explanation
      - action: ha_energy_planner.replan
      - action: fake_planner_test.wait_for_planner_idle
      - action: input_text.set_value
        data:
          entity_id: input_text.planner_current_state_seen
          value: "{{ states('sensor.energy_planner_current_state') }}"
      - action: input_text.set_value
        data:
          entity_id: input_text.planner_next_actions_seen
          value: "{{ states('sensor.energy_planner_next_actions') }}"
      - action: input_text.set_value
        data:
          entity_id: input_text.planner_armed_seen
          value: "{{ states('binary_sensor.energy_planner_armed') }}"
      - action: input_text.set_value
        data:
          entity_id: input_text.planner_calendar_seen
          value: "{{ states('calendar.energy_planner_plan') }}"
      - action: input_text.set_value
        data:
          entity_id: input_text.planner_automatic_control_seen
          value: "{{ states('switch.energy_planner_automatic_control') }}"
      - action: ha_energy_planner.export_diagnostics
        response_variable: hep_diagnostics
      - action: input_text.set_value
        data:
          entity_id: input_text.diagnostics_data_token_seen
          value: "{{ hep_diagnostics.entry.data.api_token }}"
      - action: input_text.set_value
        data:
          entity_id: input_text.diagnostics_data_address_seen
          value: "{{ hep_diagnostics.entry.data.home_address }}"
      - action: input_text.set_value
        data:
          entity_id: input_text.diagnostics_option_token_seen
          value: "{{ hep_diagnostics.entry.options.access_token }}"
      - action: input_number.set_value
        data:
          entity_id: input_number.diagnostics_response_seen
          value: "{{ 1 if hep_diagnostics.plan is defined else 0 }}"
      - action: fake_planner_test.verify_ai_schedule_handoff
      - action: fake_planner_test.mark_smoke_complete
      - action: homeassistant.stop

logger:
  default: warning
  logs:
    custom_components.ha_energy_planner: debug
YAML

cat > "$TMP_DIR/.storage/core.config_entries" <<'JSON'
{
  "version": 1,
  "minor_version": 5,
  "key": "core.config_entries",
  "data": {
    "entries": [
      {
        "created_at": "2026-06-27T00:00:00+00:00",
        "data": {
          "api_token": "docker-smoke-secret-token",
          "home_address": "1 Secret Smoke Street"
        },
        "disabled_by": null,
        "discovery_keys": {},
        "domain": "ha_energy_planner",
        "entry_id": "01KW3HATESTENERGYPLANNER000",
        "minor_version": 1,
        "modified_at": "2026-06-27T00:00:00+00:00",
        "options": {
          "planning_horizon_hours": 24,
          "planning_interval_minutes": 5,
          "default_ready_by": "07:00",
          "battery_min_soc_percent": 10.0,
          "ev_fallback_target_soc_percent": 80.0,
          "ev_charge_rate_kw": 7.0,
          "ev_soc_per_kwh": 5.0,
          "grid_import_limit_kw": 10.0,
          "grid_export_limit_kw": 10.0,
          "occupied_temperature_tolerance_percent": 10.0,
          "hvac_suppression_min_price_delta": 0.20,
          "hvac_precondition_lead_minutes": 30,
          "hvac_precondition_min_price_delta": 0.20,
          "hvac_min_cycle_minutes": 20,
          "manual_hvac_override_minutes": 120,
          "enphase_profile_min_hold_minutes": 30,
          "planner_enabled": true,
          "dry_run": false,
          "ev_control_enabled": true,
          "climate_control_enabled": true,
          "enphase_control_enabled": true,
          "price_freshness_minutes": 30,
          "forecast_freshness_minutes": 120,
          "material_change_threshold_percent": 5.0,
          "enphase_minimum_savings": 0.25,
          "command_rate_limit_seconds": 0,
          "max_daily_ev_actions": 50,
          "max_daily_climate_actions": 50,
          "max_daily_enphase_actions": 50,
          "priority_weights": "cost,comfort,ev_readiness,battery_reserve,solar_self_consumption,carbon",
          "access_token": "docker-smoke-option-token"
        },
        "pref_disable_new_entities": false,
        "pref_disable_polling": false,
        "source": "user",
        "subentries": [
          {
            "data": {},
            "subentry_id": "haep_system",
            "subentry_type": "system",
            "title": "System",
            "unique_id": null
          },
          {
            "data": {
              "amber_import_price_entity": "sensor.smoke_import_price_forecast",
              "amber_export_price_entity": "sensor.smoke_export_price_forecast",
              "pv_forecast_entity": "sensor.smoke_pv_forecast_series",
              "household_load_entity": "input_number.baseline_load",
              "pv_observed_entity": "input_number.pv_forecast",
              "battery_soc_entity": "input_number.battery_soc"
            },
            "subentry_id": "haep_energy",
            "subentry_type": "energy",
            "title": "Energy",
            "unique_id": null
          },
          {
            "data": {
              "person_entities": "input_select.fake_person"
            },
            "subentry_id": "haep_presence",
            "subentry_type": "presence",
            "title": "Presence",
            "unique_id": null
          },
          {
            "data": {
              "daikin_climate_entity": "climate.fake_daikin",
              "daikin_power_entity": "input_number.daikin_power",
              "climate_automation_entities": "automation.fake_climate_conflict",
              "climate_zone_entities": ["input_boolean.fake_climate_zone"],
              "climate_change_from_scheduler_entity": "input_boolean.climate_change_from_scheduler",
              "climate_scheduler_guard_timer_entity": "timer.climate_scheduler_guard",
              "climate_manual_override_entity": "input_boolean.climate_manual_override",
              "climate_target_low_entity": "input_number.climate_target_low",
              "climate_target_high_entity": "input_number.climate_target_high",
              "weather_entity": "weather.smoke_weather_forecast"
            },
            "subentry_id": "haep_climate",
            "subentry_type": "climate",
            "title": "Climate",
            "unique_id": null
          },
          {
            "data": {
              "enphase_profile_entity": "input_select.enphase_profile",
              "enphase_profile_control_service": "input_select.select_option",
              "enphase_ai_profile": "AI Optimisation",
              "enphase_self_consumption_profile": "Self-Consumption",
              "enphase_full_backup_profile": "Full Backup"
            },
            "subentry_id": "haep_enphase",
            "subentry_type": "enphase",
            "title": "Enphase",
            "unique_id": null
          },
          {
            "data": {
              "ai_task_entity": "ai_task.smoke_advisor"
            },
            "subentry_id": "haep_ai",
            "subentry_type": "ai",
            "title": "AI",
            "unique_id": null
          },
          {
            "data": {
              "ev_soc_entity": "input_number.ev_soc",
              "ev_charging_entity": "input_boolean.ev_charging",
              "ev_connected_entity": "input_boolean.ev_connected",
              "ev_smart_charging_target_soc_entity": "input_number.ev_target_soc",
              "ev_charger_entity": "input_boolean.ev_charger",
              "ev_charger_start_entity": "button.retired_start",
              "ev_charger_stop_entity": "button.retired_stop"
            },
            "subentry_id": "haep_ev",
            "subentry_type": "ev",
            "title": "EV",
            "unique_id": null
          }
        ],
        "title": "HA Energy Planner",
        "unique_id": "ha_energy_planner",
        "version": 2
      }
    ]
  }
}
JSON

cat > "$TMP_DIR/.storage/ha_energy_planner_state" <<'JSON'
{
  "version": 1,
  "minor_version": 1,
  "key": "ha_energy_planner_state",
  "data": {
    "ownership": {
      "climate_automations": {
        "automation.fake_climate_conflict": "on"
      }
    },
    "production": {
      "armed": false,
      "armed_at": "2026-06-27T00:00:00+00:00",
      "armed_reason": "docker_smoke",
      "acknowledged_at": "2026-06-27T00:00:00+00:00",
      "dry_run_ready_cycles": 0
    }
  }
}
JSON

python3 - "$TMP_DIR" <<'PY'
from datetime import UTC, datetime
import json
from pathlib import Path
import sys

path = Path(sys.argv[1]) / ".storage" / "ha_energy_planner_state"
payload = json.loads(path.read_text())
trained_at = datetime.now(UTC).isoformat()
expected = [1.2] * 96
upper = [1.5] * 96
payload["data"]["built_in_load_forecast"] = {
    "model_version": 3,
    "contract_version": 4,
    "status": "ready",
    "quality_ready": True,
    "quality_failures": [],
    "source_entity_id": "input_number.baseline_load",
    "trained_at": trained_at,
    "last_attempt_at": trained_at,
    "last_attempt_source_entity_id": "input_number.baseline_load",
    "last_attempt_timezone": "UTC",
    "timezone": "UTC",
    "safety_gates_bypassed": False,
    "history_started_on": "2026-06-01",
    "history_ended_on": "2026-06-27",
    "history_days": 26,
    "training_days": 26,
    "complete_days": 26,
    "fully_observed_days": 26,
    "minimum_training_day_coverage": 0.8,
    "history_coverage": 1.0,
    "validation": {
        "origin_count": 2,
        "sample_count": 192,
        "mae_kw": 0.1,
        "rmse_kw": 0.12,
        "persistence_mae_kw": 0.2,
        "positive_residual_p90_kw": 0.2,
        "calibration_buffer_kw": 0.3,
        "upper_coverage": 0.95,
    },
    "cleaning": {"ev_intervals_excluded": True, "hvac_power_subtracted": True},
    "profiles": {
        "weekday": {"expected": expected, "upper": upper},
        "weekend": {"expected": expected, "upper": upper},
    },
}
path.write_text(json.dumps(payload, indent=2) + "\n")
PY

# The fake thermostat represents an installed device with an off/21 C baseline.
# A realistic restore record avoids the unrelated generic-thermostat first-boot
# warning; ownership restoration assertions below still exercise planner state.
python3 - "$TMP_DIR/.storage/core.restore_state" <<'PY'
from datetime import UTC, datetime
import json
from pathlib import Path
import sys

at = datetime.now(UTC).isoformat()
Path(sys.argv[1]).write_text(json.dumps({
    "version": 1,
    "minor_version": 1,
    "key": "core.restore_state",
    "data": [{
        "state": {
            "entity_id": "climate.fake_daikin", "state": "off",
            "attributes": {"temperature": 21.0, "preset_mode": "none"},
            "last_changed": at, "last_updated": at,
        },
        "extra_data": None,
        "last_seen": at,
    }],
}) + "\n")
PY

report_smoke_failure() {
  cat "$LOG_FILE"
  python3 - "$TMP_DIR" <<'PY'
import json
from pathlib import Path
import sys

path = Path(sys.argv[1]) / ".storage" / "trace.saved_traces"
if path.exists():
    for record in json.loads(path.read_text()).get("data", {}).get("automation.ha_energy_planner_service_smoke", []):
        trace = record.get("extended_dict", {})
        step = trace.get("last_step")
        events = trace.get("trace", {}).get(step, [])
        result = events[-1].get("result", {}) if events else {}
        print("Smoke automation trace:", json.dumps({
            "last_step": step,
            "execution": trace.get("script_execution"),
            "wait": result.get("wait"),
            "condition_result": result.get("result"),
        }))
PY
}

set +e
docker run --rm \
  -v "$TMP_DIR:/config" \
  --entrypoint timeout \
  "$HA_IMAGE" \
  240s python3 -m homeassistant --config /config >"$LOG_FILE" 2>&1
STATUS=$?
set -e

if [[ "$STATUS" != "0" ]]; then
  report_smoke_failure
  if [[ "$STATUS" == "124" ]]; then
    echo "Home Assistant smoke automation did not finish within 240 seconds" >&2
  fi
  exit "$STATUS"
fi

if [[ ! -f "$TMP_DIR/.ha_energy_planner_smoke_complete" ]]; then
  report_smoke_failure
  echo "Home Assistant stopped before the smoke automation completed" >&2
  exit 1
fi

if ! grep -q "Finished fetching ha_energy_planner data.*success: True" "$LOG_FILE"; then
  cat "$LOG_FILE"
  echo "ha_energy_planner did not complete an initial coordinator refresh" >&2
  exit 1
fi

if grep -E "(ERROR|CRITICAL).*ha_energy_planner|custom_components\\.ha_energy_planner.*(Traceback|Exception)" "$LOG_FILE"; then
  cat "$LOG_FILE"
  exit 1
fi

python3 - <<'PY' "$TMP_DIR"
from __future__ import annotations

import json
import sys
from pathlib import Path

config_dir = Path(sys.argv[1])
storage = config_dir / ".storage"


def load_storage(name: str) -> dict:
    path = storage / name
    if not path.exists():
        raise SystemExit(f"Missing expected Home Assistant storage file: {name}")
    return json.loads(path.read_text(encoding="utf-8"))


entity_registry = load_storage("core.entity_registry")
entities = {
    entry["entity_id"]
    for entry in entity_registry["data"]["entities"]
    if entry.get("platform") == "ha_energy_planner"
}
expected_entities = {
    "sensor.energy_planner_mode",
    "sensor.energy_planner_current_state",
    "sensor.energy_planner_next_actions",
    "binary_sensor.energy_planner_armed",
    "binary_sensor.energy_planner_climate_control_active",
    "calendar.energy_planner_plan",
    "switch.energy_planner_automatic_control",
    "switch.energy_planner_climate_control",
    "switch.energy_planner_ev_control",
    "switch.energy_planner_enphase_profile_control",
    "button.energy_planner_explain",
    "button.energy_planner_restore_safe_state",
}
missing = expected_entities - entities
if missing:
    raise SystemExit(f"Missing HA Energy Planner entities: {sorted(missing)}")
retired_entities = {
    "button.energy_planner_start_charging",
    "button.energy_planner_stop_charging",
    "number.energy_planner_target_soc",
    "switch.energy_planner_ev_connected_helper",
    "switch.energy_planner_opportunistic_charging",
    "number.energy_planner_opportunistic_charging_price_threshold",
}
unexpected_retired = retired_entities & entities
if unexpected_retired:
    raise SystemExit(f"Retired HA Energy Planner entities still exist: {sorted(unexpected_retired)}")

device_registry = load_storage("core.device_registry")
device_identifiers = {
    tuple(identifier)
    for entry in device_registry["data"]["devices"]
    for identifier in entry.get("identifiers", [])
    if identifier and identifier[0] == "ha_energy_planner"
}
expected_device_identifiers = {
    ("ha_energy_planner", "01KW3HATESTENERGYPLANNER000"),
}
if device_identifiers != expected_device_identifiers:
    raise SystemExit(
        "Energy Planner did not expose exactly one device: "
        f"expected={sorted(expected_device_identifiers)} actual={sorted(device_identifiers)}"
    )

config_entries = load_storage("core.config_entries")["data"]["entries"]
planner_entry = next(entry for entry in config_entries if entry.get("domain") == "ha_energy_planner")
if planner_entry.get("subentries"):
    raise SystemExit(f"Legacy Add device subentries were not removed: {planner_entry['subentries']}")
if planner_entry.get("data", {}).get("ai_task_entity") != "ai_task.smoke_advisor":
    raise SystemExit("Legacy subentry mappings were not migrated into central settings")

planner_store = load_storage("ha_energy_planner_state_01KW3HATESTENERGYPLANNER000")
store_data = planner_store["data"]
active_plan = store_data.get("active_plan")
if not active_plan or active_plan.get("horizon_hours") != 24 or active_plan.get("interval_minutes") != 5:
    raise SystemExit("Planner Store did not persist a valid active 24h/5m plan")
if active_plan.get("mode") not in {"DISABLED", "DRY_RUN", "ACTIVE_HEALTHY", "ACTIVE_DEGRADED"}:
    raise SystemExit(f"Unexpected persisted planner mode: {active_plan.get('mode')}")
if active_plan.get("mode") not in {"ACTIVE_HEALTHY", "ACTIVE_DEGRADED"}:
    raise SystemExit(f"Automatic control did not produce an active plan: {active_plan.get('mode')}")
if "discovery" not in store_data:
    raise SystemExit("Planner Store did not persist discovery data")
ai_discovery = store_data.get("discovery", {}).get("ai", {})
if not ai_discovery.get("supported") or ai_discovery.get("details", {}).get("service") != "ai_task.generate_data":
    raise SystemExit(f"Planner discovery did not record the local AI task service as supported: {ai_discovery}")
ai_recommendations = store_data.get("ai_recommendations", [])
if not any(
    recommendation.get("status") == "accepted"
    and recommendation.get("service_called") == "ai_task.generate_data"
    and recommendation.get("ai_task_entity") == "ai_task.smoke_advisor"
    and recommendation.get("accepted", {}).get("outcome") == "no_action_needed"
    and recommendation.get("accepted", {}).get("summary") == "The smoke plan has no material user action."
    for recommendation in ai_recommendations
):
    raise SystemExit(f"Planner Store did not persist accepted AI explanation: {ai_recommendations}")
snapshots = store_data.get("forecast_snapshots", [])
if not snapshots:
    raise SystemExit("Planner Store did not persist forecast snapshots")
latest_snapshot = snapshots[-1]
if not any(
    (snapshot.get("ai") or {}).get("status") == "accepted"
    and (snapshot.get("ai") or {}).get("accepted_fields") == ["outcome", "summary"]
    and (snapshot.get("ai") or {}).get("service_called") == "ai_task.generate_data"
    and (snapshot.get("ai") or {}).get("ai_task_entity") == "ai_task.smoke_advisor"
    for snapshot in snapshots
):
    raise SystemExit("Forecast snapshots did not persist bounded AI explanation metadata")
snapshot_actions = [
    action
    for snapshot in snapshots
    for action in snapshot.get("actions", [])
    if isinstance(action, dict)
]
if not any(
    str(action.get("action_id", "")).endswith("-ev-native-smart-charge")
    and action.get("kind") == "ev_schedule"
    and action.get("desired_state", {}).get("ready_by")
    and action.get("desired_state", {}).get("target_soc_percent", 0) >= 50
    and action.get("desired_state", {}).get("required_charge_percent", 0) > 0
    and action.get("desired_state", {}).get("allocated_slots")
    for action in snapshot_actions
):
    raise SystemExit(
        "Forecast snapshots did not persist an active EV schedule action with ready-by metadata: "
        f"{snapshot_actions}"
    )
if not any(
    str(action.get("action_id", "")).endswith("-ev-native-smart-charge")
    and action.get("kind") == "ev_schedule"
    and any(
        isinstance(slot, dict) and float(slot.get("import_price", 0.0)) < 0
        for slot in action.get("desired_state", {}).get("allocated_slots", [])
    )
    for action in snapshot_actions
):
    raise SystemExit("Forecast snapshots did not persist an active EV schedule allocated to a negative import-price slot")
if not latest_snapshot.get("forecast_training_slots"):
    raise SystemExit("Forecast snapshot did not include compact forecast training slots")
forecast_training_slots = latest_snapshot.get("forecast_training_slots", [])
pv_training = [slot.get("pv_forecast_kw") for slot in forecast_training_slots[:4]]
if pv_training != [2.5, 3.0, 3.5, 4.0]:
    raise SystemExit(f"Forecast snapshot did not use HA template PV forecast attributes: {pv_training}")
if not any(
    [slot.get("baseline_load_forecast_kw") for slot in snapshot.get("forecast_training_slots", [])[:4]]
    == [1.2, 1.2, 1.2, 1.2]
    for snapshot in snapshots
):
    raise SystemExit("Forecast snapshots did not use the built-in Recorder load model")
if not any(
    len(snapshot.get("preview", [])) >= 4
    and [slot.get("import_price") for slot in snapshot["preview"][:4]][1:] == [0.11, 0.12, 0.13]
    and [slot.get("export_price") for slot in snapshot["preview"][:4]][1:] == [0.09, 0.10, 0.11]
    for snapshot in snapshots
):
    raise SystemExit("Forecast preview did not use HA template Amber price forecast attributes")
weather_preview = [slot.get("outdoor_temperature_forecast_c") for slot in latest_snapshot.get("preview", [])[:4]]
if weather_preview != [17.0] * 4:
    raise SystemExit(f"Forecast preview did not use the hourly Weather service forecast: {weather_preview}")
if "forecast_calibration" not in latest_snapshot:
    raise SystemExit("Forecast snapshot did not include calibration metadata")
load_forecast = latest_snapshot.get("built_in_load_forecast", {})
if load_forecast.get("status") not in {"ready", "degraded"} or load_forecast.get("source") != "built_in_recorder_history":
    raise SystemExit(f"Forecast snapshot did not include healthy built-in load evidence: {load_forecast}")
if "thermal_model" not in latest_snapshot:
    raise SystemExit("Forecast snapshot did not include thermal model metadata")
ev_calibration = latest_snapshot.get("ev_charge_calibration", {})
if ev_calibration.get("update_reason") not in {
    "ev_charge_calibration_recent",
    "ev_charge_calibration_insufficient_history",
    "ev_charge_calibration_insufficient_history_retained",
    "ev_charge_calibration_ready",
} and not str(ev_calibration.get("update_reason", "")).startswith("ev_charge_calibration_unavailable:"):
    raise SystemExit(f"Unexpected EV calibration metadata: {ev_calibration}")
stored_ev_calibration = store_data.get("ev_charge_calibration", {})
if stored_ev_calibration.get("status") not in {"ready", "insufficient_history"}:
    raise SystemExit(f"Recorder EV calibration was not persisted: {stored_ev_calibration}")
if "forecast_calibration" not in store_data:
    raise SystemExit("Planner Store did not initialize forecast calibration state")
forecast_calibration = store_data.get("forecast_calibration", {})
calibration = forecast_calibration.get("pv_forecast_kw", {})
if calibration.get("model_version") != 4 or calibration.get("sample_count", 0) < 1:
    raise SystemExit(f"Forecast calibration did not store PV samples: {forecast_calibration}")
if not any(sample.get("forecast") == 1.0 and sample.get("actual") == 2.0 for sample in calibration.get("samples", [])):
    raise SystemExit(f"Forecast calibration did not consume the aligned PV smoke sample: {calibration}")
if "baseline_load_forecast_kw" in forecast_calibration:
    raise SystemExit(f"Obsolete external load calibration was retained: {forecast_calibration}")
stored_load_forecast = store_data.get("built_in_load_forecast", {})
if stored_load_forecast.get("source_entity_id") != "input_number.baseline_load":
    raise SystemExit(f"Planner Store did not retain the built-in load model: {stored_load_forecast}")
if stored_load_forecast.get("last_training_status") != "learning":
    raise SystemExit(
        "Real Recorder load training did not complete through the expected learning state: "
        f"{stored_load_forecast}"
    )
training_failures = stored_load_forecast.get("last_training_quality_failures", [])
if any(failure in training_failures for failure in {"recorder_unavailable", "training_error"}):
    raise SystemExit(f"Real Recorder load training failed unexpectedly: {stored_load_forecast}")
if "thermal_model" not in store_data:
    raise SystemExit("Planner Store did not initialize thermal model state")
thermal_model = store_data.get("thermal_model", {})
if thermal_model.get("model_version") != 3 or not thermal_model.get("learning_enabled"):
    raise SystemExit(f"Temperature learning was not enabled in HA: {thermal_model}")
head_model = thermal_model.get("sources", {}).get("head", {})
heating = head_model.get("buckets", {}).get("heat", {})
if heating.get("count", 0) < 1 or not 1.0 <= heating.get("rate_c_per_hour", 0) <= 1.3:
    raise SystemExit(f"The real coordinator did not learn the seeded heating interval: {thermal_model}")
if thermal_model.get("active_hvac_load_kw", {}).get("sample_count", 0) != 0:
    raise SystemExit(f"Synthetic power must not establish measured electrical-load readiness: {thermal_model}")
overrides = store_data.get("overrides", [])
if not any(item.get("reason") == "docker_smoke_manual_override" for item in overrides):
    raise SystemExit("set_manual_hvac_override service did not persist the smoke override")
audit_path = config_dir / ".ha_energy_planner_smoke_audit"
outcomes = json.loads(audit_path.read_text(encoding="utf-8"))
restore_outcomes = [
    item
    for item in outcomes
    if item.get("action_id") == "restore_safe_state" and "docker_smoke_restore" in item.get("reason", "")
]
if not restore_outcomes:
    raise SystemExit("restore_safe_state service did not persist the smoke outcome")
if not any(
    "hvac_control_released" in item.get("reason", "")
    and item.get("post_state", {}).get("automation.fake_climate_conflict") == "on"
    for item in outcomes
):
    raise SystemExit("HVAC safety release did not restore the mapped climate automation state")
if not any(
    (
        "enphase_profile_applied" in item.get("reason", "")
        or "already_in_desired_profile" in item.get("reason", "")
    )
    and item.get("post_state", {}).get("enphase_profile_entity") == "AI Optimisation"
    for item in restore_outcomes
):
    raise SystemExit("restore_safe_state did not leave the mapped Enphase profile at AI Optimisation")
if store_data.get("ownership"):
    raise SystemExit(f"restore_safe_state did not clear planner ownership: {store_data.get('ownership')}")
if not any(
    item.get("result") == "applied"
    and str(item.get("action_id", "")).endswith("-hvac-preconditioning")
    and item.get("reason") == "hvac_action_applied"
    and item.get("desired_state", {}).get("phase") == "preconditioning"
    and item.get("desired_state", {}).get("hvac_mode") == "heat"
    and item.get("desired_state", {}).get("target_temperature") == 24.0
    and item.get("post_state", {}).get("daikin_climate_entity") == "heat"
    and item.get("post_state", {}).get("automation.fake_climate_conflict") == "off"
    and item.get("post_state", {}).get("input_boolean.fake_climate_zone") == "on"
    for item in outcomes
):
    raise SystemExit(
        "Heating lifecycle takeover did not control climate, automation, and zone state: "
        f"{[item for item in outcomes if item.get('asset') == 'daikin']}"
    )
precondition_restore_index = next(
    (
        index
        for index, item in enumerate(outcomes)
        if item.get("action_id") == "restore_safe_state"
        and "docker_smoke_hvac_precondition_restore" in item.get("reason", "")
    ),
    None,
)
if precondition_restore_index is None:
    raise SystemExit("Heating lifecycle restore service did not persist an outcome")
heating_takeover_indices = [
    index
    for index, item in enumerate(outcomes)
    if item.get("result") == "applied"
    and str(item.get("action_id", "")).endswith("-hvac-preconditioning")
    and item.get("desired_state", {}).get("hvac_mode") == "heat"
    and item.get("desired_state", {}).get("target_temperature") == 24.0
    and item.get("post_state", {}).get("automation.fake_climate_conflict") == "off"
    and item.get("post_state", {}).get("input_boolean.fake_climate_zone") == "on"
]
precondition_restore = outcomes[precondition_restore_index]
if not (
    "hvac_control_released" in precondition_restore.get("reason", "")
    and precondition_restore.get("post_state", {}).get("automation.fake_climate_conflict") == "on"
    and precondition_restore.get("post_state", {}).get("input_boolean.fake_climate_zone") == "off"
):
    raise SystemExit(
        "Heating lifecycle restore did not restore the mapped automation and zone: "
        f"{precondition_restore}"
    )
if not any(index > precondition_restore_index for index in heating_takeover_indices):
    raise SystemExit("Second heating lifecycle takeover did not reacquire automation and zone ownership")
if not any(
    item.get("result") == "applied"
    and str(item.get("action_id", "")).endswith("-hvac-away-off")
    and item.get("reason") == "hvac_action_applied"
    and item.get("post_state", {}).get("daikin_climate_entity") == "off"
    for item in outcomes
):
    raise SystemExit("Active-mode HVAC away-off action was not applied in the smoke run")
if not any(
    item.get("result") == "applied"
    and str(item.get("action_id", "")).endswith("-ev-native-smart-charge")
    and item.get("reason") == "ev_charging_confirmed"
    and isinstance(item.get("ev_start_dispatched_at"), str)
    and item.get("desired_state", {}).get("start_comparison", {}).get("decision") == "start_now"
    and item["desired_state"]["start_comparison"].get("reason") == "ev_start_clear_saving"
    and (item["desired_state"]["start_comparison"].get("start_now_saving_min") or 0) > 0
    for item in outcomes
):
    raise SystemExit("Automatic EV start with a clear saving over waiting was not confirmed in the smoke run")
ready_by = planner_entry.get("options", {}).get("default_ready_by")
if not isinstance(ready_by, str) or ready_by == "07:00":
    raise SystemExit("The updated EV ready-by time was not persisted")
if not any(
    item.get("result") == "applied"
    and str(item.get("action_id", "")).endswith("-ev-native-smart-charge")
    and item.get("desired_state", {}).get("ready_by") == ready_by
    for item in outcomes
):
    if not any(
        item.get("result") == "rejected"
        and str(item.get("action_id", "")).endswith("-ev-native-smart-charge")
        and item.get("reason") == "external_ev_charging_conflict"
        for item in outcomes
    ):
        raise SystemExit(
            "set_ev_ready_by service did not produce a follow-up EV schedule or safe conflict rejection"
        )
enphase_arbitrage_outcomes = [
    item
    for item in outcomes
    if str(item.get("action_id", "")).endswith("-enphase-arbitrage-profile")
]
if enphase_arbitrage_outcomes and not any(
    item.get("result") == "applied"
    and item.get("reason") == "enphase_profile_applied"
    and item.get("post_state", {}).get("enphase_profile_entity") == "Full Backup"
    for item in enphase_arbitrage_outcomes
) and not any(
    item.get("result") == "rejected"
    and item.get("reason") in {"external_enphase_profile_conflict", "device_command_rate_limited"}
    for item in enphase_arbitrage_outcomes
):
    raise SystemExit(
        "Active-mode Enphase arbitrage was neither applied nor safely blocked by conflict/cooldown"
    )
if not any(
    item.get("result") == "rejected"
    and item.get("reason") == "device_command_rate_limited"
    for item in enphase_arbitrage_outcomes
):
    raise SystemExit(
        "Seeded Enphase command cooldown did not reject the arbitrage profile"
    )
final_restore_outcomes = [
    item
    for item in outcomes
    if item.get("action_id") == "restore_safe_state" and "docker_smoke_final_restore" in item.get("reason", "")
]
if not final_restore_outcomes:
    raise SystemExit("Final restore_safe_state service did not persist the smoke outcome")
second_arbitrage_restore_outcomes = [
    item
    for item in outcomes
    if item.get("action_id") == "restore_safe_state"
    and "docker_smoke_second_arbitrage_restore" in item.get("reason", "")
]
if not second_arbitrage_restore_outcomes:
    raise SystemExit("Second Enphase restore_safe_state service did not persist the smoke outcome")
if not any(
    item.get("action_id") == "restore_safe_state"
    and "button_pressed" in item.get("reason", "")
    for item in outcomes
):
    raise SystemExit("Restore-safe-state button entity did not persist a button_pressed restore outcome")

restore_state = load_storage("core.restore_state")


def restored_entity_state(entity_id: str) -> str | None:
    return next(
        (
            item.get("state", {}).get("state")
            for item in restore_state["data"]
            if item.get("state", {}).get("entity_id") == entity_id
        ),
        None,
    )


expected_helper_states = {
    "input_text.planner_armed_seen": "on",
    "input_text.planner_automatic_control_seen": "on",
    "input_text.planner_climate_control_off_seen": "off",
    "input_text.planner_ev_control_off_seen": "off",
    "input_text.planner_enphase_control_off_seen": "off",
    "input_text.diagnostics_data_token_seen": "**REDACTED**",
    "input_text.diagnostics_data_address_seen": "**REDACTED**",
    "input_text.diagnostics_option_token_seen": "**REDACTED**",
    "input_text.manual_override_release_seen": "on|off",
}
for entity_id, expected_state in expected_helper_states.items():
    actual_state = restored_entity_state(entity_id)
    if actual_state != expected_state:
        raise SystemExit(
            f"Unexpected captured HA Energy Planner entity state for {entity_id}: "
            f"{actual_state!r} != {expected_state!r}"
        )
restore_notification_state = restored_entity_state("input_text.planner_restore_notification_seen")
if restore_notification_state == "ha_energy_planner_restore_safe_state_01KW3HATESTENERGYPLANNER000":
    raise SystemExit("A successful safe-state restore unexpectedly created a persistent notification")
for entity_id in (
    "input_text.planner_current_state_seen",
    "input_text.planner_next_actions_seen",
    "input_text.planner_calendar_seen",
):
    captured_state = restored_entity_state(entity_id)
    if captured_state in {None, "unknown", "unavailable"}:
        raise SystemExit(f"Consolidated status entity was unavailable: {entity_id}={captured_state!r}")
next_actions_state = restored_entity_state("input_text.planner_next_actions_seen") or ""
if not all(asset in next_actions_state for asset in ("Climate:", "EV:", "Enphase:")):
    raise SystemExit(f"Next actions did not summarize every controlled area: {next_actions_state!r}")
diagnostics_response_state = next(
    (
        item.get("state", {}).get("state")
        for item in restore_state["data"]
        if item.get("state", {}).get("entity_id") == "input_number.diagnostics_response_seen"
    ),
    None,
)
if diagnostics_response_state != "1.0":
    raise SystemExit("export_diagnostics service response was not observed by the smoke automation")

print("HA Energy Planner entity/service storage assertions passed")
PY

if [[ ! -f "$TMP_DIR/.ev_power_smoke_complete" ]]; then
  echo "EV number-control smoke did not complete" >&2
  exit 1
fi

if [[ ! -f "$TMP_DIR/.export_limit_smoke_complete" ]]; then
  echo "Enphase Export Limit smoke did not complete" >&2
  exit 1
fi

SMOKE_ASSERTIONS_PASSED=1
