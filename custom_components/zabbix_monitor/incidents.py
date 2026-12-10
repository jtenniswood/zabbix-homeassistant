"""Poll active Zabbix problems and deliver each new incident event once."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from yarl import URL

from .api import ImportScope, Snapshot, ZabbixClient, ZabbixError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
EVENT_LIMIT = 200
PROBLEM_FIELDS = [
    "eventid",
    "objectid",
    "name",
    "severity",
    "clock",
    "acknowledged",
    "suppressed",
]
EVENT_FIELDS = [*PROBLEM_FIELDS, "value", "r_eventid"]


@dataclass(frozen=True)
class Incident:
    """One trigger-generated Zabbix problem."""

    id: str
    trigger_id: str
    name: str
    severity: int
    opened_at: int
    acknowledged: bool
    suppressed: bool

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> Incident:
        """Convert the fields shared by event.get and problem.get."""
        return cls(
            row["eventid"],
            row["objectid"],
            row["name"],
            int(row["severity"]),
            int(row["clock"]),
            str(row["acknowledged"]) == "1",
            str(row["suppressed"]) == "1",
        )


class IncidentMonitor:
    """Maintain a problem overview and a persistent event cursor."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        endpoint: str,
        client: ZabbixClient,
        scope: ImportScope,
        hide_suppressed: bool,
    ) -> None:
        self.hass = hass
        self.client = client
        self.scope = scope
        self.hide_suppressed = hide_suppressed
        self._frontend = URL(endpoint).parent
        self.signal = f"{DOMAIN}_incident_{entry_id}"
        self.data: tuple[Incident, ...] | None = None
        self._store = Store[dict[str, Any]](hass, 1, f"{DOMAIN}.{entry_id}.incidents")
        self._scope_key = {**scope.as_options(), "hide_suppressed": hide_suppressed}
        self._cursor: int | None = None
        self._tracked: set[str] = set()
        self._loaded = False
        self._pending_events: list[tuple[str, dict[str, str | int]]] = []

    def url(self, problem: Incident) -> str:
        """Link directly to the incident's details in Zabbix."""
        return str(
            self._frontend.joinpath("tr_events.php").with_query(
                triggerid=problem.trigger_id, eventid=problem.id
            )
        )

    async def async_refresh(self, snapshot: Snapshot, *, events_ready: bool) -> None:
        """Refresh the overview without making imported metrics depend on incident access."""
        if self.scope.host_ids == ():
            self.data = ()
            return
        filters = {"source": 0, "object": 0, **self.scope.host_filters}
        if self.scope.excluded_host_ids:
            if not snapshot.hosts:
                self.data = ()
                return
            filters["hostids"] = list(snapshot.hosts)
        if self.scope.tag_name:
            if not snapshot.triggers:
                self.data = () if snapshot.triggers_available else None
                return
            filters["objectids"] = list(snapshot.triggers)
        try:
            rows = await self.client.async_rows(
                "problem.get", {"output": PROBLEM_FIELDS, "recent": False, **filters}
            )
            active = tuple(Incident.from_row(row) for row in rows)
        except (ZabbixError, KeyError, TypeError, ValueError) as err:
            self.data = None
            _LOGGER.debug("Could not refresh the Zabbix problem overview: %s", err)
            return
        self.data = tuple(problem for problem in active if self._visible(problem))

        try:
            await self._async_update_events(
                filters, {problem.id for problem in active}, events_ready=events_ready
            )
        except (ZabbixError, OSError, KeyError, TypeError, ValueError) as err:
            _LOGGER.debug("Could not refresh the Zabbix incident event stream: %s", err)

    def _visible(self, problem: Incident) -> bool:
        return not (self.hide_suppressed and problem.suppressed)

    async def _async_update_events(
        self, filters: dict[str, Any], active: set[str], *, events_ready: bool
    ) -> None:
        if not self._loaded:
            saved = await self._store.async_load()
            if saved is not None and saved["scope"] == self._scope_key:
                self._cursor = saved["cursor"]
                self._tracked = set(saved["tracked"])
            self._loaded = True

        if self._cursor is None:
            rows = await self.client.async_rows(
                "event.get",
                {
                    "output": ["eventid"],
                    "sortfield": "eventid",
                    "sortorder": "DESC",
                    "limit": 1,
                    **filters,
                },
            )
            cursor = int(rows[0]["eventid"]) if rows else 0
            await self._async_save(cursor, {problem.id for problem in self.data or ()})
            return
        if not events_ready:
            return

        rows = await self.client.async_rows(
            "event.get",
            {
                "output": EVENT_FIELDS,
                "sortfield": "eventid",
                "sortorder": "ASC",
                "eventid_from": str(self._cursor + 1),
                "limit": EVENT_LIMIT,
                **filters,
            },
        )
        cursor = max((int(row["eventid"]) for row in rows), default=self._cursor)
        tracked = set(self._tracked)
        events = []
        for row in rows:
            if str(row["value"]) == "1" and self._visible(
                problem := Incident.from_row(row)
            ):
                tracked.add(problem.id)
                events.append(
                    (int(problem.id), "opened", self._event_attributes(problem))
                )

        closed = sorted(tracked - active)
        for start in range(0, len(closed), EVENT_LIMIT):
            identifiers = closed[start : start + EVENT_LIMIT]
            resolved = await self.client.async_rows(
                "event.get",
                {
                    "output": EVENT_FIELDS,
                    "eventids": identifiers,
                    "source": 0,
                    "object": 0,
                },
            )
            tracked.difference_update(
                set(identifiers) - {row["eventid"] for row in resolved}
            )
            recovery_ids = {
                row["r_eventid"]
                for row in resolved
                if 0 < int(row["r_eventid"]) <= cursor
            }
            if not recovery_ids:
                continue
            recovery_rows = await self.client.async_rows(
                "event.get",
                {
                    "output": ["eventid", "clock"],
                    "eventids": sorted(recovery_ids),
                    "source": 0,
                    "object": 0,
                },
            )
            recovery_times = {
                row["eventid"]: int(row["clock"]) for row in recovery_rows
            }
            for row in resolved:
                recovery_id = row["r_eventid"]
                if recovery_id in recovery_times:
                    problem = Incident.from_row(row)
                    tracked.discard(problem.id)
                    events.append(
                        (
                            int(recovery_id),
                            "recovered",
                            self._event_attributes(problem)
                            | {
                                "recovery_event_id": recovery_id,
                                "duration_seconds": max(
                                    0, recovery_times[recovery_id] - problem.opened_at
                                ),
                            },
                        )
                    )
        if cursor != self._cursor or tracked != self._tracked:
            await self._async_save(cursor, tracked)

        self._pending_events.extend(
            (action, attributes)
            for _, action, attributes in sorted(
                events, key=lambda event: (event[0], event[1])
            )
        )

    @callback
    def async_dispatch_events(self) -> None:
        """Deliver committed events after Home Assistant has updated entity states."""
        pending, self._pending_events = self._pending_events, []
        for action, attributes in pending:
            async_dispatcher_send(self.hass, self.signal, action, attributes)

    async def _async_save(self, cursor: int, tracked: set[str]) -> None:
        await self._store.async_save(
            {
                "scope": self._scope_key,
                "cursor": cursor,
                "tracked": sorted(tracked),
            }
        )
        self._cursor = cursor
        self._tracked = tracked

    def _event_attributes(self, problem: Incident) -> dict[str, str | int]:
        return {
            "problem_id": problem.id,
            "trigger_id": problem.trigger_id,
            "name": problem.name,
            "severity": problem.severity,
            "zabbix_url": self.url(problem),
        }
