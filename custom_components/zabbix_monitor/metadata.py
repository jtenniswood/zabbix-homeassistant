"""Map Zabbix readings to Home Assistant display and measurement metadata."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import regex
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.components.sensor.const import DEVICE_CLASS_STATE_CLASSES
from homeassistant.const import PERCENTAGE, UnitOfTime

from .proxmox import is_proxmox_reading

UPTIME_KEYS = {"system.uptime", "proxmox.node.uptime", "proxmox_ve.node.uptime"}

RATE_UNITS = {
    "bps": "bit/s",
    "Kbps": "kbit/s",
    "Mbps": "Mbit/s",
    "Gbps": "Gbit/s",
    "Bps": "B/s",
    "KBps": "kB/s",
    "MBps": "MB/s",
    "GBps": "GB/s",
}
SIZE_UNITS = {"B", "kB", "MB", "GB", "TB", "KiB", "MiB", "GiB", "TiB"}
UNITS_BY_CLASS = {
    SensorDeviceClass.TEMPERATURE: {"°C", "°F", "K"},
    SensorDeviceClass.POWER: {"mW", "W", "kW", "MW"},
    SensorDeviceClass.ENERGY: {"Wh", "kWh", "MWh", "J", "kJ", "MJ", "GJ"},
    SensorDeviceClass.DATA_SIZE: SIZE_UNITS,
    SensorDeviceClass.DATA_RATE: set(RATE_UNITS.values()),
}
DEVICE_CLASSES = {
    unit: device_class
    for device_class, units in UNITS_BY_CLASS.items()
    for unit in units
}
DATA_SIZE_MEASUREMENTS = ("vfs.fs.size[", "vm.memory.size[")
STATE_CLASS_TAG = "ha_state_class"
HOST_MACRO = re.compile(r"\{HOST\.(?:HOST|NAME)[1-9]?\}", re.IGNORECASE)
LABEL_WORD = re.compile(r"(?<![\w./{-])[^\W\d_]+(?![\w./}-])")
RESOURCE_PERCENTAGE_NAMES = {
    "vm.memory.util": "Memory usage",
}
RESOURCE_ICONS = (
    (("system.cpu.",), "mdi:cpu-64-bit"),
    (("vfs.fs.", "vfs.dev."), "mdi:harddisk"),
    (("vm.memory.",), "mdi:memory"),
)
FILESYSTEM_SPACE_KEYS = {
    "vfs.fs.size",
    "vfs.fs.dependent.size",
    "vfs.fs.dependent",
    "vmware.vm.vfs.fs.size",
}
FILESYSTEM_INODE_KEYS = {"vfs.fs.inode", "vfs.fs.dependent.inode"}
DATASTORE_KEYS = {"vmware.hv.datastore.size", "vmware.datastore.size"}
CAPACITY_SCOPE_SIZES = {
    **dict.fromkeys(FILESYSTEM_SPACE_KEYS | FILESYSTEM_INODE_KEYS, 1),
    "vm.memory.size": 0,
    "system.swap.size": 1,
    "vmware.datastore.size": 2,
    "vmware.hv.datastore.size": 3,
    "vmware.vm.vfs.fs.size": 3,
}
VMWARE_MEMORY_KEYS = {
    "vmware.hv.memory.used": ("vmware.hv.memory", "used"),
    "vmware.hv.hw.memory": ("vmware.hv.memory", "total"),
    "vmware.vm.memory.size.usage.guest": ("vmware.vm.memory", "used"),
    "vmware.vm.memory.size": ("vmware.vm.memory", "total"),
}
MEMORY_CAPACITY_KEYS = {"vm.memory.size", "vmware.hv.memory", "vmware.vm.memory"}
PARAMETER_SEPARATOR = re.compile(r',(?=(?:[^"]*"[^"]*")*[^"]*$)')
NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?[KMGTsmhdw]?"
RANGE = re.compile(rf"^({NUMBER})(?:\s*-\s*({NUMBER}))?$")
SUFFIXES = {
    "K": 1024,
    "M": 1024**2,
    "G": 1024**3,
    "T": 1024**4,
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


def trigger_name(description: str, host_names: Iterable[str]) -> str:
    """Drop a redundant host prefix and use sentence case for the display label."""
    label = description.strip()
    prefix, _, remainder = label.partition(":")
    prefix = prefix.rstrip().casefold()
    if prefix and remainder.strip() and (
        HOST_MACRO.fullmatch(prefix)
        or any(prefix == name.casefold() for name in host_names)
    ):
        label = remainder.lstrip()
    label = label[:1].upper() + label[1:]
    return LABEL_WORD.sub(
        lambda word: word[0].lower()
        if word.start() and len(word[0]) > 1 and word[0].istitle()
        else word[0],
        label,
    )


def capacity_key(key: str) -> tuple[str, tuple[str, ...], str] | None:
    """Split a known capacity item into its key, resource parameters and mode."""
    stem, _, params = key.partition("[")
    if stem == "vm.memory.util":
        return "vm.memory.size", (), "pused"
    if stem not in CAPACITY_SCOPE_SIZES and stem not in VMWARE_MEMORY_KEYS:
        return None
    parameters = tuple(
        part.strip().strip('"')
        for part in PARAMETER_SEPARATOR.split(params.removesuffix("]"))
    )
    if stem in VMWARE_MEMORY_KEYS:
        if len(parameters) != 2 or not all(parameters):
            return None
        resource, mode = VMWARE_MEMORY_KEYS[stem]
        return resource, parameters, mode
    scope_size = CAPACITY_SCOPE_SIZES[stem]
    scope = parameters[:scope_size]
    mode = parameters[scope_size] if len(parameters) > scope_size else ""
    if stem == "system.swap.size":
        return stem, (scope[0] or "all",), mode or "free"
    return stem, scope, mode or "total"


def cpu_mode(key: str) -> tuple[str, str]:
    """Read the CPU and utilization mode, independently of the averaging period."""
    cpu, _, modes = key.partition("[")[2].removesuffix("]").partition(",")
    return cpu.strip(' "'), modes.partition(",")[0].strip(' "')


def inverts_percentage(key: str, unit: str | None) -> bool:
    """Identify known percentages that represent unused capacity or idle time."""
    if unit != PERCENTAGE:
        return False
    if key.partition("[")[0] == "system.cpu.util":
        return cpu_mode(key)[1] == "idle"
    return bool(
        (capacity := capacity_key(key)) and capacity[2] in {"pfree", "pavailable"}
    )


def capacity_name(stem: str, scope: tuple[str, ...], percentage: bool) -> str:
    """Label a used capacity reading while keeping the volume or device visible."""
    if stem in MEMORY_CAPACITY_KEYS:
        return "Memory usage" if percentage else "Memory used"
    if stem == "system.swap.size":
        label = "Swap usage" if percentage else "Swap used"
        return f"{label} ({scope[0]})" if scope[0] != "all" else label
    if stem in DATASTORE_KEYS:
        label = "Datastore usage" if percentage else "Datastore space used"
    elif stem in FILESYSTEM_INODE_KEYS:
        label = "Inode usage" if percentage else "Inodes used"
    else:
        label = "Disk usage" if percentage else "Disk space used"
    return f"{label} ({scope[-1]})"


def sensor_name(name: str, key: str, unit: str | None) -> str:
    """Give common resource percentages consistent names across templates."""
    if unit != PERCENTAGE:
        return name
    if label := RESOURCE_PERCENTAGE_NAMES.get(key):
        return label
    if key.partition("[")[0] == "system.cpu.util":
        cpu, mode = cpu_mode(key)
        if mode == "idle" or (mode in {"", "util"} and cpu in {"", "all"}):
            return "CPU usage" if cpu in {"", "all"} else f"CPU usage (core {cpu})"
    if (capacity := capacity_key(key)) and capacity[2] in {"pused", "pfree", "pavailable"}:
        return capacity_name(*capacity[:2], percentage=True)
    return name


def item_icon(key: str) -> str | None:
    """Identify common resources by their Zabbix item keys."""
    if key.partition("[")[0] in UPTIME_KEYS:
        return "mdi:timer-outline"
    return next(
        (icon for prefixes, icon in RESOURCE_ICONS if key.startswith(prefixes)),
        None,
    )


@dataclass(frozen=True)
class SensorMetadata:
    """Metadata for a numeric reading with known semantics."""

    unit: str | None
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = None


def sensor_metadata(
    unit: str | None,
    key: str,
    tags: tuple[tuple[str, str], ...],
    numeric: bool,
) -> SensorMetadata:
    """Use known units, and classify counters only with explicit metadata."""
    if not numeric:
        return SensorMetadata(None)

    if unit == "uptime" or (
        key.partition("[")[0] in UPTIME_KEYS and unit in {None, UnitOfTime.SECONDS}
    ):
        unit = UnitOfTime.SECONDS
        device_class = SensorDeviceClass.DURATION
    else:
        unit = RATE_UNITS.get(unit, unit)
        device_class = DEVICE_CLASSES.get(unit)
    explicit = dict(tags).get(STATE_CLASS_TAG)
    if explicit:
        state_class = next(
            (kind for kind in SensorStateClass if kind.value == explicit), None
        )
        if (
            state_class
            and device_class
            and state_class not in DEVICE_CLASS_STATE_CLASSES[device_class]
        ):
            state_class = None
    elif (
        device_class in {
            SensorDeviceClass.TEMPERATURE,
            SensorDeviceClass.POWER,
            SensorDeviceClass.DATA_RATE,
        }
        or (
            device_class == SensorDeviceClass.DATA_SIZE
            and key.startswith(DATA_SIZE_MEASUREMENTS)
        )
        or (unit in {PERCENTAGE, "B"} and is_proxmox_reading(key))
    ):
        state_class = SensorStateClass.MEASUREMENT
    else:
        state_class = None
    return SensorMetadata(unit, device_class, state_class)


@dataclass(frozen=True)
class ValueMapping:
    """An ordered Zabbix display label rule."""

    kind: str
    value: str
    label: str


def mapped_label(
    raw: str, numeric: bool, mappings: tuple[ValueMapping, ...]
) -> str | None:
    """Apply the first matching Zabbix rule, with any default evaluated last."""
    number = _decimal(raw) if numeric else None
    default = None
    for rule in mappings:
        match rule.kind:
            case "0":
                equal = (
                    number == _decimal(rule.value)
                    if number is not None
                    else raw == rule.value
                )
                if equal:
                    return rule.label
            case "1" | "2":
                if (
                    number is not None
                    and (boundary := _decimal(rule.value)) is not None
                ):
                    if (rule.kind == "1" and number >= boundary) or (
                        rule.kind == "2" and number <= boundary
                    ):
                        return rule.label
            case "3":
                if number is not None and _in_range(number, rule.value):
                    return rule.label
            case "4":
                try:
                    if regex.search(rule.value, raw, timeout=0.005):
                        return rule.label
                except (regex.error, TimeoutError):
                    continue
            case "5":
                if default is None:
                    default = rule.label
    return default


def _decimal(value: str) -> Decimal | None:
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _range_number(value: str) -> Decimal:
    if value[-1:] in SUFFIXES:
        return Decimal(value[:-1]) * SUFFIXES[value[-1]]
    return Decimal(value)


def _in_range(number: Decimal, ranges: str) -> bool:
    for part in ranges.split(","):
        if (match := RANGE.fullmatch(part.strip())) is not None:
            start, end = match.groups()
            try:
                if _range_number(start) <= number <= _range_number(end or start):
                    return True
            except InvalidOperation:
                continue
    return False
