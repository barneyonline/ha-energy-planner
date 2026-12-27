"""Persistent storage helpers for Energy Planner."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from homeassistant.core import HomeAssistant

from .action_limits import budget_history, reanchor_export_attempts, recent_attempts
from .adapter_helpers import preserve_cancellation
from .battery_policy import LABEL
from .battery_schedules import FIELDS, fields, inventory
from .calendar_history import confirm_calendar_action, normalize_calendar_history, update_calendar_history
from .climate_inputs import climate_storage_value, instant
from .const import AI_END, AI_ESTIMATED_PRECONDITIONING, BATTERY_DISPATCH_TERMINAL, STORE_KEY, STORE_VERSION
from .durable_storage import DurableStore as Store
from .models import ActionOutcome, EnergyPlan, Override, to_jsonable
from .preconditioning import outcome_capability_issues, record_acquisition, record_outcome, record_plan

_LIST_FIELDS = {
    "battery_export_history",
    "ai_decisions",
    "ai_recommendations",
    "execution_audit",
    "climate_audit",
    "forecast_snapshots",
    "dry_run_comparisons",
    "overrides",
}

_DICT_FIELDS = {
    "calendar_history",
    "ai_last_attempt",
    "command_rate_limits",
    "discovery",
    "ev_grid_reservation",
    "ev_charge_calibration",
    "ev_vehicle_session",
    "ev_vehicle_calibrations",
    "forecast_calibration",
    "built_in_load_forecast",
    "load_source_outage",
    "ownership",
    "hvac_cycle",
    "restore_notification_failures",
    "control_pause",
    "production",
    "thermal_model",
    "climate_engine",
    "preconditioning_history",
}

_LEGACY_MIGRATION_MARKER = "_entry_store_migrated_to"
_PENDING_PLAN_PUBLICATION = "_pending_plan_publication"
_PENDING_EV_RELEASE = "_pending_ev_release"
_PENDING_EV_RELEASE_RECOVERY = "_pending_ev_release_recovery"
_CONTROL_RECOVERY_FIELDS = ("battery_schedule", "battery_dispatch", "action_attempts",
                      "ownership", "ev_grid_reservation", "command_rate_limits", "ev_telemetry")
_PUBLICATION_HISTORIES = ("forecast_snapshots", "dry_run_comparisons", "ai_decisions")
AI_DECISION_HISTORY_LIMIT = 100
EXECUTION_AUDIT_LIMIT = 100
_FORECAST_SNAPSHOT_BUCKET_MINUTES = 30
_FORECAST_SNAPSHOT_HARD_CAP = 128
_DRY_RUN_COMPARISON_BUCKET_MINUTES = 30
_DRY_RUN_COMPARISON_HARD_CAP = 384
_LOGGER = logging.getLogger(__name__)


async def async_save_provisional_ev_setting(store: PlannerStore, key: str, value: dict[str, Any]) -> None:
    """Roll back a failed reservation before the caller can dispatch any command."""
    previous = store.data.get(key, {})
    try:
        await store.async_save_ev_setting(key, value)
    except (Exception, asyncio.CancelledError) as error:
        with preserve_cancellation(error):
            await store.async_save_ev_setting(key, previous)
        raise


class PlannerStore:
    """Versioned Store wrapper."""

    def __init__(self, hass: HomeAssistant, entry_id: str | None = None, *, legacy_fallback: bool = False) -> None:
        """Initialize storage."""
        storage_key = STORE_KEY if entry_id is None else f"{STORE_KEY}_{entry_id}"
        self._entry_id = entry_id
        self._store: Store = Store(
            hass,
            STORE_VERSION,
            storage_key,
            serialize_in_event_loop=False,
        )
        self._legacy_store: Store | None = (
            Store(
                hass,
                STORE_VERSION,
                STORE_KEY,
                serialize_in_event_loop=False,
            )
            if entry_id is not None and legacy_fallback
            else None
        )
        self.data: dict[str, Any] = _default_data()
        self.calendar_plan: EnergyPlan | None = None
        self.pending_calendar_plan: EnergyPlan | None = None
        self._save_delay_depth = 0
        self._mutation_generation = 0
        self._saved_generation = 0
        self._save_lock = asyncio.Lock()
        self._ownership_listeners: set[Callable[[], None]] = set()

    async def async_load(self) -> None:
        """Load persisted state."""
        loaded = await self._store.async_load()
        if self._legacy_store is not None:
            legacy_loaded = await self._legacy_store.async_load()
            if legacy_loaded and not legacy_loaded.get(_LEGACY_MIGRATION_MARKER):
                if loaded is None:
                    loaded = legacy_loaded
                    await self._store.async_save(legacy_loaded)
                marked_legacy = dict(legacy_loaded)
                marked_legacy[_LEGACY_MIGRATION_MARKER] = self._entry_id
                await self._legacy_store.async_save(marked_legacy)
        if loaded:
            self.data = _normalize_loaded_data(loaded)
            if self.data != loaded:
                await self._store.async_save(self.data)

    async def async_save_plan(
        self, plan: EnergyPlan, *, calendar_events: list[dict[str, str]] | None = None,
    ) -> None:
        """Persist the compact active plan."""
        self.record_plan(plan, calendar_events=calendar_events)
        await self._async_save()

    def record_plan(self, plan: EnergyPlan, *, calendar_events: list[dict[str, str]] | None) -> None:
        """Record the plan in the current Store view for its enclosing transaction."""
        serialized = to_jsonable(plan)
        self.data["preconditioning_history"] = record_plan(
            self.data.get("preconditioning_history", {}), serialized,
            self.data.get("ownership", {}).get("hvac_control"),
        )
        self.data["active_plan"] = serialized
        audit = plan.decision_audit
        if advice := audit.get("battery_export"):
            history = self.data.get("battery_export_history", [])
            row = {"at": plan.created_at.isoformat(), "status": advice["status"],
                   "reason": advice["reason"], "net_benefit": advice.get("net_benefit")}
            self.data["battery_export_history"] = [*history, row][-100:]
        if audit.get("source") == "ai":
            # Store only local codes and translated contract choices. Never copy a response.
            from .ai_schedule import MAX_ACTIONS, RATIONALES

            rationale = audit.get("ai_rationale_code")
            if "ai_rationale_code" not in audit:
                # Legacy plans stored the provider display text alone.
                rationale = next((k for k, v in RATIONALES.items() if v == audit.get("ai_rationale")), None)
            summary = {
                "status": audit.get("ai_status"),
                "rationale": rationale,
                "health": str(plan.health), "mode": str(plan.mode),
                "change": audit.get("ai_change"),
                "actions": [{"kind": str(action.kind), "start": action.execute_not_before.isoformat(),
                             "end": action.desired_state.get(AI_END)} for action in plan.actions[:MAX_ACTIONS]],
            }
            row = _ai_decision_row(plan.created_at.isoformat(), plan.plan_id, summary)
            history = self.data.get("ai_decisions", [])
            if not history or history[-1].get("summary") != row["summary"]:
                self.data["ai_decisions"] = [*history, row][-AI_DECISION_HISTORY_LIMIT:]
        if calendar_events is not None:
            self.data["calendar_history"] = update_calendar_history(
                self.data.get("calendar_history"), calendar_events, datetime.now(UTC),
            )
            # Keep the runtime source aligned with its calendar snapshot.
            self.calendar_plan = plan

    async def async_remove_if_safe(self) -> bool:
        """Delete this entry's data only when raw recovery evidence is resolved."""
        loaded = await self._store.async_load()
        if loaded is not None:
            loaded = _retained_ev_release_data(loaded)
            dispatch = _recover_dispatch(loaded.get("battery_dispatch", {}))
            if (loaded.get("battery_schedule", {}) != {} or dispatch.get("request")
                    or dispatch.get("status") == "unresolved"):
                return False
            ownership = loaded.get("ownership", {})
            reservation = loaded.get("ev_grid_reservation", {})
            native_mode = loaded.get("ev_native_mode", {})
            if not isinstance(ownership, dict) or ownership or not isinstance(native_mode, dict) or native_mode:
                return False
            if not isinstance(reservation, dict) or (reservation and reservation.get("active") is not False):
                return False
        await self._store.async_remove()
        return True

    async def async_save_calendar_events(
        self, events: list[dict[str, str]], *, now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Persist observed activity even when no new plan is computed."""
        self.record_calendar_events(events, now=now)
        history = cast("dict[str, Any] | None", self.data.get("calendar_history"))
        await self._async_flush()
        return history

    def record_calendar_events(
        self, events: list[dict[str, str]], *, now: datetime | None = None, location: str | None = None,
    ) -> bool:
        """Record feedback before later events or replans, reporting changes."""
        history = update_calendar_history(
            self.data.get("calendar_history"), events, now or datetime.now(UTC), replace_plan=False, location=location,
        )
        if self.data.get("calendar_history") == history:
            return False
        self.data["calendar_history"] = history
        self._mutation_generation += 1
        return True

    def record_ev_start_dispatch(self, outcome: ActionOutcome) -> None:
        """Stage the issued start before awaiting confirmation or its follow-up work."""
        self.data["execution_audit"] = [*audit_records(self.data), _audit_entry(outcome)][-EXECUTION_AUDIT_LIMIT:]
        self._mutation_generation += 1

    async def async_add_outcome(self, outcome: ActionOutcome) -> None:
        """Append an execution outcome."""
        self.data["action_attempts"] = recent_attempts(
            [*budget_history(self.data), to_jsonable(outcome)], datetime.now(UTC)
        )
        audit = list(self.data.get("execution_audit", []))
        self.data["preconditioning_history"] = record_outcome(
            self.data.get("preconditioning_history", {}), to_jsonable(outcome)
        )
        entry = _audit_entry(outcome)
        if (dispatch_at := entry.get("ev_start_dispatched_at")) is not None:
            audit = [
                row for row in audit
                if not (isinstance(row, dict) and row.get("result") == "pending"
                        and row.get("ev_start_dispatched_at") == dispatch_at
                        and row.get("action_id") == outcome.action_id)
            ]
        if entry.get("asset") == "daikin":
            self.record_climate_event(
                {
                    "stage": "outcome",
                    "transaction_id": outcome.action_id,
                    "kind": outcome.kind,
                    "phase": entry.get("desired_state", {}).get("phase"),
                    "lifecycle_id": (outcome.desired_state or {}).get("lifecycle_id"),
                    "reason": entry.get("reason"),
                    "result": entry.get("result"),
                    "expected": entry.get("desired_state"),
                    "observed": entry.get("post_state"),
                    "outcome": entry,
                },
            )
        previous_history = self.data.get("calendar_history")
        calendar_history = confirm_calendar_action(previous_history, entry)
        if calendar_history != previous_history:
            self.data["calendar_history"] = calendar_history
        if audit and _deduplicable_outcome(entry) and _same_audit_outcome(audit[-1], entry):
            previous = dict(audit[-1])
            previous["occurrence_count"] = int(previous.get("occurrence_count", 1)) + 1
            previous["last_attempted_at"] = entry["attempted_at"]
            audit[-1] = previous
        else:
            audit.append(entry)
        self.data["execution_audit"] = audit[-EXECUTION_AUDIT_LIMIT:]
        await self._async_save()

    def record_climate_event(self, event: dict[str, Any], *, now: datetime | None = None) -> None:
        """Retain bounded, sanitized climate evidence independently of other assets."""
        now = now or datetime.now(UTC)
        allowed = {
            "stage",
            "kind",
            "phase",
            "lifecycle_id",
            "transaction_id",
            "entity_id",
            "domain",
            "service",
            "context_id",
            "requested",
            "expected",
            "observed",
            "failure_category",
            "reason",
            "result",
            "override_source",
            "user_attributed",
            "parent_id",
            "supporting_command_context",
            "main_mode",
            "main_target",
            "requested_hvac_mode",
            "outcome",
        }
        item = {
            key: _climate_audit_outcome(value)
            if key == "outcome"
            else _climate_audit_controls(value)
            if isinstance(value, dict)
            else climate_storage_value(value)
            for key, value in event.items()
            if key in allowed and value is not None
        }
        records = climate_audit_records(self.data, now)
        signature = _climate_event_signature(item)
        matching = next(
            (
                index
                for index in range(len(records) - 1, -1, -1)
                if _climate_event_signature(records[index]) == signature
            ),
            None,
        )
        if matching is not None:
            previous = records.pop(matching)
            item.update(first_at=previous["first_at"], occurrence_count=int(previous.get("occurrence_count", 1)) + 1)
        else:
            item.update(first_at=now.isoformat(), occurrence_count=1)
        records.append({**item, "version": 1, "last_at": now.isoformat()})
        self.data["climate_audit"] = records[-100:]
        self._mutation_generation += 1

    async def async_save_overrides(self, overrides: list[Override]) -> None:
        """Persist active overrides."""
        await self._async_set_if_changed("overrides", overrides)

    async def async_add_forecast_snapshot(self, snapshot: dict[str, Any]) -> None:
        """Persist a compact forecast snapshot for replay."""
        self.record_forecast_snapshot(snapshot)
        await self._async_save()

    def record_forecast_snapshot(self, snapshot: dict[str, Any]) -> None:
        """Record the forecast snapshot in the current Store view."""
        snapshots = list(self.data.get("forecast_snapshots", []))
        item = _inherit_forecast_bucket_metadata(
            snapshots,
            to_jsonable(snapshot),
            minutes=_FORECAST_SNAPSHOT_BUCKET_MINUTES,
        )
        snapshots = _upsert_latest_time_bucket(
            snapshots,
            item,
            minutes=_FORECAST_SNAPSHOT_BUCKET_MINUTES,
        )
        # One snapshot per half-hour still provides complete five-minute
        # calibration targets because each snapshot carries the first hour of
        # five-minute training leads. It avoids rewriting hundreds of near-
        # duplicate previews on every planner interval.
        self.data["forecast_snapshots"] = _retain_by_time(
            snapshots,
            hours=48,
            hard_cap=_FORECAST_SNAPSHOT_HARD_CAP,
        )

    async def async_add_dry_run_comparison(self, comparison: dict[str, Any]) -> None:
        """Persist compact dry-run comparison metadata."""
        self.record_dry_run_comparison(comparison)
        await self._async_save()

    def record_dry_run_comparison(self, comparison: dict[str, Any]) -> None:
        """Record the comparison in the current Store view."""
        comparisons = list(self.data.get("dry_run_comparisons", []))
        item = to_jsonable(comparison)
        if comparisons and _same_dry_run_comparison(comparisons[-1], item):
            previous = dict(comparisons[-1])
            previous["occurrence_count"] = int(previous.get("occurrence_count", 1)) + 1
            previous["last_created_at"] = item.get("created_at")
            comparisons[-1] = previous
        else:
            comparisons = _upsert_latest_time_bucket(
                comparisons,
                item,
                minutes=_DRY_RUN_COMPARISON_BUCKET_MINUTES,
            )
        self.data["dry_run_comparisons"] = _retain_by_time(
            comparisons,
            hours=24 * 7,
            hard_cap=_DRY_RUN_COMPARISON_HARD_CAP,
        )

    async def async_save_schedule(self, record: dict[str, Any]) -> None:
        """Flush even inside a batched publication before a schedule mutation."""
        await self._async_set_if_changed("battery_schedule", record)
        await self.async_flush()

    async def async_save_battery_dispatch(self, record: dict[str, Any]) -> None:
        """Keep the current command and bounded readback log across reloads."""
        await self._async_set_if_changed("battery_dispatch", record)

    async def async_save_forecast_calibration(self, model: dict[str, Any]) -> None:
        """Persist compact forecast calibration statistics."""
        await self._async_set_if_changed("forecast_calibration", model)

    async def async_save_builtin_load_forecast(self, model: dict[str, Any]) -> None:
        """Persist the aggregate Recorder-trained load model."""
        await self._async_set_if_changed("built_in_load_forecast", model)

    async def async_save_load_source_outage(self, outage: dict[str, Any]) -> None:
        """Persist the start of a continuous unusable household-load period."""
        await self._async_set_if_changed("load_source_outage", outage)

    async def async_save_ai_attempt(self, attempt: dict[str, Any]) -> None:
        """Persist sanitized call admission independently of result acceptance."""
        await self._async_set_if_changed("ai_last_attempt", attempt)
        await self.async_flush()

    async def async_add_ai_recommendation(self, recommendation: dict[str, Any]) -> None:
        """Persist compact AI recommendation metadata."""
        recommendations = list(self.data.get("ai_recommendations", []))
        recommendations.append(to_jsonable(recommendation))
        self.data["ai_recommendations"] = recommendations[-50:]
        await self._async_save()

    async def async_attach_ai_to_forecast_snapshot(self, plan_id: str, metadata: dict[str, Any]) -> None:
        """Attach completed background AI metadata to its forecast snapshot."""
        snapshots = list(self.data.get("forecast_snapshots", []))
        for index in range(len(snapshots) - 1, -1, -1):
            snapshot = snapshots[index]
            if not isinstance(snapshot, dict):
                continue
            bucket_plan_ids = snapshot.get("bucket_plan_ids", [])
            if snapshot.get("plan_id") != plan_id and not (
                isinstance(bucket_plan_ids, list) and plan_id in bucket_plan_ids
            ):
                continue
            updated = dict(snapshot)
            updated["ai"] = to_jsonable(metadata)
            updated["ai_plan_id"] = plan_id
            snapshots[index] = updated
            self.data["forecast_snapshots"] = snapshots
            await self._async_save()
            return

    async def async_save_discovery(self, report: dict[str, Any]) -> None:
        """Persist latest non-commanding discovery report."""
        await self._async_set_if_changed("discovery", report)

    async def async_save_vehicle_session(self, session: dict[str, Any]) -> None:
        """Persist manual selection across reload without retaining location."""
        await self._async_set_if_changed("ev_vehicle_session", session)

    async def async_save_vehicle_calibration(self, vehicle_id: str, model: dict[str, Any]) -> None:
        """Keep each vehicle's learned charging model separate."""
        models = dict(self.data.get("ev_vehicle_calibrations", {}))
        models[vehicle_id] = model
        await self._async_set_if_changed("ev_vehicle_calibrations", models)

    async def async_save_ev_setting(self, key: str, value: dict[str, Any]) -> None:
        """Persist driver intent and charger restoration state before dispatch."""
        await self._async_set_if_changed(key, value)
        await self.async_flush()

    async def async_save_ev_telemetry(self, record: dict[str, Any]) -> None:
        """Persist versioned performance and unresolved session spending."""
        await self._async_set_if_changed("ev_telemetry", record)

    async def async_save_ev_charge_calibration(self, model: dict[str, Any]) -> None:
        """Persist the compact Recorder-trained EV charging calibration."""
        await self._async_set_if_changed("ev_charge_calibration", model)

    async def async_save_thermal_model(self, thermal_model: dict[str, Any]) -> None:
        """Persist compact HVAC thermal model state."""
        await self._async_set_if_changed("thermal_model", thermal_model)

    async def async_save_climate_engine(self, state: dict[str, Any]) -> None:
        """Durably save provenance and decision authority before execution."""
        await self._async_set_if_changed("climate_engine", state)

    async def async_save_hvac_cycle(self, cycle: dict[str, Any]) -> None:
        """Persist mode timing without claiming any actuator ownership."""
        await self._async_set_if_changed("hvac_cycle", cycle)

    async def async_save_ownership(self, ownership: dict[str, Any]) -> None:
        """Persist planner ownership state."""
        history = record_acquisition(self.data.get("preconditioning_history", {}), ownership.get("hvac_control"))
        if history != self.data.get("preconditioning_history", {}):
            self.data["preconditioning_history"] = history
            self._mutation_generation += 1
        await self._async_set_if_changed("ownership", ownership)

    def async_add_ownership_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Observe ownership transitions before the executor can dispatch a command."""
        self._ownership_listeners.add(listener)

        def remove() -> None:
            self._ownership_listeners.discard(listener)

        return remove

    async def async_save_restore_notification_failures(self, failures: dict[str, Any]) -> None:
        """Retain unresolved notification scopes independently of bounded audit history."""
        await self._async_set_if_changed("restore_notification_failures", failures)

    async def async_save_ev_grid_reservation(self, reservation: dict[str, Any]) -> None:
        """Persist the conservative active EV grid reservation."""
        await self._async_set_if_changed("ev_grid_reservation", reservation)

    async def async_publish_control_update(
        self, stage: Callable[[], dict[str, Any]], is_current: Callable[[], bool],
        *, require_durable: bool = False,
    ) -> bool:
        """Keep the previous durable control state until the staged update is admitted."""
        async with self._save_lock:
            if not is_current():
                return False
            baseline = dict(self.data)
            generation = self._mutation_generation
            changes = stage()
            if not changes:
                return True
            proposal = to_jsonable(changes)

            def prior_values_are_current() -> bool:
                return all(self.data.get(key) is baseline.get(key) for key in changes)

            await self._store.async_save({**baseline, _PENDING_EV_RELEASE: proposal})
            self._saved_generation = generation
            if not is_current() or not prior_values_are_current():
                return False
            promotion_generation = self._mutation_generation
            # Keep the previous control state visible while the canonical write is in flight.
            # If evidence changes or acknowledgement fails, restore the current conservative view.
            admitted = False
            try:
                recovery = {key: baseline.get(key) for key in changes}
                await self._store.async_save({**self.data, **proposal, _PENDING_EV_RELEASE_RECOVERY: recovery})
                if is_current() and prior_values_are_current():
                    if require_durable:
                        # This final check authorizes the atomic commit. Later plan
                        # retirement cannot revoke an already agreed local deadline.
                        promotion_generation = self._mutation_generation
                        await self._store.async_save({**self.data, **proposal})
                        # Any newer ownership mutation supersedes this transaction.
                        admitted = prior_values_are_current()
                    else:
                        admitted = True
            finally:
                if not admitted:
                    self._mutation_generation += 1
                    recovery_generation = self._mutation_generation
                    await self._store.async_save(dict(self.data))
                    self._saved_generation = recovery_generation
            if not admitted:
                return False
            latest = self._mutation_generation == promotion_generation
            self.data.update(proposal)
            self._mutation_generation += 1
            # Legacy EV release hands the journal to the next ordinary flush.
            self._saved_generation = self._mutation_generation if require_durable and latest else promotion_generation
            if "ownership" in proposal:
                self._notify_ownership_listeners()
            return True

    async_publish_ev_release = async_publish_control_update

    async def async_save_command_rate_limits(self, limits: dict[str, Any]) -> None:
        """Persist command rate-limit timestamps."""
        await self._async_set_if_changed("command_rate_limits", limits)

    async def async_reanchor_export_attempts(self, now: datetime) -> None:
        """Persist the bounded export allowance before reopening command timing."""
        await self._async_set_if_changed("action_attempts", reanchor_export_attempts(budget_history(self.data), now))

    async def async_save_production(self, production: dict[str, Any]) -> None:
        """Persist production arming state."""
        await self._async_set_if_changed("production", production)

    def record_production(self, production: dict[str, Any]) -> None:
        """Stage changed readiness evidence without writing to disk."""
        jsonable = to_jsonable(production)
        if self.data.get("production") != jsonable:
            self.data["production"] = jsonable

    async def async_save_control_pause(self, pause: dict[str, Any]) -> None:
        """Persist active control pause state."""
        await self._async_set_if_changed("control_pause", pause)

    async def async_clear_ownership(self) -> None:
        """Clear planner-owned state for dry-run restore."""
        await self._async_set_if_changed("ownership", {})

    @contextmanager
    def defer_save(self) -> Iterator[None]:
        """Keep mutations in memory until the caller arranges a flush."""
        self._save_delay_depth += 1
        try:
            yield
        finally:
            self._save_delay_depth -= 1

    async def async_publish_plan[T](
        self, stage: Callable[[], T], is_current: Callable[[], bool],
    ) -> T | None:
        """Acknowledge a staged plan, then admit it for the next normal flush."""
        async with self._save_lock:
            if not is_current():
                return None
            previous, previous_calendar = self.data, self.calendar_plan
            self.data = dict(previous)
            try:
                result = stage()
                changes = {key: value for key, value in self.data.items() if previous.get(key) is not value}
                calendar = self.calendar_plan
            finally:
                self.data, self.calendar_plan = previous, previous_calendar
            if not is_current():
                return None
            generation = self._mutation_generation
            baseline = dict(previous)
            proposal = dict(changes)
            for key in _PUBLICATION_HISTORIES:
                if key in changes:
                    # Staging replaces the list and reuses unchanged record objects.
                    # Encode those records by their canonical list index in the proposal.
                    retained = {id(record): index for index, record in enumerate(baseline[key])}
                    proposal[key] = [retained.get(id(record), record) for record in changes[key]]
            # A restart between this write and admission can still load the
            # previous plan and readiness credit from the canonical fields.
            if calendar is not previous_calendar:
                self.pending_calendar_plan = calendar
            try:
                await self._store.async_save({**baseline, _PENDING_PLAN_PUBLICATION: proposal})
            finally:
                self.pending_calendar_plan = None
            self._saved_generation = generation
            if not is_current() or any(previous.get(key) is not baseline.get(key) for key in changes):
                # Preserve independent feedback and ownership mutations that
                # arrived during the save. Replan rather than overwrite them.
                return None
            previous.update(changes)
            self.calendar_plan = calendar
            self._mutation_generation += 1
            return result

    @asynccontextmanager
    async def async_delay_save(self) -> Any:
        """Coalesce multiple Store writes into one disk write."""
        try:
            with self.defer_save():
                yield
        finally:
            if self._save_delay_depth == 0 and self._is_dirty:
                await self._async_flush()

    async def _async_save(self) -> None:
        """Mark the current mutation dirty and persist it when not delayed."""
        self._mutation_generation += 1
        if self._save_delay_depth:
            return
        await self._async_flush()

    async def async_flush(self) -> None:
        """Force all observed mutations to durable storage."""
        await self._async_flush(force=True)

    async def async_flush_deferred(self) -> None:
        """Persist observed mutations, coalescing with any current batch."""
        await self._async_flush()

    async def _async_flush(self, *, force: bool = False) -> None:
        """Serialize Store writes until every observed mutation is durable."""
        if self._save_delay_depth and not force:
            # A batched caller must not queue behind disk I/O for a flush that
            # the outer scope already owns. Recheck after lock acquisition too.
            return
        async with self._save_lock:
            while self._is_dirty:
                if self._save_delay_depth and not force:
                    return
                generation = self._mutation_generation
                # Mutations replace top-level values. Snapshot the generation so
                # later changes trigger a separate write and acknowledgement.
                await self._store.async_save(dict(self.data))
                self._saved_generation = generation

    @property
    def _is_dirty(self) -> bool:
        """Return whether in-memory state is newer than the last successful save."""
        return self._saved_generation < self._mutation_generation

    async def _async_set_if_changed(self, key: str, value: Any) -> None:
        previous = self.data.get(key)
        # Equal climate histories already have their Store representation.
        jsonable = previous if key == "climate_engine" and previous == value else to_jsonable(value)
        if previous == jsonable:
            if self._is_dirty:
                await self._async_flush()
            return
        self.data[key] = jsonable
        if key == "ownership":
            self._notify_ownership_listeners()
        await self._async_save()

    def _notify_ownership_listeners(self) -> None:
        for listener in tuple(self._ownership_listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001 - entity listeners must not interrupt durable recovery.
                _LOGGER.exception("Error publishing planner ownership state")


def ai_decision_history(rows: list[Any]) -> list[dict[str, Any]]:
    """Allow only bounded local metadata through storage and diagnostics."""
    return [
        _ai_decision_row(row.get("at"), row.get("plan_id"), row["summary"])
        for row in rows[-AI_DECISION_HISTORY_LIMIT:]
        if isinstance(row, dict) and isinstance(row.get("summary"), dict)
    ]


def _ai_decision_row(at: Any, plan_id: Any, summary: dict[str, Any]) -> dict[str, Any]:
    from .ai_schedule import AUDIT_RATIONALES, MAX_ACTIONS

    def code(value: Any) -> str | None:
        return (value if isinstance(value, str) and len(value) <= 96
                and value.isascii() and value.isidentifier() else None)

    def stamp(value: Any) -> str | None:
        return value if isinstance(value, str) and len(value) <= 40 and instant(value) is not None else None

    actions = summary.get("actions")
    rationale = code(summary.get("rationale"))
    return {
        "at": stamp(at),
        "plan_id": plan_id if isinstance(plan_id, str) and len(plan_id) <= 128 else None,
        "summary": {
            "status": code(summary.get("status")) or "unknown",
            "health": code(summary.get("health")), "mode": code(summary.get("mode")),
            "change": code(summary.get("change")),
            "rationale": rationale if rationale in AUDIT_RATIONALES else None,
            "actions": [
                {"kind": code(action.get("kind")), "start": stamp(action.get("start")),
                 "end": stamp(action.get("end"))}
                for action in (actions[:MAX_ACTIONS] if isinstance(actions, list) else [])
                if isinstance(action, dict)
            ],
        },
    }


def _default_data() -> dict[str, Any]:
    return {
        "active_plan": None,
        "battery_export_history": [],
        "ai_decisions": [],
        "calendar_history": {},
        "execution_audit": [],
        "climate_audit": [],
        "audit_history_version": 1,
        "action_attempts": [],
        "ownership": {},
        "hvac_cycle": {},
        "restore_notification_failures": {},
        "overrides": [],
        "forecast_snapshots": [],
        "dry_run_comparisons": [],
        "ev_grid_reservation": {},
        "ev_charge_calibration": {},
        "ev_vehicle_session": {},
        "ev_vehicle_calibrations": {},
        "forecast_calibration": {},
        "built_in_load_forecast": {},
        "load_source_outage": {},
        "discovery": {},
        "command_rate_limits": {},
        "production": {},
        "control_pause": {},
        "thermal_model": {},
        "climate_engine": {},
        "preconditioning_history": {},
        "ai_recommendations": [],
        "ai_last_attempt": {},
    }


def _dispatch_time(value: Any) -> datetime | None:
    """Reject malformed or out-of-range persisted UTC timestamps."""
    try:
        return instant(value) if isinstance(value, str) else None
    except OverflowError:
        return None


_DISPATCH_STATES = ("requested", "pending", "confirmed", "observed", "cancelling")
_DISPATCH_REASONS = (
    "awaiting_readback", "device_readback", "terminal_readback", "withdrawn",
    "unverified_readback", "withdrawn_or_unsafe",
)


def dispatch_history(record: dict[str, Any]) -> list[dict[str, str]]:
    """Allow only bounded public transition metadata from the command journal."""
    rows = record.get("history")
    if not isinstance(rows, list):
        return []
    return [
        {"at": at.isoformat(), "end": end.isoformat(), "status": row["status"], "reason": row["reason"]}
        for row in rows[-100:]
        if isinstance(row, dict) and row.get("status") in (*_DISPATCH_STATES, *BATTERY_DISPATCH_TERMINAL)
        and row.get("reason") in _DISPATCH_REASONS and (at := _dispatch_time(row.get("at")))
        and (end := _dispatch_time(row.get("end")))
    ]


def _valid_discharge_request(request: dict[str, Any]) -> bool:
    """Accept only the exact command and mapped site formats written by Planner."""
    identity = request.get("identity")
    requested = _dispatch_time(request.get("requested"))
    end = _dispatch_time(request.get("end"))
    trade_end = _dispatch_time(request.get("trade_end"))
    return bool(
        isinstance(identity, dict)
        and all(isinstance(identity.get(k), str) for k in ("entity_id", "config_entry_id", "unique_id", "device_id"))
        and identity["config_entry_id"].strip() and identity["unique_id"].endswith("_export_limit")
        and identity["entity_id"].startswith(("select.", "sensor."))
        and isinstance(request.get("command_id"), str) and isinstance(request.get("site"), str)
        and re.fullmatch(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}", str(request.get("command_id")))
        and re.fullmatch(r"[0-9a-f]{64}", str(request.get("site")))
        and requested and end and trade_end and requested < end <= trade_end
        and trade_end - requested <= timedelta(minutes=5)
    )


def _recover_dispatch(raw: Any) -> dict[str, Any]:
    """Keep invalid evidence quarantined without breaking household planning."""
    if isinstance(raw, dict):
        if not raw:
            return {}
        request = raw.get("request")
        if _dispatch_time(raw.get("trade_end")):
            terminal = request is None and raw.get("status") in BATTERY_DISPATCH_TERMINAL
            active = (raw.get("status") in _DISPATCH_STATES
                      and isinstance(request, dict) and _valid_discharge_request(request)
                      and request["trade_end"] == raw["trade_end"] and request["end"] == raw.get("end"))
            if terminal or active:
                # The top-level event also reaches live sensor attributes.
                event = dispatch_history({"history": [raw]})
                return {**(event[0] if event else {}), "status": raw["status"], "trade_end": raw["trade_end"],
                        "end": raw["end"] if active else (event[0]["end"] if event else None),
                        "request": request, "history": dispatch_history(raw)}
        if raw.get("status") == "unresolved" and "retained" in raw:
            raw = raw["retained"]
    return {"status": "unresolved", "reason": "invalid_recovery_record", "retained": raw}


def _recover_schedule(raw: Any) -> dict[str, Any]:
    """Preserve malformed ownership evidence without exposing it to entities or treating it as idle."""
    if isinstance(raw, dict):
        if not raw:
            return {}
        if "retained" in raw:
            raw = raw["retained"]
        elif (isinstance(raw.get("original"), dict) and isinstance(raw.get("expected"), dict)
              and isinstance(raw.get("settings"), dict) and isinstance(raw.get("status"), str)
              and _valid_schedule_snapshot(raw) and _valid_schedule_operation(raw)):
            return raw
    return {"status": "recovering", "reason": "Invalid battery schedule recovery record",
            "rollback": True, "retained": raw}


def _valid_schedule_snapshot(journal: dict[str, Any]) -> bool:
    """Require canonical service fields before using an original record as a restore payload."""
    original = journal["original"]
    records = original.get("records")
    if not isinstance(records, dict) or not all(
        isinstance(original.get(k), str) and original[k].strip() for k in ("site", "zone")
    ):
        return False
    managed = "cfg" in journal["settings"]
    keys_required = {"grid", "profile", *LABEL} if managed else {"grid", "profile"}
    for settings in (original.get("settings"), journal["settings"]):
        if (not isinstance(settings, dict) or settings.keys() != keys_required
                or (managed and any(type(settings[key]) is not bool for key in LABEL))
                or not isinstance(settings["grid"], bool) or not isinstance(settings["profile"], str)
                or settings["profile"].strip().lower() in ("", "unknown", "unavailable")):
            return False
    site, zone = original["site"], original["zone"]
    try:
        rows = [{"enabled": True, **record, "schedule_id": ident, "timezone": zone, "schedule_status": "active"}
                for ident, record in records.items()]
        if inventory(site, zone, rows, original["settings"]) != original:
            return False
    except (KeyError, TypeError, ValueError):
        return False
    removed = journal.get("removed", [])
    restored = journal.get("restored", [])
    for keys, allowed in ((removed, records), (restored, removed),
                          (journal.get("superseded_settings", []), original["settings"]),
                          (journal.get("superseded_families", []), ("cfg", "rbd", "dtg"))):
        if (not isinstance(keys, list) or any(not isinstance(k, str) or k not in allowed for k in keys)
                or len(keys) != len(set(keys))):
            return False
    # Account for each expected ID exactly once. A service can reuse a
    # deleted ID, but a still-present original can never be planner-owned.
    remaining = dict(journal["expected"])
    owned = journal.get("owned")
    if isinstance(owned, str):
        if owned in records and owned not in removed:
            return False
        remaining.pop(owned, None)
    if managed and removed:
        return False
    if "borrowed" in journal:
        borrowed = journal["borrowed"]
        if (not managed or "owned" in journal or not isinstance(borrowed, str)
                or borrowed not in records or not isinstance(remaining.get(borrowed), dict)
                or records[borrowed].get("read_only") or (records[borrowed]["limit"] or 0) < 5
                or remaining[borrowed].get("enabled") is not records[borrowed]["enabled"]
                or remaining[borrowed].get("schedule_type") != records[borrowed]["schedule_type"]):
            return False
        remaining.pop(borrowed)
    superseded = journal.get("superseded_families", [])
    if superseded and not journal.get("manual"):
        return False
    for ident, row in records.items():
        if (ident != journal.get("borrowed") and row["schedule_type"] not in superseded
                and ident not in removed and remaining.pop(ident, None) != row):
            return False
    # Replacement IDs are assigned by Enphase. Match by value, preserving
    # multiplicity even if two original windows had identical fields.
    replacements = [row for row in remaining.values()
                    if not isinstance(row, dict) or row.get("schedule_type") not in superseded]
    for ident in restored:
        row = records[ident]
        if row["schedule_type"] in superseded:
            continue
        if row not in replacements:
            return False
        replacements.remove(row)
    return not replacements


def _valid_schedule_operation(journal: dict[str, Any]) -> bool:
    """Check current ownership and any pending writes that could establish it on readback."""
    owned = journal.get("owned")
    expected = journal["expected"]
    borrowed = journal.get("borrowed")
    managed = "cfg" in journal["settings"]
    active = borrowed or owned
    if "operation" in journal or "owned" in journal or borrowed:
        if (not isinstance(active, str) or not active
                or not _matches_schedule(journal.get("operation"), expected.get(active))):
            return False
    if "pending" not in journal:
        return True
    command = journal["pending"]
    if not isinstance(command, dict) or not _dispatch_time(journal.get("sent")):
        return False
    service = command.get("service")
    ident = command.get("schedule_id")
    if "restore" in command:
        restore = command["restore"]
        if managed:
            return bool(borrowed and borrowed == ident == restore and command == {
                "service": "update_schedule", "restore": ident, "schedule_id": ident,
                **fields(journal["original"]["records"][ident])})
        return bool(service == "add_schedule" and owned is None and isinstance(restore, str)
                    and restore in journal.get("removed", []) and restore not in journal.get("restored", [])
                    and command == {"service": service, "restore": restore, **journal["original"]["records"][restore]})
    if service == "delete_schedule":
        return bool(isinstance(ident, str) and ident in expected and (
            ident == owned or (not managed and owned is None and ident not in journal.get("removed", [])
                               and ident in journal["original"]["records"]
                               and expected[ident] == journal["original"]["records"][ident])))
    if service == "update_schedule":
        if managed:
            records = journal["original"]["records"]
            return bool(active is None and command.get("borrow") is True and isinstance(ident, str)
                        and ident in records and expected.get(ident) == records[ident]
                        and not records[ident].get("read_only") and (records[ident]["limit"] or 0) >= 5
                        and records[ident]["schedule_type"] == command.get("schedule_type")
                        and not journal["settings"][command["schedule_type"]]
                        and _matches_schedule(command.get("operation"), command))
        return bool(owned and ident == owned and _matches_schedule(command.get("operation"), command))
    if service == "add_schedule":
        return bool(active is None and not command.get("borrow") and (managed or not expected)
                    and _matches_schedule(command.get("operation"), command))
    if managed and isinstance(service, str) and service in LABEL:
        return type(command.get("value")) is bool
    return service in ("profile", "grid")


def _matches_schedule(operation: Any, record: Any) -> bool:
    """The owned operation must describe the exact weekly record eligible for removal."""
    if not isinstance(operation, dict) or not isinstance(record, dict):
        return False
    start, end = _dispatch_time(operation.get("start")), _dispatch_time(operation.get("end"))
    return bool(start and end and start < end and operation.get("schedule_type") in ("cfg", "dtg", "rbd")
                and type(operation.get("limit")) is int and isinstance(operation.get("gain"), (int, float))
                and operation.keys() >= set(FIELDS) and record.keys() >= set(FIELDS)
                and fields(operation) == fields(record))


def _normalize_loaded_data(loaded: dict[str, Any]) -> dict[str, Any]:
    data = _default_data()
    loaded = _retained_ev_release_data(loaded)
    data.update(loaded)
    if "battery_schedule" in data:
        data["battery_schedule"] = _recover_schedule(data["battery_schedule"])
    if "battery_dispatch" in data:
        data["battery_dispatch"] = _recover_dispatch(data["battery_dispatch"])
    data.pop(_PENDING_PLAN_PUBLICATION, None)
    data.pop(_PENDING_EV_RELEASE, None)
    data.pop(_PENDING_EV_RELEASE_RECOVERY, None)
    data.pop("haeo_runs", None)
    data.pop("trip_history", None)
    data["execution_audit"] = [_audit_entry(record) for record in audit_records(loaded)][-EXECUTION_AUDIT_LIMIT:]
    data["action_attempts"] = recent_attempts(
        loaded["action_attempts"] if isinstance(loaded.get("action_attempts"), list) else audit_records(loaded),
        datetime.now(UTC),
    )
    data["climate_audit"] = climate_audit_records(data, datetime.now(UTC))
    data["audit_history_version"] = 1
    data.pop("outcomes", None)
    for key in _LIST_FIELDS:
        if not isinstance(data.get(key), list):
            data[key] = []
    data["ai_decisions"] = ai_decision_history(data["ai_decisions"])
    from .vehicle_runtime import normalize_vehicle_settings

    normalize_vehicle_settings(data)
    for key in _DICT_FIELDS:
        if not isinstance(data.get(key), dict):
            data[key] = {}
    if data.get("calendar_history"):
        data["calendar_history"] = normalize_calendar_history(data["calendar_history"], datetime.now(UTC))
    if "ev_telemetry" in data and not isinstance(data["ev_telemetry"], dict):
        data["ev_telemetry"] = {"version": 1, "budget_uncertain": True}
    active_plan = data.get("active_plan")
    if active_plan is not None and not isinstance(active_plan, dict):
        data["active_plan"] = None
    elif isinstance(active_plan, dict):
        actions = active_plan.get("actions")
        if isinstance(actions, list):
            normalized_actions = []
            for action in actions:
                if not isinstance(action, dict):
                    normalized_actions.append(action)
                    continue
                normalized_action = dict(action)
                normalized_action.pop("requires_haeo_plan_id", None)
                normalized_actions.append(normalized_action)
            active_plan = dict(active_plan)
            active_plan["actions"] = normalized_actions
            data["active_plan"] = active_plan
    return data


def _retained_ev_release_data(data: dict[str, Any]) -> dict[str, Any]:
    """Use the pre-release evidence if the process stopped before promotion was confirmed."""
    recovery = data.get(_PENDING_EV_RELEASE_RECOVERY)
    if not isinstance(recovery, dict):
        return data
    retained = dict(data)
    for key in _CONTROL_RECOVERY_FIELDS:
        if key not in recovery:
            continue
        if recovery[key] is None:
            retained.pop(key, None)
        else:
            retained[key] = recovery[key]
    return retained


def _climate_event_signature(event: dict[str, Any]) -> dict[str, Any]:
    """Deduplicate identical retry effects without collapsing distinct readbacks."""
    signature = {
        key: value
        for key, value in event.items()
        if key not in {"version", "first_at", "last_at", "occurrence_count", "context_id", "transaction_id"}
    }
    if isinstance(signature.get("outcome"), dict):
        signature["outcome"] = {
            key: value
            for key, value in signature["outcome"].items()
            if key not in {"attempted_at", "plan_id", "action_id"}
        }
    return signature


def _climate_audit_controls(values: dict[str, Any]) -> dict[str, Any]:
    """Retain only bounded climate control readbacks, including per-entity states."""
    controls = {
        "power",
        "mode",
        "hvac_mode",
        "temperature",
        "target_temperature",
        "target_temp_low",
        "target_temp_high",
        "min_temp",
        "max_temp",
        "fan_mode",
        "swing_mode",
        "preset_mode",
        "stop_actions",
        "phase",
        "daikin_climate_entity",
        "lifecycle_id",
        "configuration_identity",
        "phase_transition_reason",
        "period_start",
        "period_end",
        "precondition_end",
        "baseline_price",
        "precondition_target",
        "coast_target",
        "projected_precondition_end_temperature",
        "economic_policy_version",
        "released_until",
        "release_reason",
        "suppress_automations",
        "release_automations",
        "climate_policy",
    }
    return {
        field: climate_storage_value(setting)
        for field, setting in list(values.items())[:100]
        if (field in controls or field.startswith(("climate.", "switch.", "input_boolean.", "automation.", "timer.")))
        and (setting is None or isinstance(setting, str | bool | int | float))
    }


def _climate_audit_outcome(entry: dict[str, Any]) -> dict[str, Any]:
    """Preserve the public outcome schema without retaining arbitrary payload maps."""
    outcome = {
        key: entry.get(key)
        for key in (
            "attempted_at",
            "plan_id",
            "action_id",
            "asset",
            "kind",
            "result",
            "reason",
            "service_target",
        )
    }
    for key in ("pre_state", "post_state"):
        outcome[key] = _climate_audit_controls(entry.get(key, {}))
    if isinstance(entry.get("desired_state"), dict):
        outcome["desired_state"] = _climate_audit_controls(entry["desired_state"])
    if isinstance(entry.get("command_sent"), bool):
        outcome["command_sent"] = entry["command_sent"]
    if issues := outcome_capability_issues(entry):
        outcome["capability_issues"] = issues
    return outcome


def climate_audit_records(data: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    """Read bounded, supported climate evidence within the thirty-day retention window."""
    raw = data.get("climate_audit", [])
    if not isinstance(raw, list):
        return []
    return [
        record
        for record in raw
        if isinstance(record, dict)
        and record.get("version", 1) == 1
        and (stamp := instant(record.get("last_at"))) is not None
        and now - timedelta(days=30) <= stamp <= now
    ][-100:]


def audit_records(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Read canonical history, accepting outcome-only stores during migration."""
    audit = data.get("execution_audit")
    records = [item for item in audit if isinstance(item, dict)] if isinstance(audit, list) else []
    if records:
        return records
    legacy = data.get("outcomes")
    return [item for item in legacy if isinstance(item, dict)] if isinstance(legacy, list) else []


def _audit_entry(outcome: ActionOutcome | dict[str, Any]) -> dict[str, Any]:
    """Return a compact, redacted execution audit entry."""
    entry = to_jsonable(outcome)
    audit = {
        "attempted_at": entry.get("attempted_at"),
        "plan_id": entry.get("plan_id"),
        "action_id": entry.get("action_id"),
        "asset": entry.get("asset"),
        "kind": entry.get("kind"),
        "result": entry.get("result"),
        "reason": entry.get("reason"),
        "service_target": entry.get("service_target"),
        "pre_state": _bounded_mapping(entry.get("pre_state")),
        "post_state": _bounded_mapping(entry.get("post_state")),
    }
    if isinstance(entry.get("command_sent"), bool):
        audit["command_sent"] = entry["command_sent"]
    if isinstance(entry.get("ev_start_dispatched_at"), str):
        audit["ev_start_dispatched_at"] = entry["ev_start_dispatched_at"]
    if entry.get("decision_source") == "ai":
        audit["decision_source"] = "ai"
        # Keep local attribution even after the desired-state map is compacted.
        desired = entry.get("desired_state")
        if entry.get("planning_source") == "local_tariff" or (
            isinstance(desired, dict) and desired.get(AI_ESTIMATED_PRECONDITIONING) is True
        ):
            audit["planning_source"] = "local_tariff"
    if issues := outcome_capability_issues(entry):
        audit["capability_issues"] = issues
    if isinstance(entry.get("desired_state"), dict):
        audit["desired_state"] = _bounded_mapping(entry["desired_state"])
    if "occurrence_count" in entry:
        count = entry["occurrence_count"]
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            audit["occurrence_count"] = count
    if isinstance(entry.get("last_attempted_at"), str):
        audit["last_attempted_at"] = entry["last_attempted_at"]
    return audit


def _same_audit_outcome(previous: object, current: object) -> bool:
    """Return whether adjacent audit outcomes carry the same decision."""
    if not isinstance(previous, dict) or not isinstance(current, dict):
        return False
    # Generated plan/action identifiers and timestamps do not change the
    # material execution decision and must not defeat coalescing.
    keys = (
        "asset",
        "kind",
        "decision_source",
        "planning_source",
        "desired_state",
        "result",
        "reason",
        "service_target",
        "pre_state",
        "post_state",
        "ev_start_dispatched_at",
    )
    return all(previous.get(key) == current.get(key) for key in keys)


def _deduplicable_outcome(value: object) -> bool:
    """Return whether repeated outcomes are safe to coalesce."""
    return (isinstance(value, dict) and value.get("result") == "skipped"
            and value.get("ev_start_dispatched_at") is None)


def _same_dry_run_comparison(previous: object, current: object) -> bool:
    """Return whether adjacent dry-run comparisons are materially identical."""
    if not isinstance(previous, dict) or not isinstance(current, dict):
        return False
    return _dry_run_signature(previous) == _dry_run_signature(current)


def _dry_run_signature(item: dict[str, Any]) -> dict[str, Any]:
    """Return material dry-run data without generated IDs and timestamps."""
    next_action = item.get("next_action")
    if isinstance(next_action, dict):
        normalized_action: object = {
            key: next_action.get(key)
            for key in (
                "asset",
                "kind",
                "desired_state",
                "hard_constraints",
                "reason_codes",
                "expected_cost_delta",
                "confidence",
            )
        }
    else:
        normalized_action = next_action
    recent_outcomes = item.get("recent_outcomes")
    normalized_outcomes = []
    if isinstance(recent_outcomes, list):
        for outcome in recent_outcomes:
            if not isinstance(outcome, dict):
                continue
            normalized_outcomes.append(
                {
                    key: outcome.get(key)
                    for key in (
                        "asset",
                        "kind",
                        "desired_state",
                        "result",
                        "reason",
                        "service_target",
                        "pre_state",
                        "post_state",
                    )
                }
            )
    return {
        "planned_action_count": item.get("planned_action_count"),
        "next_action": normalized_action,
        "estimated_daily_cost": item.get("estimated_daily_cost"),
        "recent_outcomes": normalized_outcomes,
    }


def _bounded_mapping(value: object) -> dict[str, Any]:
    """Bound stored state maps so audit entries stay compact."""
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in list(value.items())[:12]}


def _retain_by_time(records: list[Any], *, hours: int, hard_cap: int) -> list[dict[str, Any]]:
    """Retain timestamped records for a duration with a defensive hard cap."""
    records = [item for item in records if isinstance(item, dict)]
    timestamps = [_record_timestamp(item) for item in records]
    valid = [item for item in timestamps if item is not None]
    if not valid:
        return records[-hard_cap:]
    cutoff = max(valid) - timedelta(hours=hours)
    retained = [
        item for item, timestamp in zip(records, timestamps, strict=True) if timestamp is None or timestamp >= cutoff
    ]
    return retained[-hard_cap:]


def _upsert_latest_time_bucket(
    records: list[Any],
    item: dict[str, Any],
    *,
    minutes: int,
) -> list[Any]:
    """Keep only the latest record in a fixed UTC time bucket."""
    if not records:
        return [item]
    previous_timestamp = _record_timestamp(records[-1])
    current_timestamp = _record_timestamp(item)
    if previous_timestamp is None or current_timestamp is None:
        return [*records, item]
    bucket_seconds = max(int(minutes), 1) * 60
    if int(previous_timestamp.timestamp()) // bucket_seconds != int(current_timestamp.timestamp()) // bucket_seconds:
        return [*records, item]
    return [*records[:-1], item]


def _inherit_forecast_bucket_metadata(
    records: list[Any],
    item: dict[str, Any],
    *,
    minutes: int,
) -> dict[str, Any]:
    """Carry bounded plan provenance and completed AI data across bucket replacement."""
    if not records or not isinstance(records[-1], dict):
        return item
    previous = records[-1]
    previous_timestamp = _record_timestamp(previous)
    current_timestamp = _record_timestamp(item)
    if previous_timestamp is None or current_timestamp is None:
        return item
    bucket_seconds = max(int(minutes), 1) * 60
    if int(previous_timestamp.timestamp()) // bucket_seconds != int(current_timestamp.timestamp()) // bucket_seconds:
        return item

    updated = dict(item)
    current_plan_id = str(item.get("plan_id") or "")
    previous_bucket_plan_ids = previous.get("bucket_plan_ids", [])
    bucket_plan_ids = (
        [
            str(plan_id)
            for plan_id in previous_bucket_plan_ids
            if str(plan_id) and str(plan_id) != current_plan_id
        ]
        if isinstance(previous_bucket_plan_ids, list)
        else []
    )
    previous_plan_id = str(previous.get("plan_id") or "")
    if previous_plan_id and previous_plan_id != current_plan_id:
        bucket_plan_ids.append(previous_plan_id)
    if bucket_plan_ids:
        updated["bucket_plan_ids"] = list(dict.fromkeys(bucket_plan_ids))[-12:]

    bucket_actions = _merge_forecast_bucket_actions(
        previous.get("actions"),
        updated.get("actions"),
    )
    if bucket_actions:
        updated["actions"] = bucket_actions

    bucket_trip_history = _merge_forecast_bucket_trip_history(
        previous.get("trip_history"),
        updated.get("trip_history"),
    )
    if bucket_trip_history:
        updated["trip_history"] = bucket_trip_history

    previous_ai = previous.get("ai")
    if not updated.get("ai") and isinstance(previous_ai, dict) and previous_ai:
        updated["ai"] = previous_ai
        updated["ai_plan_id"] = str(previous.get("ai_plan_id") or previous_plan_id)
    return updated


def _merge_forecast_bucket_actions(previous: Any, current: Any) -> list[dict[str, Any]]:
    """Retain bounded, materially distinct action evidence within one forecast bucket."""
    actions: list[dict[str, Any]] = []
    signatures: list[dict[str, Any]] = []
    previous_actions = previous if isinstance(previous, list) else []
    current_actions = current if isinstance(current, list) else []
    for raw_action in [*previous_actions, *current_actions]:
        if not isinstance(raw_action, dict):
            continue
        action = dict(raw_action)
        signature = {
            key: action.get(key)
            for key in (
                "asset",
                "kind",
                "desired_state",
                "hard_constraints",
                "reason_codes",
                "expected_cost_delta",
                "confidence",
            )
        }
        try:
            existing_index = signatures.index(signature)
        except ValueError:
            signatures.append(signature)
            actions.append(action)
        else:
            actions[existing_index] = action
    if len(actions) <= 12:
        return actions
    selected_indexes = set(
        sorted(
            range(len(actions)),
            key=lambda index: (_forecast_action_retention_priority(actions[index]), index),
        )[-12:]
    )
    return [action for index, action in enumerate(actions) if index in selected_indexes]


def _forecast_action_retention_priority(action: dict[str, Any]) -> int:
    """Prioritize scarce or active EV allocation evidence during bucket compaction."""
    desired_state = action.get("desired_state")
    if not isinstance(desired_state, dict):
        return 0
    allocated_slots = desired_state.get("allocated_slots")
    if not isinstance(allocated_slots, list):
        return 0
    if any(
        isinstance(slot, dict)
        and isinstance(slot.get("import_price"), int | float)
        and not isinstance(slot.get("import_price"), bool)
        and slot["import_price"] < 0
        for slot in allocated_slots
    ):
        return 2
    return 1 if desired_state.get("charging_required_now") and allocated_slots else 0


def _merge_forecast_bucket_trip_history(previous: Any, current: Any) -> dict[str, Any]:
    """Preserve one successful Recorder import summary across later bucket refreshes."""
    previous_summary = dict(previous) if isinstance(previous, dict) else {}
    current_summary = dict(current) if isinstance(current, dict) else {}
    if not previous_summary:
        return current_summary
    if not current_summary:
        return previous_summary
    previous_imported = previous_summary.get("recorder_import_reason") == "recorder_imported"
    current_imported = current_summary.get("recorder_import_reason") == "recorder_imported"
    if previous_imported and not current_imported:
        merged = previous_summary
        merged["latest_recorder_import_reason"] = current_summary.get("recorder_import_reason")
    else:
        merged = current_summary
    record_counts = [
        value
        for value in (previous_summary.get("record_count"), current_summary.get("record_count"))
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0
    ]
    merged["record_count"] = max(record_counts, default=0)
    return merged


def _record_timestamp(record: Any) -> datetime | None:
    """Return a normalized record timestamp from supported audit fields."""
    if not isinstance(record, dict):
        return None
    value = record.get("created_at", record.get("attempted_at"))
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
