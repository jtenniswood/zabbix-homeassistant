"""Poll Zabbix once for all entities in a config entry."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_TOKEN, CONF_URL, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import ImportScope, Snapshot, ZabbixAuthError, ZabbixClient, ZabbixError
from .const import DOMAIN, UPDATE_INTERVAL

_LOGGER = logging.getLogger(__name__)


type ZabbixConfigEntry = ConfigEntry[ZabbixCoordinator]


def make_client(hass: HomeAssistant, data: Mapping[str, Any]) -> ZabbixClient:
    """Create a client from validated connection settings."""
    return ZabbixClient(
        async_get_clientsession(hass),
        data[CONF_URL],
        data[CONF_API_TOKEN],
        data[CONF_VERIFY_SSL],
    )


class ZabbixCoordinator(DataUpdateCoordinator[Snapshot]):
    """Fetch and distribute current monitoring data."""

    def __init__(self, hass: HomeAssistant, entry: ZabbixConfigEntry) -> None:
        """Set up shared client and poll schedule."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=UPDATE_INTERVAL,
            always_update=False,
        )
        self.scope = ImportScope.from_options(entry.options)
        self.client = make_client(hass, entry.data)

    async def _async_setup(self) -> None:
        """Prepare the client before the first poll."""
        try:
            await self.client.async_connect()
        except ZabbixError as err:
            raise UpdateFailed(str(err)) from err

    async def _async_update_data(self) -> Snapshot:
        """Refresh all monitoring data in a single coordinator update."""
        try:
            return await self.client.async_snapshot(self.scope)
        except ZabbixAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except ZabbixError as err:
            raise UpdateFailed(str(err)) from err
