"""Room cleaning order text entity for Narwal Cloud."""

from __future__ import annotations

from typing import Any

from homeassistant.components.text import TextEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, NAME
from .coordinator import NarwalCloudCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[NarwalCloudCoordinator],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Register the room cleaning order text control."""
    async_add_entities([NarwalRoomOrderText(entry.runtime_data)])


class NarwalRoomOrderText(CoordinatorEntity[NarwalCloudCoordinator], TextEntity):
    """Display and edit the ordered list of rooms to clean."""

    _attr_has_entity_name = True
    _attr_translation_key = "room_clean_order"
    _attr_icon = "mdi:format-list-numbered"
    _attr_native_min = 0
    _attr_native_max = 255

    def __init__(self, coordinator: NarwalCloudCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_room_clean_order"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.device_id)},
            manufacturer=NAME,
        )

    @property
    def native_value(self) -> str:
        return self.coordinator.room_order_text()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "room_ids": list(self.coordinator.selected_rooms),
            "available_rooms": [room.name for room in self.coordinator.map_data.rooms],
        }

    async def async_set_value(self, value: str) -> None:
        self.coordinator.set_room_order_from_text(value)
        self.async_write_ha_state()
        self.coordinator.async_update_listeners()
