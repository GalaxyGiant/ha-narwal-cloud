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
from .error_codes import is_non_fatal_fault, resolve_fault
from .map_renderer import narwal_map_from_detail
from .protocol import NarwalCleanPlan, NarwalMap, NarwalPose

MAP_REFRESH_INTERVAL = timedelta(minutes=5)
LIVE_DISPLAY_MAP_INTERVAL = timedelta(seconds=3)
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
        self._live_display_updated_at: datetime | None = None
        self._live_display_task: asyncio.Task[None] | None = None
        self.live_pose: NarwalPose | None = None
        self.live_pose_updated_at: int = 0
        self.live_trajectory: dict[int, tuple[float, float]] = {}
        self.active_fault_code: str | None = None
        self.active_fault_raw_code: str | None = None
        self.active_fault_message: str | None = None
        self._was_active: bool = False

        # Streamlined cleaning controls (auto-synced from latest record until user overrides)
        self.clean_strategy: str = "freo"  # "freo" | "custom"
        self.cleaning_mode: int = 4        # 4=진공&물걸레, 5=진공 후 물걸레, 2=진공, 3=물걸레
        self.cleaning_cycles: int = 1      # 1..3
        self.suction_power: int = 2        # 1..3
        self.mop_humidity: int = 2         # 1..3
        self.cleaning_precision: int = 1   # 1=표준, 2=정밀
        self._user_overridden_options: set[str] = set()
        self._options_synced_record_id: Any = None
        self.selected_rooms: list[int] = []
        self._known_room_ids: set[int] = set()

    def set_user_option(self, key: str, value: Any) -> None:
        """Store a user-selected cleaning option so polling does not overwrite it."""
        setattr(self, key, value)
        self._user_overridden_options.add(key)

    def _preferred_room_order(self) -> list[int]:
        """Return the most recent app cleaning order from latest record/detail."""
        for source in (self.latest_detail, self.latest_record):
            if not isinstance(source, dict):
                continue
            clean_task = source.get("clean_task")
            if isinstance(clean_task, dict):
                items = clean_task.get("items")
                if isinstance(items, list) and items:
                    ordered: list[tuple[int, int]] = []
                    for idx, item in enumerate(items):
                        if not isinstance(item, dict):
                            continue
                        zone = item.get("zone")
                        if isinstance(zone, dict) and zone.get("zone_id"):
                            ordered.append(
                                (int(item.get("order") or idx + 1), int(zone["zone_id"]))
                            )
                    if ordered:
                        ordered.sort(key=lambda pair: pair[0])
                        return [rid for _, rid in ordered]
            clean_order = source.get("clean_order")
            if isinstance(clean_order, list) and clean_order:
                return [int(rid) for rid in clean_order]
        return []

    def sync_discovered_rooms(self) -> None:
        """Register newly discovered rooms in app-preferred order (default ON)."""
        available = [room.room_id for room in self.map_data.rooms]
        new_ids = [rid for rid in available if rid not in self._known_room_ids]
        if not new_ids:
            return
        preferred = self._preferred_room_order()
        ordered_new = [rid for rid in preferred if rid in new_ids]
        for rid in new_ids:
            if rid not in ordered_new:
                ordered_new.append(rid)
        for rid in ordered_new:
            self._known_room_ids.add(rid)
            if rid not in self.selected_rooms:
                self.selected_rooms.append(rid)

    def select_room(self, room_id: int) -> None:
        """Enable a room and append it to the end of the cleaning order."""
        if room_id not in self.selected_rooms:
            self.selected_rooms.append(room_id)

    def deselect_room(self, room_id: int) -> None:
        """Disable a room and remove it from the cleaning order."""
        if room_id in self.selected_rooms:
            self.selected_rooms.remove(room_id)

    def room_order_position(self, room_id: int) -> int | None:
        """Return 1-based cleaning order position for a room, or None if OFF."""
        try:
            return self.selected_rooms.index(room_id) + 1
        except ValueError:
            return None

    def room_order_text(self) -> str:
        """Format the active cleaning order as a comma-separated room name list."""
        names = {room.room_id: room.name for room in self.map_data.rooms}
        return ", ".join(names.get(rid, str(rid)) for rid in self.selected_rooms)

    def set_room_order_from_text(self, raw: str) -> None:
        """Parse comma/arrow-separated room names or IDs into selected_rooms order."""
        rooms = self.map_data.rooms
        if not rooms:
            return
        by_norm_name: dict[str, int] = {}
        valid_ids: set[int] = set()
        for room in rooms:
            valid_ids.add(room.room_id)
            norm = "".join(room.name.lower().split())
            by_norm_name[norm] = room.room_id
            by_norm_name[room.name.strip().lower()] = room.room_id

        normalized = raw.replace("→", ",").replace(">", ",").replace("\n", ",")
        new_order: list[int] = []
        for token in normalized.split(","):
            part = token.strip()
            if not part:
                continue
            rid: int | None = None
            if part.isdigit() and int(part) in valid_ids:
                rid = int(part)
            else:
                key = "".join(part.lower().split())
                rid = by_norm_name.get(key) or by_norm_name.get(part.lower())
            if rid is not None and rid not in new_order:
                new_order.append(rid)

        self.selected_rooms = new_order

    def _sync_options_from_record(self, record: dict[str, Any]) -> None:
        """Initialize cleaning options from the most recent record's clean_task."""
        record_id = record.get("record_id")
        if record_id and record_id == self._options_synced_record_id:
            return
        clean_task = record.get("clean_task")
        if not isinstance(clean_task, dict):
            return
        items = clean_task.get("items")
        if not isinstance(items, list) or not items:
            return
        param = items[0].get("param") if isinstance(items[0], dict) else None
        if not isinstance(param, dict):
            return

        option = clean_task.get("option") if isinstance(clean_task.get("option"), dict) else {}
        is_smart = bool(param.get("enable_smart_mode") or option.get("enable_smart_mode"))
        mode = param.get("mode")

        if "clean_strategy" not in self._user_overridden_options:
            self.clean_strategy = "freo" if (is_smart or mode == 1) else "custom"
        if "cleaning_mode" not in self._user_overridden_options and mode in (2, 3, 4, 5):
            self.cleaning_mode = int(mode)
        if "suction_power" not in self._user_overridden_options:
            fan = param.get("fan_level")
            if isinstance(fan, int) and 1 <= fan <= 3:
                self.suction_power = fan
        if "mop_humidity" not in self._user_overridden_options:
            hum = param.get("mop_humidity")
            if isinstance(hum, int) and 1 <= hum <= 3:
                self.mop_humidity = hum
        if "cleaning_cycles" not in self._user_overridden_options:
            cycles = max(
                int(param.get("sweep_time") or 0),
                int(param.get("mop_time") or 0),
                int(param.get("sweep_mop_sync_time") or 0),
            )
            if 1 <= cycles <= 3:
                self.cleaning_cycles = cycles
        if "cleaning_precision" not in self._user_overridden_options:
            overlap = param.get("overlap_level")
            if isinstance(overlap, int) and 1 <= overlap <= 2:
                self.cleaning_precision = overlap
        self._options_synced_record_id = record_id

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
            is_active = not bool(status.get("free")) and (
                not bool(status.get("in_station")) or bool(status.get("station_work"))
            )
            just_started = not self._was_active and is_active
            just_finished = self._was_active and not is_active
            self._was_active = is_active

            if just_started:
                self.live_trajectory.clear()
            elif just_finished:
                self.live_trajectory.clear()
                self.live_pose = self.map_data.station
                self.live_pose_updated_at = int(now.timestamp() * 1000)

            if is_active and (
                self._live_display_updated_at is None
                or now - self._live_display_updated_at >= LIVE_DISPLAY_MAP_INTERVAL
            ):
                if (
                    self._live_display_task is None
                    or self._live_display_task.done()
                ):
                    self._live_display_task = asyncio.create_task(
                        self._async_refresh_live_display_map(),
                        name=f"{DOMAIN}-live-display-map",
                    )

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

            status = self._apply_fault_state(status)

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
            self._sync_options_from_record(latest)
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

    def _apply_fault_state(self, status: dict[str, Any]) -> dict[str, Any]:
        """Track live faults without leaking past cleaning-record errors into docked state.

        On Z10 Ultra, ``work-status/get`` may keep ``in_station=False`` while
        charging at the dock, while ``subtitle_info.status == "6"`` indicates
        the robot is docked/standby at the station and ``working_progress``
        resets to 0.
        """
        raw_fault = bool(status.get("fault"))
        raw_code = status.get("fault_code")
        raw_content = status.get("fault_content")
        subtitle = status.get("subtitle_info")
        subtitle_status = (
            str(subtitle.get("status")) if isinstance(subtitle, dict) else ""
        )
        in_station = bool(status.get("in_station")) or subtitle_status == "6"
        is_free = bool(status.get("free"))

        work_info = (
            (status.get("extend_data") or {}).get("work_status")
            if isinstance(status.get("extend_data"), dict)
            else None
        )
        working_progress = (
            int(work_info.get("working_progress") or 0)
            if isinstance(work_info, dict)
            else 0
        )

        if is_non_fatal_fault(raw_code):
            # Ignore transient/auto-recovering station status codes (e.g. 0x01010072)
            # that Narwal's official app does not treat as active robot errors.
            raw_fault = False
            raw_code = None
            raw_content = None

        if raw_fault or (raw_code not in (None, 0, "0", "")):
            app_code, raw_hex, msg = resolve_fault(raw_code, raw_content)
            self.active_fault_code = app_code
            self.active_fault_raw_code = raw_hex
            self.active_fault_message = msg
        elif in_station or not is_free or working_progress == 0:
            # Docked/charging, resumed work, or cleared work_status -> normal state.
            self.active_fault_code = None
            self.active_fault_raw_code = None
            self.active_fault_message = None
        else:
            # Robot is still stuck mid-task outside the dock (in_station=False,
            # free=True, working_progress > 0): keep unresolved fault active.
            if (
                self.active_fault_code is None
                and self.active_fault_message is None
                and isinstance(self.latest_record, dict)
            ):
                rec_err = self.latest_record.get("error_code")
                if rec_err not in (None, 0, "0", "") and not is_non_fatal_fault(rec_err):
                    app_code, raw_hex, msg = resolve_fault(rec_err)
                    self.active_fault_code = app_code
                    self.active_fault_raw_code = raw_hex
                    self.active_fault_message = msg

        has_fault = bool(
            self.active_fault_code is not None
            or self.active_fault_message is not None
        )
        return {
            **status,
            "in_station": in_station,
            "fault": has_fault,
            "fault_code": self.active_fault_code if has_fault else None,
            "fault_raw_code": self.active_fault_raw_code if has_fault else None,
            "fault_message": self.active_fault_message if has_fault else None,
        }

    def ordered_live_trajectory(self) -> list[tuple[float, float]]:
        """Return accumulated live trajectory points in index order."""
        if not self.live_trajectory:
            return []
        return [self.live_trajectory[idx] for idx in sorted(self.live_trajectory)]

    async def _async_refresh_live_display_map(self) -> None:
        """Capture live robot pose and incremental trajectory from MQTT."""
        self._live_display_updated_at = datetime.now().astimezone()
        try:
            display = await self.client.async_get_display_map(
                self.device_id, self.product_id
            )
        except NarwalCloudError:
            _LOGGER.debug("Narwal live display_map unavailable", exc_info=True)
            return

        changed = False
        if display.robot_pose is not None:
            self.live_pose = display.robot_pose
            self.live_pose_updated_at = display.timestamp_ms or int(
                datetime.now().timestamp() * 1000
            )
            changed = True
        if display.trajectory_points:
            start_idx = display.trajectory_start_index
            if self.live_trajectory and start_idx < 20 and max(self.live_trajectory) > 100:
                self.live_trajectory.clear()
            for offset, pt in enumerate(display.trajectory_points):
                self.live_trajectory[start_idx + offset] = pt
            changed = True
        if changed and self.data is not None:
            self.async_set_updated_data({**self.data})

    def async_request_map_refresh(self) -> None:
        """Schedule a live display-map or full-map refresh without blocking camera."""
        if self._was_active:
            if self._live_display_task is None or self._live_display_task.done():
                self._live_display_task = self.hass.async_create_task(
                    self._async_refresh_live_display_map(),
                    name=f"{DOMAIN}-live-display-camera-refresh",
                )
            return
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
