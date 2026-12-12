"""Durable Enphase ownership transaction, independent of execution policy."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, TypedDict

from homeassistant.util import dt as dt_util

from .adapter_helpers import preserve_cancellation
from .climate_inputs import instant
from .enphase_adapter import (
    PROFILE_SUPERSEDED,
    EnphaseCommandResult,
    EnphaseProfileAdapter,
    fresh_profile_report,
    profile_superseded,
)
from .models import ActionAsset, ActionKind, ActionOutcome, OutcomeResult, PlanAction
from .ownership import EnphaseOwnership, OwnershipStore

if TYPE_CHECKING:
    from .storage import PlannerStore

PENDING_PROFILE = "enphase_pending_profile"


class PendingProfile(TypedDict):
    """Persisted command identity and separate attribution and readback cutoffs."""

    previous: str
    requested: str
    entity_id: str | None
    service: str | None
    started_at: str
    baseline_report_after: str


def _profile_request(adapter: EnphaseProfileAdapter, previous: str, requested: str) -> PendingProfile:
    entity, service = adapter.profile_target()
    started = dt_util.utcnow().isoformat()
    return {
        "started_at": started, "previous": previous, "requested": requested,
        "entity_id": entity, "service": service,
        "baseline_report_after": started,
    }


def _require_later_report(request: PendingProfile) -> PendingProfile:
    """Exclude reports that preceded the end of an uncertain write."""
    return {**request, "baseline_report_after": dt_util.utcnow().isoformat()}


@dataclass(slots=True)
class ProfileRestoreAttempt:
    """Stage one selector outcome independently of the aggregate device restore."""

    request: PendingProfile | None = None
    outcome: ActionOutcome | None = None
    ai_closeout: bool = False

    def watch(self, adapter: EnphaseProfileAdapter, *, ai: bool) -> None:
        """Capture the exact selector pair, but count only actual dispatches."""
        self.ai_closeout = ai

        async def prepare(previous: str, requested: str) -> None:
            self.request = _profile_request(adapter, previous, requested)

        def dispatched() -> None:
            now = dt_util.utcnow()
            self.outcome = ActionOutcome(
                action_id=f"enphase-{'ai-' if ai else ''}restore-{now.isoformat()}",
                attempted_at=now, result=OutcomeResult.FAILED, reason="enphase_profile_dispatch_interrupted",
                pre_state={}, post_state={}, plan_id="ai_closeout" if ai else "manual",
                asset=str(ActionAsset.ENPHASE), service_target=adapter.profile_target()[0],
                kind=str(ActionKind.RESTORE_AI), command_sent=True,
            )

        adapter.before_dispatch = prepare
        adapter.on_dispatch = dispatched

    def complete(self, result: EnphaseCommandResult) -> None:
        if (outcome := self.outcome) is None:
            return
        outcome.pre_state = result.pre_state
        outcome.post_state = result.post_state
        outcome.reason = result.reason
        if result.applied:
            outcome.result = OutcomeResult.RESTORED
            outcome.reason = "ai_profile_restored" if self.ai_closeout else "enphase_profile_restored"

    async def async_record(self, store: PlannerStore) -> None:
        """Keep interrupted writes retryable and charge the rolling allowance just once."""
        outcome, self.outcome = self.outcome, None
        if outcome is None:
            return
        ownership = store.data.get("ownership", {})
        try:
            if (outcome.result == OutcomeResult.FAILED and self.request is not None
                    and ownership.get("enphase_profile") == self.request["requested"]):
                await store.async_save_ownership({**ownership, PENDING_PROFILE: _require_later_report(self.request)})
        finally:
            await store.async_add_outcome(outcome)


def clear_profile_ownership(ownership: dict[str, Any]) -> None:
    """Retire the saved profile and any unfinished command together."""
    ownership.pop(PENDING_PROFILE, None)
    EnphaseOwnership().apply_to(ownership)


def pending_profile_guard(
    ownership: dict[str, Any], adapter: EnphaseProfileAdapter, *, restoring: bool,
) -> EnphaseCommandResult | None:
    """Require evidence of settlement before another command or a no-op release."""
    if PENDING_PROFILE not in ownership:
        return None
    pending = ownership[PENDING_PROFILE]
    entity, service = adapter.profile_target()
    live = adapter.observed_state(entity)
    if (isinstance(pending, dict) and live is not None
            and isinstance(pending.get("previous"), str) and isinstance(pending.get("requested"), str)
            and pending.get("entity_id") == entity
            and pending.get("service") == service
            and (baseline_report_after := instant(pending.get("baseline_report_after"))) is not None):
        updated = instant(getattr(live, "last_updated", None))
        started = instant(pending.get("started_at")) or baseline_report_after
        if profile_superseded(
            live, pending["previous"], pending["requested"],
            attribution_changed=updated is not None and updated > started,
        ):
            return EnphaseCommandResult(restoring, PROFILE_SUPERSEDED, {}, {}, None, False)
        if live.state == pending["requested"] or fresh_profile_report(live, baseline_report_after):
            return None
    return EnphaseCommandResult(False, "enphase_owned_profile_unverified", {}, {}, None, False)


class EnphaseControlTransaction:
    """Retain the first baseline across accepted, interrupted and repeated commands."""

    def __init__(self, store: OwnershipStore, adapter: EnphaseProfileAdapter, now: datetime) -> None:
        self.store = store
        self.adapter = adapter
        self.now = now
        self.dispatched = False
        self.previous = EnphaseOwnership.from_mapping(store.data.get("ownership", {}))

    async def async_execute(
        self,
        action: PlanAction,
        *,
        dispatch_guard: Callable[[], str | None] | None = None,
    ) -> EnphaseCommandResult:
        """Persist before dispatch; cancellation deliberately leaves recovery evidence."""
        original = self.store.data.get("ownership", {})
        guard = pending_profile_guard(original, self.adapter, restoring=False)
        if guard is not None:
            if guard.reason == PROFILE_SUPERSEDED:
                ownership = dict(original)
                clear_profile_ownership(ownership)
                await self.store.async_save_ownership(ownership)
            return guard

        async def revert() -> None:
            ownership = dict(self.store.data.get("ownership", {}))
            self.previous.apply_to(ownership)
            if PENDING_PROFILE in original:
                ownership[PENDING_PROFILE] = original[PENDING_PROFILE]
            else:
                ownership.pop(PENDING_PROFILE, None)
            await self.store.async_save_ownership(ownership)
            await self.store.async_flush()

        def mark_dispatched() -> None:
            self.dispatched = True

        async def prepare(profile: str, desired_profile: str) -> str | None:
            ownership = dict(self.store.data.get("ownership", {}))
            EnphaseOwnership(self.previous.profile or profile, self.now).apply_to(ownership)
            ownership[PENDING_PROFILE] = _profile_request(self.adapter, profile, desired_profile)
            try:
                await self.store.async_save_ownership(ownership)
                await self.store.async_flush()
                return dispatch_guard() if dispatch_guard is not None else None
            except BaseException as error:
                # The adapter has not entered the service boundary. Even when
                # disk is unavailable the retryable generation must be correct.
                with preserve_cancellation(error):
                    await revert()
                raise

        self.adapter.before_dispatch = prepare
        self.adapter.on_dispatch = mark_dispatched
        try:
            result = await self.adapter.async_execute(action, owned_baseline=self.previous.profile)
        except BaseException as error:
            if self.dispatched:
                # A selector report during the pre-command flush cannot
                # establish the outcome of an interrupted service call.
                with preserve_cancellation(error):
                    interrupted = dict(self.store.data["ownership"])
                    interrupted[PENDING_PROFILE] = _require_later_report(interrupted[PENDING_PROFILE])
                    await self.store.async_save_ownership(interrupted)
                    await self.store.async_flush()
            raise
        finally:
            self.adapter.before_dispatch = None
            self.adapter.on_dispatch = None
        if not result.applied and (not result.command_sent or result.rollback_succeeded is True):
            await revert()
            return result
        ownership = dict(self.store.data.get("ownership", {}))
        if result.reason == PROFILE_SUPERSEDED or (result.applied and action.kind == ActionKind.RESTORE_AI):
            clear_profile_ownership(ownership)
        elif result.applied:
            ownership.pop(PENDING_PROFILE, None)
            if result.changed_profile_at:
                EnphaseOwnership(
                    self.previous.profile or result.saved_profile,
                    self.now,
                ).apply_to(ownership)
        elif result.command_sent and result.saved_profile is not None:
            EnphaseOwnership(self.previous.profile or result.saved_profile, self.now).apply_to(ownership)
            if PENDING_PROFILE in ownership:
                ownership[PENDING_PROFILE] = _require_later_report(ownership[PENDING_PROFILE])
        await self.store.async_save_ownership(ownership)
        await self.store.async_flush()
        return result
