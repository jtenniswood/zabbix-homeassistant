"""Set up a Zabbix connection and replace expired API tokens."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_API_TOKEN, CONF_URL, CONF_VERIFY_SSL
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from yarl import URL

from .api import (
    ZabbixAuthError,
    ZabbixError,
    ZabbixPermissionError,
    ZabbixVersionError,
    normalize_url,
)
from .const import DOMAIN
from .coordinator import make_client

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


class ZabbixConfigFlow(ConfigFlow, domain=DOMAIN):
    """Configure Zabbix from the Home Assistant UI."""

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
                if error := await self._async_connection_error(data):
                    errors["base"] = error
                else:
                    self._async_abort_entries_match({CONF_URL: url})
                    return self.async_create_entry(
                        title=f"Zabbix ({URL(url).parent.human_repr()})", data=data
                    )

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
            if error := await self._async_connection_error(data):
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_API_TOKEN): TOKEN_SELECTOR}),
            errors=errors,
        )

    async def _async_connection_error(self, data: dict[str, Any]) -> str | None:
        """Translate API validation errors without exposing credential details."""
        if not data[CONF_API_TOKEN] or any(
            char.isspace() for char in data[CONF_API_TOKEN]
        ):
            return "invalid_auth"
        try:
            await make_client(self.hass, data).async_validate()
        except ZabbixAuthError:
            return "invalid_auth"
        except ZabbixPermissionError:
            return "insufficient_permissions"
        except ZabbixVersionError:
            return "unsupported_version"
        except ZabbixError:
            return "cannot_connect"
        return None
