"""Protocol tests: our client against tinytuya's independent implementation.

Run with:  python -m pytest tests/test_protocol.py
"""

from __future__ import annotations

import asyncio
import json
import struct

import pytest
from tinytuya.core import header as H
from tinytuya.core.crypto_helper import AESCipher
from tinytuya.core.message_helper import TuyaMessage, pack_message, unpack_message

from .fake_device import DEV_ID, KEY, KEYB, FakeDevice, P


# --------------------------------------------------------------------------- #
# Frame-level interop
# --------------------------------------------------------------------------- #


def test_55aa_ours_decoded_by_tinytuya():
    frame = P.pack_55aa(7, P.CONTROL, b"hello")
    msg = unpack_message(frame, no_retcode=True)
    assert (msg.seqno, msg.cmd, msg.payload, msg.crc_good) == (7, P.CONTROL, b"hello", True)


def test_55aa_tinytuya_decoded_by_ours():
    frame = pack_message(TuyaMessage(9, P.STATUS, 0, struct.pack(">I", 0) + b"data", 0, True, H.PREFIX_55AA_VALUE))
    f = P.unpack_55aa(frame)
    assert (f.seqno, f.cmd, f.retcode, f.payload) == (9, P.STATUS, 0, b"data")


def test_55aa_bad_crc_rejected():
    frame = bytearray(P.pack_55aa(1, P.STATUS, b"\0\0\0\0x"))
    frame[17] ^= 1
    with pytest.raises(P.TuyaProtocolError):
        P.unpack_55aa(bytes(frame))


def test_6699_ours_decoded_by_tinytuya():
    frame = P.pack_6699(KEYB, 3, P.CONTROL_NEW, b"payload")
    msg = unpack_message(frame, hmac_key=KEYB, no_retcode=True)
    assert msg.crc_good and (msg.seqno, msg.cmd, msg.payload) == (3, P.CONTROL_NEW, b"payload")


def test_6699_tinytuya_decoded_by_ours():
    frame = pack_message(TuyaMessage(5, P.STATUS, 0, b"{}", 0, True, H.PREFIX_6699_VALUE, True), hmac_key=KEYB)
    f = P.unpack_6699(KEYB, frame)
    assert (f.seqno, f.cmd, f.retcode, f.payload) == (5, P.STATUS, 0, b"{}")


@pytest.mark.parametrize("pos", [5, 12, 20, 35, -6])  # header, header, nonce, ciphertext, tag
def test_6699_any_tampering_rejected(pos):
    frame = bytearray(pack_message(TuyaMessage(5, P.STATUS, 0, b'{"dps":{"20":true}}', 0, True, H.PREFIX_6699_VALUE, True), hmac_key=KEYB))
    frame[pos] ^= 1
    with pytest.raises(P.TuyaProtocolError):
        P.unpack_6699(KEYB, bytes(frame))


def test_6699_wrong_key_rejected():
    frame = P.pack_6699(KEYB, 1, P.STATUS, b"x")
    with pytest.raises(P.TuyaProtocolError):
        P.unpack_6699(b"fedcba9876543210", frame, has_retcode=False)


def test_6699_nonces_are_unique():
    frames = [P.pack_6699(KEYB, 1, 1, b"same") for _ in range(50)]
    assert len({f[18:30] for f in frames}) == 50


def test_ecb_padding_checked():
    good = AESCipher(KEYB).encrypt(b'{"dps":{}}', False)
    assert P._ecb_decrypt(KEYB, good) == b'{"dps":{}}'
    with pytest.raises(P.TuyaProtocolError):
        P._ecb_decrypt(b"fedcba9876543210", good)


def test_dps_extraction_filters_junk():
    assert P._extract_dps({"dps": {"1": True, "2": 5, "3": "x", "4": [1], "5": {"a": 1}, "x": 1}}) == {"1": True, "2": 5, "3": "x"}
    assert P._extract_dps({"data": {"dps": {"20": False}}}) == {"20": False}
    assert P._extract_dps([1, 2]) is None
    assert P._extract_dps({"dps": "nope"}) is None


def test_client_rejects_bad_settings():
    with pytest.raises(ValueError):
        P.TuyaClient("127.0.0.1", DEV_ID, "short", "3.5")
    with pytest.raises(ValueError):
        P.TuyaClient("127.0.0.1", DEV_ID, KEY, "3.4")


async def _next_dps(client: P.TuyaClient, timeout=3):
    while True:
        frame = await asyncio.wait_for(client.read_frame(), timeout)
        dps = client.decode(frame)
        if dps:
            return dps


@pytest.mark.parametrize("version", ["3.3", "3.5"])
def test_end_to_end(version):
    async def run():
        dev = FakeDevice(version)
        port = await dev.start()
        client = P.TuyaClient("127.0.0.1", DEV_ID, KEY, version, port=port)
        await client.connect()
        await client.send_query()
        assert await _next_dps(client) == {"20": False, "22": 500}
        if version == "3.5":
            # Both sides derived the same session key, and it isn't the local key.
            assert client._key != KEYB and client._key == dev.session_key
        await client.send_dps({"20": True, "22": 1000})
        assert await _next_dps(client) == {"20": True, "22": 1000}
        assert dev.dps == {"20": True, "22": 1000}
        await client.send_heartbeat()
        hb = await asyncio.wait_for(client.read_frame(), 3)
        assert hb.cmd == P.HEART_BEAT and client.decode(hb) is None
        await dev.push({"20": False})
        assert await _next_dps(client) == {"20": False}
        if version == "3.3":
            q = next(p for c, p in dev.received if c == P.DP_QUERY)
            assert set(json.loads(AESCipher(KEYB).decrypt(q, False))) == {"gwId", "devId", "uid", "t"}
        else:
            assert dev.finish_ok is True
            assert (P.DP_QUERY_NEW, b"{}") in dev.received
        await client.close()
        await dev.stop()

    asyncio.run(run())


def test_impostor_device_rejected():
    """A device that doesn't know the local key can't complete the 3.5 handshake."""

    async def run():
        dev = FakeDevice("3.5", prove_key=b"fedcba9876543210")
        port = await dev.start()
        client = P.TuyaClient("127.0.0.1", DEV_ID, KEY, "3.5", port=port)
        with pytest.raises(P.TuyaProtocolError, match="prove"):
            await client.connect()
        assert not client.connected
        await dev.stop()

    asyncio.run(run())


@pytest.mark.parametrize("junk", [b"GET / HTTP/1.1\r\n\r\n", b"\x00\x00\x55\xaa" + struct.pack(">3I", 1, 8, 99999)])
def test_garbage_from_device_rejected(junk):
    async def run():
        async def handler(reader, writer):
            writer.write(junk)
            await writer.drain()
            await asyncio.sleep(1)
            writer.close()

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        client = P.TuyaClient("127.0.0.1", DEV_ID, KEY, "3.3", port=port)
        await client.connect()
        with pytest.raises(P.TuyaProtocolError):
            await asyncio.wait_for(client.read_frame(), 3)
        await client.close()
        server.close()
        await server.wait_closed()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# Security review fixes
# --------------------------------------------------------------------------- #


async def _handshake_done(dev: FakeDevice):
    """The fake switches to the session key only after reading the client's last message."""
    async with asyncio.timeout(3):
        while dev.finish_ok is None:
            await asyncio.sleep(0.01)


def test_replayed_35_frame_rejected():
    """A genuine 3.5 frame sent a second time on the same connection is refused."""

    async def run():
        dev = FakeDevice("3.5")
        port = await dev.start()
        client = P.TuyaClient("127.0.0.1", DEV_ID, KEY, "3.5", port=port)
        await client.connect()
        await _handshake_done(dev)
        await dev.push({"20": True})
        assert await _next_dps(client) == {"20": True}
        await dev.replay_last_push()
        with pytest.raises(P.TuyaProtocolError, match="replayed"):
            await asyncio.wait_for(client.read_frame(), 3)
        await client.close()
        await dev.stop()

    asyncio.run(run())


def test_replay_memory_is_bounded(monkeypatch):
    """After REPLAY_WINDOW frames the connection is renewed instead of growing forever."""
    monkeypatch.setattr(P, "REPLAY_WINDOW", 2)

    async def run():
        dev = FakeDevice("3.5")
        port = await dev.start()
        client = P.TuyaClient("127.0.0.1", DEV_ID, KEY, "3.5", port=port)
        await client.connect()  # frame 1: the handshake reply
        await _handshake_done(dev)
        await dev.push({"20": True})  # frame 2
        await asyncio.wait_for(client.read_frame(), 3)
        await dev.push({"20": False})  # frame 3: window full
        with pytest.raises(P.TuyaProtocolError, match="renewing"):
            await asyncio.wait_for(client.read_frame(), 3)
        # A new connection starts with an empty window.
        await client.connect()
        assert len(client._seen_nonces) == 1  # just the new handshake reply
        await client.close()
        await dev.stop()

    asyncio.run(run())


def _status_55aa() -> bytes:
    return pack_message(TuyaMessage(9, P.STATUS, 0, struct.pack(">I", 0) + b"data", 0, True, H.PREFIX_55AA_VALUE))


async def _raw_device(script):
    """A 'device' that runs script(writer) once a client connects."""
    done = asyncio.Event()

    async def handler(reader, writer):
        try:
            await script(writer)
            await done.wait()
        finally:
            writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1], done


def test_idle_timeout_never_splits_a_frame():
    """A frame whose bytes arrive slowly is read whole, not cut in half by the idle timeout."""
    frame = _status_55aa()

    async def script(writer):
        writer.write(frame[:6])
        await writer.drain()
        await asyncio.sleep(0.4)  # longer than the idle timeout below
        writer.write(frame[6:])
        await writer.drain()

    async def run():
        server, port, done = await _raw_device(script)
        client = P.TuyaClient("127.0.0.1", DEV_ID, KEY, "3.3", port=port)
        await client.connect()
        got = None
        async with asyncio.timeout(3):
            while got is None:
                got = await client.read_frame(idle_timeout=0.1)
        assert (got.cmd, got.payload) == (P.STATUS, b"data")
        done.set()
        await client.close()
        server.close()
        await server.wait_closed()

    asyncio.run(run())


def test_idle_and_stalled_frames():
    """Nothing arriving is just idle (None); a frame that stops halfway is an error."""
    frame = _status_55aa()

    async def run():
        start_half = asyncio.Event()

        async def script(writer):
            await start_half.wait()
            writer.write(frame[:6])
            await writer.drain()

        server, port, done = await _raw_device(script)
        client = P.TuyaClient("127.0.0.1", DEV_ID, KEY, "3.3", port=port)
        await client.connect()
        assert await client.read_frame(idle_timeout=0.1) is None
        start_half.set()
        with pytest.raises(P.TuyaProtocolError, match="middle of a frame"):
            await asyncio.wait_for(client.read_frame(idle_timeout=2, body_timeout=0.2), 3)
        done.set()
        await client.close()
        server.close()
        await server.wait_closed()

    asyncio.run(run())
