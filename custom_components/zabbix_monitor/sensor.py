"""Latest readings from Zabbix monitoring items."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import MAX_LENGTH_STATE_STATE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import Host, Item
from .coordinator import ZabbixConfigEntry
from .entity import ZabbixEntity, async_discover_entities

FULL_VALUE = "zabbix_full_value"
LAST_MEASURED = "zabbix_last_measured"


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
    async_add_entities([ZabbixLastPollSensor(entry)])


class ZabbixItemSensor(ZabbixEntity, SensorEntity):
    """Expose an item's latest reading and its Zabbix key."""

    _unrecorded_attributes = frozenset({FULL_VALUE, LAST_MEASURED})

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
        if item.last_measured is not None:
            attributes[LAST_MEASURED] = item.last_measured.isoformat()
        if isinstance(item.value, str) and len(item.value) > MAX_LENGTH_STATE_STATE:
            attributes[FULL_VALUE] = item.value
        return attributes


class ZabbixLastPollSensor(ZabbixEntity, SensorEntity):
    """Keep the last successful poll visible during connection outages."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: ZabbixConfigEntry) -> None:
        super().__init__(
            entry,
            Host("server", entry.title),
            "diagnostic",
            "last_poll",
            "Last successful connection",
        )

    async def async_added_to_hass(self) -> None:
        """Update the timestamp even when the rest of the snapshot is unchanged."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.coordinator.poll_signal, self.async_write_ha_state
            )
        )

    @property
    def available(self) -> bool:
        return True

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.last_success_at
