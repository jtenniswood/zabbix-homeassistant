"""Exercise the integration through a real Home Assistant config entry."""

from http import HTTPStatus
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import ClientConnectionError, ClientSession
from homeassistant import config_entries
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry, entity_registry

from custom_components.zabbix_monitor.const import DOMAIN

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("enable_custom_integrations"),
]

FRONTEND = "https://zabbix.example/zabbix"
ENDPOINT = f"{FRONTEND}/api_jsonrpc.php"
TOKEN = "test-token"
SETTINGS = {"url": FRONTEND, "api_token": TOKEN, "verify_ssl": True}


def item(itemid: str, **fields: str) -> dict[str, str]:
    """Return a Zabbix item as represented in an API response."""
    return {
        "itemid": itemid,
        "hostid": "100",
        "name": f"Item {itemid}",
        "key_": f"item[{itemid}]",
        "units": "%",
        "state": "0",
        "value_type": "0",
        "lastclock": "1750000000",
        "lastvalue": "12.5",
        **fields,
    }


class FakeZabbix:
    """Simulate the Zabbix JSON-RPC transport while HA runs normally."""

    version = "8.0.0"
    token = TOKEN
    offline = False
    denied_method = None

    def __init__(self) -> None:
        self.hosts = [{"hostid": "100", "name": "Office NAS"}]
        self.items = [
            item("200"),
            item("201", value_type="3", lastclock="0", lastvalue="0"),
            item("202", value_type="4", lastvalue="A" * 400),
            item("203", value_type="3", lastvalue="0"),
            item("204", value_type="5", lastvalue="binary"),
            item("205", state="1"),
        ]
        self.triggers = [
            {
                "triggerid": "300",
                "description": "Disk is full",
                "state": "0",
                "priority": "4",
                "value": "1",
                "hosts": [{"hostid": "100"}, {"hostid": "900"}],
            }
        ]

    async def request(self, method, url, *, json, headers, **kwargs):
        assert method == "POST"
        assert url == ENDPOINT
        assert kwargs["allow_redirects"] is False
        if self.offline:
            raise ClientConnectionError("Zabbix offline")
        response = AsyncMock(status=HTTPStatus.OK)
        response.__aenter__.return_value = response
        rpc = {"jsonrpc": "2.0", "id": json["id"]}
        call = json["method"]
        if call == "apiinfo.version":
            assert "Authorization" not in headers
            assert "auth" not in json
            rpc["result"] = self.version
        else:
            if self.version.startswith(("6.", "7.0.")):
                assert "Authorization" not in headers
                supplied = json["auth"]
            else:
                assert "auth" not in json
                supplied = headers["Authorization"].removeprefix("Bearer ")
            if supplied != self.token:
                rpc["error"] = {"code": -32602, "data": "Not authorized."}
            elif call == self.denied_method:
                rpc["error"] = {
                    "code": -32500,
                    "data": f'No permissions to call "{call}".',
                }
            else:
                rows = {
                    "host.get": self.hosts,
                    "item.get": self.items,
                    "trigger.get": self.triggers,
                }
                rpc["result"] = rows[call]

        response.json.return_value = rpc
        return response


@pytest.fixture
def zabbix():
    """Route HTTP requests to the simulated Zabbix server."""
    server = FakeZabbix()
    with patch.object(ClientSession, "_request", side_effect=server.request):
        yield server


async def configure(hass: HomeAssistant, **settings):
    """Submit the integration's UI form."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**SETTINGS, **settings}
    )
    await hass.async_block_till_done()
    return result


def entity_id(hass: HomeAssistant, entry, platform: str, suffix: str) -> str | None:
    """Find the entity by its stable ID rather than its display name."""
    return entity_registry.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{entry.entry_id}_{suffix}"
    )


async def test_discovery_refresh_and_recovery(hass: HomeAssistant, zabbix: FakeZabbix):
    """Report healthy, unknown, unavailable, and recovered states."""
    result = await configure(hass)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert entry.data["url"] == ENDPOINT

    numeric = entity_id(hass, entry, "sensor", "item_200")
    unsampled = entity_id(hass, entry, "sensor", "item_201")
    text = entity_id(hass, entry, "sensor", "item_202")
    zero = entity_id(hass, entry, "sensor", "item_203")
    unsupported = entity_id(hass, entry, "sensor", "item_205")
    trigger = entity_id(hass, entry, "binary_sensor", "trigger_300")
    assert hass.states.get(numeric).state == "12.5"
    assert hass.states.get(numeric).attributes["unit_of_measurement"] == "%"
    assert hass.states.get(unsampled).state == STATE_UNKNOWN
    assert hass.states.get(text).state == "A" * 254 + "…"
    assert hass.states.get(text).attributes["zabbix_full_value"] == "A" * 400
    assert hass.states.get(zero).state == "0"
    assert hass.states.get(unsupported).state == STATE_UNAVAILABLE
    assert entity_id(hass, entry, "sensor", "item_204") is None
    assert hass.states.get(trigger).state == STATE_ON
    assert hass.states.get(trigger).attributes["zabbix_severity"] == 4
    assert hass.states.get(trigger).attributes["zabbix_host_ids"] == ("100",)
    numeric_entry = entity_registry.async_get(hass).async_get(numeric)
    device = device_registry.async_get(hass).async_get(numeric_entry.device_id)
    assert (DOMAIN, f"{entry.entry_id}_100") in device.identifiers
    assert device.name == "Office NAS"
    assert device.configuration_url == FRONTEND

    zabbix.items = [item("200", lastvalue="9.5"), item("206", lastvalue="3")]
    zabbix.triggers[0]["value"] = "0"
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(numeric).state == "9.5"
    assert hass.states.get(unsampled).state == STATE_UNAVAILABLE
    assert hass.states.get(entity_id(hass, entry, "sensor", "item_206")).state == "3.0"
    assert hass.states.get(trigger).state == STATE_OFF

    zabbix.offline = True
    await entry.runtime_data.async_refresh()
    assert hass.states.get(numeric).state == STATE_UNAVAILABLE
    zabbix.offline = False
    await entry.runtime_data.async_refresh()
    assert hass.states.get(numeric).state == "9.5"

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is config_entries.ConfigEntryState.NOT_LOADED


@pytest.mark.parametrize("version", ["6.0.40", "7.0.14", "7.2.0", "8.0.0"])
async def test_api_versions(hass: HomeAssistant, zabbix: FakeZabbix, version: str):
    """Use the correct authentication format on each Zabbix version."""
    zabbix.version = version
    result = await configure(hass)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    duplicate = await configure(hass, url=f"{ENDPOINT}/")
    assert duplicate["type"] is FlowResultType.ABORT
    assert duplicate["reason"] == "already_configured"


async def test_permission_error(hass: HomeAssistant, zabbix: FakeZabbix):
    """Tell the user when their Zabbix role blocks a required method."""
    zabbix.denied_method = "trigger.get"
    result = await configure(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "insufficient_permissions"}


async def test_token_replacement(hass: HomeAssistant, zabbix: FakeZabbix):
    """Recover without recreating entities when the token changes."""
    invalid = await configure(hass, api_token="invalid")
    assert invalid["errors"] == {"base": "invalid_auth"}
    hass.config_entries.flow.async_abort(invalid["flow_id"])
    result = await configure(hass)
    entry = result["result"]
    numeric = entity_id(hass, entry, "sensor", "item_200")

    zabbix.token = "replacement"
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(numeric).state == STATE_UNAVAILABLE

    [flow] = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == config_entries.SOURCE_REAUTH
    renewed = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"api_token": zabbix.token}
    )
    await hass.async_block_till_done()
    assert renewed["type"] is FlowResultType.ABORT
    assert renewed["reason"] == "reauth_successful"
    assert entry.data["api_token"] == zabbix.token
    assert hass.states.get(numeric).state == "12.5"


async def test_initially_empty_instance(hass: HomeAssistant, zabbix: FakeZabbix):
    """Keep discovering until a monitored host becomes available."""
    hosts, items, triggers = zabbix.hosts, zabbix.items, zabbix.triggers
    zabbix.hosts, zabbix.items, zabbix.triggers = [], [], []
    result = await configure(hass)
    entry = result["result"]
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert entity_id(hass, entry, "sensor", "item_200") is None

    zabbix.hosts, zabbix.items, zabbix.triggers = hosts, items, triggers
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id(hass, entry, "sensor", "item_200")).state == "12.5"
