"""Minimal Tuya local (LAN) protocol client for protocol versions 3.3 and 3.5.

Standalone module: no Home Assistant imports, so it can be tested on its own.

Wire format (cross-checked against tinytuya 1.21.1, tinytuya/core/*.py):

Protocol 3.3 ("55AA" frames)
    prefix 0x000055AA | seqno | cmd | length          (4 x uint32, big-endian)
    payload                                            (length - 8 bytes)
    crc32 of everything before it | suffix 0x0000AA55  (2 x uint32)
  The JSON is AES-128-ECB encrypted with the device's local key (PKCS#7 padded).
  CONTROL messages put the plain-text header b"3.3" + 12 zero bytes in front of
  the encrypted JSON. Frames from the device start their payload with a 4-byte
  return code.

Protocol 3.5 ("6699" frames)
    prefix 0x00006699 | 0 (uint16) | seqno | cmd | length
    12-byte GCM nonce | ciphertext | 16-byte GCM tag | suffix 0x00009966
  AES-128-GCM; the 14 header bytes after the prefix are the associated data, so
  the header is tamper-proof too. A session key is negotiated on every
  connection (see TuyaClient._negotiate_session_key). Frames from the device
  start their (decrypted) payload with a 4-byte return code.

Hardening compared with the reference implementation:
  * every received frame is checked (CRC for 3.3, GCM tag for 3.5) and rejected
    if wrong, instead of being decoded anyway;
  * PKCS#7 padding is verified;
  * the session-negotiation HMAC is compared in constant time;
  * frame lengths are bounded before anything is read into memory;
  * only flat {"dp_id": bool|int|str} data points are accepted from devices.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
import struct
import time
from typing import Any
import zlib

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PORT = 6668

PREFIX_55AA = 0x000055AA
SUFFIX_55AA = 0x0000AA55
PREFIX_6699 = 0x00006699
SUFFIX_6699 = 0x00009966
PREFIX_55AA_BIN = struct.pack(">I", PREFIX_55AA)
PREFIX_6699_BIN = struct.pack(">I", PREFIX_6699)
SUFFIX_55AA_BIN = struct.pack(">I", SUFFIX_55AA)
SUFFIX_6699_BIN = struct.pack(">I", SUFFIX_6699)

HEADER_55AA = struct.Struct(">4I")  # prefix, seqno, cmd, length
HEADER_6699 = struct.Struct(">IHIII")  # prefix, reserved, seqno, cmd, length
RETCODE = struct.Struct(">I")
GCM_NONCE_LEN = 12
GCM_TAG_LEN = 16

# Command numbers (tinytuya/core/command_types.py)
SESS_KEY_NEG_START = 0x03
SESS_KEY_NEG_RESP = 0x04
SESS_KEY_NEG_FINISH = 0x05
CONTROL = 0x07
STATUS = 0x08
HEART_BEAT = 0x09
DP_QUERY = 0x0A
CONTROL_NEW = 0x0D
DP_QUERY_NEW = 0x10

# Same ceiling as tinytuya (MAX_PAYLOAD_LENGTH): a header claiming more than
# this is treated as a corrupt or hostile stream.
MAX_FRAME_LENGTH = 1440
# 3.5 frames from the device are checked against every GCM nonce already seen on
# the connection, so a recorded frame can't be replayed. After this many frames
# the connection is renewed (new session key) to keep that memory bounded.
REPLAY_WINDOW = 8192

VERSION_33 = "3.3"
VERSION_35 = "3.5"
SUPPORTED_VERSIONS = (VERSION_33, VERSION_35)
_VERSION_HEADER = {
    VERSION_33: b"3.3" + bytes(12),
    VERSION_35: b"3.5" + bytes(12),
}


class TuyaProtocolError(Exception):
    """A frame was malformed, failed authentication, or was unexpected."""


@dataclass(frozen=True)
class Frame:
    """A decoded frame. `payload` excludes the return code, if any."""

    seqno: int
    cmd: int
    retcode: int | None
    payload: bytes


# --------------------------------------------------------------------------- #
# Crypto helpers
# --------------------------------------------------------------------------- #


def _ecb_encrypt(key: bytes, data: bytes) -> bytes:
    pad = 16 - len(data) % 16
    data += bytes([pad]) * pad
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()  # noqa: S305 - protocol 3.3 is ECB by design
    return enc.update(data) + enc.finalize()


def _ecb_decrypt(key: bytes, data: bytes) -> bytes:
    if not data or len(data) % 16:
        raise TuyaProtocolError("encrypted payload is not a whole number of blocks")
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()  # noqa: S305
    raw = dec.update(data) + dec.finalize()
    pad = raw[-1]
    if not 1 <= pad <= 16 or raw[-pad:] != bytes([pad]) * pad:
        raise TuyaProtocolError("bad padding (wrong local key?)")
    return raw[:-pad]


# --------------------------------------------------------------------------- #
# Framing
# --------------------------------------------------------------------------- #


def pack_55aa(seqno: int, cmd: int, payload: bytes) -> bytes:
    """Build a protocol 3.3 frame (client -> device, no return code)."""
    header = HEADER_55AA.pack(PREFIX_55AA, seqno, cmd, len(payload) + 8)
    body = header + payload
    return body + struct.pack(">2I", zlib.crc32(body) & 0xFFFFFFFF, SUFFIX_55AA)


def unpack_55aa(frame: bytes, has_retcode: bool = True) -> Frame:
    """Parse and verify a complete protocol 3.3 frame."""
    if len(frame) < HEADER_55AA.size + 8:
        raise TuyaProtocolError("frame too short")
    prefix, seqno, cmd, length = HEADER_55AA.unpack_from(frame)
    if prefix != PREFIX_55AA:
        raise TuyaProtocolError("bad prefix")
    if len(frame) != HEADER_55AA.size + length:
        raise TuyaProtocolError("frame length mismatch")
    crc, suffix = struct.unpack_from(">2I", frame, len(frame) - 8)
    if suffix != SUFFIX_55AA:
        raise TuyaProtocolError("bad suffix")
    if crc != zlib.crc32(frame[:-8]) & 0xFFFFFFFF:
        raise TuyaProtocolError("bad CRC")
    body = frame[HEADER_55AA.size : -8]
    retcode = None
    if has_retcode:
        if len(body) < RETCODE.size:
            raise TuyaProtocolError("missing return code")
        retcode = RETCODE.unpack_from(body)[0]
        body = body[RETCODE.size :]
    return Frame(seqno, cmd, retcode, body)


def pack_6699(key: bytes, seqno: int, cmd: int, payload: bytes) -> bytes:
    """Build a protocol 3.5 frame (client -> device, no return code)."""
    length = GCM_NONCE_LEN + len(payload) + GCM_TAG_LEN
    header = HEADER_6699.pack(PREFIX_6699, 0, seqno, cmd, length)
    # A fresh random nonce for every message: reusing a GCM nonce under the
    # same key would break both confidentiality and integrity.
    nonce = os.urandom(GCM_NONCE_LEN)
    sealed = AESGCM(key).encrypt(nonce, payload, header[4:])  # ciphertext + tag
    return header + nonce + sealed + SUFFIX_6699_BIN


def unpack_6699(key: bytes, frame: bytes, has_retcode: bool = True) -> Frame:
    """Parse, authenticate and decrypt a complete protocol 3.5 frame."""
    if len(frame) < HEADER_6699.size + GCM_NONCE_LEN + GCM_TAG_LEN + 4:
        raise TuyaProtocolError("frame too short")
    prefix, _reserved, seqno, cmd, length = HEADER_6699.unpack_from(frame)
    if prefix != PREFIX_6699:
        raise TuyaProtocolError("bad prefix")
    if len(frame) != HEADER_6699.size + length + 4:
        raise TuyaProtocolError("frame length mismatch")
    if frame[-4:] != SUFFIX_6699_BIN:
        raise TuyaProtocolError("bad suffix")
    nonce = frame[HEADER_6699.size : HEADER_6699.size + GCM_NONCE_LEN]
    sealed = frame[HEADER_6699.size + GCM_NONCE_LEN : -4]
    try:
        body = AESGCM(key).decrypt(nonce, sealed, frame[4 : HEADER_6699.size])
    except InvalidTag as err:
        raise TuyaProtocolError("authentication failed (wrong key or tampered)") from err
    retcode = None
    if has_retcode:
        if len(body) < RETCODE.size:
            raise TuyaProtocolError("missing return code")
        retcode = RETCODE.unpack_from(body)[0]
        body = body[RETCODE.size :]
    return Frame(seqno, cmd, retcode, body)


# --------------------------------------------------------------------------- #
# Payload decoding
# --------------------------------------------------------------------------- #


def _extract_dps(obj: Any) -> dict[str, bool | int | str] | None:
    """Return the data points from a device JSON message, keeping only simple values."""
    if not isinstance(obj, dict):
        return None
    dps = obj.get("dps")
    if dps is None and isinstance(obj.get("data"), dict):
        dps = obj["data"].get("dps")
    if not isinstance(dps, dict):
        return None
    clean: dict[str, bool | int | str] = {}
    for key, value in dps.items():
        if isinstance(key, str) and key.isdigit() and isinstance(value, (bool, int, str)):
            clean[key] = value
    return clean


def decode_dps(version: str, key: bytes, frame: Frame) -> dict[str, bool | int | str] | None:
    """Decode the data points carried by a frame, or None if it carries none.

    For protocol 3.5 the frame is already decrypted; `key` is only used for 3.3.
    """
    payload = frame.payload
    header = _VERSION_HEADER[version]
    if payload.startswith(header[:3]):
        payload = payload[len(header) :]
    if not payload:
        return None
    if version == VERSION_33:
        payload = _ecb_decrypt(key, payload)
    try:
        obj = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as err:
        raise TuyaProtocolError("payload is not valid JSON") from err
    return _extract_dps(obj)


def _json(obj: Any) -> bytes:
    # Compact encoding: some devices reject JSON containing spaces.
    return json.dumps(obj, separators=(",", ":")).encode("utf-8")


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #


class TuyaClient:
    """One TCP connection to one device.

    Tuya devices accept only one local connection at a time.
    Not safe for concurrent reads; writes are serialised internally.
    """

    def __init__(self, host: str, device_id: str, local_key: str, version: str, port: int = PORT) -> None:
        if version not in SUPPORTED_VERSIONS:
            raise ValueError(f"unsupported protocol version {version!r}")
        key = local_key.encode("utf-8")
        if len(key) != 16:
            raise ValueError("local key must be 16 bytes")
        self.host = host
        self.port = port
        self.device_id = device_id
        self.version = version
        self._local_key = key
        self._key = key  # replaced by the session key for 3.5
        self._seqno = 1
        self._seen_nonces: set[bytes] = set()
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def connect(self, timeout: float = 10) -> None:
        """Open the connection (and negotiate a session key for 3.5)."""
        await self.close()
        self._seqno = 1
        self._seen_nonces = set()
        self._key = self._local_key
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout
        )
        try:
            if self.version == VERSION_35:
                await asyncio.wait_for(self._negotiate_session_key(), timeout)
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        writer, self._reader, self._writer = self._writer, None, None
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, asyncio.CancelledError):
                pass

    # -- sending ------------------------------------------------------------ #

    def _pack(self, cmd: int, payload: bytes) -> bytes:
        seqno = self._seqno
        self._seqno += 1
        if self.version == VERSION_35:
            return pack_6699(self._key, seqno, cmd, payload)
        return pack_55aa(seqno, cmd, payload)

    async def _send(self, cmd: int, payload: bytes) -> None:
        if self._writer is None:
            raise ConnectionError("not connected")
        async with self._write_lock:
            self._writer.write(self._pack(cmd, payload))
            await self._writer.drain()

    async def send_query(self) -> None:
        """Ask the device for all its data points."""
        if self.version == VERSION_35:
            await self._send(DP_QUERY_NEW, b"{}")
        else:
            ts = str(int(time.time()))
            payload = {"gwId": self.device_id, "devId": self.device_id, "uid": self.device_id, "t": ts}
            await self._send(DP_QUERY, _ecb_encrypt(self._key, _json(payload)))

    async def send_heartbeat(self) -> None:
        payload = _json({"gwId": self.device_id, "devId": self.device_id})
        if self.version == VERSION_33:
            payload = _ecb_encrypt(self._key, payload)
        await self._send(HEART_BEAT, payload)

    async def send_dps(self, dps: dict[str, bool | int | str]) -> None:
        """Set data points, e.g. {"20": True}."""
        if self.version == VERSION_35:
            body = _json({"protocol": 5, "t": int(time.time()), "data": {"dps": dps}})
            await self._send(CONTROL_NEW, _VERSION_HEADER[VERSION_35] + body)
        else:
            ts = str(int(time.time()))
            body = _json({"devId": self.device_id, "uid": self.device_id, "t": ts, "dps": dps})
            await self._send(CONTROL, _VERSION_HEADER[VERSION_33] + _ecb_encrypt(self._key, body))

    # -- receiving ---------------------------------------------------------- #

    async def read_frame(self, idle_timeout: float | None = None, body_timeout: float = 10) -> Frame | None:
        """Read and verify the next frame. Raises on any malformed frame.

        With idle_timeout, returns None if no frame has started arriving by then.
        The timeout only applies while waiting for a frame to start: once its
        first bytes are read, the rest must follow within body_timeout, so a
        timeout can never cut a frame in half and desynchronise the stream.
        """
        if self._reader is None:
            raise ConnectionError("not connected")
        reader = self._reader
        if idle_timeout is None:
            prefix = await reader.readexactly(4)
        else:
            try:
                # Safe to cancel: readexactly takes nothing from the buffer
                # until all 4 bytes are there.
                prefix = await asyncio.wait_for(reader.readexactly(4), idle_timeout)
            except TimeoutError:
                return None
        try:
            async with asyncio.timeout(body_timeout):
                return await self._read_frame_body(reader, prefix)
        except TimeoutError:
            raise TuyaProtocolError("device stopped in the middle of a frame") from None

    async def _read_frame_body(self, reader: asyncio.StreamReader, prefix: bytes) -> Frame:
        if prefix == PREFIX_55AA_BIN:
            if self.version != VERSION_33:
                raise TuyaProtocolError("unexpected 3.3 frame on a 3.5 connection")
            rest = await reader.readexactly(HEADER_55AA.size - 4)
            length = struct.unpack_from(">I", rest, 8)[0]
            if not 8 <= length <= MAX_FRAME_LENGTH:
                raise TuyaProtocolError(f"implausible frame length {length}")
            frame = prefix + rest + await reader.readexactly(length)
            return unpack_55aa(frame)
        if prefix == PREFIX_6699_BIN:
            if self.version != VERSION_35:
                raise TuyaProtocolError("unexpected 3.5 frame on a 3.3 connection")
            rest = await reader.readexactly(HEADER_6699.size - 4)
            length = struct.unpack_from(">I", rest, 10)[0]
            if not GCM_NONCE_LEN + GCM_TAG_LEN <= length <= MAX_FRAME_LENGTH:
                raise TuyaProtocolError(f"implausible frame length {length}")
            frame = prefix + rest + await reader.readexactly(length + 4)
            result = unpack_6699(self._key, frame)
            # Only after authentication, so forged frames can't fill the set.
            nonce = frame[HEADER_6699.size : HEADER_6699.size + GCM_NONCE_LEN]
            if nonce in self._seen_nonces:
                raise TuyaProtocolError("replayed frame (GCM nonce seen before)")
            if len(self._seen_nonces) >= REPLAY_WINDOW:
                raise TuyaProtocolError("renewing the connection's session key")
            self._seen_nonces.add(nonce)
            return result
        # Out of sync or not a Tuya device: drop the connection rather than
        # trying to resynchronise on attacker-controlled data.
        raise TuyaProtocolError("bad frame prefix")

    def decode(self, frame: Frame) -> dict[str, bool | int | str] | None:
        return decode_dps(self.version, self._key, frame)

    # -- session key (3.5) -------------------------------------------------- #

    async def _negotiate_session_key(self) -> None:
        """Agree a per-connection key, proving both sides know the local key.

        1. client -> device  SESS_KEY_NEG_START  local_nonce (16 random bytes)
        2. device -> client  SESS_KEY_NEG_RESP   remote_nonce + HMAC(local_key, local_nonce)
        3. client -> device  SESS_KEY_NEG_FINISH HMAC(local_key, remote_nonce)
        session key = AES-GCM(local_key, nonce=local_nonce[:12]) of
                      (local_nonce XOR remote_nonce), ciphertext only.
        All three messages are 3.5 frames encrypted with the local key.
        """
        local_nonce = os.urandom(16)
        await self._send(SESS_KEY_NEG_START, local_nonce)
        frame = await self.read_frame()
        if frame.cmd != SESS_KEY_NEG_RESP:
            raise TuyaProtocolError(f"expected session key response, got command {frame.cmd}")
        if len(frame.payload) < 48:
            raise TuyaProtocolError("session key response too short")
        remote_nonce = frame.payload[:16]
        expected = hmac.new(self._local_key, local_nonce, hashlib.sha256).digest()
        if not hmac.compare_digest(expected, frame.payload[16:48]):
            raise TuyaProtocolError("device failed to prove it knows the local key")
        await self._send(SESS_KEY_NEG_FINISH, hmac.new(self._local_key, remote_nonce, hashlib.sha256).digest())
        mixed = bytes(a ^ b for a, b in zip(local_nonce, remote_nonce, strict=True))
        self._key = AESGCM(self._local_key).encrypt(local_nonce[:12], mixed, None)[:16]
