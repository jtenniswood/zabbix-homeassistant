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
    "system.cpu.util": "CPU usage",
    "vm.memory.util": "Memory usage",
    "vm.memory.size[pused]": "Memory usage",
    "vm.memory.size[pavailable]": "Memory available",
}
RESOURCE_ICONS = (
    (("system.cpu.",), "mdi:cpu-64-bit"),
    (("vfs.fs.", "vfs.dev."), "mdi:harddisk"),
    (("vm.memory.",), "mdi:memory"),
)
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


def filesystem_percentage(key: str, unit: str | None) -> tuple[str, str] | None:
    """Get the mount point and percentage mode of a filesystem space item."""
    kind, _, parameters = key.partition("[")
    if (
        unit != PERCENTAGE
        or kind not in {"vfs.fs.size", "vfs.fs.dependent.size", "vfs.fs.dependent"}
        or not parameters.endswith("]")
    ):
        return None
    mount, _, mode = parameters[:-1].rpartition(",")
    mount = mount.strip().removeprefix('"').removesuffix('"')
    mode = mode.strip()
    return (mount, mode) if mount and mode in {"pused", "pfree"} else None


def sensor_name(name: str, key: str, unit: str | None) -> str:
    """Give common resource percentages consistent names across templates."""
    if unit != PERCENTAGE:
        return name
    if label := RESOURCE_PERCENTAGE_NAMES.get(key):
        return label
    if filesystem := filesystem_percentage(key, unit):
        mount, _ = filesystem
        return f"Free disk space ({mount})"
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
