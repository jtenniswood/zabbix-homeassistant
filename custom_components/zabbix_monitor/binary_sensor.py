"""Current problem states from Zabbix triggers."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import Trigger
from .coordinator import ZabbixConfigEntry
from .entity import ZabbixEntity, async_discover_entities


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ZabbixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up a problem sensor for each enabled trigger."""
    async_discover_entities(
        entry,
        lambda snapshot: snapshot.triggers,
        lambda trigger: ZabbixTriggerSensor(entry, trigger),
        async_add_entities,
    )


class ZabbixTriggerSensor(ZabbixEntity, BinarySensorEntity):
    """Represent a Zabbix trigger as a Home Assistant problem sensor."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, entry: ZabbixConfigEntry, trigger: Trigger) -> None:
        """Add a cross-host trigger only once, on its first visible host."""
        host = entry.runtime_data.data.hosts[trigger.host_ids[0]]
        super().__init__(entry, host, "trigger", trigger.id, trigger.name)
        self._trigger_id = trigger.id

    @property
    def _trigger(self) -> Trigger | None:
        return self.coordinator.data.triggers.get(self._trigger_id)

    @property
    def available(self) -> bool:
        """Mark removed triggers unavailable."""
        return super().available and self._trigger is not None

    @property
    def is_on(self) -> bool | None:
        """Return the problem state, or unknown if evaluation failed."""
        return self._trigger.is_problem if self._trigger else None

    @property
    def extra_state_attributes(self) -> dict[str, int | tuple[str, ...]]:
        """Expose Zabbix severity and the IDs of the visible hosts involved."""
        if (trigger := self._trigger) is None:
            return {}
        return {
            "zabbix_severity": trigger.severity,
            "zabbix_host_ids": trigger.host_ids,
        }
