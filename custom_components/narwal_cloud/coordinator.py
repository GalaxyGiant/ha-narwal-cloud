"""Data coordinator for Narwal Cloud."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import NarwalCloudAuthError, NarwalCloudClient, NarwalCloudError
from .const import DEFAULT_SCAN_INTERVAL, DOMAIN
from .map_renderer import narwal_map_from_detail
from .protocol import NarwalCleanPlan, NarwalMap

MAP_REFRESH_INTERVAL = timedelta(minutes=5)
HISTORY_REFRESH_INTERVAL = timedelta(minutes=5)
CONSUMABLES_REFRESH_INTERVAL = timedelta(minutes=5)
_LOGGER = logging.getLogger(__name__)


class NarwalCloudCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Poll Narwal cloud state, consumables, live map, and cleaning history."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: NarwalCloudClient,
        device_id: str,
        product_id: str,
        scan_interval: timedelta = DEFAULT_SCAN_INTERVAL,
    ) -> None:
        super().__init__(
            hass,
            logger=logging.getLogger(__name__),
            name=DOMAIN,
            update_interval=scan_interval,
        )
        self.client = client
        self.device_id = device_id
        self.product_id = product_id
        self.map_data = NarwalMap()
        self.clean_plans: tuple[NarwalCleanPlan, ...] = ()
        self.latest_record: dict[str, Any] | None = None
        self.latest_detail: dict[str, Any] | None = None
        self.dust_bag_info: dict[str, Any] = {}
        self._consumables: list[dict[str, Any]] = []
        self._consumables_updated_at: datetime | None = None
        self._history_updated_at: datetime | None = None
        self._map_updated_at: datetime | None = None
        self._map_attempted_at: datetime | None = None
        self._map_refresh_task: asyncio.Task[None] | None = None
        self._was_active: bool = False

        # Streamlined cleaning controls
        self.clean_strategy: str = "freo"  # "freo" | "custom"
        self.cleaning_mode: int = 4        # 4=진공&물걸레, 5=진공 후 물걸레, 2=진공, 3=물걸레
        self.cleaning_cycles: int = 1      # 1..3
        self.suction_power: int = 2        # 1..3
        self.mop_humidity: int = 2         # 1..3
        self.cleaning_precision: int = 1   # 1=표준, 2=정밀
        self.selected_rooms: set[int] = set()

    @property
    def effective_cleaning_mode(self) -> int:
        """Return the MQTT mode code sent on start (1 for Freo, 2-5 for custom)."""
        if self.clean_strategy == "freo":
            return 1
        return self.cleaning_mode

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            device, status = await asyncio.gather(
                self.client.async_get_device_info(self.device_id, self.product_id),
                self.client.async_get_work_status(self.device_id, self.product_id),
            )
            base_status = await self._async_get_base_status()
            status = {**status, **base_status}

            now = datetime.now().astimezone()
            is_active = not bool(status.get("in_station")) and not bool(status.get("free"))
            just_finished = self._was_active and not is_active
            self._was_active = is_active

            if (
                self._consumables_updated_at is None
                or just_finished
                or now - self._consumables_updated_at >= CONSUMABLES_REFRESH_INTERVAL
            ):
                self._consumables = await self._async_get_consumables()
                self.dust_bag_info = await self._async_get_dust_bag_info()
                self._consumables_updated_at = now

            if (
                self._history_updated_at is None
                or just_finished
                or now - self._history_updated_at >= HISTORY_REFRESH_INTERVAL
            ):
                await self._async_refresh_history()
                self._history_updated_at = now

            last_map_activity = self._map_updated_at or self._map_attempted_at
            if (
                last_map_activity is None
                or now - last_map_activity >= MAP_REFRESH_INTERVAL
            ):
                if (
                    self._map_refresh_task is None
                    or self._map_refresh_task.done()
                ):
                    self._map_refresh_task = asyncio.create_task(
                        self._async_refresh_map_metadata(),
                        name=f"{DOMAIN}-map-refresh",
                    )
        except NarwalCloudAuthError as err:
            raise ConfigEntryAuthFailed from err
        except NarwalCloudError as err:
            raise UpdateFailed(str(err)) from err

        return {
            "device": device,
            "status": status,
            "map": self.map_data,
            "clean_plans": self.clean_plans,
            "consumables": self._consumables,
            "dust_bag": self.dust_bag_info,
            "latest_record": self.latest_record,
            "latest_detail": self.latest_detail,
        }

    async def _async_get_base_status(self) -> dict[str, int]:
        """Read optional live battery data without failing core polling."""
        try:
            return await self.client.async_get_base_status(
                self.device_id, self.product_id
            )
        except NarwalCloudError:
            _LOGGER.debug(
                "Unable to refresh Narwal battery status",
                exc_info=True,
            )
            return {}

    async def _async_get_consumables(self) -> list[dict[str, Any]]:
        """Read optional consumables without failing integration setup."""
        try:
            return await self.client.async_get_consumables(
                self.device_id, self.product_id
            )
        except NarwalCloudError:
            _LOGGER.warning(
                "Unable to refresh Narwal consumable data",
                exc_info=True,
            )
            return list(self._consumables)

    async def _async_get_dust_bag_info(self) -> dict[str, Any]:
        """Read optional dust bag health/days without failing polling."""
        try:
            return await self.client.async_get_dust_bag_info(
                self.device_id, self.product_id
            )
        except NarwalCloudError:
            _LOGGER.debug("Unable to refresh dust bag info", exc_info=True)
            return dict(self.dust_bag_info)

    async def _async_refresh_history(self) -> None:
        """Fetch latest work record and its detailed map/trajectory report."""
        try:
            latest = await self.client.async_get_latest_work_record(
                self.device_id, self.product_id
            )
            if not latest:
                return
            self.latest_record = latest
            record_id = latest.get("record_id")
            if not record_id:
                return
            prev_id = (
                self.latest_detail.get("record_id")
                if isinstance(self.latest_detail, dict)
                else None
            )
            if prev_id != record_id or self.latest_detail is None:
                detail = await self.client.async_get_clean_record_detail(
                    self.device_id, self.product_id, str(record_id)
                )
                if detail:
                    self.latest_detail = detail
                    if not self.map_data.compressed_grid or not self.map_data.rooms:
                        self.map_data = narwal_map_from_detail(detail)
                        self._map_updated_at = datetime.now().astimezone()
        except NarwalCloudError:
            _LOGGER.debug("Unable to refresh Narwal cleaning history", exc_info=True)

    async def _async_refresh_map_metadata(
        self, refresh_plans: bool = True
    ) -> None:
        """Refresh live MQTT map data without blocking core device polling."""
        self._map_attempted_at = datetime.now().astimezone()
        try:
            map_data = await self.client.async_get_map(
                self.device_id, self.product_id
            )
            clean_plans = self.clean_plans
            if refresh_plans or not clean_plans:
                clean_plans = await self.client.async_get_clean_plans(
                    self.device_id, self.product_id
                )
            self.map_data = map_data
            self.clean_plans = clean_plans
            self._map_updated_at = datetime.now().astimezone()
            if self.data is not None:
                self.async_set_updated_data(
                    {
                        **self.data,
                        "map": self.map_data,
                        "clean_plans": self.clean_plans,
                    }
                )
        except NarwalCloudError:
            # On models like Z10 Ultra, MQTT map/get_map does not answer while
            # docked; keep the HTTP detail-derived floorplan intact.
            if (
                not self.map_data.compressed_grid
                and isinstance(self.latest_detail, dict)
            ):
                self.map_data = narwal_map_from_detail(self.latest_detail)
                self._map_updated_at = datetime.now().astimezone()
            _LOGGER.debug("Narwal live MQTT map is temporarily unavailable", exc_info=True)

    @property
    def map_updated_at(self) -> datetime | None:
        """Return the time the latest cloud map completed loading."""
        return self._map_updated_at

    def async_request_map_refresh(self) -> None:
        """Schedule a map refresh without blocking a camera request."""
        if self._map_refresh_task is None or self._map_refresh_task.done():
            self._map_refresh_task = self.hass.async_create_task(
                self._async_refresh_map_metadata(refresh_plans=False),
                name=f"{DOMAIN}-map-camera-refresh",
            )

    async def async_refresh_rooms(self) -> None:
        """Refresh map rooms from MQTT or latest HTTP cleaning detail."""
        if self._map_refresh_task is not None and not self._map_refresh_task.done():
            await self._map_refresh_task
        else:
            await self._async_refresh_map_metadata(refresh_plans=True)
        if not self.map_data.rooms:
            await self._async_refresh_history()

    def room_templates_for_mode(self, mode: int) -> dict[int, bytes]:
        """Return exact official room templates for a cleaning mode."""
        plan = next((plan for plan in self.clean_plans if plan.mode == mode), None)
        return dict(plan.room_templates) if plan is not None else {}
