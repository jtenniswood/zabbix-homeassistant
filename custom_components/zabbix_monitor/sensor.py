"""Latest readings from Zabbix monitoring items."""

from __future__ import annotations

from datetime import UTC, datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    MAX_LENGTH_STATE_STATE,
    PERCENTAGE,
    EntityCategory,
    UnitOfInformation,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import Host, Item
from .capacity import (
    FREE_SPACE_ITEM_PREFIX,
    PAIRED_CAPACITY_KEYS,
    STORAGE_CAPACITY_KEYS,
)
from .coordinator import ZabbixConfigEntry
from .entity import ZabbixEntity, async_discover_entities
from .metadata import (
    FILESYSTEM_SPACE_KEYS,
    MEMORY_CAPACITY_KEYS,
    SIZE_UNITS,
    SensorMetadata,
    capacity_key,
    item_icon,
    sensor_metadata,
)
from .proxmox import (
    DERIVED_PREFIX,
    is_proxmox_cpu_or_memory_percentage,
    is_proxmox_storage_capacity,
    summary_name,
)
from .service_levels import ServiceLevel

FULL_VALUE = "zabbix_full_value"
LAST_MEASURED = "zabbix_last_measured"
DISK_USED_PERCENT = "zabbix_disk_used_percent"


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
    if entry.runtime_data.incidents is not None:
        async_add_entities(
            [
                ZabbixIncidentSensor(entry, "open", "Open problems"),
                ZabbixIncidentSensor(
                    entry, "unacknowledged", "Unacknowledged problems"
                ),
                ZabbixIncidentSensor(entry, "severity", "Highest active severity"),
            ]
        )

    if entry.runtime_data.service_levels is not None:
        async_add_entities(
            [
                ZabbixServiceLevelSensor(entry, sla_id, service_id, suffix, name, kind)
                for sla_id, selection in entry.runtime_data.service_levels.selections.items()
                for service_id, name in selection["services"].items()
                for suffix, kind in (
                    ("Availability", "availability"),
                    ("Downtime budget", "budget"),
                )
            ]
        )


class ZabbixItemSensor(ZabbixEntity, SensorEntity):
    """Expose an item's latest reading and its Zabbix key."""

    _unrecorded_attributes = frozenset({FULL_VALUE, LAST_MEASURED})

    def __init__(self, entry: ZabbixConfigEntry, item: Item) -> None:
        """Set up the item on its Zabbix host device."""
        host = entry.runtime_data.data.hosts[item.host_id]
        super().__init__(entry, host, "item", item.id, item.name)
        self._item_id = item.id
        selection = self.coordinator.selection
        self._summary = selection is not None and selection.include_summary
        self._proxmox_summary = (
            self._summary and summary_name(item.key, item.name) is not None
        )
        self._attr_icon = item_icon(item.key)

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
    def _metadata(self) -> SensorMetadata:
        if (item := self._item) is None:
            return SensorMetadata(None)
        return sensor_metadata(
            item.unit, item.key, item.tags, item.value_type in {"0", "3"}
        )

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Use Home Assistant's spelling of recognized Zabbix units."""
        return self._metadata.unit

    @property
    def suggested_display_precision(self) -> int | None:
        """Suggest display precision for duration, capacity, and percentage readings."""
        if self.device_class == SensorDeviceClass.DURATION:
            return 2
        if (
            (item := self._item) is not None
            and item.value_type in {"0", "3"}
            and (item.unit == PERCENTAGE or item.unit in SIZE_UNITS)
        ):
            capacity = capacity_key(item.key)
            if (
                capacity is not None and capacity[0] in STORAGE_CAPACITY_KEYS
            ) or is_proxmox_storage_capacity(item.key):
                return 0
            if item.unit == PERCENTAGE and (
                (capacity is not None and capacity[0] in MEMORY_CAPACITY_KEYS)
                or item.key.startswith(("system.cpu.", "vmware.hv.cpu.", "vmware.vm.cpu."))
                or is_proxmox_cpu_or_memory_percentage(item.key)
            ):
                return 0
        if (
            self.suggested_unit_of_measurement is not None
            or self.native_unit_of_measurement == PERCENTAGE
        ):
            return 1
        return None

    @property
    def suggested_unit_of_measurement(self) -> str | None:
        """Choose practical display units for time and capacity."""
        if self.device_class == SensorDeviceClass.DURATION:
            return UnitOfTime.DAYS
        if (item := self._item) is None:
            return None
        if item.id.startswith(FREE_SPACE_ITEM_PREFIX):
            return UnitOfInformation.GIGABYTES
        if item.unit != UnitOfInformation.BYTES:
            return None
        if self._proxmox_summary and item.key == "proxmox_ve.cluster.storage.used":
            return UnitOfInformation.TERABYTES
        capacity = capacity_key(item.key)
        display_in_gb = PAIRED_CAPACITY_KEYS if self._summary else FILESYSTEM_SPACE_KEYS
        if self._proxmox_summary or (
            capacity is not None and capacity[0] in display_in_gb
        ):
            return UnitOfInformation.GIGABYTES
        return None

    async def async_added_to_hass(self) -> None:
        """Apply the suggested unit to previously registered sensors."""
        await super().async_added_to_hass()
        registered = self.registry_entry
        if registered is None or self.suggested_unit_of_measurement is None:
            return

        # Home Assistant stores the default separately from user options.
        registry = entity_registry.async_get(self.hass)
        for domain, options in (self.get_initial_entity_options() or {}).items():
            if registered.options.get(domain) == options:
                continue
            self.registry_entry = registry.async_update_entity_options(
                self.entity_id, domain, options
            )
        if self.registry_entry is not registered:
            self.async_registry_entry_updated()

    @property
    def device_class(self) -> SensorDeviceClass | None:
        """Use native display and conversion for recognized types."""
        return self._metadata.device_class

    @property
    def state_class(self) -> SensorStateClass | None:
        """Use statistics only for readings with known semantics."""
        return self._metadata.state_class

    @property
    def extra_state_attributes(self) -> dict[str, str | int | float]:
        """Keep full long values accessible without adding them to Recorder."""
        if (item := self._item) is None:
            return {}
        if item.key.startswith(DERIVED_PREFIX):
            return {}
        attributes: dict[str, str | int | float] = {"zabbix_key": item.key}
        # Preserve this attribute for existing automations.
        if (
            item.unit == PERCENTAGE
            and (capacity := capacity_key(item.key))
            and capacity[0] in FILESYSTEM_SPACE_KEYS
            and capacity[2] == "pused"
            and isinstance(item.value, (int, float))
        ):
            attributes[DISK_USED_PERCENT] = item.value
        if item.display_value is not None:
            attributes["zabbix_display_value"] = item.display_value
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


class ZabbixIncidentSensor(ZabbixEntity, SensorEntity):
    """Summarize incidents while sharing the instance's poll notifications."""

    _attr_device_class = None
    _attr_entity_category = None
    _unrecorded_attributes = frozenset({"problems"})

    def __init__(self, entry: ZabbixConfigEntry, summary: str, name: str) -> None:
        super().__init__(entry, Host("server", entry.title), "incidents", summary, name)
        self._summary = summary
        self._incidents = entry.runtime_data.incidents

    async def async_added_to_hass(self) -> None:
        """Refresh when either the connection status or incident overview changes."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.coordinator.poll_signal, self.async_write_ha_state
            )
        )

    @property
    def available(self) -> bool:
        return self._incidents.data is not None and (
            self.coordinator.last_update_success
        )

    @property
    def native_value(self) -> int | None:
        if (problems := self._incidents.data) is None:
            return None
        if self._summary == "severity":
            return max((problem.severity for problem in problems), default=None)
        if self._summary == "unacknowledged":
            return sum(not problem.acknowledged for problem in problems)
        return len(problems)

    @property
    def extra_state_attributes(self) -> dict:
        if self._summary != "open" or not self._incidents.data:
            return {}
        problems = sorted(
            self._incidents.data,
            key=lambda problem: (problem.severity, problem.opened_at),
            reverse=True,
        )
        return {
            "problems": [
                {
                    "name": problem.name,
                    "severity": problem.severity,
                    "acknowledged": problem.acknowledged,
                    "suppressed": problem.suppressed,
                    "zabbix_url": self._incidents.url(problem),
                }
                for problem in problems[:20]
            ]
        }


class ZabbixServiceLevelSensor(ZabbixEntity, SensorEntity):
    """Expose Zabbix's reported availability and remaining downtime budget."""

    def __init__(
        self,
        entry: ZabbixConfigEntry,
        sla_id: str,
        service_id: str,
        suffix: str,
        name: str,
        kind: str,
    ) -> None:
        self._monitor = entry.runtime_data.service_levels
        agreement = self._monitor.selections[sla_id]["name"]
        super().__init__(
            entry,
            Host("server", entry.title),
            "sla",
            f"{sla_id}_{service_id}_{kind}",
            f"{name} {suffix} ({agreement})",
        )
        self._key = sla_id, service_id
        self._kind = kind
        if kind == "budget":
            self._attr_device_class = SensorDeviceClass.DURATION
            self._attr_native_unit_of_measurement = UnitOfTime.SECONDS
        else:
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_suggested_display_precision = 0

    async def async_added_to_hass(self) -> None:
        """Listen for service-level updates independent of item values."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.coordinator.poll_signal, self.async_write_ha_state
            )
        )

    @property
    def _level(self) -> ServiceLevel | None:
        return self._monitor.data.get(self._key)

    @property
    def available(self) -> bool:
        return super().available and self._level is not None

    @property
    def native_value(self) -> float | int | None:
        if (level := self._level) is None:
            return None
        return (
            level.availability if self._kind == "availability" else level.budget_seconds
        )

    @property
    def extra_state_attributes(self) -> dict[str, str | float]:
        if (level := self._level) is None:
            return {}
        return {
            "service_level_objective": level.objective,
            "period_start": datetime.fromtimestamp(level.period_start, UTC).isoformat(),
            "period_end": datetime.fromtimestamp(level.period_end, UTC).isoformat(),
        }
