"""A fake Tuya device for tests, written with tinytuya 1.21.1's own primitives.

Because the device side uses tinytuya's pack/unpack and AES code, tests check our
client against an independent implementation, not against itself.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import struct
import sys

from tinytuya.core import header as H
from tinytuya.core.crypto_helper import AESCipher
from tinytuya.core.message_helper import TuyaMessage, pack_message, unpack_message

# Load protocol.py directly (the package __init__ needs Home Assistant).
_PATH = Path(__file__).parents[1] / "custom_components" / "tuya_lan" / "protocol.py"
_spec = importlib.util.spec_from_file_location("tuya_lan_protocol", _PATH)
P = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = P
_spec.loader.exec_module(P)

KEY = "0123456789abcdef"
KEYB = KEY.encode()
DEV_ID = "bf0123456789abcdefgh"


# --------------------------------------------------------------------------- #


class FakeDevice:
    """Speaks the device side of the protocol, using tinytuya's code."""

    def __init__(self, version: str, key: bytes = KEYB, dps=None, prove_key: bytes | None = None):
        self.version = version
        self.key = key
        self.prove_key = prove_key or key  # a wrong value simulates an impostor device
        self.dps = dict(dps or {"20": False, "22": 500})
        self.session_key = key
        self.received: list[tuple[int, bytes]] = []
        self.seq = 100
        self.finish_ok = None
        self.ignore_control = False  # simulate a device that silently ignores commands
        self.last_push: bytes | None = None
        self.server = None
        self.writer = None

    async def start(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def stop(self):
        if self.writer:
            self.writer.close()
        self.server.close()
        await self.server.wait_closed()

    async def _read(self, reader):
        head = await reader.readexactly(4)
        if head == H.PREFIX_55AA_BIN:
            rest = await reader.readexactly(12)
            length = struct.unpack(">I", rest[8:12])[0]
            data = head + rest + await reader.readexactly(length)
            return unpack_message(data, no_retcode=True)
        rest = await reader.readexactly(14)
        length = struct.unpack(">I", rest[10:14])[0]
        data = head + rest + await reader.readexactly(length + 4)
        msg = unpack_message(data, hmac_key=self.session_key, no_retcode=True)
        assert msg.crc_good, "client sent a frame that failed authentication"
        return msg

    def _frame(self, cmd, payload: bytes, key=None) -> bytes:
        self.seq += 1
        if self.version == "3.5":
            return pack_message(TuyaMessage(self.seq, cmd, 0, payload, 0, True, H.PREFIX_6699_VALUE, True), hmac_key=key or self.session_key)
        return pack_message(TuyaMessage(self.seq, cmd, 0, struct.pack(">I", 0) + payload, 0, True, H.PREFIX_55AA_VALUE))

    def _status_payload(self, dps) -> bytes:
        if self.version == "3.5":
            return H.PROTOCOL_35_HEADER + json.dumps({"protocol": 4, "t": 1, "data": {"dps": dps}}).encode()
        enc = AESCipher(self.key).encrypt(json.dumps({"devId": DEV_ID, "dps": dps}).encode(), False)
        return H.PROTOCOL_33_HEADER + enc

    def _query_reply(self) -> bytes:
        body = json.dumps({"devId": DEV_ID, "dps": self.dps}).encode()
        if self.version == "3.5":
            return body
        return AESCipher(self.key).encrypt(body, False)

    def _decrypt_33(self, payload: bytes) -> dict:
        if payload.startswith(b"3.3"):
            payload = payload[15:]
        return json.loads(AESCipher(self.key).decrypt(payload, False, decode_text=False, verify_padding=True))

    async def push(self, dps):
        self.dps.update(dps)
        self.last_push = self._frame(P.STATUS, self._status_payload(dps))
        self.writer.write(self.last_push)
        await self.writer.drain()

    async def replay_last_push(self):
        """Send the exact bytes of the last pushed frame again, as an attacker would."""
        self.writer.write(self.last_push)
        await self.writer.drain()

    async def send_raw(self, data: bytes):
        self.writer.write(data)
        await self.writer.drain()

    async def _handle(self, reader, writer):
        self.writer = writer
        self.session_key = self.key  # every connection starts with the local key
        try:
            if self.version == "3.5":
                start = await self._read(reader)
                assert start.cmd == P.SESS_KEY_NEG_START and len(start.payload) == 16
                local_nonce = start.payload
                remote_nonce = os.urandom(16)
                proof = hmac.new(self.prove_key, local_nonce, hashlib.sha256).digest()
                writer.write(self._frame(P.SESS_KEY_NEG_RESP, remote_nonce + proof, key=self.key))
                await writer.drain()
                finish = await self._read(reader)
                self.finish_ok = finish.payload == hmac.new(self.key, remote_nonce, hashlib.sha256).digest()
                xor = bytes(a ^ b for a, b in zip(local_nonce, remote_nonce))
                # tinytuya's own derivation (XenonDevice._negotiate_session_key_generate_finalize)
                self.session_key = AESCipher(self.key).encrypt(xor, use_base64=False, pad=False, iv=local_nonce[:12])[12:28]
            while True:
                msg = await self._read(reader)
                self.received.append((msg.cmd, msg.payload))
                if msg.cmd in (P.DP_QUERY, P.DP_QUERY_NEW):
                    writer.write(self._frame(msg.cmd, self._query_reply()))
                elif msg.cmd == P.HEART_BEAT:
                    writer.write(self._frame(P.HEART_BEAT, b""))
                elif msg.cmd in (P.CONTROL, P.CONTROL_NEW) and self.ignore_control:
                    pass
                elif msg.cmd in (P.CONTROL, P.CONTROL_NEW):
                    if self.version == "3.5":
                        assert msg.payload.startswith(H.PROTOCOL_35_HEADER)
                        dps = json.loads(msg.payload[15:])["data"]["dps"]
                    else:
                        assert msg.payload.startswith(H.PROTOCOL_33_HEADER)
                        dps = self._decrypt_33(msg.payload)["dps"]
                    writer.write(self._frame(msg.cmd, b""))
                    self.dps.update(dps)
                    writer.write(self._frame(P.STATUS, self._status_payload(dps)))
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
