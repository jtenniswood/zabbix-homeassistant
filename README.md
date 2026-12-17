# Zabbix Monitor for Home Assistant

Bring your Zabbix monitoring into Home Assistant dashboards and automations. **Choose manually** imports just the readings and problem triggers you select. **Summary** shows key readings and, for hosts other than Proxmox, a **Health** sensor. **Full import** makes every eligible reading and trigger an entity. Home Assistant refreshes imported readings every minute.

| Zabbix data | Home Assistant |
| --- | --- |
| Enabled numeric items (CPU load, ping time, disk space, and similar readings) | Numeric sensors with Home Assistant unit conversion where supported |
| Enabled character, text, log, and JSON items | Sensors with the latest reading. For long readings, the state shows a preview and the full reading is available in the `zabbix_full_value` attribute |
| Enabled Zabbix triggers | Problem binary sensors. **On** means Zabbix reports a problem. **Off** means the trigger is OK |

In manual mode, new items and triggers appear in the picker. You decide which ones become entities. Home Assistant marks unsupported items and readings it can no longer retrieve as unavailable. A new item without a sample shows as unknown. A trigger spanning several hosts appears once and lists the visible Zabbix host IDs in its attributes. The integration reads current monitoring data, including web scenario items. Zabbix keeps its historical records, configuration, and binary payloads.

## Requirements

- Home Assistant 2025.12 or later and Zabbix 6.0 or later.
- A Zabbix API token for a user with **Read** access to the host groups you want to see. If the user's role restricts API methods, allow `host.get` and `item.get`. Add `trigger.get` for per-trigger problem sensors.
- A reachable Zabbix frontend URL from your Home Assistant instance. For Zabbix 7.2 and later, any reverse proxy in front of Zabbix must forward the `Authorization` header.

## Installation

[Open Zabbix Monitor in Home Assistant](https://my.home-assistant.io/redirect/hacs_repository/?owner=jtenniswood&repository=zabbix-homeassistant&category=integration), or add `https://github.com/jtenniswood/zabbix-homeassistant` under **Custom repositories** as an **Integration**. On Home Assistant 2026.11 and later, use **Settings → Marketplace**. On earlier versions, use **HACS**.

1. Download **Zabbix Monitor** and restart Home Assistant when prompted.
2. Go to **Settings → Devices & services → Add integration** and select **Zabbix Monitor**.
3. Enter the URL you use to open Zabbix, for example `https://monitoring.example.com/zabbix`. A full URL ending in `api_jsonrpc.php` also works. Enter your API token and keep TLS verification enabled for a trusted HTTPS certificate.
4. Select the **Host groups** you want to browse. Leave the groups blank to see all visible machines.
5. Under **Choose machines**, check the machines or targets to include. With **Choose manually**, you see a sensor checklist for each checked machine in turn. **Summary** picks key readings and adds a **Health** sensor for hosts other than Proxmox. **Full import** includes every eligible reading and problem sensor on the checked machines.
6. Review the sensor names under each machine. You can change machines, groups, or individual choices before selecting **Apply this selection**.
7. Open the integration's **Devices** list. Select a host to see its item sensors and problem sensors.

To change the import later, choose **Configure** on the integration. Host groups select both items and triggers. The group picker requires `hostgroup.get`. When access to it is unavailable, you can still choose from all visible hosts. Home Assistant checks the selected machines for new items every five minutes and updates readings every minute. To add a new machine, check it in **Configure**. Older installations keep discovering new machines automatically until you apply a machine selection. If some hosts are missing, check that those hosts are monitored and that the token's user can see them in Zabbix. Home Assistant will prompt for a replacement token if Zabbix rejects it.

Existing imports that were filtered by an item tag keep that filter when you change their import settings.

To remove a machine from Home Assistant, open its three-dot menu on the Zabbix integration page and choose **Delete**. This removes the machine and its entities from the import. You can add the machine again in **Configure**.

## Updates

Each merge to `main` publishes a numbered release with the install ZIP and release notes. Marketplace and HACS offer the release when they next check for updates. If you added the repository as a link in Marketplace, connect your GitHub account so Marketplace can check for updates. [Home Assistant release and update guide](https://contributors.home-assistant.io/marketplace/guides/releases/)

## Manage individual entities

In **Settings → Devices & services → Zabbix Monitor → Configure**, choose your groups and machines, then select **Choose manually** to edit the sensor checklist for each machine. The preview lists the existing entities that Home Assistant will remove from the entity registry when you apply the new selection and the integration reloads successfully. Devices outside the new machine selection are also removed. Each Zabbix connection still has a **Last successful connection** sensor.

The first time you choose sensors manually for a machine, its Summary sensors and any saved Summary extras are already checked. You can add or remove individual sensors before applying. Later edits start with your saved manual choices.

To edit just one machine in **Summary** or **Choose manually**, open **Configure** and select it under **Customize one machine**. From a Home Assistant device page, select the **Zabbix Monitor** integration link, then **Configure**. In Summary mode, the checklist adds sensors to the machine's automatic ones. In manual mode, it edits the machine's full selection.

## Use a smaller device summary

In **Summary** mode, most monitored hosts get up to four types of readings. Summary prioritizes host status or reachability, overall CPU usage, memory, and disk or datastore space ahead of ping latency and packet loss. For memory and the selected filesystem or datastore, it shows both the amount used and the usage percentage when Zabbix supplies enough data. The selected filesystem or datastore also gets a free-space sensor in GB when Zabbix reports free space directly or supplies total capacity and usage. Add the Zabbix item tag `ha_summary=yes` to give a custom reading priority. Select **Choose entities for a device** from the preview to add readings or individual triggers for that host.

**Health** shows **Unhealthy** when a High or Disaster trigger is active in the configured import scope and **Healthy** when all such triggers are clear. The sensor shows **Unknown** if the token cannot read triggers, or if a serious trigger's state is unknown and no serious problem is currently known.

For an existing installation, go to **Configure** and select **Summary**. Before you apply the change, add any entities your dashboards or automations depend on as extras. You can import a removed entity again by adding it as an extra or switching to **Full import**.

### Proxmox clusters

Select the host that runs **Proxmox VE by HTTP** and choose **Summary**. The device shows CPU usage plus RAM and disk usage for each node, with cluster and storage pool usage where available. Used capacity displays in GB, or TB for cluster storage. Summary also shows RAM for discovered QEMU VMs and RAM and root disk space for LXC containers. When both used and total disk capacity are available, Summary shows free space in GB for nodes, cluster storage, storage pools, and LXC root disks. To see disk space inside a QEMU VM, monitor the guest filesystem with a Zabbix agent. Use **Choose entities for a device** to add readings such as uptime, node counts, quorum, or SMART status. [Zabbix Proxmox template](https://www.zabbix.com/integrations/proxmox)

With the older template, the integration calculates cluster CPU as the average of the reported node percentages and cluster RAM usage as total used RAM divided by total capacity. Derived cluster values require readings from all visible nodes and are unavailable when required readings are missing or a visible node reports offline. The older template tracks storage separately for each node and pool, since shared pools can appear on more than one node.

## Monitor CPU usage on macOS

The macOS Zabbix template reports processor load averages. To add overall CPU usage as a percentage, use the [macOS CPU agent configuration](examples/zabbix/macos-cpu.conf) on the Mac. It samples macOS CPU counters with `iostat` over one second and subtracts the idle percentage from 100. [Zabbix macOS template](https://www.zabbix.com/integrations/macos)

1. Copy `macos-cpu.conf` to the Mac. Add an `Include=/absolute/path/to/macos-cpu.conf` line to the configuration used by the running `zabbix_agentd` service. If that configuration already includes the file through a wildcard, use the existing include. Define `system.cpu.util` once.
2. Test the key using the path to the agent configuration. Expect a number from 0 to 100, such as `[t|8]`. Then restart the Zabbix agent service to load the change.

   ```sh
   zabbix_agentd -c /path/to/zabbix_agentd.conf -t system.cpu.util
   ```

3. In Zabbix, go to **Data collection → Hosts → Items** for the Mac. Create and enable the item with these settings. If the key already exists on the host, use that item.

   | Field | Value |
   | --- | --- |
   | Name | CPU usage |
   | Type | Zabbix agent |
   | Key | `system.cpu.util` |
   | Type of information | Numeric (float) |
   | Units | `%` |
   | Update interval | `1m` |

   Use **Zabbix agent (active)** as the item type if the Mac uses active checks only. Check **Monitoring → Latest data** for the first percentage sample.

4. In Home Assistant, **Summary** and **Full import** discover **CPU usage** on the next inventory refresh, within five minutes. In **Choose manually** mode, select **CPU usage** for the Mac in the integration's **Configure** flow.

## Charts, counters, and value maps

Recognized temperature, power, data-rate, and disk or memory size readings use Home Assistant's native units and measurement statistics. Energy and generic data-size items reserve statistics for a Zabbix item tag named `ha_state_class`. Give the tag a value such as `total_increasing` for an accumulating counter that can reset, or `measurement` for a reading that can move in both directions. Home Assistant's rules for the sensor type determine which state classes are available.

Filesystem space readings reported in bytes default to GB. You can choose TB or another supported unit in Home Assistant's entity settings.

Common resource percentages use labels such as **CPU usage**, **Memory usage**, and **Disk usage (/)**. Home Assistant subtracts recognized idle, free, and available percentages from 100. Free capacity in bytes or inodes is converted when Zabbix also supplies the corresponding total for the same resource. In Full import and Choose manually, readings without a matching total retain their original meaning. Filesystem usage calculated from free capacity can include reserved space.

Numeric sensors display as whole numbers by default (for example, **16%**, **32 GB**, or **11 d**). Home Assistant keeps the full reading for history and automations, and you can choose a different display precision in the entity settings. Existing entities for disk utilization still expose `zabbix_disk_used_percent`. If an automation used a free-space, available-memory, or idle percentage threshold, update it to compare with usage instead. History recorded before the change retains its original values.

Uptime defaults to days. You can choose another duration unit in Home Assistant’s entity settings. If an automation used a numeric uptime threshold in seconds, select seconds for that entity or convert the threshold to days.

Trigger labels use sentence case and omit a leading host name on the host’s device. CPU, disk, memory, and uptime readings have resource icons. Healthy triggers for a single known resource use the same icon, and active problems use the Home Assistant problem icon.

Zabbix value maps add a `zabbix_display_value` attribute. For example, a UPS status of `1` might have the display value **On battery**. Use the original sensor value or the display attribute in automations.

## Check reading freshness

Open a sensor's attributes to see `zabbix_last_measured`, the timestamp Zabbix attached to the reading. The Zabbix instance device has a **Last successful connection** sensor, which keeps its last value during an outage.

Reading age limits saved by earlier versions continue to drive their stale reading sensors. If Zabbix has never supplied a sample timestamp, the stale sensor shows unknown. Zabbix's **Max history display period** setting determines how far back its latest-value API can see.

## Monitor incidents

Installations with incident monitoring enabled in an earlier version continue to provide **Open problems**, **Unacknowledged problems**, **Highest active severity**, and an **Incident activity** event entity. The open problem count includes links for the highest-priority problems in its attributes. This option uses the configured import scope and requires `problem.get` for the overview and `event.get` for activity.

The activity entity publishes `opened` and `recovered` events. A recovered event includes a duration in seconds when Zabbix still has the matching records. You can use the entity in an automation even when a problem opens and closes between polls. The first connection starts tracking the current event position. Later refreshes resume from the saved position. The suppression option uses the status Zabbix returns when the event is read.

## Track service availability

Services selected in an earlier version continue to provide **Availability** and **Downtime budget** sensors for the current reporting period. Their attributes show the period and target. A negative budget means the allowed downtime has already been exceeded.

The service metrics use the service permissions configured in Zabbix. Allow `sla.get` and `sla.getsli` for the token's role. Home Assistant refreshes the selected agreements every five minutes, and Zabbix applies its configured schedule and excluded downtime.

## Troubleshooting

Use **Download diagnostics** from the integration's menu to see the Zabbix API version, polling health, import scope, and entity counts. Diagnostics omit connection details and item contents. Host renames follow Zabbix and preserve any name you set in Home Assistant. After a successful discovery refresh, you can remove a retired host from its device page.

## Test an open pull request

Download the **zabbix-monitor** artifact from the pull request's **Package Zabbix Monitor** workflow run and open it. On a test Home Assistant instance, extract the inner `zabbix_monitor.zip` into `custom_components/zabbix_monitor/` in the Home Assistant configuration directory. You can also copy the entire `custom_components/zabbix_monitor` folder from the feature branch.

Restart Home Assistant and follow steps 2–5 above for a fresh install. Check one known numeric item and trigger against Zabbix and allow a minute for a change to appear. To remove the test build, delete the integration from **Devices & services**, remove its folder, and restart Home Assistant.

## Repeat the live test

The **Verify live Zabbix** GitHub workflow starts fresh Zabbix 6.0 and 7.4 containers, creates two host groups and a read-only user, and verifies that Home Assistant only imports the selected readings. It also switches a running Full import to Summary, keeps a selected extra, and checks the device's problem sensor. It also reports import time, refresh time, and the Recorder database change for 60 numeric readings and 20 log-style text readings. To run locally, use the disposable services in `tests/zabbix-compose.yml`, set `ZABBIX_LIVE_URL=http://127.0.0.1:8080/api_jsonrpc.php`, and run `python -m pytest -p pytest_homeassistant -q -s tests/test_live_zabbix.py` with the Home Assistant 2026.12 test package installed.

Zabbix Monitor is a community integration maintained by jtenniswood. Zabbix is a registered trademark of Zabbix LLC. [Zabbix brand guidelines](https://www.zabbix.com/trademark).
