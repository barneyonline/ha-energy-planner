"""Internal command contracts shared by manual and planned execution."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from .models import ActionAsset, ActionKind


class ControlAction(Protocol):
    """Common command fields; scheduling remains a PlanAction responsibility."""

    action_id: str
    asset: ActionAsset
    kind: ActionKind
    desired_state: dict[str, Any]


def ev_action_wants_power(action: ControlAction) -> bool:
    """Legacy schedules without an explicit power decision always request charging."""
    return action.kind == ActionKind.EV_START or (
        action.kind == ActionKind.EV_SCHEDULE and bool(action.desired_state.get("charging_required_now", True))
    )


@dataclass(slots=True)
class ManualControlAction:
    """Explicit command that shares control gates without inventing a schedule."""

    action_id: str
    asset: ActionAsset
    kind: ActionKind
    desired_state: dict[str, Any]
