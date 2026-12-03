"""Publish planner entity states to an isolated Home Assistant state machine."""

from collections.abc import Iterable
from dataclasses import replace
from types import SimpleNamespace

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import Entity, EntityPlatformState

from custom_components.ha_energy_planner.const import DOMAIN


async def prepare_recorder_entities(hass: HomeAssistant, entities: Iterable[Entity], *, domain: str) -> None:
    """Attach platform-created entities and let HA initialize their Recorder metadata."""
    platform = SimpleNamespace(domain=domain, platform_name=DOMAIN, config_entry=None)
    for entity in entities:
        description = getattr(entity, "entity_description", None)
        if description is None:
            entity._attr_translation_key = None
        else:
            entity.entity_description = replace(description, translation_key=None)
        entity.hass = hass
        entity.platform = platform
        entity._platform_state = EntityPlatformState.ADDED
        entity.entity_id = f"{domain}.{entity._attr_suggested_object_id}"
        await entity.async_internal_added_to_hass()
