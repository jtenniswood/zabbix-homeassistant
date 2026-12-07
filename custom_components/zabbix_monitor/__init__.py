"""Import Zabbix monitoring data into Home Assistant."""

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import ZabbixConfigEntry, ZabbixCoordinator

PLATFORMS = (Platform.SENSOR, Platform.BINARY_SENSOR, Platform.EVENT)


async def async_setup_entry(hass: HomeAssistant, entry: ZabbixConfigEntry) -> bool:
    """Set up polling and load the entity platforms."""
    coordinator = ZabbixCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.events_ready = True
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ZabbixConfigEntry) -> bool:
    """Unload the platforms and their update listeners."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
