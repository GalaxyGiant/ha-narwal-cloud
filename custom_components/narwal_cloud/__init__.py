"""Set up the unofficial Narwal cloud integration."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import timedelta

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import NarwalCloudClient, NarwalCloudError
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_CLIENT_UUID,
    CONF_COUNTRY,
    CONF_DEVICE_ID,
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_PRODUCT_ID,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .coordinator import NarwalCloudCoordinator
from .mqtt import PROBE_REQUEST_SUFFIXES

type NarwalCloudConfigEntry = ConfigEntry[NarwalCloudCoordinator]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_PROBE_HISTORY = "probe_history"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_TOPICS = "topics"
ATTR_LISTEN_SECONDS = "listen_seconds"
ATTR_INCLUDE_STATUS = "include_status"

# Frequent status broadcasts are hidden by default so history messages stand out.
_STATUS_TOPICS = {"status/robot_base_status", "status/working_status"}

PROBE_HISTORY_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_TOPICS, default=["info/get_clean_time_line"]): vol.All(
            cv.ensure_list, [vol.In(PROBE_REQUEST_SUFFIXES)]
        ),
        vol.Optional(ATTR_LISTEN_SECONDS, default=15): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=600)
        ),
        vol.Optional(ATTR_INCLUDE_STATUS, default=False): cv.boolean,
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register Narwal Cloud services."""

    async def _probe_history(call: ServiceCall) -> ServiceResponse:
        entries = [
            entry
            for entry in hass.config_entries.async_entries(DOMAIN)
            if entry.state is ConfigEntryState.LOADED
            and entry.entry_id
            == call.data.get(ATTR_CONFIG_ENTRY_ID, entry.entry_id)
        ]
        if not entries:
            raise ServiceValidationError("No loaded Narwal Cloud entry was found")
        coordinator: NarwalCloudCoordinator = entries[0].runtime_data
        try:
            messages = await coordinator.client.async_probe_history(
                coordinator.device_id,
                coordinator.product_id,
                tuple(call.data[ATTR_TOPICS]),
                call.data[ATTR_LISTEN_SECONDS],
            )
        except NarwalCloudError as err:
            raise HomeAssistantError(str(err)) from err
        if not call.data[ATTR_INCLUDE_STATUS]:
            messages = [
                message
                for message in messages
                if message["topic"] not in _STATUS_TOPICS
            ]
        return {"messages": messages}

    hass.services.async_register(
        DOMAIN,
        SERVICE_PROBE_HISTORY,
        _probe_history,
        schema=PROBE_HISTORY_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: NarwalCloudConfigEntry
) -> bool:
    """Set up Narwal Cloud from one config entry."""
    data: Mapping[str, str] = entry.data

    async def _store_tokens(access_token: str, refresh_token: str) -> None:
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_COUNTRY: client.country,
                CONF_ACCESS_TOKEN: access_token,
                CONF_REFRESH_TOKEN: refresh_token,
            },
        )

    client = NarwalCloudClient(
        async_get_clientsession(hass),
        data[CONF_ACCESS_TOKEN],
        data[CONF_REFRESH_TOKEN],
        data.get(CONF_CLIENT_UUID, uuid.uuid4().hex),
        on_token_update=_store_tokens,
        email=data.get(CONF_EMAIL),
        password=data.get(CONF_PASSWORD),
        country=data.get(CONF_COUNTRY),
    )
    coordinator = NarwalCloudCoordinator(
        hass,
        client,
        data[CONF_DEVICE_ID],
        data[CONF_PRODUCT_ID],
        timedelta(
            seconds=entry.options.get(
                CONF_SCAN_INTERVAL,
                DEFAULT_SCAN_INTERVAL.total_seconds(),
            )
        ),
    )
    await coordinator.async_config_entry_first_refresh()
    if entry.data.get(CONF_COUNTRY) != client.country:
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_COUNTRY: client.country,
            },
        )
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(
        entry,
        [
            Platform.VACUUM,
            Platform.BINARY_SENSOR,
            Platform.SELECT,
            Platform.BUTTON,
            Platform.CAMERA,
            Platform.SENSOR,
        ],
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: NarwalCloudConfigEntry) -> bool:
    """Unload a Narwal Cloud config entry."""
    return await hass.config_entries.async_unload_platforms(
        entry,
        [
            Platform.VACUUM,
            Platform.BINARY_SENSOR,
            Platform.SELECT,
            Platform.BUTTON,
            Platform.CAMERA,
            Platform.SENSOR,
        ],
    )
