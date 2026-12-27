"""Enphase profile execution adapter."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import ServiceNotFound, ServiceValidationError
from homeassistant.util import dt as dt_util

from .adapter_helpers import (
    DeviceTargetUnavailable,
    async_call_device_service,
    available_state,
)
from .adapter_helpers import profile_control_service as _profile_control_service
from .climate_inputs import instant
from .const import (
    CONF_ENPHASE_AI_PROFILE,
    CONF_ENPHASE_PROFILE,
)
from .enphase_profiles import ProfileChoices, enphase_profile_roles_valid, native_profile_options, profile_name
from .models import ActionKind, PlanAction

PROFILE_SUPERSEDED = "enphase_profile_superseded"


def profile_superseded(
    live: State | None, previous: str | None, requested: str, *, attribution_changed: bool,
) -> bool:
    """A third choice or an intervening user's choice takes priority over recovery."""
    return live is not None and (
        live.state not in {previous, requested}
        or (attribution_changed and getattr(getattr(live, "context", None), "user_id", None) is not None)
    )


def fresh_profile_report(state: State, after: datetime) -> bool:
    """An unchanged label needs evidence of a new, observed report."""
    reported = instant(getattr(state, "last_reported", None))
    return reported is not None and after < reported <= dt_util.utcnow()


@dataclass(slots=True)
class EnphaseCommandResult:
    """Result of an Enphase profile command."""

    applied: bool
    reason: str
    pre_state: dict[str, Any]
    post_state: dict[str, Any]
    saved_profile: str | None
    changed_profile_at: bool
    command_sent: bool = False
    rollback_succeeded: bool | None = None


class EnphaseProfileAdapter:
    """Change Enphase profile through configured Home Assistant service mapping."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_data: dict[str, Any],
        *,
        confirmation_attempts: int = 3,
        confirmation_interval_seconds: float = 0.25,
    ) -> None:
        """Initialize adapter."""
        self.hass = hass
        self.entry_data = entry_data
        self.confirmation_attempts = max(int(confirmation_attempts), 1)
        self.confirmation_interval_seconds = max(float(confirmation_interval_seconds), 0.0)
        self.before_dispatch: Callable[[str, str], Awaitable[str | None]] | None = None
        self.on_dispatch: Callable[[], None] | None = None

    def profile_target(self) -> tuple[str | None, str | None]:
        """Resolve the selector and service together for dispatch and recovery."""
        entity = self.entry_data.get(CONF_ENPHASE_PROFILE)
        return entity, _profile_control_service(self.entry_data, entity)

    async def async_execute(self, action: PlanAction, *, owned_baseline: str | None = None) -> EnphaseCommandResult:
        """Execute an Enphase profile action."""
        pre_state = self._snapshot()
        current_profile = pre_state.get(CONF_ENPHASE_PROFILE)
        if action.kind == ActionKind.SET_PROFILE:
            desired_profile = action.desired_state.get("profile")
            if not desired_profile:
                return self._result(False, "enphase_profile_missing", pre_state, current_profile, False)
            return await self._async_set_profile(
                str(desired_profile), pre_state, current_profile, restore_target=owned_baseline or current_profile,
            )
        if action.kind == ActionKind.RESTORE_AI:
            return await self.async_restore_ai()
        return self._result(False, "unsupported_enphase_action", pre_state, current_profile, False)

    async def async_restore_ai(self) -> EnphaseCommandResult:
        """Restore Enphase AI Optimisation profile where configured."""
        pre_state = self._snapshot()
        current_profile = pre_state.get(CONF_ENPHASE_PROFILE)
        ai_profile = profile_name(self.entry_data, CONF_ENPHASE_AI_PROFILE, "")
        if not ai_profile:
            return self._result(False, "enphase_ai_profile_not_configured", pre_state, current_profile, False)
        return await self._async_set_profile(
            ai_profile, pre_state, current_profile, restore_target=current_profile,
        )

    async def async_restore_profile(self, profile: str) -> EnphaseCommandResult:
        """Restore a previously saved Enphase profile."""
        pre_state = self._snapshot()
        current_profile = pre_state.get(CONF_ENPHASE_PROFILE)
        return await self._async_set_profile(profile, pre_state, current_profile)

    async def _async_set_profile(
        self,
        desired_profile: str,
        pre_state: dict[str, Any],
        current_profile: str | None,
        *,
        restore_target: str | None = None,
    ) -> EnphaseCommandResult:
        profile_entity, control_service = self.profile_target()
        live = self.observed_state(profile_entity)
        if not profile_entity or live is None:
            return self._result(False, "enphase_profile_entity_unavailable", pre_state, current_profile, False)
        if not control_service:
            return self._result(False, "enphase_profile_control_not_configured", pre_state, current_profile, False)
        offered = native_profile_options(live, profile_entity)
        if (reason := self._profile_issue(offered, desired_profile, current_profile, restore_target)) is not None:
            return self._result(False, reason, pre_state, current_profile, False)
        if current_profile == desired_profile:
            return self._result(True, "already_in_desired_profile", pre_state, current_profile, False)
        if "." not in str(control_service):
            return self._result(False, "enphase_profile_control_invalid", pre_state, current_profile, False)

        domain, service = str(control_service).split(".", 1)
        service_data = self._service_data(profile_entity, desired_profile)
        if self.before_dispatch is not None and current_profile is not None:
            # Persistence is outside the service-error boundary: a failed save
            # must prevent both the requested command and compensation.
            if (reason := await self.before_dispatch(current_profile, desired_profile)) is not None:
                return self._result(False, reason, pre_state, current_profile, False)
            live = self.observed_state(profile_entity)
            if live is None:
                return self._result(False, "enphase_profile_entity_unavailable", pre_state, current_profile, False)
            if live.state != current_profile:
                return self._result(False, "external_enphase_profile_conflict", pre_state, current_profile, False)
            current_options = native_profile_options(live, profile_entity)
            if (reason := self._profile_issue(
                current_options, desired_profile, current_profile, restore_target, previous=offered,
            )) is not None:
                return self._result(False, reason, pre_state, current_profile, False)
            offered = current_options
        before_context = getattr(live, "context", None)
        service_failed = False
        try:
            await async_call_device_service(
                self.hass, domain, service, service_data, blocking=True, on_dispatch=self.on_dispatch,
            )
        except DeviceTargetUnavailable:
            return EnphaseCommandResult(
                applied=False,
                reason="enphase_profile_entity_unavailable",
                pre_state=pre_state,
                post_state=self._snapshot(),
                saved_profile=current_profile,
                changed_profile_at=False,
            )
        except (ServiceValidationError, ServiceNotFound):
            return self._result(False, "enphase_profile_service_failed", pre_state, current_profile, False)
        except Exception:  # noqa: BLE001 - device adapter must fail closed on service-layer errors.
            service_failed = True
        superseded = False

        def intervening_selection(observed: State | None) -> bool:
            # A later device report must not erase a choice already observed.
            nonlocal superseded
            superseded = superseded or profile_superseded(
                observed, current_profile, desired_profile,
                attribution_changed=getattr(observed, "context", None) != before_context,
            )
            return superseded

        confirmed = not service_failed and await self._async_confirm_profile(
            profile_entity, desired_profile, previous=offered, restore_target=restore_target,
            intervened=intervening_selection,
        )
        intervening_selection(self.observed_state(profile_entity))
        if not confirmed or superseded:
            # A restore is itself compensation. Do not send another command
            # that could undo a late restoration or a user's newer choice.
            rollback_succeeded = (
                not superseded and restore_target is not None and await self._async_rollback_profile(
                    profile_entity, control_service, current_profile,
                    previous=offered, intervened=intervening_selection,
                )
            )
            if intervening_selection(self.observed_state(profile_entity)):
                rollback_succeeded = False
                reason = PROFILE_SUPERSEDED
            elif service_failed:
                reason = "enphase_profile_service_failed"
            elif restore_target is None:
                reason = "enphase_profile_restore_unconfirmed"
            elif rollback_succeeded:
                reason = "enphase_profile_not_confirmed_rolled_back"
            else:
                reason = "enphase_profile_not_confirmed_rollback_failed"
            return EnphaseCommandResult(
                applied=False,
                reason=reason,
                pre_state=pre_state,
                post_state=self._snapshot(),
                saved_profile=current_profile,
                changed_profile_at=False,
                command_sent=True,
                rollback_succeeded=rollback_succeeded,
            )
        return EnphaseCommandResult(
            applied=True,
            reason="enphase_profile_applied",
            pre_state=pre_state,
            post_state=self._snapshot(),
            saved_profile=current_profile,
            changed_profile_at=True,
            command_sent=True,
        )

    def _profile_issue(
        self, offered: ProfileChoices, desired: str, current: str | None, restore_target: str | None,
        *, previous: ProfileChoices | None = None,
    ) -> str | None:
        """Reject a profile request whose live choice or recovery evidence is missing."""
        if not offered.permits(desired, previous=previous):
            return "enphase_profile_no_longer_offered"
        if restore_target is not None and (
            not enphase_profile_roles_valid(self.entry_data, offered.names)
            or not offered.permits(restore_target) or not offered.permits(current)
        ):
            return "enphase_profile_roles_invalid"
        return None

    async def _async_confirm_profile(
        self, profile_entity: str, desired_profile: str, *, previous: ProfileChoices, restore_target: str | None = None,
        after: datetime | None = None, intervened: Callable[[State | None], bool] | None = None,
    ) -> bool:
        """Wait a bounded time for Home Assistant to expose the requested profile."""
        for attempt in range(self.confirmation_attempts):
            live = self.observed_state(profile_entity)
            if intervened is not None and intervened(live):
                return False
            if (live is not None and live.state == desired_profile
                    and (after is None or fresh_profile_report(live, after))):
                offered = native_profile_options(live, profile_entity)
                if self._profile_issue(offered, desired_profile, live.state, restore_target, previous=previous) is None:
                    return True
            if attempt + 1 < self.confirmation_attempts:
                await asyncio.sleep(self.confirmation_interval_seconds)
        return False

    async def _async_rollback_profile(
        self,
        profile_entity: str,
        control_service: str,
        saved_profile: str | None,
        *,
        previous: ProfileChoices | None = None,
        intervened: Callable[[State | None], bool] | None = None,
    ) -> bool:
        """Compensate an uncertain profile command and confirm the saved profile."""
        if saved_profile is None or "." not in control_service:
            return False
        live = self.observed_state(profile_entity)
        offered = native_profile_options(live, profile_entity)
        if not offered.permits(saved_profile, previous=previous):
            return False
        domain, service = control_service.split(".", 1)
        after = dt_util.utcnow() if live is not None and live.state == saved_profile else None
        try:
            await async_call_device_service(
                self.hass,
                domain,
                service,
                self._service_data(profile_entity, saved_profile),
                blocking=True,
            )
        except Exception:  # noqa: BLE001 - compensation must fail closed.
            return False
        return await self._async_confirm_profile(
            profile_entity, saved_profile, previous=offered, after=after, intervened=intervened,
        )

    @staticmethod
    def _service_data(profile_entity: str, desired_profile: str) -> dict[str, Any]:
        """Build service data for common selector domains."""
        return {
            ATTR_ENTITY_ID: profile_entity,
            "option": desired_profile,
        }

    def _snapshot(self) -> dict[str, Any]:
        profile_entity = self.entry_data.get(CONF_ENPHASE_PROFILE)
        if not profile_entity:
            return {}
        return {CONF_ENPHASE_PROFILE: self._state_value(profile_entity)}

    def observed_state(self, entity_id: str | None) -> State | None:
        """Exclude optimistic selector values from acquisition and recovery."""
        live = available_state(self.hass, entity_id)
        return None if (getattr(live, "attributes", None) or {}).get("assumed_state") else live

    def _state_value(self, entity_id: str) -> str | None:
        state = self.observed_state(entity_id)
        return None if state is None else state.state

    @staticmethod
    def _result(
        applied: bool,
        reason: str,
        pre_state: dict[str, Any],
        saved_profile: str | None,
        changed_profile_at: bool,
    ) -> EnphaseCommandResult:
        return EnphaseCommandResult(
            applied=applied,
            reason=reason,
            pre_state=pre_state,
            post_state=pre_state,
            saved_profile=saved_profile,
            changed_profile_at=changed_profile_at,
        )
