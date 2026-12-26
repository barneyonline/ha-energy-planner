"""Execute a locally priced full-power trade only with native one-shot protection.

The companion contract is documented in docs/battery-discharge.md. All
mutations run under the coordinator command lock. Never retry a start.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from math import isfinite, nan, sqrt
from time import monotonic
from typing import Any, NamedTuple, Protocol, TypedDict
from uuid import uuid4

from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from . import enphase_export_limit as gateway
from .action_limits import action_budget, budget_history, recent_attempts
from .adapter_helpers import preserve_cancellation
from .battery_export import MIN_GAIN
from .const import (
    BATTERY_DISPATCH_TERMINAL,
    CONF_BATTERY_DISCHARGE,
    CONF_BATTERY_MAX_DISCHARGE_KW,
    CONF_BATTERY_MIN_SOC_PERCENT,
    CONF_BATTERY_ROUND_TRIP_EFFICIENCY_PERCENT,
    CONF_BATTERY_SOC,
    CONF_BATTERY_USABLE_CAPACITY_KWH,
    CONF_COMMAND_RATE_LIMIT_SECONDS,
    CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_ENTITY,
    CONF_ENPHASE_PROFILE,
    CONF_GRID_EXPORT_LIMIT_KW,
    CONF_MIN_ENPHASE_CONFIDENCE,
)
from .models import ActionAsset, BatteryExportWindow, DischargeTrial, EnergyPlan, InputHealth, PlannerMode
from .planning_grid import next_battery_trade
from .preflight import evaluate_preflight
from .safety import control_pause_reason

KEY = "battery_dispatch"
PROTOCOL = "enphase.native_discharge.v1"
INTERLOCKS = (
    "native_expiry", "hard_floor", "hard_export_trip", "exclusive", "inventory_clear", "grid_connected",
    "storm_clear", "backup_clear", "vpp_clear", "installer_allowed", "charge_clear",
    "self_consumption", "manual_clear", "writable",
)
PENDING_TIMEOUT = 20
OBSERVATION_TIMEOUT = 30
POLL_SECONDS = 10
NUMBERS = ("soc", "reserve", "full_kw", "battery_kw", "grid_kw", "to_grid_kw", "solar_kw", "load_kw")
Record = dict[str, Any]
Snapshot = Mapping[str, Any]


class DischargeRequest(TypedDict):
    """The immutable command parameters reserved before dispatch."""

    identity: dict[str, str]
    site: str
    revision: str
    command_id: str
    plan_id: str
    requested: str
    limit: float
    end: str
    trade_end: str
    power: float
    floor: float


class DischargeProvider(Protocol):
    """One-shot provider bound to the mapped companion entry."""

    def snapshot(self, command_id: str | None) -> Snapshot:
        """Read the verified inventory or one command's status."""

    async def async_start(self, request: DischargeRequest, guard: Callable[[], bool]) -> None:
        """Recheck the guard at the write boundary."""

    async def async_cancel(self, site: str, command_id: str) -> None:
        """Fence only the original command."""


class DischargeEvidence(NamedTuple):
    """Readback used for admission, supervision and cancellation retries."""

    status: str
    revision: str
    full_discharge: bool
    feeding_grid: bool
    site_export: bool
    missing_readings: frozenset[str]
    failed_interlocks: frozenset[str]
    end: str | None
    floor: float | None
    limit: float | None
    non_recurring: bool
    reserve: float | None
    full_kw: float | None
    at_floor: bool
    export_limit: float
    power_violations: frozenset[str]


class GatewayOnlyEvidence(NamedTuple):
    """The independently verified ceiling when command readback is unavailable."""

    export_limit: float


class CancelReceipt(NamedTuple):
    """Process-local record of a completed provider call, never terminal evidence."""

    provider: DischargeProvider
    site: str
    command_id: str
    evidence: DischargeEvidence | GatewayOnlyEvidence
    retry_at: float


def journal(owner: Any) -> Record:
    """Read the optional discharge ledger even during early setup or cleanup."""
    record: Record = getattr(getattr(owner, "store", None), "data", {}).get(KEY, {})
    return record


def unresolved(owner: Any) -> bool:
    """Corrupt recovery evidence must also block discretionary writes."""
    record = journal(owner)
    return bool(record.get("request") or record.get("status") == "unresolved")


def _ready(provider: DischargeProvider) -> bool:
    return all(callable(getattr(provider, name, None)) for name in ("snapshot", "async_start", "async_cancel"))


def _provider(owner: Any, identity: dict[str, str]) -> DischargeProvider | None:
    runtime = getattr(gateway.companion_coordinator(owner.hass, identity), "battery_discharge_runtime", None)
    return runtime if getattr(runtime, "protocol", None) == PROTOCOL else None


def _authorized(owner: Any, plan: EnergyPlan, now: datetime) -> bool:
    options = owner.options
    return bool(
        options.get(CONF_BATTERY_DISCHARGE) is True
        and options.get(CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED) is True
        and not owner._tearing_down and owner.active_control and owner.last_update_success
        and owner._ai_plan_current(plan)
        and "enphase_export_limit" in evaluate_preflight(
            owner.hass, owner, require_export_write_gate=True,
        ).authorized_areas
        and not owner.forced_areas and not owner.pending_areas and not owner.overrides
        and plan.mode == PlannerMode.ACTIVE_HEALTHY and plan.health == InputHealth.HEALTHY
        and not control_pause_reason(owner.store.data.get("control_pause"), now)
        and not owner._export_reconcile_pending
        and not owner.store.data.get("ownership", {}).get("enphase_export_limit", {}).get("pending")
        and not any(a.asset in (ActionAsset.ENPHASE, ActionAsset.ENPHASE_EXPORT_LIMIT)
                    and a.execute_not_before <= now < a.execute_not_after for a in plan.actions)
    )


def _opportunity(plan: EnergyPlan, now: datetime, *, active: bool = False) -> BatteryExportWindow | None:
    advice = plan.decision_audit.get("battery_export", {})
    window: BatteryExportWindow | None = advice.get("discharge")
    if not window or not active and (advice.get("timing") != "now" or advice.get("status") != "planned"):
        return None
    # Never borrow the gain from a later trade to justify this irreversible one.
    if (datetime.fromisoformat(window["start"]) <= now < datetime.fromisoformat(window["end"])
            <= next_battery_trade(now) and window["net_benefit"] >= (1e-9 if active else MIN_GAIN)
            and window["feed_in"] > 0 and not window["import_limit_conflict"]):
        return window
    return None


def _fresh(sample: Snapshot, now: datetime) -> bool:
    return timedelta(0) <= now - datetime.fromisoformat(sample["sample_at"]) <= timedelta(seconds=15)


def _trip_limit(owner: Any, observed: Record) -> float:
    """A falling load must not let full discharge exceed either site ceiling."""
    limit = float(owner.options[CONF_GRID_EXPORT_LIMIT_KW])
    return limit if observed["watts"] is None else min(limit, observed["watts"] / 1000)


def _verified_trip_limit(owner: Any, request: DischargeRequest, now: datetime) -> float:
    """Fail closed when the original gateway cannot confirm the current ceiling."""
    try:
        entity = owner.entry_data.get(CONF_ENPHASE_EXPORT_LIMIT_ENTITY)
        observed, issue = gateway.feedback(owner.hass, entity, now)
        if (issue or observed.get("pending") or observed.get("identity") != request["identity"]
                or not observed.get("gateway_identity") or observed["gateway_identity"] != request["site"]):
            return 0.0
        return _trip_limit(owner, observed)
    except Exception:
        # A failed gateway read must not obscure a companion command transition.
        return 0.0


def _power_violations(sample: Snapshot, request: DischargeRequest, trip_limit: float) -> frozenset[str]:
    """Use the same AC safety boundaries for admission and cancellation retries."""
    power = request["power"]
    net = sample["load_kw"] - sample["solar_kw"]
    battery, grid = sample["battery_kw"], sample["grid_kw"]
    checks = {
        "nonnegative_load": min(sample["load_kw"], sample["solar_kw"], sample["to_grid_kw"]) >= 0,
        "power_balance": abs(net - battery - grid) <= .25,
        "discharge_rating": battery <= power + .1,
        # A lower live ceiling must not mask a later breach of the original command.
        "command_limit": grid >= -request["limit"],
        "site_limit": grid >= -trip_limit,
        "battery_export": sample["to_grid_kw"] <= max(0, min(battery, -grid)) + .15,
        "net_export": .1 < power - net,
        "projected_command_limit": power - net <= request["limit"],
        "projected_site_limit": power - net <= trip_limit,
    }
    return frozenset(name for name, passed in checks.items() if not passed)


def _missing_readings(sample: Snapshot) -> frozenset[str]:
    return frozenset(
        name for name in NUMBERS if type(sample.get(name)) not in (int, float) or not isfinite(sample[name])
    )


def _failed_interlocks(sample: Snapshot) -> frozenset[str]:
    return frozenset(name for name in INTERLOCKS if sample.get(name) is not True)


def _safe(
    owner: Any, request: DischargeRequest, sample: Snapshot, now: datetime, evidence: DischargeEvidence,
) -> bool:
    """Validate coherent signed AC telemetry and the full remaining energy budget."""
    if evidence.failed_interlocks or not _fresh(sample, now):
        return False
    if evidence.missing_readings:
        return False
    data, options = owner.entry_data, owner.options
    if (sample["site"] != request["site"] or sample["profile_entity"] != data[CONF_ENPHASE_PROFILE]
            or sample["soc_entity"] != data[CONF_BATTERY_SOC]):
        return False
    power, floor = request["power"], request["floor"]
    limit = request["limit"]
    hours = (datetime.fromisoformat(request["end"]) - now).total_seconds() / 3600
    available = ((sample["soc"] - floor) / 100 * options[CONF_BATTERY_USABLE_CAPACITY_KWH]
                 * sqrt(options[CONF_BATTERY_ROUND_TRIP_EFFICIENCY_PERCENT] / 100))
    return bool(
        isinstance(sample.get("revision"), str) and sample["revision"].strip()
        and 0 < limit <= evidence.export_limit
        and 0 <= sample["reserve"] <= floor < sample["soc"] <= 100
        and options[CONF_BATTERY_MIN_SOC_PERCENT] <= floor
        and 0 < sample["full_kw"] == power == options[CONF_BATTERY_MAX_DISCHARGE_KW]
        and 0 < hours * power <= available + 1e-8
        and not evidence.power_violations
    )


def _record(previous: Record, request: DischargeRequest, status: str, reason: str, now: datetime) -> Record:
    event = {"at": now.isoformat(), "status": status, "reason": reason, "end": request["end"]}
    return {**event, "trade_end": request["trade_end"], "history": [*previous.get("history", []), event][-100:],
            "request": None if status in BATTERY_DISPATCH_TERMINAL else request}


def _live_margin(
    window: BatteryExportWindow, sample: Snapshot, now: datetime, *, measured: bool = False, starting: bool = False,
) -> float:
    """Deduct lost export revenue without crediting any avoided wear or replacement."""
    hours = (datetime.fromisoformat(window["end"]) - now).total_seconds() / 3600
    duration = (datetime.fromisoformat(window["end"]) - datetime.fromisoformat(window["start"])).total_seconds()
    full = window["battery_discharge_kw"]
    grid = full + sample["solar_kw"] - sample["load_kw"]
    battery = min(full, grid)
    if measured:
        grid = min(grid, -sample["grid_kw"])
        battery = min(battery, sample["to_grid_kw"], grid)
    # Before dispatch no energy was sold during the elapsed part of the
    # window. Keep all modeled replacement costs, even for a shorter sale.
    fraction = 1.0 if starting else hours * 3600 / duration

    def adjusted(trial: DischargeTrial) -> float:
        # PV that would have charged the battery can disappear. The same
        # missing kWh may affect both meters, so charge the larger loss once.
        loss = max(0.0, trial["battery"] * fraction - battery * hours, trial["grid"] * fraction - grid * hours)
        return float(trial["benefit"] * fraction - loss * window["feed_in"])

    return min(adjusted(trial) for trial in window["dispatch_trials"])


async def _start(owner: Any, plan: EnergyPlan, current: Callable[[], bool], prior: Record) -> None:
    now = dt_util.utcnow()
    owner.battery_dispatch_status = None
    window = _opportunity(plan, now)
    if not window:
        return
    if (not _authorized(owner, plan, now) or not current()
            or window["confidence"] * 100 < owner.options[CONF_MIN_ENPHASE_CONFIDENCE]
            or prior and datetime.fromisoformat(prior["trade_end"]) > now):
        owner.battery_dispatch_status = "authority_or_timing_blocked"
        return
    entity = owner.entry_data.get(CONF_ENPHASE_EXPORT_LIMIT_ENTITY, "")
    identity = gateway.target_identity(owner.hass, entity)
    if not identity or (provider := _provider(owner, identity)) is None or not _ready(provider):
        owner.battery_dispatch_status = "verified_one_shot_unavailable"
        return
    sample = provider.snapshot(None)
    observed, issue = gateway.feedback(owner.hass, entity, now)
    if issue:
        owner.battery_dispatch_status = "unverified_gateway"
        return
    request: DischargeRequest = {
        "identity": identity, "site": sample["site"], "revision": sample["revision"],
        "command_id": uuid4().hex, "plan_id": plan.plan_id, "requested": now.isoformat(),
        "limit": _trip_limit(owner, observed),
        "end": window["end"], "trade_end": next_battery_trade(now).isoformat(),
        "power": window["battery_discharge_kw"], "floor": window["floor_percent"],
    }

    def guard() -> bool:
        live = provider.snapshot(None)
        at = dt_util.utcnow()
        return bool(
            current() and owner.battery_tariffs_current() and _authorized(owner, plan, at)
            and _provider(owner, identity) is provider and _ready(provider)
            and now <= at <= plan.created_at + timedelta(seconds=15)
            and datetime.fromisoformat(request["end"]) - at >= timedelta(seconds=30)
            and live["status"] == "idle" and live["revision"] == request["revision"]
            and live["to_grid_kw"] < .1
            and _safe(owner, request, live, at, _discharge_evidence(owner, request, live, at))
            and abs(live["soc"] - window["start_soc_percent"]) <= .5
            and _live_margin(window, live, at, starting=True) >= MIN_GAIN
        )

    attempts = budget_history(owner.store.data)
    prior_limits = owner.store.data.get("command_rate_limits", {})
    limits = dict(prior_limits)
    key = "enphase:battery_discharge"
    cooldown = timedelta(seconds=owner.options[CONF_COMMAND_RATE_LIMIT_SECONDS])
    if (action_budget(attempts, owner.options, now, "enphase")["remaining"] == 0 or not guard()
            or key in limits and now < datetime.fromisoformat(limits[key]) + cooldown):
        owner.battery_dispatch_status = "safety_check_failed"
        return
    limits[key] = now.isoformat()
    attempt = {"attempted_at": now.isoformat(), "asset": "enphase", "kind": "battery_discharge",
               "result": "failed", "reason": "dispatch_reserved", "command_sent": True}
    pending = _record(prior, request, "requested", "awaiting_readback", now)
    if not await owner.store.async_publish_control_update(
        lambda: {KEY: pending, "command_rate_limits": limits,
                 "action_attempts": recent_attempts([*attempts, attempt], now)},
        guard, require_durable=True,
    ):
        return
    # Only an unsent local reservation can be rolled back. Once the
    # provider was entered, a missing reply requires a command fence.
    try:
        admitted = guard()
    except Exception:
        admitted = False
    if not admitted:
        owner.battery_dispatch_status = "withdrawn_before_dispatch"
        await owner.store.async_publish_control_update(
            lambda: {KEY: prior, "command_rate_limits": prior_limits, "action_attempts": attempts},
            lambda: journal(owner) == pending, require_durable=True,
        )
        return
    owner.battery_dispatch_status = None
    owner.battery_stop_required = False
    owner.battery_command_id = request["command_id"]
    async with asyncio.timeout(8):
        await provider.async_start(request.copy(), guard)
    if current() and _authorized(owner, plan, dt_util.utcnow()):
        await owner.store.async_save_battery_dispatch(
            _record(pending, request, "pending", "awaiting_readback", dt_util.utcnow()),
        )
        return
    await _stop(owner, pending, provider, "withdrawn")


def _discharge_evidence(
    owner: Any, request: DischargeRequest, sample: Snapshot, now: datetime,
) -> DischargeEvidence:
    """Keep command changes observable through incomplete power readings."""
    trip_limit = _verified_trip_limit(owner, request, now)
    missing = _missing_readings(sample)
    # Unknown measurements cannot authorize control. Preserve the remaining
    # signals for cancellation even if one measurement is absent.
    readings = {name: nan if name in missing else sample[name] for name in NUMBERS}
    return DischargeEvidence(
        status=str(sample.get("status")),
        revision=str(sample.get("revision")),
        full_discharge=readings["battery_kw"] >= request["power"] * .95,
        feeding_grid=readings["to_grid_kw"] > .1,
        site_export=readings["grid_kw"] < -.1,
        missing_readings=missing,
        failed_interlocks=_failed_interlocks(sample),
        end=sample.get("end"),
        floor=sample.get("floor"),
        limit=sample.get("limit"),
        non_recurring=sample.get("non_recurring") is True,
        reserve=None if "reserve" in missing else sample["reserve"],
        full_kw=None if "full_kw" in missing else sample["full_kw"],
        at_floor=readings["soc"] <= request["floor"],
        export_limit=trip_limit,
        power_violations=_power_violations(readings, request, trip_limit),
    )


async def _stop(
    owner: Any, record: Record, provider: DischargeProvider, reason: str, evidence: DischargeEvidence | None = None,
) -> None:
    request = record["request"]
    owner.battery_stop_required = True
    current = evidence or GatewayOnlyEvidence(_verified_trip_limit(owner, request, dt_util.utcnow()))
    # A successful call only fences duplicate writes. Keep polling until terminal readback.
    previous: CancelReceipt | None = getattr(owner, "battery_cancel_receipt", None)
    if (record["status"] == "cancelling" and previous is not None and previous.provider is provider
            and previous.site == request["site"] and previous.command_id == request["command_id"]
            and previous.evidence == current and monotonic() < previous.retry_at):
        return
    owner.battery_cancel_receipt = None
    try:
        if record["status"] != "cancelling":
            await owner.store.async_save_battery_dispatch(
                _record(record, request, "cancelling", reason, dt_util.utcnow()),
            )
    finally:
        with preserve_cancellation(sys.exception()):
            async with asyncio.timeout(8):
                await provider.async_cancel(request["site"], request["command_id"])
            owner.battery_cancel_receipt = CancelReceipt(
                provider, request["site"], request["command_id"], current, monotonic() + POLL_SECONDS,
            )


async def _reconcile(owner: Any, record: Record, plan: EnergyPlan | None) -> None:
    request = record["request"]
    provider = _provider(owner, request["identity"])
    if provider is None:
        owner.battery_cancel_receipt = None
        owner.battery_stop_required = True
        owner.battery_dispatch_status = "waiting_for_original_site"
        return
    evidence = None
    try:
        sample = provider.snapshot(request["command_id"])
        now = dt_util.utcnow()
        requested = datetime.fromisoformat(request["requested"])
        status = sample.get("status")
        if (sample["site"] != request["site"] or sample["command_id"] != request["command_id"]
                or not _fresh(sample, now) or datetime.fromisoformat(sample["sample_at"]) < requested):
            raise ValueError("Unverified command readback")
        if isinstance(status, str) and status in BATTERY_DISPATCH_TERMINAL:
            if status == "completed" and record["status"] != "observed":
                status = "failed"
            await owner.store.async_save_battery_dispatch(
                _record(record, request, status, "terminal_readback", now),
            )
            owner.battery_cancel_receipt = None
            owner.battery_stop_required = False
            owner.battery_dispatch_status = None
            if (not owner._tearing_down and owner.options.get(CONF_BATTERY_DISCHARGE) is True
                    and now >= datetime.fromisoformat(request["trade_end"])):
                owner._schedule_debounced_refresh("battery_discharge_settled", debounce_seconds=0, force=True)
            return
        # Compare physical transitions, not meter jitter between snapshots.
        evidence = _discharge_evidence(owner, request, sample, now)
        unobserved = record["status"] != "observed"
        if (_ready(provider) and getattr(owner, "battery_command_id", None) == request["command_id"]
                and not getattr(owner, "battery_stop_required", False) and record["status"] != "cancelling"
                and plan is not None and _authorized(owner, plan, now)
                and (window := _opportunity(plan, now, active=True)) is not None
                and datetime.fromisoformat(window["end"]) == datetime.fromisoformat(request["end"])
                and window["confidence"] * 100 >= owner.options[CONF_MIN_ENPHASE_CONFIDENCE]
                and owner.battery_tariffs_current()
                and _live_margin(window, sample, now, starting=unobserved) > 0
                and _safe(owner, request, sample, now, evidence)):
            age = (now - requested).total_seconds()
            awaiting = record["status"] in ("requested", "pending")
            if status == "pending" and age < PENDING_TIMEOUT and awaiting:
                return
            if (status == "confirmed" and (not awaiting or age <= PENDING_TIMEOUT)
                    and evidence.end == request["end"] and evidence.floor == request["floor"]
                    and evidence.limit == request["limit"] and evidence.non_recurring):
                exporting = (datetime.fromisoformat(sample["sample_at"]) > requested
                             and evidence.full_discharge and evidence.feeding_grid and evidence.site_export
                             and _live_margin(window, sample, now, starting=unobserved, measured=True) > 0)
                if (exporting and (record["status"] == "observed" or age <= OBSERVATION_TIMEOUT)
                        or not exporting and age < OBSERVATION_TIMEOUT and unobserved):
                    state = "observed" if exporting else "confirmed"
                    if record["status"] != state:
                        await owner.store.async_save_battery_dispatch(
                            _record(record, request, state, "device_readback", now),
                        )
                    return
    except Exception:
        await _stop(owner, record, provider, "unverified_readback", evidence)
        return
    await _stop(owner, record, provider, "withdrawn_or_unsafe", evidence)


def schedule_check(owner: Any) -> None:
    """Reconcile even with all switches off. Startup always retires old authority."""
    if (not journal(owner).get("request") or owner._tearing_down
            or getattr(owner, "battery_check_cancel", None) is not None):
        return

    @callback
    def due(_: Any) -> None:
        owner.battery_check_cancel = None
        owner._async_create_listener_task(check())

    async def check() -> None:
        async with owner._command_lock:
            await run(owner, owner.data)
        owner.async_update_listeners()

    record = journal(owner)
    delay = float(POLL_SECONDS)
    if record.get("status") in ("requested", "pending", "confirmed") and not owner.battery_stop_required:
        # Subtract storage and provider latency from the next deadline.
        elapsed = (dt_util.utcnow() - datetime.fromisoformat(record["request"]["requested"])).total_seconds()
        deadline = OBSERVATION_TIMEOUT if record["status"] == "confirmed" else PENDING_TIMEOUT
        delay = max(0.0, min(delay, deadline - elapsed))
    # A cancellation between polls can leave only a fraction of the retry interval.
    receipt: CancelReceipt | None = getattr(owner, "battery_cancel_receipt", None)
    if receipt is not None:
        delay = max(0.0, min(delay, receipt.retry_at - monotonic()))
    owner.battery_check_cancel = async_call_later(owner.hass, delay, due)


async def run(owner: Any, plan: EnergyPlan | None = None, current: Callable[[], bool] | None = None) -> None:
    """Serialized coordinator hook. Only fresh plan execution can supply a start guard."""
    # Expire old receipts even when lookup fails. A journal exception can
    # propagate after a successful provider call, so preserve new receipts.
    receipt: CancelReceipt | None = getattr(owner, "battery_cancel_receipt", None)
    if receipt is not None and receipt.retry_at <= monotonic():
        owner.battery_cancel_receipt = None
    try:
        record = journal(owner)
        if record.get("request"):
            await _reconcile(owner, record, plan if current is None or current() else None)
        elif record.get("status") == "unresolved":
            owner.battery_dispatch_status = "invalid_recovery_record"
        elif plan is not None and current is not None and owner.options.get(CONF_BATTERY_DISCHARGE) is True:
            await _start(owner, plan, current, record)
    except asyncio.CancelledError:
        owner.battery_stop_required = True
        raise
    except Exception:
        owner.battery_stop_required = True
        owner.battery_dispatch_status = "dispatch_uncertain"
    finally:
        schedule_check(owner)


def presentation(owner: Any) -> Record:
    """Expose status independently of advice, including cancellation after opt-out."""
    record = journal(owner)
    if not record and owner.options.get(CONF_BATTERY_DISCHARGE) is not True:
        return {}
    return {KEY: {"status": record.get("status", "idle"), "reason": record.get("reason"),
                  "end": record.get("end"), "at": record.get("at"),
                  "issue": getattr(owner, "battery_dispatch_status", None)}}
