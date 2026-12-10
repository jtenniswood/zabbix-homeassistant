"""Optional device test using the disposable Zabbix services in zabbix-compose.yml."""

from __future__ import annotations

import asyncio
import json
import os
from struct import pack, unpack
from time import perf_counter

import pytest
from aiohttp import ClientError, ClientSession
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry

from custom_components.zabbix_monitor.const import DOMAIN

LIVE_URL = os.environ.get("ZABBIX_LIVE_URL")
pytestmark = [
    pytest.mark.skipif(
        not LIVE_URL, reason="requires the local Zabbix test containers"
    ),
    pytest.mark.enable_socket,
]
NUMERIC_ITEMS = 60
LOG_ITEMS = 20
HOST = "lab-nas"


class LiveZabbix:
    """Create test data in an isolated Zabbix server."""

    def __init__(self, session: ClientSession) -> None:
        self.session = session
        self.auth: str | None = None
        self.version = (6, 0)

    async def call(self, method, params):
        payload = {"jsonrpc": "2.0", "method": method, "params": params, "id": 1}
        headers = {"Content-Type": "application/json-rpc"}
        if self.auth:
            if self.version >= (7, 2):
                headers["Authorization"] = f"Bearer {self.auth}"
            else:
                payload["auth"] = self.auth
        async with self.session.post(
            LIVE_URL, json=payload, headers=headers
        ) as response:
            response.raise_for_status()
            data = await response.json(content_type=None)
        if "error" in data:
            raise RuntimeError(
                f"{method}: {data['error'].get('data', 'API request denied')}"
            )
        return data["result"]

    async def wait_for_server(self):
        """Wait for database initialization, then authenticate the fixture admin."""
        for _ in range(90):
            try:
                version = await self.call("apiinfo.version", {})
                major, minor, *_ = version.split(".")
                self.version = int(major), int(minor)
                self.auth = await self.call(
                    "user.login", {"username": "Admin", "password": "zabbix"}
                )
            except (ClientError, RuntimeError, TimeoutError, ValueError):
                await asyncio.sleep(2)
            else:
                return
        pytest.fail("Zabbix test containers did not become ready")

    async def provision(self):
        """Create two group scopes, a mixed workload and a genuinely restricted token."""
        public, private = (
            await self.call(
                "hostgroup.create",
                [{"name": "Visible CI hosts"}, {"name": "Hidden CI hosts"}],
            )
        )["groupids"]
        visible, hidden = (
            await self.call(
                "host.create",
                [
                    {"host": HOST, "groups": [{"groupid": public}]},
                    {"host": "private-ci-host", "groups": [{"groupid": private}]},
                ],
            )
        )["hostids"]

        items = [
            {
                "hostid": visible,
                "name": f"Power {index}",
                "key_": f"lab.power[{index}]",
                "type": 2,
                "value_type": 0,
                "units": "W",
                "tags": [{"tag": "homeassistant", "value": "yes"}],
            }
            for index in range(NUMERIC_ITEMS)
        ] + [
            {
                "hostid": visible,
                "name": f"Log {index}",
                "key_": f"lab.log[{index}]",
                "type": 2,
                "value_type": 4,
                "tags": [{"tag": "homeassistant", "value": "yes"}],
            }
            for index in range(LOG_ITEMS)
        ]
        items += [
            {
                "hostid": visible,
                "name": "Ignored",
                "key_": "lab.ignored",
                "type": 2,
                "value_type": 3,
            },
            {
                "hostid": hidden,
                "name": "Private",
                "key_": "lab.private",
                "type": 2,
                "value_type": 3,
            },
        ]
        items[0]["tags"].append({"tag": "ha_summary", "value": "yes"})
        item_ids = (await self.call("item.create", items))["itemids"]
        [trigger] = (
            await self.call(
                "trigger.create",
                {
                    "description": "NAS power elevated",
                    "expression": f"last(/{HOST}/lab.power[0])>42",
                    "priority": 4,
                },
            )
        )["triggerids"]

        rights = "rights" if self.version < (6, 2) else "hostgroup_rights"
        [reader_group] = (
            await self.call(
                "usergroup.create",
                {
                    "name": "Home Assistant read only",
                    rights: [{"id": public, "permission": 2}],
                },
            )
        )["usrgrpids"]
        roles = await self.call(
            "role.get", {"output": ["roleid"], "filter": {"type": "1"}, "limit": 1}
        )
        [reader] = (
            await self.call(
                "user.create",
                {
                    "username": "ha-reader",
                    "passwd": "CI-test-reader-42",
                    "roleid": roles[0]["roleid"],
                    "usrgrps": [{"usrgrpid": reader_group}],
                },
            )
        )["userids"]
        [token_id] = (
            await self.call(
                "token.create", {"name": "Home Assistant CI", "userid": reader}
            )
        )["tokenids"]
        [token] = await self.call("token.generate", [token_id])
        self.auth = token["token"]
        visible_hosts = await self.call("host.get", {"output": ["hostid"]})
        assert [row["hostid"] for row in visible_hosts] == [visible]
        return public, item_ids, trigger, self.auth


async def send_readings(value):
    """Send test samples through the normal Zabbix sender protocol."""
    samples = [
        {"host": HOST, "key": f"lab.power[{index}]", "value": str(value + index)}
        for index in range(NUMERIC_ITEMS)
    ] + [
        {
            "host": HOST,
            "key": f"lab.log[{index}]",
            "value": f"sample {value} " + "L" * 1500,
        }
        for index in range(LOG_ITEMS)
    ]
    packet = json.dumps({"request": "sender data", "data": samples}).encode()
    reader, writer = await asyncio.open_connection("127.0.0.1", 10051)
    try:
        writer.write(b"ZBXD\x01" + pack("<Q", len(packet)) + packet)
        await writer.drain()
        header = await reader.readexactly(13)
        assert header[:5] == b"ZBXD\x01"
        size = unpack("<Q", header[5:])[0]
        response = json.loads(await reader.readexactly(size))
        return f"failed: 0; total: {len(samples)}" in response.get("info", "")
    finally:
        writer.close()
        await writer.wait_closed()


async def wait_for_readings(version, token, item_id, trigger_id, expected):
    """Wait for the history and trigger workers to process a sender batch."""
    async with ClientSession() as session:
        api = LiveZabbix(session)
        api.auth = token
        api.version = version
        for _ in range(30):
            [item] = await api.call(
                "item.get", {"itemids": [item_id], "output": ["lastvalue"]}
            )
            [trigger] = await api.call(
                "trigger.get", {"triggerids": [trigger_id], "output": ["value"]}
            )
            if (
                item["lastvalue"]
                and float(item["lastvalue"]) == expected
                and int(trigger["value"]) == (expected > 42)
            ):
                return
            await asyncio.sleep(1)
    pytest.fail(f"Zabbix had not processed the reading and trigger for {expected}")


async def test_live_device_workload(recorder_mock, hass, enable_custom_integrations):
    """Install through the UI, read real samples, then measure refresh and storage."""
    from pytest_homeassistant.components.recorder.common import (
        async_wait_recording_done,
    )
    from sqlalchemy import text

    async with ClientSession() as session:
        api = LiveZabbix(session)
        await api.wait_for_server()
        group, item_ids, trigger, token = await api.provision()

    for _ in range(40):
        try:
            if await send_readings(45):
                break
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        await asyncio.sleep(2)
    else:
        pytest.fail("Zabbix did not accept the test samples")
    await wait_for_readings(api.version, token, item_ids[0], trigger, 45)

    def recorder_stats():
        with recorder_mock.engine.connect() as db:
            return (
                db.execute(text("SELECT COUNT(*) FROM states")).scalar_one(),
                db.execute(text("PRAGMA page_count")).scalar_one()
                * db.execute(text("PRAGMA page_size")).scalar_one(),
                db.execute(
                    text(
                        "SELECT COUNT(*) FROM state_attributes WHERE shared_attrs LIKE '%zabbix_full_value%'"
                    )
                ).scalar_one(),
            )

    flow = hass.config_entries.flow
    started = perf_counter()
    result = await flow.async_init(DOMAIN, context={"source": "user"})
    result = await flow.async_configure(
        result["flow_id"], {"url": LIVE_URL, "api_token": token, "verify_ssl": True}
    )
    assert result["step_id"] == "scope", result["errors"]
    result = await flow.async_configure(
        result["flow_id"],
        {
            "host_groups": [group],
            "tags": {"tag_name": "homeassistant", "tag_value": "yes"},
        },
    )
    assert result["step_id"] == "machines"
    result = await flow.async_configure(result["flow_id"], {"import_mode": "full"})
    details = result["description_placeholders"]["devices"]
    assert all(
        name in details for name in (HOST, "Power 0", "Log 0", "NAS power elevated")
    )
    assert result["description_placeholders"] == {
        "devices": details,
        "hosts": "1",
        "numeric": str(NUMERIC_ITEMS),
        "text": str(LOG_ITEMS),
        "triggers": "1",
        "attention": "0",
        "removed_count": "0",
        "removed_entities": "",
    }
    result = await flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    first_import = perf_counter() - started
    entry = result["result"]
    registry = entity_registry.async_get(hass)

    def entity(platform, suffix):
        return registry.async_get_entity_id(
            platform, DOMAIN, f"{entry.entry_id}_{suffix}"
        )

    numeric = entity("sensor", f"item_{item_ids[0]}")
    log = entity("sensor", f"item_{item_ids[NUMERIC_ITEMS]}")
    problem = entity("binary_sensor", f"trigger_{trigger}")
    assert hass.states.get(numeric).attributes["state_class"] == "measurement"
    assert float(hass.states.get(numeric).state) == 45
    assert hass.states.get(log).attributes["zabbix_full_value"].startswith("sample 45")
    assert hass.states.get(problem).state == "on"
    assert entity("sensor", f"item_{item_ids[-2]}") is None
    assert entity("sensor", f"item_{item_ids[-1]}") is None

    await async_wait_recording_done(hass)
    first_states, first_bytes, recorded_full_values = await asyncio.to_thread(
        recorder_stats
    )
    assert recorded_full_values == 0
    assert await send_readings(20)
    await wait_for_readings(api.version, token, item_ids[0], trigger, 20)
    started = perf_counter()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    refresh = perf_counter() - started
    assert float(hass.states.get(numeric).state) == 20
    assert hass.states.get(problem).state == "off"
    await async_wait_recording_done(hass)
    updated_states, updated_bytes, recorded_full_values = await asyncio.to_thread(
        recorder_stats
    )
    assert updated_states > first_states
    assert recorded_full_values == 0
    print(
        f"Zabbix {api.version}: {NUMERIC_ITEMS} numeric and {LOG_ITEMS} text items; "
        f"import {first_import:.3f}s; refresh {refresh:.3f}s; "
        f"Recorder change {updated_states - first_states} rows, "
        f"{updated_bytes - first_bytes} allocated bytes after one sample update"
    )

    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"], {"next_step_id": "incidents"}
    )
    await options.async_configure(result["flow_id"], {"import_incidents": True})
    await hass.async_block_till_done()

    assert await send_readings(45)
    await wait_for_readings(api.version, token, item_ids[0], trigger, 45)
    assert await send_readings(20)
    await wait_for_readings(api.version, token, item_ids[0], trigger, 20)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    overview = entity("sensor", "incidents_open")
    assert hass.states.get(overview).state == "0"
    activity = hass.states.get(entity("event", "event_incidents"))
    assert activity.attributes.get("event_type") == "recovered"
    assert activity.attributes["duration_seconds"] >= 0

    # Reconfigure the full import without losing the entities chosen as extras.
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"], {"next_step_id": "import_scope"}
    )
    result = await options.async_configure(result["flow_id"], {})
    result = await options.async_configure(
        result["flow_id"], {"import_mode": "summary"}
    )
    assert result["description_placeholders"]["removed_count"] == str(
        NUMERIC_ITEMS + LOG_ITEMS
    )
    assert f"`{log}`" in result["description_placeholders"]["removed_entities"]
    result = await options.async_configure(
        result["flow_id"], {"preview_action": "choose_entities"}
    )
    [host] = entry.runtime_data.data.hosts
    result = await options.async_configure(result["flow_id"], {"host": host})
    result = await options.async_configure(
        result["flow_id"], {"extra_entities": [f"item_{item_ids[NUMERIC_ITEMS]}"]}
    )
    assert f"`{log}`" not in result["description_placeholders"]["removed_entities"]
    assert result["description_placeholders"]["attention"] == "1"
    await options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    assert set(entry.runtime_data.data.items) == {item_ids[0], item_ids[NUMERIC_ITEMS]}
    assert hass.states.get(log).attributes["zabbix_full_value"].startswith("sample 20")
    assert hass.states.get(problem).state == "unavailable"
    needs_attention = entity("binary_sensor", f"attention_{host}")
    assert hass.states.get(needs_attention).state == "off"
    assert await send_readings(45)
    await wait_for_readings(api.version, token, item_ids[0], trigger, 45)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(needs_attention).state == "on"

    # Keep a single real trigger while dropping all per-host readings.
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"], {"next_step_id": "import_scope"}
    )
    result = await options.async_configure(result["flow_id"], {})
    result = await options.async_configure(result["flow_id"], {"import_mode": "manual"})
    assert result["step_id"] == "extra_entities"
    result = await options.async_configure(
        result["flow_id"], {"extra_entities": [f"trigger_{trigger}"]}
    )
    assert result["description_placeholders"]["numeric"] == "0"
    await options.async_configure(result["flow_id"], {"preview_action": "apply"})
    await hass.async_block_till_done()
    assert not entry.runtime_data.data.items
    assert not entry.runtime_data.data.attention
    assert hass.states.get(problem).state == "on"
    assert hass.states.get(log).state == "unavailable"
    assert hass.states.get(overview).state == "1"
