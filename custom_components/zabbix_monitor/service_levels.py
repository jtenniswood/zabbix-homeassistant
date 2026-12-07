"""Read Zabbix service availability for its current SLA reporting period."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from time import monotonic
from typing import Any

from .api import ZabbixClient, ZabbixError

_LOGGER = logging.getLogger(__name__)
SLA_REFRESH_INTERVAL = 300


@dataclass(frozen=True)
class ServiceLevel:
    """A service's availability and error budget in one reporting period."""

    availability: float | None
    budget_seconds: int
    objective: float
    period_start: int
    period_end: int


class ServiceLevelMonitor:
    """Fetch the service levels selected by the user."""

    def __init__(
        self, client: ZabbixClient, selections: dict[str, dict[str, Any]]
    ) -> None:
        self._client = client
        self.selections = selections
        self.data: dict[tuple[str, str], ServiceLevel] = {}
        self._next_refresh = 0.0

    async def async_refresh(self) -> None:
        """Read one current period for each selected SLA every five minutes."""
        now = monotonic()
        if now < self._next_refresh:
            return
        self._next_refresh = now + SLA_REFRESH_INTERVAL
        levels = {}
        try:
            agreements = await self._client.async_rows(
                "sla.get",
                {
                    "output": ["slaid", "slo"],
                    "slaids": list(self.selections),
                    "filter": {"status": 1},
                },
            )
        except ZabbixError as err:
            self.data = {}
            _LOGGER.debug("Could not refresh Zabbix service levels: %s", err)
            return

        for agreement in agreements:
            try:
                sla_id = str(agreement["slaid"])
                service_ids = list(self.selections[sla_id]["services"])
                periods = await self._client.async_service_level(sla_id, service_ids)
                if not periods["periods"]:
                    continue
                period = periods["periods"][-1]
                for service_id, data in zip(
                    periods["serviceids"], periods["sli"][-1], strict=True
                ):
                    availability = float(data["sli"])
                    levels[sla_id, str(service_id)] = ServiceLevel(
                        availability=availability if 0 <= availability <= 100 else None,
                        budget_seconds=int(data["error_budget"]),
                        objective=float(agreement["slo"]),
                        period_start=int(period["period_from"]),
                        period_end=int(period["period_to"]),
                    )
            except (ZabbixError, KeyError, IndexError, TypeError, ValueError) as err:
                _LOGGER.debug("Could not read a Zabbix service level: %s", err)
        self.data = levels
