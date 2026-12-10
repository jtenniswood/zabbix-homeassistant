"""Current problem states from Zabbix triggers."""

from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .api import Host, Item, Trigger
from .coordinator import ZabbixConfigEntry
from .entity import ZabbixEntity, async_discover_entities
from .metadata import item_icon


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
    if entry.runtime_data.selection and entry.runtime_data.selection.include_summary:
        async_discover_entities(
            entry,
            lambda snapshot: {
                host_id: snapshot.hosts[host_id] for host_id in snapshot.attention
            },
            lambda host: ZabbixHostAttentionSensor(entry, host),
            async_add_entities,
        )
    if entry.runtime_data.age_limits:
        async_discover_entities(
            entry,
            lambda snapshot: {
                item_id: item
                for item_id, item in snapshot.items.items()
                if item_id in entry.runtime_data.age_limits
            },
            lambda item: ZabbixStaleReadingSensor(entry, item),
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
    def icon(self) -> str | None:
        """Show the resource when healthy and the default icon otherwise."""
        if (trigger := self._trigger) is None or trigger.is_problem is not False:
            return None
        icons = {item_icon(key) for key in trigger.item_keys}
        return icons.pop() if len(icons) == 1 else None

    @property
    def extra_state_attributes(self) -> dict[str, int | tuple[str, ...]]:
        """Expose Zabbix severity and the IDs of the visible hosts involved."""
        if (trigger := self._trigger) is None:
            return {}
        return {
            "zabbix_severity": trigger.severity,
            "zabbix_host_ids": trigger.host_ids,
        }


class ZabbixStaleReadingSensor(ZabbixEntity, BinarySensorEntity, RestoreEntity):
    """Report a problem when an opted-in measurement exceeds its maximum age."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, entry: ZabbixConfigEntry, item: Item) -> None:
        super().__init__(
            entry,
            entry.runtime_data.data.hosts[item.host_id],
            "stale",
            item.id,
            f"{item.name} stale",
        )
        self._item_id = item.id
        self._max_age = timedelta(hours=entry.runtime_data.age_limits[item.id])
        self._restored_sample: datetime | None = None

    async def async_added_to_hass(self) -> None:
        """Restore the known sample timestamp and track the passage of time."""
        await super().async_added_to_hass()
        if state := await self.async_get_last_state():
            if (value := state.attributes.get("zabbix_last_measured")) and isinstance(
                value, str
            ):
                self._restored_sample = dt_util.parse_datetime(value)
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.coordinator.poll_signal, self.async_write_ha_state
            )
        )

    @property
    def _latest_sample(self) -> datetime | None:
        item = self.coordinator.data.items.get(self._item_id)
        return (
            item.last_measured if item and item.last_measured else self._restored_sample
        )

    @property
    def available(self) -> bool:
        return super().available and self._item_id in self.coordinator.data.items

    @property
    def is_on(self) -> bool | None:
        if (sample := self._latest_sample) is None:
            return None
        return dt_util.utcnow() - sample > self._max_age

    @property
    def extra_state_attributes(self) -> dict[str, str | float]:
        attrs = {"maximum_age_hours": self._max_age.total_seconds() / 3600}
        if (sample := self._latest_sample) is not None:
            attrs["zabbix_last_measured"] = sample.isoformat()
        return attrs


class ZabbixHostAttentionSensor(ZabbixEntity, BinarySensorEntity):
    """Show whether Zabbix reports a serious problem for a monitored host."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_translation_key = "health"

    def __init__(self, entry: ZabbixConfigEntry, host: Host) -> None:
        super().__init__(entry, host, "attention", host.id)
        self._host_id = host.id

    @property
    def available(self) -> bool:
        return super().available and self._host_id in self.coordinator.data.attention

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.data.attention.get(self._host_id)
