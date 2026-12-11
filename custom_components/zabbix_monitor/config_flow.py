"""Set up a Zabbix connection, choose imports, and replace expired tokens."""

from __future__ import annotations

import re
from collections import defaultdict, deque
from dataclasses import replace
from html import escape
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_API_TOKEN, CONF_URL, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from yarl import URL

from .api import (
    Host,
    ImportScope,
    Snapshot,
    ZabbixAuthError,
    ZabbixClient,
    ZabbixError,
    ZabbixPermissionError,
    ZabbixVersionError,
    normalize_url,
)
from .const import CONF_PENDING_DEVICE_REMOVALS, DOMAIN
from .coordinator import make_client
from .entity import async_excluded_host_devices
from .proxmox import derived_items
from .summary import (
    CONF_IMPORT_MODE,
    CONF_MANUAL_ENTITIES,
    CONF_PENDING_ENTITY_REMOVALS,
    CONF_SUMMARY_EXTRAS,
    HOST_ENTITY_PREFIXES,
    MODE_FULL,
    MODE_MANUAL,
    MODE_SUMMARY,
    EntitySelection,
    import_entity_keys,
)

TOKEN_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_URL): TextSelector(
            TextSelectorConfig(type=TextSelectorType.URL)
        ),
        vol.Required(CONF_API_TOKEN): TOKEN_SELECTOR,
        vol.Required(CONF_VERIFY_SSL, default=True): bool,
    }
)


class ImportSteps:
    """Share filter and preview steps between setup and later configuration."""

    hass: HomeAssistant
    _client: ZabbixClient
    _groups: dict[str, str] | None
    _scope = ImportScope()
    _mode = MODE_MANUAL
    _extras: dict[str, list[str]]
    _manual: dict[str, list[str]]
    _preview: Snapshot
    _extra_host: str
    _hosts: dict[str, Host]
    _remaining_hosts: deque[str]
    _age_limits: dict[str, float]

    def _import_options(self) -> dict[str, Any]:
        return {
            **self._scope.as_options(),
            CONF_IMPORT_MODE: self._mode,
            CONF_SUMMARY_EXTRAS: self._extras,
            CONF_MANUAL_ENTITIES: self._manual,
        }

    @property
    def _choices(self) -> dict[str, list[str]]:
        return self._manual if self._mode == MODE_MANUAL else self._extras

    def _device_choices(self) -> dict[str, str]:
        """Use only machines in the current preview, in display order."""
        return {
            host.id: host.name
            for host in sorted(
                self._preview.hosts.values(), key=lambda h: (h.name.casefold(), h.id)
            )
        }

    def _removed_entity_ids(self, candidate: Snapshot) -> list[str]:
        """A new integration has no existing entities to remove."""
        return []

    async def async_step_scope(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the groups whose machines should appear on the next screen."""
        errors = {}
        if user_input is not None:
            group_ids = tuple(user_input.get("host_groups", ()))
            self._scope = replace(
                self._scope,
                group_ids=group_ids,
                host_ids=self._scope.host_ids
                if set(group_ids) == set(self._scope.group_ids)
                else None,
            )
            try:
                self._hosts = await self._client.async_hosts(
                    replace(self._scope, host_ids=None, excluded_host_ids=())
                )
            except ZabbixError:
                errors["base"] = "preview_failed"
            else:
                return await self.async_step_machines()

        fields = {}
        if self._groups is not None or self._scope.group_ids:
            groups = dict(self._groups or {})
            for group_id in self._scope.group_ids:
                groups.setdefault(group_id, group_id)
            fields[vol.Optional("host_groups", default=list(self._scope.group_ids))] = (
                SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=key, label=name)
                            for key, name in groups.items()
                        ],
                        mode=SelectSelectorMode.LIST,
                        multiple=True,
                    )
                )
            )
        return self.async_show_form(
            step_id="scope", data_schema=vol.Schema(fields), errors=errors
        )

    async def async_step_machines(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose machines before loading their readings and problem sensors."""
        errors = {}
        empty_group = not self._hosts and self._scope.host_ids is None
        if user_input is not None:
            if empty_group and user_input["empty_action"] == "edit_filters":
                return await self.async_step_scope()
            if not empty_group:
                self._scope = replace(
                    self._scope,
                    host_ids=tuple(sorted(user_input["host_ids"])),
                    excluded_host_ids=(),
                )
            self._mode = user_input[CONF_IMPORT_MODE]
            try:
                self._preview = await self._client.async_preview(self._scope)
            except ZabbixError:
                errors["base"] = "preview_failed"
            else:
                self._remaining_hosts = deque(
                    self._device_choices() if self._mode == MODE_MANUAL else ()
                )
                if self._remaining_hosts:
                    self._extra_host = self._remaining_hosts.popleft()
                    return await self.async_step_extra_entities()
                return await self.async_step_preview()

        hosts = {host.id: host.name for host in self._hosts.values()}
        selected = self._scope.host_ids
        for host_id in selected or ():
            # Preserve temporarily unavailable machines when editing the same groups.
            hosts.setdefault(host_id, host_id)
        fields = {}
        if empty_group:
            fields[vol.Required("empty_action", default="edit_filters")] = (
                SelectSelector(
                    SelectSelectorConfig(
                        options=["edit_filters", "wait"],
                        mode=SelectSelectorMode.LIST,
                        translation_key="empty_action",
                    )
                )
            )
        else:
            fields[
                vol.Required(
                    "host_ids",
                    default=(
                        [key for key in hosts if key not in self._scope.excluded_host_ids]
                        if selected is None
                        else list(selected)
                    ),
                )
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(
                            value=key, label=f"{name} ({key})" if key != name else key
                        )
                        for key, name in sorted(
                            hosts.items(), key=lambda row: (row[1].casefold(), row[0])
                        )
                    ],
                    mode=SelectSelectorMode.LIST,
                    multiple=True,
                )
            )
        fields[vol.Required(CONF_IMPORT_MODE, default=self._mode)] = SelectSelector(
            SelectSelectorConfig(
                options=[MODE_MANUAL, MODE_SUMMARY, MODE_FULL],
                mode=SelectSelectorMode.DROPDOWN,
                translation_key="import_mode",
            )
        )
        return self.async_show_form(
            step_id="machines", data_schema=vol.Schema(fields), errors=errors
        )

    async def async_step_preview(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm the import or go back to edit the filters."""
        actions = ["apply", "edit_machines", "edit_filters"]
        if self._mode != MODE_FULL and self._device_choices():
            actions.insert(1, "choose_entities")
        if user_input is not None:
            action = user_input["preview_action"]
            if action == "edit_machines":
                return await self.async_step_machines()
            if action == "edit_filters":
                return await self.async_step_scope()
            if action == "choose_entities":
                return await self.async_step_extra_device()
            return self._finish_import()

        selection = EntitySelection.from_options(self._import_options())
        candidate = self._preview
        if self._mode != MODE_MANUAL:
            candidate = replace(
                candidate,
                items=candidate.items
                | derived_items(
                    candidate.items, include_free_space=self._mode == MODE_SUMMARY
                ),
            )
        if selection:
            candidate = selection.project(candidate)
        items, triggers = candidate.items, candidate.triggers
        numeric = sum(item.value_type in {"0", "3"} for item in items.values())
        sensors = defaultdict(list)
        for item in items.values():
            sensors[item.host_id].append(item.name)
            if item.id in self._age_limits:
                sensors[item.host_id].append(f"{item.name} stale")
        for trigger in triggers.values():
            sensors[trigger.host_ids[0]].append(trigger.name)
        for host_id in candidate.attention:
            sensors[host_id].append("Health")

        def display_name(name: str) -> str:
            # Names originate in Zabbix and appear in a Markdown form description.
            return re.sub(
                r"([\\`*_{}\[\]()#!|~<>])", r"\\\1", escape(" ".join(name.splitlines()))
            )

        details = []
        for host_id, name in self._device_choices().items():
            names = sorted(sensors.get(host_id, ()), key=str.casefold)
            rows = [f"- {display_name(label)}" for label in names]
            details.append(
                f"**{display_name(name)} ({host_id})**\n"
                + ("\n".join(rows) or "No sensors selected.")
            )
        removed = self._removed_entity_ids(candidate)
        return self.async_show_form(
            step_id="preview",
            data_schema=vol.Schema(
                {
                    vol.Required("preview_action", default="apply"): SelectSelector(
                        SelectSelectorConfig(
                            options=actions,
                            mode=SelectSelectorMode.LIST,
                            translation_key="preview_action",
                        )
                    )
                }
            ),
            description_placeholders={
                "devices": "\n\n".join(details) or "No visible machines selected.",
                "hosts": str(len(sensors)),
                "numeric": str(numeric),
                "text": str(len(items) - numeric),
                "triggers": str(len(triggers)),
                "attention": str(len(candidate.attention)),
                "removed_count": str(len(removed)),
                "removed_entities": "\n".join(
                    f"- `{entity_id}`" for entity_id in removed
                ),
            },
        )

    async def async_step_extra_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose which host to customize without applying the draft."""
        if user_input is not None:
            self._extra_host = user_input["host"]
            return await self.async_step_extra_entities()
        hosts = self._device_choices()
        return self.async_show_form(
            step_id="extra_device",
            data_schema=vol.Schema(
                {
                    vol.Required("host"): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=host_id,
                                    label=f"{name} ({host_id})"
                                    if name != host_id
                                    else host_id,
                                )
                                for host_id, name in hosts.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
        )

    async def async_step_extra_entities(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit the host selections for the current mode."""
        if user_input is not None:
            if extras := user_input.get("extra_entities"):
                self._choices[self._extra_host] = extras
            else:
                self._choices.pop(self._extra_host, None)
            if self._remaining_hosts:
                self._extra_host = self._remaining_hosts.popleft()
                return await self.async_step_extra_entities()
            return await self.async_step_preview()

        host_id = self._extra_host
        host = self._preview.hosts.get(host_id)
        saved = self._choices.get(host_id, [])
        defaults = EntitySelection(
            include_summary=self._mode == MODE_SUMMARY
        ).project(self._preview).items
        choices = {
            f"item_{item.id}": f"{item.name} ({item.key})"
            for item in self._preview.items.values()
            if item.host_id == host_id
            and (item.id not in defaults or f"item_{item.id}" in saved)
        }
        choices.update(
            {
                f"trigger_{trigger.id}": f"{trigger.name} (trigger {trigger.id})"
                for trigger in self._preview.triggers.values()
                if trigger.host_ids[0] == host_id
            }
        )
        if self._mode == MODE_MANUAL:
            # Keep selections that are temporarily absent or outside the current scope.
            for key in saved:
                choices.setdefault(key, key)
        return self.async_show_form(
            step_id="extra_entities",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "extra_entities",
                        default=[key for key in saved if key in choices],
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=key, label=label)
                                for key, label in sorted(
                                    choices.items(),
                                    key=lambda choice: choice[1].casefold(),
                                )
                            ],
                            mode=SelectSelectorMode.LIST,
                            multiple=True,
                        )
                    )
                }
            ),
            description_placeholders={"host": host.name if host else host_id},
        )


class ZabbixConfigFlow(ImportSteps, ConfigFlow, domain=DOMAIN):
    """Configure Zabbix from the Home Assistant UI."""

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> ZabbixOptionsFlow:
        """Allow users to change their import scope."""
        return ZabbixOptionsFlow()

    @callback
    def _finish_import(self) -> ConfigFlowResult:
        url = self._connection[CONF_URL]
        self._async_abort_entries_match({CONF_URL: url})
        return self.async_create_entry(
            title=f"Zabbix ({URL(url).parent.human_repr()})",
            data=self._connection,
            options=self._import_options(),
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate the endpoint and token before adding an instance."""
        errors = {}
        if user_input is not None:
            try:
                url = normalize_url(user_input[CONF_URL])
            except ValueError:
                errors[CONF_URL] = "invalid_url"
            else:
                self._async_abort_entries_match({CONF_URL: url})
                data = {
                    **user_input,
                    CONF_URL: url,
                    CONF_API_TOKEN: user_input[CONF_API_TOKEN].strip(),
                }
                client = make_client(self.hass, data)
                if error := await self._async_connection_error(
                    data[CONF_API_TOKEN], client
                ):
                    errors["base"] = error
                else:
                    try:
                        self._groups = await client.async_host_groups()
                    except ZabbixError:
                        errors["base"] = "cannot_connect"
                    else:
                        self._age_limits = {}
                        self._extras = {}
                        self._manual = {}
                        self._connection = data
                        self._client = client
                        return await self.async_step_scope()

        suggested = {CONF_URL: user_input[CONF_URL]} if user_input else {}
        if user_input:
            suggested[CONF_VERIFY_SSL] = user_input[CONF_VERIFY_SSL]
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, suggested),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Start a token replacement flow."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate and replace the token on the existing entry."""
        entry = self._get_reauth_entry()
        errors = {}
        if user_input is not None:
            data = {**entry.data, CONF_API_TOKEN: user_input[CONF_API_TOKEN].strip()}
            if error := await self._async_connection_error(
                data[CONF_API_TOKEN], make_client(self.hass, data)
            ):
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_API_TOKEN): TOKEN_SELECTOR}),
            errors=errors,
        )

    async def _async_connection_error(
        self, token: str, client: ZabbixClient
    ) -> str | None:
        """Translate API validation errors without exposing credential details."""
        if not token or any(char.isspace() for char in token):
            return "invalid_auth"
        try:
            await client.async_validate()
        except ZabbixAuthError:
            return "invalid_auth"
        except ZabbixPermissionError:
            return "insufficient_permissions"
        except ZabbixVersionError:
            return "unsupported_version"
        except ZabbixError:
            return "cannot_connect"
        return None


class ZabbixOptionsFlow(ImportSteps, OptionsFlowWithReload):
    """Replace import filters and remove devices and entities excluded by the preview."""

    _pending_removals: list[str]
    _pending_devices: set[str]

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Load the latest group names before displaying the filter form."""
        options = self.config_entry.options
        self._age_limits = options.get("age_limits", {})
        self._scope = ImportScope.from_options(options)
        self._mode = options.get(CONF_IMPORT_MODE, MODE_FULL)
        self._extras = dict(options.get(CONF_SUMMARY_EXTRAS, {}))
        self._manual = dict(options.get(CONF_MANUAL_ENTITIES, {}))
        self._client = make_client(self.hass, self.config_entry.data)
        try:
            await self._client.async_connect()
            self._groups = await self._client.async_host_groups()
        except ZabbixError:
            return self.async_abort(reason="cannot_load_scope")
        return await self.async_step_scope()

    @callback
    def _finish_import(self) -> ConfigFlowResult:
        options = dict(self.config_entry.options)
        options.pop("host_ids", None)
        options.pop("excluded_host_ids", None)
        options.pop(CONF_PENDING_ENTITY_REMOVALS, None)
        if self._pending_removals:
            options[CONF_PENDING_ENTITY_REMOVALS] = self._pending_removals
        options.pop(CONF_PENDING_DEVICE_REMOVALS, None)
        if self._pending_devices:
            options[CONF_PENDING_DEVICE_REMOVALS] = sorted(self._pending_devices)
        return self.async_create_entry(data={**options, **self._import_options()})

    def _removed_entity_ids(self, candidate: Snapshot) -> list[str]:
        """List exclusions in the preview and remember their stable registry IDs."""
        entry = self.config_entry
        self._pending_devices = set()
        if self._scope.host_ids is not None or set(self._scope.group_ids) != set(
            entry.options.get("host_groups", ())
        ):
            retained = candidate.hosts.keys() | set(self._scope.host_ids or ())
            self._pending_devices = async_excluded_host_devices(
                self.hass, entry, retained
            )
        future = import_entity_keys(candidate, self._age_limits)
        prefix = f"{entry.entry_id}_"
        registry = entity_registry.async_get(self.hass)
        removed = {}
        for entity in entity_registry.async_entries_for_config_entry(
            registry, entry.entry_id
        ):
            if entity.platform != DOMAIN or not entity.unique_id.startswith(prefix):
                continue
            key = entity.unique_id.removeprefix(prefix)
            if (
                key.startswith(HOST_ENTITY_PREFIXES)
                and key not in future
                and (
                    candidate.triggers_available
                    or not key.startswith("trigger_")
                    or entity.device_id in self._pending_devices
                )
            ):
                removed[entity.unique_id] = entity.entity_id
        self._pending_removals = sorted(removed)
        return sorted(removed.values())
