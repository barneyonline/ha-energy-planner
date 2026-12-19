"""Single-flight AI request scheduling and lifetime of decision authority."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from time import monotonic
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .ai_schedule import InvalidScheduleReply, Schedule, ScheduleError, async_request_schedule
from .const import (
    CONF_AI_PLANNING_PROVIDER,
    CONF_AI_PLANNING_REFRESH_INTERVAL,
    CONF_AI_TIMEOUT_SECONDS,
)
from .ev_resilience import load_sample_max_age
from .models import AIEvidence, DecisionContext, InputHealth

_NO_DEADLINES = AIEvidence()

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
    schedule_until: datetime
    meter_until: datetime | None = None
    meter_lead: timedelta = timedelta(minutes=1)

    @property
    def meter_check_at(self) -> datetime:
        """Start the local check window only when the meter limits authority."""
        if self.expires < self.schedule_until:
            return self.expires - self.meter_lead
        return self.schedule_until

    @property
    def expires(self) -> datetime:
        """Dispatch always requires both the schedule and live evidence."""
        return min(self.schedule_until, self.meter_until or self.schedule_until)

    def is_meter_limited_at(self, now: datetime) -> bool:
        """Only live decisions expiring before the fixed limit need a meter check."""
        return now < self.expires < self.schedule_until

    def can_renew_meter(self, now: datetime, deadline: datetime | None) -> bool:
        """Recheck identical watts only when the existing reading is nearing expiry."""
        return (deadline is not None and self.is_meter_limited_at(now)
                and self.meter_check_at <= now and deadline > self.expires)

    def limited_by(self, evidence: AIEvidence) -> bool:
        """Detect a shorter deadline even when watts and other values match."""
        return (
            evidence.fixed_until is not None and evidence.fixed_until < self.schedule_until
            or evidence.meter_until is not None and evidence.meter_until < self.expires
        )

    def for_revalidation(
        self, revision: int, end: datetime, evidence: AIEvidence,
    ) -> Decision:
        """Only a new live sample can replace the previous meter deadline."""
        return replace(self, revision=revision,
                       schedule_until=min(self.schedule_until, end, evidence.fixed_until or end),
                       meter_until=evidence.meter_until or self.meter_until)


@dataclass(slots=True)
class _PendingRequest:
    """Keep a matching provider request alive through a local meter renewal."""

    evidence: AIEvidence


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
        self._request: _PendingRequest | None = None
        self.pending = False
        self.closed = False
        self.provider = ""
        self.status = "ai_waiting"
        self._sequence = 0
        self._meter_checked_at: datetime | None = None
        self._last_call: float | None = None
        self._interval_seconds = 0
        self._skip_slots_through: float | None = None
        self._failures = 0
        self._next_attempt = float("inf")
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
    def current_publication(self) -> Decision | None:
        """Exclude drafts and replies awaiting their first validation."""
        return self.published if self.decision is self.published else None

    @property
    def _revalidation_source(self) -> Decision | None:
        """Only a previously published schedule can be checked again."""
        return self.published or self._revalidating

    def needs_meter_check(self, now: datetime, deadline: datetime | None) -> bool:
        """Queue a local check even while the candidate is awaiting commit."""
        candidate = self.decision or self._revalidation_source
        return (self._health == InputHealth.HEALTHY and self._projection_identity is not None
                and candidate is not None and candidate.can_renew_meter(now, deadline))

    def _clear_decisions(self) -> None:
        self.decision = None
        self.published = None
        self._revalidating = None

    def _suspend_requests(self, *, preserve_request_cadence: bool = False) -> None:
        """Cancel the deadline and skip blocked slots unless only the inputs changed."""
        self._next_attempt = float("inf")
        if not preserve_request_cadence:
            self._skip_slots_through = None

    def reset(self, status: str, *, preserve_request_cadence: bool = False) -> None:
        """Retire authority and ignore any outstanding request's result."""
        self._request = None
        self.identity = None
        self._projection_identity = None
        self._clear_decisions()
        if status == "ai_disabled":
            self._previous = self._last_rejection = None
        self.status = status
        self._suspend_requests(preserve_request_cadence=preserve_request_cadence)
        self._sequence += 1

    def _replace_identity(self, identity: str) -> None:
        """Fence the previous revision while keeping the scheduled request cadence."""
        self.reset("ai_waiting", preserve_request_cadence=True)
        self.identity = identity

    def discard_tariff_capture(self) -> None:
        """Fence stale work but retain the schedule for a fresh comparison."""
        source = self._revalidation_source
        strict_identity = self._projection_identity
        self.reset("ai_waiting", preserve_request_cadence=True)
        if source is not None:
            # The request identity stays unset, forcing consider() to compare
            # the full policy, eligibility and expiry before another projection.
            self._projection_identity = strict_identity
            self._revalidating = replace(source, revision=self._sequence)

    async def async_wait_for_response(self) -> bool:
        """Let startup validation await an existing bounded request outside locks."""
        if (ready := self._response_ready) is not None:
            await ready.wait()
        return self.decision is not None and self.valid(self.decision.revision, dt_util.utcnow())

    def reject(self, reason: str, *, clear_provider_backoff: bool = False) -> None:
        """Discard authority without moving the timer forward for a rejected proposal."""
        self._clear_decisions()
        self._last_rejection = reason if reason in _REJECTIONS else None
        self.status = reason
        if clear_provider_backoff:
            self._clear_provider_backoff()

    def _clear_provider_backoff(self) -> None:
        """Restore the regular timer after processing a fresh provider reply."""
        self._failures = 0
        self._update_request_deadline()

    def reject_projection(
        self, decision: Decision | None, reason: str, *, clear_provider_backoff: bool = False,
    ) -> None:
        """Discard a failed local check without rejecting a newer provider reply."""
        if self.decision is decision:
            if self._failures and decision is self._revalidation_source:
                # A local rejection must not shorten an existing outage backoff.
                self._clear_decisions()
            else:
                self.reject(reason, clear_provider_backoff=clear_provider_backoff)
            return
        self._revalidating = None
        if self.published is decision:
            self.published = None

    def _request_failed(self, reason: str) -> None:
        """Keep the original lease and publication state through transient failures."""
        published, draft = self.published, self._revalidating
        previous = self._revalidation_source
        self._failures = min(self._failures + 1, 5)
        self.reject(reason)
        if reason in _TRANSIENT_FAILURES and previous is not None and previous.expires > dt_util.utcnow():
            self.decision = previous
            self.published, self._revalidating = published, draft

    def valid(self, revision: Any, now: datetime, *, published_only: bool = False) -> bool:
        decisions = (self.published,) if published_only else (self.published, self.decision, self._revalidating)
        return any(result is not None and result.revision == revision and now < result.expires for result in decisions)

    def wake_at(self, now: datetime, *, catch_up: bool = False) -> datetime | None:
        """Return the next provider request, local meter check or authority expiry."""
        deadlines = []
        # Identical HA reports can advance the source clock without a state
        # change. Check once before a limiting meter deadline on quiet sites.
        published = self.published
        if published is not None and published.is_meter_limited_at(now):
            if now < published.meter_check_at:
                deadlines.append(published.meter_check_at)
            elif catch_up and self._meter_checked_at is not None and self._meter_checked_at < published.meter_check_at:
                # The commit crossed the check boundary. The ensuing refresh
                # records a newer observation, so this cannot loop.
                deadlines.append(now)
        for result in (self.decision, self.published):
            if result is not None and result.expires > now:
                deadlines.append(result.expires)
        if not self.pending and self._next_attempt != float("inf"):
            remaining = self._next_attempt - monotonic()
            if remaining > 0 or catch_up:
                deadlines.append(now + timedelta(seconds=max(0.0, remaining)))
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
        evidence: AIEvidence = _NO_DEADLINES,
    ) -> Decision | None:
        """Reuse only an unexpired publication with unchanged authority during an outage."""
        self._meter_checked_at = now
        self._suspend_requests()
        if (self.published is not None and self.published.expires > now
                and not self.published.limited_by(evidence)
                and identity and self.identity == identity and self.provider == provider
                and self.eligibility_matches(targets, health)):
            return self.published
        return None

    def _update_request_deadline(self) -> None:
        """Apply provider backoff and skip slots missed while requests were blocked."""
        last_call, skip_slots_through = self._last_call, self._skip_slots_through
        if last_call is None or skip_slots_through is None:
            return
        interval = self._interval_seconds
        delay = max(interval, min(interval * 2 ** max(0, self._failures - 1), 3600))
        deadline = last_call + delay
        if deadline <= skip_slots_through:
            missed = (skip_slots_through - deadline) // interval + 1
            deadline += missed * interval
        self._next_attempt = deadline

    def _update_cadence_and_check_due(self, interval_seconds: int, allowed: bool) -> bool:
        """Skip blocked ticks while preserving the cadence across local refreshes."""
        if not allowed:
            self._suspend_requests()
            return False
        now = monotonic()
        # A shorter interval can put several slots in the past. Saving the
        # option must not run those missed requests.
        if self._skip_slots_through is None or self._interval_seconds != interval_seconds:
            self._skip_slots_through = now
            self._interval_seconds = interval_seconds
        self._update_request_deadline()
        return not self.pending and (self._last_call is None or now >= self._next_attempt)

    def consider(
        self, identity: str | None, context: DecisionContext, options: dict[str, Any],
        targets: dict[str, str], end: datetime, now: datetime, *, evidence: AIEvidence = _NO_DEADLINES,
        request_allowed: bool = True,
        projection_identity: str | None = None,
    ) -> Decision | None:
        """Start eligible work and return a still-valid decision for projection."""
        self._meter_checked_at = now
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
        publication = self.current_publication
        # Identical watts can have a newer source timestamp. Recheck the
        # publication without superseding a pending provider request for that.
        reproject = (
            projection_identity is not None and projection_identity == self._projection_identity
            and self.eligibility_matches(targets, context.input_health)
            and context.input_health == InputHealth.HEALTHY
            and self.provider == options[CONF_AI_PLANNING_PROVIDER]
        )
        current = self.decision
        meter_renewal_due = (
            current is not None and reproject and current.can_renew_meter(now, evidence.meter_until)
        )
        # A same-watts report during the provider call can be incorporated
        # before first projection. It cannot revive expired evidence.
        if (meter_renewal_due and current is not None and self.identity == identity
                and self.status == "ai_response_ready"):
            self.decision = current.for_revalidation(current.revision, end, evidence)
        shorter_limit = self.decision is not None and self.decision.limited_by(evidence)
        renew_existing = meter_renewal_due and current is previous
        if self.identity != identity or renew_existing or shorter_limit:
            if self.identity == identity and renew_existing and not shorter_limit:
                # A newer report with identical inputs changes only the meter
                # clock. Fence the published revision, not the matching request.
                self._sequence += 1
                self._clear_decisions()
                if self._request is not None:
                    # A shorter request deadline already fences the publication
                    # above. Renewal requires that publication to still be live.
                    self._request.evidence = replace(self._request.evidence, meter_until=evidence.meter_until)
            else:
                self._replace_identity(identity)
            if reproject and previous is not None and previous.expires > now:
                # Retire the old revision before projection. Only a new, fully
                # validated commit can authorize a command, within the old lease.
                draft = previous.for_revalidation(self._sequence, end, evidence)
                if draft.expires > now:
                    self.decision = self._revalidating = draft
        elif self._targets and not self.eligibility_matches(targets, context.input_health):
            # A newly available export control cannot authorize an export
            # command on the old plan. Reproject its original actions only.
            export_returned = (
                self._health in (InputHealth.DEGRADED, InputHealth.HEALTHY)
                and context.input_health == InputHealth.HEALTHY
                and "export_limit" not in self._targets
                and targets == {**self._targets, "export_limit": "export"}
                and publication is not None and not self.pending
            )
            if not export_returned:
                self._replace_identity(identity)
        self._projection_identity = projection_identity
        self._targets = dict(targets)
        self._health = context.input_health
        provider = str(options[CONF_AI_PLANNING_PROVIDER])
        if self.provider != provider:
            self._suspend_requests()
            self._failures = 0
            self.provider = provider
            self._previous = self._last_rejection = None
        if self.decision and not self.valid(self.decision.revision, now):
            self.decision = self.published if self.published and now < self.published.expires else None
            self.status = "ai_expired"
        interval_seconds = int(options[CONF_AI_PLANNING_REFRESH_INTERVAL]) * 60
        if self._update_cadence_and_check_due(interval_seconds, request_allowed):
            request_context = deepcopy(context)
            self._last_call = monotonic()
            self._next_attempt = self._last_call + interval_seconds
            self.pending = True
            ready = self._response_ready = asyncio.Event()
            request_context.ai_last_rejection = self._last_rejection
            request_context.ai_previous_windows = [
                {"operation": action.operation, "start": action.start.isoformat(), "end": action.end.isoformat(),
                 "temperature_c": action.temperature_c, "setting": action.setting}
                for action in (self._previous.actions if self._previous else ())
                if action.end > now and targets.get(action.operation) == action.target
            ]
            self._request = _PendingRequest(evidence)
            self._task = self.spawn(self._async_run(
                self._request, request_context, options, targets, end, interval_seconds, ready,
            ))
            if self._task is None:
                self._request = None
                self.pending = False
                ready.set()
        return self.decision

    async def _async_run(
        self, request: _PendingRequest, context: DecisionContext, options: dict[str, Any],
        targets: dict[str, str], end: datetime, interval_seconds: int, ready: asyncio.Event,
    ) -> None:
        changed = False
        timed_out = False
        loop = asyncio.get_running_loop()
        expires_at = loop.time() + int(options[CONF_AI_TIMEOUT_SECONDS])

        def request_is_current() -> bool:
            return request is self._request and not self.closed

        def can_process_reply() -> bool:
            return request_is_current() and not timed_out

        def retire_at_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            ready.set()
            if request_is_current():
                self._request_failed("ai_timeout")
                self.refresh()

        deadline = loop.call_at(expires_at, retire_at_timeout)
        try:
            result = await async_request_schedule(
                self.hass, str(options[CONF_AI_PLANNING_PROVIDER]), context, options, targets, end,
                expires_at, request_is_current,
            )
        except ScheduleError as error:
            if can_process_reply():
                if isinstance(error, InvalidScheduleReply):
                    self.reject(str(error), clear_provider_backoff=True)
                else:
                    self._request_failed(str(error))
                changed = True
        except Exception:
            if can_process_reply():
                self._request_failed("ai_request_failed")
                changed = True
        else:
            if not timed_out and loop.time() >= expires_at:
                retire_at_timeout()
            if can_process_reply():
                now = dt_util.utcnow()
                evidence = request.evidence
                schedule_until = min(
                    end, evidence.fixed_until or end,
                    now + timedelta(seconds=interval_seconds + int(options[CONF_AI_TIMEOUT_SECONDS])),
                )
                lead = min(timedelta(minutes=1), load_sample_max_age(options) / 2)
                self._sequence += 1
                candidate = Decision(self._sequence, result, schedule_until, evidence.meter_until, lead)
                if candidate.expires <= now:
                    self.reject("ai_evidence_expired", clear_provider_backoff=True)
                else:
                    self.decision = candidate
                    self.status = "ai_response_ready"
                changed = True
        finally:
            deadline.cancel()
            ready.set()
            self._task = None
            self.pending = False
            # Skip any timer slots occupied by this request. Its completion
            # refresh can publish the reply without starting a catch-up call.
            if self._skip_slots_through is not None:
                self._skip_slots_through = monotonic()
                self._update_request_deadline()
            superseded = request is not self._request
            self._request = None
            if not self.closed and (changed or timed_out or superseded):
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
            self._clear_provider_backoff()
        self.published = checked
        self._revalidating = None
        if checked is not self.decision or self.status in _TRANSIENT_FAILURES:
            return
        self._previous = checked.schedule
        self._last_rejection = None
        self.status = "ai_accepted"
