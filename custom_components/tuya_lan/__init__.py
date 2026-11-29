"""Tuya LAN: local control of a few specific Tuya devices, nothing else.

One config entry per device. No cloud access, no discovery, no extra
dependencies (only `cryptography`, which ships with Home Assistant).
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_NAME, Platform
from homeassistant.core import HomeAssistant

from .const import CONF_DEVICE_ID, CONF_DEVICE_TYPE, CONF_LOCAL_KEY, CONF_PROTOCOL_VERSION, DEVICE_DPS
from .device import TuyaLanDevice

PLATFORMS = [Platform.LIGHT, Platform.SWITCH]

type TuyaLanConfigEntry = ConfigEntry[TuyaLanDevice]


async def async_setup_entry(hass: HomeAssistant, entry: TuyaLanConfigEntry) -> bool:
    device = TuyaLanDevice(
        hass,
        name=entry.data[CONF_NAME],
        host=entry.data[CONF_HOST],
        device_id=entry.data[CONF_DEVICE_ID],
        local_key=entry.data[CONF_LOCAL_KEY],
        version=entry.data[CONF_PROTOCOL_VERSION],
        known_dps=DEVICE_DPS[entry.data[CONF_DEVICE_TYPE]],
    )
    entry.runtime_data = device
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    device.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: TuyaLanConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_stop()
    return unloaded
