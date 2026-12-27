"""Task lifecycle boundary; coordinator retains mutable state and lock authority."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any

from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .const import EV_RESERVATION_EXTERNAL_BASELINE
from .notifications import cancel_deferred_notifications_for_entry

if TYPE_CHECKING:
    from .coordinator import EnergyPlannerCoordinator

_LOGGER = logging.getLogger(__name__)


def core_stopping(hass: HomeAssistant) -> bool:
    """Identify whole-system shutdown, including the final storage write."""
    return getattr(hass, "state", CoreState.running) in {
        CoreState.stopping, CoreState.final_write, CoreState.stopped,
    }


async def async_finish_runtime_cleanup(cleanup: asyncio.Task[Any]) -> bool:
    """Drain recovery writes and report cancellation of the waiting caller."""
    cancelled = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            cancelled = True
    cleanup.result()
    return cancelled


@callback
def _async_create_listener_task(
    self: EnergyPlannerCoordinator, coroutine: Coroutine[Any, Any, Any],
) -> asyncio.Task[Any] | None:
    """Own listener jobs until they reach a safe teardown boundary."""
    if getattr(self, "_tearing_down", False):
        coroutine.close()
        return None
    task = self.hass.async_create_task(coroutine)
    self._listener_tasks.add(task)
    task.add_done_callback(self._listener_tasks.discard)
    return task


def _begin_shutdown(self: EnergyPlannerCoordinator) -> None:
    """Stop new coordinator work while preserving an in-flight command."""
    # A refresh task may already be queued even after its timer/listener is
    # cancelled. Suppress its eventual commit until setup is resumed.
    self._tearing_down = True
    if wake := getattr(self, "_battery_wake", None):
        wake()
        self._battery_wake = None
    self._production_arm_request = None
    if "history_training" in self.__dict__:
        self.history_training.stop()
    cancel_deferred_notifications_for_entry(
        self.hass, getattr(getattr(self, "entry", None), "entry_id", None)
    )
    self._clear_ev_auto_start_compensation()
    ev_deadline_cancel = getattr(self, "_ev_allocation_cancel", None)
    if ev_deadline_cancel is not None:
        ev_deadline_cancel()
        self._ev_allocation_cancel = None
    ev_capacity_work = getattr(self, "_ev_capacity_work", None)
    if ev_capacity_work is not None and ev_capacity_work.refresh_request is not None:
        # A debounced refresh or published EV capacity plan can still be pending.
        ev_capacity_work.refresh_needed = True
    if self._debounce_cancel is not None:
        self._debounce_cancel()
        self._debounce_cancel = None
    self._queued_direct_refresh = None
    if (cancel := getattr(self, "battery_check_cancel", None)) is not None:
        cancel()
        self.battery_check_cancel = None
    if self._boundary_cancel is not None:
        self._boundary_cancel()
        self._boundary_cancel = None
    self._planning_boundary_at = None
    tariff_cancel = getattr(self, "_tariff_retry_cancel", None)
    if tariff_cancel is not None:
        tariff_cancel()
        self._tariff_retry_cancel = None
    self._tariff_retry_at = None
    self._tariff_retry_window_end = None
    self._tariff_retry_last_requested_at = None
    export_cancel = getattr(self, "_export_boundary_cancel", None)
    if export_cancel is not None:
        export_cancel()
        self._export_boundary_cancel = None
    self._export_boundary_at = None
    self._export_boundary_fire_at = None
    self._export_boundary_followup_due = False
    export_retry_cancel = getattr(self, "_export_retry_cancel", None)
    if export_retry_cancel is not None:
        export_retry_cancel()
        self._export_retry_cancel = None
        self._export_retry_at = None
    ai_task = getattr(self, "_ai_advice_task", None)
    if ai_task is not None and not ai_task.done():
        ai_task.cancel()
    self._ai_advice_task = None
    if (ai_planning := self.__dict__.get("ai_planning")) is not None:
        # Provider work has no command authority after stop. Device shutdown
        # must still complete if an integration suppresses task cancellation.
        if (provider_task := ai_planning.stop()) is not None:
            self._listener_tasks.discard(provider_task)
    self._ai_export_admission = None
    # Device execution may already have changed external state and still be
    # confirming, rolling back, or persisting ownership. Let that single
    # transaction reach its safe boundary; lifecycle cleanup explicitly
    # awaits it after this method has prevented any newer work from running.
    self._pending_plan_execution = None
    self._deferred_plan_execution = None
    recovery_task = getattr(self, "_startup_auto_recovery_task", None)
    if recovery_task is not None and not recovery_task.done():
        recovery_task.cancel()
    self._startup_auto_recovery_task = None
    recovery_start_unsub = getattr(self, "_startup_auto_recovery_start_unsub", None)
    if recovery_start_unsub is not None:
        recovery_start_unsub()
    self._startup_auto_recovery_start_unsub = None
    self._startup_auto_recovery_authorized = False
    if hasattr(self, "executor"):
        self.executor.notification_grace_until = None
    while self._unsub_listeners:
        self._unsub_listeners.pop()()


async def async_wait_for_plan_execution(self: EnergyPlannerCoordinator) -> None:
    """Drain execution and entry-owned jobs without cancelling device transactions."""
    tasks = set(self._listener_tasks)
    execution_task = getattr(self, "_plan_execution_task", None)
    if execution_task is not None:
        tasks.add(execution_task)
    reconciliation_task = getattr(self, "_export_reconcile_task", None)
    if reconciliation_task is not None:
        tasks.add(reconciliation_task)
    if not tasks:
        return
    results = await asyncio.gather(*(asyncio.shield(task) for task in tasks), return_exceptions=True)
    for result in results:
        if isinstance(result, Exception):
            _LOGGER.error("Unexpected failure while awaiting entry task shutdown", exc_info=result)


async def async_wait_for_refresh_shutdown(self: EnergyPlannerCoordinator) -> None:
    """Drain export reconciliation and planning before final unload restoration."""
    if self.hvac_handoff_unresolved:
        try:
            await self.async_retry_initial_hvac_handoff()
        except (OSError, HomeAssistantError):
            _LOGGER.exception("Could not save manual HVAC supersession from setup")
    # Refresh reconciliation runs outside the planner lock. Drain its durable
    # writes as well, using the same command-then-planner order as operator work.
    async with self._command_lock:
        async with self._planner_lock:
            if self.hvac_handoff_unresolved:
                try:
                    await self._async_persist_runtime_hvac_supersessions()
                except (OSError, HomeAssistantError):
                    _LOGGER.exception("Could not save manual HVAC supersession before unload")
            if getattr(self, "_calendar_feedback_flush_needed", False):
                await self._async_flush_calendar_feedback()
            if getattr(self, "_failed_startup_restore_flush_needed", False):
                await self.store.async_flush()
                self._failed_startup_restore_flush_needed = False
            reservation = getattr(getattr(self, "store", None), "data", {}).get("ev_grid_reservation", {})
            if (
                reservation.get(EV_RESERVATION_EXTERNAL_BASELINE) is True
                and self.executor.release_stopped_external_ev_grid_capacity()
            ) or getattr(self, "_ev_capacity_flush_needed", False):
                await self._async_flush_ev_capacity_feedback()
