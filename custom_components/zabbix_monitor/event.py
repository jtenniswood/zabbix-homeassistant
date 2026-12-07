"""Deliver Zabbix incident activity to Home Assistant automations."""

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import Host
from .coordinator import ZabbixConfigEntry
from .entity import ZabbixEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ZabbixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Expose one incident event entity for each enabled Zabbix instance."""
    if entry.runtime_data.incidents is not None:
        async_add_entities([ZabbixIncidentEvent(entry)])


class ZabbixIncidentEvent(ZabbixEntity, EventEntity):
    """Report opened and recovered problems in Zabbix event order."""

    _attr_event_types = ["opened", "recovered"]

    def __init__(self, entry: ZabbixConfigEntry) -> None:
        super().__init__(
            entry,
            Host("server", entry.title),
            "event",
            "incidents",
            "Incident activity",
        )
        self._signal = entry.runtime_data.incidents.signal

    async def async_added_to_hass(self) -> None:
        """Listen for incident events."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, self._signal, self._on_incident)
        )

    @callback
    def _on_incident(self, action: str, attributes: dict[str, str | int]) -> None:
        self._trigger_event(action, attributes)
        self.async_write_ha_state()
