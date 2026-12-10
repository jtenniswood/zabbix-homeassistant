"""Match capacity readings and calculate usage from Zabbix measurements."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Set
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from homeassistant.const import PERCENTAGE

from .metadata import (
    DATASTORE_KEYS,
    FILESYSTEM_INODE_KEYS,
    FILESYSTEM_SPACE_KEYS,
    MEMORY_CAPACITY_KEYS,
    SIZE_UNITS,
    capacity_key,
    capacity_name,
)

if TYPE_CHECKING:
    from .api import Item

PAIRED_CAPACITY_KEYS = DATASTORE_KEYS | FILESYSTEM_SPACE_KEYS | MEMORY_CAPACITY_KEYS
PERCENTAGE_MODES = ("pused", "pavailable", "pfree")
DERIVED_MEMORY_ITEM_PREFIX = "memory_available_percent_"
DERIVED_PERCENT_ITEM_PREFIX = "capacity_used_percent_"
DERIVED_AMOUNT_ITEM_PREFIX = "capacity_used_amount_"
DERIVED_CAPACITY_ITEM_PREFIXES = (
    DERIVED_MEMORY_ITEM_PREFIX,
    DERIVED_PERCENT_ITEM_PREFIX,
    DERIVED_AMOUNT_ITEM_PREFIX,
)


@dataclass(frozen=True)
class CapacityPair:
    """Readings for one selected resource and its optional calculation input."""

    amount: Item | None
    percentage: Item | None
    total: Item | None

    def readings(self) -> dict[str, Item]:
        """Retain source entities and derive the complementary reading when needed."""
        amount, percentage, total = self.amount, self.percentage, self.total
        readings = {}
        if percentage is not None:
            readings[percentage.id] = percentage
        if amount is not None:
            key = capacity_key(amount.key)
            assert key is not None
            stem, scope, _ = key
            readings[amount.id] = replace(
                amount, name=capacity_name(stem, scope, percentage=False)
            )
        if total is None:
            return readings
        if amount is not None and percentage is None:
            stem, scope, mode = key
            # Preserve the original macOS memory percentage entity.
            prefix = (
                DERIVED_MEMORY_ITEM_PREFIX
                if stem == "vm.memory.size" and mode in {"available", "free"}
                else DERIVED_PERCENT_ITEM_PREFIX
            )
            reading = _derived_capacity(amount, total, stem, scope, prefix, True)
        elif percentage is not None and amount is None:
            key = capacity_key(percentage.key)
            assert key is not None
            stem, scope, _ = key
            reading = _derived_capacity(
                percentage, total, stem, scope, DERIVED_AMOUNT_ITEM_PREFIX, False
            )
        else:
            return readings
        readings[reading.id] = reading
        return readings


def capacity_pairs(
    items: Mapping[str, Item], defaults: Set[str], free_totals: Mapping[str, str]
) -> list[CapacityPair]:
    """Find companions for Summary without crossing hosts, volumes, or guests."""
    resources = defaultdict(dict)
    for item in sorted(items.values(), key=lambda item: item.id):
        if item.value_type not in {"0", "3"} or not (key := capacity_key(item.key)):
            continue
        stem, scope, mode = key
        if stem not in PAIRED_CAPACITY_KEYS:
            continue
        if item.unit == PERCENTAGE and mode in PERCENTAGE_MODES:
            resources[item.host_id, stem, scope].setdefault(mode, item)
        elif item.unit in SIZE_UNITS and (
            mode in {"used", "total"} or item.id in free_totals
        ):
            resources[item.host_id, stem, scope].setdefault(mode, item)
            if mode == "total":
                resources[item.host_id, stem, scope].setdefault(("total", item.unit), item)

    pairs = []
    for item_id in sorted(defaults):
        item = items[item_id]
        if ("ha_summary", "yes") in item.tags or not (key := capacity_key(item.key)):
            continue
        stem, scope, mode = key
        if not (readings := resources.get((item.host_id, stem, scope))):
            continue
        if mode in PERCENTAGE_MODES and item.unit == PERCENTAGE:
            amount_modes = (
                ("available", "used", "free")
                if mode == "pavailable"
                else ("used", "available", "free")
            )
            amount = next((readings[m] for m in amount_modes if m in readings), None)
            total = readings.get("total") if amount is None else None
            pairs.append(CapacityPair(amount, item, total))
        elif mode in {"used", "available", "free"} and item.unit in SIZE_UNITS:
            percentage = next(
                (readings[m] for m in PERCENTAGE_MODES if m in readings), None
            )
            total = readings.get(("total", item.unit)) if percentage is None else None
            pairs.append(CapacityPair(item, percentage, total))
    return pairs


def _derived_capacity(
    source: Item,
    total: Item,
    stem: str,
    scope: tuple[str, ...],
    prefix: str,
    percentage: bool,
) -> Item:
    """Calculate usage from normalized inputs and keep the oldest sample time."""
    value = None
    if (
        source.supported
        and total.supported
        and isinstance(source.value, (int, float))
        and isinstance(total.value, (int, float))
        and total.value > 0
        and 0 <= source.value <= (total.value if percentage else 100)
    ):
        value = (
            source.value / total.value * 100
            if percentage
            else total.value * (source.value / 100)
        )
    return replace(
        source,
        id=f"{prefix}{source.id}",
        name=capacity_name(stem, scope, percentage),
        unit=PERCENTAGE if percentage else total.unit,
        value_type="0",
        tags=(),
        mappings=(),
        display_value=None,
        last_measured=min(source.last_measured, total.last_measured)
        if source.last_measured is not None and total.last_measured is not None
        else None,
        value=value,
    )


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
