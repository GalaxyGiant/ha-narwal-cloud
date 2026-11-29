"""Set up the unofficial Narwal cloud integration."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import NarwalCloudClient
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

type NarwalCloudConfigEntry = ConfigEntry[NarwalCloudCoordinator]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.VACUUM,
    Platform.SELECT,
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.SENSOR,
]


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
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: NarwalCloudConfigEntry) -> bool:
    """Unload a Narwal Cloud config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
