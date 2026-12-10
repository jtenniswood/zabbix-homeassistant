"""Host device information and automatic entity discovery."""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.const import CONF_URL
from homeassistant.core import callback
from homeassistant.helpers import entity_registry
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from yarl import URL

from .api import Host, Snapshot
from .const import DOMAIN
from .coordinator import ZabbixConfigEntry, ZabbixCoordinator
from .summary import (
    CONF_PENDING_ENTITY_REMOVALS,
    HOST_ENTITY_PREFIXES,
    import_entity_keys,
)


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


@callback
def async_remove_excluded_entities(entry: ZabbixConfigEntry) -> None:
    """Remove entities confirmed in Configure after the updated entry loads."""
    pending = entry.options.get(CONF_PENDING_ENTITY_REMOVALS)
    if not pending:
        return

    coordinator = entry.runtime_data
    current = import_entity_keys(coordinator.data, coordinator.age_limits)
    prefix = f"{entry.entry_id}_"
    registry = entity_registry.async_get(coordinator.hass)
    pending = set(pending)
    for entity in entity_registry.async_entries_for_config_entry(
        registry, entry.entry_id
    ):
        if entity.platform != DOMAIN or entity.unique_id not in pending:
            continue
        key = entity.unique_id.removeprefix(prefix)
        if key in current or (
            key.startswith("trigger_") and not coordinator.data.triggers_available
        ):
            continue
        if entity.hidden_by is entity_registry.RegistryEntryHider.INTEGRATION:
            registry.async_update_entity(entity.entity_id, hidden_by=None)
        registry.async_remove(entity.entity_id)

    options = dict(entry.options)
    options.pop(CONF_PENDING_ENTITY_REMOVALS)
    coordinator.hass.config_entries.async_update_entry(entry, options=options)


@callback
def async_watch_import_visibility(entry: ZabbixConfigEntry) -> None:
    """Hide excluded registry entries while preserving IDs and user visibility choices."""
    coordinator = entry.runtime_data
    prefix = f"{entry.entry_id}_"
    registry = entity_registry.async_get(coordinator.hass)
    previous: set[str] | None = None

    @callback
    def sync_visibility() -> None:
        nonlocal previous
        if not coordinator.last_update_success:
            return
        current = import_entity_keys(coordinator.data, coordinator.age_limits)
        if current == previous:
            return
        previous = current
        for entity in entity_registry.async_entries_for_config_entry(
            registry, entry.entry_id
        ):
            key = entity.unique_id.removeprefix(prefix)
            if key == entity.unique_id or not key.startswith(HOST_ENTITY_PREFIXES):
                continue
            if key in current:
                if entity.hidden_by is entity_registry.RegistryEntryHider.INTEGRATION:
                    registry.async_update_entity(entity.entity_id, hidden_by=None)
            elif (
                coordinator.selection is not None or key.startswith("attention_")
            ) and entity.hidden_by is None:
                registry.async_update_entity(
                    entity.entity_id,
                    hidden_by=entity_registry.RegistryEntryHider.INTEGRATION,
                )

    sync_visibility()
    entry.async_on_unload(coordinator.async_add_listener(sync_visibility))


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
