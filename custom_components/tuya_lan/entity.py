"""Base entity for Tuya LAN devices."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN
from .device import TuyaLanDevice


class TuyaLanEntity(Entity):
    """An entity backed by one data point of a TuyaLanDevice."""

    _attr_has_entity_name = True
    _attr_name = None  # use the device name
    _attr_should_poll = False
    _main_dp: str

    def __init__(self, device: TuyaLanDevice, suffix: str) -> None:
        self._device = device
        self._attr_unique_id = f"{device.device_id}-{suffix}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device.device_id)},
            name=device.name,
            manufacturer="Tuya",
        )

    @property
    def available(self) -> bool:
        return self._device.available and self._main_dp in self._device.dps

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._device.async_add_listener(self.async_write_ha_state))
