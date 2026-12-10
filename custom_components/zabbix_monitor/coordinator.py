"""Poll Zabbix once for all entities in a config entry."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from time import perf_counter
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_TOKEN, CONF_URL, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import ImportScope, Snapshot, ZabbixAuthError, ZabbixClient, ZabbixError
from .const import DOMAIN, UPDATE_INTERVAL
from .incidents import IncidentMonitor
from .service_levels import ServiceLevelMonitor
from .summary import EntitySelection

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
        self.selection = EntitySelection.from_options(entry.options)
        self.age_limits: dict[str, float] = entry.options.get("age_limits", {})
        self.last_success_at: datetime | None = None
        self.last_refresh_ms: int | None = None
        self.poll_signal = f"{DOMAIN}_poll_{entry.entry_id}"
        self.client = make_client(hass, entry.data)
        self.events_ready = False
        self.incidents = (
            IncidentMonitor(
                hass,
                entry.entry_id,
                entry.data[CONF_URL],
                self.client,
                self.scope,
                entry.options.get("hide_suppressed", True),
            )
            if entry.options.get("import_incidents")
            else None
        )

        selections = entry.options.get("service_levels", {})
        self.service_levels = (
            ServiceLevelMonitor(self.client, selections) if selections else None
        )

    async def _async_setup(self) -> None:
        """Prepare the client before the first poll."""
        try:
            await self.client.async_connect()
        except ZabbixError as err:
            raise UpdateFailed(str(err)) from err

    async def _async_update_data(self) -> Snapshot:
        """Refresh all monitoring data in a single coordinator update."""
        started = perf_counter()
        try:
            data = await self.client.async_snapshot(self.scope, self.selection)
        except ZabbixAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except ZabbixError as err:
            raise UpdateFailed(str(err)) from err
        self.last_success_at = dt_util.utcnow()
        if self.incidents is not None:
            await self.incidents.async_refresh(data, events_ready=self.events_ready)
        if self.service_levels is not None:
            await self.service_levels.async_refresh()
        self.last_refresh_ms = round((perf_counter() - started) * 1000)
        return self.selection.project(data) if self.selection else data

    @callback
    def _async_refresh_finished(self) -> None:
        """Notify poll listeners after the coordinator has published the new data."""
        if self.last_update_success:
            async_dispatcher_send(self.hass, self.poll_signal)
            if self.incidents is not None:
                self.hass.loop.call_soon(self.incidents.async_dispatch_events)
