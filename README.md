# Tuya LAN (minimal)

A small Home Assistant integration that controls a few specific Tuya devices
directly over the local network, with no cloud. Written as a small, auditable
replacement for Tuya Local for one household's bulbs and plugs; it only supports
the two device types below.

**Status: early. Tested against simulated devices; being trialled on real ones.**

## What it supports

| Device type | Tuya Local profile | Protocol | Entity | Features |
|---|---|---|---|---|
| `rgbcw_bulb` | `rgbwc_lightbulb` | 3.5 | light | on/off, brightness, colour temperature 2700–6500 K, colour (HS) |
| `plug` | `simple_switch_timerv2` | 3.3 | switch | on/off |

Deliberately left out, because nothing here uses them: scenes and effects, the
bulbs' sleep timer, the plugs' countdown timer and power-on state, device
discovery, the Tuya cloud, and protocol versions other than 3.3 and 3.5.

## Code

| File | Lines | Purpose |
|---|---|---|
| `protocol.py` | ~400 | Tuya wire protocol 3.3 and 3.5 (no Home Assistant code) |
| `device.py` | ~190 | Keeps one device connected: heartbeats, reconnects, state |
| `light.py`, `switch.py`, `entity.py` | ~240 | Home Assistant entities |
| `config_flow.py` | ~115 | Add a device by hand, or copy its settings from Tuya Local |

Dependencies: only `cryptography`, which ships with Home Assistant. No third-party
Tuya libraries at runtime.

## Security notes

- Makes outgoing TCP connections to the configured device IPs on port 6668. Opens no ports
  and does not listen for broadcasts.
- Every frame from a device is integrity-checked (CRC for 3.3, AES-GCM tag for 3.5) and
  rejected if wrong. Padding is verified. Frame sizes are capped before reading.
- 3.5: fresh random session nonce and GCM nonce per message; the device must prove it knows
  the local key (HMAC, compared in constant time) before anything else is accepted.
- 3.3 is weak by design (AES-ECB, no replay protection). That's a limit of the plugs, not
  of this code; it only matters to someone already on the home network.
- Only flat data points (`bool`/`int`/`str`) are accepted from devices; anything else is dropped.
- Local keys are stored in the config entry (like Tuya Local) and never logged.

## Behaviour matched to Tuya Local

Brightness, colour temperature and colour conversions copy Tuya Local's maths for the
same profiles (`light.py` and `helpers/device_config.py` at 2026.11.1), using the same
Home Assistant helper functions. Colour temperature follows Tuya Local's mapping:
data point 0 = 6500 K, 1000 = 2700 K.

## Tests

32 tests. The fake device in `tests/fake_device.py` is written with tinytuya 1.21.1's own
pack/unpack and AES code, so the protocol is checked against an independent
implementation, not against itself. The integration tests run inside real Home Assistant
(2026.2.3, the newest that runs on Python 3.13; production is 2026.11.3, whose source was
checked for every Home Assistant API used).

```
pip install "pytest-homeassistant-custom-component==0.13.316" tinytuya==1.21.1
python -m pytest
```

## Switch-over plan (not done yet)

A device accepts only one local connection, so the two integrations can't run at once
for the same device.

1. Test against one real bulb first: disable its Tuya Local entry, add it
   here with "Copy settings from a Tuya Local device", check on/off, brightness, colour
   temperature (confirm warm/cold match the slider) and colour.
2. Move the other bulbs. Keep entity IDs, areas and labels the same so automations and
   the dashboard keep working.
3. Terrarium plugs last, after the bulbs have been reliable for a few days. Check the
   automations that use them fire correctly.
4. Remove Tuya Local.
