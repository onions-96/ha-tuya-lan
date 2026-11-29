"""Constants for the Tuya LAN integration."""

DOMAIN = "tuya_lan"

CONF_DEVICE_ID = "device_id"
CONF_LOCAL_KEY = "local_key"
CONF_PROTOCOL_VERSION = "protocol_version"
CONF_DEVICE_TYPE = "device_type"

TYPE_BULB = "rgbcw_bulb"
TYPE_PLUG = "plug"
DEVICE_TYPES = (TYPE_BULB, TYPE_PLUG)

# Tuya Local device profiles this integration can take over, and what they map to.
TUYA_LOCAL_TYPES = {
    "rgbwc_lightbulb": TYPE_BULB,
    "simple_switch_timerv2": TYPE_PLUG,
}

# Data points (from Tuya Local's rgbwc_lightbulb.yaml / simple_switch_timerv2.yaml)
DP_PLUG_SWITCH = "1"
DP_BULB_SWITCH = "20"
DP_BULB_MODE = "21"  # "white" | "colour" | "scene" | "music"
DP_BULB_BRIGHTNESS = "22"  # 10..1000
DP_BULB_COLOR_TEMP = "23"  # 0..1000
DP_BULB_HSV = "24"  # hex "hhhhssssvvvv": h 0..360, s 0..1000, v 0..1000

# The only data points kept from each device type; anything else is ignored.
DEVICE_DPS = {
    TYPE_BULB: frozenset({DP_BULB_SWITCH, DP_BULB_MODE, DP_BULB_BRIGHTNESS, DP_BULB_COLOR_TEMP, DP_BULB_HSV}),
    TYPE_PLUG: frozenset({DP_PLUG_SWITCH}),
}

# Connection timing (seconds)
HEARTBEAT_INTERVAL = 10  # send a heartbeat after this long without traffic
READ_TIMEOUT = 30  # no frame at all for this long: connection is dead
FULL_POLL_INTERVAL = 300  # ask for all data points this often as a safety net
UNAVAILABLE_GRACE = 30  # only show "unavailable" after this long disconnected
RECONNECT_BACKOFF = (2, 5, 10, 30, 60)
CONFIRM_TIMEOUT = 5  # re-ask the device if it hasn't confirmed a command by then
