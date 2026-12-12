"""Pure HVAC ownership transitions around the adapter transaction.

Executor owns serialization and durability; this component owns baseline merging
and user-supersession rules without reaching into Home Assistant or storage.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .climate_inputs import finite, instant
from .const import HVAC_PENDING_AUTOMATION_OFF
from .daikin_memory import zone_baseline
from .hvac_adapter import HVACCommandResult

_HVAC_MAIN_STATE_OWNERSHIP_KEY = "main_state"

HVAC_LIFECYCLE_FIELDS = (
    "zone_intent",
    "economic_policy_version",
    "lifecycle_id",
    "configuration_identity",
    "arrival",
    "phase",
    "phase_transition_reason",
    "period_start",
    "period_end",
    "precondition_end",
    "baseline_price",
    "precondition_min_price_delta",
    "suppression_min_price_delta",
    "mode",
    "precondition_target",
    "coast_target",
    "projected_precondition_end_temperature",
    "released_until",
)


def has_hvac_ownership(ownership: Any) -> bool:
    """Retain the automation guard until all current or legacy HVAC ownership is released."""
    if not isinstance(ownership, dict):
        return True
    return any(ownership.get(key) for key in (
        "hvac_control", "climate_automations", "planner_takeover_started_at", "planner_hvac_action_expires_at",
    ))


def copy_pending_confirmation(control: dict[str, Any], current: Any) -> None:
    """Keep the latest uncertainty, never an ownership snapshot's stale intent."""
    record = current.get("command_confirmation") if isinstance(current, dict) else None
    control.pop("command_confirmation", None)
    if isinstance(current, dict) and current.get("restore_closed_targets"):
        control["restore_closed_targets"] = dict(current["restore_closed_targets"])
    if isinstance(record, dict):
        control["command_confirmation"] = deepcopy(record)


def pending_hvac_confirmation(
    record: Any, cycle: dict[str, Any], head: str | None,
) -> dict[str, Any] | None:
    """Read saved command uncertainty unless the cycle already proves it settled."""
    if not isinstance(record, dict):
        return None
    if (head and record.get("context_id") and record.get("entity_id") == cycle.get("entity_id") == head
            and cycle.get("confirmed_context_id") == record["context_id"]
            and not isinstance(cycle.get("pending"), dict)):
        return None
    return record


def discard_superseded_confirmation(
    control: dict[str, Any], head: str | None, zones: set[str],
) -> bool:
    """Remove pending feedback for a head or zone that the user superseded."""
    record = control.get("command_confirmation")
    if not isinstance(record, dict):
        return False
    entity = record.get("entity_id")
    if (head is not None and entity == head) or entity in zones:
        control.pop("command_confirmation")
        return True
    return False


def copy_off_start_recovery(control: dict[str, Any], current: Any) -> None:
    """Never erase a durably started recovery when an outer exception retains ownership."""
    saved = control.get("main_state")
    latest = current.get("main_state") if isinstance(current, dict) else None
    if (isinstance(saved, dict) and isinstance(latest, dict) and saved.get("off_start_memory")
            and not saved.get("off_start_restore_attempted")
            and saved["off_start_memory"] == latest.get("off_start_memory")
            and latest.get("off_start_restore_attempted")):
        control["main_state"] = {**saved, "off_start_restore_attempted": True,
                                 **{key: latest[key] for key in ("zone_recovery_blocker",) if key in latest}}


def _zone_intent_pause_times(
    desired: dict[str, Any], previous: dict[str, Any], confirmed_at: datetime | None = None,
) -> dict[str, Any]:
    """Retain confirmed pauses through queued intent saves and completions."""
    from .zone_control import PAUSE_MINUTES
    intent = deepcopy(desired)
    for entity, row in intent.get("zones", {}).items():
        if row.get("status") != "paused":
            continue
        previous_pause = instant(previous.get("zones", {}).get(entity, {}).get("paused_at"))
        paused_at = (previous_pause if previous.get("power", {}).get(entity) == "off"
                     and previous_pause is not None else confirmed_at)
        if paused_at is not None:
            row["paused_at"] = paused_at.isoformat()
            row["restart_not_before"] = (paused_at + timedelta(minutes=PAUSE_MINUTES)).isoformat()
    return intent


def _save_paused_targets(control: dict[str, Any], paused: dict[str, Any]) -> None:
    if paused:
        control["paused_targets"] = paused
    else:
        control.pop("paused_targets", None)


@dataclass(slots=True)
class HVACOwnershipTransaction:
    """A baseline snapshot and timestamp for one acquisition attempt."""

    previous: dict[str, Any]
    now: datetime

    @property
    def had_ownership(self) -> bool:
        return bool(
            self.previous.get("hvac_control")
            or self.previous.get("climate_automations")
            or self.previous.get("planner_takeover_started_at")
            or self.previous.get("planner_hvac_action_expires_at")
        )

    def _can_add_zone_baseline(self, entity_id: str, state: Any) -> bool:
        """Allow a later opening only against native memory saved before the takeover."""
        previous_control = self.previous.get("hvac_control", {})
        source = previous_control.get("running_zone_source", {})
        if entity_id in source.get("idle", {}):
            return bool(state == zone_baseline(source["running_mode"], source["idle"][entity_id]))
        return not (
            entity_id.startswith("climate.") and previous_control.get("main_state")
            and entity_id not in previous_control.get("zone_states", {})
        )

    def _merge_zone_baselines(
        self, control: dict[str, Any], captured: dict[str, Any], superseded: set[str],
    ) -> None:
        saved = {key: value for key, value in control.get("zone_states", {}).items() if key not in superseded}
        for entity, state in captured.items():
            if entity not in superseded and self._can_add_zone_baseline(entity, state):
                saved.setdefault(entity, state)
        control["zone_states"] = saved

    def prepare(
        self,
        desired: dict[str, Any],
        automation_snapshot: dict[str, str],
        zone_snapshot: dict[str, Any],
        main_snapshot: dict[str, Any],
    ) -> dict[str, Any]:
        """Build the provisional snapshot that must be flushed before commanding."""
        provisional_ownership_data = deepcopy(self.previous)
        provisional_automation_states = dict(provisional_ownership_data.get("climate_automations", {}))
        for entity_id, state in automation_snapshot.items():
            provisional_automation_states.setdefault(entity_id, state)
        provisional_ownership_data["climate_automations"] = provisional_automation_states
        provisional_hvac_control = dict(provisional_ownership_data.get("hvac_control", {}))
        self._merge_zone_baselines(provisional_hvac_control, zone_snapshot, set())
        # Keep the last active target separately from the lifecycle rollback
        # target. An Off display cannot establish the expected value on resume.
        paused = dict(provisional_hvac_control.get("paused_targets", {}))
        for switch, zone in desired.get("zone_intent", {}).get("pairs", {}).items():
            if desired.get("zone_power", {}).get(switch) == "off" and zone_snapshot.get(switch) == "on":
                paused[zone] = finite(zone_snapshot.get(zone, {}).get("target_temperature"))
        _save_paused_targets(provisional_hvac_control, paused)
        provisional_hvac_control.pop("main_state_committed", None)
        if source := main_snapshot.get("running_zone_source"):
            provisional_hvac_control.setdefault("running_zone_source", deepcopy(source))
        if main_snapshot.get("off_start_memory"):
            provisional_hvac_control.setdefault(
                "off_start_control_data", deepcopy(main_snapshot["off_start_memory"]["control_data"]))
            provisional_hvac_control.setdefault("off_start_identity", {
                key: main_snapshot["off_start_memory"][key] for key in ("entry_id", "controller_fingerprint")})
            provisional_hvac_control["attempt_snapshot"] = {
                "main_state": deepcopy(main_snapshot), "zone_states": deepcopy(zone_snapshot),
            }
        if main_snapshot:
            provisional_hvac_control.setdefault(_HVAC_MAIN_STATE_OWNERSHIP_KEY, main_snapshot)
        for key in HVAC_LIFECYCLE_FIELDS:
            if desired.get(key) is not None:
                provisional_hvac_control[key] = desired[key]
        if desired.get("zone_intent"):
            provisional_hvac_control["zone_intent"] = _zone_intent_pause_times(
                desired["zone_intent"], self.previous.get("hvac_control", {}).get("zone_intent", {}),
            )
        if provisional_hvac_control.get("phase") is None:
            provisional_hvac_control["phase"] = "away_off" if desired.get("hvac_mode") == "off" else "direct_control"
        provisional_hvac_control.setdefault("started_at", self.now)
        provisional_ownership_data["hvac_control"] = provisional_hvac_control
        provisional_ownership_data.setdefault("planner_takeover_started_at", self.now)
        provisional_ownership_data["planner_hvac_action_expires_at"] = self.now + timedelta(minutes=2)
        return provisional_ownership_data

    def complete(
        self,
        hvac_result: HVACCommandResult,
        current: dict[str, Any],
        desired: dict[str, Any],
        *,
        main_state_superseded: bool,
        superseded_zone_entity_ids: set[str],
        confirmed_at: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Reconcile confirmed success/rollback without undoing manual changes."""
        if not hvac_result.applied:
            if hvac_result.rollback_succeeded is True:
                rollback_ownership = deepcopy(self.previous)
                if isinstance(
                    rollback_ownership.get("hvac_control"),
                    dict,
                ) and (main_state_superseded or superseded_zone_entity_ids):
                    rollback_hvac_control = dict(rollback_ownership["hvac_control"])
                    if main_state_superseded:
                        rollback_hvac_control.pop(
                            _HVAC_MAIN_STATE_OWNERSHIP_KEY,
                            None,
                        )
                        rollback_hvac_control.pop("main_state_committed", None)
                    rollback_zone_states = dict(rollback_hvac_control.get("zone_states", {}))
                    for entity_id in superseded_zone_entity_ids:
                        rollback_zone_states.pop(entity_id, None)
                    rollback_hvac_control["zone_states"] = rollback_zone_states
                    rollback_ownership["hvac_control"] = rollback_hvac_control
                if isinstance(rollback_ownership.get("hvac_control"), dict):
                    copy_pending_confirmation(rollback_ownership["hvac_control"], current.get("hvac_control"))
                return rollback_ownership
            if hvac_result.rollback_succeeded is False:
                ownership_data = deepcopy(self.previous)
                saved_states = dict(ownership_data.get("climate_automations", {})) if self.had_ownership else {}
                for entity_id, state in hvac_result.saved_automation_states.items():
                    saved_states.setdefault(entity_id, state)
                if saved_states:
                    ownership_data["climate_automations"] = saved_states
                hvac_control = dict(ownership_data.get("hvac_control", {})) if self.had_ownership else {}
                if source := current.get("hvac_control", {}).get("running_zone_source"):
                    hvac_control["running_zone_source"] = deepcopy(source)
                if current.get("hvac_control", {}).get("off_start_control_data"):
                    hvac_control.setdefault("off_start_control_data", deepcopy(
                        current["hvac_control"]["off_start_control_data"]))
                    hvac_control.setdefault("off_start_identity", deepcopy(
                        current["hvac_control"]["off_start_identity"]))
                if main_state_superseded:
                    hvac_control.pop(_HVAC_MAIN_STATE_OWNERSHIP_KEY, None)
                self._merge_zone_baselines(hvac_control, hvac_result.saved_zone_states, superseded_zone_entity_ids)
                # A closure can succeed before feedback is lost. Retain the
                # pre-close observation independently of the original baseline.
                paused = current.get("hvac_control", {}).get("paused_targets", {})
                _save_paused_targets(hvac_control, {
                    zone: value for zone, value in paused.items() if zone in hvac_control["zone_states"]
                })
                unresolved_main_state = dict(hvac_result.saved_main_state)
                if unresolved_main_state and not main_state_superseded:
                    hvac_control.setdefault(
                        _HVAC_MAIN_STATE_OWNERSHIP_KEY,
                        unresolved_main_state,
                    )
                    original_main_state = hvac_control[_HVAC_MAIN_STATE_OWNERSHIP_KEY]
                    baseline_keys = (
                        "hvac_mode",
                        "target_temperature",
                        "target_temp_low",
                        "target_temp_high",
                        "rollback_active_hvac_mode",
                        "rollback_hvac_mode_changed",
                        "off_start_memory",
                    )
                    if all(original_main_state.get(key) == unresolved_main_state.get(key) for key in baseline_keys):
                        hvac_control[_HVAC_MAIN_STATE_OWNERSHIP_KEY] = {
                            **original_main_state,
                            **{
                                key: unresolved_main_state[key]
                                for key in ("zone_recovery_attempted", "recovery_version", "zone_recovery_blocker",
                                            "off_start_restore_attempted")
                                if key in unresolved_main_state
                            },
                        }
                hvac_control.pop("main_state_committed", None)
                if current.get("hvac_control", {}).get("attempt_snapshot"):
                    hvac_control["attempt_snapshot"] = deepcopy(current["hvac_control"]["attempt_snapshot"])
                hvac_control["required_evidence_lost"] = "hvac_acquisition_rollback_failed"
                copy_pending_confirmation(hvac_control, current.get("hvac_control"))
                pending_off = current.get("hvac_control", {}).get(HVAC_PENDING_AUTOMATION_OFF)
                if isinstance(pending_off, str) and saved_states.get(pending_off) == "on":
                    hvac_control[HVAC_PENDING_AUTOMATION_OFF] = pending_off
                ownership_data["hvac_control"] = hvac_control
                return ownership_data
        if hvac_result.applied:
            ownership_data = dict(current)
            saved_automations = dict(ownership_data.get("climate_automations", {}))
            for entity_id, state in hvac_result.saved_automation_states.items():
                saved_automations.setdefault(entity_id, state)
            ownership_data["climate_automations"] = saved_automations
            hvac_control = dict(ownership_data.get("hvac_control", {}))
            hvac_control.pop("attempt_snapshot", None)
            if desired.get("phase") == "preconditioning":
                hvac_control["preconditioning_confirmed"] = True
                if (not hvac_control.get("preconditioning_started_at")
                        or self.previous.get("hvac_control", {}).get("lifecycle_id") != desired.get("lifecycle_id")):
                    hvac_control["preconditioning_started_at"] = self.now
            zone_intent = hvac_result.confirmed_zone_intent or desired.get("zone_intent")
            if (zone_intent and zone_intent.get("power")
                    != self.previous.get("hvac_control", {}).get("zone_intent", {}).get("power")):
                hvac_control["zone_transition_at"] = confirmed_at or self.now
            self._merge_zone_baselines(hvac_control, hvac_result.saved_zone_states, superseded_zone_entity_ids)
            # Successful acquisition still owns the original thermostat baseline.
            # Mark it as lifecycle ownership, distinct from failed recovery.
            if main_state_superseded:
                hvac_control.pop(_HVAC_MAIN_STATE_OWNERSHIP_KEY, None)
                hvac_control.pop("main_state_committed", None)
            if hvac_control.get(_HVAC_MAIN_STATE_OWNERSHIP_KEY):
                hvac_control["main_state_committed"] = True
            # prepare() has already copied the requested phase into current.
            # Compare with the pre-command baseline to detect a real transition.
            if (desired.get("phase") is not None
                    and desired["phase"] != self.previous.get("hvac_control", {}).get("phase")):
                hvac_control["phase_started_at"] = self.now
            hvac_control.setdefault("phase_started_at", self.now)
            for key in HVAC_LIFECYCLE_FIELDS:
                if desired.get(key) is not None:
                    hvac_control[key] = desired[key]
            if zone_intent:
                # A crash before a requested opening must retain the last
                # active target. Retire it only after confirmed activation.
                paused = dict(hvac_control.get("paused_targets", {}))
                for switch, zone in zone_intent.get("pairs", {}).items():
                    if zone_intent.get("power", {}).get(switch) == "on":
                        paused.pop(zone, None)
                _save_paused_targets(hvac_control, paused)
                # The durable request starts recovery, but the off dwell starts
                # at confirmed completion, never before a slow closure settles.
                hvac_control["zone_intent"] = _zone_intent_pause_times(
                    zone_intent, self.previous.get("hvac_control", {}).get("zone_intent", {}),
                    confirmed_at or self.now,
                )
            if (
                desired.get("phase") in {"pre_peak_coast", "peak_coast"}
                and desired.get("phase_transition_reason") == "target_reached"
                and self.previous.get("hvac_control", {}).get("phase") == "preconditioning"
            ):
                hvac_control["precondition_end"] = confirmed_at or self.now
                hvac_control["phase_started_at"] = confirmed_at or self.now
            if desired.get("weather_safe_intent") is not None:
                hvac_control["weather_safe_intent"] = deepcopy(desired["weather_safe_intent"])
            elif desired.get("weather_continuation"):
                from .weather_control import INTENT_KEYS
                safe = dict(hvac_control.get("weather_safe_intent", {}))
                safe.update({key: deepcopy(desired.get(key)) for key in INTENT_KEYS})
                hvac_control["weather_safe_intent"] = safe
            hvac_control.setdefault("started_at", self.now)
            ownership_data["hvac_control"] = hvac_control
            ownership_data.pop("hvac_release_hold_until", None)
            ownership_data.setdefault("planner_takeover_started_at", self.now)
            ownership_data["planner_hvac_action_expires_at"] = (confirmed_at or self.now) + timedelta(minutes=2)
            return ownership_data
        return None
