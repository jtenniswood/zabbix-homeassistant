"""Constants for the Zabbix Monitor integration."""

from datetime import timedelta

DOMAIN = "zabbix_monitor"
CONF_PENDING_DEVICE_REMOVALS = "pending_device_removals"
UPDATE_INTERVAL = timedelta(seconds=60)
