"""Host device information and automatic entity discovery."""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.const import CONF_URL
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from yarl import URL

from .api import Host, Snapshot
from .const import DOMAIN
from .coordinator import ZabbixConfigEntry, ZabbixCoordinator


@callback
def async_discover_entities[Row](
    entry: ZabbixConfigEntry,
    select_rows: Callable[[Snapshot], dict[str, Row]],
    entity_for_row: Callable[[Row], Entity],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Load existing entities and discover new ones on subsequent polls."""
    coordinator = entry.runtime_data
    discovered: set[str] = set()

    @callback
    def discover() -> None:
        rows = select_rows(coordinator.data)
        new_ids = rows.keys() - discovered
        if new_ids:
            async_add_entities(
                [entity_for_row(rows[row_id]) for row_id in sorted(new_ids)]
            )
            discovered.update(new_ids)

    discover()
    entry.async_on_unload(coordinator.async_add_listener(discover))


class ZabbixEntity(CoordinatorEntity[ZabbixCoordinator]):
    """Base entity associated with a monitored Zabbix host."""

    _attr_has_entity_name = True

    def __init__(
        self,
        entry: ZabbixConfigEntry,
        host: Host,
        entity_type: str,
        zabbix_id: str,
        name: str,
    ) -> None:
        """Use stable Zabbix IDs scoped to the Home Assistant config entry."""
        super().__init__(entry.runtime_data)
        self._attr_unique_id = f"{entry.entry_id}_{entity_type}_{zabbix_id}"
        self._attr_name = name
        endpoint = URL(entry.data[CONF_URL])
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_{host.id}")},
            name=host.name,
            configuration_url=str(endpoint.parent),
        )
