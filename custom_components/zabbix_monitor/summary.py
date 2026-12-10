"""Select a small set of useful readings and summarize host problems."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from homeassistant.const import PERCENTAGE, UnitOfInformation

from .metadata import sensor_name
from .proxmox import is_summary_input, summary_name

if TYPE_CHECKING:
    from .api import Item, Snapshot

CONF_IMPORT_MODE = "import_mode"
CONF_SUMMARY_EXTRAS = "summary_extras"
CONF_MANUAL_ENTITIES = "manual_entities"
CONF_PENDING_ENTITY_REMOVALS = "pending_entity_removals"
MODE_MANUAL = "manual"
MODE_FULL = "full"
MODE_SUMMARY = "summary"
MAX_KEY_READINGS = 4
SERIOUS_SEVERITY = 4
HOST_ENTITY_PREFIXES = ("item_", "trigger_", "stale_", "attention_")
DERIVED_MEMORY_ITEM_PREFIX = "memory_available_percent_"
MEMORY_AVAILABLE_PERCENT_KEY = "vm.memory.size[pavailable]"


def import_entity_keys(snapshot: Snapshot, age_limits: Mapping[str, float]) -> set[str]:
    """Identify host entities by the same stable keys used in the registry."""
    return {
        *(f"item_{key}" for key in snapshot.items),
        *(f"trigger_{key}" for key in snapshot.triggers),
        *(f"attention_{key}" for key in snapshot.attention),
        *(f"stale_{key}" for key in snapshot.items if key in age_limits),
    }


# One automatic reading per kind. The order matters when a host has many kinds.
KEY_READINGS = (
    ("availability", ("vmware.hv.status", "icmpping", "zabbix[host,agent,available]")),
    (
        "battery_charge",
        ("ups.battery.charge", "upsadvbatterycapacity", "battery.capacity"),
    ),
    ("battery_runtime", ("ups.battery.runtime", "upsadvbatteryruntimeremaining")),
    ("power", ("ups.output.power", "upsadvoutputpower", "power")),
    (
        "cpu",
        ("system.cpu.util", "vmware.hv.cpu.usage.perf", "vmware.hv.cpu.utilization"),
    ),
    (
        "memory",
        (
            MEMORY_AVAILABLE_PERCENT_KEY,
            "vm.memory.size[available]",
            "vm.memory.size[free]",
            "vm.memory.util",
            "vm.memory.size[pused]",
            "vmware.hv.memory.used",
        ),
    ),
    (
        "storage",
        (
            "vfs.fs.size",
            "vfs.fs.dependent.size",
            "vfs.fs.dependent",
            "vmware.hv.datastore.size",
        ),
    ),
    ("latency", ("icmppingsec",)),
    ("packet_loss", ("icmppingloss",)),
    ("temperature", ("temperature", "sensor.temperature")),
)


def _preference(item: Item) -> tuple[int, str, int] | None:
    """Prefer overall resource usage and primary filesystems to per-resource detail."""
    key = item.key.casefold()
    if item.value_type not in {"0", "3"}:
        return None
    for priority, (kind, prefixes) in enumerate(KEY_READINGS):
        for preference, prefix in enumerate(prefixes):
            if key != prefix and not key.startswith(f"{prefix}["):
                continue
            if prefix == "system.cpu.util":
                cpu, _, modes = key.partition("[")[2].removesuffix("]").partition(",")
                mode = modes.partition(",")[0]
                if cpu.strip('"') not in {"", "all"} or mode not in {"", "util"}:
                    return None
            if kind == "storage":
                mode = key.removesuffix("]").rpartition(",")[2].strip('"')
                if mode not in {"free", "pfree", "used", "pused"}:
                    return None
                primary = key.partition("[")[2].partition(",")[0].strip('"') in {
                    "/",
                    "c:",
                }
                # Prefer free capacity, then the root/system volume.
                preference = 2 * (mode in {"used", "pused"}) + (not primary)
            return priority, kind, preference
    return None


def _memory_percentage(available: Item, total: Item | None) -> Item:
    """Derive a percentage with its own entity ID and source sample time."""
    value = None
    if (
        available.supported
        and total is not None
        and total.supported
        and isinstance(available.value, (int, float))
        and isinstance(total.value, (int, float))
        and 0 <= available.value <= total.value
        and total.value > 0
    ):
        value = available.value / total.value * 100
    return replace(
        available,
        id=f"{DERIVED_MEMORY_ITEM_PREFIX}{available.id}",
        name=sensor_name(available.name, MEMORY_AVAILABLE_PERCENT_KEY, PERCENTAGE),
        unit=PERCENTAGE,
        value_type="0",
        tags=(),
        mappings=(),
        display_value=None,
        value=value,
    )


@dataclass(frozen=True)
class EntitySelection:
    """Per-host choices, optionally supplemented by the automatic summary."""

    choices: Mapping[str, list[str]] = field(default_factory=dict)
    include_summary: bool = True

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> EntitySelection | None:
        mode = options.get(CONF_IMPORT_MODE, MODE_FULL)
        if mode == MODE_MANUAL:
            return cls(options.get(CONF_MANUAL_ENTITIES, {}), include_summary=False)
        if mode == MODE_SUMMARY:
            return cls(options.get(CONF_SUMMARY_EXTRAS, {}))
        return None

    def _default_item_ids(self, items: Mapping[str, Item]) -> set[str]:
        """Pick a stable, bounded set and prefer items explicitly tagged for Summary."""
        if not self.include_summary:
            return set()
        candidates = defaultdict(list)
        selected = set()
        for item in items.values():
            if summary_name(item.key) is not None:
                selected.add(item.id)
                continue
            if ("ha_summary", "yes") in item.tags:
                candidates[item.host_id].append((-1, item.id, 0, item.id))
            elif preference := _preference(item):
                candidates[item.host_id].append((*preference, item.id))

        for readings in candidates.values():
            kinds = set()
            for _, kind, _, item_id in sorted(readings):
                if kind in kinds:
                    continue
                kinds.add(kind)
                selected.add(item_id)
                if len(kinds) == MAX_KEY_READINGS:
                    break
        return selected

    def _summary_sources(
        self, inventory: Mapping[str, Item]
    ) -> tuple[set[str], dict[str, str]]:
        defaults = self._default_item_ids(inventory)
        if not defaults:
            return defaults, {}
        totals = {
            item.host_id: item.id
            for item in inventory.values()
            if item.key in {"vm.memory.size[total]", "vm.memory.size"}
            and item.unit == UnitOfInformation.BYTES
            and item.value_type in {"0", "3"}
        }
        memory_sources = {
            item_id: totals[item.host_id]
            for item_id in defaults
            if (item := inventory[item_id]).key == "vm.memory.size[available]"
            and item.unit == UnitOfInformation.BYTES
            and item.value_type in {"0", "3"}
            and ("ha_summary", "yes") not in item.tags
            and item.host_id in totals
        }
        return defaults, memory_sources

    def items_to_poll(self, inventory: dict[str, Item]) -> dict[str, Item]:
        """Poll the selected items and any total-memory inputs."""
        defaults, memory_sources = self._summary_sources(inventory)
        required = defaults | set(memory_sources.values())
        extras = self._chosen_ids("item")
        return {
            item.id: item
            for item in inventory.values()
            if item.id in required
            or item.id in extras.get(item.host_id, ())
            or (self.include_summary and is_summary_input(item.key))
        }

    def project(self, snapshot: Snapshot) -> Snapshot:
        """Limit entity discovery and optionally derive the host attention states."""
        defaults, memory_sources = self._summary_sources(snapshot.items)
        raw_defaults = defaults - memory_sources.keys()
        item_extras = self._chosen_ids("item")
        items = {
            item.id: item
            for item in snapshot.items.values()
            if item.id in raw_defaults or item.id in item_extras.get(item.host_id, ())
        }
        if self.include_summary:
            items = {
                item_id: replace(item, name=name)
                if (name := summary_name(item.key)) is not None
                else item
                for item_id, item in items.items()
            }
        for source_id, total_id in memory_sources.items():
            if (available := snapshot.items.get(source_id)) is not None:
                reading = _memory_percentage(available, snapshot.items.get(total_id))
                items[reading.id] = reading

        extras = self._chosen_ids("trigger")
        triggers = {
            trigger.id: trigger
            for trigger in snapshot.triggers.values()
            if trigger.id in extras.get(trigger.host_ids[0], ())
        }
        selected = replace(snapshot, items=items, triggers=triggers)
        if not self.include_summary:
            return selected

        attention: dict[str, bool | None] = {
            host_id: False if snapshot.triggers_available else None
            for host_id in (
                snapshot.hosts
                if snapshot.tagged_hosts is None
                else snapshot.tagged_hosts
            )
        }
        for trigger in snapshot.triggers.values():
            if trigger.severity >= SERIOUS_SEVERITY and trigger.is_problem is not False:
                for host_id in trigger.host_ids:
                    if host_id in attention and attention[host_id] is not True:
                        attention[host_id] = trigger.is_problem

        return replace(selected, attention=attention)

    def _chosen_ids(self, kind: str) -> dict[str, set[str]]:
        prefix = f"{kind}_"
        return {
            host: {key.removeprefix(prefix) for key in keys if key.startswith(prefix)}
            for host, keys in self.choices.items()
        }
