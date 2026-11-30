"""Streamlined cleaning option selectors for Narwal Cloud."""

from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, NAME
from .coordinator import NarwalCloudCoordinator

STRATEGY_OPTIONS: dict[str, str] = {
    "freo": "freo",
    "custom": "custom",
}

MODE_OPTIONS: dict[str, int] = {
    "vacuum_and_mop": 4,
    "vacuum_then_mop": 5,
    "vacuum": 2,
    "mop": 3,
}

CYCLE_OPTIONS: dict[str, int] = {
    "1_time": 1,
    "2_times": 2,
    "3_times": 3,
}

SUCTION_OPTIONS: dict[str, int] = {
    "quiet": 1,
    "standard": 2,
    "strong": 3,
}

HUMIDITY_OPTIONS: dict[str, int] = {
    "slightly_dry": 1,
    "standard": 2,
    "slightly_wet": 3,
}

PRECISION_OPTIONS: dict[str, int] = {
    "standard": 1,
    "meticulous": 2,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[NarwalCloudCoordinator],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add streamlined cleaning option selectors."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            NarwalOptionSelect(
                coordinator, "clean_strategy", STRATEGY_OPTIONS, "mdi:robot-vacuum"
            ),
            NarwalOptionSelect(
                coordinator, "cleaning_mode", MODE_OPTIONS, "mdi:broom"
            ),
            NarwalOptionSelect(
                coordinator, "cleaning_cycles", CYCLE_OPTIONS, "mdi:repeat"
            ),
            NarwalOptionSelect(
                coordinator, "suction_power", SUCTION_OPTIONS, "mdi:fan"
            ),
            NarwalOptionSelect(
                coordinator, "mop_humidity", HUMIDITY_OPTIONS, "mdi:water-percent"
            ),
            NarwalOptionSelect(
                coordinator, "cleaning_precision", PRECISION_OPTIONS, "mdi:crosshairs-gps"
            ),
        ]
    )


class NarwalOptionSelect(CoordinatorEntity[NarwalCloudCoordinator], SelectEntity):
    """A locally stored option used when the next cleaning task starts."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: NarwalCloudCoordinator,
        key: str,
        options: dict[str, Any],
        icon: str,
    ) -> None:
        super().__init__(coordinator)
        self._key = key
        self._mapping = options
        self._attr_translation_key = key
        self._attr_icon = icon
        self._attr_options = list(options)
        self._attr_unique_id = f"{coordinator.device_id}_{key}"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.device_id)},
            manufacturer=NAME,
        )

    @property
    def current_option(self) -> str | None:
        value = getattr(self.coordinator, self._key)
        return next(
            (name for name, option_value in self._mapping.items() if option_value == value),
            None,
        )

    async def async_select_option(self, option: str) -> None:
        self.coordinator.set_user_option(self._key, self._mapping[option])
        self.async_write_ha_state()
        self.coordinator.async_update_listeners()
