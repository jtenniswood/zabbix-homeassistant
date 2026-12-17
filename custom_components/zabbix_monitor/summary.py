"""Select a small set of useful readings and summarize host problems."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from homeassistant.const import PERCENTAGE

from .capacity import STORAGE_CAPACITY_KEYS, capacity_pairs, capacity_totals
from .metadata import SIZE_UNITS, capacity_key, cpu_mode
from .proxmox import derived_items, is_summary_input, summary_name

if TYPE_CHECKING:
    from .api import Item, Snapshot

CONF_IMPORT_MODE = "import_mode"
CONF_SUMMARY_EXTRAS = "summary_extras"
CONF_MANUAL_ENTITIES = "manual_entities"
CONF_MANUAL_SUMMARY_SOURCES = "manual_summary_sources"
CONF_PENDING_ENTITY_REMOVALS = "pending_entity_removals"
MODE_MANUAL = "manual"
MODE_FULL = "full"
MODE_SUMMARY = "summary"
MAX_KEY_READINGS = 4
SERIOUS_SEVERITY = 4
HOST_ENTITY_PREFIXES = ("item_", "trigger_", "stale_", "attention_")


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
    ("availability", ("vmware.hv.status", "icmpping")),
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
            "vm.memory.util",
            "vm.memory.size[pused]",
            "vm.memory.size[pavailable]",
            "vm.memory.size[available]",
            "vm.memory.size[used]",
            "vm.memory.size[free]",
            "vmware.hv.memory.used",
            "vmware.vm.memory.size.usage.guest",
        ),
    ),
    (
        "storage",
        (
            "vfs.fs.size",
            "vfs.fs.dependent.size",
            "vfs.fs.dependent",
            "vmware.hv.datastore.size",
            "vmware.datastore.size",
            "vmware.vm.vfs.fs.size",
        ),
    ),
    ("swap", ("system.swap.size",)),
    ("latency", ("icmppingsec",)),
    ("packet_loss", ("icmppingloss",)),
    ("temperature", ("temperature", "sensor.temperature")),
)


def _preference(item: Item, has_total: bool) -> tuple[int, str, int] | None:
    """Prefer overall usage, root volumes, and native used percentages."""
    key = item.key.casefold()
    if item.value_type not in {"0", "3"}:
        return None
    for priority, (kind, prefixes) in enumerate(KEY_READINGS):
        for preference, prefix in enumerate(prefixes):
            if key != prefix and not key.startswith(f"{prefix}["):
                continue
            if kind == "cpu":
                if item.unit != PERCENTAGE:
                    return None
                if prefix == "system.cpu.util":
                    cpu, mode = cpu_mode(key)
                    if cpu not in {"", "all"} or mode not in {"", "util", "idle"}:
                        return None
                    if mode == "idle":
                        preference = len(prefixes)
            if kind in {"memory", "storage", "swap"} and (parts := capacity_key(key)):
                stem, scope, mode = parts
                if mode in {"pused", "pfree", "pavailable"} and item.unit != PERCENTAGE:
                    return None
                if (
                    mode in {"available", "free"}
                    and not has_total
                    and not (stem in STORAGE_CAPACITY_KEYS and item.unit in SIZE_UNITS)
                ):
                    return None
                if kind in {"storage", "swap"}:
                    modes = ("pused", "pfree", "used", "free")
                    if kind == "storage":
                        modes += ("pavailable", "available")
                    if mode not in modes:
                        return None
                    preference = modes.index(mode)
                    if kind == "storage":
                        if mode in {"pavailable", "available"} or (
                            mode == "free" and not has_total
                        ):
                            preference += 2 * len(modes)
                        if scope[-1] not in {"/", "c:"}:
                            preference += len(modes)
            return priority, kind, preference
    return None


@dataclass(frozen=True)
class EntitySelection:
    """Per-host choices, optionally supplemented by the automatic summary."""

    choices: Mapping[str, list[str]] = field(default_factory=dict)
    include_summary: bool = True
    manual_summary_sources: Mapping[str, list[str]] = field(default_factory=dict)

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> EntitySelection | None:
        mode = options.get(CONF_IMPORT_MODE, MODE_FULL)
        if mode == MODE_MANUAL:
            return cls(
                options.get(CONF_MANUAL_ENTITIES, {}),
                include_summary=False,
                manual_summary_sources=options.get(CONF_MANUAL_SUMMARY_SOURCES, {}),
            )
        if mode == MODE_SUMMARY:
            return cls(options.get(CONF_SUMMARY_EXTRAS, {}))
        return None

    def _default_item_ids(
        self, items: Mapping[str, Item], totals: Mapping[str, str]
    ) -> set[str]:
        """Pick a stable, bounded set and prefer items explicitly tagged for Summary."""
        if not self.include_summary:
            return set()
        candidates = defaultdict(list)
        selected = set()
        for item in items.values():
            if item.key.casefold() == "zabbix[host,agent,available]":
                continue
            if summary_name(item.key, item.name) is not None:
                selected.add(item.id)
                continue
            if ("ha_summary", "yes") in item.tags:
                candidates[item.host_id].append((-1, item.id, 0, item.id))
            elif preference := _preference(item, item.id in totals):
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

    def items_to_poll(self, inventory: dict[str, Item]) -> dict[str, Item]:
        """Select the items used for Summary and the explicitly chosen extras."""
        totals = capacity_totals(inventory, inventory) if self.include_summary else {}
        required = self._default_item_ids(inventory, totals)
        for pair in capacity_pairs(inventory, required, totals):
            required.update(
                item.id
                for item in (pair.amount, pair.percentage, pair.total, pair.free)
                if item is not None
            )
        extras = self._chosen_ids("item")
        manual_sources = {
            item_id
            for host_id, ids in self.manual_summary_sources.items()
            if extras.get(host_id)
            for item_id in ids
            if item_id in inventory and inventory[item_id].host_id == host_id
        }
        return {
            item.id: item
            for item in inventory.values()
            if item.id in required
            or item.id in manual_sources
            or item.id in extras.get(item.host_id, ())
            or (self.include_summary and is_summary_input(item.key))
        }

    def manual_summary(self, snapshot: Snapshot) -> Snapshot:
        """Rebuild the starting Summary using its saved inputs for each machine."""
        hosts = snapshot.hosts.keys() & self.manual_summary_sources.keys()
        items = {
            item_id: item
            for host_id in hosts
            for item_id in self.manual_summary_sources[host_id]
            if (item := snapshot.items.get(item_id)) is not None
            and item.host_id == host_id
        }
        return EntitySelection().project(
            replace(
                snapshot,
                hosts={host_id: snapshot.hosts[host_id] for host_id in hosts},
                tagged_hosts=hosts & snapshot.tagged_hosts
                if snapshot.tagged_hosts is not None
                else None,
                items=items,
            )
        )

    def project(self, snapshot: Snapshot) -> Snapshot:
        """Limit entity discovery and optionally derive the host attention states."""
        summary_attention = {}
        if self.include_summary:
            snapshot = replace(
                snapshot,
                items=snapshot.items
                | derived_items(snapshot.items, include_free_space=True),
            )
        elif self.manual_summary_sources:
            baseline = self.manual_summary(snapshot)
            snapshot = replace(snapshot, items=snapshot.items | baseline.items)
            summary_attention = baseline.attention

        totals = (
            capacity_totals(snapshot.items, snapshot.items)
            if self.include_summary
            else {}
        )
        defaults = self._default_item_ids(snapshot.items, totals)
        item_extras = self._chosen_ids("item")
        items = {
            item.id: item
            for item in snapshot.items.values()
            if item.id in defaults or item.id in item_extras.get(item.host_id, ())
        }
        if self.include_summary:
            items = {
                item_id: replace(item, name=name)
                if (name := summary_name(item.key, item.name)) is not None
                else item
                for item_id, item in items.items()
            }
        for pair in capacity_pairs(snapshot.items, defaults, totals):
            items.update(pair.used_readings())
            if free := pair.free_reading(snapshot.reported_free):
                if (
                    pair.amount is None
                    and pair.free is not None
                    and pair.free.id not in item_extras.get(pair.free.host_id, ())
                ):
                    items.pop(pair.free.id, None)
                items[free.id] = free

        extras = self._chosen_ids("trigger")
        triggers = {
            trigger.id: trigger
            for trigger in snapshot.triggers.values()
            if trigger.id in extras.get(trigger.host_ids[0], ())
        }
        selected = replace(snapshot, items=items, triggers=triggers, reported_free={})
        if not self.include_summary:
            return replace(
                selected,
                attention={
                    host_id: summary_attention[host_id]
                    for host_id, ids in self._chosen_ids("attention").items()
                    if host_id in summary_attention and host_id in ids
                },
            )

        attention: dict[str, bool | None] = {
            host_id: False if snapshot.triggers_available else None
            for host_id in (
                snapshot.hosts
                if snapshot.tagged_hosts is None
                else snapshot.tagged_hosts
            )
            if host_id not in snapshot.proxmox_hosts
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
