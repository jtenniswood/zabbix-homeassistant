"""Latest readings from Zabbix monitoring items."""

from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.const import MAX_LENGTH_STATE_STATE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import Item
from .coordinator import ZabbixConfigEntry
from .entity import ZabbixEntity, async_discover_entities

FULL_VALUE = "zabbix_full_value"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ZabbixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up a sensor for each non-binary monitoring item."""
    async_discover_entities(
        entry,
        lambda snapshot: snapshot.items,
        lambda item: ZabbixItemSensor(entry, item),
        async_add_entities,
    )


class ZabbixItemSensor(ZabbixEntity, SensorEntity):
    """Expose an item's latest reading and its Zabbix key."""

    _unrecorded_attributes = frozenset({FULL_VALUE})

    def __init__(self, entry: ZabbixConfigEntry, item: Item) -> None:
        """Set up the item on its Zabbix host device."""
        host = entry.runtime_data.data.hosts[item.host_id]
        super().__init__(entry, host, "item", item.id, item.name)
        self._item_id = item.id

    @property
    def _item(self) -> Item | None:
        return self.coordinator.data.items.get(self._item_id)

    @property
    def available(self) -> bool:
        """Mark removed and unsupported items unavailable."""
        return super().available and self._item is not None and self._item.supported

    @property
    def native_value(self) -> float | int | str | None:
        """Expose readings as numbers or Home Assistant-sized text."""
        value = self._item.value if self._item else None
        if isinstance(value, str) and len(value) > MAX_LENGTH_STATE_STATE:
            return f"{value[: MAX_LENGTH_STATE_STATE - 1]}…"
        return value

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Use the unit supplied by Zabbix for numeric items."""
        return self._item.unit if self._item else None

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        """Keep full long values accessible without adding them to Recorder."""
        if (item := self._item) is None:
            return {}
        attributes = {"zabbix_key": item.key}
        if isinstance(item.value, str) and len(item.value) > MAX_LENGTH_STATE_STATE:
            attributes[FULL_VALUE] = item.value
        return attributes
