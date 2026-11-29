"""Config flow: add one device, typed in by hand or copied from Tuya Local.

Copying from Tuya Local only *reads* its saved settings; it changes nothing there.
"""

from __future__ import annotations

import ipaddress
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_TYPE,
    CONF_LOCAL_KEY,
    CONF_PROTOCOL_VERSION,
    DEVICE_TYPES,
    DOMAIN,
    TUYA_LOCAL_TYPES,
)
from .protocol import SUPPORTED_VERSIONS

CONF_SOURCE_ENTRY = "source_entry"


def _validate(data: dict[str, Any]) -> dict[str, str]:
    errors: dict[str, str] = {}
    try:
        ipaddress.ip_address(data[CONF_HOST])
    except ValueError:
        errors[CONF_HOST] = "invalid_host"
    if len(str(data[CONF_LOCAL_KEY]).encode("utf-8")) != 16:
        errors[CONF_LOCAL_KEY] = "invalid_key"
    device_id = str(data[CONF_DEVICE_ID])
    if not (device_id.isascii() and device_id.isalnum()):
        errors[CONF_DEVICE_ID] = "invalid_device_id"
    if data[CONF_PROTOCOL_VERSION] not in SUPPORTED_VERSIONS:
        errors[CONF_PROTOCOL_VERSION] = "unsupported_version"
    if data[CONF_DEVICE_TYPE] not in DEVICE_TYPES:
        errors[CONF_DEVICE_TYPE] = "unsupported_type"
    return errors


def _select(options: list[str] | list[SelectOptionDict]) -> SelectSelector:
    return SelectSelector(SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN))


class TuyaLanConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["copy_tuya_local", "manual"])

    async def async_step_manual(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate(user_input)
            if not errors:
                return await self._create(user_input)
        schema = vol.Schema(
            {
                vol.Required(CONF_NAME): str,
                vol.Required(CONF_HOST): str,
                vol.Required(CONF_DEVICE_ID): str,
                vol.Required(CONF_LOCAL_KEY): str,
                vol.Required(CONF_PROTOCOL_VERSION): _select(list(SUPPORTED_VERSIONS)),
                vol.Required(CONF_DEVICE_TYPE): _select(list(DEVICE_TYPES)),
            }
        )
        return self.async_show_form(
            step_id="manual", data_schema=self.add_suggested_values_to_schema(schema, user_input), errors=errors
        )

    async def async_step_copy_tuya_local(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        candidates = {
            entry.entry_id: entry
            for entry in self.hass.config_entries.async_entries("tuya_local")
            if entry.data.get("type") in TUYA_LOCAL_TYPES
        }
        if not candidates:
            return self.async_abort(reason="no_tuya_local_devices")
        if user_input is not None:
            source = candidates.get(user_input[CONF_SOURCE_ENTRY])
            if source is None:
                return self.async_abort(reason="no_tuya_local_devices")
            data = {
                CONF_NAME: source.title,
                CONF_HOST: source.data.get("host", ""),
                CONF_DEVICE_ID: source.data.get("device_id", ""),
                CONF_LOCAL_KEY: source.data.get("local_key", ""),
                CONF_PROTOCOL_VERSION: str(source.data.get("protocol_version", "")),
                CONF_DEVICE_TYPE: TUYA_LOCAL_TYPES[source.data["type"]],
            }
            if _validate(data):
                return self.async_abort(reason="tuya_local_settings_unusable")
            return await self._create(data)
        options = [SelectOptionDict(value=entry_id, label=entry.title) for entry_id, entry in candidates.items()]
        return self.async_show_form(
            step_id="copy_tuya_local", data_schema=vol.Schema({vol.Required(CONF_SOURCE_ENTRY): _select(options)})
        )

    async def _create(self, data: dict[str, Any]) -> ConfigFlowResult:
        await self.async_set_unique_id(data[CONF_DEVICE_ID])
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=data[CONF_NAME], data=data)
