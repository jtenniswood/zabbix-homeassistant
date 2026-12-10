"""Convert Zabbix free-capacity readings using matching total capacity items."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING

from .metadata import FILESYSTEM_INODE_KEYS, SIZE_UNITS, capacity_key, capacity_name

if TYPE_CHECKING:
    from .api import Item


def capacity_totals(
    items: Mapping[str, Item], inventory: Mapping[str, Item]
) -> dict[str, str]:
    """Match each free reading with a total for the same host, resource and unit."""
    totals = {}
    for item in inventory.values():
        if item.value_type in {"0", "3"} and (key := capacity_key(item.key)):
            stem, scope, mode = key
            if mode == "total":
                totals[(item.host_id, stem, scope, item.unit)] = item.id

    sources = {}
    for item in items.values():
        if item.value_type not in {"0", "3"} or not (key := capacity_key(item.key)):
            continue
        stem, scope, mode = key
        if mode not in {"free", "available"} or (
            item.unit not in SIZE_UNITS
            and not (stem in FILESYSTEM_INODE_KEYS and item.unit is None)
        ):
            continue
        if total := totals.get((item.host_id, stem, scope, item.unit)):
            sources[item.id] = total
    return sources


def used_capacity(free: Item, total: Item) -> Item:
    """Calculate usage from a known capacity and retain the source entity ID."""
    key = capacity_key(free.key)
    assert key is not None
    stem, scope, _ = key
    value = None
    if (
        free.supported
        and total.supported
        and isinstance(free.value, (int, float))
        and isinstance(total.value, (int, float))
        and total.value > 0
        and 0 <= free.value <= total.value
    ):
        value = total.value - free.value
    return replace(
        free,
        name=capacity_name(stem, scope, percentage=False),
        value=value,
        display_value=None,
        last_measured=min(free.last_measured, total.last_measured)
        if free.last_measured is not None and total.last_measured is not None
        else None,
    )
