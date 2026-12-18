"""Initialize Home Assistant before collecting integration tests.

Match the live host startup order and keep combined runtime-test shutdown clean.
"""

import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityPlatformState


@pytest.fixture
def status_hass(tmp_path):
    """Always shut down the state machine, even if entity setup fails."""
    @asynccontextmanager
    async def start():
        hass = HomeAssistant(str(tmp_path))
        try:
            yield hass
        finally:
            await hass.async_stop(force=True)

    return start


@pytest.fixture
def attach_status_entity():
    """Attach a status entity to the real HA state machine for write tests."""
    def attach(hass, entity, domain, key=None):
        entity.hass = hass
        entity.platform = SimpleNamespace(platform_name="ha_energy_planner", domain=domain)
        entity._platform_state = EntityPlatformState.ADDED
        entity.entity_id = f"{domain}.{key or entity.entity_description.key}"
        return entity

    return attach


@pytest.fixture
def pending_enphase_start():
    """Return the ordered charger reports and matching native number metadata."""
    rows = json.loads((Path(__file__).parent / "fixtures/enphase_charger/pending_start.json").read_text())
    return rows, {"min": 6, "max": 32, "step": 1, "unit_of_measurement": "A"}
