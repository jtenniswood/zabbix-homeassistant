"""Download a safe summary of the Zabbix connection and imported entities."""

from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from .coordinator import ZabbixConfigEntry
from .proxmox import DERIVED_PREFIX


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ZabbixConfigEntry
) -> dict[str, Any]:
    """Return support information without copying configuration or payload data."""
    if entry.state is not ConfigEntryState.LOADED:
        return {"entry_state": entry.state.value}

    coordinator = entry.runtime_data
    data = coordinator.data
    source_items = (
        [
            item
            for item in data.items.values()
            if not item.key.startswith(DERIVED_PREFIX)
        ]
        if data
        else []
    )
    return {
        "entry_state": entry.state.value,
        "server_version": coordinator.client.api_version,
        "poll": {
            "success": coordinator.last_update_success,
            "last_success": coordinator.last_success_at.isoformat()
            if coordinator.last_success_at
            else None,
            "duration_ms": coordinator.last_refresh_ms,
            "last_failure": type(coordinator.last_exception).__name__
            if not coordinator.last_update_success and coordinator.last_exception
            else None,
        },
        "selection": {
            "host_groups_selected": len(coordinator.scope.group_ids),
            "item_tag_filter_enabled": bool(coordinator.scope.tag_name),
            "exact_tag_value": bool(coordinator.scope.tag_value),
            "freshness_rules": len(coordinator.age_limits),
            "service_level_agreements": len(coordinator.service_levels.selections)
            if coordinator.service_levels is not None
            else 0,
            "incidents_enabled": coordinator.incidents is not None,
            "ignore_suppressed": coordinator.incidents.hide_suppressed
            if coordinator.incidents is not None
            else None,
        },
        "counts": {
            "hosts": len(data.hosts) if data else 0,
            "items": len(source_items),
            "items_without_samples": sum(
                item.last_measured is None for item in source_items
            ),
            "unsupported_items": sum(not item.supported for item in source_items),
            "triggers": len(data.triggers) if data else 0,
            "open_problems": len(coordinator.incidents.data)
            if coordinator.incidents is not None
            and coordinator.incidents.data is not None
            else None,
        },
    }
