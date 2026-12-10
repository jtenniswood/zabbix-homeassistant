"""Set up a Zabbix connection, choose imports, and replace expired tokens."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_API_TOKEN, CONF_URL, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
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
    ImportScope,
    Snapshot,
    ZabbixAuthError,
    ZabbixClient,
    ZabbixError,
    ZabbixPermissionError,
    ZabbixVersionError,
    normalize_url,
)
from .const import DOMAIN
from .coordinator import make_client
from .summary import (
    CONF_IMPORT_MODE,
    CONF_MANUAL_ENTITIES,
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
        """List eligible devices and keep saved manual choices editable by ID."""
        if self._mode == MODE_MANUAL:
            host_ids = set(self._manual)
            host_ids.update(item.host_id for item in self._preview.items.values())
            host_ids.update(
                trigger.host_ids[0] for trigger in self._preview.triggers.values()
            )
        elif self._preview.tagged_hosts is not None:
            host_ids = self._preview.tagged_hosts
        else:
            host_ids = self._preview.hosts.keys()
        return {
            host_id: self._preview.hosts[host_id].name
            if host_id in self._preview.hosts
            else host_id
            for host_id in host_ids
        }

    def _removed_entity_ids(self, candidate: Snapshot) -> list[str]:
        """A new integration has no existing entities to exclude."""
        return []

    async def async_step_scope(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose which Zabbix entities to import."""
        errors = {}
        if user_input is not None:
            self._mode = user_input[CONF_IMPORT_MODE]
            self._scope = ImportScope.from_options(user_input)
            if self._scope.tag_value and not self._scope.tag_name:
                errors["tag_name"] = "tag_name_required"
            else:
                try:
                    self._preview = await self._client.async_preview(self._scope)
                except ZabbixError:
                    errors["base"] = "preview_failed"
                else:
                    return await self.async_step_preview()

        fields = {
            vol.Required(CONF_IMPORT_MODE, default=self._mode): SelectSelector(
                SelectSelectorConfig(
                    options=[MODE_MANUAL, MODE_SUMMARY, MODE_FULL],
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key="import_mode",
                )
            ),
            vol.Optional("tag_name", default=self._scope.tag_name): TextSelector(),
            vol.Optional("tag_value", default=self._scope.tag_value): TextSelector(),
        }
        if self._groups is not None or self._scope.group_ids:
            groups = dict(self._groups or {})
            for group_id in self._scope.group_ids:
                groups.setdefault(group_id, group_id)
            fields = {
                vol.Optional(
                    "host_groups", default=list(self._scope.group_ids)
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=group_id, label=name)
                            for group_id, name in groups.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                        multiple=True,
                    )
                ),
                **fields,
            }
        return self.async_show_form(
            step_id="scope", data_schema=vol.Schema(fields), errors=errors
        )

    async def async_step_preview(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm the import or go back to edit the filters."""
        actions = ["apply", "edit_filters"]
        default_action = "apply"
        if self._mode != MODE_FULL and self._device_choices():
            actions.insert(0, "choose_entities")
            if self._mode == MODE_MANUAL and not self._manual:
                default_action = "choose_entities"
        if user_input is not None:
            action = user_input["preview_action"]
            if action == "edit_filters":
                return await self.async_step_scope()
            if action == "choose_entities":
                return await self.async_step_extra_device()
            return self._finish_import()

        selection = EntitySelection.from_options(self._import_options())
        candidate = selection.project(self._preview) if selection else self._preview
        items, triggers = candidate.items, candidate.triggers
        numeric = sum(item.value_type in {"0", "3"} for item in items.values())
        host_ids = {item.host_id for item in items.values()}
        host_ids.update(trigger.host_ids[0] for trigger in triggers.values())
        host_ids.update(candidate.attention)
        removed = self._removed_entity_ids(candidate)
        return self.async_show_form(
            step_id="preview",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "preview_action", default=default_action
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=actions,
                            mode=SelectSelectorMode.LIST,
                            translation_key="preview_action",
                        )
                    )
                }
            ),
            description_placeholders={
                "hosts": str(len(host_ids)),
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
                                for host_id, name in sorted(
                                    hosts.items(),
                                    key=lambda host: (host[1].casefold(), host[0]),
                                )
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
            if extras := user_input["extra_entities"]:
                self._choices[self._extra_host] = extras
            else:
                self._choices.pop(self._extra_host, None)
            return await self.async_step_preview()

        host_id = self._extra_host
        host = self._preview.hosts.get(host_id)
        saved = self._choices.get(host_id, [])
        defaults = EntitySelection(
            include_summary=self._mode == MODE_SUMMARY
        ).default_item_ids(self._preview.items)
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
                            mode=SelectSelectorMode.DROPDOWN,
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
    """Replace import filters while preserving the existing entry and entity IDs."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose what to configure."""
        return self.async_show_menu(
            step_id="init",
            menu_options=["import_scope", "freshness", "incidents", "service_levels"],
        )

    async def async_step_import_scope(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Load the latest group names before displaying the filter form."""
        options = self.config_entry.options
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
        return self.async_create_entry(
            data={**self.config_entry.options, **self._import_options()}
        )

    def _removed_entity_ids(self, candidate: Snapshot) -> list[str]:
        """List active registry entities that will leave the import."""
        entry = self.config_entry
        age_limits = entry.options.get("age_limits", {})

        current = (
            import_entity_keys(entry.runtime_data.data, age_limits)
            if entry.state is ConfigEntryState.LOADED
            else None
        )
        future = import_entity_keys(candidate, age_limits)
        prefix = f"{entry.entry_id}_"
        registry = entity_registry.async_get(self.hass)
        removed = []
        for entity in entity_registry.async_entries_for_config_entry(
            registry, entry.entry_id
        ):
            if entity.disabled_by or not entity.unique_id.startswith(prefix):
                continue
            key = entity.unique_id.removeprefix(prefix)
            if (
                key.startswith(HOST_ENTITY_PREFIXES)
                and (
                    current is None
                    or key in current
                    or (self._mode != MODE_FULL and entity.hidden_by is None)
                )
                and key not in future
            ):
                removed.append(entity.entity_id)
        return sorted(removed)

    async def async_step_freshness(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose one item whose freshness rule to edit."""
        if user_input is not None:
            self._age_item = user_input["item"]
            return await self.async_step_age_limit()
        entry = self.config_entry
        items = {item_id: item_id for item_id in entry.options.get("age_limits", {})}
        if entry.state is ConfigEntryState.LOADED:
            snapshot = entry.runtime_data.data
            items.update(
                {
                    item.id: f"{snapshot.hosts[item.host_id].name}: {item.name} ({item.key})"
                    for item in snapshot.items.values()
                }
            )
        elif not items:
            return self.async_abort(reason="cannot_load_items")
        if not items:
            return self.async_abort(reason="no_items")
        return self.async_show_form(
            step_id="freshness",
            data_schema=vol.Schema(
                {
                    vol.Required("item"): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=item_id, label=label)
                                for item_id, label in sorted(
                                    items.items(), key=lambda row: row[1].casefold()
                                )
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
        )

    async def async_step_age_limit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set a positive age limit or remove an existing rule."""
        limits = dict(self.config_entry.options.get("age_limits", {}))
        if user_input is not None:
            if age := user_input["hours"]:
                limits[self._age_item] = age
            else:
                limits.pop(self._age_item, None)
            return self.async_create_entry(
                data={**self.config_entry.options, "age_limits": limits}
            )
        return self.async_show_form(
            step_id="age_limit",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "hours", default=limits.get(self._age_item, 0)
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0, max=8760, step=0.25, mode=NumberSelectorMode.BOX
                        )
                    ),
                }
            ),
        )

    async def async_step_incidents(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose whether to retrieve problems and incident events."""
        if user_input is not None:
            return self.async_create_entry(
                data={**self.config_entry.options, **user_input}
            )
        options = self.config_entry.options
        return self.async_show_form(
            step_id="incidents",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "import_incidents",
                        default=options.get("import_incidents", False),
                    ): bool,
                    vol.Required(
                        "hide_suppressed", default=options.get("hide_suppressed", True)
                    ): bool,
                }
            ),
        )

    async def async_step_service_levels(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose a service-level agreement to configure."""
        if user_input is not None:
            self._sla_id = user_input["sla"]
            return await self.async_step_sla_services()
        self._client = make_client(self.hass, self.config_entry.data)
        saved = self.config_entry.options.get("service_levels", {})
        self._slas = {sla_id: value["name"] for sla_id, value in saved.items()}
        try:
            await self._client.async_connect()
            rows = await self._client.async_rows(
                "sla.get",
                {
                    "output": ["slaid", "name"],
                    "filter": {"status": 1},
                    "sortfield": "name",
                },
            )
        except ZabbixError:
            if not self._slas:
                return self.async_abort(reason="cannot_load_slas")
        else:
            self._slas.update({str(row["slaid"]): row["name"] for row in rows})
        if not self._slas:
            return self.async_abort(reason="no_slas")
        return self.async_show_form(
            step_id="service_levels",
            data_schema=vol.Schema(
                {
                    vol.Required("sla"): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=sla_id, label=name)
                                for sla_id, name in self._slas.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
        )

    async def async_step_sla_services(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Save services linked to the selected agreement."""
        selections = dict(self.config_entry.options.get("service_levels", {}))
        if user_input is not None:
            if services := user_input["services"]:
                selections[self._sla_id] = {
                    "name": self._slas[self._sla_id],
                    "services": {
                        service_id: self._sla_services[service_id]
                        for service_id in services
                    },
                }
            else:
                selections.pop(self._sla_id, None)
            return self.async_create_entry(
                data={**self.config_entry.options, "service_levels": selections}
            )

        saved = selections.get(self._sla_id, {}).get("services", {})
        self._sla_services = dict(saved)
        try:
            rows = await self._client.async_rows(
                "service.get",
                {
                    "output": ["serviceid", "name"],
                    "slaids": [self._sla_id],
                    "sortfield": "name",
                },
            )
        except ZabbixError:
            if not saved:
                return self.async_abort(reason="cannot_load_slas")
        else:
            self._sla_services.update(
                {str(row["serviceid"]): row["name"] for row in rows}
            )
        return self.async_show_form(
            step_id="sla_services",
            data_schema=vol.Schema(
                {
                    vol.Optional("services", default=list(saved)): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=service_id, label=name)
                                for service_id, name in self._sla_services.items()
                            ],
                            multiple=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
            description_placeholders={"name": self._slas[self._sla_id]},
        )
