"""HA boundary for the local weekly battery schedule manager."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from homeassistant.core import callback
from homeassistant.exceptions import ServiceNotFound, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from . import battery_discharge
from . import battery_schedule_adapter as actions
from .adapter_helpers import async_call_device_service
from .battery_observation import _delivery, _floor, readiness, settle
from .battery_policy import POWER as POWER
from .battery_policy import SWITCH, strategies
from .battery_schedules import (
    KEY,
    Record,
    blocker,
    ceil_minute,
    fields,
    inventory,
    same_target,
    strategy,
    transition,
    window,
)
from .const import (
    CONF_BATTERY_MAX_CHARGE_KW,
    CONF_BATTERY_MAX_DISCHARGE_KW,
    CONF_BATTERY_SOC,
    CONF_COMMAND_RATE_LIMIT_SECONDS,
    CONF_ENPHASE_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_ENTITY,
    CONF_ENPHASE_PROFILE,
    DOMAIN,
)
from .enphase_adapter import EnphaseProfileAdapter
from .enphase_export_limit import companion_coordinator
from .models import InputHealth, PlannerMode
from .preflight import evaluate_preflight
from .safety import control_pause_reason

POLL = 15


class ProfileNotSent(ServiceValidationError):
    """The profile adapter rejected the request before dispatch."""


class PendingReadback(ValueError):
    """The companion has acknowledged the write but has no final inventory yet."""


def journal(owner: Any) -> Record:
    data: Record = getattr(getattr(owner, "store", None), "data", {}).get(KEY, {})
    return data


def _site(owner: Any) -> tuple[str, Record]:
    """Bind by registry identity. A missing family must never look empty."""
    hass, data = owner.hass, owner.entry_data
    registry = er.async_get(hass)
    targets = [registry.async_get(data[k]) for k in (CONF_BATTERY_SOC, CONF_ENPHASE_PROFILE,
               CONF_ENPHASE_EXPORT_LIMIT_ENTITY) if data.get(k)]
    entry = getattr(registry.async_get(data[CONF_BATTERY_SOC]), "config_entry_id", None)
    if not entry or any(t is None or t.platform != "enphase_ev" or t.config_entry_id != entry for t in targets):
        raise ValueError("Mixed Enphase sites")
    states: Record = {}
    for entity in er.async_entries_for_config_entry(registry, entry):
        key = entity.translation_key
        if entity.platform != "enphase_ev" or entity.disabled_by or not key:
            continue
        if key in states:
            states[key] = None
        else:
            states[key] = hass.states.get(entity.entity_id)
    return entry, states


async def discover(owner: Any, now: datetime) -> tuple[Record, Record]:
    """Use a fresh, site-bound action response, independent of optional schedule sensors."""
    hass = owner.hass
    entry, _ = _site(owner)
    if not hass.services.has_service("enphase_ev", "refresh_battery_schedules"):
        raise ValueError("Schedule refresh action unavailable")
    report = await actions.refresh(hass, entry, now)
    bound, states = _site(owner)
    coord = companion_coordinator(hass, {"config_entry_id": entry})
    if (entry != bound or not coord.site_id or coord.battery_schedule_read_failed
            or coord.battery_settings_read_failed or coord.battery_write_access_confirmed is not True):
        raise ValueError("Battery access unavailable")
    master = states["charge_from_grid"]
    profile = hass.states.get(owner.entry_data[CONF_ENPHASE_PROFILE])
    if master.state not in ("off", "on") or profile.state in ("unknown", "unavailable"):
        raise ValueError("Unknown switch state")
    if report["any_schedule_pending"] is not False:
        raise PendingReadback("Schedule changes pending or unknown")
    settings = {"profile": profile.state, "grid": master.state == "on"}
    rows: list[Record] = []
    state = journal(owner)
    tracked = state.get("pending", {}).get("operation") or state.get("operation", {})
    for kind, family in report["families"].items():
        switch = states.get(SWITCH[kind])
        if switch and (switch.attributes.get("schedule_pending") or switch.attributes.get("write_pending")):
            raise PendingReadback("Schedule switch pending")
        enabled = family["enabled"]
        settings[kind] = False if enabled is None and not family["count"] else enabled
        for row in family["schedules"]:
            if row.get("ownership") is not None and not actions.owned(row, tracked.get("external_id", "")):
                row = {**row, "read_only": True}
            rows.append(row)
    live = inventory(f"{entry}/{coord.site_id}", hass.config.time_zone, rows, settings)
    return live, {"entry": entry, "coord": coord, "states": states,
                  "at": datetime.fromisoformat(report["refreshed_at"]),
                  "rows": {r["schedule_id"]: r for r in rows}}


def _verify_identity(state: Record, device: Record) -> None:
    """Never adopt a matching time window as proof of authorship."""
    pending = state.get("pending", {})
    rows = device["rows"]
    if pending.get("service") == "add_schedule":
        added = rows.keys() - state["expected"].keys()
        sid = next(iter(added), None)
        if sid and (len(added) != 1 or not actions.owned(rows[sid], pending.get("external_id", ""))
                    or pending.get("created_id") not in (None, sid)):
            raise ValueError("Unverified schedule creation")
    elif (sid := state.get("owned")) and sid in rows:
        # A verified external edit is marked read-only by discover. Let
        # transition suspend the family and preserve the new user intent.
        proof = rows[sid].get("ownership") or {}
        modified = proof.get("externally_modified") is True and rows[sid].get("read_only") is True
        if not modified and not actions.owned(rows[sid], state["operation"].get("external_id", "")):
            raise ValueError("Schedule ownership changed")


def _capabilities(owner: Any, live: Record, device: Record, info: Record, locked: bool) -> Record:
    original = journal(owner).get("original", live)
    reasons = dict(info["blockers"])
    for kind in SWITCH:
        if kind not in info["schedule_ready"]:
            reasons.setdefault(kind, "Operation disabled or unauthorised")
        elif problem := blocker(original, kind):
            reasons[kind] = problem
        elif any(
            live["settings"][k] and (not device["states"].get(key)
                                     or not locked and device["states"][key].attributes.get("read_only"))
            for k, key in SWITCH.items()
        ):
            reasons[kind] = "Cannot suspend an enabled schedule"
    return {"schedule_inventory_verified": True, "profile_transition_required": locked,
            "existing_disabled_schedules": sum(not original["settings"][r["schedule_type"]] or not r["enabled"]
                                               for r in original["records"].values()),
            "schedule_management": {k: strategy(original, k) for k in SWITCH},
            "telemetry_verification": info["verification"], "execution_blockers": reasons}


async def observe(owner: Any, context: Any) -> None:
    """Only plain decision inputs cross the worker boundary."""
    evidence = context.battery_export_evidence
    caps: Record = {"schedule_inventory_verified": False}
    owner._battery_capabilities = caps
    evidence.pop("schedule_inventory", None)
    evidence.pop("incumbent", None)
    evidence.pop("schedule_ready", None)
    evidence.pop("earliest_schedule", None)
    evidence.pop("schedule_blocker", None)
    try:
        # Reserve is read-only and remains relevant without write capability.
        _, states = _site(owner)
        evidence["reserve"] = _floor(states, context.created_at)
        if not strategies(owner.options, execute=True):
            return
        live, device = await discover(owner, dt_util.utcnow())
        _verify_identity(journal(owner), device)
        change_profile = live["settings"]["profile"] != context.enphase_self_consumption_profile
        caps["schedule_inventory_verified"] = True
        info = readiness(owner, device, dt_util.utcnow(), profile_locked=change_profile)
        caps.update(_capabilities(owner, live, device, info, change_profile))
        reasons = caps["execution_blockers"]
        evidence["reserve"] = info["reserve"]
        areas = evaluate_preflight(owner.hass, owner, require_export_write_gate=True).authorized_areas
        for k in info["schedule_ready"]:
            if ("enphase_export_limit" if k == "dtg" else "enphase") not in areas:
                reasons[k] = "Preflight permission required"
            elif k not in reasons and owner.effective_control and not change_profile:
                # A refusal must remove just this family before the joint
                # optimiser prices any dependent legs or household savings.
                try:
                    await actions.validate(owner.hass, device["entry"], {k})
                except Exception:
                    reasons[k] = "Enphase did not confirm schedule eligibility"
        failed = journal(owner).get("last_outcome", {})
        if failed.get("status") == "failed" and datetime.fromisoformat(failed["end"]) > context.created_at:
            # Reprice the remaining opportunity without the failed operation.
            reasons[failed["operation"]] = "Failed operation still in its original window"
        info["schedule_ready"] = [k for k in info["schedule_ready"] if k not in reasons]
        if not owner.effective_control:
            evidence["schedule_blocker"] = "Review mode cannot execute battery schedules."
        elif not info["schedule_ready"]:
            evidence["schedule_blocker"] = " ".join(dict.fromkeys(
                reasons[k] for k in sorted(strategies(owner.options, execute=True))
            ))
        elif (not owner.forced_areas and not owner.pending_areas
              and not owner.overrides and not owner._export_reconcile_pending
              and not battery_discharge.unresolved(owner)
              and not any(journal(owner).get(key) for key in ("manual", "rollback", "reason", "delivery_failed"))
              and
              (live["settings"]["profile"] == context.enphase_self_consumption_profile
               or ("enphase" in areas and owner.options.get(CONF_ENPHASE_CONTROL_ENABLED) is True))):
            original = journal(owner).get("original", live)
            evidence["schedule_inventory"] = {"settings": original["settings"],
                                              "records": dict(enumerate(original["records"].values()))}
            evidence["schedule_ready"] = info["schedule_ready"]
            evidence["schedule_zone"] = live["zone"]
            state = journal(owner)
            if operation := state.get("pending", {}).get("operation") or state.get("operation"):
                evidence["incumbent"] = {k: v for k, v in operation.items() if k != "external_id"}
                if "observed_power_kw" in state:
                    evidence["incumbent"]["observed_power_kw"] = state["observed_power_kw"]
            else:
                # Include command propagation and round up before pricing the first trade.
                mutations = int(change_profile) + sum(live["settings"][k] for k in SWITCH)
                mutations += int(any(strategy(live, k) == "temporary_override" for k in info["schedule_ready"]))
                wait = max(owner.options[CONF_COMMAND_RATE_LIMIT_SECONDS], POLL) + POLL
                earliest = context.created_at + timedelta(seconds=info["activation_seconds"] + 5 + mutations * wait)
                evidence["earliest_schedule"] = ceil_minute(earliest)
        else:
            evidence["schedule_blocker"] = "Review, manual override or profile permission required."
    except Exception as err:
        if strategies(owner.options, execute=True):
            detail = str(err) if isinstance(err, ValueError) and type(err).__module__ == "builtins" else ""
            evidence["schedule_blocker"] = "Verify Enphase schedule inventory, ratings and protections."
            if detail in ("Schedule refresh action unavailable", "Battery access unavailable",
                          "Grid services commitment or unknown event status",
                          "Grid, storm or backup protection", "Configured battery rating exceeds reported maximum"):
                evidence["schedule_blocker"] += " " + detail
    finally:
        for k, name in SWITCH.items():
            caps[name.removesuffix("_schedule") + "_available"] = k in evidence.get("schedule_ready", [])
        caps["blocker"] = evidence.get("schedule_blocker")


def _issue(owner: Any, reason: str | None) -> None:
    key = f"battery_schedule_{owner.entry.entry_id}"
    if reason:
        state = journal(owner)
        operation = state.get("operation") or state.get("pending", {}).get("operation")
        if operation:
            reason += f" ({operation['schedule_type'].upper()} {operation['start']} – {operation['end']})"
        ir.async_create_issue(owner.hass, DOMAIN, key, is_fixable=False, is_persistent=True,
                              severity=ir.IssueSeverity.ERROR, translation_key="battery_schedule_recovery",
                              translation_placeholders={"reason": reason})
    else:
        ir.async_delete_issue(owner.hass, DOMAIN, key)


def _wake(owner: Any, seconds: float) -> None:
    if getattr(owner, "_battery_wake", None):
        owner._battery_wake()
    if owner._tearing_down:
        return

    @callback
    def due(_: Any) -> None:
        owner._battery_wake = None
        owner._schedule_debounced_refresh("battery_schedule", debounce_seconds=0, force=True)

    owner._battery_wake = async_call_later(owner.hass, max(1, seconds), due)


async def _apply(owner: Any, device: Record, command: Record) -> None:
    service = command["service"]
    if service == "profile":
        adapter = EnphaseProfileAdapter(owner.hass, owner.entry_data)
        result = await adapter.async_restore_profile(command["value"])
        if not result.applied:
            if not result.command_sent:
                raise ProfileNotSent("Profile request rejected")
            raise ValueError("Profile not confirmed")
    elif service == "add_schedule":
        response = await actions.create(owner.hass, device["entry"], command)
        direct = response["ownership_verified"] and response["id_source"] in ("api_response", "existing")
        pending = {**command, "created_id": response["schedule_id"] if direct else None}
        await owner.store.async_save_schedule({**journal(owner), "pending": pending})
    elif service == "grid" or service in SWITCH:
        key = SWITCH.get(service, "charge_from_grid")
        await async_call_device_service(owner.hass, "switch", "turn_on" if command["value"] else "turn_off",
                                        {"entity_id": device["states"][key].entity_id})
    else:
        payload: Record = {"config_entry_id": device["entry"]}
        if service != "delete_schedule":
            payload.update(fields(command))
        payload.update(schedule_id=command["schedule_id"], confirm=True)
        await async_call_device_service(owner.hass, "enphase_ev", service, payload)


def _authorised(owner: Any, kinds: set[str], change_profile: bool) -> bool:
    areas = evaluate_preflight(owner.hass, owner, require_export_write_gate="dtg" in kinds).authorized_areas
    return bool(owner.effective_control and kinds <= strategies(owner.options, execute=True)
                and ("enphase" in areas or kinds == {"dtg"})
                and ("dtg" not in kinds or "enphase_export_limit" in areas)
                and (not change_profile or
                     ("enphase" in areas and owner.options.get(CONF_ENPHASE_CONTROL_ENABLED) is True)))


async def run(owner: Any, plan: Any = None, current: Any = None, *, release: bool = False,
              resume: bool = False) -> None:
    """Serialize with household commands. Recheck the plan after the durable write."""
    saved = journal(owner)
    if "retained" in saved:
        _issue(owner, saved["reason"])
        return
    advice = getattr(plan, "decision_audit", {}).get("battery_export", {})
    if not saved and (release or not advice or advice.get("execution_blocker") != ""):
        return
    now = dt_util.utcnow()
    try:
        live, device = await discover(owner, now)
        now = dt_util.utcnow()
        if saved.get("pending") and device["at"] <= datetime.fromisoformat(saved["sent"]):
            raise PendingReadback
        _verify_identity(saved, device)
        desired = None
        allowed = strategies(owner.options, execute=True)
        # Temporary preflight loss withdraws trades without clearing manual
        # suspension. Only an operator release ends schedule management.
        release = release or not allowed or not owner.automatic_control_requested
        self_profile = getattr(getattr(owner, "_last_decision_context", None),
                               "enphase_self_consumption_profile", None)
        safe = (not release and owner.effective_control and not saved.get("rollback") and current and current()
                and not owner.forced_areas and not owner.pending_areas
                and not owner.overrides and owner.last_update_success and not battery_discharge.unresolved(owner)
                and plan.mode == PlannerMode.ACTIVE_HEALTHY and plan.health == InputHealth.HEALTHY
                and not control_pause_reason(owner.store.data.get("control_pause"), now, asset="enphase")
                and not advice.get("execution_blocker")
                and self_profile and not owner._export_reconcile_pending)
        op = saved.get("operation")
        info: Record = {}
        kinds: set[str] = set()
        if safe and (advice.get("windows") or op or saved.get("verification")):
            try:
                locked = live["settings"]["profile"] != self_profile
                info = readiness(owner, device, now, profile_locked=locked)
                reasons = _capabilities(owner, live, device, info, locked)["execution_blockers"]
                info["schedule_ready"] = [k for k in info["schedule_ready"] if k not in reasons]
            except (ValueError, KeyError, TypeError, AttributeError):
                safe = False
        if (safe and op and not saved.get("pending") and
                (not saved.get("borrowed") or live["settings"][op["schedule_type"]])):
            saved = _delivery(saved, info, now)
            if saved.get("delivery_failed"):
                safe = False
                _issue(owner, "Battery operation could not be verified")
        if saved.get("verification"):
            saved = settle(saved, info or {"readings": {}}, now)
            if saved["last_outcome"]["status"] == "failed":
                _issue(owner, "Final battery delivery could not be verified")
        if safe and advice.get("windows") and not saved.get("verification") and not saved.get("awaiting_direction"):
            row = advice["windows"][0]
            kind = row["operation"]
            kinds = {w["operation"] for w in advice["windows"]}
            if (_authorised(owner, kinds, locked) and kinds <= set(info["schedule_ready"])
                    and abs(info["soc"] - advice["current_soc_percent"]) <= 0.5
                    and (kind != "dtg" or row["target_soc_percent"] >= info["reserve"])):
                start = datetime.fromisoformat(row["start"])
                if start > now + timedelta(minutes=5) and not saved:
                    _wake(owner, (start - now).total_seconds() - 300)
                    return
                op = saved.get("pending", {}).get("operation") or op
                delay = 0 if op else info["activation_seconds"]
                desired = window(row, now, live["zone"], delay, advice["net_benefit"])
                if (op and advice.get("incumbent_gain", 0) > 0 and same_target(op, row) and start <= ceil_minute(now)
                        and datetime.fromisoformat(op["start"]) <= now < datetime.fromisoformat(op["end"])):
                    desired = dict(op, gain=advice["net_benefit"])
                if desired and not op and start < now + timedelta(seconds=delay):
                    # The plan priced a longer window. Replan before starting.
                    desired = None
                if desired:
                    rating = CONF_BATTERY_MAX_CHARGE_KW if kind == "cfg" else CONF_BATTERY_MAX_DISCHARGE_KW
                    desired.update(expected_full_kw=owner.options[rating], initial_soc=info["soc"],
                                   expected_kw=row["expected_direction_kw"],
                                   demand_kw=row["expected_household_net_kw"])
                    desired["incumbent_gain"] = advice.get("incumbent_gain", 0.)
        if desired and (blocker(saved.get("original", live), kind, desired) or (locked and op)):
            desired = None
        if desired and not locked and not op:
            await actions.validate(owner.hass, device["entry"], kinds)
        state, command = transition(saved, live, desired, now, release=release, resume=resume,
                                    cooldown=owner.options[CONF_COMMAND_RATE_LIMIT_SECONDS],
                                    self_profile=self_profile or "")
        if not state and not saved:
            return
        if command and command["service"] == "add_schedule":
            command["external_id"] = command["operation"]["external_id"] = uuid4().hex
        if state != journal(owner):
            await owner.store.async_save_schedule(state)
        if command:
            try:
                latest, device = await discover(owner, dt_util.utcnow())
                _verify_identity(saved, device)
                dispatch_at = dt_util.utcnow()
                service = command["service"]
                cleanup = (release or state.get("rollback") or command.get("restore")
                           or service == "delete_schedule" or state.get("withdrawing"))
                next_op = command.get("operation") or (state.get("operation") if service in SWITCH else None)
                late_start = (not cleanup and next_op and datetime.fromisoformat(next_op["start"])
                              < dispatch_at + timedelta(seconds=info["activation_seconds"]))
                if latest != live or late_start or not cleanup and not (
                    current and current() and _authorised(owner, kinds, service == "profile")
                    and not owner.forced_areas and not owner.pending_areas and not owner.overrides
                    and not control_pause_reason(owner.store.data.get("control_pause"), dispatch_at, asset="enphase")
                ):
                    await owner.store.async_save_schedule(saved)
                    return
                if not cleanup:
                    fresh = readiness(owner, device, dispatch_at, profile_locked=service == "profile")
                    blocked = _capabilities(owner, latest, device, fresh, service == "profile")["execution_blockers"]
                    if (kinds.intersection(blocked) or abs(fresh["soc"] - info["soc"]) > .5
                            or fresh["reserve"] != info["reserve"]):
                        await owner.store.async_save_schedule(saved)
                        return
            except Exception:
                # No service was called. Discard only the unsent intent and
                # reconcile any earlier command against the next readback.
                await owner.store.async_save_schedule(saved)
                raise
            try:
                await _apply(owner, device, command)
            except (ServiceNotFound, ProfileNotSent):
                # Missing services cannot have run. A validation exception can
                # follow a successful row write and must retain the intent.
                state.pop("pending")
                state.update(rollback=True, status="recovering", reason="Schedule request rejected")
                await owner.store.async_save_schedule(state)
        if state.get("reason") or not state:
            _issue(owner, state.get("reason"))
    except PendingReadback:
        if saved and (now - datetime.fromisoformat(saved.get("sent", now.isoformat()))).total_seconds() > 180:
            _issue(owner, "Enphase schedule readback is still pending")
    except Exception:
        if journal(owner):
            await owner.store.async_save_schedule({**journal(owner), "rollback": True, "status": "recovering"})
            _issue(owner, "Schedule change or readback could not be confirmed")
    finally:
        if journal(owner):
            _wake(owner, POLL)
