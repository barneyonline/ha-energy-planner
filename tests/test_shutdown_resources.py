"""Exercise coordinator shutdown before the event loop performs its own cleanup."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from custom_components.ha_energy_planner.coordinator import DataUpdateCoordinator, EnergyPlannerCoordinator


def test_shutdown_releases_owned_advisory_task_and_timer(monkeypatch):
    async def exercise():
        coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
        coordinator.hass = SimpleNamespace(data={})
        coordinator._unsub_listeners = []
        coordinator._boundary_cancel = None
        timer = asyncio.get_running_loop().call_later(60, lambda: None)
        coordinator._debounce_cancel = timer.cancel
        task = asyncio.create_task(asyncio.Event().wait())
        coordinator._ai_advice_task = task
        await asyncio.sleep(0)
        await coordinator.async_shutdown()
        await asyncio.sleep(0)
        assert task.cancelled()
        assert timer.cancelled()
        assert coordinator._ai_advice_task is None

    monkeypatch.setattr(DataUpdateCoordinator, "async_shutdown", AsyncMock())
    asyncio.run(exercise())
