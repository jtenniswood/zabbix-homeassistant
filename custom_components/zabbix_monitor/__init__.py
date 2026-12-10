"""Import Zabbix monitoring data into Home Assistant."""

from dataclasses import replace

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry
from homeassistant.helpers.storage import Store

from .api import Host, ImportScope
from .const import DOMAIN
from .coordinator import ZabbixConfigEntry, ZabbixCoordinator
from .entity import async_remove_excluded_entities, async_watch_import_visibility

PLATFORMS = (Platform.SENSOR, Platform.BINARY_SENSOR, Platform.EVENT)


async def async_setup_entry(hass: HomeAssistant, entry: ZabbixConfigEntry) -> bool:
    """Set up polling and load the entity platforms."""
    options = entry.options
    coordinator = ZabbixCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if entry.options is options:
        async_remove_excluded_entities(entry)
    coordinator.events_ready = True
    async_watch_import_visibility(entry)

    registry = device_registry.async_get(hass)
    known_hosts: dict[str, Host] = {}
    prefix = f"{entry.entry_id}_"

    @callback
    def sync_host_names() -> None:
        nonlocal known_hosts
        if not coordinator.last_update_success or coordinator.data.hosts == known_hosts:
            return
        known_hosts = coordinator.data.hosts
        for device in device_registry.async_entries_for_config_entry(
            registry, entry.entry_id
        ):
            for domain, identifier in device.identifiers:
                if (
                    domain == DOMAIN
                    and identifier.startswith(prefix)
                    and (host := known_hosts.get(identifier.removeprefix(prefix)))
                    is not None
                    and device.name != host.name
                ):
                    registry.async_update_device(device.id, name=host.name)

    sync_host_names()
    entry.async_on_unload(coordinator.async_add_listener(sync_host_names))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ZabbixConfigEntry) -> bool:
    """Unload the platforms and their update listeners."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    entry: ZabbixConfigEntry,
    device: device_registry.DeviceEntry,
) -> bool:
    """Remove the machine from the import before Home Assistant deletes it."""
    if entry.state is not ConfigEntryState.LOADED:
        return False
    if not entry.runtime_data.last_update_success:
        return False

    prefix = f"{entry.entry_id}_"
    for domain, identifier in device.identifiers:
        if domain != DOMAIN or not identifier.startswith(prefix):
            continue
        host_id = identifier.removeprefix(prefix)
        if not host_id.isdecimal():
            continue

        scope = ImportScope.from_options(entry.options)
        if scope.host_ids is None:
            if host_id in scope.excluded_host_ids:
                return True
            scope = replace(scope, excluded_host_ids=(*scope.excluded_host_ids, host_id))
        elif host_id in scope.host_ids:
            scope = replace(
                scope, host_ids=tuple(key for key in scope.host_ids if key != host_id)
            )
        else:
            return True

        hass.config_entries.async_update_entry(
            entry, options={**entry.options, **scope.as_options()}
        )
        hass.config_entries.async_schedule_reload(entry.entry_id)
        return True

    return False


async def async_remove_entry(hass: HomeAssistant, entry: ZabbixConfigEntry) -> None:
    """Remove the saved event position when the integration is deleted."""
    await Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.incidents").async_remove()
