"""Single-flight AI request scheduling and lifetime of decision authority."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .ai_schedule import InvalidScheduleReply, Schedule, ScheduleError, async_request_schedule
from .const import (
    CONF_AI_PLANNING_MIN_INTERVAL,
    CONF_AI_PLANNING_PROVIDER,
    CONF_AI_PLANNING_REFRESH_INTERVAL,
    CONF_AI_TIMEOUT_SECONDS,
)
from .models import DecisionContext, InputHealth

# Provider failures, arbitrary exception text and device-specific errors stay local.
_TRANSIENT_FAILURES = {"ai_provider_unavailable", "ai_provider_failed", "ai_timeout"}
_REJECTIONS = {
    "ai_action_forecast_gap", "ai_ev_outside_charging_window", "ai_ev_power_unavailable",
    "ai_ev_target_reached_or_invalid", "ai_ev_price_limit", "ai_hvac_recovery_coverage",
    "ai_hvac_trajectory_unproven", "ai_export_cooldown", "grid_export_limit_exceeded",
    "grid_import_limit_exceeded", "ai_export_tariff_mismatch", "ai_battery_takeover_unproven",
    "ai_control_window_reserved", "ai_target_no_longer_available", "ai_action_dwell", "ai_ev_dwell",
    "ai_execution_window_elapsed", "ai_overlapping_actions", "ai_action_outside_horizon",
    "ai_invalid_temperature", "ai_invalid_setting", "ai_unsupported_target", "ai_invalid_time",
    "ai_invalid_response", "ai_invalid_action_count", "ai_invalid_action", "ai_invalid_version",
    "ai_invalid_rationale", "ai_invalid_outcome", "hvac_min_cycle_active", "hvac_comfort_not_valid_for_suppression",
    "hvac_equipment_compensation_invalid", "hvac_comfort_bounds_unavailable", "hvac_target_outside_comfort_bounds",
    "hvac_cooling_need_unproven", "hvac_heating_need_unproven", "hvac_action_not_allowed_while_away",
    "manual_hvac_override_active", "ai_hvac_release_hold", "ai_hvac_maximum_lead",
}


@dataclass(frozen=True, slots=True)
class Decision:
    """A response retained only in this runtime, with local validity evidence."""

    revision: int
    schedule: Schedule
    expires: datetime

    def for_revalidation(self, revision: int, *deadlines: datetime) -> Decision:
        """Reissue the schedule without extending its original expiry."""
        return Decision(revision, self.schedule, min((self.expires, *deadlines)))


class AIPlanningRuntime:
    """Keep provider waits and admission separate from the command and planner locks."""

    def __init__(
        self, hass: HomeAssistant, spawn: Callable[[Coroutine[Any, Any, None]], asyncio.Task[None] | None],
        refresh: Callable[[], None],
    ) -> None:
        self.hass = hass
        self.spawn = spawn
        self.refresh = refresh
        self.identity: str | None = None
        self._projection_identity: str | None = None
        self._targets: dict[str, str] = {}
        self._health: InputHealth | None = None
        self.decision: Decision | None = None
        self.published: Decision | None = None
        self._revalidating: Decision | None = None
        self._previous: Schedule | None = None
        self._last_rejection: str | None = None
        self.pending = False
        self.closed = False
        self.provider = ""
        self.status = "ai_waiting"
        self._sequence = 0
        self._requested_identity: str | None = None
        self._last_call = -float("inf")
        self._failures = 0
        self._next_attempt = float("inf")
        self._manual = False
        self._task: asyncio.Task[None] | None = None
        self._response_ready: asyncio.Event | None = None

    def stop(self) -> asyncio.Task[None] | None:
        """Cancel only the provider wait during entry teardown."""
        self.closed = True
        self.reset("ai_disabled")
        if self._response_ready is not None:
            self._response_ready.set()
        if self._task is not None:
            self._task.cancel()
        return self._task

    @property
    def revalidation_pending(self) -> bool:
        """A previously published schedule still needs a new local commit."""
        return self._revalidating is not None and self._revalidating.expires > dt_util.utcnow()

    @property
    def _revalidation_source(self) -> Decision | None:
        """Only a previously published schedule can be checked again."""
        return self.published or self._revalidating

    def _clear_decisions(self) -> None:
        self.decision = None
        self.published = None
        self._revalidating = None

    def reset(self, status: str) -> None:
        """Retire authority and ignore any outstanding request's result."""
        self.identity = None
        self._projection_identity = None
        self._clear_decisions()
        if status == "ai_disabled":
            self._previous = self._last_rejection = None
        self.status = status
        self._next_attempt = float("inf")
        self._sequence += 1

    def discard_tariff_capture(self) -> None:
        """Fence stale work but retain the schedule for a fresh comparison."""
        source = self._revalidation_source
        strict_identity = self._projection_identity
        self.reset("ai_waiting")
        if source is not None:
            # The request identity stays unset, forcing consider() to compare
            # the full policy, eligibility and expiry before another projection.
            self._projection_identity = strict_identity
            self._revalidating = source.for_revalidation(self._sequence)

    def request_replan(self) -> None:
        """Let Replan request the next call within the configured limit."""
        self._manual = True

    async def async_wait_for_response(self) -> bool:
        """Let startup validation await an existing bounded request outside locks."""
        if (ready := self._response_ready) is not None:
            await ready.wait()
        return self.decision is not None and self.valid(self.decision.revision, dt_util.utcnow())

    def reject(self, reason: str, *, retry_after_minutes: int | None = None) -> None:
        """Discard authority and use the minimum retry interval for a locally rejected proposal."""
        self._clear_decisions()
        self._last_rejection = reason if reason in _REJECTIONS else None
        self.status = reason
        if retry_after_minutes is None:
            self._failures = min(self._failures + 1, 5)
            return
        self._failures = 0
        self.request_replan()
        self._next_attempt = self._last_call + retry_after_minutes * 60

    def reject_projection(
        self, decision: Decision | None, reason: str, *, retry_after_minutes: int | None = None,
    ) -> None:
        """Discard a failed local check without rejecting a newer provider reply."""
        if self.decision is decision:
            if self._failures and decision is self._revalidation_source:
                # A local rejection must not shorten an existing outage backoff.
                self._clear_decisions()
            else:
                self.reject(reason, retry_after_minutes=retry_after_minutes)
            return
        self._revalidating = None
        if self.published is decision:
            self.published = None

    def _request_failed(self, reason: str) -> None:
        """Keep the original lease and publication state through transient failures."""
        published, draft = self.published, self._revalidating
        previous = self._revalidation_source
        self.reject(reason)
        if reason in _TRANSIENT_FAILURES and previous is not None and previous.expires > dt_util.utcnow():
            self.decision = previous
            self.published, self._revalidating = published, draft

    def valid(self, revision: Any, now: datetime, *, published_only: bool = False) -> bool:
        decisions = (self.published,) if published_only else (self.published, self.decision, self._revalidating)
        return any(result is not None and result.revision == revision and now < result.expires for result in decisions)

    def wake_at(self, now: datetime) -> datetime | None:
        """Return the next attempt or authority expiry for the entry timer."""
        deadlines = []
        for result in (self.decision, self.published):
            if result is not None and result.expires > now:
                deadlines.append(result.expires)
        if not self.pending and self._next_attempt != float("inf"):
            remaining = self._next_attempt - monotonic()
            if remaining > 0:
                deadlines.append(now + timedelta(seconds=remaining))
        return min(deadlines, default=None)

    def eligibility_matches(self, targets: dict[str, str], health: InputHealth) -> bool:
        """Require unchanged device eligibility even when the provider is offline."""
        return self._targets == targets and self._health == health

    def publication_change(self, identity: str | None, targets: dict[str, str], health: InputHealth) -> str | None:
        """Classify the previous publication before the refresh changes its eligibility."""
        if self.published is None:
            return None
        if not self.eligibility_matches(targets, health):
            return "eligibility_changed"
        return "inputs_changed" if self.identity != identity else None

    def offline_decision(
        self, identity: str | None, provider: str, targets: dict[str, str], health: InputHealth, now: datetime,
    ) -> Decision | None:
        """Reuse only an unexpired publication with unchanged authority during an outage."""
        if (self.published is not None and self.published.expires > now
                and identity and self.identity == identity and self.provider == provider
                and self.eligibility_matches(targets, health)):
            return self.published
        return None

    def consider(
        self, identity: str | None, context: DecisionContext, options: dict[str, Any],
        targets: dict[str, str], end: datetime, now: datetime, *, evidence_until: datetime | None = None,
        request_allowed: bool = True,
        projection_identity: str | None = None,
    ) -> Decision | None:
        """Start eligible work and return a still-valid decision for projection."""
        if self.closed:
            self.reset("ai_disabled")
            return None
        if not targets:
            self.reset("ai_no_eligible_inputs")
            return None
        if identity is None:
            self.reset("ai_input_fingerprint_unavailable")
            return None
        if end <= now:
            self.reset("ai_forecast_horizon_expired")
            return None
        if self._revalidating is not None and self._revalidating.expires <= now:
            self._revalidating = None
        # A newer reading can supersede a local check before its Store commit.
        # Its schedule came from a publication, but the draft cannot dispatch.
        previous = self._revalidation_source
        has_current_publication = self.published is not None and self.decision is self.published and not self.pending
        if self.identity != identity:
            reproject = (
                projection_identity is not None and projection_identity == self._projection_identity
                and self.eligibility_matches(targets, context.input_health)
                and context.input_health == InputHealth.HEALTHY
                and self.provider == options[CONF_AI_PLANNING_PROVIDER]
            )
            self.reset("ai_waiting")
            self.identity = identity
            if reproject and previous is not None:
                # Retire the old revision before projection. Only a new, fully
                # validated commit can authorize a command, within the old lease.
                draft = previous.for_revalidation(self._sequence, end, evidence_until or end)
                if draft.expires > now:
                    self.decision = self._revalidating = draft
                    self.request_replan()
        elif self._targets and not self.eligibility_matches(targets, context.input_health):
            # A newly available export control cannot authorize an export
            # command on the old plan. Reproject its original actions only.
            export_returned = (
                self._health in (InputHealth.DEGRADED, InputHealth.HEALTHY)
                and context.input_health == InputHealth.HEALTHY
                and "export_limit" not in self._targets
                and targets == {**self._targets, "export_limit": "export"}
                and has_current_publication
            )
            if not export_returned:
                self.reset("ai_waiting")
                self.identity = identity
            self.request_replan()
        self._projection_identity = projection_identity
        self._targets = dict(targets)
        self._health = context.input_health
        provider = str(options[CONF_AI_PLANNING_PROVIDER])
        if self.provider != provider:
            self._failures = 0
            self.provider = provider
            self._previous = self._last_rejection = None
        if self.decision and not self.valid(self.decision.revision, now):
            self.decision = self.published if self.published and now < self.published.expires else None
            self.status = "ai_expired"
        minimum = int(options[CONF_AI_PLANNING_MIN_INTERVAL]) * 60
        interval = max(minimum, int(options[CONF_AI_PLANNING_REFRESH_INTERVAL]) * 60)
        if self._failures:
            delay = max(interval, min(minimum * (2 ** (self._failures - 1)), 3600))
        else:
            delay = minimum if identity != self._requested_identity or self._manual else interval
        self._next_attempt = self._last_call + max(delay, minimum)
        if request_allowed and not self.pending and monotonic() >= self._next_attempt:
            self._last_call = monotonic()
            self._manual = False
            self._requested_identity = identity
            self._sequence += 1
            self.pending = True
            ready = self._response_ready = asyncio.Event()
            context.ai_last_rejection = self._last_rejection
            context.ai_previous_windows = [
                {"operation": action.operation, "start": action.start.isoformat(), "end": action.end.isoformat(),
                 "temperature_c": action.temperature_c, "setting": action.setting}
                for action in (self._previous.actions if self._previous else ())
                if action.end > now and targets.get(action.operation) == action.target
            ]
            self._task = self.spawn(self._async_run(
                self._sequence, context, options, targets, end, interval, evidence_until, ready,
            ))
            if self._task is None:
                self.pending = False
                ready.set()
        return self.decision

    async def _async_run(
        self, revision: int, context: DecisionContext, options: dict[str, Any],
        targets: dict[str, str], end: datetime, interval: int, evidence_until: datetime | None, ready: asyncio.Event,
    ) -> None:
        changed = False
        timed_out = False
        loop = asyncio.get_running_loop()
        expires_at = loop.time() + int(options[CONF_AI_TIMEOUT_SECONDS])

        def retire_at_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            ready.set()
            if revision == self._sequence and not self.closed:
                self._request_failed("ai_timeout")
                self.refresh()

        deadline = loop.call_at(expires_at, retire_at_timeout)
        try:
            result = await async_request_schedule(
                self.hass, str(options[CONF_AI_PLANNING_PROVIDER]), context, options, targets, end,
                expires_at, lambda: revision == self._sequence and not self.closed,
            )
        except ScheduleError as error:
            if revision == self._sequence and not self.closed and not timed_out:
                if isinstance(error, InvalidScheduleReply):
                    self.reject(str(error), retry_after_minutes=int(options[CONF_AI_PLANNING_MIN_INTERVAL]))
                else:
                    self._request_failed(str(error))
                changed = True
        except Exception:
            if revision == self._sequence and not self.closed and not timed_out:
                self._request_failed("ai_request_failed")
                changed = True
        else:
            if not timed_out and loop.time() >= expires_at:
                retire_at_timeout()
            if revision == self._sequence and not self.closed and not timed_out:
                now = dt_util.utcnow()
                expires = min(end, evidence_until or end,
                              now + timedelta(seconds=interval + int(options[CONF_AI_TIMEOUT_SECONDS])))
                if expires <= now:
                    self.reject("ai_evidence_expired")
                else:
                    self.decision = Decision(revision, result, expires)
                    self.status = "ai_response_ready"
                changed = True
        finally:
            deadline.cancel()
            ready.set()
            self._task = None
            self.pending = False
            if not self.closed and (changed or timed_out or revision != self._sequence):
                self.refresh()

    def accepted(self, revision: int) -> None:
        """Record successful local validation of the current response."""
        checked = self.decision
        if checked is None or checked.revision != revision:
            # A successful provider reply may have arrived during local validation.
            checked = self._revalidating
            if checked is None or checked.revision != revision:
                return
        # Rechecking a saved schedule cannot clear provider backoff.
        if checked is not self._revalidation_source:
            self._failures = 0
        self.published = checked
        self._revalidating = None
        if checked is not self.decision or self.status in _TRANSIENT_FAILURES:
            return
        self._previous = checked.schedule
        self._last_rejection = None
        self.status = "ai_accepted"
