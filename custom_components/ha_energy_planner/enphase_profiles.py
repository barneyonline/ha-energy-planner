"""Interpret Enphase profile roles and native Select state evidence."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple

from .const import ENPHASE_PROFILE_DEFAULTS


class ProfileChoices(NamedTuple):
    """Distinguish missing state from a legacy mapping that never advertises choices."""

    observed: bool
    names: tuple[str, ...] | None

    def permits(self, profile: str | None, *, previous: ProfileChoices | None = None) -> bool:
        if not self.observed:
            return False
        if self.names is None:
            return previous is None or previous.names is None
        return profile in self.names


def native_profile_options(state: Any, entity_id: str | None) -> ProfileChoices:
    """Read the available profile labels, preserving legacy custom mappings."""
    if state is None:
        return ProfileChoices(False, None)
    attributes = getattr(state, "attributes", None) or {}
    options = attributes.get("options")
    if options is None:
        names = () if str(entity_id).partition(".")[0] in {"select", "input_select"} else None
        return ProfileChoices(True, names)
    if not isinstance(options, (list, tuple)) or not all(isinstance(option, str) and option for option in options):
        return ProfileChoices(True, ())
    return ProfileChoices(True, tuple(options))


def profile_name(data: Mapping[str, Any], key: str, default: str) -> str | None:
    """Resolve a profile label using the mapping's historical default."""
    return str(data.get(key) or default).strip() or None


def enphase_profile_roles_valid(entry_data: Mapping[str, Any], offered: tuple[str, ...] | None) -> bool:
    """Check that each role resolves to a distinct supported profile."""
    roles = [profile_name(entry_data, key, default) for key, default in ENPHASE_PROFILE_DEFAULTS.items()]
    return (
        None not in roles and len(roles) == len(set(roles))
        and (offered is None or all(role in offered for role in roles))
    )
