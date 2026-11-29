"""Live map and last-cleaning-report map cameras for Narwal Cloud."""

from __future__ import annotations

from datetime import datetime, timezone
import time
import zlib

from homeassistant.components.camera import Camera
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_IDLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, NAME
from .coordinator import NarwalCloudCoordinator
from .map_renderer import (
    map_attributes,
    render_clean_report_map,
    render_map,
    render_map_data,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[NarwalCloudCoordinator],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Register live map, last-clean report map, and Valetudo map-data cameras."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            NarwalLastCleanMapCamera(coordinator),
            NarwalLiveMapCamera(coordinator),
            NarwalLiveMapCamera(coordinator, map_data_json=True),
        ]
    )


class NarwalLastCleanMapCamera(CoordinatorEntity[NarwalCloudCoordinator], Camera):
    """Pure PNG map of the most recent completed cleaning trajectory."""

    _attr_has_entity_name = True
    _attr_translation_key = "last_clean_map"
    _attr_content_type = "image/png"
    _attr_is_streaming = False

    def __init__(self, coordinator: NarwalCloudCoordinator) -> None:
        CoordinatorEntity.__init__(self, coordinator)
        Camera.__init__(self)
        self._attr_unique_id = f"{coordinator.device_id}_last_clean_map"
        self._cached_key: tuple | None = None
        self._cached_image: bytes | None = None

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.device_id)},
            manufacturer=NAME,
        )

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        detail = self.coordinator.data.get("latest_detail")
        if not isinstance(detail, dict):
            return None
        cache_key = (
            detail.get("record_id"),
            detail.get("end_time"),
            len(detail.get("robot_trajectory") or ""),
        )
        if cache_key != self._cached_key or self._cached_image is None:
            self._cached_image = await self.hass.async_add_executor_job(
                render_clean_report_map, detail
            )
            self._cached_key = cache_key
        return self._cached_image or None

    @property
    def state(self) -> datetime | str:
        detail = self.coordinator.data.get("latest_detail")
        if isinstance(detail, dict) and detail.get("end_time"):
            try:
                return datetime.fromtimestamp(int(detail["end_time"]), tz=timezone.utc)
            except (TypeError, ValueError, OSError):
                pass
        return STATE_IDLE


class NarwalLiveMapCamera(CoordinatorEntity[NarwalCloudCoordinator], Camera):
    """Live map camera for HA map cards (uses MQTT pose + HTTP floorplan fallback)."""

    _attr_has_entity_name = True
    _attr_content_type = "image/png"
    _attr_is_streaming = True

    def __init__(
        self,
        coordinator: NarwalCloudCoordinator,
        map_data_json: bool = False,
    ) -> None:
        CoordinatorEntity.__init__(self, coordinator)
        Camera.__init__(self)
        self._map_data_json = map_data_json
        key = "map_data" if map_data_json else "map"
        self._attr_unique_id = f"{coordinator.device_id}_{key}"
        self._attr_translation_key = key
        if map_data_json:
            self._attr_entity_category = EntityCategory.CONFIG
            self._attr_entity_registry_enabled_default = False
        self._cached_key: tuple | None = None
        self._cached_image: bytes | None = None
        self._last_map_request = 0.0

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.device_id)},
            manufacturer=NAME,
        )

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        now = time.monotonic()
        if now - self._last_map_request >= 15:
            self._last_map_request = now
            self.coordinator.async_request_map_refresh()

        map_data = self.coordinator.map_data
        detail = self.coordinator.data.get("latest_detail")
        pose = map_data.robot_pose
        cache_key = (
            map_data.revision,
            map_data.width,
            map_data.height,
            map_data.border,
            zlib.crc32(map_data.compressed_grid),
            map_data.rooms,
            map_data.robot_pose_update_time,
            pose.x if pose else None,
            pose.y if pose else None,
            pose.angle if pose else None,
            detail.get("record_id") if isinstance(detail, dict) else None,
        )
        if cache_key != self._cached_key or self._cached_image is None:
            if self._map_data_json:
                self._cached_image = await self.hass.async_add_executor_job(
                    render_map_data, map_data
                )
            elif isinstance(detail, dict) and detail.get("map_data"):
                self._cached_image = await self.hass.async_add_executor_job(
                    lambda: render_clean_report_map(
                        detail, show_trajectory=False, live_pose=pose
                    )
                )
            else:
                self._cached_image = await self.hass.async_add_executor_job(
                    render_map, map_data
                )
            self._cached_key = cache_key
        return self._cached_image or None

    @property
    def state(self) -> datetime | str:
        """Return the current map frame time."""
        timestamp = self.coordinator.map_data.robot_pose_update_time
        if timestamp:
            if timestamp > 10_000_000_000:
                timestamp /= 1000
            return datetime.fromtimestamp(timestamp, tz=timezone.utc)
        return self.coordinator.map_updated_at or STATE_IDLE

    @property
    def extra_state_attributes(self) -> dict | None:
        """Return map-card attributes on the rendered live map camera."""
        if self._map_data_json:
            return None
        return map_attributes(self.coordinator.map_data)
