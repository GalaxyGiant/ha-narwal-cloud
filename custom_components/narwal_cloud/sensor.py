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
from .error_codes import resolve_fault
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
            NarwalLastCleanResultSensor(coordinator),
            NarwalLastCleanDetailSensor(coordinator),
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


_MODE_NAME_BY_PARAM_MODE: dict[int, str] = {
    1: "Freo 모드",
    2: "진공 청소",
    3: "물걸레 청소",
    4: "진공&물걸레 청소",
    5: "진공 후 물걸레 청소",
}

_MODE_NAME_BY_TASK_TYPE: dict[int, str] = {
    1: "진공 청소",
    2: "물걸레 청소",
    3: "진공&물걸레 청소",
    4: "진공 후 물걸레 청소",
}


def _report_mode_label(report: dict[str, Any]) -> str:
    clean_task = report.get("clean_task")
    if isinstance(clean_task, dict):
        items = clean_task.get("items")
        if isinstance(items, list) and items and isinstance(items[0], dict):
            param = items[0].get("param")
            if isinstance(param, dict):
                if param.get("enable_smart_mode"):
                    return "Freo 모드 청소"
                mode = param.get("mode")
                if isinstance(mode, int) and mode in _MODE_NAME_BY_PARAM_MODE:
                    return _MODE_NAME_BY_PARAM_MODE[mode]
    task_type = report.get("task_type")
    if isinstance(task_type, int) and task_type in _MODE_NAME_BY_TASK_TYPE:
        return _MODE_NAME_BY_TASK_TYPE[task_type]
    return "청소"


def _report_result_title(report: dict[str, Any]) -> str:
    mode_label = _report_mode_label(report)
    task_res = report.get("task_res")
    if task_res is None:
        task_res = report.get("record_status")
    if task_res == 1:
        return f"{mode_label} 완료"
    return f"{mode_label} 중단"


def _report_detail_message(report: dict[str, Any]) -> str:
    task_res = report.get("task_res")
    if task_res is None:
        task_res = report.get("record_status")
    raw_err = report.get("error_code")
    app_code, _raw_hex, fault_msg = resolve_fault(raw_err)
    code_prefix = f"({app_code})" if app_code else ""

    if task_res == 1:
        return "청소가 정상적으로 완료되었습니다."
    if task_res == 6:
        return (
            f"{code_prefix}로봇청소기가 너무 오랫동안 일시 중지되었습니다. "
            "작업이 자동으로 종료되었습니다."
        )
    if fault_msg:
        return f"{code_prefix}{fault_msg}"
    if task_res in (2, 3, 4, 5):
        return "사용자에 의해 청소가 중단되었습니다."
    return "청소가 중단되었습니다."


class NarwalLastCleanResultSensor(_NarwalBaseSensor):
    """Summary title of the most recent cleaning report (e.g. '진공 후 물걸레 청소 중단')."""

    _attr_translation_key = "last_clean_result"
    _attr_icon = "mdi:clipboard-check-outline"

    def __init__(self, coordinator: NarwalCloudCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_last_clean_result"

    @property
    def native_value(self) -> str | None:
        report = _latest_report(self.coordinator)
        if not report:
            return None
        return _report_result_title(report)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        report = _latest_report(self.coordinator)
        if not report:
            return {}
        return {
            "task_res": report.get("task_res") or report.get("record_status"),
            "task_type": report.get("task_type"),
            "percent": report.get("percent"),
            "record_id": report.get("record_id"),
        }


class NarwalLastCleanDetailSensor(_NarwalBaseSensor):
    """Detailed result or error message of the most recent cleaning report."""

    _attr_translation_key = "last_clean_detail"
    _attr_icon = "mdi:message-alert-outline"

    def __init__(self, coordinator: NarwalCloudCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_last_clean_detail"

    @property
    def native_value(self) -> str | None:
        report = _latest_report(self.coordinator)
        if not report:
            return None
        return _report_detail_message(report)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        report = _latest_report(self.coordinator)
        if not report:
            return {}
        task_res = report.get("task_res")
        if task_res is None:
            task_res = report.get("record_status")
        if task_res == 1:
            # Normal completion: do not expose transient/non-fatal error codes as a failure cause.
            return {
                "error_code": None,
                "error_raw_code": None,
                "fault_message": None,
                "task_res": task_res,
                "record_id": report.get("record_id"),
            }
        app_code, raw_hex, fault_msg = resolve_fault(report.get("error_code"))
        return {
            "error_code": app_code,
            "error_raw_code": raw_hex,
            "fault_message": fault_msg,
            "task_res": task_res,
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
