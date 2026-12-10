"""Host device information and automatic entity discovery."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from homeassistant.const import CONF_URL
from homeassistant.core import callback
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from yarl import URL

from .api import Host, Snapshot
from .capacity import DERIVED_CAPACITY_ITEM_PREFIXES
from .const import CONF_PENDING_DEVICE_REMOVALS, DOMAIN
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
def async_excluded_host_devices(
    hass: HomeAssistant, entry: ZabbixConfigEntry, retained_hosts: Iterable[str]
) -> set[str]:
    """Find host devices outside the saved selection for this connection."""
    retained = set(retained_hosts)
    registry = device_registry.async_get(hass)
    prefix = f"{entry.entry_id}_"
    return {
        device.id
        for device in device_registry.async_entries_for_config_entry(
            registry, entry.entry_id
        )
        if any(
            domain == DOMAIN
            and identifier.startswith(prefix)
            and (host_id := identifier.removeprefix(prefix)).isdecimal()
            and host_id not in retained
            for domain, identifier in device.identifiers
        )
    }


@callback
def async_remove_excluded_imports(entry: ZabbixConfigEntry) -> None:
    """Remove retired entities and imports confirmed in Configure."""
    pending_entities = set(entry.options.get(CONF_PENDING_ENTITY_REMOVALS, ()))
    pending_devices = set(entry.options.get(CONF_PENDING_DEVICE_REMOVALS, ()))
    coordinator = entry.runtime_data
    prefix = f"{entry.entry_id}_"
    removable_entities = pending_entities | {
        f"{prefix}attention_{host_id}" for host_id in coordinator.data.proxmox_hosts
    }
    if not removable_entities and not pending_devices:
        return

    hass = coordinator.hass
    excluded_devices = set()
    if pending_devices:
        retained = coordinator.data.hosts.keys() | set(coordinator.scope.host_ids or ())
        excluded_devices = pending_devices & async_excluded_host_devices(
            hass, entry, retained
        )
    current = import_entity_keys(coordinator.data, coordinator.age_limits)
    registry = entity_registry.async_get(hass)
    for entity in entity_registry.async_entries_for_config_entry(
        registry, entry.entry_id
    ):
        if entity.platform != DOMAIN or entity.unique_id not in removable_entities:
            continue
        key = entity.unique_id.removeprefix(prefix)
        if key in current or (
            key.startswith("trigger_")
            and not coordinator.data.triggers_available
            and entity.device_id not in excluded_devices
        ):
            continue
        if entity.hidden_by is entity_registry.RegistryEntryHider.INTEGRATION:
            registry.async_update_entity(entity.entity_id, hidden_by=None)
        registry.async_remove(entity.entity_id)

    devices = device_registry.async_get(hass)
    for device_id in excluded_devices:
        device = devices.async_get(device_id)
        if device is None or entity_registry.async_entries_for_device(
            registry, device_id, include_disabled_entities=True
        ):
            continue
        if (
            hasattr(device, "config_entry_id")
            or device.config_entries == {entry.entry_id}
        ):
            devices.async_remove_device(device_id)
        else:
            devices.async_update_device(device_id, remove_config_entry_id=entry.entry_id)

    if pending_entities or pending_devices:
        options = dict(entry.options)
        options.pop(CONF_PENDING_ENTITY_REMOVALS, None)
        options.pop(CONF_PENDING_DEVICE_REMOVALS, None)
        hass.config_entries.async_update_entry(entry, options=options)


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
                coordinator.selection is not None
                or key.startswith("attention_")
                or key.removeprefix("item_").startswith(DERIVED_CAPACITY_ITEM_PREFIXES)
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
        name: str | None = None,
    ) -> None:
        """Use stable Zabbix IDs scoped to the Home Assistant config entry."""
        super().__init__(entry.runtime_data)
        self._attr_unique_id = f"{entry.entry_id}_{entity_type}_{zabbix_id}"
        if name is not None:
            self._attr_name = name
        endpoint = URL(entry.data[CONF_URL])
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_{host.id}")},
            name=host.name,
            configuration_url=str(endpoint.parent),
        )
