"""Controls and measurements belonging to a single tracked or dedicated vehicle."""

from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN, INTEGRATION_NAME
from .enphase_charger import charger_entities, compatible
from .entity import PlannerStatusEntity
from .entry_data import combined_entry_data
from .ev_modes import AUTO, DEDICATED, OFF, VEHICLE_MODES
from .vehicle_runtime import selected_mode, vehicle_snapshot
from .vehicles import VEHICLES

METRICS = {
    "status": None, "current_limit": "A", "solar_surplus": "kW", "next_adjustment": None,
    "estimated_completion": None, "departure_soc": "%", "charging_decision": None,
}


def profiles(hass: Any, entry: Any) -> list[dict[str, Any]]:
    data = combined_entry_data(entry)
    if not charger_entities(hass, data):
        return []
    return list(data.get(VEHICLES, [{"id": DEDICATED, "name": "Vehicle"}] if data.get("ev_soc_entity") else []))


class VehicleEntity(PlannerStatusEntity):
    def __init__(self, coordinator: Any, profile: dict[str, Any], key: str) -> None:
        self.vehicle_key = str(profile["id"])
        self.metric = key
        super().__init__(coordinator, f"vehicle_{self.vehicle_key}_{key}")
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{coordinator.entry.entry_id}_vehicle_{self.vehicle_key}")},
            manufacturer=INTEGRATION_NAME, name=profile["name"], model="Vehicle",
        )
        self._attr_translation_key = f"vehicle_{key}"
        self._attr_suggested_object_id = f"{DOMAIN}_{profile['name']}_{key}"


class VehicleModeSelect(VehicleEntity, SelectEntity):
    @property
    def options(self) -> list[str]:
        data = combined_entry_data(self.coordinator.entry)
        available = compatible(data, charger_entities(self.coordinator.hass, data))
        return [mode for mode in VEHICLE_MODES
                if available or mode in {AUTO, OFF, self.current_option}]

    @property
    def current_option(self) -> str:
        return selected_mode(self.coordinator.store.data, self.vehicle_key)

    async def async_select_option(self, option: str) -> None:
        if option not in self.options:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="ev_mode_unavailable")
        await self.coordinator.async_set_vehicle_mode(self.vehicle_key, option)


class VehicleMetric(VehicleEntity, SensorEntity):
    def __init__(self, coordinator: Any, profile: dict[str, Any], key: str) -> None:
        super().__init__(coordinator, profile, key)
        self._attr_native_unit_of_measurement = METRICS[key]
        if key in {"estimated_completion", "next_adjustment"}:
            self._attr_device_class = SensorDeviceClass.TIMESTAMP
        elif key == "current_limit":
            self._attr_device_class = SensorDeviceClass.CURRENT
        elif key == "solar_surplus":
            self._attr_device_class = SensorDeviceClass.POWER
        if key == "charging_decision":
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> Any:
        return vehicle_snapshot(self.coordinator, self.vehicle_key).get(self.metric)
