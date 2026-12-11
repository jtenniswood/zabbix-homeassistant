"""Select Proxmox host-level readings and derive utilization for older templates."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import replace
from math import isfinite
from re import compile
from statistics import mean
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .api import Item

LEGACY_NODE = "proxmox.node."
DERIVED_PREFIX = "zabbix_monitor.proxmox."
GUEST_PERCENT_PREFIX = f"{DERIVED_PREFIX}guest_percent."
STORAGE_FREE_PREFIX = f"{DERIVED_PREFIX}storage_free."
GUEST_CAPACITY = {
    "proxmox_ve.node.qemu.": (
        ("memory.usage", "memory.maxmem", "memory.utilization", "RAM"),
    ),
    "proxmox_ve.node.lxc.": (
        ("memory.usage", "memory.max", "memory.utilization", "RAM"),
        ("disk.usage", "disk.maxdisk", "disk.utilization", "disk"),
    ),
    "proxmox.qemu.": (("mem", "maxmem", None, "RAM"),),
    "proxmox.lxc.": (
        ("mem", "maxmem", None, "RAM"),
        ("disk", "maxdisk", None, "disk"),
    ),
}
LEGACY_NODE_METRICS = frozenset(
    {
        "online",
        "uptime",
        "cpu",
        "iowait",
        "memused",
        "memtotal",
        "rootused",
        "roottotal",
        "swapused",
        "swaptotal",
        "netin",
        "netout",
    }
)
LEGACY_STORAGE_METRICS = frozenset({"disk", "maxdisk"})
NATIVE_NODE_METRICS = frozenset(
    {
        "status",
        "uptime",
        "cpu",
        "cpu.max",
        "mem",
        "maxmem",
        "mem.utilization",
        "disk",
        "maxdisk",
        "disk.utilization",
    }
)
NATIVE_CLUSTER_METRICS = frozenset(
    {
        "quorum.status",
        "nodes",
        "nodes.online",
        "nodes.offline",
        "cpu.count",
        "cpu.utilization",
        "memory.used",
        "memory.total",
        "memory.utilization",
        "storage.used",
        "storage.total",
        "storage.utilization",
    }
)
STORAGE_METRICS = frozenset({"used", "total", "utilization"})
NATIVE_NODE_STORAGE_METRICS = {"disk.smart"} | {
    f"storage.{name}" for name in STORAGE_METRICS
}
STORAGE_CAPACITY = {
    ("cluster", False): ("storage.used", "storage.total"),
    ("node", False): ("disk", "maxdisk"),
    ("node", True): ("storage.used", "storage.total"),
    ("storage", False): ("used", "total"),
    ("legacy", False): ("rootused", "roottotal"),
    ("legacy", True): ("disk", "maxdisk"),
    ("proxmox_ve.node.lxc.", True): ("disk.usage", "disk.maxdisk"),
    ("proxmox.lxc.", False): ("disk", "maxdisk"),
}

# Proxmox node and storage IDs may contain a slash or be quoted in an item key.
KEY = compile(
    r'([a-z_.]+)(?:\[("[^",\[\]]+"|[^",\[\]]+)(?:,("[^",\[\]]+"|[^",\[\]]+))?\])?'
)


def _resource(key: str) -> tuple[str, str, str, str] | None:
    """Split a recognized key into family, metric, node or storage ID, and pool."""
    if (
        not key.startswith(("proxmox.", "proxmox_ve."))
        or (match := KEY.fullmatch(key)) is None
    ):
        return None
    stem, first, second = match.groups()
    resource = first.strip('"') if first else ""
    pool = second.strip('"') if second else ""
    for prefix, pairs in GUEST_CAPACITY.items():
        if stem.startswith(prefix) and resource and bool(pool) == prefix.startswith(
            "proxmox_ve."
        ):
            metric = stem.removeprefix(prefix)
            if any(metric in pair[:3] for pair in pairs):
                return prefix, metric, resource, pool
    if stem.startswith(LEGACY_NODE) and resource:
        metric = stem.removeprefix(LEGACY_NODE)
        allowed = LEGACY_STORAGE_METRICS if pool else LEGACY_NODE_METRICS
        return ("legacy", metric, resource, pool) if metric in allowed else None
    if stem == "proxmox.cluster.quorate" and resource and not pool:
        return "legacy_cluster", "quorate", resource, ""
    if stem == "proxmox.api.available" and not resource:
        return "legacy_cluster", "available", "", ""
    if stem.startswith("proxmox_ve.cluster.") and not resource:
        metric = stem.removeprefix("proxmox_ve.cluster.")
        return ("cluster", metric, "", "") if metric in NATIVE_CLUSTER_METRICS else None
    if stem.startswith("proxmox_ve.storage.") and resource and not pool:
        metric = stem.removeprefix("proxmox_ve.storage.")
        return ("storage", metric, resource, "") if metric in STORAGE_METRICS else None
    if stem.startswith("proxmox_ve.node.") and resource:
        metric = stem.removeprefix("proxmox_ve.node.")
        allowed = NATIVE_NODE_STORAGE_METRICS if pool else NATIVE_NODE_METRICS
        return ("node", metric, resource, pool) if metric in allowed else None
    return None


SUMMARY_LABELS = {
    "cluster": {
        "cpu.utilization": "CPU",
        "memory.used": "RAM used",
        "memory.utilization": "RAM usage",
        "storage.used": "storage used",
        "storage.utilization": "storage usage",
    },
    "node": {
        "cpu": "CPU",
        "mem": "RAM used",
        "mem.utilization": "RAM usage",
        "disk": "disk used",
        "disk.utilization": "disk usage",
        "storage.used": "used",
        "storage.utilization": "usage",
    },
    "storage": {"used": "used", "utilization": "usage"},
    "legacy": {
        "cpu": "CPU",
        "memused": "RAM used",
        "rootused": "disk used",
        "disk": "used",
    },
    "derived": {
        "cluster.cpu": "CPU",
        "cluster.memory": "RAM usage",
        "cluster.memory.used": "RAM used",
        "memory": "RAM usage",
        "root": "disk usage",
        "storage": "usage",
    },
}


def proxmox_host_ids(items: Mapping[str, Item]) -> frozenset[str]:
    """Identify hosts using either generation of the Proxmox template."""
    return frozenset(
        item.host_id
        for item in items.values()
        if item.key.startswith(("proxmox.", "proxmox_ve."))
    )


def is_proxmox_reading(key: str) -> bool:
    """Recognize measurements from either template for sensor metadata."""
    return key.startswith(DERIVED_PREFIX) or _resource(key) is not None


def is_proxmox_storage_capacity(key: str) -> bool:
    """Recognize reported and calculated disk space and usage readings."""
    if key.startswith(STORAGE_FREE_PREFIX):
        return True
    if key.startswith(DERIVED_PREFIX) and key.removeprefix(DERIVED_PREFIX).startswith(
        ("root[", "storage[")
    ):
        return True
    if (resource := _resource(key.removeprefix(GUEST_PERCENT_PREFIX))) is None:
        return False
    family, metric, _, pool = resource
    return metric in STORAGE_CAPACITY.get((family, bool(pool)), ()) or metric in {
        "disk.utilization",
        "storage.utilization",
        "utilization",
    }


def is_proxmox_cpu_or_memory_percentage(key: str) -> bool:
    """Recognize CPU and memory percentages from both template generations."""
    if key.startswith(GUEST_PERCENT_PREFIX):
        source = key.removeprefix(GUEST_PERCENT_PREFIX)
        return (resource := _resource(source)) is not None and resource[1] in {
            "mem",
            "memory.usage",
        }
    if key.startswith(DERIVED_PREFIX):
        metric = key.removeprefix(DERIVED_PREFIX).partition("[")[0]
        return metric in {"cluster.cpu", "cluster.memory", "memory"}
    if (resource := _resource(key)) is not None:
        return resource[1] in {
            "cpu",
            "cpu.utilization",
            "iowait",
            "mem.utilization",
            "memory.utilization",
        }
    stem = key.partition("[")[0]
    return any(
        stem.removeprefix(prefix) in {"cpu", "cpu.utilization"}
        for prefix in GUEST_CAPACITY
        if stem.startswith(prefix)
    )


def summary_name(key: str, original_name: str) -> str | None:
    """Label CPU and used capacity readings selected for Summary."""
    if key.startswith((GUEST_PERCENT_PREFIX, STORAGE_FREE_PREFIX)):
        return original_name
    if key.startswith(DERIVED_PREFIX):
        if (match := KEY.fullmatch(key.removeprefix(DERIVED_PREFIX))) is None:
            return None
        metric, first, second = match.groups()
        family, node, pool = "derived", first or "", second or ""
    elif (resource := _resource(key)) is not None:
        family, metric, node, pool = resource
    else:
        return None

    if family in GUEST_CAPACITY:
        for used, _, percentage, label in GUEST_CAPACITY[family]:
            if metric == used:
                return _guest_name(original_name, family, node, pool, f"{label} used")
            if metric == percentage:
                return _guest_name(original_name, family, node, pool, f"{label} usage")
        return None
    label = SUMMARY_LABELS.get(family, {}).get(metric)
    if label is None:
        return None
    if family == "cluster" or metric.startswith("cluster."):
        return f"Cluster {label}"
    if family == "storage":
        return f"{node} storage {label}"
    node = node.removeprefix("node/")
    return f"{node}/{pool} {label}" if pool else f"{node} {label}"


def _guest_name(name: str, family: str, node: str, guest_id: str, label: str) -> str:
    """Use the guest label supplied by Zabbix, falling back to the guest ID."""
    title, separator, _ = name.rpartition(": ")
    if not separator:
        kind = "LXC" if "lxc" in family else "VM"
        if guest_id:
            title = f"{node.removeprefix('node/')} {kind} {guest_id}"
        else:
            title = f"{kind} {node.rsplit('/', 1)[-1]}"
    return f"{title} {label}"


def is_summary_input(key: str) -> bool:
    """Keep capacity totals and online checks available to usage calculations."""
    resource = _resource(key)
    if resource is None:
        return False
    family, metric, _, pool = resource
    if (storage := STORAGE_CAPACITY.get((family, bool(pool)))) and metric == storage[1]:
        return True
    if family in GUEST_CAPACITY:
        return any(metric == total for _, total, _, _ in GUEST_CAPACITY[family])
    return resource[:2] in {
        ("legacy", "online"),
        ("legacy", "memtotal"),
    }


def _value(item: Item | None, unit: str | None) -> float | int | None:
    if (
        item is not None
        and item.supported
        and item.unit == unit
        and isinstance(item.value, (float, int))
        and isfinite(item.value)
        and item.value >= 0
    ):
        return item.value
    return None


def _ratio(used: float, total: float) -> float | None:
    return used / total * 100 if total > 0 and used <= total else None


def derived_items(
    items: Mapping[str, Item], *, include_free_space: bool = False
) -> dict[str, Item]:
    """Calculate utilization, legacy cluster capacity, and Summary free space."""
    nodes = defaultdict(dict)
    pools = defaultdict(dict)
    guests = defaultdict(dict)
    native_cluster = defaultdict(set)
    storage = defaultdict(dict)
    for item in items.values():
        if (resource := _resource(item.key)) is None:
            continue
        family, metric, node, pool = resource
        if include_free_space and metric in STORAGE_CAPACITY.get(
            (family, bool(pool)), ()
        ):
            storage[item.host_id, family, node, pool][metric] = item
        if family == "legacy":
            if pool:
                pools[item.host_id, node, pool][metric] = item
                nodes[item.host_id].setdefault(node, {})
            else:
                nodes[item.host_id].setdefault(node, {})[metric] = item
        elif family == "cluster":
            native_cluster[item.host_id].add(metric)
        elif family in GUEST_CAPACITY:
            guests[item.host_id, family, node, pool][metric] = item

    result: dict[str, Item] = {}

    def add(source: Item, key: str, name: str, unit: str, value: float | None) -> None:
        key = f"{DERIVED_PREFIX}{key}"
        item_id = f"{source.host_id}_{key}"
        result[item_id] = replace(
            source,
            id=item_id,
            key=key,
            name=name,
            unit=unit,
            value_type="0",
            tags=(),
            mappings=(),
            display_value=None,
            last_measured=None,
            supported=value is not None,
            value=value,
        )

    def reading(host: str, node: str, item: Item, unit: str) -> float | int | None:
        status = nodes[host].get(node, {}).get("online")
        if status is not None and _value(status, None) != 1:
            return None
        return _value(item, unit)

    def readings(host: str, metric: str, unit: str) -> list[float | int] | None:
        values = []
        for node, metrics in nodes[host].items():
            item = metrics.get(metric)
            if item is None or (value := reading(host, node, item, unit)) is None:
                return None
            values.append(value)
        return values

    for (host, family, node, pool), metrics in storage.items():
        used_key, total_key = STORAGE_CAPACITY[family, bool(pool)]
        if used_key not in metrics or total_key not in metrics:
            continue
        source = metrics[used_key]
        name = summary_name(source.key, source.name)
        assert name is not None
        if family == "legacy":
            used = reading(host, node, source, "B")
            total = reading(host, node, metrics[total_key], "B")
        else:
            used = _value(source, "B")
            total = _value(metrics[total_key], "B")
        add(
            source,
            f"storage_free.{source.key}",
            f"{name.removesuffix(' used')} free",
            "B",
            total - used
            if used is not None and total is not None and 0 <= used <= total and total > 0
            else None,
        )

    def usage(host: str, node: str, pool: str, metrics: dict[str, Item]) -> None:
        pairs = (
            (("storage", f"{pool} storage", "disk", "maxdisk"),)
            if pool
            else (
                ("memory", "Memory", "memused", "memtotal"),
                ("root", "Root filesystem", "rootused", "roottotal"),
                ("swap", "Swap", "swapused", "swaptotal"),
            )
        )
        scope = f"{node},{pool}" if pool else node
        for key, label, used_key, total_key in pairs:
            if used_key in metrics and total_key in metrics:
                used = reading(host, node, metrics[used_key], "B")
                total = reading(host, node, metrics[total_key], "B")
                value = (
                    _ratio(used, total)
                    if used is not None and total is not None
                    else None
                )
                add(
                    metrics[used_key],
                    f"{key}[{scope}]",
                    f"Node [{node}]: {label} utilization",
                    "%",
                    value,
                )

    for (host, node, pool), metrics in pools.items():
        usage(host, node, pool, metrics)

    for (_, family, node, guest_id), metrics in guests.items():
        for used_key, total_key, percent_key, label in GUEST_CAPACITY[family]:
            if (
                percent_key in metrics
                or used_key not in metrics
                or total_key not in metrics
            ):
                continue
            source = metrics[used_key]
            used = _value(source, "B")
            total = _value(metrics[total_key], "B")
            add(
                source,
                f"guest_percent.{source.key}",
                _guest_name(source.name, family, node, guest_id, f"{label} usage"),
                "%",
                _ratio(used, total) if used is not None and total is not None else None,
            )

    for host, cluster in nodes.items():
        for node, metrics in cluster.items():
            usage(host, node, "", metrics)

        sources = {
            metric: item
            for metrics in cluster.values()
            for metric, item in metrics.items()
        }
        if (source := sources.get("cpu")) and "cpu.utilization" not in native_cluster[
            host
        ]:
            cpu = readings(host, "cpu", "%")
            add(
                source,
                "cluster.cpu",
                "Cluster CPU utilization (node average)",
                "%",
                mean(cpu) if cpu else None,
            )
        if (
            (source := sources.get("memused"))
            and "memtotal" in sources
            and "memory.utilization" not in native_cluster[host]
        ):
            used, total = (
                readings(host, "memused", "B"),
                readings(host, "memtotal", "B"),
            )
            value = (
                _ratio(sum(used), sum(total)) if used and total and all(total) else None
            )
            add(source, "cluster.memory", "Cluster memory utilization", "%", value)
        if (
            (source := sources.get("memused"))
            and "memory.used" not in native_cluster[host]
        ):
            used = readings(host, "memused", "B")
            add(
                source,
                "cluster.memory.used",
                "Cluster RAM used",
                "B",
                sum(used) if used else None,
            )
        for metric, direction in (("netin", "inbound"), ("netout", "outbound")):
            if source := sources.get(metric):
                rates = readings(host, metric, "bps")
                add(
                    source,
                    f"cluster.{metric}",
                    f"Cluster network {direction}",
                    "bps",
                    sum(rates) if rates else None,
                )
    return result
