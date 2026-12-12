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


@dataclass(frozen=True, slots=True)
class Decision:
    """A response retained only in this runtime, with local validity evidence."""

    revision: int
    schedule: Schedule
    expires: datetime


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

    def reset(self, status: str) -> None:
        """Retire authority and ignore any outstanding request's result."""
        self.identity = None
        self._projection_identity = None
        self.decision = None
        self.published = None
        self.status = status
        self._next_attempt = float("inf")
        self._sequence += 1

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
        self.decision = None
        self.published = None
        self.status = reason
        if retry_after_minutes is None:
            self._failures = min(self._failures + 1, 5)
            return
        self._failures = 0
        self.request_replan()
        self._next_attempt = self._last_call + retry_after_minutes * 60

    def _request_failed(self, reason: str) -> None:
        """Keep a published schedule only for its original input identity and lease."""
        previous = self.published
        self.reject(reason)
        if (reason in {"ai_provider_unavailable", "ai_provider_failed", "ai_timeout"}
                and previous is not None and previous.expires > dt_util.utcnow()):
            self.decision = self.published = previous

    def valid(self, revision: Any, now: datetime, *, published_only: bool = False) -> bool:
        decisions = (self.published,) if published_only else (self.published, self.decision)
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
        previous = self.published
        has_current_publication = previous is not None and self.decision is previous and not self.pending
        if self.identity != identity:
            reproject = (
                projection_identity is not None and projection_identity == self._projection_identity
                and self.eligibility_matches(targets, context.input_health)
                and context.input_health == InputHealth.HEALTHY
                and has_current_publication
                and self.provider == options[CONF_AI_PLANNING_PROVIDER]
            )
            self.reset("ai_waiting")
            self.identity = identity
            if reproject and previous is not None:
                # Retire the old revision before projection. Only a new, fully
                # validated commit can authorize a command, within the old lease.
                expires = min(previous.expires, end, evidence_until or end)
                if expires > now:
                    self.decision = Decision(self._sequence, previous.schedule, expires)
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
        if self.decision is not None and self.decision.revision == revision:
            self.published = self.decision
            self.status = "ai_accepted"
            self._failures = 0
