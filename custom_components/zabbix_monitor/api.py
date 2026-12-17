"""Read monitoring data from the Zabbix JSON-RPC API."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from math import isfinite
from time import monotonic
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout
from yarl import URL

from .capacity import capacity_totals, used_capacity
from .metadata import (
    ValueMapping,
    inverts_percentage,
    mapped_label,
    sensor_name,
    trigger_name,
)
from .proxmox import derived_items, proxmox_host_ids
from .summary import EntitySelection

ENDPOINT = "api_jsonrpc.php"
TIMEOUT = ClientTimeout(total=30)
BINARY_VALUE_TYPE = "5"
INVENTORY_INTERVAL = 300
READING_BATCH_SIZE = 500


class ZabbixError(Exception):
    """The Zabbix API could not be used."""


class ZabbixAuthError(ZabbixError):
    """Zabbix rejected the API token."""


class ZabbixPermissionError(ZabbixError):
    """The user's role cannot call a required API method."""


class ZabbixVersionError(ZabbixError):
    """The Zabbix server version is unsupported."""


def normalize_url(value: str) -> str:
    """Accept the frontend base URL or the full API URL."""
    try:
        url = URL(value.strip())
        host, port = url.host, url.port
    except ValueError as err:
        raise ValueError("Invalid Zabbix URL") from err
    if (
        url.scheme not in {"http", "https"}
        or not host
        or port == 0
        or url.user is not None
        or url.password is not None
        or url.query_string
        or url.fragment
        or any(character.isspace() for character in host)
    ):
        raise ValueError("Invalid Zabbix URL")
    path = url.raw_path.rstrip("/")
    if not path.endswith(f"/{ENDPOINT}"):
        path = f"{path}/{ENDPOINT}"
    return str(url.with_path(path, encoded=True))


@dataclass(frozen=True)
class ImportScope:
    """Limit the import to chosen groups and optionally tagged items."""

    group_ids: tuple[str, ...] = ()
    tag_name: str = ""
    tag_value: str = ""
    host_ids: tuple[str, ...] | None = None
    excluded_host_ids: tuple[str, ...] = ()

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> ImportScope:
        """Use every visible item for entries without a saved filter."""
        return cls(
            tuple(options.get("host_groups", ())),
            options.get("tag_name", "").strip(),
            options.get("tag_value", "").strip(),
            tuple(options["host_ids"]) if "host_ids" in options else None,
            tuple(options.get("excluded_host_ids", ())),
        )

    def as_options(self) -> dict[str, Any]:
        """Serialize the selected scope for a config entry."""
        return {
            "host_groups": list(self.group_ids),
            **({"host_ids": list(self.host_ids)} if self.host_ids is not None else {}),
            **(
                {"excluded_host_ids": list(self.excluded_host_ids)}
                if self.excluded_host_ids
                else {}
            ),
            "tag_name": self.tag_name,
            "tag_value": self.tag_value,
        }

    @property
    def host_filters(self) -> dict[str, Any]:
        """Apply group membership and the saved machine selection together."""
        filters = {"groupids": list(self.group_ids)} if self.group_ids else {}
        if self.host_ids is not None:
            filters["hostids"] = list(self.host_ids)
        return filters

    @property
    def item_filters(self) -> dict[str, Any]:
        """Use an exact tag name and value, or match any value if blank."""
        if not self.tag_name:
            return self.host_filters
        return {
            **self.host_filters,
            "tags": [
                {
                    "tag": self.tag_name,
                    "value": self.tag_value,
                    "operator": 1 if self.tag_value else 4,
                }
            ],
        }


@dataclass(frozen=True)
class Host:
    """A monitored Zabbix host."""

    id: str
    name: str
    technical_name: str = ""


@dataclass(frozen=True)
class Item:
    """An enabled item and its latest reading."""

    id: str
    host_id: str
    name: str
    key: str
    unit: str | None
    value_type: str
    tags: tuple[tuple[str, str], ...] = ()
    mappings: tuple[ValueMapping, ...] = ()
    display_value: str | None = None
    supported: bool = True
    value: float | int | str | None = None
    last_measured: datetime | None = None


@dataclass(frozen=True)
class Trigger:
    """An enabled trigger and its current problem state."""

    id: str
    host_ids: tuple[str, ...]
    name: str
    severity: int
    is_problem: bool | None
    item_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class Snapshot:
    """The visible monitoring data from one poll."""

    hosts: dict[str, Host]
    items: dict[str, Item]
    triggers: dict[str, Trigger]
    triggers_available: bool = True
    attention: dict[str, bool | None] = field(default_factory=dict)
    tagged_hosts: frozenset[str] | None = None
    proxmox_hosts: frozenset[str] = frozenset()
    reported_free: dict[str, Item] = field(default_factory=dict)


def item_value(row: dict[str, Any], value_type: str) -> float | int | str | None:
    """Distinguish a missing reading from a real zero or empty string."""
    if not int(row["lastclock"]):
        return None
    raw = str(row["lastvalue"])
    try:
        if value_type == "0":
            value = float(raw)
            return value if isfinite(value) else None
        if value_type == "3":
            return int(raw)
    except ValueError:
        return None
    return raw


class ZabbixClient:
    """Read-only client for Zabbix 6.0 and later."""

    def __init__(
        self, session: ClientSession, url: str, token: str, verify_ssl: bool
    ) -> None:
        """Use the managed Home Assistant HTTP session."""
        self._session = session
        self._url = url
        self._token = token
        self._verify_ssl = verify_ssl
        self.api_version: str | None = None
        self._use_bearer = False
        self._inventory: tuple[dict[str, Host], dict[str, Item]] | None = None
        self._inventory_at = 0.0
        self._inventory_scope = ImportScope()
        self._last_samples: dict[str, datetime] = {}

    async def async_connect(self) -> None:
        """Detect the authentication format used by the server."""
        result = await self._async_call("apiinfo.version", {}, authenticated=False)
        try:
            major, minor = str(result).split(".")[:2]
            version = (int(major), int(minor))
        except ValueError as err:
            raise ZabbixError("Invalid Zabbix API version response") from err
        if version < (6, 0):
            raise ZabbixVersionError("Zabbix 6.0 or newer is required")
        self.api_version = f"{version[0]}.{version[1]}"
        self._use_bearer = version >= (7, 2)

    async def async_validate(self) -> None:
        """Check the token and all required API permissions with small requests."""
        await self.async_connect()
        await asyncio.gather(
            self.async_rows("host.get", {"output": ["hostid"], "limit": 1}),
            self.async_rows("item.get", {"output": ["itemid"], "limit": 1}),
        )

    async def async_host_groups(self) -> dict[str, str] | None:
        """List available groups, or return None if the role hides this method."""
        try:
            rows = await self.async_rows(
                "hostgroup.get", {"output": ["groupid", "name"], "sortfield": "name"}
            )
        except ZabbixPermissionError:
            return None
        return {row["groupid"]: row["name"] for row in rows}

    async def async_hosts(self, scope: ImportScope) -> dict[str, Host]:
        """List monitored machines without fetching their sensors."""
        if scope.host_ids == ():
            return {}
        rows = await self.async_rows(
            "host.get",
            {
                "output": ["hostid", "name", "host"],
                "monitored_hosts": True,
                **scope.host_filters,
            },
        )
        try:
            excluded = set(scope.excluded_host_ids)
            return {
                row["hostid"]: Host(row["hostid"], row["name"], row.get("host", ""))
                for row in rows
                if row["hostid"] not in excluded
            }
        except (KeyError, TypeError) as err:
            raise ZabbixError("Unexpected host in the Zabbix API response") from err

    async def async_preview(self, scope: ImportScope) -> Snapshot:
        """Count entities using discovery metadata without reading item values."""
        hosts, items = await self._async_inventory(scope)
        triggers = await self._async_triggers(scope, hosts, items)
        return Snapshot(
            hosts,
            items,
            triggers or {},
            triggers_available=triggers is not None,
            tagged_hosts=frozenset(item.host_id for item in items.values())
            if scope.tag_name
            else None,
            proxmox_hosts=proxmox_host_ids(items),
        )

    async def async_snapshot(
        self, scope: ImportScope, selection: EntitySelection | None = None
    ) -> Snapshot:
        """Refresh the list of entities periodically and poll their latest readings."""
        if scope.host_ids == ():
            # The connection sensor still needs an authenticated response on each poll.
            await self.async_rows("host.get", {"output": ["hostid"], "limit": 1})
            return Snapshot({}, {}, {})

        now = monotonic()
        if (
            self._inventory is None
            or scope != self._inventory_scope
            or now - self._inventory_at >= INVENTORY_INTERVAL
        ):
            self._inventory = await self._async_inventory(scope)
            self._inventory_at = now
            self._inventory_scope = scope
        hosts, inventory = self._inventory
        selected = selection.items_to_poll(inventory) if selection else inventory
        totals = capacity_totals(selected, inventory)
        dependencies = {total_id: inventory[total_id] for total_id in totals.values()}
        items, triggers = await asyncio.gather(
            self._async_readings(scope, selected | dependencies),
            self._async_triggers(scope, hosts, inventory),
        )
        summary = selection is not None and (
            selection.include_summary or bool(selection.manual_summary_sources)
        )
        reported_free = {}
        for source_id, total_id in totals.items():
            if (source := items.get(source_id)) is not None:
                if summary:
                    reported_free[source_id] = source
                total = items.setdefault(
                    total_id, replace(dependencies[total_id], supported=False)
                )
                items[source_id] = used_capacity(source, total)
        if summary:
            # Keep Summary's capacity pairs stable when a reading is briefly omitted.
            for item_id in selected.keys() - items.keys():
                items[item_id] = replace(selected[item_id], supported=False)
        # Keep missing readings in the calculation inventory so totals stay complete.
        if selection is None:
            items.update(derived_items(selected | items))
        return Snapshot(
            hosts,
            items,
            triggers or {},
            triggers_available=triggers is not None,
            tagged_hosts=frozenset(item.host_id for item in inventory.values())
            if scope.tag_name
            else None,
            proxmox_hosts=proxmox_host_ids(inventory),
            reported_free=reported_free,
        )

    async def _async_inventory(
        self, scope: ImportScope
    ) -> tuple[dict[str, Host], dict[str, Item]]:
        """Fetch filtered hosts and item definitions for discovery."""
        if scope.host_ids == ():
            return {}, {}
        hosts, item_rows = await asyncio.gather(
            self.async_hosts(scope),
            self.async_rows(
                "item.get",
                {
                    "output": [
                        "itemid",
                        "hostid",
                        "name",
                        "key_",
                        "units",
                        "value_type",
                    ],
                    "monitored": True,
                    "webitems": True,
                    **scope.item_filters,
                    "selectTags": ["tag", "value"],
                    "selectValueMap": "extend",
                },
            ),
        )
        try:
            items = {}
            for row in item_rows:
                value_type = str(row["value_type"])
                if row["hostid"] not in hosts or value_type == BINARY_VALUE_TYPE:
                    continue
                value_map = row.get("valuemap") or {}
                key = row["key_"]
                unit = (
                    (row["units"].removeprefix("!") or None)
                    if value_type in {"0", "3"}
                    else None
                )
                item = Item(
                    id=row["itemid"],
                    host_id=row["hostid"],
                    name=sensor_name(row["name"], key, unit),
                    key=key,
                    unit=unit,
                    value_type=value_type,
                    tags=tuple(
                        (tag["tag"], tag["value"]) for tag in row.get("tags", ())
                    ),
                    mappings=tuple(
                        ValueMapping(str(rule["type"]), rule["value"], rule["newvalue"])
                        for rule in value_map.get("mappings", ())
                    ),
                )
                items[item.id] = item
        except (KeyError, TypeError, ValueError) as err:
            raise ZabbixError(
                "Unexpected inventory in the Zabbix API response"
            ) from err
        return hosts, items

    async def _async_readings(
        self, scope: ImportScope, inventory: dict[str, Item]
    ) -> dict[str, Item]:
        """Request only current reading fields in bounded batches."""
        items = {}
        ids = list(inventory)
        try:
            for start in range(0, len(ids), READING_BATCH_SIZE):
                rows = await self.async_rows(
                    "item.get",
                    {
                        "output": ["itemid", "state", "lastclock", "lastvalue"],
                        "itemids": ids[start : start + READING_BATCH_SIZE],
                        **scope.item_filters,
                        "monitored": True,
                        "webitems": True,
                    },
                )
                for row in rows:
                    if (item := inventory.get(row["itemid"])) is not None:
                        if (timestamp := int(row["lastclock"])) > 0:
                            self._last_samples[item.id] = datetime.fromtimestamp(
                                timestamp, UTC
                            )
                        value = item_value(row, item.value_type)
                        inverted = inverts_percentage(item.key, item.unit)
                        if inverted and isinstance(value, (int, float)):
                            value = 100 - value if 0 <= value <= 100 else None
                        items[item.id] = replace(
                            item,
                            supported=str(row["state"]) == "0",
                            value=value,
                            display_value=(
                                mapped_label(
                                    str(row["lastvalue"]),
                                    item.value_type in {"0", "3"},
                                    item.mappings,
                                )
                                if value is not None and item.mappings and not inverted
                                else None
                            ),
                            last_measured=self._last_samples.get(item.id),
                        )
        except (KeyError, OverflowError, TypeError, ValueError) as err:
            raise ZabbixError(
                "Unexpected item readings in the Zabbix API response"
            ) from err
        self._last_samples = {
            item_id: sample
            for item_id, sample in self._last_samples.items()
            if item_id in inventory
        }
        return items

    async def _async_triggers(
        self, scope: ImportScope, hosts: dict[str, Host], items: dict[str, Item]
    ) -> dict[str, Trigger] | None:
        """Retrieve enabled triggers visible in the chosen scope."""
        if not hosts or (scope.tag_name and not items):
            return {}
        params = {
            "output": ["triggerid", "description", "state", "priority", "value"],
            "monitored": True,
            "selectHosts": ["hostid"],
            "selectItems": ["key_"],
            **scope.host_filters,
        }
        if scope.tag_name:
            params["itemids"] = list(items)
        try:
            rows = await self.async_rows("trigger.get", params)
        except ZabbixPermissionError:
            return None
        triggers = {}
        try:
            for row in rows:
                host_ids = tuple(
                    sorted(
                        {
                            host["hostid"]
                            for host in row["hosts"]
                            if host["hostid"] in hosts
                        }
                    )
                )
                if not host_ids:
                    continue
                trigger = Trigger(
                    id=row["triggerid"],
                    host_ids=host_ids,
                    name=trigger_name(
                        row["description"],
                        (
                            name
                            for host_id in host_ids
                            for name in (
                                hosts[host_id].name, hosts[host_id].technical_name
                            )
                        ),
                    ),
                    severity=int(row["priority"]),
                    is_problem=str(row["value"]) == "1"
                    if str(row["state"]) == "0"
                    else None,
                    item_keys=tuple(
                        item.get("key_", "") for item in row.get("items", ())
                    ),
                )
                triggers[trigger.id] = trigger
        except (KeyError, TypeError, ValueError) as err:
            raise ZabbixError("Unexpected triggers in the Zabbix API response") from err
        return triggers

    async def async_service_level(
        self, sla_id: str, service_ids: list[str]
    ) -> dict[str, Any]:
        """Read the most recent SLA reporting period."""
        result = await self._async_call(
            "sla.getsli", {"slaid": sla_id, "serviceids": service_ids, "periods": 1}
        )
        if not isinstance(result, dict):
            raise ZabbixError("Unexpected result for sla.getsli")
        return result

    async def async_rows(
        self, method: str, params: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Request a list of Zabbix records."""
        result = await self._async_call(method, params)
        if not isinstance(result, list) or any(
            not isinstance(row, dict) for row in result
        ):
            raise ZabbixError(f"Unexpected result for {method}")
        return result

    async def _async_call(
        self, method: str, params: dict[str, Any], *, authenticated: bool = True
    ) -> Any:
        payload = {"jsonrpc": "2.0", "method": method, "params": params, "id": 1}
        headers = {"Content-Type": "application/json-rpc"}
        if authenticated:
            if self._use_bearer:
                headers["Authorization"] = f"Bearer {self._token}"
            else:
                payload["auth"] = self._token

        try:
            async with self._session.post(
                self._url,
                json=payload,
                headers=headers,
                ssl=self._verify_ssl,
                timeout=TIMEOUT,
                allow_redirects=False,
            ) as response:
                if authenticated and response.status in {401, 403}:
                    raise ZabbixAuthError("Zabbix rejected the API token")
                if response.status != 200:
                    raise ZabbixError(f"Zabbix API returned HTTP {response.status}")
                data = await response.json(content_type=None)
        except (ClientError, TimeoutError, ValueError) as err:
            raise ZabbixError("Could not read the Zabbix API response") from err

        if (
            not isinstance(data, dict)
            or data.get("jsonrpc") != "2.0"
            or data.get("id") != 1
        ):
            raise ZabbixError("Invalid JSON-RPC response from Zabbix")
        if isinstance(error := data.get("error"), dict):
            detail = f"{error.get('message', '')} {error.get('data', '')}".casefold()
            if authenticated and ("not authorized" in detail or "re-login" in detail):
                raise ZabbixAuthError("Zabbix rejected the API token")
            if "no permissions to call" in detail:
                raise ZabbixPermissionError(f"The Zabbix role must allow {method}")
            raise ZabbixError(f"Zabbix rejected {method}")
        if "result" not in data:
            raise ZabbixError(f"Missing result for {method}")
        return data["result"]
