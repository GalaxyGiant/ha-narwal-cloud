"""Status, cleaning history, and consumable sensors for Narwal Cloud."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfArea, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, NAME
from .coordinator import NarwalCloudCoordinator
from .map_renderer import resolve_room_names

# Only expose the 5 consumables shown in the Narwal app's Parts & Consumables tab.
CONSUMABLE_SPEC_BY_TYPE: dict[int, tuple[str, str, str]] = {
    20: ("consumable_dust_bag", UnitOfTime.DAYS, "mdi:delete-outline"),
    24: ("consumable_insert_bin", UnitOfTime.HOURS, "mdi:air-filter"),
    2: ("consumable_mop", UnitOfTime.HOURS, "mdi:spray-bottle"),
    3: ("consumable_side_brush", UnitOfTime.HOURS, "mdi:fan"),
    5: ("consumable_roller_brush", UnitOfTime.HOURS, "mdi:roller-skate"),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[NarwalCloudCoordinator],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add robot state, cleaning history, and consumable sensors."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            NarwalBatterySensor(coordinator),
            NarwalStatusSensor(coordinator, "movement_status"),
            NarwalStatusSensor(coordinator, "cleaning_status"),
            NarwalLastCleanTimestampSensor(coordinator, "last_clean_start_time", "start_time"),
            NarwalLastCleanTimestampSensor(coordinator, "last_clean_end_time", "end_time"),
            NarwalLastCleanAreaSensor(coordinator),
            NarwalLastCleanDurationSensor(coordinator),
            NarwalLastCleanRoomsSensor(coordinator),
        ]
    )
    current_types: set[int] = set()

    @callback
    def async_add_new_consumables() -> None:
        new_entities: list[SensorEntity] = []
        for item in coordinator.data.get("consumables", []):
            item_type = item.get("type")
            if (
                isinstance(item_type, int)
                and item_type in CONSUMABLE_SPEC_BY_TYPE
                and item_type not in current_types
            ):
                current_types.add(item_type)
                new_entities.append(NarwalConsumableSensor(coordinator, item_type))
        if new_entities:
            async_add_entities(new_entities)

    entry.async_on_unload(
        coordinator.async_add_listener(async_add_new_consumables)
    )
    async_add_new_consumables()


def battery_percentage(status: dict[str, Any]) -> int | None:
    """Read the battery value across known Narwal API variants."""
    for key in (
        "battery_percentage",
        "battery_level",
        "battery",
        "electric_quantity",
    ):
        value = status.get(key)
        if isinstance(value, bool) or value is None:
            continue
        try:
            percentage = round(float(value))
        except (TypeError, ValueError):
            continue
        if 0 <= percentage <= 100:
            return percentage
    return None


def movement_status(status: dict[str, Any]) -> str:
    """Return a stable HA enum for the robot's current movement state."""
    if status.get("fault"):
        return "error"
    if status.get("recall"):
        return "returning"
    if status.get("pause"):
        return "paused"
    if status.get("station_work"):
        return "station_work"
    if status.get("in_station"):
        charging = any(
            bool(status.get(key))
            for key in ("charging", "charge", "is_charging")
        )
        battery = battery_percentage(status)
        return "charging" if charging or battery is not None and battery < 100 else "docked"
    if status.get("free"):
        return "idle"
    return "cleaning"


def _latest_report(coordinator: NarwalCloudCoordinator) -> dict[str, Any]:
    """Return the latest detailed report, falling back to latest work record."""
    detail = coordinator.data.get("latest_detail")
    if isinstance(detail, dict):
        return detail
    record = coordinator.data.get("latest_record")
    if isinstance(record, dict):
        return record
    return {}


def _format_duration_ko(seconds: int) -> str:
    mins, secs = divmod(max(0, int(seconds)), 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}시간 {mins}분 {secs}초"
    if mins:
        return f"{mins}분 {secs}초"
    return f"{secs}초"


class _NarwalBaseSensor(CoordinatorEntity[NarwalCloudCoordinator], SensorEntity):
    _attr_has_entity_name = True

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.device_id)},
            manufacturer=NAME,
        )


class NarwalBatterySensor(_NarwalBaseSensor):
    """Expose battery as a first-class device-page sensor."""

    _attr_translation_key = "battery"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: NarwalCloudCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_battery"

    @property
    def native_value(self) -> int | None:
        return battery_percentage(self.coordinator.data["status"])


class NarwalStatusSensor(_NarwalBaseSensor):
    """Expose movement and cleaning state entries."""

    _attr_device_class = SensorDeviceClass.ENUM

    def __init__(self, coordinator: NarwalCloudCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_translation_key = key
        self._attr_unique_id = f"{coordinator.device_id}_{key}"
        self._attr_options = (
            [
                "charging",
                "cleaning",
                "docked",
                "error",
                "idle",
                "paused",
                "returning",
                "station_work",
            ]
            if key == "movement_status"
            else [
                "cleaning",
                "error",
                "paused",
                "returning",
                "station_work",
                "stopped",
            ]
        )

    @property
    def native_value(self) -> str:
        status = self.coordinator.data["status"]
        current = movement_status(status)
        if self._key == "movement_status":
            return current
        if current in ("charging", "docked", "idle"):
            return "stopped"
        return current

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        status = self.coordinator.data["status"]
        if not status.get("fault"):
            return {}
        return {
            "fault_code": status.get("fault_code"),
            "fault_raw_code": status.get("fault_raw_code"),
            "fault_message": status.get("fault_message"),
        }


class NarwalLastCleanTimestampSensor(_NarwalBaseSensor):
    """Start or end timestamp of the most recent completed cleaning task."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:clock-outline"

    def __init__(
        self,
        coordinator: NarwalCloudCoordinator,
        key: str,
        field: str,
    ) -> None:
        super().__init__(coordinator)
        self._field = field
        self._attr_translation_key = key
        self._attr_unique_id = f"{coordinator.device_id}_{key}"

    @property
    def native_value(self) -> datetime | None:
        ts = _latest_report(self.coordinator).get(self._field)
        if ts is None:
            return None
        try:
            return datetime.fromtimestamp(int(ts), tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            return None


class NarwalLastCleanAreaSensor(_NarwalBaseSensor):
    """Cleaned area (m²) of the most recent completed cleaning task."""

    _attr_translation_key = "last_clean_area"
    _attr_device_class = SensorDeviceClass.AREA
    _attr_native_unit_of_measurement = UnitOfArea.SQUARE_METERS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:texture-box"

    def __init__(self, coordinator: NarwalCloudCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_last_clean_area"

    @property
    def native_value(self) -> float | None:
        val = _latest_report(self.coordinator).get("area")
        if val is None:
            return None
        try:
            return round(float(val), 2)
        except (TypeError, ValueError):
            return None


class NarwalLastCleanDurationSensor(_NarwalBaseSensor):
    """Duration (seconds) of the most recent completed cleaning task."""

    _attr_translation_key = "last_clean_duration"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:timer-check-outline"

    def __init__(self, coordinator: NarwalCloudCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_last_clean_duration"

    @property
    def native_value(self) -> int | None:
        val = _latest_report(self.coordinator).get("duration")
        if val is None:
            return None
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        val = self.native_value
        if val is None:
            return {}
        return {
            "formatted": _format_duration_ko(val),
            "minutes": round(val / 60, 1),
        }


class NarwalLastCleanRoomsSensor(_NarwalBaseSensor):
    """Cleaned room names of the most recent completed cleaning task."""

    _attr_translation_key = "last_clean_rooms"
    _attr_icon = "mdi:floor-plan"

    def __init__(self, coordinator: NarwalCloudCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_last_clean_rooms"

    @property
    def native_value(self) -> str | None:
        report = _latest_report(self.coordinator)
        if not report:
            return None
        names = resolve_room_names(report.get("room_infos") or [])
        order = report.get("clean_order") or []
        cleaned = [names.get(int(rid), f"방 {rid}") for rid in order]
        return ", ".join(cleaned) if cleaned else "전체"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        report = _latest_report(self.coordinator)
        if not report:
            return {}
        return {
            "room_ids": report.get("clean_order") or [],
            "percent": report.get("percent"),
            "record_id": report.get("record_id"),
        }


class NarwalConsumableSensor(_NarwalBaseSensor):
    """Remaining replacement lifetime for one of the 5 tracked consumables."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: NarwalCloudCoordinator,
        item_type: int,
    ) -> None:
        super().__init__(coordinator)
        self._type = item_type
        translation_key, unit, icon = CONSUMABLE_SPEC_BY_TYPE[item_type]
        self._attr_translation_key = translation_key
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = icon
        self._attr_unique_id = f"{coordinator.device_id}_{translation_key}"

    def _item(self) -> dict[str, Any] | None:
        for item in self.coordinator.data.get("consumables", []):
            if item.get("type") == self._type:
                return item
        return None

    @property
    def native_value(self) -> int | None:
        item = self._item()
        if item is None:
            return None
        total = int(item["total_duration"])
        used = max(0, int(item["usage_duration"]))
        divisor = 86400 if self._type == 20 else 3600
        return max(0, math.ceil((total - used) / divisor))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        item = self._item()
        if item is None:
            return {}
        total = int(item["total_duration"])
        used = max(0, int(item["usage_duration"]))
        remaining = max(0, total - used)
        divisor = 86400 if self._type == 20 else 3600
        unit_label = "days" if self._type == 20 else "hours"
        attrs: dict[str, Any] = {
            "remaining_percent": round(remaining / total * 100, 1) if total else 0.0,
            f"used_{unit_label}": round(used / divisor, 1),
            f"total_{unit_label}": round(total / divisor, 1),
            "replacement_hint": item.get("subtitle"),
        }
        if self._type == 20:
            dust_bag = self.coordinator.data.get("dust_bag") or {}
            if "health_degree" in dust_bag:
                attrs["health_degree"] = round(float(dust_bag["health_degree"]) * 100, 1)
            if "day" in dust_bag:
                attrs["installed_days"] = dust_bag["day"]
        return attrs
