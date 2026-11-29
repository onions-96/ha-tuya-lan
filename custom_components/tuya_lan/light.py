"""RGB + colour-temperature bulbs.

Conversions copied from Tuya Local's behaviour for the "rgbwc_lightbulb"
profile (light.py and helpers/device_config.py), so the lights look and
behave the same after switching over.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_HS_COLOR,
    ColorMode,
    LightEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util.color import brightness_to_value, value_to_brightness

from . import TuyaLanConfigEntry
from .const import (
    CONF_DEVICE_TYPE,
    DP_BULB_BRIGHTNESS,
    DP_BULB_COLOR_TEMP,
    DP_BULB_HSV,
    DP_BULB_MODE,
    DP_BULB_SWITCH,
    TYPE_BULB,
)
from .entity import TuyaLanEntity

BRIGHTNESS_RANGE = (10, 1000)
KELVIN_MIN, KELVIN_MAX = 2700, 6500
TEMP_DP_MAX = 1000
HSV_MAX = 1000
MODE_WHITE = "white"
MODE_COLOUR = "colour"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TuyaLanConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    if entry.data[CONF_DEVICE_TYPE] == TYPE_BULB:
        async_add_entities([TuyaLanLight(entry.runtime_data)])


def _clamp(value: float, low: int, high: int) -> int:
    return max(low, min(high, round(value)))


def dp_to_kelvin(value: int) -> int:
    # Tuya Local: invert within 0..1000, then scale to 2700..6500 K.
    inverted = TEMP_DP_MAX - value
    return round(KELVIN_MIN + inverted * (KELVIN_MAX - KELVIN_MIN) / TEMP_DP_MAX)


def kelvin_to_dp(kelvin: float) -> int:
    kelvin = max(KELVIN_MIN, min(KELVIN_MAX, kelvin))
    scaled = (kelvin - KELVIN_MIN) * TEMP_DP_MAX / (KELVIN_MAX - KELVIN_MIN)
    return _clamp(TEMP_DP_MAX - scaled, 0, TEMP_DP_MAX)


def ha_to_dp_brightness(brightness: int) -> int:
    if brightness <= 1:
        return BRIGHTNESS_RANGE[0]
    return _clamp(brightness_to_value(BRIGHTNESS_RANGE, brightness), *BRIGHTNESS_RANGE)


def parse_hsv(value: Any) -> tuple[int, int, int] | None:
    """Parse "hhhhssssvvvv" into (h 0..360, s 0..1000, v 0..1000)."""
    if not isinstance(value, str) or len(value) != 12:
        return None
    try:
        h, s, v = (int(value[i : i + 4], 16) for i in (0, 4, 8))
    except ValueError:
        return None
    return min(h, 360), min(s, HSV_MAX), min(v, HSV_MAX)


def format_hsv(h: int, s: int, v: int) -> str:
    return f"{h:04x}{s:04x}{v:04x}"


class TuyaLanLight(TuyaLanEntity, LightEntity):
    _main_dp = DP_BULB_SWITCH
    _attr_supported_color_modes = {ColorMode.COLOR_TEMP, ColorMode.HS}
    _attr_min_color_temp_kelvin = KELVIN_MIN
    _attr_max_color_temp_kelvin = KELVIN_MAX

    def __init__(self, device) -> None:
        super().__init__(device, "light")

    @property
    def _dps(self) -> dict:
        return self._device.dps

    @property
    def _white(self) -> bool:
        return self._dps.get(DP_BULB_MODE) == MODE_WHITE

    @property
    def is_on(self) -> bool | None:
        value = self._dps.get(DP_BULB_SWITCH)
        return value if isinstance(value, bool) else None

    @property
    def color_mode(self) -> ColorMode:
        # Tuya Local: "white" -> colour temperature; anything else (colour,
        # scene, music) is shown as HS.
        return ColorMode.COLOR_TEMP if self._white else ColorMode.HS

    @property
    def brightness(self) -> int | None:
        if self._white:
            value = self._dps.get(DP_BULB_BRIGHTNESS)
            if isinstance(value, int) and not isinstance(value, bool) and value:
                return value_to_brightness(BRIGHTNESS_RANGE, _clamp(value, *BRIGHTNESS_RANGE))
            return None
        hsv = parse_hsv(self._dps.get(DP_BULB_HSV))
        return round(hsv[2] * 255 / HSV_MAX) if hsv else None

    @property
    def color_temp_kelvin(self) -> int | None:
        if not self._white:
            return None
        value = self._dps.get(DP_BULB_COLOR_TEMP)
        if isinstance(value, int) and not isinstance(value, bool):
            return dp_to_kelvin(_clamp(value, 0, TEMP_DP_MAX))
        return None

    @property
    def hs_color(self) -> tuple[float, float] | None:
        hsv = parse_hsv(self._dps.get(DP_BULB_HSV))
        if not hsv:
            return None
        return (float(hsv[0]), float(round(hsv[1] * 100 / HSV_MAX)))

    async def async_turn_on(self, **kwargs: Any) -> None:
        dps: dict[str, bool | int | str] = {}
        white = self._white
        if ATTR_COLOR_TEMP_KELVIN in kwargs:
            dps[DP_BULB_COLOR_TEMP] = kelvin_to_dp(kwargs[ATTR_COLOR_TEMP_KELVIN])
            if not white:
                dps[DP_BULB_MODE] = MODE_WHITE
                white = True
        elif ATTR_HS_COLOR in kwargs or (ATTR_BRIGHTNESS in kwargs and not white):
            h, s = kwargs.get(ATTR_HS_COLOR, self.hs_color or (0, 0))
            bright = kwargs.get(ATTR_BRIGHTNESS, self.brightness or 255)
            dps[DP_BULB_HSV] = format_hsv(
                _clamp(h, 0, 360), _clamp(s * HSV_MAX / 100, 0, HSV_MAX), _clamp(bright * HSV_MAX / 255, 0, HSV_MAX)
            )
            if white:
                dps[DP_BULB_MODE] = MODE_COLOUR
                white = False
        if ATTR_BRIGHTNESS in kwargs and white:
            dps[DP_BULB_BRIGHTNESS] = ha_to_dp_brightness(kwargs[ATTR_BRIGHTNESS])
        if not self.is_on:
            dps[DP_BULB_SWITCH] = True
        if dps:
            await self._device.async_set_dps(dps)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._device.async_set_dps({DP_BULB_SWITCH: False})
