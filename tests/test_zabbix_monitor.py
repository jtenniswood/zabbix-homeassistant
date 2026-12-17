"""Exercise the integration through a real Home Assistant config entry."""

from http import HTTPStatus
from unittest.mock import AsyncMock, PropertyMock, patch

import pytest
from aiohttp import ClientConnectionError, ClientSession
from homeassistant import config_entries
from homeassistant.components.config import device_registry as device_registry_api
from homeassistant.components.sensor import async_rounded_state
from homeassistant.const import (
    EVENT_STATE_CHANGED,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry, entity_registry, translation

from custom_components.zabbix_monitor.const import DOMAIN
from custom_components.zabbix_monitor.metadata import SensorMetadata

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
        self.groups = [
            {"groupid": "2", "name": "NAS"},
            {"groupid": "4", "name": "Network"},
        ]
        self.host_groups = {"100": "2", "900": "4"}
        self.trigger_items = {"300": {"200"}, "301": {"900"}}
        self.calls = []
        self.problems = []
        self.events = []
        self.slas = [{"slaid": "50", "name": "Monthly reliability", "slo": "99.9"}]
        self.services = [
            {"serviceid": "91", "name": "Internet"},
            {"serviceid": "92", "name": "Backup"},
        ]
        self.sli = {
            "periods": [{"period_from": "1764547200", "period_to": "1767225600"}],
            "serviceids": ["92", "91"],
            "sli": [
                [
                    {"uptime": 1, "downtime": 5, "sli": 98.0, "error_budget": -52},
                    {"uptime": 80, "downtime": 2, "sli": 99.8, "error_budget": -12},
                ]
            ],
        }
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
                self.calls.append((call, json["params"]))
                rpc["result"] = (
                    self.sli
                    if call == "sla.getsli"
                    else self.get_rows(call, json["params"])
                )

        response.json.return_value = rpc
        return response

    def get_rows(self, call, params):
        """Apply the Zabbix filters that affect this fixture."""
        rows = {
            "host.get": self.hosts,
            "hostgroup.get": self.groups,
            "item.get": self.items,
            "trigger.get": self.triggers,
            "problem.get": self.problems,
            "event.get": self.events,
            "sla.get": self.slas,
            "service.get": self.services,
        }[call]
        if groups := params.get("groupids"):
            if call == "trigger.get":
                rows = [
                    row
                    for row in rows
                    if any(
                        self.host_groups.get(host["hostid"]) in groups
                        for host in row["hosts"]
                    )
                ]
            else:
                rows = [
                    row for row in rows if self.host_groups.get(row["hostid"]) in groups
                ]
        if "hostids" in params:
            ids = params["hostids"]
            if call in {"host.get", "item.get"}:
                rows = [row for row in rows if row["hostid"] in ids]
            elif call == "trigger.get":
                rows = [
                    row
                    for row in rows
                    if any(host["hostid"] in ids for host in row["hosts"])
                ]
        if ids := params.get("itemids"):
            if call == "trigger.get":
                rows = [
                    row
                    for row in rows
                    if self.trigger_items[row["triggerid"]].intersection(ids)
                ]
            else:
                rows = [row for row in rows if row["itemid"] in ids]
        if tags := params.get("tags"):
            [tag] = tags
            rows = [
                row
                for row in rows
                if tag["tag"] in (item_tags := row.get("tags", {}))
                and (tag["operator"] == 4 or item_tags[tag["tag"]] == tag["value"])
            ]
        if ids := params.get("eventids"):
            rows = [row for row in rows if row["eventid"] in ids]
        if eventid_from := params.get("eventid_from"):
            rows = [row for row in rows if int(row["eventid"]) >= int(eventid_from)]
        if params.get("sortfield") == "eventid":
            rows = sorted(
                rows,
                key=lambda row: int(row["eventid"]),
                reverse=params.get("sortorder") == "DESC",
            )
        return [
            {key: row[key] for key in params["output"] if key in row}
            | ({"hosts": row["hosts"]} if "selectHosts" in params else {})
            | (
                {
                    "items": [
                        {key: reading[key] for key in params["selectItems"]}
                        for reading in self.items
                        if reading["itemid"]
                        in self.trigger_items.get(row["triggerid"], ())
                    ]
                }
                if "selectItems" in params
                else {}
            )
            | (
                {
                    "tags": [
                        {"tag": tag, "value": value}
                        for tag, value in row.get("tags", {}).items()
                    ]
                }
                if params.get("selectTags")
                else {}
            )
            | (
                {"valuemap": row.get("valuemap", [])}
                if params.get("selectValueMap")
                else {}
            )
            for row in rows[: params.get("limit")]
        ]


@pytest.fixture
def zabbix():
    """Route HTTP requests to the simulated Zabbix server."""
    server = FakeZabbix()
    original_request = ClientSession._request

    async def request(session, method, url, **kwargs):
        if str(url) == ENDPOINT:
            return await server.request(method, url, **kwargs)
        return await original_request(session, method, url, **kwargs)

    with patch.object(ClientSession, "_request", request):
        yield server


async def configure(hass: HomeAssistant, *, mode="full", **settings):
    """Submit the integration's UI form."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**SETTINGS, **settings}
    )
    if result["type"] is FlowResultType.FORM and result["step_id"] == "scope":
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["step_id"] == "machines"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "import_mode": mode,
                **(
                    {"empty_action": "wait"}
                    if "empty_action" in result["data_schema"].schema
                    else {}
                ),
            },
        )
        assert result["step_id"] == "preview"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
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
    with patch("custom_components.zabbix_monitor.api.INVENTORY_INTERVAL", 0):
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
    zabbix.denied_method = "item.get"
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
    with patch("custom_components.zabbix_monitor.api.INVENTORY_INTERVAL", 0):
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
    with patch("custom_components.zabbix_monitor.api.INVENTORY_INTERVAL", 0):
        await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id(hass, entry, "sensor", "item_200")).state == "12.5"


async def test_filter_preview_and_options_keep_existing_ids(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Preview the actual filtered import and preserve IDs when editing it."""
    zabbix.hosts.append({"hostid": "900", "name": "Router"})
    zabbix.items.append(item("900", hostid="900"))
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": "user"})
    result = await flow.async_configure(result["flow_id"], SETTINGS)
    assert result["step_id"] == "scope"
    assert set(result["data_schema"].schema) == {"host_groups"}
    result = await flow.async_configure(
        result["flow_id"], {"host_groups": ["2"]}
    )
    assert result["step_id"] == "machines"
    selector = result["data_schema"].schema["host_ids"]
    assert [row["value"] for row in selector.config["options"]] == ["100"]
    result = await flow.async_configure(result["flow_id"], {"import_mode": "full"})
    assert result["step_id"] == "preview"
    preview = result["description_placeholders"]
    assert preview["hosts"] == "1"
    assert "Item 202" in preview["devices"]
    assert "Router" not in preview["devices"]
    assert not hass.config_entries.async_entries(DOMAIN)
    assert any(
        method == "item.get" and params.get("groupids") == ["2"] and "tags" not in params
        for method, params in zabbix.calls
    )
    result = await flow.async_configure(
        result["flow_id"], {"preview_action": "edit_filters"}
    )
    assert result["step_id"] == "scope"
    assert set(result["data_schema"].schema) == {"host_groups"}
    result = await flow.async_configure(
        result["flow_id"], {"host_groups": ["2"]}
    )
    assert result["step_id"] == "machines"
    selector = result["data_schema"].schema["host_ids"]
    assert [row["value"] for row in selector.config["options"]] == ["100"]
    result = await flow.async_configure(result["flow_id"], {"import_mode": "full"})
    result = await flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    entry = result["result"]
    numeric = entity_id(hass, entry, "sensor", "item_200")
    assert numeric and hass.states.get(numeric).state == "12.5"
    assert entity_id(hass, entry, "sensor", "item_202") is not None
    assert entity_id(hass, entry, "sensor", "item_900") is None

    zabbix.calls.clear()
    await entry.runtime_data.async_refresh()
    assert len(zabbix.calls) == 2
    assert "900" not in zabbix.calls[0][1]["itemids"]

    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "scope"
    assert set(result["data_schema"].schema) == {"host_groups"}
    result = await options.async_configure(
        result["flow_id"], {"host_groups": []}
    )
    result = await options.async_configure(result["flow_id"], {})
    assert result["step_id"] == "preview"
    await options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    assert entity_id(hass, entry, "sensor", "item_200") == numeric
    assert entity_id(hass, entry, "sensor", "item_900") is not None


async def test_host_group_listing_is_optional(hass: HomeAssistant, zabbix: FakeZabbix):
    """Allow read-only roles without hostgroup.get to import their visible items."""
    zabbix.denied_method = "hostgroup.get"
    assert (await configure(hass))["type"] is FlowResultType.CREATE_ENTRY


async def test_sample_freshness_and_last_connection(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Keep server connection and measurement time separate, including during outages."""
    from datetime import UTC, datetime, timedelta

    old_sample = datetime(2025, 6, 15, tzinfo=UTC)
    clock = old_sample + timedelta(hours=1)
    zabbix.items[0]["lastclock"] = str(int(old_sample.timestamp()))
    with patch(
        "custom_components.zabbix_monitor.coordinator.dt_util.utcnow",
        return_value=clock,
    ):
        entry = (await configure(hass))["result"]
        source = entity_id(hass, entry, "sensor", "item_200")
        last_poll = entity_id(hass, entry, "sensor", "diagnostic_last_poll")
        assert (
            hass.states.get(source).attributes["zabbix_last_measured"]
            == old_sample.isoformat()
        )
        assert hass.states.get(last_poll).state == clock.isoformat()

        await load_saved_options(hass, entry, age_limits={"200": 2})
        stale = entity_id(hass, entry, "binary_sensor", "stale_200")
        assert hass.states.get(stale).state == STATE_OFF

    clock += timedelta(hours=2)
    with patch(
        "custom_components.zabbix_monitor.coordinator.dt_util.utcnow",
        return_value=clock,
    ):
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(stale).state == STATE_ON
        assert hass.states.get(last_poll).state == clock.isoformat()

    zabbix.offline = True
    await entry.runtime_data.async_refresh()
    assert hass.states.get(source).state == STATE_UNAVAILABLE
    assert hass.states.get(last_poll).state == clock.isoformat()


def incident(event_id, *, value="1", clock="100", recovery="0", suppressed="0"):
    """Return the shared Zabbix event and problem fields."""
    return {
        "eventid": event_id,
        "objectid": "300",
        "name": "Storage down",
        "clock": clock,
        "severity": "4",
        "acknowledged": "0",
        "suppressed": suppressed,
        "value": value,
        "r_eventid": recovery,
    }


async def load_saved_options(hass, entry, **options):
    """Reload an entry with settings saved by an earlier integration version."""
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


async def test_incident_overview_short_outage_and_cursor(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Catch a problem that opened and recovered between polls once."""
    zabbix.events = [incident("400", suppressed="1")]
    zabbix.problems = list(zabbix.events)
    entry = (await configure(hass))["result"]
    await load_saved_options(hass, entry, import_incidents=True)
    overview = entity_id(hass, entry, "sensor", "incidents_open")
    unacknowledged = entity_id(hass, entry, "sensor", "incidents_unacknowledged")
    severity = entity_id(hass, entry, "sensor", "incidents_severity")
    activity = entity_id(hass, entry, "event", "event_incidents")
    assert hass.states.get(overview).state == "0"
    assert hass.states.get(activity).state == STATE_UNKNOWN

    seen = []
    counts_at_delivery = []

    @callback
    def on_state(event):
        if event.data["entity_id"] == activity and (state := event.data["new_state"]):
            if state.attributes.get("event_type"):
                seen.append(state.attributes)
                counts_at_delivery.append(hass.states.get(overview).state)

    hass.bus.async_listen(EVENT_STATE_CHANGED, on_state)
    zabbix.events += [
        incident("401", clock="115", recovery="402"),
        incident("402", value="0", clock="140"),
        incident("403", clock="145"),
    ]
    zabbix.problems = [zabbix.events[0], zabbix.events[-1]]
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert [(event["event_type"], event["problem_id"]) for event in seen] == [
        ("opened", "401"),
        ("recovered", "401"),
        ("opened", "403"),
    ]
    assert seen[1]["duration_seconds"] == 25
    assert counts_at_delivery == ["1", "1", "1"]
    assert hass.states.get(overview).state == "1"
    assert hass.states.get(unacknowledged).state == "1"
    assert hass.states.get(severity).state == "4"
    assert (
        hass.states.get(overview)
        .attributes["problems"][0]["zabbix_url"]
        .endswith("tr_events.php?triggerid=300&eventid=403")
    )

    seen.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    seen.clear()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert not seen

    zabbix.denied_method = "problem.get"
    await entry.runtime_data.async_refresh()
    assert hass.states.get(overview).state == STATE_UNAVAILABLE
    assert hass.states.get(entity_id(hass, entry, "sensor", "item_200")).state == "12.5"


async def test_metrics_only_role(hass: HomeAssistant, zabbix: FakeZabbix):
    """Keep current readings working for a token without trigger access."""
    zabbix.denied_method = "trigger.get"
    entry = (await configure(hass))["result"]
    assert entity_id(hass, entry, "binary_sensor", "trigger_300") is None
    assert hass.states.get(entity_id(hass, entry, "sensor", "item_200")).state == "12.5"


async def test_native_sensor_metadata_and_value_labels(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Use native units and conservative statistics while preserving raw states."""
    zabbix.items = [
        item("200", units="W", lastvalue="17.5"),
        item("201", units="°C"),
        item("202", units="bps"),
        item("203", units="B", key_="vfs.fs.size[/,free]"),
        item("204", units="B", key_="net.if.out[eth0]"),
        item("205", units="kWh"),
        item("206", units="kWh") | {"tags": {"ha_state_class": "total_increasing"}},
        item("207", units="", value_type="3", lastvalue="1")
        | {
            "valuemap": {
                "mappings": [{"type": "0", "value": "1", "newvalue": "On battery"}]
            }
        },
    ]
    entry = (await configure(hass))["result"]

    def attrs(item_id):
        return hass.states.get(
            entity_id(hass, entry, "sensor", f"item_{item_id}")
        ).attributes

    assert attrs("200")["device_class"] == "power"
    assert attrs("200")["state_class"] == "measurement"
    assert attrs("201")["device_class"] == "temperature"
    assert attrs("202")["unit_of_measurement"] == "bit/s"
    assert attrs("202")["device_class"] == "data_rate"
    assert attrs("203")["state_class"] == "measurement"
    assert attrs("204")["device_class"] == "data_size"
    assert attrs("204")["unit_of_measurement"] == "B"
    assert "state_class" not in attrs("204")
    assert attrs("205")["device_class"] == "energy"
    assert "state_class" not in attrs("205")
    assert attrs("206")["state_class"] == "total_increasing"
    assert attrs("207")["zabbix_display_value"] == "On battery"
    assert hass.states.get(entity_id(hass, entry, "sensor", "item_207")).state == "1"


@pytest.mark.parametrize("existing", [False, True])
async def test_filesystem_defaults_to_gigabytes(
    hass: HomeAssistant, zabbix: FakeZabbix, existing: bool
):
    """Use GB for filesystem bytes and honor a user's choice of TB."""
    zabbix.items = [
        item(
            "200",
            name="FS [/]: Space: Used",
            key_="vfs.fs.dependent.size[/,used]",
            units="B",
            value_type="3",
            lastvalue="163972055040",
        ),
        item("201", key_="vfs.fs.size[/,free]", units="B", lastvalue="500000000"),
        item("202", key_="vfs.fs.dependent.size[/,pused]", units="%"),
        item("203", key_="vfs.fs.size[/,total]", units="TB", lastvalue="2"),
    ]
    if existing:
        with patch("custom_components.zabbix_monitor.sensor.FILESYSTEM_SPACE_KEYS", ()):
            entry = (await configure(hass))["result"]
        used = entity_id(hass, entry, "sensor", "item_200")
        assert hass.states.get(used).attributes["unit_of_measurement"] == "B"
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    else:
        entry = (await configure(hass))["result"]
        used = entity_id(hass, entry, "sensor", "item_200")

    for item_id, unit, value in (
        ("200", "GB", 163.97205504),
        ("201", "GB", 0.5),
        ("202", "%", 12.5),
        ("203", "TB", 2),
    ):
        state = hass.states.get(entity_id(hass, entry, "sensor", f"item_{item_id}"))
        assert state.attributes["unit_of_measurement"] == unit
        assert float(state.state) == pytest.approx(value)

    assert async_rounded_state(hass, used, hass.states.get(used)) == "164"
    entity_registry.async_get(hass).async_update_entity_options(
        used, "sensor", {"unit_of_measurement": "TB"}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get(used)
    assert state.attributes["unit_of_measurement"] == "TB"
    assert float(state.state) == pytest.approx(0.16397205504)


async def test_resource_percentage_names(hass: HomeAssistant, zabbix: FakeZabbix):
    """Show usage for native and inverted readings while keeping entity IDs."""
    readings = [
        ("system.cpu.util", "CPU utilisation", "CPU usage", "4", 4),
        (
            "vfs.fs.dependent.size[/,pused]",
            "Disk utilisation",
            "Disk usage (/)",
            "13",
            13,
        ),
        ("vm.memory.size[pavailable]", "Available memory", "Memory usage", "75", 25),
        ("vm.memory.util", "Memory utilization", "Memory usage", "25", 25),
        (
            'vfs.fs.size["/data,backup",pfree]',
            "Free space",
            "Disk usage (/data,backup)",
            "67",
            33,
        ),
        ("system.cpu.util[,idle]", "CPU idle time", "CPU usage", "96", 4),
        ("system.cpu.util[0,idle]", "Core idle time", "CPU usage (core 0)", "90", 10),
        ("system.cpu.util[0,user]", "CPU user time", "CPU user time", "4", 4),
        ("vfs.fs.dependent.inode[/,pfree]", "Free inodes", "Inode usage (/)", "90", 10),
        ("system.swap.size[,pfree]", "Free swap", "Swap usage", "100", 0),
        (
            'vmware.hv.datastore.size[url,host,"data,backup",pfree]',
            "Free datastore space",
            "Datastore usage (data,backup)",
            "73",
            27,
        ),
    ]
    zabbix.items = [
        item(str(i), key_=key, name=name, lastvalue=value)
        for i, (key, name, _, value, _) in enumerate(readings, 200)
    ]

    with patch(
        "custom_components.zabbix_monitor.api.sensor_name",
        side_effect=lambda name, key, unit: name,
    ):
        entry = (await configure(hass))["result"]
    sensors = [
        entity_id(hass, entry, "sensor", f"item_{i}")
        for i in range(200, 200 + len(readings))
    ]
    registry = entity_registry.async_get(hass)
    registry.async_update_entity(sensors[1], name="Root storage")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    for sensor, (_, _, label, _, expected) in zip(sensors, readings, strict=True):
        assert registry.async_get(sensor).original_name == label
        state = hass.states.get(sensor)
        assert float(state.state) == expected
        if label == "Disk usage (/)":
            assert state.attributes["unit_of_measurement"] == "%"
            assert state.attributes["zabbix_disk_used_percent"] == 13
            assert async_rounded_state(hass, sensor, state) == "13"
        else:
            assert "zabbix_disk_used_percent" not in state.attributes
    assert registry.async_get(sensors[1]).name == "Root storage"


async def test_manual_capacity_polls_the_matching_total(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Calculate used bytes without importing an unselected total as an entity."""
    zabbix.items = [
        item(
            "200", key_='vfs.fs.size["/data,backup",free]', units="B", lastvalue="500000000"
        ),
        item(
            "201", key_='vfs.fs.size["/data,backup"]', units="B", lastvalue="2000000000"
        ),
        item("202", key_="vfs.fs.size[/,total]", units="B", lastvalue="8000000000"),
    ]
    entry = (await configure(hass))["result"]
    state_id = entity_id(hass, entry, "sensor", "item_200")
    await load_saved_options(
        hass,
        entry,
        import_mode="manual",
        manual_entities={"100": ["item_200"]},
    )
    state = hass.states.get(state_id)
    assert state.attributes["friendly_name"].endswith("Disk space used (/data,backup)")
    assert state.attributes["unit_of_measurement"] == "GB"
    assert float(state.state) == pytest.approx(1.5)
    assert set(entry.runtime_data.data.items) == {"200"}

    zabbix.calls.clear()
    zabbix.items[1]["state"] = "1"
    await entry.runtime_data.async_refresh()
    assert hass.states.get(state_id).state == STATE_UNKNOWN
    [polled] = [
        params["itemids"]
        for method, params in zabbix.calls
        if method == "item.get" and "itemids" in params
    ]
    assert set(polled) == {"200", "201"}


async def test_trigger_labels(hass: HomeAssistant, zabbix: FakeZabbix):
    """Apply sentence case to existing labels and preserve user overrides."""
    zabbix.hosts[0]["host"] = "hermes"
    labels = [
        ("hermes: CPU Utilisation Over 90%", "CPU utilisation over 90%"),
        ("Office NAS: memory Available under 10%", "Memory available under 10%"),
        (
            "{HOST.NAME1}: Root Disk /Data Utilisation Over 90%",
            "Root disk /Data utilisation over 90%",
        ),
        ("Linux: PostgreSQL Connection Lost", "Linux: PostgreSQL connection lost"),
        ("Disk C: Space Low", "Disk C: space low"),
    ]
    zabbix.triggers = [
        {**zabbix.triggers[0], "triggerid": str(i), "description": description}
        for i, (description, _) in enumerate(labels, 300)
    ]
    with patch(
        "custom_components.zabbix_monitor.api.trigger_name",
        side_effect=lambda description, host_names: description,
    ):
        entry = (await configure(hass))["result"]
    ids = [
        entity_id(hass, entry, "binary_sensor", f"trigger_{i}")
        for i in range(300, 300 + len(labels))
    ]
    registry = entity_registry.async_get(hass)
    registry.async_update_entity(ids[1], name="My memory warning")

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    for entity, (_, expected) in zip(ids, labels, strict=True):
        assert registry.async_get(entity).original_name == expected
        assert hass.states.get(entity).state == STATE_ON
    assert registry.async_get(ids[1]).name == "My memory warning"


async def test_resource_icons(hass: HomeAssistant, zabbix: FakeZabbix):
    """Show resource icons and let Home Assistant signal active problems."""
    keys_and_icons = {
        "system.cpu.util": "mdi:cpu-64-bit",
        "vfs.fs.dependent.size[/,pused]": "mdi:harddisk",
        "vm.memory.size[pavailable]": "mdi:memory",
        "system.uptime": "mdi:timer-outline",
        "custom.reading": None,
    }
    zabbix.items = [
        item(str(i), key_=key) for i, key in enumerate(keys_and_icons, 200)
    ]
    zabbix.triggers = [
        {**zabbix.triggers[0], "triggerid": str(i), "value": "0"}
        for i in range(300, 305)
    ]
    zabbix.trigger_items = {
        "300": {"200"},
        "301": {"201"},
        "302": {"202"},
        "303": {"203"},
        "304": {"200", "201"},
    }
    entry = (await configure(hass))["result"]
    trigger_ids = [
        entity_id(hass, entry, "binary_sensor", f"trigger_{i}") for i in range(300, 305)
    ]
    for i, icon in enumerate(keys_and_icons.values(), 200):
        reading_id = entity_id(hass, entry, "sensor", f"item_{i}")
        assert hass.states.get(reading_id).attributes.get("icon") == icon
        assert hass.states.get(trigger_ids[i - 200]).attributes.get("icon") == icon

    zabbix.triggers[0]["value"] = "1"
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    problem = hass.states.get(trigger_ids[0])
    assert problem.state == STATE_ON
    assert problem.attributes["device_class"] == "problem"
    assert "icon" not in problem.attributes

    registry = entity_registry.async_get(hass)
    registry.async_update_entity(trigger_ids[0], icon="mdi:star")
    await hass.async_block_till_done()
    assert hass.states.get(trigger_ids[0]).attributes["icon"] == "mdi:star"


async def test_uptime_defaults_to_days(hass: HomeAssistant, zabbix: FakeZabbix):
    """Update existing uptime sensors and let users select another duration unit."""
    zabbix.items = [
        item(
            "200",
            name="Uptime",
            key_="system.uptime",
            units="uptime",
            lastvalue="911252",
        ),
        item("201", key_="system.uptime[sysUpTime.0]", units="s", lastvalue="86400"),
        item("202", key_="custom.uptime", units="uptime", lastvalue="43200"),
        item("203", key_="icmppingsec", units="s", lastvalue="0.5"),
    ]
    with patch(
        "custom_components.zabbix_monitor.sensor.sensor_metadata",
        side_effect=lambda unit, key, tags, numeric: SensorMetadata(unit),
    ):
        entry = (await configure(hass))["result"]
    uptime = entity_id(hass, entry, "sensor", "item_200")
    assert hass.states.get(uptime).attributes["unit_of_measurement"] == "uptime"
    assert float(hass.states.get(uptime).state) == 911252

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    for item_id, formatted in (("200", "11"), ("201", "1"), ("202", "0")):
        sensor_id = entity_id(hass, entry, "sensor", f"item_{item_id}")
        state = hass.states.get(sensor_id)
        assert state.attributes["device_class"] == "duration"
        assert state.attributes["unit_of_measurement"] == "d"
        assert async_rounded_state(hass, sensor_id, state) == formatted
    assert entity_id(hass, entry, "sensor", "item_200") == uptime
    latency = entity_id(hass, entry, "sensor", "item_203")
    assert hass.states.get(latency).attributes["unit_of_measurement"] == "s"

    entity_registry.async_get(hass).async_update_entity_options(
        uptime, "sensor", {"unit_of_measurement": "h"}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get(uptime)
    assert state.attributes["unit_of_measurement"] == "h"
    assert float(state.state) == pytest.approx(911252 / 3600)


@pytest.mark.parametrize(
    ("key", "unit", "default_precision", "initial_display"),
    [
        ("vfs.fs.dependent.inode[/,pused]", "%", 1, "99.5"),
        ("vfs.fs.dependent.size[/,pused]", "%", 1, "99.5"),
        ("system.cpu.util", "%", 1, "99.5"),
        ("vm.memory.util", "%", 1, "99.5"),
        ("icmppingsec", "s", None, "99.527318"),
        ("custom.numeric", "", None, "99.527318"),
    ],
)
async def test_numeric_display_precision(
    hass: HomeAssistant,
    zabbix: FakeZabbix,
    key: str,
    unit: str,
    default_precision: int | None,
    initial_display: str,
):
    """Update an existing sensor's display default and retain its exact state."""
    zabbix.items = [item("200", key_=key, units=unit, lastvalue="99.527318")]
    with patch(
        "custom_components.zabbix_monitor.sensor.ZabbixItemSensor.suggested_display_precision",
        new_callable=PropertyMock,
        return_value=default_precision,
    ):
        entry = (await configure(hass))["result"]
    sensor = entity_id(hass, entry, "sensor", "item_200")
    assert async_rounded_state(hass, sensor, hass.states.get(sensor)) == initial_display

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get(sensor)
    assert state.state == "99.527318"
    assert async_rounded_state(hass, sensor, state) == "100"

    entity_registry.async_get(hass).async_update_entity_options(
        sensor, "sensor", {"display_precision": 2}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert async_rounded_state(hass, sensor, hass.states.get(sensor)) == "99.53"


async def test_host_rename_and_retirement(hass: HomeAssistant, zabbix: FakeZabbix):
    """Keep stable registry IDs and allow deliberate removal of a retired host."""
    from custom_components.zabbix_monitor import async_remove_config_entry_device

    entry = (await configure(hass))["result"]
    numeric = entity_id(hass, entry, "sensor", "item_200")
    device_id = entity_registry.async_get(hass).async_get(numeric).device_id
    registry = device_registry.async_get(hass)
    registry.async_update_device(device_id, name_by_user="My NAS")

    zabbix.hosts[0]["name"] = "Renamed NAS"
    with patch("custom_components.zabbix_monitor.api.INVENTORY_INTERVAL", 0):
        await entry.runtime_data.async_refresh()
    device = registry.async_get(device_id)
    assert device.name == "Renamed NAS"
    assert device.name_by_user == "My NAS"
    assert entity_id(hass, entry, "sensor", "item_200") == numeric

    zabbix.hosts.clear()
    zabbix.offline = True
    await entry.runtime_data.async_refresh()
    assert not await async_remove_config_entry_device(hass, entry, device)

    zabbix.offline = False
    with patch("custom_components.zabbix_monitor.api.INVENTORY_INTERVAL", 0):
        await entry.runtime_data.async_refresh()
    assert hass.states.get(numeric).state == STATE_UNAVAILABLE
    assert await async_remove_config_entry_device(hass, entry, device)
    await hass.async_block_till_done()


@pytest.mark.parametrize("discover_machines", [False, True])
async def test_delete_machine_from_integration_page(
    hass: HomeAssistant, zabbix: FakeZabbix, hass_ws_client, discover_machines: bool
):
    """Persist UI deletion and allow the machine to be selected again."""
    zabbix.hosts.append({"hostid": "900", "name": "Router"})
    zabbix.items.append(item("900", hostid="900"))
    entry = (await configure(hass))["result"]
    if discover_machines:
        options = dict(entry.options)
        options.pop("host_ids")
        hass.config_entries.async_update_entry(entry, options=options)
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    entities = entity_registry.async_get(hass)
    devices = device_registry.async_get(hass)
    machine = entities.async_get(entity_id(hass, entry, "sensor", "item_200"))
    other = entities.async_get(entity_id(hass, entry, "sensor", "item_900"))
    connection = entities.async_get(
        entity_id(hass, entry, "sensor", "diagnostic_last_poll")
    )

    client = await hass_ws_client(hass)
    device_registry_api.async_setup(hass)
    remove_command = (
        {"type": "config/device_registry/remove"}
        if hasattr(device_registry_api, "websocket_remove_device")
        else {
            "type": "config/device_registry/remove_config_entry",
            "config_entry_id": entry.entry_id,
        }
    )
    for msg_id, device_id, success in (
        (1, connection.device_id, False),
        (2, machine.device_id, True),
    ):
        await client.send_json(
            {
                "id": msg_id,
                **remove_command,
                "device_id": device_id,
            }
        )
        result = await client.receive_json()
        assert result["success"] is success, result

    await hass.async_block_till_done()
    assert devices.async_get(machine.device_id) is None
    assert entities.async_get(machine.entity_id) is None
    assert hass.states.get(machine.entity_id) is None
    assert devices.async_get(connection.device_id)
    assert devices.async_get(other.device_id)
    assert hass.states.get(other.entity_id).state == "12.5"

    if discover_machines:
        assert "host_ids" not in entry.options
        zabbix.hosts.append({"hostid": "901", "name": "New machine"})
        zabbix.items.append(item("901", hostid="901"))
        with patch("custom_components.zabbix_monitor.api.INVENTORY_INTERVAL", 0):
            await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        assert entity_id(hass, entry, "sensor", "item_901")
    else:
        assert entry.options["host_ids"] == ["900"]

    assert "100" not in entry.runtime_data.data.hosts
    assert devices.async_get(machine.device_id) is None

    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {})
    assert flow["step_id"] == "machines"
    machine_selector = next(
        key for key in flow["data_schema"].schema if key == "host_ids"
    )
    assert "100" not in machine_selector.default()
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"host_ids": ["100", "900"], "import_mode": "full"}
    )
    assert flow["step_id"] == "preview"
    await hass.config_entries.options.async_configure(flow["flow_id"], {})
    await hass.async_block_till_done()
    assert "excluded_host_ids" not in entry.options
    assert hass.states.get(entity_id(hass, entry, "sensor", "item_200")).state == "12.5"


async def test_diagnostics_omit_connection_and_reading_data(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Expose configuration and poll counts without including private identifiers."""
    import json

    from custom_components.zabbix_monitor.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    entry = (await configure(hass))["result"]
    data = await async_get_config_entry_diagnostics(hass, entry)
    assert data["server_version"] == "8.0"
    assert data["counts"]["items"] == 5
    assert data["poll"]["last_success"]
    assert data["poll"]["duration_ms"] >= 0
    serialized = json.dumps(data)
    for private in (
        TOKEN,
        FRONTEND,
        "Office NAS",
        "item[200]",
        "Disk is full",
        "A" * 400,
    ):
        assert private not in serialized


async def test_service_availability_current_period_and_budget(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Use the service order Zabbix returns and preserve a negative error budget."""
    entry = (await configure(hass))["result"]
    await load_saved_options(
        hass,
        entry,
        service_levels={
            "50": {
                "name": "Monthly reliability",
                "services": {"91": "Internet", "92": "Backup"},
            }
        },
    )
    assert any(
        method == "sla.getsli"
        and params == {"slaid": "50", "serviceids": ["91", "92"], "periods": 1}
        for method, params in zabbix.calls
    )

    availability = entity_id(hass, entry, "sensor", "sla_50_91_availability")
    budget = entity_id(hass, entry, "sensor", "sla_50_91_budget")
    assert hass.states.get(availability).state == "99.8"
    assert async_rounded_state(hass, availability, hass.states.get(availability)) == "100"
    assert hass.states.get(availability).attributes["service_level_objective"] == 99.9
    assert (
        hass.states.get(availability).attributes["period_start"]
        == "2025-12-01T00:00:00+00:00"
    )
    assert float(hass.states.get(budget).state) == -12
    assert hass.states.get(budget).attributes["unit_of_measurement"] == "s"

    zabbix.denied_method = "sla.getsli"
    with patch(
        "custom_components.zabbix_monitor.service_levels.monotonic", return_value=1e12
    ):
        await entry.runtime_data.async_refresh()
    assert hass.states.get(availability).state == STATE_UNAVAILABLE
    assert hass.states.get(entity_id(hass, entry, "sensor", "item_200")).state == "12.5"


async def test_fresh_reading_does_not_emit_transient_stale_alert(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Evaluate the age limit against the sample returned by the current poll."""
    from datetime import UTC, datetime, timedelta

    old_sample = datetime(2025, 6, 15, tzinfo=UTC)
    zabbix.items[0]["lastclock"] = str(int(old_sample.timestamp()))
    initial_poll = old_sample + timedelta(hours=1)
    with patch(
        "custom_components.zabbix_monitor.coordinator.dt_util.utcnow",
        return_value=initial_poll,
    ):
        entry = (await configure(hass))["result"]
        await load_saved_options(hass, entry, age_limits={"200": 2})

    stale_id = entity_id(hass, entry, "binary_sensor", "stale_200")
    assert hass.states.get(stale_id).state == STATE_OFF
    alerts = []

    @callback
    def track_alerts(event):
        if event.data["entity_id"] == stale_id:
            new_state = event.data["new_state"]
            if new_state is not None and new_state.state == STATE_ON:
                alerts.append(new_state)

    hass.bus.async_listen(EVENT_STATE_CHANGED, track_alerts)
    next_poll = old_sample + timedelta(hours=3)
    zabbix.items[0]["lastclock"] = str(int(next_poll.timestamp()))
    with patch(
        "custom_components.zabbix_monitor.coordinator.dt_util.utcnow",
        return_value=next_poll,
    ):
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

    assert hass.states.get(stale_id).state == STATE_OFF
    assert not alerts


async def test_summary_picks_key_readings_and_groups_serious_problems(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Keep Summary compact and derive health independently of selected items."""
    zabbix.hosts.append({"hostid": "900", "name": "Router"})
    zabbix.items = [
        item("200", key_="system.cpu.util[,idle]", lastvalue="95"),
        item("201", key_="system.cpu.util[1,user]"),
        item("202", key_="vfs.fs.size[/home,free]", units="B"),
        item("203", key_="vfs.fs.size[/,free]", units="B", lastvalue="3000000000"),
        item("204", key_="vm.memory.size[pavailable]"),
        item("205", key_="temperature", units="°C"),
        item("206", key_="last_backup", value_type="1", lastvalue="OK")
        | {"tags": {"ha_summary": "yes"}},
        item("207", key_="vfs.fs.size[/,total]", units="B", lastvalue="4000000000"),
        item("900", hostid="900", key_="icmpping"),
        item("901", hostid="900", key_="icmppingsec", units="s"),
        item("902", hostid="900", key_="icmppingloss"),
        item("903", hostid="900", key_="raw.alert.log", value_type="2"),
    ]
    zabbix.triggers.append(
        {
            **zabbix.triggers[0],
            "triggerid": "301",
            "priority": "3",
            "hosts": [{"hostid": "900"}],
        }
    )

    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": "user"})
    result = await flow.async_configure(result["flow_id"], SETTINGS)
    result = await flow.async_configure(result["flow_id"], {})
    result = await flow.async_configure(result["flow_id"], {"import_mode": "summary"})
    assert result["step_id"] == "preview"
    assert result["description_placeholders"]["attention"] == "2"
    assert result["description_placeholders"]["numeric"] == "8"
    assert result["description_placeholders"]["text"] == "1"
    assert result["description_placeholders"]["triggers"] == "0"
    result = await flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.options["import_mode"] == "summary"

    assert set(entry.runtime_data.data.items) == {
        "200",
        "203",
        "204",
        "206",
        "capacity_free_amount_203",
        "capacity_used_percent_203",
        "900",
        "901",
        "902",
    }
    cpu = entity_id(hass, entry, "sensor", "item_200")
    disk = entity_id(hass, entry, "sensor", "item_203")
    assert float(hass.states.get(cpu).state) == 5
    assert hass.states.get(disk).attributes["unit_of_measurement"] == "GB"
    assert float(hass.states.get(disk).state) == 1
    disk_pct = entity_id(hass, entry, "sensor", "item_capacity_used_percent_203")
    assert float(hass.states.get(disk_pct).state) == 25
    free_id = entity_id(hass, entry, "sensor", "item_capacity_free_amount_203")
    free_state = hass.states.get(free_id)
    assert free_state.attributes["friendly_name"].endswith("Disk space free (/)")
    assert free_state.attributes["unit_of_measurement"] == "GB"
    assert float(free_state.state) == 3
    assert entity_id(hass, entry, "binary_sensor", "trigger_300") is None
    nas_health = entity_id(hass, entry, "binary_sensor", "attention_100")
    router_health = entity_id(hass, entry, "binary_sensor", "attention_900")
    health_entry = entity_registry.async_get(hass).async_get(nas_health)
    assert health_entry.original_name == "Health"
    assert health_entry.translation_key == "health"
    labels = await translation.async_get_translations(hass, "en", "entity", {DOMAIN})
    state_key = f"component.{DOMAIN}.entity.binary_sensor.health.state"
    assert labels[f"{state_key}.off"] == "Healthy"
    assert labels[f"{state_key}.on"] == "Unhealthy"
    assert hass.states.get(nas_health).state == STATE_ON
    assert hass.states.get(router_health).state == STATE_ON

    zabbix.triggers[0]["value"] = "0"
    zabbix.calls.clear()
    await entry.runtime_data.async_refresh()
    assert hass.states.get(nas_health).state == STATE_OFF
    assert hass.states.get(router_health).state == STATE_OFF
    [polled] = [
        params["itemids"] for method, params in zabbix.calls if method == "item.get"
    ]
    assert set(polled) == {"200", "203", "204", "206", "207", "900", "901", "902"}

    zabbix.items[7]["state"] = "1"
    await entry.runtime_data.async_refresh()
    assert float(hass.states.get(free_id).state) == 3
    assert hass.states.get(disk).state == STATE_UNKNOWN

    zabbix.denied_method = "trigger.get"
    await entry.runtime_data.async_refresh()
    assert hass.states.get(nas_health).state == STATE_UNKNOWN
    assert hass.states.get(router_health).state == STATE_UNKNOWN


@pytest.mark.parametrize(
    ("mode", "unit", "value", "total", "expected"),
    [
        ("free", "MB", 0, None, 0),
        ("available", "MB", 1250, None, 1.25),
        ("used", "B", 1_000_000_000, 4_000_000_000, 3),
        ("pused", "%", 25, None, None),
    ],
)
async def test_summary_disk_space_free_sources(
    hass: HomeAssistant, zabbix: FakeZabbix, mode, unit, value, total, expected
):
    """Use a matching capacity input or a reported free amount by itself."""
    zabbix.items = [
        item("200", key_=f"vfs.fs.size[/,{mode}]", units=unit, lastvalue=str(value)),
        item(
            "201", key_="vfs.fs.size[/other,total]", units="B", lastvalue="9000000000"
        ),
    ]
    if total is not None:
        zabbix.items.append(
            item("202", key_="vfs.fs.size[/,total]", units="B", lastvalue=str(total))
        )
    entry = (await configure(hass, mode="summary"))["result"]
    free_id = entity_id(hass, entry, "sensor", "item_capacity_free_amount_200")
    if expected is None:
        assert free_id is None
    else:
        state = hass.states.get(free_id)
        assert state.attributes["unit_of_measurement"] == "GB"
        assert float(state.state) == expected
        if mode in {"available", "free"}:
            assert entity_id(hass, entry, "sensor", "item_200") is None


async def test_summary_excludes_zabbix_agent_availability(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Hide previously imported agent availability unless explicitly selected."""
    zabbix.hosts.append({"hostid": "900", "name": "Router"})
    zabbix.items = [
        item("200", key_="zabbix[host,agent,available]"),
        item("201", hostid="900", key_="zabbix[host,agent,available]")
        | {"tags": {"ha_summary": "yes"}},
        item("202", hostid="900", key_="icmpping"),
    ]
    entry = (await configure(hass))["result"]
    registry = entity_registry.async_get(hass)
    agent_sensors = [
        entity_id(hass, entry, "sensor", f"item_{item_id}")
        for item_id in ("200", "201")
    ]
    assert all(hass.states.get(sensor_id) is not None for sensor_id in agent_sensors)

    await load_saved_options(hass, entry, import_mode="summary")

    assert set(entry.runtime_data.data.items) == {"202"}
    for sensor_id in agent_sensors:
        assert registry.async_get(sensor_id).hidden_by is (
            entity_registry.RegistryEntryHider.INTEGRATION
        )

    await load_saved_options(hass, entry, summary_extras={"100": ["item_200"]})

    assert set(entry.runtime_data.data.items) == {"200", "202"}
    assert registry.async_get(agent_sensors[0]).hidden_by is None


@pytest.mark.parametrize(
    ("expected_keys", "other_keys"),
    [
        (
            (
                "icmpping",
                "system.cpu.util",
                "vm.memory.util",
                "vfs.fs.size[/,pused]",
            ),
            (
                "icmppingsec",
                "icmppingloss",
                "system.cpu.util[0,user]",
                "system.cpu.util[,idle]",
                "vm.memory.size[pavailable]",
                "vfs.fs.dependent.size[/,pfree]",
                "vfs.fs.size[/data,pfree]",
            ),
        ),
        (
            (
                "vmware.hv.status[url,host]",
                "vmware.hv.cpu.usage.perf[url,host]",
                "vmware.hv.memory.used[url,host]",
                "vmware.hv.datastore.size[url,host,datastore,pfree]",
            ),
            (
                "icmpping",
                "icmppingsec",
                "vmware.hv.cpu.usage[url,host]",
                "vmware.hv.datastore.size[url,host,datastore]",
                "vmware.vm.cpu.usage[url,guest]",
            ),
        ),
    ],
)
async def test_summary_prioritizes_hypervisor_health_and_resources(
    hass: HomeAssistant, zabbix: FakeZabbix, expected_keys, other_keys
):
    """Prefer core host readings over diagnostic, guest, and redundant metrics."""
    zabbix.hosts[0]["name"] = "Hypervisor"
    zabbix.items = [
        item(str(item_id), key_=key)
        for item_id, key in enumerate((*other_keys, *expected_keys), start=200)
    ]

    entry = (await configure(hass, mode="summary"))["result"]
    assert {item.key for item in entry.runtime_data.data.items.values()} == set(
        expected_keys
    )
    for reading in entry.runtime_data.data.items.values():
        sensor_id = entity_id(hass, entry, "sensor", f"item_{reading.id}")
        expected = "87.5" if reading.key.endswith(",pfree]") else "12.5"
        assert hass.states.get(sensor_id).state == expected
    health_id = entity_id(hass, entry, "binary_sensor", "attention_100")
    assert hass.states.get(health_id).state == STATE_ON


async def test_summary_pairs_vmware_capacity_for_the_same_guest_and_volume(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Pair guest memory and filesystem readings without matching another resource."""
    readings = (
        ("vmware.vm.memory.size.usage.guest[url,guest]", "B", 3_000_000_000),
        ("vmware.vm.memory.size[url,guest]", "B", 8_000_000_000),
        ("vmware.vm.vfs.fs.size[url,guest,/,pfree]", "%", 75),
        ("vmware.vm.vfs.fs.size[url,guest,/,total]", "B", 40_000_000_000),
        ("vmware.vm.vfs.fs.size[url,guest,/data,used]", "B", 99_000_000_000),
        ("vmware.vm.vfs.fs.size[url,other,/,used]", "B", 99_000_000_000),
        ("vmware.vm.memory.size[url,other]", "B", 16_000_000_000),
    )
    zabbix.items = [
        item(str(index), key_=key, units=unit, lastvalue=str(value))
        for index, (key, unit, value) in enumerate(readings, 200)
    ]

    entry = (await configure(hass, mode="summary"))["result"]
    expected = {
        "200": ("Memory used", "GB", 3),
        "capacity_used_percent_200": ("Memory usage", "%", 37.5),
        "202": ("Disk usage (/)", "%", 25),
        "capacity_used_amount_202": ("Disk space used (/)", "GB", 10),
        "capacity_free_amount_202": ("Disk space free (/)", "GB", 30),
    }
    assert entry.runtime_data.data.items.keys() == expected.keys()
    for item_id, (name, unit, value) in expected.items():
        state = hass.states.get(entity_id(hass, entry, "sensor", f"item_{item_id}"))
        assert state.attributes["friendly_name"].endswith(name)
        assert state.attributes["unit_of_measurement"] == unit
        assert float(state.state) == value

    zabbix.items[3]["state"] = "1"
    await entry.runtime_data.async_refresh()
    amount = entity_id(hass, entry, "sensor", "item_capacity_used_amount_202")
    free = entity_id(hass, entry, "sensor", "item_capacity_free_amount_202")
    assert hass.states.get(amount).state == STATE_UNKNOWN
    assert hass.states.get(free).state == STATE_UNKNOWN
    zabbix.items.pop(3)
    await entry.runtime_data.async_refresh()
    assert hass.states.get(amount).state == STATE_UNKNOWN
    assert "capacity_used_amount_202" in entry.runtime_data.data.items


async def test_proxmox_summary_pairs_guest_capacity(hass: HomeAssistant, zabbix: FakeZabbix):
    """Show native guest pairs and derive legacy percentages where sizes exist."""
    readings = (
        ("proxmox_ve.node.qemu.memory.usage[node/pve-a,100]", "B", 4_000_000_000),
        ("proxmox_ve.node.qemu.memory.utilization[node/pve-a,100]", "%", 50),
        ("proxmox_ve.node.lxc.disk.usage[node/pve-a,101]", "B", 12_600_000_000),
        ("proxmox_ve.node.lxc.disk.utilization[node/pve-a,101]", "%", 31.5),
        ("proxmox.qemu.mem[qemu/102]", "B", 2_000_000_000),
        ("proxmox.qemu.maxmem[qemu/102]", "B", 8_000_000_000),
        ("proxmox.qemu.diskread[qemu/102]", "Bps", 500),
        ("proxmox_ve.node.lxc.disk.maxdisk[node/pve-a,101]", "B", 40_000_000_000),
    )
    zabbix.items = [
        item(str(index), key_=key, units=unit, lastvalue=str(value))
        for index, (key, unit, value) in enumerate(readings, 200)
    ]
    entry = (await configure(hass, mode="summary"))["result"]
    expected = {
        "200": ("pve-a VM 100 RAM used", "GB", 4),
        "201": ("pve-a VM 100 RAM usage", "%", 50),
        "202": ("pve-a LXC 101 disk used", "GB", 12.6),
        "203": ("pve-a LXC 101 disk usage", "%", 31.5),
        "204": ("VM 102 RAM used", "GB", 2),
        "100_zabbix_monitor.proxmox.guest_percent.proxmox.qemu.mem[qemu/102]": (
            "VM 102 RAM usage", "%", 25,
        ),
        "100_zabbix_monitor.proxmox.storage_free.proxmox_ve.node.lxc.disk.usage[node/pve-a,101]": (
            "pve-a LXC 101 disk free",
            "GB",
            27.4,
        ),
    }
    assert entry.runtime_data.data.items.keys() == expected.keys()
    for item_id, (name, unit, value) in expected.items():
        sensor = entity_id(hass, entry, "sensor", f"item_{item_id}")
        state = hass.states.get(sensor)
        assert state.attributes["friendly_name"].endswith(name)
        assert state.attributes["unit_of_measurement"] == unit
        assert float(state.state) == pytest.approx(value)
        assert async_rounded_state(hass, sensor, state) == f"{value:.0f}"


@pytest.mark.parametrize("mode", ["summary", "full"])
async def test_legacy_proxmox_node_and_cluster_utilization(
    hass: HomeAssistant, zabbix: FakeZabbix, mode: str
):
    """Import every node and pool and use capacity-weighted cluster memory."""
    zabbix.hosts[0]["name"] = "Proxmox"
    data = [
        ("cpu[pve-a]", "%", 0),
        ("cpu[pve-b]", "%", 60),
        ("memused[pve-a]", "B", 800),
        ("memtotal[pve-a]", "B", 1000),
        ("memused[pve-b]", "B", 900),
        ("memtotal[pve-b]", "B", 3000),
        ("netin[pve-a]", "bps", 400),
        ("netin[pve-b]", "bps", 600),
        ("online[pve-a]", "", 1),
        ("online[pve-b]", "", 1),
        ("rootused[pve-a]", "B", 20),
        ("roottotal[pve-a]", "B", 50),
        ("disk[pve-a,local]", "B", 20),
        ("maxdisk[pve-a,local]", "B", 50),
        ('disk["pve-b","local"]', "B", 30),
        ('maxdisk["pve-b","local"]', "B", 100),
    ]
    zabbix.items = [
        item(str(item_id), key_=f"proxmox.node.{key}", units=unit, lastvalue=str(value))
        for item_id, (key, unit, value) in enumerate(data, 200)
    ]
    zabbix.items.append(item("990", key_="proxmox.qemu.cpu[100]"))

    entry = (await configure(hass, mode=mode))["result"]
    readings = {row.key: row for row in entry.runtime_data.data.items.values()}
    raw_keys = {
        f"proxmox.node.{key}"
        for key, _, _ in data
        if mode == "full" or key.startswith(("cpu[", "memused[", "rootused[", "disk["))
    }
    assert raw_keys <= readings.keys()
    if mode == "summary":
        assert "100" not in entry.runtime_data.data.attention
        assert {
            key for key in readings if key.startswith("proxmox.node.")
        } == raw_keys
        assert "zabbix_monitor.proxmox.cluster.netin" not in readings
        root = "zabbix_monitor.proxmox.storage_free.proxmox.node.rootused[pve-a]"
        pool = 'zabbix_monitor.proxmox.storage_free.proxmox.node.disk["pve-b","local"]'
        assert readings[root].value == 30
        assert readings[pool].value == 70
    else:
        assert not any(
            key.startswith("zabbix_monitor.proxmox.storage_free.") for key in readings
        )
    assert ("proxmox.qemu.cpu[100]" in readings) == (mode == "full")

    aggregate_ids = {}
    expected = {
        "cluster.cpu": 30,
        "cluster.memory": 42.5,
        "cluster.memory.used": 1700,
        "memory[pve-a]": 80,
        "memory[pve-b]": 30,
        "root[pve-a]": 40,
        "storage[pve-a,local]": 40,
        "storage[pve-b,local]": 30,
    }
    if mode == "full":
        expected["cluster.netin"] = 1000
    for key, value in expected.items():
        reading = readings[f"zabbix_monitor.proxmox.{key}"]
        assert reading.value == value
        sensor_id = entity_id(hass, entry, "sensor", f"item_{reading.id}")
        display_value = (
            value / 1_000_000_000
            if key == "cluster.memory.used" and mode == "summary"
            else value
        )
        state = hass.states.get(sensor_id)
        assert float(state.state) == pytest.approx(display_value)
        if reading.unit == "%":
            assert async_rounded_state(hass, sensor_id, state) == f"{value:.0f}"
        aggregate_ids[key] = sensor_id
    if mode == "full":
        assert (
            hass.states.get(aggregate_ids["cluster.netin"]).attributes[
                "unit_of_measurement"
            ]
            == "bit/s"
        )

    # An omitted reading and then an offline node must not silently shrink the cluster.
    cpu_b = zabbix.items.pop(1)
    await entry.runtime_data.async_refresh()
    assert hass.states.get(aggregate_ids["cluster.cpu"]).state == STATE_UNAVAILABLE
    assert float(hass.states.get(aggregate_ids["cluster.memory"]).state) == 42.5

    zabbix.items.append(cpu_b)
    online_b = next(
        row for row in zabbix.items if row["key_"] == "proxmox.node.online[pve-b]"
    )
    online_b["lastvalue"] = "0"
    await entry.runtime_data.async_refresh()
    assert hass.states.get(aggregate_ids["cluster.memory"]).state == STATE_UNAVAILABLE
    assert (
        hass.states.get(aggregate_ids["storage[pve-b,local]"]).state
        == STATE_UNAVAILABLE
    )
    assert float(hass.states.get(aggregate_ids["storage[pve-a,local]"]).state) == 40

    online_b["lastvalue"] = "1"
    await entry.runtime_data.async_refresh()
    assert float(hass.states.get(aggregate_ids["cluster.cpu"]).state) == 30


async def test_proxmox_summary_previews_native_cluster_and_node_readings(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Preview native CPU and used capacity alongside calculated free space."""
    keys = (
        "cluster.cpu.utilization",
        "cluster.memory.utilization",
        "cluster.storage.utilization",
        "node.cpu[node/pve-a]",
        "node.cpu[node/pve-b]",
        "node.mem.utilization[node/pve-a]",
        "node.storage.utilization[node/pve-a,local]",
        "storage.utilization[shared]",
    )
    excluded = (
        "cluster.nodes",
        "cluster.nodes.online",
        "cluster.nodes.offline",
        "cluster.cpu.count",
        "cluster.quorum.status",
        "cluster.memory.total",
        "node.cpu.max[node/pve-a]",
        "node.disk.smart[node/pve-a,/dev/sda]",
        "node.maxmem[node/pve-a]",
        "node.status[node/pve-a]",
        "node.uptime[node/pve-a]",
        "node.qemu.cpu[node/pve-a,100]",
        "storage.free[shared]",
        "storage.total[shared]",
    )
    zabbix.items = [
        item(str(item_id), key_=f"proxmox_ve.{key}", name=key)
        for item_id, key in enumerate(keys + excluded, 200)
    ]
    capacities = (
        (
            "990",
            "cluster.storage.used",
            "Cluster storage used",
            2_500_000_000_000,
            2.5,
            "TB",
        ),
        ("991", "node.mem[node/pve-a]", "pve-a RAM used", 25_500_000_000, 25.5, "GB"),
        ("992", "node.disk[node/pve-a]", "pve-a disk used", 12_000_000_000, 12.0, "GB"),
    )
    zabbix.items.extend(
        item(item_id, key_=f"proxmox_ve.{key}", units="B", lastvalue=str(value))
        for item_id, key, _, value, _, _ in capacities
    )
    zabbix.items.extend(
        [
            item(
                "993",
                key_="proxmox_ve.cluster.storage.total",
                units="B",
                lastvalue="3000000000000",
            ),
            item(
                "994",
                key_="proxmox_ve.node.maxdisk[node/pve-a]",
                units="B",
                lastvalue="30000000000",
            ),
        ]
    )
    free_storage = {
        "cluster.storage.used": ("Cluster storage free", 500),
        "node.disk[node/pve-a]": ("pve-a disk free", 18),
    }

    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": "user"})
    result = await flow.async_configure(result["flow_id"], SETTINGS)
    result = await flow.async_configure(result["flow_id"], {})
    result = await flow.async_configure(result["flow_id"], {"import_mode": "summary"})
    assert result["description_placeholders"]["numeric"] == str(
        len(keys) + len(capacities) + len(free_storage)
    )
    preview = result["description_placeholders"]["devices"]
    assert "pve-a RAM used" in preview
    assert "pve-a disk free" in preview
    assert "Health" not in preview
    assert "cluster.nodes" not in preview
    result = await flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    entry = result["result"]
    readings = {row.key: row for row in entry.runtime_data.data.items.values()}
    assert readings.keys() == {
        *(f"proxmox_ve.{key}" for key in (*keys, *(row[1] for row in capacities))),
        *(
            f"zabbix_monitor.proxmox.storage_free.proxmox_ve.{key}"
            for key in free_storage
        ),
    }
    for key, (name, expected) in free_storage.items():
        reading = readings[f"zabbix_monitor.proxmox.storage_free.proxmox_ve.{key}"]
        state = hass.states.get(entity_id(hass, entry, "sensor", f"item_{reading.id}"))
        assert state.attributes["friendly_name"].endswith(name)
        assert state.attributes["unit_of_measurement"] == "GB"
        assert float(state.state) == expected
    for item_id, key, name, _, expected, unit in capacities:
        assert readings[f"proxmox_ve.{key}"].name == name
        state = hass.states.get(entity_id(hass, entry, "sensor", f"item_{item_id}"))
        assert float(state.state) == expected
        assert state.attributes["unit_of_measurement"] == unit
        assert state.attributes["friendly_name"].endswith(name)

    registry = entity_registry.async_get(hass)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "import_mode": "full"}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    count_id = entity_id(hass, entry, "sensor", f"item_{200 + len(keys)}")
    assert registry.async_get(count_id).hidden_by is None
    old_health = registry.async_get_or_create(
        "binary_sensor", DOMAIN, f"{entry.entry_id}_attention_100", config_entry=entry
    )

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "import_mode": "summary"}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert registry.async_get(old_health.entity_id) is None
    assert (
        registry.async_get(count_id).hidden_by
        is entity_registry.RegistryEntryHider.INTEGRATION
    )


async def test_summary_derives_mac_memory_percentage(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Use macOS memory sizes to match the Linux percentage in Summary."""
    zabbix.hosts = [
        {"hostid": "100", "name": "Mac"},
        {"hostid": "900", "name": "Linux"},
    ]
    zabbix.items = [
        item("200", key_="vm.memory.size[available]", units="B", lastvalue="401"),
        item("201", key_="vm.memory.size[total]", units="B", lastvalue="1000"),
        item("202", hostid="900", key_="vm.memory.size[pavailable]", lastvalue="40.1"),
        item("203", hostid="900", key_="vm.memory.size[available]", units="B", lastvalue="401"),
        item("204", hostid="900", key_="vm.memory.size[total]", units="B", lastvalue="1000"),
    ]

    entry = (await configure(hass, mode="summary"))["result"]
    mac = entity_id(hass, entry, "sensor", "item_memory_available_percent_200")
    linux = entity_id(hass, entry, "sensor", "item_202")
    for sensor_id in (mac, linux):
        state = hass.states.get(sensor_id)
        assert state.attributes["friendly_name"].endswith("Memory usage")
        assert state.attributes["unit_of_measurement"] == "%"
        assert float(state.state) == pytest.approx(59.9)
        assert async_rounded_state(hass, sensor_id, state) == "60"
    for item_id in ("200", "203"):
        amount = entity_id(hass, entry, "sensor", f"item_{item_id}")
        state = hass.states.get(amount)
        assert state.attributes["friendly_name"].endswith("Memory used")
        assert state.attributes["unit_of_measurement"] == "GB"
        assert float(state.state) == pytest.approx(599 / 1_000_000_000)
    assert entity_id(hass, entry, "sensor", "item_201") is None
    [polled] = [
        params["itemids"]
        for method, params in zabbix.calls
        if method == "item.get" and "itemids" in params
    ]
    assert set(polled) == {"200", "201", "202", "203", "204"}

    zabbix.items[1]["lastvalue"] = "0"
    await entry.runtime_data.async_refresh()
    assert hass.states.get(mac).state == STATE_UNKNOWN
    zabbix.items[1]["lastvalue"] = "500"
    await entry.runtime_data.async_refresh()
    assert float(hass.states.get(mac).state) == pytest.approx(19.8)

    await load_saved_options(hass, entry, import_mode="full")
    registry = entity_registry.async_get(hass)
    assert (
        registry.async_get(mac).hidden_by is entity_registry.RegistryEntryHider.INTEGRATION
    )
    raw = entity_id(hass, entry, "sensor", "item_200")
    assert hass.states.get(raw).attributes["unit_of_measurement"] == "GB"
    assert float(hass.states.get(raw).state) == pytest.approx(99 / 1_000_000_000)


async def test_summary_previews_removals_and_keeps_per_device_extras(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Preview removals and delete excluded entities only after applying."""
    zabbix.hosts.append({"hostid": "900", "name": "Router"})
    zabbix.items[0]["key_"] = "system.cpu.util"
    zabbix.items.append(item("900", hostid="900", key_="router.uptime"))
    entry = (await configure(hass))["result"]
    hass.config_entries.async_update_entry(entry, options={})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.selection is None

    primary = entity_id(hass, entry, "sensor", "item_200")
    extra_nas = entity_id(hass, entry, "sensor", "item_202")
    extra_router = entity_id(hass, entry, "sensor", "item_900")
    removed = entity_id(hass, entry, "sensor", "item_203")
    alarm = entity_id(hass, entry, "binary_sensor", "trigger_300")
    registry = entity_registry.async_get(hass)
    registry.async_update_entity(extra_nas, name="My custom log")
    registry.async_update_entity(
        removed, hidden_by=entity_registry.RegistryEntryHider.INTEGRATION
    )
    user_hidden = entity_id(hass, entry, "sensor", "item_201")
    registry.async_update_entity(
        user_hidden, hidden_by=entity_registry.RegistryEntryHider.USER
    )

    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(result["flow_id"], {})
    result = await options.async_configure(
        result["flow_id"], {"import_mode": "summary"}
    )
    preview = result["description_placeholders"]
    assert preview["removed_count"] == "6"
    assert all(
        entity in preview["removed_entities"]
        for entity in (extra_nas, extra_router, removed, alarm)
    )
    assert primary not in preview["removed_entities"]
    assert entry.options == {}

    for host, extras in (("100", ["item_202", "trigger_300"]), ("900", ["item_900"])):
        result = await options.async_configure(
            result["flow_id"], {"preview_action": "choose_entities"}
        )
        result = await options.async_configure(result["flow_id"], {"host": host})
        [selector] = result["data_schema"].schema.values()
        choices = {row["value"] for row in selector.config["options"]}
        assert ("item_202" in choices) == (host == "100")
        assert ("item_900" in choices) == (host == "900")
        result = await options.async_configure(
            result["flow_id"], {"extra_entities": extras}
        )

    preview = result["description_placeholders"]
    assert preview["removed_count"] == "3"
    assert removed in preview["removed_entities"]
    assert all(
        entity not in preview["removed_entities"]
        for entity in (extra_nas, extra_router, alarm)
    )
    assert hass.states.get(removed).state == "0"
    assert entry.options == {}

    await options.async_configure(result["flow_id"], {"preview_action": "apply"})
    await hass.async_block_till_done()
    assert entry.options["summary_extras"] == {
        "100": ["item_202", "trigger_300"],
        "900": ["item_900"],
    }
    assert entity_id(hass, entry, "sensor", "item_200") == primary
    assert registry.async_get(extra_nas).name == "My custom log"
    assert hass.states.get(extra_router).state == "12.5"
    assert hass.states.get(alarm).state == STATE_ON
    assert registry.async_get(removed) is None
    assert registry.async_get(user_hidden) is None
    assert hass.states.get(removed) is None

    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(result["flow_id"], {})
    result = await options.async_configure(result["flow_id"], {"import_mode": "full"})
    assert result["description_placeholders"]["removed_count"] == "2"
    await options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    assert entity_id(hass, entry, "sensor", "item_203") == removed
    assert hass.states.get(removed).state == "0"
    assert registry.async_get(removed).hidden_by is None
    assert (
        registry.async_get(user_hidden).hidden_by
        is entity_registry.RegistryEntryHider.USER
    )


async def test_summary_honors_item_tag_scope(hass: HomeAssistant, zabbix: FakeZabbix):
    """Keep hosts outside the tag scope out of the Summary."""
    zabbix.items[0]["tags"] = {"homeassistant": "yes", "ha_summary": "yes"}
    entry = (await configure(hass, mode="summary"))["result"]
    zabbix.hosts.append({"hostid": "900", "name": "Router"})
    zabbix.items.append(item("900", hostid="900", key_="icmpping"))
    await load_saved_options(
        hass,
        entry,
        host_ids=["100", "900"],
        tag_name="homeassistant",
        tag_value="yes",
    )
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    selector = result["data_schema"].schema["customize_host"]
    assert selector.config["options"] == [{"value": "100", "label": "Office NAS"}]
    for step in ("machines", "preview"):
        result = await options.async_configure(result["flow_id"], {})
        assert result["step_id"] == step
    await options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    assert entry.options["tag_name"] == "homeassistant"
    assert entry.options["tag_value"] == "yes"
    assert entry.options["host_ids"] == ["100", "900"]
    assert entity_id(hass, entry, "binary_sensor", "attention_900") is None
    assert (
        hass.states.get(entity_id(hass, entry, "binary_sensor", "attention_100")).state
        == STATE_ON
    )


async def test_tagged_incidents_require_trigger_visibility(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Distinguish an unreadable incident scope from a genuinely empty one."""
    zabbix.items[0]["tags"] = {"room": "office"}
    entry = (await configure(hass))["result"]
    zabbix.problems = [incident("400")]
    await load_saved_options(hass, entry, import_incidents=True, tag_name="room")
    overview = entity_id(hass, entry, "sensor", "incidents_open")
    reading = entity_id(hass, entry, "sensor", "item_200")
    assert hass.states.get(overview).state == "1"

    zabbix.denied_method = "trigger.get"
    await entry.runtime_data.async_refresh()
    assert hass.states.get(overview).state == STATE_UNAVAILABLE
    assert hass.states.get(reading).state == "12.5"

    zabbix.denied_method = None
    await entry.runtime_data.async_refresh()
    assert hass.states.get(overview).state == "1"

    zabbix.triggers.clear()
    await entry.runtime_data.async_refresh()
    assert hass.states.get(overview).state == "0"


async def test_diagnostics_during_setup_retry(hass: HomeAssistant, zabbix: FakeZabbix):
    """Keep diagnostics downloadable when a connection cannot start."""
    from custom_components.zabbix_monitor.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    entry = (await configure(hass))["result"]
    zabbix.offline = True
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY
    data = await async_get_config_entry_diagnostics(hass, entry)
    assert data["entry_state"] == "setup_retry"


async def test_configure_preserves_saved_settings(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Editing the entity selection preserves settings saved by earlier versions."""
    entry = (await configure(hass))["result"]
    saved = {
        "age_limits": {"200": 2},
        "import_incidents": True,
        "hide_suppressed": False,
        "service_levels": {
            "50": {"name": "Monthly reliability", "services": {"91": "Internet"}}
        },
    }
    await load_saved_options(hass, entry, **saved)
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    assert result["step_id"] == "scope"
    result = await options.async_configure(result["flow_id"], {})
    result = await options.async_configure(result["flow_id"], {"import_mode": "manual"})
    result = await options.async_configure(
        result["flow_id"], {"extra_entities": ["item_200"]}
    )
    assert "Item 200 stale" in result["description_placeholders"]["devices"]
    await options.async_configure(result["flow_id"], {"preview_action": "apply"})
    await hass.async_block_till_done()
    assert entry.options["import_mode"] == "manual"
    assert {key: entry.options[key] for key in saved} == saved


async def test_manual_import_setup_and_management(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Create only checked entities and retain their IDs when editing the selection."""
    zabbix.items[0]["key_"] = "icmpping"
    zabbix.hosts.append({"hostid": "900", "name": "Router"})
    zabbix.items.append(item("900", hostid="900"))

    async def choose(flow, result, host, choices):
        result = await flow.async_configure(
            result["flow_id"], {"preview_action": "choose_entities"}
        )
        result = await flow.async_configure(result["flow_id"], {"host": host})
        return await flow.async_configure(
            result["flow_id"], {"extra_entities": choices}
        )

    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": "user"})
    result = await flow.async_configure(result["flow_id"], SETTINGS)
    result = await flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "machines"
    result = await flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "extra_entities"
    assert result["description_placeholders"]["host"] == "Office NAS"
    result = await flow.async_configure(
        result["flow_id"], {"extra_entities": ["trigger_300"]}
    )
    assert result["description_placeholders"]["host"] == "Router"
    result = await flow.async_configure(
        result["flow_id"], {"extra_entities": ["item_900"]}
    )
    assert result["step_id"] == "preview"
    assert result["description_placeholders"]["devices"] == (
        "**Office NAS (100)**\n- Disk is full\n\n**Router (900)**\n- Item 900"
    )
    assert result["description_placeholders"]["numeric"] == "1"
    assert result["description_placeholders"]["triggers"] == "1"
    assert result["description_placeholders"]["attention"] == "0"
    assert not hass.config_entries.async_entries(DOMAIN)
    result = await flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.options["import_mode"] == "manual"
    reading = entity_id(hass, entry, "sensor", "item_900")
    alarm = entity_id(hass, entry, "binary_sensor", "trigger_300")
    assert hass.states.get(reading).state == "12.5"
    assert hass.states.get(alarm).state == STATE_ON
    assert entity_id(hass, entry, "binary_sensor", "attention_100") is None
    assert entity_id(hass, entry, "sensor", "item_200") is None

    zabbix.items.append(item("910", key_="temperature"))
    zabbix.triggers.append({**zabbix.triggers[0], "triggerid": "310"})
    zabbix.calls.clear()
    with patch("custom_components.zabbix_monitor.api.INVENTORY_INTERVAL", 0):
        await entry.runtime_data.async_refresh()
    assert entity_id(hass, entry, "sensor", "item_910") is None
    assert entity_id(hass, entry, "binary_sensor", "trigger_310") is None
    assert [
        params["itemids"]
        for method, params in zabbix.calls
        if method == "item.get" and "itemids" in params
    ] == [["900"]]

    options = hass.config_entries.options

    async def manage(mode):
        result = await options.async_init(entry.entry_id)
        result = await options.async_configure(result["flow_id"], {})
        result = await options.async_configure(result["flow_id"], {"import_mode": mode})
        while result["step_id"] == "extra_entities":
            result = await options.async_configure(result["flow_id"], {})
        return result

    result = await manage("manual")
    result = await choose(options, result, "900", [])
    assert reading in result["description_placeholders"]["removed_entities"]
    assert alarm not in result["description_placeholders"]["removed_entities"]
    assert hass.states.get(reading).state == "12.5"
    await options.async_configure(result["flow_id"], {"preview_action": "apply"})
    await hass.async_block_till_done()
    registry = entity_registry.async_get(hass)
    assert hass.states.get(reading) is None
    assert registry.async_get(reading) is None

    result = await manage("summary")
    result = await choose(options, result, "100", ["item_202"])
    await options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    result = await manage("manual")
    assert result["description_placeholders"]["triggers"] == "1"
    assert result["description_placeholders"]["text"] == "0"
    result = await choose(options, result, "900", ["item_900"])
    await options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    assert entity_id(hass, entry, "sensor", "item_900") == reading
    assert hass.states.get(reading).state == "12.5"
    assert registry.async_get(reading).hidden_by is None
    assert entry.options["summary_extras"] == {"100": ["item_202"]}


async def test_manual_import_starts_with_summary_sensors_and_extras(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Keep named, selectable Summary results when switching to manual."""
    zabbix.items[0]["key_"] = "system.cpu.util"
    zabbix.items.extend(
        [
            item("210", key_="vfs.fs.size[/,pused]", lastvalue="25"),
            item("211", key_="vfs.fs.size[/,free]", units="B", lastvalue="3000000000"),
            item("212", key_="vfs.fs.size[/,total]", units="B", lastvalue="4000000000"),
            item("213", key_="vfs.fs.size[/,pfree]", lastvalue="75"),
        ]
    )
    entry = (await configure(hass, mode="summary"))["result"]
    await load_saved_options(hass, entry, summary_extras={"100": ["item_202"]})
    registry = entity_registry.async_get(hass)
    free = entity_id(hass, entry, "sensor", "item_capacity_free_amount_211")
    used = entity_id(hass, entry, "sensor", "item_211")
    health = entity_id(hass, entry, "binary_sensor", "attention_100")

    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    fid = result["flow_id"]
    await flow.async_configure(fid, {})
    picker = await flow.async_configure(fid, {"import_mode": "manual"})
    schema = picker["data_schema"]
    defaults = set(schema({})["extra_entities"])
    assert defaults == {
        "item_200",
        "item_202",
        "item_210",
        "item_211",
        "item_capacity_free_amount_211",
        "attention_100",
    }
    [selector] = schema.schema.values()
    labels = {row["value"]: row["label"] for row in selector.config["options"]}
    assert labels["item_200"] == "CPU usage"
    assert labels["item_210"] == "Disk usage (/)"
    assert labels["item_213"].startswith("Disk usage (/) · ")
    assert labels["item_capacity_free_amount_211"] == "Disk space free (/)"
    assert labels["trigger_300"] == "Disk is full"

    selected = sorted(defaults - {"item_210"} | {"trigger_300"})
    preview = await flow.async_configure(fid, {"extra_entities": selected})
    assert "Disk space used" in preview["description_placeholders"]["devices"]
    assert "Disk usage" not in preview["description_placeholders"]["devices"]
    await flow.async_configure(fid, {})
    await hass.async_block_till_done()
    assert entry.options["manual_entities"] == {"100": selected}
    assert entity_id(hass, entry, "sensor", "item_capacity_free_amount_211") == free
    assert float(hass.states.get(free).state) == 3
    assert float(hass.states.get(used).state) == 1
    assert hass.states.get(health).state == STATE_ON
    assert registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_item_210"
    ) is None


async def test_customize_one_machine_from_options(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Open one machine directly and leave another machine's extras selected."""
    zabbix.items[0]["key_"] = "system.cpu.util"
    zabbix.hosts.append({"hostid": "900", "name": "Router"})
    zabbix.items.append(item("900", hostid="900", key_="router.uptime"))
    entry = (await configure(hass, mode="summary"))["result"]
    await load_saved_options(hass, entry, summary_extras={"900": ["item_900"]})
    router = entity_id(hass, entry, "sensor", "item_900")

    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    fid = result["flow_id"]
    picker = await flow.async_configure(fid, {"customize_host": "100"})
    assert picker["step_id"] == "extra_entities"
    assert picker["description_placeholders"]["host"] == "Office NAS"
    preview = await flow.async_configure(fid, {"extra_entities": ["item_202"]})
    assert preview["step_id"] == "preview"
    assert "Office NAS" in preview["description_placeholders"]["devices"]
    assert "Router" not in preview["description_placeholders"]["devices"]
    await flow.async_configure(fid, {})
    await hass.async_block_till_done()
    assert entry.options["import_mode"] == "summary"
    assert entry.options["summary_extras"] == {"100": ["item_202"], "900": ["item_900"]}
    assert hass.states.get(router) is not None
    assert entity_id(hass, entry, "sensor", "item_202") is not None


async def test_import_removals_wait_for_successful_reload(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Retry confirmed cleanup after an outage during the options reload."""
    entry = (await configure(hass))["result"]
    reading = entity_id(hass, entry, "sensor", "item_200")
    alarm = entity_id(hass, entry, "binary_sensor", "trigger_300")
    poll = entity_id(hass, entry, "sensor", "diagnostic_last_poll")
    registry = entity_registry.async_get(hass)
    devices = device_registry.async_get(hass)
    host_device_id = registry.async_get(reading).device_id
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    await options.async_configure(result["flow_id"], {})
    result = await options.async_configure(
        result["flow_id"], {"host_ids": [], "import_mode": "full"}
    )
    assert result["step_id"] == "preview"
    assert reading in result["description_placeholders"]["removed_entities"]
    assert alarm in result["description_placeholders"]["removed_entities"]
    assert poll not in result["description_placeholders"]["removed_entities"]

    zabbix.offline = True
    await options.async_configure(result["flow_id"], {"preview_action": "apply"})
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY
    assert registry.async_get(reading) is not None
    assert registry.async_get(alarm) is not None
    assert devices.async_get(host_device_id) is not None

    zabbix.offline = False
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(reading) is None
    assert registry.async_get(alarm) is None
    assert registry.async_get(poll) is not None
    assert devices.async_get(host_device_id) is None
    assert hass.states.get(reading) is None
    assert hass.states.get(alarm) is None


async def test_deselecting_host_group_removes_device(
    hass: HomeAssistant, zabbix: FakeZabbix
):
    """Apply a narrower group selection to previously imported devices."""
    zabbix.hosts.append({"hostid": "900", "name": "Router"})
    zabbix.items.append(item("900", hostid="900"))
    entry = (await configure(hass))["result"]
    entities = entity_registry.async_get(hass)
    devices = device_registry.async_get(hass)
    nas = entity_id(hass, entry, "sensor", "item_200")
    router = entity_id(hass, entry, "sensor", "item_900")
    alarm = entity_id(hass, entry, "binary_sensor", "trigger_300")
    nas_device_id = entities.async_get(nas).device_id
    router_device_id = entities.async_get(router).device_id
    poll = entity_id(hass, entry, "sensor", "diagnostic_last_poll")
    poll_device_id = entities.async_get(poll).device_id

    zabbix.denied_method = "trigger.get"
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    fid = result["flow_id"]
    machines = await flow.async_configure(fid, {"host_groups": ["4"]})
    assert machines["data_schema"]({})["host_ids"] == ["900"]
    preview = await flow.async_configure(fid, {"import_mode": "summary"})
    assert preview["step_id"] == "preview"
    assert alarm in preview["description_placeholders"]["removed_entities"]
    assert devices.async_get(nas_device_id) is not None

    await flow.async_configure(fid, {"preview_action": "apply"})
    await hass.async_block_till_done()
    assert devices.async_get(nas_device_id) is None
    assert entities.async_get(nas) is None
    assert entities.async_get(alarm) is None
    assert devices.async_get(router_device_id) is not None
    assert devices.async_get(poll_device_id) is not None


async def test_empty_manual_import(hass: HomeAssistant, zabbix: FakeZabbix):
    """Allow a new connection to be saved with no host entities."""
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": "user"})
    result = await flow.async_configure(result["flow_id"], SETTINGS)
    result = await flow.async_configure(result["flow_id"], {})
    result = await flow.async_configure(result["flow_id"], {"host_ids": []})
    assert (
        result["description_placeholders"]["devices"] == "No visible machines selected."
    )
    result = await flow.async_configure(result["flow_id"], {"preview_action": "apply"})
    await hass.async_block_till_done()
    entry = result["result"]
    entries = entity_registry.async_entries_for_config_entry(
        entity_registry.async_get(hass), entry.entry_id
    )
    assert [entity.unique_id for entity in entries] == [
        f"{entry.entry_id}_diagnostic_last_poll"
    ]

    last_success = entry.runtime_data.last_success_at
    zabbix.offline = True
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success
    assert entry.runtime_data.last_success_at == last_success


@pytest.mark.parametrize("mode", ["full", "summary", "manual"])
async def test_selected_machines_limit_preview_and_polling(
    hass: HomeAssistant, zabbix: FakeZabbix, mode
):
    """Deselect a machine in the same group and keep it excluded after reload."""
    zabbix.host_groups["900"] = "2"
    zabbix.hosts.append({"hostid": "900", "name": "Router"})
    zabbix.items.append(item("910", hostid="900", key_="icmpping"))
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": "user"})
    fid = result["flow_id"]
    await flow.async_configure(fid, SETTINGS)
    empty = await flow.async_configure(fid, {"host_groups": ["4"]})
    assert "empty_action" in empty["data_schema"].schema
    assert (await flow.async_configure(fid, {}))["step_id"] == "scope"
    machines = await flow.async_configure(fid, {"host_groups": ["2"]})
    assert machines["data_schema"]({})["host_ids"] == ["100", "900"]
    result = await flow.async_configure(fid, {"host_ids": ["900"], "import_mode": mode})
    if mode == "manual":
        assert result["description_placeholders"]["host"] == "Router"
        result = await flow.async_configure(
            fid, {"extra_entities": ["item_910", "trigger_300"]}
        )
    devices = result["description_placeholders"]["devices"]
    assert (
        "Router (900)" in devices
        and "Item 910" in devices
        and "Office NAS" not in devices
    )
    assert ("Disk is full" in devices) == (mode != "summary")
    assert ("Health" in devices) == (mode == "summary")
    back = await flow.async_configure(fid, {"preview_action": "edit_machines"})
    assert back["data_schema"]({})["host_ids"] == ["900"]
    result = await flow.async_configure(fid, {})
    if mode == "manual":
        result = await flow.async_configure(fid, {})
    assert result["description_placeholders"]["devices"] == devices
    entry = (await flow.async_configure(fid, {"preview_action": "apply"}))["result"]
    await hass.async_block_till_done()
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.options["host_ids"] == ["900"]
    assert set(entry.runtime_data.data.hosts) == {"900"}
    assert set(entry.runtime_data.data.items) == {"910"}
    assert entity_id(hass, entry, "sensor", "item_200") is None
