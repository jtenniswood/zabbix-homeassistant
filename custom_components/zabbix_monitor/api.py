"""Read monitoring data from the Zabbix JSON-RPC API."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from math import isfinite
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout
from yarl import URL

ENDPOINT = "api_jsonrpc.php"
TIMEOUT = ClientTimeout(total=30)
BINARY_VALUE_TYPE = "5"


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
class Host:
    """A monitored Zabbix host."""

    id: str
    name: str


@dataclass(frozen=True)
class Item:
    """An enabled item and its latest reading."""

    id: str
    host_id: str
    name: str
    key: str
    unit: str | None
    supported: bool
    value: float | int | str | None


@dataclass(frozen=True)
class Trigger:
    """An enabled trigger and its current problem state."""

    id: str
    host_ids: tuple[str, ...]
    name: str
    severity: int
    is_problem: bool | None


@dataclass(frozen=True)
class Snapshot:
    """The visible monitoring data from one poll."""

    hosts: dict[str, Host]
    items: dict[str, Item]
    triggers: dict[str, Trigger]


def item_value(row: dict[str, Any]) -> float | int | str | None:
    """Distinguish a missing reading from a real zero or empty string."""
    if not int(row["lastclock"]):
        return None
    raw = str(row["lastvalue"])
    try:
        if str(row["value_type"]) == "0":
            value = float(raw)
            return value if isfinite(value) else None
        if str(row["value_type"]) == "3":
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
        self._use_bearer = False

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
        self._use_bearer = version >= (7, 2)

    async def async_validate(self) -> None:
        """Check the token and all required API permissions with small requests."""
        await self.async_connect()
        await asyncio.gather(
            self._async_rows("host.get", {"output": ["hostid"], "limit": 1}),
            self._async_rows("item.get", {"output": ["itemid"], "limit": 1}),
            self._async_rows("trigger.get", {"output": ["triggerid"], "limit": 1}),
        )

    async def async_snapshot(self) -> Snapshot:
        """Read hosts, current item values and current trigger states."""
        host_rows, item_rows, trigger_rows = await asyncio.gather(
            self._async_rows(
                "host.get",
                {"output": ["hostid", "name"], "monitored_hosts": True},
            ),
            self._async_rows(
                "item.get",
                {
                    "output": [
                        "itemid",
                        "hostid",
                        "name",
                        "key_",
                        "units",
                        "state",
                        "value_type",
                        "lastclock",
                        "lastvalue",
                    ],
                    "monitored": True,
                    "webitems": True,
                },
            ),
            self._async_rows(
                "trigger.get",
                {
                    "output": [
                        "triggerid",
                        "description",
                        "state",
                        "priority",
                        "value",
                    ],
                    "monitored": True,
                    "selectHosts": ["hostid"],
                },
            ),
        )
        try:
            hosts = {
                row["hostid"]: Host(row["hostid"], row["name"]) for row in host_rows
            }
            items = {}
            for row in item_rows:
                if (
                    row["hostid"] not in hosts
                    or str(row["value_type"]) == BINARY_VALUE_TYPE
                ):
                    continue
                item = Item(
                    id=row["itemid"],
                    host_id=row["hostid"],
                    name=row["name"],
                    key=row["key_"],
                    unit=(row["units"].removeprefix("!") or None)
                    if str(row["value_type"]) in {"0", "3"}
                    else None,
                    supported=str(row["state"]) == "0",
                    value=item_value(row),
                )
                items[item.id] = item

            triggers = {}
            for row in trigger_rows:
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
                    name=row["description"],
                    severity=int(row["priority"]),
                    is_problem=str(row["value"]) == "1"
                    if str(row["state"]) == "0"
                    else None,
                )
                triggers[trigger.id] = trigger
        except (KeyError, TypeError, ValueError) as err:
            raise ZabbixError(
                "Unexpected monitoring data in the Zabbix API response"
            ) from err
        return Snapshot(hosts, items, triggers)

    async def _async_rows(
        self, method: str, params: dict[str, Any]
    ) -> list[dict[str, Any]]:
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
