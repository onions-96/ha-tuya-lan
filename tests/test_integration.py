"""The integration running inside Home Assistant, against fake devices."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tuya_lan.const import DOMAIN
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .fake_device import DEV_ID, KEY, FakeDevice

BULB_DPS = {"20": False, "21": "white", "22": 355, "23": 1000, "24": "000003e803e8", "25": "x", "26": 0}
PLUG_DPS = {"1": True, "9": 0, "38": "memory"}


async def _wait_for(hass: HomeAssistant, entity_id: str, check, timeout: float = 5):
    async with asyncio.timeout(timeout):
        while True:
            await hass.async_block_till_done()
            state = hass.states.get(entity_id)
            if state is not None and check(state):
                return state
            await asyncio.sleep(0.02)


async def _wait_dev(dev: FakeDevice, dp: str, value, timeout: float = 3):
    """Wait until the fake device itself has received a value."""
    async with asyncio.timeout(timeout):
        while dev.dps.get(dp) != value:
            await asyncio.sleep(0.02)


async def _setup(hass: HomeAssistant, name: str, version: str, dtype: str, dps: dict):
    dev = FakeDevice(version, dps=dps)
    port = await dev.start()
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=name,
        unique_id=DEV_ID,
        data={
            "name": name,
            "host": "127.0.0.1",
            "device_id": DEV_ID,
            "local_key": KEY,
            "protocol_version": version,
            "device_type": dtype,
        },
    )
    entry.add_to_hass(hass)
    with patch("custom_components.tuya_lan.protocol.PORT", port), patch(
        "custom_components.tuya_lan.device.TuyaClient.__init__.__defaults__", (port,)
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return dev, entry


@pytest.mark.parametrize("version", ["3.3", "3.5"])
async def test_plug(hass: HomeAssistant, version):
    dev, entry = await _setup(hass, "Test plug", version, "plug", PLUG_DPS)
    eid = "switch.test_plug"
    await _wait_for(hass, eid, lambda s: s.state == STATE_ON)
    assert hass.states.get(eid).attributes["device_class"] == "outlet"

    await hass.services.async_call("switch", "turn_off", {"entity_id": eid}, blocking=True)
    await _wait_for(hass, eid, lambda s: s.state == STATE_OFF)
    async with asyncio.timeout(3):
        while dev.dps["1"] is not False:
            await asyncio.sleep(0.02)

    await dev.push({"1": True})  # someone pressed the button on the plug
    await _wait_for(hass, eid, lambda s: s.state == STATE_ON)

    reg = er.async_get(hass)
    assert reg.async_get(eid).unique_id == f"{DEV_ID}-switch"
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    await dev.stop()


async def test_bulb_white_and_colour(hass: HomeAssistant):
    dev, entry = await _setup(hass, "Desk lamp", "3.5", "rgbcw_bulb", BULB_DPS)
    eid = "light.desk_lamp"
    s = await _wait_for(hass, eid, lambda s: s.state == STATE_OFF)
    assert set(s.attributes["supported_color_modes"]) == {"color_temp", "hs"}
    assert (s.attributes["min_color_temp_kelvin"], s.attributes["max_color_temp_kelvin"]) == (2700, 6500)

    async def turn_on(**data):
        await hass.services.async_call("light", "turn_on", {"entity_id": eid, **data}, blocking=True)

    # Plain "on": only the switch changes.
    await turn_on()
    s = await _wait_for(hass, eid, lambda s: s.state == STATE_ON)
    assert s.attributes["color_mode"] == "color_temp"
    assert s.attributes["color_temp_kelvin"] == 2700  # dp 1000 -> 2700 K, as Tuya Local shows it
    assert s.attributes["brightness"] == 89  # dp 355 of 10..1000, via HA's value_to_brightness (as Tuya Local)

    # Brightness in white mode goes to dp 22.
    await turn_on(brightness=255)
    await _wait_for(hass, eid, lambda s: s.attributes.get("brightness") == 255)
    await _wait_dev(dev, "22", 1000)

    # Colour temperature: 6500 K -> dp 0, 2700 K -> dp 1000, clamped outside the range.
    await turn_on(color_temp_kelvin=6500)
    await _wait_for(hass, eid, lambda s: s.attributes.get("color_temp_kelvin") == 6500)
    await _wait_dev(dev, "23", 0)
    await turn_on(color_temp_kelvin=2000)
    await _wait_for(hass, eid, lambda s: s.attributes.get("color_temp_kelvin") == 2700)
    await _wait_dev(dev, "23", 1000)

    # Colour switches the mode and encodes HSV.
    await turn_on(hs_color=[120, 50], brightness=128)
    s = await _wait_for(hass, eid, lambda s: s.attributes.get("color_mode") == "hs")
    await _wait_dev(dev, "21", "colour")
    await _wait_dev(dev, "24", f"{120:04x}{500:04x}{502:04x}")
    assert tuple(s.attributes["hs_color"]) == (120.0, 50.0)
    assert s.attributes["brightness"] == 128

    # Brightness in colour mode changes V, keeping the colour.
    await turn_on(brightness=255)
    await _wait_for(hass, eid, lambda s: s.attributes.get("brightness") == 255)
    await _wait_dev(dev, "24", f"{120:04x}{500:04x}{1000:04x}")

    # Colour temperature switches back to white.
    await turn_on(color_temp_kelvin=4000)
    await _wait_for(hass, eid, lambda s: s.attributes.get("color_mode") == "color_temp")
    await _wait_dev(dev, "21", "white")

    await hass.services.async_call("light", "turn_off", {"entity_id": eid}, blocking=True)
    await _wait_for(hass, eid, lambda s: s.state == STATE_OFF)
    await _wait_dev(dev, "20", False)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await dev.stop()


async def test_bulb_min_brightness(hass: HomeAssistant):
    dev, entry = await _setup(hass, "Lamp", "3.5", "rgbcw_bulb", {**BULB_DPS, "20": True})
    eid = "light.lamp"
    await _wait_for(hass, eid, lambda s: s.state == STATE_ON)
    await hass.services.async_call("light", "turn_on", {"entity_id": eid, "brightness": 1}, blocking=True)
    async with asyncio.timeout(3):
        while dev.dps["22"] != 10:
            await asyncio.sleep(0.02)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await dev.stop()


async def test_unavailable_only_after_grace(hass: HomeAssistant):
    with patch("custom_components.tuya_lan.device.UNAVAILABLE_GRACE", 0.5), patch(
        "custom_components.tuya_lan.device.RECONNECT_BACKOFF", (0.1,)
    ):
        dev, entry = await _setup(hass, "Plug", "3.3", "plug", PLUG_DPS)
        eid = "switch.plug"
        await _wait_for(hass, eid, lambda s: s.state == STATE_ON)
        await dev.stop()  # device goes away
        await asyncio.sleep(0.2)
        await hass.async_block_till_done()
        assert hass.states.get(eid).state == STATE_ON  # still within the grace period
        # Commands during the grace period fail loudly instead of pretending to work.
        with pytest.raises(HomeAssistantError, match="not connected"):
            await hass.services.async_call("switch", "turn_off", {"entity_id": eid}, blocking=True)
        assert hass.states.get(eid).state == STATE_ON
        await _wait_for(hass, eid, lambda s: s.state == STATE_UNAVAILABLE)
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_reconnects_after_device_drops(hass: HomeAssistant):
    with patch("custom_components.tuya_lan.device.RECONNECT_BACKOFF", (0.1,)):
        dev, entry = await _setup(hass, "Plug", "3.5", "plug", PLUG_DPS)
        eid = "switch.plug"
        await _wait_for(hass, eid, lambda s: s.state == STATE_ON)
        dev.writer.close()  # device drops the connection
        dev.dps["1"] = False  # and changes while we were away
        await _wait_for(hass, eid, lambda s: s.state == STATE_OFF)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await dev.stop()


async def test_wrong_key_never_available(hass: HomeAssistant):
    dev = FakeDevice("3.5", dps=PLUG_DPS, prove_key=b"fedcba9876543210")
    port = await dev.start()
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DEV_ID,
        data={"name": "Plug", "host": "127.0.0.1", "device_id": DEV_ID, "local_key": KEY,
              "protocol_version": "3.5", "device_type": "plug"},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.tuya_lan.device.TuyaClient.__init__.__defaults__", (port,)):
        assert await hass.config_entries.async_setup(entry.entry_id)
    await asyncio.sleep(0.5)
    await hass.async_block_till_done()
    assert hass.states.get("switch.plug").state == STATE_UNAVAILABLE
    assert await hass.config_entries.async_unload(entry.entry_id)
    await dev.stop()


# --------------------------------------------------------------------------- #
# Config flow
# --------------------------------------------------------------------------- #

GOOD = {"name": "Lamp", "host": "192.0.2.10", "device_id": "bf123abc", "local_key": KEY,
        "protocol_version": "3.5", "device_type": "rgbcw_bulb"}


async def test_flow_manual(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "manual"})
    bad = {**GOOD, "host": "lamp.local", "local_key": "short", "device_id": "bf-1"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], bad)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"host": "invalid_host", "local_key": "invalid_key", "device_id": "invalid_device_id"}
    with patch("custom_components.tuya_lan.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], GOOD)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == GOOD and result["result"].unique_id == "bf123abc"

    # The same device can't be added twice.
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "manual"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], GOOD)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_flow_copy_from_tuya_local(hass: HomeAssistant):
    MockConfigEntry(domain="tuya_local", title="Desk lamp", data={
        "type": "rgbwc_lightbulb", "host": "192.0.2.10", "device_id": "bflamp1", "local_key": KEY,
        "protocol_version": 3.5}).add_to_hass(hass)
    src_plug = MockConfigEntry(domain="tuya_local", title="Plug 1", data={
        "type": "simple_switch_timerv2", "host": "192.0.2.20", "device_id": "bfplug1", "local_key": KEY,
        "protocol_version": 3.3})
    src_plug.add_to_hass(hass)
    MockConfigEntry(domain="tuya_local", title="Heater", data={"type": "some_heater"}).add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "copy_tuya_local"})
    assert result["type"] is FlowResultType.FORM
    with patch("custom_components.tuya_lan.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"source_entry": src_plug.entry_id})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Plug 1"
    assert result["data"] == {"name": "Plug 1", "host": "192.0.2.20", "device_id": "bfplug1",
                              "local_key": KEY, "protocol_version": "3.3", "device_type": "plug"}
    # Tuya Local's own entry is untouched.
    assert src_plug.data["type"] == "simple_switch_timerv2"


async def test_flow_copy_with_no_tuya_local(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "copy_tuya_local"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "no_tuya_local_devices"


async def test_survives_unexpected_bug(hass: HomeAssistant):
    """Even an unexpected exception only causes a reconnect, never a dead device."""
    from custom_components.tuya_lan.protocol import TuyaClient

    real_decode = TuyaClient.decode
    calls = {"n": 0}

    def flaky_decode(self, frame):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated bug")
        return real_decode(self, frame)

    with patch("custom_components.tuya_lan.device.RECONNECT_BACKOFF", (0.1,)), patch.object(TuyaClient, "decode", flaky_decode):
        dev, entry = await _setup(hass, "Plug", "3.3", "plug", PLUG_DPS)
        await _wait_for(hass, "switch.plug", lambda s: s.state == STATE_ON)
        assert calls["n"] >= 2
        assert await hass.config_entries.async_unload(entry.entry_id)
        await dev.stop()


async def test_unload_leaves_nothing_running(hass: HomeAssistant):
    dev, entry = await _setup(hass, "Plug", "3.5", "plug", PLUG_DPS)
    await _wait_for(hass, "switch.plug", lambda s: s.state == STATE_ON)
    device = entry.runtime_data
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert device._task is None and device._unavailable_timer is None and not device._client.connected
    await dev.stop()


# --------------------------------------------------------------------------- #
# Security review fixes
# --------------------------------------------------------------------------- #


async def test_unknown_dps_dropped_and_brightness_clamped(hass: HomeAssistant):
    dev, entry = await _setup(hass, "Lamp", "3.5", "rgbcw_bulb", {**BULB_DPS, "20": True})
    eid = "light.lamp"
    await _wait_for(hass, eid, lambda s: s.state == STATE_ON)
    await dev.push({"22": 5000, "99": "junk", "100": 1})  # out of range, plus unknown data points
    s = await _wait_for(hass, eid, lambda s: s.attributes.get("brightness") == 255)
    assert 0 <= s.attributes["brightness"] <= 255
    dps = entry.runtime_data.dps
    assert set(dps) <= {"20", "21", "22", "23", "24"}  # "25", "26", "99", "100" ignored
    assert await hass.config_entries.async_unload(entry.entry_id)
    await dev.stop()


@pytest.mark.parametrize("version", ["3.3", "3.5"])
async def test_unconfirmed_command_is_rechecked(hass: HomeAssistant, version):
    """If a plug ignores a command, the UI goes back to its real state."""
    with patch("custom_components.tuya_lan.device.CONFIRM_TIMEOUT", 0.3):
        dev, entry = await _setup(hass, "Plug", version, "plug", PLUG_DPS)
        eid = "switch.plug"
        await _wait_for(hass, eid, lambda s: s.state == STATE_ON)
        dev.ignore_control = True
        await hass.services.async_call("switch", "turn_off", {"entity_id": eid}, blocking=True)
        assert hass.states.get(eid).state == STATE_OFF  # shown straight away...
        await _wait_for(hass, eid, lambda s: s.state == STATE_ON)  # ...corrected once unconfirmed
        assert dev.dps["1"] is True
        assert await hass.config_entries.async_unload(entry.entry_id)
        await dev.stop()


async def test_confirmed_command_not_rechecked(hass: HomeAssistant):
    with patch("custom_components.tuya_lan.device.CONFIRM_TIMEOUT", 0.3):
        dev, entry = await _setup(hass, "Plug", "3.3", "plug", PLUG_DPS)
        eid = "switch.plug"
        await _wait_for(hass, eid, lambda s: s.state == STATE_ON)
        await hass.services.async_call("switch", "turn_off", {"entity_id": eid}, blocking=True)
        await _wait_dev(dev, "1", False)
        await asyncio.sleep(0.6)
        queries = [c for c, _ in dev.received if c == 10]  # DP_QUERY
        assert len(queries) == 1  # only the one at connect
        assert hass.states.get(eid).state == STATE_OFF
        assert await hass.config_entries.async_unload(entry.entry_id)
        await dev.stop()


async def test_flow_rejects_non_ascii_device_id(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "manual"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {**GOOD, "device_id": "bf١٢٣"})
    assert result["errors"] == {"device_id": "invalid_device_id"}
