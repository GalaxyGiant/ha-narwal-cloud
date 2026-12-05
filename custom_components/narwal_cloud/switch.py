"""Per-room cleaning selection switches for Narwal Cloud."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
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
    """Create one ON/OFF selection switch per discovered room."""
    coordinator = entry.runtime_data
    added_room_ids: set[int] = set()

    @callback
    def _async_sync_rooms() -> None:
        coordinator.sync_discovered_rooms()
        new_entities: list[NarwalRoomSwitch] = []
        for room in coordinator.map_data.rooms:
            if room.room_id not in added_room_ids:
                added_room_ids.add(room.room_id)
                new_entities.append(NarwalRoomSwitch(coordinator, room.room_id, room.name))
        if new_entities:
            async_add_entities(new_entities)

    entry.async_on_unload(coordinator.async_add_listener(_async_sync_rooms))
    _async_sync_rooms()


class NarwalRoomSwitch(CoordinatorEntity[NarwalCloudCoordinator], SwitchEntity):
    """Toggle whether a room is included when the next cleaning task starts.

    Turning switches OFF and ON appends the room to the end of the cleaning
    order, matching the Narwal app's tap-to-order behavior.
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:floor-plan"

    def __init__(
        self,
        coordinator: NarwalCloudCoordinator,
        room_id: int,
        room_name: str,
    ) -> None:
        super().__init__(coordinator)
        self._room_id = room_id
        self._fallback_name = room_name
        self._attr_unique_id = f"{coordinator.device_id}_room_{room_id}"

    @property
    def name(self) -> str:
        for room in self.coordinator.map_data.rooms:
            if room.room_id == self._room_id:
                return f"청소 구역: {room.name}"
        return f"청소 구역: {self._fallback_name}"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.device_id)},
            manufacturer=NAME,
        )

    @property
    def is_on(self) -> bool:
        return self._room_id in self.coordinator.selected_rooms

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "room_id": self._room_id,
            "order": self.coordinator.room_order_position(self._room_id),
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.select_room(self._room_id)
        self.async_write_ha_state()
        self.coordinator.async_update_listeners()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.deselect_room(self._room_id)
        self.async_write_ha_state()
        self.coordinator.async_update_listeners()
