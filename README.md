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
- 3.5 (bulbs): every frame from the device is authenticated with AES-GCM (header included)
  and rejected if wrong. The device must prove it knows the local key (HMAC, compared in
  constant time) before anything else is accepted. Each connection gets a fresh session
  key, every message a fresh random nonce, and a frame whose nonce was already seen on the
  connection is rejected as a replay.
- 3.3 (plugs): **weak by design, and this code can't fix it.** AES-ECB with a CRC32: the
  CRC only detects corruption, not tampering, and there is no replay protection. Anyone on
  the local network who has recorded traffic could replay an old on/off command to a plug,
  or an old status to Home Assistant, or take the plug's single connection slot. Treat the
  local network as the security boundary: keep it private, and if possible put the plugs
  where only Home Assistant can reach them. Don't rely on a 3.3 plug alone for anything
  safety-critical (for example, give a heater its own hardware thermostat).
- Frame sizes are capped before reading, padding is verified, and a stream that loses sync
  is dropped rather than resynchronised.
- Only flat data points (`bool`/`int`/`str`) that the device type actually uses are kept;
  everything else from a device is ignored. Values are clamped to their valid ranges.
- Commands update the UI straight away, but if the device doesn't confirm within 5 seconds
  its real state is read back, so the UI can't keep showing a state the device never reached.
- Local keys are stored in the config entry (like Tuya Local), never logged, and are also
  in Home Assistant backups, so keep backups encrypted.

## Behaviour matched to Tuya Local

Brightness, colour temperature and colour conversions copy Tuya Local's maths for the
same profiles (`light.py` and `helpers/device_config.py` at 2026.11.1), using the same
Home Assistant helper functions. Colour temperature follows Tuya Local's mapping:
data point 0 = 6500 K, 1000 = 2700 K.

## Tests

41 tests. The fake device in `tests/fake_device.py` is written with tinytuya 1.21.1's own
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
3. Plugs last, after the bulbs have been reliable for a few days. Check the
   automations that use them fire correctly.
4. Remove Tuya Local.
