"""Smart plugs (on/off only)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TuyaLanConfigEntry
from .const import CONF_DEVICE_TYPE, DP_PLUG_SWITCH, TYPE_PLUG
from .entity import TuyaLanEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TuyaLanConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    if entry.data[CONF_DEVICE_TYPE] == TYPE_PLUG:
        async_add_entities([TuyaLanSwitch(entry.runtime_data)])


class TuyaLanSwitch(TuyaLanEntity, SwitchEntity):
    _main_dp = DP_PLUG_SWITCH
    _attr_device_class = SwitchDeviceClass.OUTLET

    def __init__(self, device) -> None:
        super().__init__(device, "switch")

    @property
    def is_on(self) -> bool | None:
        value = self._device.dps.get(DP_PLUG_SWITCH)
        return value if isinstance(value, bool) else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._device.async_set_dps({DP_PLUG_SWITCH: True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._device.async_set_dps({DP_PLUG_SWITCH: False})
